"""
Verification Agent — Three-Phase Quality Verification
======================================================

Analyzes PRD/architecture/test documents and executes verification
through automated tests, code review, and UI validation.

Phases:
1. Planning — Generate verification plan JSON with verification points
2. Execution — Run pytest, code review, puppeteer UI tests, API boundary tests
3. Judgment — Generate verification report with pass/fail status
"""

import asyncio
import functools
import hashlib
import inspect
import json
import logging

logger = logging.getLogger(__name__)
import os
import re
import sys
import tempfile
import uuid
from dataclasses import dataclass
# 2026-10-26 (merge): main 的 ``_service_recovery_locks`` / ``_recover_service_port``
# 用到 ``threading.Lock``，本分支用到 ``uuid`` / ``dataclass`` —— 两边都要。
import threading
from datetime import datetime, timezone
from pathlib import Path
from typing import Callable, Iterable, Mapping, Optional, List, Dict, Any, Set, Tuple
from urllib.parse import urlsplit, urlunsplit

from coding_tool import (
    ClaudeCodingTool,
    CodingTool,
    ApiError,
    HardTimeoutError,
    ProviderSlotWaitExpired,
    is_deterministic_local_error,
    # 2026-12-12: the ONE place a provider refusal becomes the typed
    # quota-exhaustion signal.  The verification side parks on it; the
    # executor waits on the same type.
    #
    # 2026-12-13（复审第三轮 finding 6）：同一个分类器 + 同一份上下文解析。
    # 上下文（这条 scene 路由到哪些 provider、它们的实时读数）原先在每个调用
    # 处各写一遍 —— 同一件事的第二份抄写就是同一个问题的第二个答案。现在它
    # 与分类器住在同一个文件里，调用方只问这一份。
    quota_exhaustion_signal_for_tool,
    # 2026-11-02: the heartbeat for a dispatch that waits on a provider
    # (task 9).  Reused as-is — this module does not build a second one.
    _QueryProgressReporter,
)
# 2026-12-12: the exhaustion signal is imported from its own home rather
# than through ``coding_tool``'s re-exports, so the type this module
# catches is provably the type the wait raises.
from capacity_wait import QuotaWaitExhausted
from config_paths import resolve_plans_dir, resolve_state_db_path
# 2026-12-12: the statuses the executor will never run again.  Read from
# the same leaf module the dispatcher reads (:mod:`task_status`), because
# this module has to answer the same question — "is the row I just wrote
# one the executor will pick up?" — and its own copy of the answer was
# missing ``failed`` and ``superseded``.
from task_status import EXECUTOR_TERMINAL_TASK_STATUSES
import provider_capacity
from verification_config import TimeoutPolicy
# 2026-11-20（VP 派发闸门 + 派发台账）：派发是这一轮最贵的一件事 —— 它起
# 子 agent、占 provider 槽位、花操作员的 token。所以派发前要问一次「这个 plan
# 还在停吗」，并且每一次真的派出去了都要记进台账（静默判定就靠它回答「停之后
# 还有没有新派发」）。
#
# ``stop_state`` 是 plan 级的停止记录（任务 2），``verification_cancel`` 是它
# 旁边的派发台账与取消标志。两个模块都只依赖标准库，顶层 import 不带循环
# 风险 —— 与 ``coding_tool`` / ``verification_loop`` 里的同名 import 同一套
# 做法。
import stop_state
import verification_cancel
from verification_cancel import VerificationCancelled
# 2026-11-05（缺陷 B 第 1、3、4 条的生成侧）：成本字段的取值从执行器那边借 ——
# 生成侧补的 ``cost`` 必须与执行器认的 ``cost`` 是同一个词，否则"生成器说
# none、执行器按 llm_quota 拦"这种事会以最难查的方式出现。
from verification_executor import (
    VerificationExecutor,
    COST_FIELD,
    COST_LLM_QUOTA,
    COST_NONE,
    # 2026-11-05（arch 决策点 5）：账本与报告分列「本轮真跑」与「复用」。
    # 字段名从执行侧借 —— **同一份常量、不写第二遍**：字段名漂一次，
    # 写侧标了复用、读侧认不出来，报告里就看不出哪条是复用的。
    REUSED_FROM_ROUND_FIELD,
    VERDICT_ROUND_FIELD,
    # 2026-11-09（判定/记账层）：「终态成功」的集合同样从执行侧借 ——
    # 门禁的语义（什么算通过）是执行器定的，记账层只是照着它判
    # 「这个关卡的前置是不是都好了」。这里写第二份，两边迟早漂。
    _TERMINAL_SUCCESS_STATUSES,
    # 2026-12-07（重跑判定落库）：环境受阻重跑写下的那条裁决要带
    # 「它是在哪份定义、哪条命令、哪一片范围下挣到的」—— 少了任何一项，
    # 下一轮水合回来都会被判「出处失效」摘掉、该 VP 重新进 pending 再跑
    # 一遍。字段名同样从执行侧借：这里写第二遍，漂一次就正好漂回那个病。
    DEFINITION_FINGERPRINT_FIELD,
    COVERS_PATHS_FIELD,
)
# 出处指纹（``command_fingerprint``）的盖章与判定都在这个模块里 ——
# 写侧盖章、读侧判失效，用的必须是同一份。执行器就是这么引的。
import verification_verdict_provenance as verdict_provenance
# e2e 的两个子类与它们的字段名同样从执行侧借（``verification_ci_runner`` 是
# 判定 e2e 能不能跑的那一层）。**同一份常量、不写第二遍**：字段名漂一次，
# 生成器写的 ``e2e_kind`` 就再也认不出来。
from verification_ci_runner import (
    E2E_KIND_BROWSER,
    E2E_KIND_COMMAND,
    E2E_KIND_FIELD,
    E2E_METHOD,
    ENTRY_COMMAND_FIELD,
)
# 2026-11-09（PRD 缺陷三 / 验收标准 3）：计划目录下的框架日志一律有上限。
# 轮次验证日志有**两个**写者 —— persistence 写 per-VP 的那半，
# orchestrator 的 group log 写 group 级的那半 —— 而文件的上限只由写者
# 决定：两个写者里少一个带轮转，整个文件就是无上限的。两个写者走同一个
# ``append_bounded_line``，共用同一把 per-path 锁，所以不会互相撕裂。
from bounded_log import append_bounded_line
from verification_persistence import VerificationPersistenceManager
from verification_profile import ExecutionProfileGenerator
from verification_split import SplitDecision
from verification_subagent import (
    DEFAULT_FAILURE_CLASS,
    DEFAULT_FAILURE_CLASS_SOURCE,
    DETERMINISTIC_FAILURE_CLASS_SOURCE,
    INFRA_FAILURE_CLASS,
    VERDICT_UNKNOWN,
    VerificationSubAgent,
    Verdict,
)
from verification_buckets import (
    BUCKET_COMPLETED,
    BUCKET_FAILED,
    BUCKET_SKIPPED,
    blocked_reason,
    bucket_for_status,
)
# 2026-11-09（VP-049）：判定用的两个模块（子 agent / 执行器）与方法表必须
# 来自**同一轮**解析出来的那一份 —— 也就是**被测树**里的那份，而不是这个
# 长驻进程自己 import 到的副本。解析规则见 ``verification_harness_loader``
# 的模块文档；本模块只负责"接线"：每轮解析一次、构造点用解析出来的那份、
# 出处落盘。
from verification_harness_loader import (
    RESOLUTION_PROJECT,
    LoadedHarness,
    harness_module_path,
    load_harness_modules,
)
# 同一套"出处"读法（文件哈希 / 仓库 HEAD）—— 回落时也要能说清"用的是
# harness 自己那份的哪个文件"。
from verification_ci_runner_loader import file_sha256, git_head_at
# 2026-11-05（改动面注入，缺陷 B 第 1 条后半）：生成器要判断"这次改动该生成
# 哪类 E2E"，前提是它知道**这次改动碰了哪些文件**。这个事实只存在于 plan
# 目录的 ``tasks.json``（``tasks[].files_to_modify``）里，由任务 8 的
# ``change_surface`` 解析成结构化的改动面。
#
# 改动面是**辅助输入**，不是门禁：读不到 / 解析失败时是空改动面而不是错误
# （``load_change_surface`` 自己吞掉这些情况），空改动面会让提示词逐字节
# 回到改动面注入之前的样子。
from change_surface import (
    KIND_ORDER,
    ChangeSurface,
    NO_FILE_CHANGES_SENTINEL,
    UNKNOWN_MODIFICATIONS_SENTINEL,
    load_change_surface,
)
from binary_freshness import (
    FreshnessReport,
    FreshnessCache,
    check_binary_freshness,
    rebuild_binary,
)
# 2026-11-01（轮级新鲜度预检）：重建的结果类型。模块级导入是安全的 ——
# ``binary_rebuild_agent`` 只依赖 ``binary_freshness`` 和标准库，与本模块
# 之间没有环。之所以要它：``_maybe_rebuild_before_service_start`` 现在**返回**
# 重建结果，轮级门禁要把它写进阻断报告。
from binary_rebuild_agent import RebuildResult
from prompts import (  # noqa: E402 — canonical home for the framework-shared
    # inline prompt constants (Phase C2, hoisted out of this module's
    # module top). Importing from the new ``prompts`` module instead
    # of defining the strings inline here is a single-source-of-truth
    # measure: the planning and judgment prompts are read directly by
    # :meth:`VerificationAgent.generate_verification_plan` and
    # :meth:`VerificationAgent.generate_verification_report`, and
    # keeping them in one place stops drift between the call sites.
    VERIFICATION_COMMAND_AUDIT_SYSTEM_PROMPT,
    VERIFICATION_JUDGMENT_SYSTEM_PROMPT,
    VERIFICATION_PLAN_SYSTEM_PROMPT,
)
# 2026-09-15: the bounded-command guard. It reads the same
# ``GENERATION_RULES`` constant the planning prompt interpolates, so the
# rule text the LLM sees and the rule the code enforces cannot drift.
from verification_command_guard import (
    annotate_plan as _annotate_command_plan,
    needs_semantic_review as _needs_semantic_review,
)
from verification_phases import (  # noqa: E402 — 两阶段验证（2026-09-16）
    normalize_plan_phases,
    is_final_gate as _is_final_gate,
    # 2026-11-09（判定/记账层）：关卡之间的先后（先 Nightly 后 E2E）从
    # 阶段模块借 —— **同一份常量、不写第二遍**：关卡顺序漂一次，记账层
    # 就会问错「谁挡着谁」。
    infer_phase_order as _infer_phase_order,
)
# 2026-09-18（D5）：全量关卡完整性护栏。D2/D4 补回了 Phase 2 两种关卡的
# 表达方式与提示词；这个护栏是"提示词说了但没人核对"的那层兜底 ——
# 项目里有 CI / E2E 入口却没有对应关卡时，把缺口喂回生成回路。
from verification_plan_completeness import (  # noqa: E402
    annotate_plan as _annotate_gate_completeness,
    detect_full_gate_entries,
    find_missing_gates,
    render_gap_feedback,
)
from verification_ac_coverage import (  # noqa: E402
    annotate_acceptance_gap as _annotate_acceptance_gap,
    find_uncovered_criteria,
    render_gap_feedback as render_acceptance_gap_feedback,
)
# 2026-11-05（VP 范围派生）：``covers_paths`` 的派生口径只写一遍 ——
# 文件所在的目录、去重保序、不跨目录合并，哨兵不是路径。范围的口径由
# :mod:`verification_round_scope` 说了算（它同时是复用判据那一侧的口径），
# 生成侧与判定侧因此不会分叉。
#
# 2026-11-05（轮次作用域记录）：同一模块还负责"这一轮相对上一轮改了什么"
# —— 本轮 HEAD、上一轮 HEAD、变更集（diff ∪ 脏文件）。复用判定要吃的
# ``changed`` 就是它算出来的，口径仍然只有这一处。
from verification_round_scope import (  # noqa: E402
    changed_files,
    covers_paths_for_files,
    current_head_sha,
    load_round_scope,
    normalise_prefix,
    record_round_scope,
)
# 2026-10-25（验证分支输入路径）：判定收敛在 ``plan_artifacts`` 里
# （纯函数、只读目录、每次重算），这里只消费结果。
#
# 2026-11-12（消费语义由来源决定）：分派的第一条件是**来源**
# （``resolve_plan_source()``），不是分支（``is_verification_branch()``）。
#
# 两个判据回答的是**两个不同的问题**，取值互相独立：
#
# * 来源（:func:`plan_artifacts.resolve_plan_source`）回答「验证轮该消费哪一份
#   计划」：计划书在 → ``REVIEWED``（真源是人审的计划书，机器计划是它的派生
#   物）；只有机器计划 → ``MACHINE_ONLY``（沿用既有的磁盘复用语义）；两者都
#   没有 → ``NONE``（走既有的 LLM Phase-1 生成路径）。
# * 分支（:func:`plan_artifacts.detect`）回答「这条 plan 走哪条路」。
#
# 用分支当第一条件时，**共存目录**（``tasks.json`` + ``verification-plan.md``）
# 会被判成开发分支，于是已审阅的那份计划落进开发复用路径：方法归一化把计划书
# 里人写的验证方法判成退休方法、范围按任务清单重算、增量评估把计划原子改写回
# 盘上 —— 审核过的东西在这一趟被换掉，而没有任何一步会告诉操作者。
from plan_artifacts import PlanSource, resolve_plan_source  # noqa: E402
# 2026-11-09（计划去重 R3）：验证计划**生成后、落盘前**跑一次重复检测 ——
# 有重复组就把报告写到计划目录里并 WARNING。检测是**只读**的：不改计划里
# 任何验证点的编号与内容，是否删除由人或后续任务决定。
#
# 判定在 :mod:`plan_dedup`（纯函数），落盘与开关在 :mod:`plan_dedup_report`
# —— 这里只消费那个写盘入口，不在这里重写判据。
from plan_dedup_report import write_verification_dedup_report  # noqa: E402
# 2026-10-23（工作树指纹）：依据核对读的是**活的**工作树。多个验证进程
# 可以共用同一个 worktree，读取 citations/checkpoints 期间可能有并发写入
# （"变异负控"）——那时核对读到的是一棵不属于这个 VP 的树。指纹让"树动过
# 了"这件事可判定。
#
# 模块级导入是刻意的：护栏要在 ``_apply_evidence_check`` 里对照本轮基线，
# 而测试要能 monkeypatch ``verification_agent.tree_mutated``。
#
# ``apply_to_verdict`` 同样在模块级绑定：轮次结束时要把挂起的核对重跑一遍，
# 那一步要能被打桩 —— 而打桩的位置有两个合理的选择（源模块
# ``verification_evidence`` 或本模块），见 ``_resolve_apply_to_verdict``。
from verification_evidence import (  # noqa: E402
    apply_to_verdict,
    stage_plan_artifacts,
    tree_fingerprint,
    tree_mutated,
)

# 2026-11-02（轮次结束隔离越权改动）：验证子 agent 本该只读被验证仓库。护栏
# 拦下的越界写会在 plan 目录里留下拒绝证据；轮次收尾据此把工作树里可能漏网
# 的越权改动存成 patch，并把树还原到基线。
#
# 两条导入都是**模块级**的，跟上面的 `base_drift` 同一个理由：测试要能
# monkeypatch 本模块上的名字（打在源模块上的桩打不中真正被调用的那一份）。
from verification_quarantine import quarantine_and_restore  # noqa: E402
from verification_write_guard import is_inside_tree, read_refusals  # noqa: E402

# 2026-11-05（mutation 账本接入判定）：树护栏在 post 阶段**测量到**「被验证
# 的树被动过」时，会先存证（patch）、再回滚、最后把这一轮发生过什么记进
# 账本 ``<plan>/.pdt/vp_write_scope/mutations/round-<n>/<vp>.jsonl``。
#
# 判定层要读这份账本：VP 改过它自己验证的树，它交回的 PASSED 是在一棵
# **它自己动过手脚**的树上给出的 —— 不可采信（arch 决策点 3，缺陷 A 第 3 条
# 后半）。拒绝账本（``refusals``）管的是「被拦下的写」，这份管的是「已经
# 发生过的改动」，两条证据各自改判自己的那部分。
from verification_tree_guard import read_mutations  # noqa: E402

# 2026-10-29（base drift 预检）：漂移检查走 ``base_drift`` **模块本身**
# —— ``base_drift.check_and_merge_base(...)``，而不是 ``from base_drift
# import check_and_merge_base``。绑定到本模块的名字会让源模块和本模块各
# 有一份函数：打在源模块上的桩再也打不中真正被调用的那一份，而桩正是这
# 条路径唯一的测试手段。
import base_drift  # noqa: E402

# 2026-10-29（base drift → repair 通道）：冲突修复任务落库走的是既有
# repair 通道的那扇门 —— ``PlanTaskRepository.add_task``。字段白名单、
# upsert 语义、初始 ``pending`` 状态都在那一个方法里；这里再写一份
# SQL 就等于多了一个写者，多了一份会漂移的规则。
#
# 模块级导入是刻意的：测试要能 monkeypatch
# ``PlanTaskRepository.add_task``（无论打在源模块还是本模块上）。
from state_machine.db.connection import open as _open_state_db  # noqa: E402
from state_machine.db.schema import migrate as _migrate_state_db  # noqa: E402
from state_machine.repositories.plan_task_repository import (  # noqa: E402
    ALLOWED_STATIC_TASK_FIELDS,
    PlanTaskRepository,
)

#: 导入那一刻的 ``apply_to_verdict``。留着它才能分辨"源模块被打桩了"和
#: "本模块的全局被打桩了"——两者都是合法的打桩位置。
_ORIGINAL_APPLY_TO_VERDICT = apply_to_verdict


def _resolve_apply_to_verdict():
    """The callable that re-runs an evidence check, resolved at call time.

    Resolving at call time (instead of binding once at import) is what
    lets a test stub the check through *either* module: the source
    (``verification_evidence.apply_to_verdict``) or this one
    (``verification_agent.apply_to_verdict``).  A stub on the source
    wins — that is where the real implementation lives — and a stub on
    this module is used when the source is untouched.

    Returns ``None`` when the source module cannot be imported at all;
    the caller then skips the check rather than guessing.
    """
    try:
        import verification_evidence
        live = getattr(verification_evidence, "apply_to_verdict", None)
    except Exception:  # pragma: no cover - defensive
        live = None
    if live is not None and live is not _ORIGINAL_APPLY_TO_VERDICT:
        return live
    return apply_to_verdict


#: The machine-readable signal a verification point's **missing definition**
#: carries (2026-10-24, VP-031).
#:
#: It is the name ``verification.failure_triage`` maps to
#: ``criterion_defect``: a verification point with an id but no criterion is
#: a broken criterion, not a broken deliverable. So it escalates to a human
#: and it does **not** become a repair task — reworking the deliverable can
#: never satisfy a criterion that was never written down.
VP_DEFINITION_MISSING_SIGNAL = "vp_definition_missing"


def vp_dispatch_gaps(
    vp: Any,
    definitions: Optional[Dict[str, Dict[str, Any]]] = None,
) -> List[str]:
    """Why this verification point must not be dispatched (empty = may dispatch).

    A verification point is judged against a **declared criterion**: an id, a
    title that says what is being asserted, and a method the framework can
    run.  A node that carries an id but none of those is not a verification
    point — it is a placeholder.  Dispatching it would have the framework
    **invent** a criterion: the plan-to-executor conversion defaults a
    missing method to ``code_review`` (see
    :meth:`Orchestrator._convert_plan_to_executor_schema`), so the empty
    shell would be sent to the coding tool, and a review of nothing produces
    nothing worth recording.

    That is exactly what happened to ``VP-031`` (2026-10-24): the round was
    cancelled while the dispatch was in flight, and the attempt was filed as
    FAILED — a broken criterion counted as a broken deliverable, and it
    produced a repair task for a criterion that never existed.

    ``definitions`` is the plan file's ``{vp_id: entry}`` map, and it is the
    **authority**: the id must be one the plan declares, and the plan's own
    entry is what says whether the criterion is complete.  ``None`` means
    "there is no plan on disk" — nothing to compare against, so every point
    would look undefined and the caller stands the guard down.

    The gaps are returned, never raised: the caller turns them into a BLOCKED
    verdict that names what is missing.
    """
    if not isinstance(vp, dict):
        return ["verification point is not an object"]
    gaps: List[str] = []
    vp_id = str(vp.get("id") or "").strip()
    if not vp_id:
        # Without an id there is nothing to look up — the point is not
        # a verification point at all, whatever else it carries.
        return ["verification point has no id"]
    if definitions is None:
        return gaps
    entry = definitions.get(vp_id)
    if entry is None:
        gaps.append(
            f"{vp_id} is not defined in verification_plan.json's "
            f"verification_points"
        )
        return gaps
    from verification_plan_delta import vp_definition_gaps
    gaps.extend(vp_definition_gaps(entry))
    return gaps


def persist_conflict_repair_task(
    plan_id: str,
    task: Dict[str, Any],
    *,
    db_path: Optional[Path] = None,
) -> bool:
    """Store one base-drift conflict repair task in ``state.db``.

    :func:`base_drift.build_conflict_repair_task` **builds** the task
    and stops there; this function **stores** it, through the very
    entry point the repair channel already uses —
    :meth:`PlanTaskRepository.add_task`.  Reusing that method is not a
    convenience: it is where the field allow-list is enforced, where
    the upsert on ``(plan_id, task_id)`` lives, and where the row's
    initial ``pending`` status is decided.  A second writer — raw SQL
    here — would own a second copy of those rules, and the executor's
    reconcile step reads the rows ``add_task`` wrote.

    The payload is narrowed to :data:`ALLOWED_STATIC_TASK_FIELDS`
    before the call, because ``add_task`` **rejects** a payload that
    carries a field it does not know — it does not filter it out.
    ``status`` is the classic offender: it belongs to
    ``update_task``'s runtime mirror, not to the static columns.

    ``db_path`` defaults to :func:`config_paths.resolve_state_db_path`
    — the one resolver the rest of the backend uses, so a test's
    ``PDT_STATE_DB_PATH`` redirect and the operator's live database
    resolve to the same path here as they do everywhere else.

    Returns ``True`` when the row was written, ``False`` on any
    failure.  A task that cannot be stored must not take the whole
    verification round down with it: the caller decides what a lost
    row means, this function only refuses to raise.

    **The row is read back before ``True`` is returned.**  A write is
    only a task when the executor can find it: a row that landed in a
    database nobody else opens, or on an id that already carries a
    terminal status, is not a task the executor will run — and a task
    id handed back for it is an **empty dispatch** (the executor finds
    an empty queue, reports "all tasks completed", and exits
    successfully).  So the write is verified, and a row that cannot be
    read back — or that is already terminal — is reported as a failure,
    exactly like a write that did not happen.

    2026-12-12: this is what the empty-dispatch incident came down to.
    The verification **worker** writes into its own sandbox copy of the
    state database (see ``routes.verification._worker_sandbox_db``), so
    the row was written and could be read back — but only in the file
    that was about to be thrown away.  The read-back here proves the row
    is in the database the caller named; it cannot prove that database
    is the one the *executor* reads.  That half of the guarantee is the
    parent's: the parent owns the authoritative database and writes the
    task there (``verification_loop._ensure_base_drift_repair_task``).
    """
    if not isinstance(task, dict):
        return False
    task_id = task.get("id")
    if not isinstance(task_id, str) or not task_id:
        return False
    static_payload = {
        key: value
        for key, value in task.items()
        if key in ALLOWED_STATIC_TASK_FIELDS
    }
    try:
        target = (
            Path(db_path) if db_path is not None else resolve_state_db_path()
        )
        conn = _open_state_db(target)
        try:
            _migrate_state_db(conn)
            PlanTaskRepository(conn).add_task(plan_id, static_payload)
        finally:
            conn.close()
    except Exception as exc:  # noqa: BLE001 — a lost row must not kill the round
        logger.warning(
            "[BaseDrift] conflict repair task %r for plan %r not persisted: %s",
            task_id,
            plan_id,
            exc,
        )
        return False
    # 写进去了 ≠ 那一行在那里。读回来确认它真的在、而且读得到、而且不是
    # 终态 —— 一行写进了没人会打开的库（或者一行早已终态的旧行），
    # 执行器都看不见它 / 不会捡起它，交出去仍然是空派单。
    stored = read_base_drift_merge_task(plan_id, task_id, db_path=target)
    if stored is None:
        logger.warning(
            "[BaseDrift] conflict repair task %r for plan %r was written "
            "but cannot be read back — it is not a task the executor can run",
            task_id,
            plan_id,
        )
        return False
    if str(stored.get("status") or "") in EXECUTOR_TERMINAL_TASK_STATUSES:
        logger.warning(
            "[BaseDrift] conflict repair task %r for plan %r landed on an "
            "already-terminal row — it is not a task the executor can run",
            task_id,
            plan_id,
        )
        return False
    return True


#: The statuses that mean a task is **over** for the base-drift
#: convergence guard.  Every other status — a queued task, a running
#: task, a failed task, a row whose status was never written — still
#: counts as unfinished.
#:
#: This is the guard's own vocabulary, NOT the executor's: the question
#: it answers is "is there still an OPEN merge task?" — and a failed
#: merge is not finished, it is unresolved (the conflict is still there
#: and still needs resolving), so re-dispatching it under a new id is
#: what the guard has to allow.  The executor's own set — the statuses
#: it will never schedule again — is
#: :data:`task_status.EXECUTOR_TERMINAL_TASK_STATUSES`, and the two are
#: used for two different questions.
#:
#: ``voided`` is here because a voided task **will never run again**:
#: its premise was revoked (a verification reset discarded the verdicts
#: it was generated from, or a human ran the ``obsolete`` delta action),
#: and the dispatcher treats it as unschedulable.  It is terminal for
#: the same reason ``superseded`` is terminal in
#: :data:`agent._TERMINAL_TASK_STATUSES` — there is nothing left to wait
#: for.  Leaving it out meant a plan that once had a voided base-drift
#: merge row could never write a new one: the guard read the voided row
#: as unfinished, the round got no task id, the loop stopped, and the
#: plan died in ``base_drift_conflicts`` every round, forever.
#:
#: ``failed`` is deliberately **not** here.  A failed merge is not a
#: finished merge: the conflict is still there and still needs
#: resolving, and re-dispatching it every round under a new id is
#: exactly the endless stream of tasks this guard exists to stop.
#: ``failed`` stays unfinished on purpose.
TERMINAL_TASK_STATUSES = frozenset({"completed", "skipped", "voided"})


#: How many base-drift merge tasks one plan may get before the plan is
#: allowed to give up on the conflict.
#:
#: The bound exists because both extremes are broken.  **Unbounded**
#: re-dispatch is the loop this module's guard was built to stop: every
#: round writes a *new* task id for the *same* conflict, so a conflict
#: nobody can resolve produces a fresh task forever and the plan never
#: converges — it just churns.  **No** re-dispatch at all is the other
#: extreme and is just as broken: one SIGTERM (or one executor crash)
#: between the merge's start and its end leaves a ``failed`` row behind,
#: the guard reads that row as "a merge is already in flight", the round
#: gets no task id, and the plan is dead in ``base_drift_conflicts``
#: forever with a conflict nobody is even asked to resolve.  That is
#: exactly what happened in the field on 2026-11-12.
#:
#: Three attempts is enough for the failures that are worth another try
#: (a transient executor crash, a base that moved again mid-merge) and
#: few enough that a genuinely unresolvable conflict stops burning
#: rounds.
MAX_BASE_DRIFT_MERGE_ATTEMPTS = 3


#: The statuses an unfinished base-drift merge task can have, in the
#: order they are looked at.  A task that is **running** outranks one
#: that is merely queued: if both exist, the running one is the one the
#: executor is working on, so that is the one to hand back.  A queued
#: one outranks a failed one: it is still going to run.  A failed one is
#: last — it is the only kind that does not get handed back.
_BASE_DRIFT_OPEN_STATUS_ORDER = ("in_progress", "pending", "failed")




def _read_plan_task_rows(
    plan_id: str,
    *,
    db_path: Optional[Path] = None,
) -> Tuple[Dict[str, Any], Optional[Exception]]:
    """Read the plan's task rows through the repository.

    One read path for everything that asks what this plan already owns:
    the convergence guard below and the id allocator in
    :meth:`Orchestrator._persist_base_drift_repair_task`.  The rows come
    from :meth:`PlanTaskRepository.load_all` — never from raw SQL here,
    so there is one place that knows the table's shape.

    Returns ``(rows, None)`` on success and ``({}, error)`` when the
    read failed.  Never raises: a read that fails is a warning, not a
    block (see :func:`has_open_base_drift_merge_task`).
    """
    plan = str(plan_id or "").strip()
    if not plan:
        return {}, None
    try:
        target = (
            Path(db_path) if db_path is not None else resolve_state_db_path()
        )
        conn = _open_state_db(target)
        try:
            _migrate_state_db(conn)
            rows = PlanTaskRepository(conn).load_all(plan)
        finally:
            conn.close()
    except Exception as exc:  # noqa: BLE001 — a failed read never blocks
        return {}, exc
    return dict(rows or {}), None


def find_open_base_drift_merge_task(
    plan_id: str,
    *,
    db_path: Optional[Path] = None,
) -> Optional[Tuple[str, str]]:
    """The plan's unfinished base-drift merge task — ``(task_id, status)``.

    This is the guard's answer with the *detail* attached: which task
    is open and what state it is in.  The guard
    (:func:`has_open_base_drift_merge_task`) only needs to know whether
    one exists; the writer
    (:meth:`Orchestrator._persist_base_drift_repair_task`) needs to know
    *which* one and *what state it is in*, because the two unfinished
    states want opposite things:

    * a task that is ``pending`` or ``in_progress`` is **alive** — it
      is queued or running, it *will* be dispatched, and the conflict it
      carries is being worked on.  Handing that task's id back to the
      loop is what keeps the plan moving: the executor already has the
      task, the loop just has to dispatch it again;
    * a task that is ``failed`` is **dead** — the executor is done with
      it and it will never run again, but the conflict it was written
      for is still there.  That one wants a *new* task, under a new id,
      with the number of attempts bounded.

    A plan can carry both (a running merge and an earlier failure of
    the same conflict).  The running one wins: it is the one the
    executor is working on, and handing it back is the least
    surprising thing to do.  So the pick is by status, not by row
    order: ``in_progress`` first, then ``pending``, then ``failed``.

    "Unfinished" means the same thing here as it means in the guard:
    any status that is not terminal (see
    :data:`TERMINAL_TASK_STATUSES`).  A row whose status was never
    written is unfinished too — it has not finished.

    The rows are read **per plan**: another plan's unfinished merge says
    nothing about this one.

    A query that fails is a warning, not a block: the answer is
    ``None`` — "this plan has no open merge task" — and the round
    continues as if there were no prior row.  Refusing to write a task
    because a *read* failed would strand the conflict with nobody to
    resolve it.

    ``db_path`` defaults to :func:`config_paths.resolve_state_db_path`
    — the one resolver the rest of the backend uses, so this read and
    the write that follows it reach the same database.
    """
    plan = str(plan_id or "").strip()
    if not plan:
        return None
    rows, error = _read_plan_task_rows(plan, db_path=db_path)
    if error is not None:
        logger.warning(
            "[base_drift] could not read the tasks of plan %r: %s", plan, error,
        )
        return None

    best: Optional[Tuple[str, str]] = None
    best_rank = -1
    for task_id, entry in rows.items():
        if not isinstance(entry, Mapping):
            continue
        if str(entry.get("failed_vp_id") or "") != base_drift.BASE_DRIFT_VP_ID:
            continue
        status = str(entry.get("status") or "").strip().lower()
        if status in TERMINAL_TASK_STATUSES:
            continue
        try:
            rank = _BASE_DRIFT_OPEN_STATUS_ORDER.index(status)
        except ValueError:
            # An unfinished status this module does not know by name.
            # It still counts as open (the guard has always said so),
            # and it is looked at after the three it knows.
            rank = len(_BASE_DRIFT_OPEN_STATUS_ORDER)
        if best_rank < 0 or rank < best_rank:
            best = (str(task_id), status)
            best_rank = rank
    return best


def read_base_drift_merge_task(
    plan_id: str,
    task_id: str,
    *,
    db_path: Optional[Path] = None,
) -> Optional[Dict[str, Any]]:
    """The row a base-drift merge task occupies — as the executor sees it.

    **Writing a task is not the same as the task being there.**  A row
    that was written into a database nobody else opens is invisible to
    the executor, and an executor that cannot see the row finds an empty
    queue, reports "all tasks completed", and exits successfully — a
    round that looks like it repaired something and repaired nothing.

    So the writer has to **read the row back** before it hands the id
    to anybody.  This function is that read: it goes through the same
    repository and the same resolver
    (:func:`config_paths.resolve_state_db_path`) as the write, so the
    answer it gives is the answer the executor's own reader gives.

    ``None`` when the row is not there, or when the read failed — both
    mean the same thing to the caller: **there is no task to dispatch**.

    ``db_path`` defaults to :func:`config_paths.resolve_state_db_path`
    — the one resolver the rest of the backend uses, so this read and
    the write it checks reach the same database.
    """
    plan = str(plan_id or "").strip()
    tid = str(task_id or "").strip()
    if not plan or not tid:
        return None
    target = Path(db_path) if db_path is not None else resolve_state_db_path()
    try:
        conn = _open_state_db(target)
        try:
            _migrate_state_db(conn)
            entry = PlanTaskRepository(conn).get_task(plan, tid)
        finally:
            conn.close()
    except Exception as exc:  # noqa: BLE001 — a failed read is not a task
        logger.warning(
            "[base_drift] could not read back the merge task %r of plan %r: %s",
            tid, plan, exc,
        )
        return None
    if not isinstance(entry, Mapping):
        return None
    return dict(entry)


def base_drift_merge_task_status(
    plan_id: str,
    task_id: str,
    *,
    db_path: Optional[Path] = None,
) -> Optional[str]:
    """The status of a base-drift merge task — ``None`` when there is none.

    A status of ``pending`` is the one that matters to the caller that
    asks whether the repair executor did anything: a task that is still
    ``pending`` after the executor exited was **never picked up**.  A
    task that is ``in_progress`` was picked up and did not finish; one
    that is ``failed`` was picked up and lost; one that is ``completed``
    was picked up and won.  Only the first is an executor that drained
    nothing.
    """
    row = read_base_drift_merge_task(plan_id, task_id, db_path=db_path)
    if row is None:
        return None
    return str(row.get("status") or "").strip().lower() or None


def count_base_drift_merge_tasks(
    plan_id: str,
    *,
    db_path: Optional[Path] = None,
) -> int:
    """How many base-drift merge tasks this plan has ever had.

    Every base-drift merge task of the plan counts, whatever its
    status: a completed one, a failed one, a running one.  The number
    is what bounds the retries — see
    :data:`MAX_BASE_DRIFT_MERGE_ATTEMPTS`.

    The rows are told apart the same way the guard tells them apart:
    by :attr:`base_drift.BASE_DRIFT_VP_ID`, the marker
    :func:`base_drift.build_conflict_repair_task` stamps on the task
    it builds.  That is a stable, structured marker — not a title
    string, which can be reworded by anything that touches the row.

    A read that fails is a warning, not a block: the answer is ``0``,
    which lets the round write a task.  Losing the count must not cost
    the plan its chance to resolve the conflict.
    """
    plan = str(plan_id or "").strip()
    if not plan:
        return 0
    rows, error = _read_plan_task_rows(plan, db_path=db_path)
    if error is not None:
        logger.warning(
            "[base_drift] could not count the base-drift tasks of plan %r: %s",
            plan,
            error,
        )
        return 0
    return sum(
        1
        for entry in rows.values()
        if isinstance(entry, Mapping)
        and str(entry.get("failed_vp_id") or "") == base_drift.BASE_DRIFT_VP_ID
    )


def has_open_base_drift_merge_task(
    plan_id: str,
    *,
    db_path: Optional[Path] = None,
) -> bool:
    """Does this plan already carry an unfinished base-drift merge task?

    A conflict becomes a merge task in **every** mode — the mode says
    what the *check* may do to the working tree, not what the round may
    write down — and the task's id carries the round number:
    ``repair-r<round>-<seq>``.  So a conflict that recurs writes a new
    row every round: ``repair-r3-01``, ``repair-r4-01``, ``repair-r5-01``
    …  A merge that keeps failing then never converges.  Each round
    finds a task it has never seen, dispatches it, fails, and the next
    round does the same under a fresh id.

    This function is the guard that closes that loop.  It reads the
    plan's own rows and answers the one question the writer has to ask
    *before* it writes: is there already a merge task for this plan that
    has not finished?

    The guard only answers the question — it does not decide what the
    writer does with the answer.  That decision lives in
    :meth:`Orchestrator._persist_base_drift_repair_task`, and it is the
    difference between "stop the plan" and "hand the work back to the
    executor": a plan that owns a merge task it can still run must not
    be stopped, because stopping it means the conflict is never
    resolved.

    * ``pending`` / ``in_progress`` / ``failed`` — the merge is **not**
      over.  A failed merge in particular is not a finished merge: the
      conflict is still there.  The guard reports it as open, and
      :meth:`Orchestrator._persist_base_drift_repair_task` decides what
      to do about it (hand an alive task back, or re-dispatch a dead one
      under a bounded number of attempts).
    * ``completed`` / ``skipped`` — the merge is over.  If the base
      moves again afterwards that is a *new* conflict, and it deserves
      a task of its own.
    * ``voided`` — the merge is over too, and for a stronger reason:
      the task was **cancelled** (its premise was revoked), so it will
      never run again and nobody is going to resolve that conflict
      through it.  A voided row is therefore a terminal state for this
      guard: the conflict that produced it is still live, and the round
      must be able to write a *new* task for it.  Reading a voided row
      as unfinished used to wedge the plan: the guard said "already in
      flight", the round got no task id, the loop stopped, and every
      round died in ``base_drift_conflicts`` without ever reaching the
      repair.
    * any other status — including an empty one — counts as unfinished.
      A row that has not reached a terminal state is not a finished
      task, and calling it one would let a stuck merge be replaced by
      an endless series of new ones.  ``failed`` in particular stays
      unfinished: a failed merge is not a finished merge, the conflict
      is still there.

    The rows are read **per plan**: another plan's unfinished merge says
    nothing about this one.

    A query that fails is a warning, not a block.  The round continues
    as if there were no prior row — refusing to write a task because a
    *read* failed would strand the conflict with nobody to resolve it,
    which is the very failure the mode gate used to cause.

    ``db_path`` defaults to :func:`config_paths.resolve_state_db_path`
    — the one resolver the rest of the backend uses, so this read and
    the write that follows it reach the same database.

    The answer is :func:`find_open_base_drift_merge_task`'s — this
    function is the yes/no view of it, and the two can never disagree.
    """
    return find_open_base_drift_merge_task(plan_id, db_path=db_path) is not None


def load_plan_task_ids(
    plan_id: str,
    *,
    db_path: Optional[Path] = None,
) -> List[str]:
    """The ids of every task row this plan already owns.

    The id allocator needs to see the plan's existing ids before it can
    hand out a number: ``plan_tasks`` is keyed on
    ``(plan_id, task_id)``, so a number that is already taken produces
    a row that is **born finished** — the upsert keeps the old row's
    runtime state — and the executor then skips the task as
    ``superseded`` without a word.

    A read that fails is a warning, not a block: the empty list means
    the allocator falls back to the first number of the round, exactly
    as it did before this function existed.  Losing the row would be
    worse than the collision it prevents.
    """
    plan = str(plan_id or "").strip()
    if not plan:
        return []
    rows, error = _read_plan_task_rows(plan, db_path=db_path)
    if error is not None:
        logger.warning(
            "[base_drift] could not read the task ids of plan %r: %s",
            plan, error,
        )
        return []
    return list(rows.keys())


class ApiTestSchemaViolation(RuntimeError):
    """A plan whose api_test VPs cannot be graded by the deterministic
    runner (a ``verification_api_runner`` violation) is not safe to
    persist or execute.

    Raised by :meth:`VerificationAgent.generate_verification_plan` both
    after the retry budget is exhausted with the same defect still in
    the plan, and on the disk-load path when the persisted plan was
    hand-edited or written by a runner whose vocabulary drifted from the
    canonical one.

    Why this is a hard gate rather than the "keep the least-bad plan"
    fallback the other violation families use: a service-reference
    violation or a missing Phase-2 gate still yields a *runnable* plan,
    whereas an ``api_test`` VP the runner cannot parse is guaranteed
    FAILED no matter what the live service does. Falling back would
    launder a plan defect into what looks like a product failure — the
    2026-09-26 plan's VP-007 sent no request at all for four consecutive
    rounds that way.

    Carries a structured ``violations`` list so callers and tests can
    inspect the offending VPs and their schema issues without re-walking
    the plan.
    """

    def __init__(
        self,
        message: str,
        *,
        violations: Optional[List[Dict[str, Any]]] = None,
    ) -> None:
        super().__init__(message)
        self.violations: List[Dict[str, Any]] = list(violations or [])


class VerificationBranchPlanError(RuntimeError):
    """验证分支的机器计划读不出来，或结构上不是一份计划。

    验证分支的验证点集合**不是**模型生成的：它是人工审核过的验证计划书
    （十章节契约）翻译出来的机器格式 JSON，并且在 ``/start`` 管线里与计划书
    逐条比对过（等价门禁）。所以验证回路对它的职责只有一件 ——
    **读出来并校验**。

    读不出来时唯一正确的动作是停下来报错。退回 LLM 重新生成等于把审核过
    的那批验证点换成一批谁都没审过的：报告里"验了什么"从此与审核时说的不
    是同一件事，而没有任何一步会告诉操作者这件事发生过。

    与 :class:`ApiTestSchemaViolation` 的分工：那一条管的是「计划读出来了，
    但里面的 ``api_test`` 验证点运行器认不出来」；这一条管的是「计划本身
    读不出来 / 不是一份计划」。
    """


# Boundary: the parent ``VerificationAgent`` does NOT directly import
# the ``subprocess`` module or invoke the non-JSON coding tool
# surface. Per-VP work is delegated to :class:`VerificationSubAgent.run`,
# which builds a temp settings.json with the 8-hook security net and
# drives the LLM inside its own self-heal loop. The parent only
# speaks the JSON-coding-tool surface for plan/report generation.


#: The scene every verification sub-agent dispatches through. Read from
#: one place so the width this module derives and the chain the
#: sub-agent walks are the same chain, and so a future scene change
#: cannot move one without the other.
VERIFICATION_SCENE = "verification"


def _verification_vp_capacity(
    scene: str = VERIFICATION_SCENE,
) -> Optional[int]:
    """How many VPs the verification scene's providers can serve right now.

    Derived, never written down. It is the sum of what each provider in
    ``scene``'s own chain can take — the operator's declared cap for that
    provider, scaled by the 5-hour budget it has left — which is the same
    arithmetic execution uses for its own pools and is read from the same
    ``quota_map`` (:func:`dynamic_provider_concurrency.fleet_capacity`).

    So it tracks the fleet. One provider declaring ten yields ten; two
    yielding ten each yield twenty; one down to 40% of its window yields
    four; one that has been shut loses its share rather than keeping a
    reservation, and when the whole chain is shut the answer is ``0`` —
    not the old figure, because ``0`` is what the meters say and any
    other number here would be the framework overruling them.

    ``None`` means *no bound is derivable*, which is a different fact
    from ``0``: it says the scene's chain could not be resolved at all —
    CC Switch unreachable, no tier matching, no live provider rows. That
    is a configuration failure the dispatch path already reports loudly
    (``SceneProviderUnavailable``), so it must not also be turned into a
    gate that admits nobody: a misrouted scene then hangs the plan
    silently instead of failing with the reason.

    Scope note (2026-10-13): the live verification round no longer calls
    this. ``run_full_verification`` builds no width at all — the provider
    slot pool decides per dispatch — so nothing derives a total to be a
    ceiling. What remains here serves the legacy per-group path
    (:meth:`Orchestrator.execute_verification_plan_async` →
    :meth:`Orchestrator._execute_group`), which is production-dead but
    still exercised by tests and e2e. Deleting that path was out of
    scope; deleting this reader with it would have taken the tests with
    it.

    Every read degrades rather than raises — an unreadable quota payload
    leaves every provider selectable (fail-open, the dispatch path's own
    rule), and an unresolvable chain yields ``None``.
    """
    try:
        from provider_routing import resolve_provider_chain
        chain = list(resolve_provider_chain(scene) or [])
    except Exception:
        chain = []
    if not chain:
        return None

    from dynamic_provider_concurrency import (
        fleet_capacity,
        get_shared_cooldown,
    )
    from provider_order import load_provider_5h_usage, load_provider_quota_map

    try:
        quota_map = load_provider_quota_map()
    except Exception:
        quota_map = {}
    try:
        usage_map = load_provider_5h_usage()
    except Exception:
        usage_map = {}

    try:
        return fleet_capacity(
            chain, usage_map, quota_map, cooldown=get_shared_cooldown()
        ).total
    except Exception:
        # A derivation that raises is not a width of zero, and must not
        # become one: it means "no bound derivable", i.e. the fallback.
        return None


class _VpCapacityGate:
    """A bound whose width is read from somewhere live, every time it binds.

    .. warning::
       **Not used by the live verification round** (2026-10-13). The live
       round builds no width and no gate: ``run_full_verification`` calls
       ``executor.run(max_parallel=0)`` and lets
       :func:`dynamic_provider_concurrency.acquire_provider_with_dynamic_capacity`
       decide per dispatch. This class survives only for the legacy
       per-group path (:meth:`Orchestrator._execute_group`), which is
       production-dead but still exercised by tests and e2e; deleting
       that path was out of scope for this change.

    ``asyncio.Semaphore`` takes its width once, at construction, and
    holds it for the life of the run. That is the right shape for a
    number an operator typed and the wrong shape for a number that
    describes what the providers are serving this second: a window that
    closes mid-round shrinks the fleet, and a window that opens grows
    it, and neither can be seen by an object that stopped asking.

    The queueing is the same as a semaphore's — one waiter admitted per
    release — with one addition. A waiter that is not released within
    ``recheck`` goes and asks the one process-wide quota watchdog for a
    fresh reading, because there is a kind of "full" no release will fix:
    every provider shut. That ask is single-flighted, so N verification
    points queued on the same closed window cost one request between
    them, the same way N dispatches do.

    ``width`` returning ``None`` means "nothing derivable" and the
    ``fallback`` decides; ``fallback`` returning ``None`` means no bound
    at all, which is how the plan-wide layer is optional.
    """

    def __init__(
        self,
        width: Callable[[], Optional[int]],
        fallback: Optional[Callable[[], Optional[int]]] = None,
        *,
        recheck_sec: Optional[float] = None,
    ) -> None:
        self._width = width
        self._fallback = fallback
        self._recheck_sec = recheck_sec
        self._in_flight = 0
        self._waiting = 0
        self._changed: Optional[asyncio.Event] = None

    # ----- the width --------------------------------------------------

    def capacity(self) -> Optional[int]:
        """The width right now; ``None`` means unbounded."""
        for reader in (self._width, self._fallback):
            if reader is None:
                continue
            try:
                value = reader()
            except Exception:
                continue
            if value is not None:
                return max(0, int(value))
        return None

    def _recheck_interval(self) -> float:
        if self._recheck_sec is not None:
            return self._recheck_sec
        from quota_watchdog import probe_interval_sec

        return probe_interval_sec()

    # ----- the queue --------------------------------------------------

    def _event(self) -> asyncio.Event:
        if self._changed is None:
            self._changed = asyncio.Event()
        return self._changed

    async def acquire(self) -> None:
        while True:
            event = self._event()
            # Cleared *before* the width is read, never after. A release
            # landing between the read and the clear would be erased by
            # the clear, and the waiter would sit out a full recheck on a
            # slot that had already come free.
            event.clear()
            width = self.capacity()
            if width is None or self._in_flight < width:
                self._in_flight += 1
                return

            self._waiting += 1
            try:
                try:
                    await asyncio.wait_for(
                        event.wait(), timeout=self._recheck_interval()
                    )
                    # A slot came back. Go round and take it; re-reading
                    # the width is what tells a wider fleet from a freed
                    # slot, and the two are the same case to a waiter.
                    continue
                except asyncio.TimeoutError:
                    pass
                # Nothing was released for the whole interval and there
                # is still no room, so the answer is not going to arrive
                # from a release: the fleet itself has nothing to give.
                # Ask the one watchdog — shared, so the whole queue asks
                # once between them.
                await self._refresh()
            finally:
                self._waiting -= 1

    def release(self) -> None:
        if self._in_flight > 0:
            self._in_flight -= 1
        if self._waiting:
            # One wake-up per release, like a semaphore: the waiter that
            # takes it re-reads the width itself, so waking more than one
            # would only repeat that read.
            self._event().set()

    async def _refresh(self) -> None:
        """Go and read the fleet again, on a worker thread.

        The read is a blocking HTTP call — ``urlopen`` — so asking for it
        inline would stall every other coroutine in the round for the
        length of the request: the other verification points, the
        orchestrator, the whole loop. Worse, it would stall them out of
        reaching the watchdog at the same moment, which is precisely the
        overlap the merge needs to collapse N asks into one. Handed to a
        thread, the ask joins whatever the dispatch workers are already
        doing against the same single reader.

        Never raises. A watchdog that cannot be reached costs this
        waiter one interval and nothing else.
        """
        try:
            from quota_watchdog import get_shared_quota_watchdog

            await asyncio.to_thread(get_shared_quota_watchdog().probe)
        except Exception:
            # Nothing to do but try again on the next interval; a
            # watchdog that cannot be reached must not take the queue
            # down with it.
            pass

    # ----- introspection ----------------------------------------------

    @property
    def in_flight(self) -> int:
        return self._in_flight

    @property
    def waiting(self) -> int:
        return self._waiting


def _plan_wide_vp_cap() -> Optional[int]:
    """Declared fleet ceiling on concurrently-running VPs, or ``None``.

    The plan-wide bound, read from what the operator *declared*: the sum
    of the per-provider caps in ``provider_capacity.yaml``
    (:func:`provider_capacity.configured_capacity_ceiling`).

    Its role changed when the per-group bound stopped being a written
    number. It used to be the only derived bound in the system, and it
    sat *under* a per-group ``parallelism_cap`` of four — so on a machine
    with one provider declaring twenty slots, the plan could run twenty
    verification points at once and the bound said nothing about it,
    while the per-group figure held the whole plan to four. That is the
    bottleneck this order was asked to remove, and leaving it in place
    would have rebuilt it one layer up: a declared ceiling is a sum over
    *rules*, which over-counts when two rules match one provider and
    under-counts a provider nobody wrote a rule for, so it is not the
    fleet the dispatch path will actually use.

    So it is the fallback, and only that, on the legacy per-group path.
    While a bound is derivable from the live scene
    (:func:`_verification_vp_capacity`) that number is both the plan's
    width and each group's — the same figure at two layers, which is
    what keeps the plan bound from becoming the new ceiling the
    per-group one just stopped being. This function answers for the case
    where nothing is derivable: the chain could not be resolved, so the
    declared capacity is the only fleet size on record.

    ``None`` when no capacity is configured either. Then there is no
    declared fleet size at all, and inventing one would put the same
    kind of hand-written number back — so the gate it feeds admits
    everyone, and the provider slot pool is what bounds the run. That is
    the same answer the live round gives unconditionally.

    2026-10-13: the operator's own ``parallelism_cap`` used to stand
    behind this one as a second fallback. It is gone, so an unresolvable
    chain on this legacy path now falls through to ``None`` (unbounded)
    rather than to a typed-in four. The live round was unaffected either
    way — it consults no width at all.
    """
    ceiling = provider_capacity.configured_capacity_ceiling()
    return ceiling if ceiling > 0 else None


def _plan_wide_bound(width: Optional[Callable[[], Optional[int]]] = None):
    """The plan-wide bound, as a gate that re-reads its width.

    A gate sized by the live scene (:func:`_verification_vp_capacity`)
    whenever the scene can be resolved, and by the declared ceiling
    (:func:`_plan_wide_vp_cap`) when it cannot. A width of ``None``
    everywhere means no plan-wide bound at all — the gate then admits
    every VP, which is the same as the shared no-op it replaced and needs
    no special case at the call site.
    """
    return _VpCapacityGate(
        width or _verification_vp_capacity,
        _plan_wide_vp_cap,
    )


# ---------------------------------------------------------------------------
# Verification Agent
# ---------------------------------------------------------------------------


def _log_phase_distribution(context: str, summary: dict) -> None:
    """打印两阶段分布（可审计）。

    ``missing_phase_order`` 是**审计线索**，不是分类依据：Phase 2 的 VP 若
    没写 ``phase_order``，顺序退回计划顺序，这时把 id 打出来，方便回溯
    门禁执行顺序究竟来自模型还是计划。阶段判定本身不做任何字符串推断。
    """
    print(
        f"[Verification] 阶段分布（{context}）："
        f"Phase 1 = {summary.get('phase1', 0)}, "
        f"Phase 2 = {summary.get('phase2', 0)}"
    )
    for gate in summary.get("gates", []):
        print(f"    · 关卡 {gate.get('id')}（phase_order="
              f"{gate.get('phase_order')}）")
    missing = summary.get("missing_phase_order") or []
    if missing:
        print(f"    ! 未标注 phase_order 的关卡：{', '.join(map(str, missing))}"
              "（按计划顺序执行）")


# 2026-10-11: cap on evidence handed to the Phase 3 judgment LLM.
# VP-016 round 4 shipped 7141 chars of evidence and the old 500-char
# cap cut it mid-sentence right before the conclusion the reporter
# needed. 8000 comfortably covers the observed worst case; anything
# beyond it is clipped — but *declared*, see ``_truncate_annotated``.
_MAX_PROMPT_EVIDENCE_CHARS = 8000


def _truncate_annotated(text: str, limit: int, label: str = "evidence") -> str:
    """Clip ``text`` to ``limit`` chars, declaring the cut when one happens.

    The point of the declaration is that a silent slice is
    indistinguishable from the whole thing: the reader cannot tell
    "that is all there was" from "that is the first N chars", so an
    LLM downstream reasons about a truncated fragment as if it were a
    complete argument and reports "I could not verify the FAILED
    conclusion because the text was cut" — the round then closes FAILED
    over a sentence about the harness's own output rather than about the
    code under test. Losing the tail is acceptable; losing the *fact*
    that the tail is missing is not, so the annotation states the
    original length too.
    """
    if len(text) <= limit:
        return text
    notice = (
        f"…[{label} 已截断，原长 {len(text)} 字符，"
        f"此处保留前 {limit}]"
    )
    return text[:limit] + notice


def _render_evidence_for_prompt(
    evidence: Any, limit: int = _MAX_PROMPT_EVIDENCE_CHARS
) -> str:
    """Render a VP ``evidence`` value as readable prompt text, bounded.

    ``evidence`` arrives in two shapes:

    * ``str`` — the legacy / executor path, already flattened;
    * ``dict`` — the sub-agent path, ``{"details": str, "raw": list[str]}``
      (see :meth:`Orchestrator._verdict_to_result`).

    ``str(dict)`` on the second shape renders a Python repr — escaped
    quotes, a leading ``{``, a trailing ``}'`` glued to the end of the
    text — which reads badly and is easy for a reporter to mis-parse.
    Here ``raw`` is listed one entry per line (those entries are the
    actual observations), falling back to ``details`` when ``raw`` is
    absent or empty. A ``list`` is joined the same way.

    The result is then passed through :func:`_truncate_annotated`, so
    the bound applies *after* rendering and the annotation reports the
    post-render length — the number the reader actually has to reason
    about.
    """
    rendered: str
    if isinstance(evidence, dict):
        raw = evidence.get("raw")
        if isinstance(raw, (list, tuple)) and raw:
            rendered = "\n".join(str(e) for e in raw)
        else:
            rendered = str(evidence.get("details") or "")
    elif isinstance(evidence, (list, tuple)):
        rendered = "\n".join(str(e) for e in evidence) if evidence else ""
    else:
        rendered = str(evidence or "")
    return _truncate_annotated(rendered, limit)


def _evidence_mapping(evidence: Any) -> Optional[Dict[str, Any]]:
    """A VP's recorded evidence as a mapping, or ``None``.

    The evidence reaches the report layer in two shapes: a **dict**
    (the verdict's own evidence) and a **string** (the Phase 2 envelope
    flattens it — see
    :meth:`Orchestrator._enrich_evidence_with_address`, which keeps the
    evidence a string because the judgment prompt slices it).  A string
    that is not JSON carries no machine-readable field, so it is
    ``None`` here rather than an empty mapping: "there is no evidence to
    read" and "the evidence is empty" are different facts, and only the
    first one may be treated as a missing verdict.
    """
    if isinstance(evidence, dict):
        return evidence
    if isinstance(evidence, str):
        text = evidence.strip()
        if not text:
            return None
        try:
            loaded = json.loads(text)
        except (json.JSONDecodeError, TypeError, ValueError):
            return None
        return loaded if isinstance(loaded, dict) else None
    return None


# ---------------------------------------------------------------------------
# 改动面 → 提示词（2026-11-05，缺陷 B 第 1 条后半）
# ---------------------------------------------------------------------------

#: 提示词里最多列出多少个改动文件。超过这个数量就只列前面这些，并写明还剩
#: 多少 —— 全量列出来会让提示词本身变成噪声，而前 50 个文件已经足够让生成器
#: 判断"这次改动属于哪一类"。
_MAX_PROMPT_SURFACE_FILES = 50


def _change_surface_kind_label(surface: Any) -> str:
    """改动面的分类标签（逗号分隔，顺序固定）。

    * 空分类集 → ``unknown``。"有改动但说不出是哪一类"必须看得见，不能留空
      —— 留空会被读成"没有分类信息"，而实际是"分类信息缺失"。
    * 已知分类按 ``KIND_ORDER``（frontend / framework / cli / backend / other）
      排列：``kinds`` 是无序集合，顺序不定就会让同一份改动面每次生成出不同
      的提示词。
    * 不在枚举里的分类追加在后面（按字典序），以免被悄悄丢掉。
    """
    kinds = frozenset(getattr(surface, "kinds", ()) or ())
    if not kinds:
        return "unknown"
    ordered = [kind for kind in KIND_ORDER if kind in kinds]
    extra = sorted(kind for kind in kinds if kind not in KIND_ORDER)
    return ", ".join(ordered + extra)


def _render_change_surface(surface: Optional[ChangeSurface]) -> str:
    """把改动面渲染成提示词里的 ``## 本次改动面`` 段。

    这段是**纯输入注入**：它告诉生成器"这次改动碰了哪些文件、属于哪一类、
    是否触及界面"，但**不规定** LLM 该产出什么形状的验证点 —— 那是
    :func:`_render_output_constraints` 的事（输出约束段）。

    空改动面（没有文件、没有分类、不触及界面）渲染成空字符串，调用方据此
    整段略去，于是老提示词逐字节不变 —— 既有生成路径的提示词不会因为这次
    改动而变形。
    """
    if surface is None:
        return ""
    files = tuple(getattr(surface, "files", ()) or ())
    kinds = frozenset(getattr(surface, "kinds", ()) or ())
    has_ui = bool(getattr(surface, "has_ui", False))
    if not files and not kinds and not has_ui:
        return ""

    lines = ["## 本次改动面"]
    listed = files[:_MAX_PROMPT_SURFACE_FILES]
    for path in listed:
        lines.append(f"- 文件：{path}")
    if len(files) > len(listed):
        lines.append(f"- (另有 {len(files) - len(listed)} 个)")
    lines.append(f"- 分类：{_change_surface_kind_label(surface)}")
    lines.append(f"- 触及界面：{'是' if has_ui else '否'}")
    return "\n".join(lines)


# ---------------------------------------------------------------------------
# VP 范围（``covers_paths``）
# ---------------------------------------------------------------------------
#
# 一条验证点能不能在下一轮复用上一轮的结论，取决于它声明的**范围**
# （``covers_paths``）。范围的口径是"宁宽勿窄"：偏宽只是多跑几条，偏窄会让
# 本不该复用的结论被复用。
#
# 因此范围的第一来源是**验证点自己声明的文件夹列表**（作者声明，归一化后
# 原样保留）；作者没声明时，才从它对应任务的 ``files_to_modify`` 派生
# （文件所在的目录前缀）作为兜底 —— VP 管的是一个功能点，任务可以拆得很
# 细，二者不是绑定关系。
#
# 派生口径在 :mod:`verification_round_scope`（``covers_paths_for_files``），
# 与复用判据那一侧共用同一份实现：去重保序、不跨目录合并、哨兵不是路径。

#: "这不是文件路径"的哨兵值 —— 提示词里不显示它们（显示出来只会让生成器
#: 以为那是真路径）。
_TASK_FILE_SENTINELS = frozenset({
    UNKNOWN_MODIFICATIONS_SENTINEL,
    NO_FILE_CHANGES_SENTINEL,
})


def _load_task_rows(plan_dir: Any) -> List[Dict[str, Any]]:
    """读 plan 目录的 ``tasks.json``，返回任务行列表。

    读不到 / JSON 解析失败 → **空表**，不是错误：``covers_paths`` 是辅助
    事实，读不到时范围为空 → 那些验证点每轮重跑 —— 这是安全的一侧。

    读法只有一条：``verification_plan_delta.load_tasks``（那里已经知道
    ``tasks.json`` 的两种载荷形状），不在这里再写第二份 JSON 读取。
    """
    from verification_plan_delta import load_tasks

    try:
        return list(load_tasks(Path(plan_dir)))
    except (OSError, TypeError, ValueError):
        return []


def _authored_covers_paths(value: Any) -> List[str]:
    """验证点**自己声明**的范围 → 归一化且去重后的前缀列表。

    声明的形状是目录前缀的列表（``list[str]``）；裸字符串也认（当成单个
    前缀）。归一化的口径与读侧共用 :func:`normalise_prefix`（反斜杠转正
    斜杠、去掉尾斜杠与 ``./`` 前缀）—— 同一片代码因此只有一种写法。

    归一化后为空 → 这条验证点**没有声明**范围（调用方退回派生逻辑）。
    """
    if isinstance(value, str):
        raw: List[str] = [value]
    elif isinstance(value, (list, tuple)):
        raw = [item for item in value if isinstance(item, str)]
    else:
        raw = []
    normalised = normalise_prefix(raw)
    return list(normalised) if isinstance(normalised, tuple) else [normalised]


def _attach_covers_paths(
    plan: List[Dict[str, Any]],
    task_rows: Optional[List[Dict[str, Any]]],
    *,
    create_empty: bool = True,
) -> List[Dict[str, Any]]:
    """给每条验证点确定 ``covers_paths``（就地写回，返回同一个列表）。

    :param plan: 验证点列表。每条验证点可以自己声明 ``covers_paths``
        （它管的文件夹），也可以用 ``source_task_ids`` 声明它对应哪些任务。
    :param task_rows: 任务行列表（``id`` + ``files_to_modify``）。
    :param create_empty: 派生不出范围时，要不要**新建**一个空的
        ``covers_paths`` 键。

        * ``True``（生成路径）：计划是这一轮新建的，每条验证点都带着自己的
          范围（派生不出就是空列表）—— 计划的形状自洽，读侧不需要猜
          "这个键是缺了还是空的"。
        * ``False``（复用路径）：磁盘上那份计划是上一轮写下的，复用路径的
          既有契约是"只标注、不重问"，**不改写计划的结构**（见
          ``tests/unit/test_plan_completeness.py::test_reused_plan_gets_the_gap_annotated``）。
          派生不出范围时就不动那条验证点：读侧把"没有范围"当成"每轮重跑"
          （安全的一侧），不需要那个空键。

    优先级（三条，都往安全的一侧偏）：

    1. **验证点自己声明了非空 ``covers_paths`` → 保留它**，只做归一化与去重
       （:func:`_authored_covers_paths`），**不被**任务派生结果覆盖。
    2. 没有声明 / 声明为空 → 退回派生：范围 = 那些任务的
       ``files_to_modify`` 所在目录，去重保序，**不跨目录合并**
       （``backend/verification/`` 与 ``backend/tests/unit/`` 是两条，不会
       合并成 ``backend/``）。
    3. 两者都得不到范围 → 空（该验证点每轮重跑，安全的一侧）。

    为什么让作者自己声明范围
    ------------------------
    VP 是对一个**功能点**的黑盒综合验证，任务可以拆得很细 —— 一条 VP 常常
    横跨好几条任务，一条任务也可能涉及好几条 VP。VP 与任务**不是**绑定
    关系，范围因此不能只由任务派生。

    范围偏宽的代价只是多跑几条；范围偏窄的代价是**本不该复用的结论被
    复用** —— 那才是错的方向。所以口径是"宁宽勿窄"，作者声明的范围原样
    保留（只归一化），派生结果只在作者没声明时兜底。
    """
    files_by_task: Dict[str, List[str]] = {}
    for row in task_rows or []:
        if not isinstance(row, Mapping):
            continue
        task_id = str(row.get("id") or "").strip()
        if not task_id:
            continue
        declared = row.get("files_to_modify")
        if not isinstance(declared, (list, tuple)):
            declared = []
        files_by_task.setdefault(task_id, []).extend(
            item for item in declared if isinstance(item, str)
        )

    for vp in plan or []:
        if not isinstance(vp, dict):
            continue
        # 1. 作者自己声明的范围优先：保留它，只归一化去重。
        authored = _authored_covers_paths(vp.get("covers_paths"))
        if authored:
            vp["covers_paths"] = authored
            continue
        # 2. 没声明 → 从任务声明派生（兜底）。
        raw_ids = vp.get("source_task_ids")
        source_ids = (
            [str(item).strip() for item in raw_ids if isinstance(item, (str, int))]
            if isinstance(raw_ids, (list, tuple))
            else []
        )
        files: List[str] = []
        for task_id in source_ids:
            files.extend(files_by_task.get(task_id, ()))
        # 目录前缀写成"目录"的形状（带尾斜杠），与
        # ``verification_round_scope.SHARED_SURFACE_PREFIXES`` 里目录项的
        # 写法一致；读侧 ``normalise_prefix`` 会把尾斜杠归一化掉，两种写法
        # 都认。
        derived = [f"{prefix}/" for prefix in covers_paths_for_files(files)]
        if derived or create_empty or "covers_paths" in vp:
            vp["covers_paths"] = derived
    return plan


def _fill_covers_paths_from_text(
    points: Any,
    plan_dir: Any,
    *,
    task_rows: Optional[List[Dict[str, Any]]] = None,
    project_dir: Any = None,
) -> int:
    """给缺 / 空 ``covers_paths`` 的 VP 从文本明确点名的路径推断范围。

    2026-12-19：``create_empty=True``（生成路径）让每条 VP 都带着键，作者
    没声明、任务也派生不出时是空列表 —— 生成物「恰好声明了范围」才复用
    的旧口径于是让绝大多数 VP 每轮重跑。这里在 ``_attach_covers_paths``
    之后补一道**确定性文本推断**（:mod:`verification_scope_backfill`）：

    * 只补**缺键或值为空**的 VP；已有非空 ``covers_paths`` 一律不动
      （``fill_empty=True`` 的语义；存量回填默认的「已有键含空列表不动」
      由 ``fill_empty=False`` 保留）。
    * repo 布局来自 ``discover_repo_paths``；仓库根用 plan 的
      ``tasks.json`` 里的 ``project_dir``、显式 ``project_dir``，或从
      ``plan_dir`` 往上找 ``.git``（``resolve_plan_repo_root``，**不退回
      当前目录**）。拿不到仓库根 / 布局为空 → **不写**（空范围 = 每轮
      重跑，安全侧）。
    * 推断是辅助事实：任何异常都只记日志、不阻断计划生成 / 增量落盘。

    返回本次实际补上的 VP 条数。
    """
    if not isinstance(points, list) or not points:
        return 0
    try:
        from verification_scope_backfill import (
            backfill_plan_covers,
            discover_repo_paths,
            resolve_plan_repo_root,
        )

        repo_root = resolve_plan_repo_root(plan_dir, project_dir=project_dir)
        if repo_root is None:
            return 0
        repo_paths = discover_repo_paths(repo_root)
        if not repo_paths:
            return 0
        rows = task_rows if task_rows is not None else _load_task_rows(plan_dir)
        written = backfill_plan_covers(
            points, repo_paths, task_rows=rows, fill_empty=True,
        )
        return len(written)
    except Exception as exc:  # noqa: BLE001 — 推断失败绝不阻断主流程
        logger.warning(
            "[Verification] covers_paths text inference failed: %s", exc
        )
        return 0


def _render_task_catalog(task_rows: Optional[List[Dict[str, Any]]]) -> str:
    """把任务清单渲染成提示词里的 ``## 本次任务清单`` 段。

    这段是**纯输入注入**：它告诉生成器"这次要验的任务有哪些、id 是多少"，
    生成器据此在每条验证点上填 ``source_task_ids``（可选）。范围的**内容**
    由验证点自己声明 ``covers_paths``（见 :func:`_attach_covers_paths`），
    这段只提供派生兜底时需要的任务信息。

    没有任务行 → 空字符串，调用方据此整段略去，于是老提示词逐字节不变。
    """
    if not task_rows:
        return ""
    lines: List[str] = []
    for row in task_rows:
        if not isinstance(row, Mapping):
            continue
        task_id = str(row.get("id") or "").strip()
        if not task_id:
            continue
        title = str(row.get("title") or "").strip()
        declared = row.get("files_to_modify")
        files = [
            item for item in declared
            if isinstance(item, str) and item not in _TASK_FILE_SENTINELS
        ] if isinstance(declared, (list, tuple)) else []
        lines.append(
            f"- 任务 {task_id}｜{title}｜文件：{', '.join(files) or '（未声明）'}"
        )
    if not lines:
        return ""
    return "\n".join(["## 本次任务清单", *lines])


# ---------------------------------------------------------------------------
# ``ui_validation`` 按改动面裁剪（缺陷 B 第 2 条）
# ---------------------------------------------------------------------------

#: 计划顶层记录"这一轮的 ``ui_validation`` 验证点被裁掉了"的字段名。
UI_VALIDATION_SKIPPED_FIELD = "ui_validation_skipped"

#: 裁剪原因 —— 改动面里没有界面资源。
UI_VALIDATION_SKIP_REASON = "no_ui_surface"

#: 被裁剪的验证方法。**方法本身不退役**（它仍在 ``SUPPORTED_METHODS`` 里），
#: 只裁这一轮用不上的验证点。
_UI_VALIDATION_METHOD = "ui_validation"

#: 计划顶层记录"复用路径上 ``ci_entry`` 不合规"的字段名（2026-11-06）。
#:
#: 只标注、不阻断 —— 与 :class:`ApiTestSchemaViolation` 的强度**不同**，
#: 原因见 :meth:`Orchestrator._annotate_reused_ci_entry_violations`。
CI_ENTRY_VIOLATION_FIELD = "ci_entry_violations"

#: VP 级记录"这一条 VP 的 ``ci_entry`` 不合规"的字段名（2026-11-06）。
CI_ENTRY_ISSUES_FIELD = "ci_entry_issues"


def _render_ui_validation_skip_note(
    files: Tuple[str, ...], dropped_ids: List[str],
) -> str:
    """人话版裁剪说明：为什么裁了、裁了哪几条、检查了哪些文件。

    "被检查的文件"必须逐个列出来 —— 一句"检查了 1 个文件"没人能追。
    """
    return (
        f"本次改动不触及界面资源（已检查 {len(files)} 个改动文件："
        f"{'、'.join(files)}），因此裁掉了 {len(dropped_ids)} 条 "
        f"ui_validation 验证点（{'、'.join(dropped_ids)}）。"
        f"若本次改动其实触及界面，请检查任务声明的 files_to_modify "
        f"是否完整。"
    )


def _apply_ui_validation_policy(
    plan_data: Any, surface: Optional[ChangeSurface],
) -> Any:
    """按改动面裁掉本轮用不上的 ``ui_validation`` 验证点，并留下可读说明。

    为什么要有这一步
    ----------------
    纯后端改动本来不该生成 ``ui_validation``：它要起浏览器、要占机器，
    而这次改动连界面都没碰。任务 9 把改动面注进了提示词，但**提示词不是
    门禁** —— 规划 LLM 仍然可能为一次纯后端改动生成 ``ui_validation``。
    这条策略把那份过度产出**裁掉**，而不是让它在执行期白跑一轮。

    为什么"裁掉"必须留痕
    --------------------
    静默删掉一条验证点，等于"这轮少验了一件事"却没人知道。所以裁剪的同一
    份数据里写一条 ``ui_validation_skipped``：原因、被检查过的文件、被裁掉
    的验证点 id、一句人话。它跟计划一起落盘（写盘写的是整个 plan dict），
    操作者一眼能看到这一轮少了什么。

    三条边界
    --------
    * **改动面触及界面** → 一条都不删，也不写说明（没有裁剪就没有说明）；
    * **改动面未知**（读不到 ``tasks.json`` / 解析失败 / 全部任务用哨兵）
      → 一条都不删。**"没看见界面文件"不等于"确定没有界面"**：按后者裁
      会把 UI 验证静默关掉，而改动面本来就是辅助信息、不是门禁
      （见 :mod:`change_surface` 的模块 docstring："改动面未知"时下游
      按"无改动面"继续走）。空改动面的 ``has_ui`` 也是 ``False``，
      所以这里看的是**文件列表**，不是 ``has_ui`` 本身。
    * **只裁验证点，不动方法本身**：``ui_validation`` 仍是受支持的方法，
      只是这一轮的改动面用不上它。

    裁完如果 Phase 2 因此没有门禁，**这里不补验证点** —— 缺口交给既有的
    completeness 检查（``find_missing_gates``）去报。补一条等于替生成器
    猜一条"正确的"验证点，那是另一种越权。

    Args:
        plan_data: 计划 dict（就地裁剪并返回）。
        surface: 本次改动面。``None`` 视为未知（不裁）。

    Returns:
        同一个 ``plan_data``（就地裁剪 + 写说明）。
    """
    if not isinstance(plan_data, dict):
        return plan_data
    points = plan_data.get("verification_points")
    if not isinstance(points, list):
        return plan_data

    files = tuple(getattr(surface, "files", ()) or ()) if surface is not None else ()
    if surface is not None and bool(getattr(surface, "has_ui", False)):
        # 改动面触及界面：一条都不删。
        return plan_data
    if not files:
        # 改动面未知：没看过任何文件，推不出"这次改动没有界面" → 不裁。
        return plan_data

    kept: List[Any] = []
    dropped_ids: List[str] = []
    for vp in points:
        method = (
            str(vp.get("verification_method") or "").strip()
            if isinstance(vp, dict) else ""
        )
        if method == _UI_VALIDATION_METHOD:
            dropped_ids.append(str(vp.get("id", "")))
        else:
            kept.append(vp)

    if not dropped_ids:
        # 没有裁到东西 → 不写说明（说明是"裁剪的记录"，不是"策略运行过"）。
        return plan_data

    plan_data["verification_points"] = kept
    plan_data[UI_VALIDATION_SKIPPED_FIELD] = {
        "reason": UI_VALIDATION_SKIP_REASON,
        "method": _UI_VALIDATION_METHOD,
        "files_checked": len(files),
        "files": list(files),
        "dropped": dropped_ids,
        "detail": _render_ui_validation_skip_note(files, dropped_ids),
    }
    return plan_data


# ---------------------------------------------------------------------------
# 生成侧的输出约束 + 确定性归一化（2026-11-05，缺陷 B 第 1、3、4 条）
# ---------------------------------------------------------------------------

#: 提示词里"输出约束"段的标题。
OUTPUT_CONSTRAINTS_HEADING = "## 输出约束"

#: 标记"这条 e2e 两条腿都没有"的 VP 字段。
#:
#: 它**不是**"这条验证点作废"的意思 —— 这条 VP 原样保留（id 也不改），只是
#: 明确告诉下游"它既没有浏览器入口、也没有命令入口，判定依据是空的"。
INVALID_E2E_FIELD = "invalid_e2e"

#: e2e 验证点声明浏览器入口的字段。
TARGET_URL_FIELD = "target_url"


def _render_output_constraints(surface: Optional[ChangeSurface]) -> str:
    """把"计划必须长成什么样"渲染成提示词里的 ``## 输出约束`` 段。

    为什么要有这一段
    ----------------
    执行器早就支持 command 类 e2e（``e2e_kind`` + ``entry_command``）与成本闸
    （``cost``），但**能力存在 ≠ 能力被用上**：生成器不产出这些字段，那两套能力
    在真实计划里永远不会被触发。所以提示词必须把字段约定讲清楚 —— 提示词不是
    门禁（:func:`_apply_method_policy` 才是），但它是生成器唯一能看到"该长成
    什么样"的地方。

    随改动面变化的那一条
    --------------------
    * **改动面不触及界面** → 要求"至少一条 command 类 e2e 且 ``cost=none``"：
      纯后端 / 本地 CLI 的改动没有界面可验，端到端要走**命令**那条腿（框架直接
      执行、按退出码判定），而且它不该花 provider 配额。
    * **改动面触及界面** → 要求"``ui_validation`` 必须带 ``target_url``"：
      没有入口地址的界面验证点，框架连"去哪个页面"都不知道。

    空改动面（改动面未知）按"不触及界面"处理 —— 那条要求说的是**计划的形状**
    （至少有一条能跑的端到端验证），不是"这次改动没有界面"这个事实判断。
    """
    has_ui = (
        bool(getattr(surface, "has_ui", False))
        if surface is not None else False
    )

    lines = [
        OUTPUT_CONSTRAINTS_HEADING,
        "",
        "验证点的字段写法必须严格按下面的约定 —— 字段缺失会被判为计划不合规：",
        "",
        f"- `verification_method` 为 `{E2E_METHOD}` 的验证点必须写 "
        f"`{E2E_KIND_FIELD}`：",
        f"  - `{E2E_KIND_BROWSER}`：要带 `{TARGET_URL_FIELD}`，"
        "由子 agent 驱动真实浏览器；",
        f"  - `{E2E_KIND_COMMAND}`：要带 `{ENTRY_COMMAND_FIELD}`"
        "（一条在项目根目录下可直接执行的入口命令），"
        "由框架直接执行、按退出码判定，不起 LLM 子会话。",
        f"- 每条验证点都要写 `{COST_FIELD}`：`{COST_NONE}`"
        "（执行这条验证点不花 provider 配额）或 "
        f"`{COST_LLM_QUOTA}`"
        "（被验证的产品会真去调 provider；这类验证点默认不执行）。",
        "- `full_ci` 验证点的字段语义不变：仍是 `ci_entry` + "
        "`ci_timeout_seconds`，判定依据是整仓入口的退出码。",
    ]

    if has_ui:
        lines.append(
            "- 本次改动触及界面资源：每条 `ui_validation` 验证点都必须带 "
            "`target_url`（写成 `http://127.0.0.1:{{svc.<name>.port}}/<路径>` "
            "这样的占位符形式）。"
        )
    else:
        lines.append(
            f"- 本次改动不触及界面资源：验证计划里必须**至少有一条 "
            f"`{E2E_METHOD}` 验证点**，它的 `{E2E_KIND_FIELD}` 必须是 "
            f"`{E2E_KIND_COMMAND}`、带一条 `{ENTRY_COMMAND_FIELD}`，"
            f"`{COST_FIELD}` 必须是 `{COST_NONE}`。"
        )

    return "\n".join(lines)


def _normalize_vp_cost(vp: Dict[str, Any]) -> None:
    """成本声明归一化：缺省 → ``none``；显式声明的一律**原样保留**。

    显式声明不许被改写，尤其是 ``llm_quota`` —— 擅自把它降级成 ``none`` 等于
    悄悄放行一条要花钱的验证。执行器那边对看不懂的取值是保守处理的（按
    ``llm_quota`` 算），生成侧不必也不该替它"猜"一个取值。
    """
    declared = vp.get(COST_FIELD)
    if not isinstance(declared, str) or not declared.strip():
        vp[COST_FIELD] = COST_NONE


def _normalize_vp_e2e_kind(vp: Dict[str, Any]) -> bool:
    """e2e 子类归一化。返回 ``True`` 表示这条 e2e **两条腿都没有**。

    判定依据只有两条腿：**浏览器入口**（``target_url``）与**命令入口**
    （``entry_command``）。

    * 只有浏览器入口 → ``browser``；
    * 只有命令入口 → ``command``；
    * 两条都有 → **显式声明优先**（声明与证据自洽时框架才跑得起来；没声明就按
      浏览器那条腿读）；
    * 两条都没有 → **保留这条 VP**、标 ``invalid_e2e=True``、**不改写它的 id**，
      也**不替它伪造**一条 ``entry_command`` —— 缺口交给完整性检查去报。
    """
    target_url = str(vp.get(TARGET_URL_FIELD) or "").strip()
    entry_command = str(vp.get(ENTRY_COMMAND_FIELD) or "").strip()
    declared = str(vp.get(E2E_KIND_FIELD) or "").strip().lower()

    has_target = bool(target_url)
    has_entry = bool(entry_command)

    if has_target and not has_entry:
        kind = E2E_KIND_BROWSER
    elif has_entry and not has_target:
        kind = E2E_KIND_COMMAND
    elif has_target and has_entry:
        kind = (
            declared
            if declared in (E2E_KIND_BROWSER, E2E_KIND_COMMAND)
            else E2E_KIND_BROWSER
        )
    else:
        vp[INVALID_E2E_FIELD] = True
        return True

    vp[E2E_KIND_FIELD] = kind
    # 自己写的标记不留残骸：证据齐了就不该还挂着"invalid_e2e"。
    vp.pop(INVALID_E2E_FIELD, None)
    return False


def _apply_method_policy(
    plan_data: Any, surface: Optional[ChangeSurface],
) -> Any:
    """把生成结果里的验证方法字段归一化（e2e 子类 + 成本声明）。

    为什么要有这一步
    ----------------
    提示词说了不等于生成器照做 —— 规划 LLM 仍可能产出"没有 ``e2e_kind`` 的
    e2e"、"没写 ``cost``"的验证点。于是执行器那两套能力（command 类 e2e、
    成本闸）在真实计划里**永远不被触发**：判定依据是空的，或者成本永远读成
    缺省。这里做一次**确定性**归一化，让同一份生成结果每次落到同样的形状。

    三条边界
    --------
    * **只补形状，不补内容**：没有 ``entry_command`` 就标 ``invalid_e2e`` 交给
      完整性检查报缺口，**绝不伪造**一条入口命令（凭空造的命令等于替生成器
      猜一条"正确的"入口，那是另一种越权）。
    * **不改写 id**：验证点的身份不能因为归一化而变。
    * **不动 ``full_ci``**：整仓门禁的字段语义一个字都不改（``ci_entry`` /
      ``ci_timeout_seconds`` / 退出码契约），这里只**新增**成本字段。

    幂等
    ----
    连续调用两次结果一致，不产生重复的验证点 —— 它是就地归一化，不增不减。

    Args:
        plan_data: 计划 dict（就地归一化并返回）。
        surface: 本次改动面。**归一化规则本身不依赖它**（规则只看验证点自己
            带着什么证据），它只进日志，让"这条 e2e 缺入口"这条告警能说清
            是哪一次改动的问题。

    Returns:
        同一个 ``plan_data``（就地归一化）。
    """
    if not isinstance(plan_data, dict):
        return plan_data
    points = plan_data.get("verification_points")
    if not isinstance(points, list):
        return plan_data

    invalid: List[str] = []
    for vp in points:
        if not isinstance(vp, dict):
            continue
        _normalize_vp_cost(vp)
        method = str(vp.get("verification_method") or "").strip()
        if method != E2E_METHOD:
            continue
        if _normalize_vp_e2e_kind(vp):
            invalid.append(str(vp.get("id", "")))

    if invalid:
        logger.warning(
            "[Verification] %d e2e verification point(s) have neither a "
            "target_url nor an entry_command (%s) — marked %s; the "
            "completeness check will report the gap. No entry command is "
            "invented here. Change surface: %s",
            len(invalid),
            ", ".join(invalid),
            INVALID_E2E_FIELD,
            (
                _change_surface_kind_label(surface)
                if surface is not None else "unknown"
            ),
        )

    return plan_data


# ---------------------------------------------------------------------------
# Which ``service_manager`` does the spawn come from? (2026-10-24)
# ---------------------------------------------------------------------------


#: The two entry points the declared-services preflight needs from a
#: ``service_manager`` module.  A project module that does not offer both
#: is not usable here, and the loader falls back to the harness' copy.
_SERVICE_MANAGER_ENTRY_POINTS = ("ensure_services", "record_runtimes")


def _project_service_manager_path(project_dir: Any) -> Optional[Path]:
    """The project's own ``service_manager``, if it ships one.

    ``<project_dir>/backend/service_manager.py`` — the layout every
    ``backend/*.py`` module of this project family uses.
    """
    if not project_dir:
        return None
    try:
        candidate = Path(project_dir) / "backend" / "service_manager.py"
    except TypeError:
        return None
    return candidate if candidate.is_file() else None


def _load_service_manager(project_dir: Any = None) -> Any:
    """The ``service_manager`` module that belongs to *project_dir*.

    Why this exists
    ---------------
    A declared service's ``start_cmd`` runs the *project's* own code
    (``python -m backend.server``, with ``cwd`` inside the project), so
    the project is what a verification round is about.  The machinery
    that launches that code has to come from the same place: while the
    preflight called the **harness' own** ``service_manager``, a project
    that had fixed its spawn shape was still verified through the
    backend's *old* one — and the round failed for reasons that had
    nothing to do with the project.

    Resolution order:

      1. ``<project_dir>/backend/service_manager.py`` — the project's
         own module, loaded **from its path** (never from ``sys.path``,
         so the harness' copy cannot shadow it).
      2. The harness' own ``service_manager`` — the fallback, used when
         the project ships no such module or when loading it fails.

    The boundary this leaves behind
    -------------------------------
    The project's module does *flat* imports (``from credentials import
    ...``, ``from service_declaration import ...``, ``from
    service_freshness import ...``) — the convention every ``backend/*.py``
    module follows, and the reason ``backend/`` sits on ``sys.path``.
    Those names therefore resolve to the **harness'** copies, not to the
    project's.  That is acceptable as long as the shared constants stay
    in step (``credentials._FD_ENV_PREFIX``, ``service_freshness.
    PROTECTED_PORTS`` and the rest carry the same values in both trees),
    and it is spelled out here so it does not quietly become an implicit
    contract: if a project ever needs its *own* ``credentials``, the
    flat-import convention has to change first.

    Never raises — a project that cannot be loaded falls back to the
    harness' module rather than taking the round down.
    """
    path = _project_service_manager_path(project_dir)
    if path is None:
        import service_manager

        return service_manager

    try:
        import hashlib
        import importlib.util

        # A name that is not ``service_manager``: ``sys.modules`` already
        # holds the harness' module under that name, and shadowing it
        # would swap the harness' spawn machinery for the project's —
        # the exact confusion this loader exists to prevent.  The digest
        # keeps two projects apart when both are loaded in one process.
        digest = hashlib.sha1(str(path).encode("utf-8")).hexdigest()[:12]
        module_name = f"pdt_project_service_manager_{digest}"
        spec = importlib.util.spec_from_file_location(module_name, str(path))
        if spec is None or spec.loader is None:
            raise ImportError(f"no loader for {path}")
        module = importlib.util.module_from_spec(spec)
        # Registered while it executes, so a module that looks itself up
        # by ``__name__`` finds itself; removed again afterwards, so the
        # registry keeps describing the harness' own modules.
        sys.modules[module_name] = module
        try:
            spec.loader.exec_module(module)
        finally:
            sys.modules.pop(module_name, None)
        missing = [
            name for name in _SERVICE_MANAGER_ENTRY_POINTS
            if not hasattr(module, name)
        ]
        if missing:
            raise AttributeError(
                f"{path} does not offer {', '.join(missing)}"
            )
        return module
    except Exception as exc:  # noqa: BLE001 — a fallback, never a failure
        logger.warning(
            "[service_freshness] could not load the project's own "
            "service_manager (%s); falling back to the harness' copy: %s",
            path, exc,
        )
        import service_manager

        return service_manager


def _plan_scope_kwargs(ensure_services: Any, plan_dir: Any) -> Dict[str, Any]:
    """The round's **own** plan directory — for a manager that can take it.

    What this is for
    ----------------
    ``ensure_services`` reads the plan's ledger when it asks the
    ownership question: *is the holder of the declared port our own
    leftover?*  The plan's directory is what lets it read **that**
    ledger; without it the question falls back to a scan of the whole
    plans tree, which does not even hold this plan's ledger, and the
    round's own leftover is taken for a stranger's.

    Why this is not simply two more keyword arguments
    --------------------------------------------------
    The manager the round talks to is not always the harness' own:
    :func:`_load_service_manager` prefers the **project's** copy of
    ``service_manager``, and an older copy of that module was written
    before the manager knew about a plan's directory.  Handing such a
    manager an argument it does not accept raises ``TypeError`` — and
    the preflight swallows that ("preflight errored: … proceeding"), so
    the round goes on **without its services**.  That reads as a service
    that will not start, not as a version mismatch.

    So the argument is offered to a manager that can take it, and only
    to such a manager.  One that cannot is an older one, and it keeps
    the answer it has always given.

    Never raises: a callable whose signature cannot be read is taken at
    its word, and is called the way it was called before.
    """
    try:
        parameters = inspect.signature(ensure_services).parameters
    except (TypeError, ValueError):  # pragma: no cover — a C callable
        return {}
    if any(
        parameter.kind is inspect.Parameter.VAR_KEYWORD
        for parameter in parameters.values()
    ):
        return {"plan_dir": plan_dir, "plan_id": Path(plan_dir).name}
    kwargs: Dict[str, Any] = {}
    if "plan_dir" in parameters:
        kwargs["plan_dir"] = plan_dir
    if "plan_id" in parameters:
        kwargs["plan_id"] = Path(plan_dir).name
    return kwargs


# ---------------------------------------------------------------------------
# The plan's CI contract file — named by the tree under test (2026-11-06)
# ---------------------------------------------------------------------------
#
# The contract belongs to the tree under test: it is the tree's feature
# and the tree's file name.  A flat ``from ci_contract import
# CONTRACT_FILENAME`` resolves through ``sys.path`` — where the *harness'*
# copy sits — and in a harness that carries no ``ci_contract`` at all it
# raises ``ModuleNotFoundError``.  That import sat on the way into
# ``_run_full_ci_vp`` — one flat import away from taking the whole
# full-CI verification point down with it.

#: The contract file's name, as the framework names it.  It is the last
#: resort of :func:`_contract_filename`: a name that is only ever used
#: to *look for* a file, so a wrong guess costs a missing contract and
#: nothing else.
_DEFAULT_CONTRACT_FILENAME = "ci_contract.json"


def _tree_ci_contract_module(project_dir: Any) -> Any:
    """The tree under test's own ``ci_contract`` module — or ``None``.

    Loaded **from its path**, so the harness' copy cannot shadow it —
    the same convention as :func:`_load_service_manager`.
    """
    if not project_dir:
        return None
    try:
        path = Path(project_dir) / "backend" / "ci_contract.py"
    except TypeError:
        return None
    try:
        if not path.is_file():
            return None
    except OSError:
        return None
    try:
        import hashlib
        import importlib.util

        digest = hashlib.sha1(str(path).encode("utf-8")).hexdigest()[:12]
        module_name = f"pdt_project_ci_contract_{digest}"
        spec = importlib.util.spec_from_file_location(module_name, str(path))
        if spec is None or spec.loader is None:
            raise ImportError(f"no loader for {path}")
        module = importlib.util.module_from_spec(spec)
        sys.modules[module_name] = module
        try:
            spec.loader.exec_module(module)
        finally:
            sys.modules.pop(module_name, None)
        return module
    except Exception as exc:  # noqa: BLE001 — a fallback, never a failure
        logger.warning(
            "[ci_runner] could not load the tree under test's own "
            "ci_contract (%s); falling back: %s", path, exc,
        )
        return None


def _contract_filename(project_dir: Any = None, runner_module: Any = None) -> str:
    """The name of the plan's CI contract file.

    Resolution order:

      1. the runner that will judge — the runner reads the contract, so
         the runner names the file;
      2. the tree under test's own ``ci_contract`` module — the tree
         owns the contract, so the tree names the file;
      3. a flat import — the harness' own copy, when it has one;
      4. the framework's own name — a name that is only used to look for
         a file, so the worst a wrong guess costs is a missing contract.

    Never raises: the contract is optional, and a round must not die
    because a name could not be resolved.
    """
    name = getattr(runner_module, "CONTRACT_FILENAME", "")
    if name:
        return str(name)
    module = _tree_ci_contract_module(project_dir)
    if module is not None:
        name = getattr(module, "CONTRACT_FILENAME", "")
        if name:
            return str(name)
    try:
        from ci_contract import CONTRACT_FILENAME  # noqa: PLC0415

        return str(CONTRACT_FILENAME)
    except Exception:  # noqa: BLE001 — a name, never a verdict
        return _DEFAULT_CONTRACT_FILENAME

# ---------------------------------------------------------------------------
# Which ``verification_ci_runner`` runs the gate? (2026-11-04, VP-012)
# ---------------------------------------------------------------------------
#
# The 2026-11-04 round-4 failure repeated round 3's machine fact byte for
# byte — the very same ``ci_entry 引用的路径不存在：backend/.venv)`` — and
# differed only in the prose the judgment LLM wrote.  The loop therefore
# read one defect as two ("the root cause has evolved") and opened a
# root-cause task instead of a repair task.
#
# Why the same defect came back at all: the gate ran the **harness'**
# runner, not the project's.  ``backend/__init__.py`` puts the *server's*
# own ``backend/`` at ``sys.path[0]``, so the flat import
# ``from verification_ci_runner import run_ci_verification`` resolved to
# the checkout the long-running server had been started in — not to the
# tree under test.  The project's fix was never executed.
#
# This is the same boundary :func:`_load_service_manager` already draws
# ("the project's own module is loaded from its path, never from
# ``sys.path``"), applied to the gate runner.


#: The entry points the gate runner has to offer for the project's copy
#: to be usable.  A project module that does not offer both is not
#: usable here, and the loader falls back to the harness' copy.
_CI_RUNNER_ENTRY_POINTS = ("run_ci_verification", "validate_vp")


def _project_ci_runner_path(project_dir: Any) -> Optional[Path]:
    """The project's own ``verification_ci_runner``, if it ships one.

    ``<project_dir>/backend/verification_ci_runner.py`` — the layout every
    ``backend/*.py`` module of this project family uses.
    """
    if not project_dir:
        return None
    try:
        candidate = Path(project_dir) / "backend" / "verification_ci_runner.py"
    except TypeError:
        return None
    return candidate if candidate.is_file() else None


def _load_ci_runner(project_dir: Any = None) -> Any:
    """The ``verification_ci_runner`` module that belongs to *project_dir*.

    Why this exists
    ---------------
    The gate a verification round runs must be **the project's** gate:
    the round is about that tree, and a gate from another checkout
    grades a deliverable the round never looked at.  While the runner
    was imported by name, ``sys.path`` decided which copy ran — and
    ``sys.path[0]`` is the *server's* own ``backend/``, so the runner
    that ran was the one the server had been started with, whatever the
    round was about.  On 2026-11-04 that is exactly what happened: the
    tree under test carried the fix, the tree the server ran did not,
    and the round reported the old tree's verdict three rounds running.

    Resolution order:

      1. ``<project_dir>/backend/verification_ci_runner.py`` — the
         project's own module, loaded **from its path** (never from
         ``sys.path``, so the harness' copy cannot shadow it);
      2. The harness' own ``verification_ci_runner`` — the fallback, used
         when the project ships no such module or when loading it fails.

    The boundary this leaves behind
    -------------------------------
    The project's module does *flat* imports (``from bounded_subprocess
    import run_bounded``, ``from credentials import _FD_ENV_PREFIX``) —
    the convention every ``backend/*.py`` module follows, and the reason
    ``backend/`` sits on ``sys.path``.  Those names therefore resolve to
    the **harness'** copies, not to the project's.  That is acceptable as
    long as the shared constants stay in step, and it is spelled out
    here so it does not quietly become an implicit contract: if a
    project ever needs its *own* ``bounded_subprocess``, the flat-import
    convention has to change first.

    Never raises — a project that cannot be loaded falls back to the
    harness' module rather than taking the round down.
    """
    path = _project_ci_runner_path(project_dir)
    if path is None:
        import verification_ci_runner

        return verification_ci_runner

    try:
        import hashlib
        import importlib.util

        # A name that is not ``verification_ci_runner``: ``sys.modules``
        # already holds the harness' module under that name, and
        # shadowing it would swap the harness' runner for the project's
        # — the exact confusion this loader exists to prevent.  The
        # digest keeps two projects apart when both are loaded in one
        # process.
        digest = hashlib.sha1(str(path).encode("utf-8")).hexdigest()[:12]
        module_name = f"pdt_project_ci_runner_{digest}"
        spec = importlib.util.spec_from_file_location(module_name, str(path))
        if spec is None or spec.loader is None:
            raise ImportError(f"no loader for {path}")
        module = importlib.util.module_from_spec(spec)
        # Registered while it executes, so a module that looks itself up
        # by ``__name__`` finds itself; removed again afterwards, so the
        # registry keeps describing the harness' own modules.
        sys.modules[module_name] = module
        try:
            spec.loader.exec_module(module)
        finally:
            sys.modules.pop(module_name, None)
        missing = [
            name for name in _CI_RUNNER_ENTRY_POINTS
            if not hasattr(module, name)
        ]
        if missing:
            raise AttributeError(
                f"{path} does not offer {', '.join(missing)}"
            )
        return module
    except Exception as exc:  # noqa: BLE001 — a fallback, never a failure
        logger.warning(
            "[ci_runner] could not load the project's own "
            "verification_ci_runner (%s); falling back to the harness' "
            "copy: %s", path, exc,
        )
        import verification_ci_runner

        return verification_ci_runner


def _ci_runner_module_paths(project_dir: Any = None) -> List[str]:
    """The files this round's gate runner actually runs from.

    The freshness gate asks "is the code that is about to run the code
    under test?".  This is the answer to that question: the file the
    runner that will execute was loaded from.

    Empty when the project ships no runner of its own — then the
    harness' copy is the intended implementation and there is no
    provenance claim to check.
    """
    path = _project_ci_runner_path(project_dir)
    if path is None:
        return []
    module = _load_ci_runner(project_dir)
    actual = getattr(module, "__file__", None)
    return [str(actual)] if actual else []




# ---------------------------------------------------------------------------
# The round's service binding (2026-10-25, repair-r1-22)
# ---------------------------------------------------------------------------
#
# "Where does a request go" is decided **once**, by the ``ensure`` that
# produced the instance, and it is decided by an **object** — not by
# re-reading a map every time a plan is resolved.
#
# The distinction matters because the map is a *record*: anything that
# merges into it may rewrite it, and a rewritten map moves the address
# under a VP that is talking to a perfectly healthy instance.  The
# 2026-10-24 production round is what that looks like: the ensure
# produced port 58396, and the address a VP was later dispatched to
# was one the round had never verified.  Nothing in the log said how
# the address got there.
#
# So the round keeps a binding per service — the runtime object the
# ensure returned — and every VP's request is built from it.  The map
# is still written (it is the record of what happened); it just no
# longer decides where a request goes.


@dataclass
class _BoundService:
    """The service instance a declared service is bound to this round.

    ``runtime`` is the object the ``ensure`` returned — the binding is
    to *that instance*, not to a port number that some later step may
    re-derive.
    """

    name: str
    #: The port the bound instance listens on.
    port: int
    #: The pid behind it — the same port can be a different process
    #: after a restart, and "which process" is half of the identity.
    pid: Optional[int] = None
    #: The health URL of the bound instance.
    health_url: str = ""
    #: The **boot identity** of the instance: pid + process start
    #: epoch.  A pid alone cannot tell two runs of the same pid apart,
    #: and "the service was restarted" is exactly the question a log
    #: reader has to be able to answer.
    boot_id: str = ""
    #: The identity of the binding record itself.
    runtime_id: str = ""
    #: The runtime object the ensure returned.
    runtime: Any = None

    def to_dict(self) -> Dict[str, Any]:
        return {
            "service": self.name,
            "port": self.port,
            "pid": self.pid,
            "health_url": self.health_url,
            "boot_id": self.boot_id,
            "runtime_id": self.runtime_id,
        }


#: The hosts a locally started service listens on.  Only these are
#: retargeted: a URL that names another host is not this service's
#: address to rewrite.
_LOCAL_SERVICE_HOSTS = frozenset({"127.0.0.1", "localhost", "0.0.0.0", "::1"})


def _url_port(url: str) -> Optional[int]:
    """The port a URL names, or ``None`` when it names none."""
    try:
        parts = urlsplit(url)
    except ValueError:
        return None
    try:
        return parts.port
    except ValueError:
        return None


def _retarget_url_port(url: str, port: int) -> Optional[str]:
    """The same URL, pointed at *port*.

    ``None`` when the URL is not a local address — retargeting a
    remote URL would send the request to a host the round never
    started.
    """
    try:
        parts = urlsplit(url)
    except ValueError:
        return None
    host = (parts.hostname or "").lower()
    if host not in _LOCAL_SERVICE_HOSTS:
        return None
    if ":" in host and not host.startswith("["):
        host = f"[{host}]"
    userinfo = ""
    if "@" in parts.netloc:
        userinfo = parts.netloc.rsplit("@", 1)[0] + "@"
    netloc = f"{userinfo}{host}:{int(port)}"
    return urlunsplit(
        (parts.scheme, netloc, parts.path, parts.query, parts.fragment)
    )


# ---------------------------------------------------------------------------
# The address every VP's evidence records (2026-10-25, repair-r1-31)
# ---------------------------------------------------------------------------
#
# The production round pointed its ``api_test`` VPs at an address, and
# the evidence said exactly one thing about it: ``Errno 61``.  That is
# a transport's complaint — it is not an address, and it cannot answer
# the two questions a reader has:
#
#   * **which port** did the request go to?
#   * **which instance** was listening on that port — the one this
#     round's ``ensure`` started, or a stranger that took the port
#     behind the round's back?
#
# Without those two answers the round cannot tell a **product** defect
# from an **environment** defect.  The same ``Errno 61`` means "the
# service is down" when the port was the round's own instance, and
# "the request never reached the code under test" when it was not —
# and the report cannot tell those apart, so the repair loop repairs
# the wrong thing.
#
# So every VP's recorded evidence carries the address it was sent to.
# Two identities are recorded, and they are **not** the same question:
#
#   * ``boot_id`` — the boot identity of the instance the round's
#     ``ensure`` bound.  It is the expectation.
#   * ``answering_boot_id`` — the boot identity the *responder* says
#     it has (``/health/data``).  It is the observation.  When the
#     two differ, somebody else's instance answered.
#
# ``request_id`` is the round's own id: every VP of one round carries
# the same one, so "were these twelve failures the same address?" is
# a question the evidence can answer on its own.

# ---------------------------------------------------------------------------
# The instance behind the address (2026-10-26)
# ---------------------------------------------------------------------------
#
# The 02:25 round asked a port for a service and was refused; the port
# had been handed over to another instance while the round was running,
# and the round had no way to say so — it knew the address it aimed at
# and nothing about **who** was answering there.  The same round's
# ``ui_validation`` point was served on that very address minutes
# later, so the address was alive and the round's own reading of it
# was stale.
#
# The fix is a snapshot on **both** sides of every dispatch: the
# instance that was serving the address before the request, and the
# one serving it after.  A snapshot is four facts the service publishes
# about itself, so two snapshots can be compared field by field.

#: The four facts that identify the instance serving an address.  They
#: come from the ``instance`` block the service publishes about
#: itself, so they are that process's own statements, not the round's
#: guesses.
SERVING_SNAPSHOT_FIELDS = ("pid", "boot_id", "plans_dir", "state_db_inode")

#: The evidence names for the two sides of one dispatch.  They are part
#: of the address contract, so every VP's evidence carries them — a
#: field that is absent reads as "nobody looked".
SERVING_BEFORE_FIELD = "serving_before"
SERVING_AFTER_FIELD = "serving_after"

#: The round-level event: which instance served the round, and which
#: one is serving it now.  It is written to the plan's own log, so a
#: reader can tell that the round's address belonged to somebody else
#: by the end without reading the round's internals.
ROUND_INSTANCE_HANDOVER_EVENT = "round_instance_handover"

#: The address fields every VP's evidence carries.  Written in this
#: order, and always written — a field that is absent reads as "nobody
#: looked", which is not the same as "there was nothing there".
ADDRESS_EVIDENCE_FIELDS = (
    "requested_url",
    "resolved_port",
    "ensure_port",
    "pid",
    "boot_id",
    "attempt_no",
    "error_kind",
    "errno",
    "request_id",
    "answering_boot_id",
    SERVING_BEFORE_FIELD,
    SERVING_AFTER_FIELD,
)


def _instance_state_db_inode(instance: Any) -> Optional[int]:
    """The inode of the database the answering instance reads.

    The instance publishes the inode of **its own** database, and that
    is the authoritative number: the path it names may live somewhere
    this process cannot stat (another container, another mount).  The
    published inode is preferred; the path is only stat'ed when the
    instance did not publish one.
    """
    if not isinstance(instance, dict):
        return None
    published = instance.get("state_db_inode")
    if isinstance(published, int) and not isinstance(published, bool):
        return int(published)
    reported = str(instance.get("state_db_path") or "")
    if not reported:
        return None
    try:
        return int(Path(reported).stat().st_ino)
    except OSError:
        return None


def _serving_snapshot(instance: Any) -> Optional[Dict[str, Any]]:
    """The snapshot of the instance serving an address.

    ``None`` when the service does not identify itself: there is no
    instance to snapshot, and "nobody said" is not the same as
    "somebody else said".
    """
    if not isinstance(instance, dict):
        return None
    values = {
        "pid": instance.get("pid"),
        "boot_id": str(instance.get("boot_id") or ""),
        "plans_dir": str(instance.get("plans_dir") or ""),
        "state_db_inode": _instance_state_db_inode(instance),
    }
    # The contract's field list, in the contract's order — so two
    # snapshots can be compared field by field, and a reader that knows
    # the list finds every field where it expects it.
    return {field: values.get(field) for field in SERVING_SNAPSHOT_FIELDS}


def _serving_handover(
    before: Optional[Dict[str, Any]], after: Optional[Dict[str, Any]],
) -> bool:
    """Did the instance serving this address change hands?

    Three answers, and the third one is the careful one:

      * **both sides identify an instance** — the handover happened
        when the two snapshots differ;
      * **exactly one side identifies an instance** — the handover
        happened too: the instance either appeared or disappeared, and
        a request that crossed that boundary cannot be attributed to
        the instance the round started;
      * **neither side identifies an instance** — there was no instance
        to have changed hands.  "Not comparable" is not "wrong", and a
        service that publishes no ``instance`` block is never gated.
    """
    if before is None and after is None:
        return False
    if before is None or after is None:
        return True
    return before != after


#: The round's **instance epoch** — the identity of the instance whose
#: answers this round accepts.
#:
#: A round asks **one** instance a question.  When the process behind
#: the round's address dies and somebody else takes the port, the round
#: is no longer asking the instance it started: it is asking a
#: stranger, and the answer it gets is a statement about the stranger's
#: data.  The 2026-10-26 round was graded on exactly that: it never got
#: an HTTP answer at all, so it could not tell whether the criterion it
#: was verifying had been looked at.
#:
#: The epoch is the round's answer to "which instance is that?".  It is
#: established from the first successful read of ``/health/data`` — the
#: same road a verification point's request travels — and it is
#: compared before every dispatch after that.
INSTANCE_EPOCH_EVENT = "instance_epoch"

#: The conflict kind of an epoch change: the round asking a stranger.
#:
#: It is a contradiction of the same kind as a handover, so it is
#: handled by the same rule — the point is not a verdict about the
#: product, and it gets the round's one second look.
EPOCH_CHANGED_CONFLICT_KIND = "instance_epoch_changed"

#: Why a round was blocked: it could not say which instance it was
#: asking.
EPOCH_UNRESOLVED_ERROR_KIND = "instance_epoch_unresolved"


def _instance_epoch_token(instance: Any) -> str:
    """The comparable identity of an instance: its pid and its boot id.

    Two instances are the same instance when this token is the same.  An
    instance that publishes neither has **no** token: "nobody said" is
    not the same as "somebody else said", so such an instance is never
    treated as a different one.
    """
    if not isinstance(instance, dict):
        return ""
    pid = str(instance.get("pid") or "")
    boot_id = str(instance.get("boot_id") or "")
    if not pid and not boot_id:
        return ""
    return f"{pid}@{boot_id}"


def _mint_request_id(plan_id: str, round_number: int) -> str:
    """One id for a whole round — the thread every VP's evidence hangs on.

    The round's number is in it, so a reader can tell the rounds
    apart without the log; the random part is what makes two rounds of
    the same plan distinguishable even when they ran within the same
    second.
    """
    return f"{plan_id}-r{int(round_number)}-{uuid.uuid4().hex[:12]}"


# ---------------------------------------------------------------------------
# 把轮次告诉 runner（2026-11-09）
# ---------------------------------------------------------------------------
#
# 一个 VP 的产物目录是**跨轮复用**的：后一轮把前一轮的 ``ci_output.json``
# 覆盖掉，于是「这份取证属于哪一轮」就没有答案了（2026-11-08）。agent 知道
# 自己正在跑第几轮，所以轮次由它交给 runner —— runner 据此按轮次另存一份
# 副本，判定的语义一个字不改（``ci_output.json`` 仍然是 full_ci 的唯一判据）。
#
# 但项目可能自带一份 ``verification_ci_runner``（loader 优先用被测树里的那份），
# 而那份可能还没有 ``round_no`` 这个参数。用错参数会把该项目的每个 full_ci
# 都变成崩溃 —— 所以轮次只交给**接得住它**的 runner。


# ---------------------------------------------------------------------------
# Which copy judges this round (VP-049, 2026-11-09)
# ---------------------------------------------------------------------------
#
# 判定用的两个模块（子 agent / 执行器）与方法表必须来自**同一轮**解析出来的
# 那一份 —— 也就是**被测树**里的那份，而不是长驻进程自己 import 到的副本。
# 解析规则（候选路径 / 框架检出判定 / 加载纪律 / 回落）在
# :mod:`verification_harness_loader` 里；这里只有三个接线用的helper：回落时
# 用哪一份模块、回落时类从哪来、回落时方法表从哪来。
#
# 三条回落规则都指向**harness 自己那一份**，而且是**晚绑定**的：harness 的
# 副本是框架的**注入点**（框架的测试替换
# ``verification_agent.VerificationSubAgent``），早绑定会把那次替换悄悄
# 丢掉 —— 那是同一个坑的更安静的版本。


def _harness_own_module(module_name: str) -> Any:
    """The harness' own copy of ``module_name`` (``None`` when unusable)."""
    module = sys.modules.get(module_name)
    if module is not None:
        return module
    try:
        import importlib

        return importlib.import_module(module_name)
    except Exception:  # noqa: BLE001 - a fallback, never a failure
        logger.warning(
            "[harness_loader] the harness' own %s could not be imported",
            module_name, exc_info=True,
        )
        return None


def _late_bound(name: str) -> Any:
    """The harness' own class, bound **now** rather than at import time.

    Reading the module global at call time is what keeps the framework's
    injection point working: ``monkeypatch.setattr(verification_agent,
    "VerificationSubAgent", ...)`` swaps the name in this module's globals,
    and a fallback that resolved the class at import time would run the
    un-swapped one.
    """
    resolved = globals().get(name)
    if resolved is not None:
        return resolved
    module_name = (
        "verification_subagent"
        if name == "VerificationSubAgent"
        else "verification_executor"
    )
    module = _harness_own_module(module_name)
    resolved = getattr(module, name, None)
    if resolved is None:  # pragma: no cover - the module-level import binds it
        raise RuntimeError(
            f"the harness' own {name} is not available — the verification "
            f"round cannot construct one",
        )
    return resolved


def _harness_method_tables() -> Tuple[Tuple[str, ...], Tuple[str, ...]]:
    """The harness' own method table — the fallback vocabulary.

    A **empty** table would retire every verification point in the round
    ("this method does not exist"), which is a far worse outcome than
    falling back to the vocabulary the framework actually ships.
    """
    module = _harness_own_module("verification_subagent")
    supported = tuple(getattr(module, "SUPPORTED_METHODS", ()) or ())
    legacy = tuple(getattr(module, "LEGACY_METHODS", ()) or ())
    return supported, legacy


def _fallback_harness_modules(
    exc: Optional[BaseException] = None,
) -> LoadedHarness:
    """The harness' own copies — with the reason the resolution failed.

    Reached only when the loader itself raised (it never raises for a
    missing or broken tree: it falls back on its own).  The provenance
    says "harness" and carries the reason, so a reader can tell this
    apart from the loader's own fallback.
    """
    reason = (
        f"{type(exc).__name__}: {exc}" if exc is not None
        else "resolution failed"
    )
    modules = {
        "subagent": _harness_own_module("verification_subagent"),
        "executor": _harness_own_module("verification_executor"),
    }
    provenance: Dict[str, Any] = {}
    for key, module_name in (
        ("subagent", "verification_subagent"),
        ("executor", "verification_executor"),
    ):
        path = harness_module_path(module_name)
        provenance[key] = {
            "resolution": "harness",
            "module_path": str(path),
            "sha256": file_sha256(path),
            "git_head": git_head_at(path),
            "fallback_reason": reason,
        }
    return LoadedHarness(
        subagent_module=modules["subagent"],
        executor_module=modules["executor"],
        provenance={
            **provenance["subagent"],
            "subagent": provenance["subagent"],
            "executor": provenance["executor"],
            "fallback_reason": reason,
        },
    )


# ---------------------------------------------------------------------------
# A runtime that names no address (2026-10-25, repair-r1-29)
# ---------------------------------------------------------------------------
#
# ``service_manager._relocate_service`` gives up when it cannot place a
# service anywhere: the declared port is held by a process that is not
# the service, and the ports it tried are gone too.  The runtime it
# hands back still carries the **declared** port — the stranger's — and
# used to say so only in prose (``origin="failed"``).
#
# A reader that asks "is it ready?" and does not read the prose has an
# address in its hand.  So the failure is explicit: the runtime says
# ``unusable``, and every reader here refuses it.  The declared port is
# **not** a fallback for it — falling back to it would aim the round's
# VPs at the process squatting the port, which is how a round ends up
# graded on somebody else's server.


def _runtime_is_unusable(runtime: Any) -> bool:
    """Does the runtime say it names **no** address at all?

    Duck-typed on purpose: the runtime may come from the project's own
    copy of ``service_manager`` (see :func:`_load_service_manager`),
    which may predate the field — and then the runtime simply is not
    marked unusable, which is the behaviour of every earlier round.
    """
    return bool(getattr(runtime, "unusable", False))


def _runtime_is_usable(runtime: Any) -> bool:
    """May the runtime's port be used as an address?

    Only a runtime that is ready, is not a failure, is not marked
    unusable, and carries a port qualifies.  "Not ready yet" does not
    qualify either — but it is a different case, and the two are never
    conflated.
    """
    if runtime is None:
        return False
    if _runtime_is_unusable(runtime):
        return False
    if not getattr(runtime, "ready", False):
        return False
    if str(getattr(runtime, "origin", "") or "") == "failed":
        return False
    return bool(getattr(runtime, "port", None))


def _vp_service_names(vp: Dict[str, Any]) -> Set[str]:
    """The service names a VP names.

    Two ways, and both are honoured: ``uses_services`` (the plan's own
    list) and a ``{{svc.<name>.<field>}}`` placeholder in the VP's text.
    The placeholder is the one that matters for a service that could not
    be placed: the placeholder never resolved, and the unresolved text is
    itself the evidence that the VP needs that service.
    """
    names: Set[str] = set()
    uses = vp.get("uses_services")
    if isinstance(uses, list):
        for name in uses:
            names.add(str(name).lower())
    try:
        from service_declaration import iter_placeholders
    except Exception:  # pragma: no cover - defensive
        return names
    try:
        body = json.dumps(vp, ensure_ascii=False, default=str)
    except (TypeError, ValueError):  # pragma: no cover - defensive
        body = str(vp)
    for _raw, name, _field in iter_placeholders(body):
        names.add(str(name).lower())
    return names


# ---------------------------------------------------------------------------
# The adoption gates of a re-ensure's result (2026-10-25, repair-r1-24)
# ---------------------------------------------------------------------------
#
# The production round ended with its api_test pointing at
# 127.0.0.1:51725 — a port nothing had ever listened on, and one no log
# had ever recorded as a service's address.  There is only one way that
# address becomes a VP's request address: a re-ensure allocated it, wrote
# it into the runtime map **without a liveness probe**, and the plan's
# placeholders followed it there.
#
# So a re-ensure's result is adopted only after it has been *verified*:
# the runtime has to say the service is ready and carry a port, that port
# has to accept a TCP connection, and the service's health URL has to
# answer 200.  A result that fails any of the three is not adopted — the
# old map stands, the address does not move, and the VPs that need the
# service are BLOCKED (``service_unreachable``) instead of being sent to
# a port nobody serves.

#: How long the gate waits for the TCP connect it makes to the port a
#: re-ensure reported.
_REENSURE_CONNECT_TIMEOUT_SECONDS = 1.0

#: How long the gate waits for the health URL to answer.
_REENSURE_HEALTH_TIMEOUT_SECONDS = 3.0

#: The reason code a VP carries when the round could not reach the
#: service a re-ensure produced.  It is a **code**, not prose: a report
#: reader has to be able to match on it.
SERVICE_UNREACHABLE = "service_unreachable"

#: The reason code a VP carries when the round could not **place** the
#: service the VP needs: the declared port is held by a process that is
#: not the service, and no other port would do.  A **code**, not prose.
SERVICE_UNUSABLE = "service_unusable"


# ---------------------------------------------------------------------------
# The identity of the instance a request is about to reach (2026-10-25)
# ---------------------------------------------------------------------------
#
# "Something is listening on the port" and "the thing listening is the
# instance this round started" are two different questions, and the
# production round could not tell them apart: the address on the wire
# (51725) belonged to an instance the round had never started, and the
# verdict it produced said nothing about the plan it was supposed to
# be about.
#
# A liveness probe cannot answer that — a stranger answers a health URL
# just as well as the right instance does.  So the service is asked
# **who it is**: ``/health/data`` publishes an ``instance`` block about
# the answering process (the boot id minted when it started, the plans
# tree it serves, the state database it reads).  Three facts are
# compared before a request goes out:
#
#   * the **boot id** — the one this round's ``ensure`` recorded.  A
#     different boot id is a different process: something restarted the
#     service behind the round's back, or a stranger took the port;
#   * the **plans tree** — the instance must serve the tree this
#     round's plan lives in.  Another tree is another set of plans;
#   * the **state database's inode** — the same path with another
#     inode is another file, i.e. another data plane.  This is the
#     comparison the production round needed and could not make.
#
# Any of them failing means the request is **not** sent: a verdict
# about somebody else's instance is worse than no verdict at all.  The
# VP is BLOCKED with ``error_kind = service_instance_mismatch`` — never
# FAILED, which would say "the project answered wrong" about a project
# that was never asked — and the round log carries an event of the same
# name, with both sides of every comparison.

#: The ``error_kind`` a VP carries when the instance that answered is
#: **not** the instance this round started.  A **code**, not prose: a
#: report reader has to be able to match on it.
SERVICE_INSTANCE_MISMATCH = "service_instance_mismatch"


# ---------------------------------------------------------------------------
# The classification of a failed request (2026-10-25, repair-r1-26)
# ---------------------------------------------------------------------------
#
# The production round pointed twelve ``api_test`` VPs at an address
# nothing was serving.  All twelve died inside twenty-two seconds with
# the same ``URLError [Errno 61]`` and every one of them was written
# down as **FAILED** — twelve independent contract violations,
# according to the report.  There was exactly one event there: the
# environment was not serving.
#
# So a request that never got an answer is not a verdict about the
# product.  It is a verdict about the plumbing, and it says so:
# ``BLOCKED`` with ``error_kind = service_unreachable``, and the
# evidence keeps the two facts that make the claim checkable — the URL
# that was actually called and the errno the transport reported.
#
# A request that **did** get an answer (2xx or 4xx) keeps the old
# semantics: the assertions decide, and a violated assertion is
# FAILED.  The classification layer never re-judges a contract — it
# only separates "the service was not there" from "the service said
# no".

#: The ``error_kind`` a VP carries when its request never reached the
#: service.  A **code**, not prose: a report reader has to be able to
#: match on it.
ENVIRONMENT_ERROR_KIND = SERVICE_UNREACHABLE

#: The round-level marker for "the environment took this round out".
#: The round is re-run by the upper layer; it is not repaired.
ENVIRONMENT_BLOCKED = "environment_blocked"

#: The event a round writes when the environment blocked it.
ROUND_BLOCKED_EVENT = "verification_round_blocked"

#: The ``stop_reason`` a round carries when the **round-level**
#: binary-freshness preflight could not make the working tree fresh.
#:
#: A stale artefact is a fact about the tree the round is about to
#: verify, not about the deliverable: every VP that ran against it
#: would have been grading yesterday's code, and each one would have
#: said so on its own — N independent failures about a problem that was
#: never the product's.  So the round stops **before** it dispatches
#: anything and says so in one code: the environment took this round
#: out, and the repair chain must not read the empty verdict as a
#: broken deliverable.
BINARY_FRESHNESS_PREFLIGHT_ERROR_KIND = "binary_freshness_preflight_failed"

#: The transport failures that mean "the service was never reached".
#: A refused connection, a name that does not resolve, a socket that
#: died before a response — these are statements about the
#: **environment**.  The evidence for each of them is the transport's
#: own words, which is what the api runner leaves in
#: ``evidence["error"]``.
_TRANSPORT_FAILURE_MARKERS = (
    "urlerror",
    "connectionrefused",
    "connection refused",
    "gaierror",
    "name or service not known",
    "nodename nor servname",
    "temporary failure in name resolution",
    "connectionreseterror",
    "connection reset by peer",
    "remote end closed connection",
    "brokenpipeerror",
)

#: A timeout is **not** one of them, on purpose.  A timeout means the
#: request was sent and no answer came back in time: the service may
#: be up and simply too slow, which can be a real product defect (a
#: slow endpoint).  Hiding it behind "the environment" would silently
#: stop the repair path from ever seeing it.  A timeout therefore keeps
#: the verdict it has always had.
_TIMEOUT_MARKERS = ("timed out", "timeout")


def _errno_from_error(text: str) -> Optional[int]:
    """The errno the transport reported, if it reported one.

    ``[Errno 61]`` → ``61``; ``[Errno -2]`` → ``-2``.  ``None`` when
    the transport named no errno — the evidence then carries the
    message alone, which is still enough to say *what* happened.
    """
    match = re.search(r"Errno\s+(-?\d+)", text or "")
    if match is None:
        return None
    try:
        return int(match.group(1))
    except ValueError:  # pragma: no cover - the regex only matches digits
        return None


def _is_transport_failure(error_text: str) -> bool:
    """Is *error_text* the transport saying "the service was not there"?"""
    if not error_text:
        return False
    lowered = error_text.lower()
    if any(marker in lowered for marker in _TIMEOUT_MARKERS):
        return False
    return any(marker in lowered for marker in _TRANSPORT_FAILURE_MARKERS)


#: The reason code a VP carries when the service behind the port is
#: serving **another data plane** than the one this round recorded: the
#: instance was replaced, or the state database it reads is another
#: file.  The request is never sent — a verdict about somebody else's
#: data is worse than no verdict — and the block has to say **why** in
#: a code the accounting layer can match on, not in prose.
SERVICE_DATA_PLANE_MISMATCH = "service_data_plane_mismatch"


#: The reason codes that mean "the environment stopped this, not the
#: product".  ``service_unreachable`` is the per-point code the
#: classification layer writes; ``environment_blocked`` is the round's
#: own code, written when one refused connection takes the whole round
#: out; ``service_data_plane_mismatch`` is the per-point code for a
#: service that serves another database than the round's fixture.
ENVIRONMENT_REASON_CODES = frozenset({
    SERVICE_UNREACHABLE, ENVIRONMENT_BLOCKED, SERVICE_DATA_PLANE_MISMATCH,
})


def _result_evidence(result: Any) -> Dict[str, Any]:
    """One result's evidence as a dict.

    The evidence travels as a **string** on the legacy
    ``execution_results`` envelope (the Phase 3 judgment prompt slices
    it), so every reader has to parse it before it can ask a question
    of it.  Evidence that is not JSON is not evidence this module can
    read — it comes back as an empty dict rather than raising.
    """
    if not isinstance(result, dict):
        return {}
    evidence = result.get("evidence")
    if isinstance(evidence, dict):
        return evidence
    if isinstance(evidence, str):
        text = evidence.strip()
        if not text:
            return {}
        try:
            loaded = json.loads(text)
        except (json.JSONDecodeError, TypeError, ValueError):
            return {}
        return loaded if isinstance(loaded, dict) else {}
    return {}


#: The key the grader writes its failed assertions under, in the evidence
#: blob.  ``verification_api_runner`` produces it; the report entry is
#: where it has to **land** (see :func:`_failed_assertions_of`).
_FAILED_ASSERTIONS_FIELD = "assertions_failed"


def _failed_assertions_of(result: Any) -> Optional[List[str]]:
    """The failed assertions one result carries — the grader's own payload.

    2026-10-29 (VP-030, root-cause report ``root-cause-VP-030.md``, R0):
    the payload has to reach the report entry **as a field**.  It used to
    live only inside the evidence blob, so the failure's fingerprint had
    nothing to hash but the prose around it — and prose is rewritten from
    one round to the next.  That is how "the root cause moved" came to
    mean "the report was worded differently".

    ``None`` means "this result carries no payload", which is **not** the
    same as "nothing failed": one says *we do not know*, the other says
    *we know, and nothing failed*.
    """
    value = _result_evidence(result).get(_FAILED_ASSERTIONS_FIELD)
    if value is None:
        return None
    if isinstance(value, str):
        return [value]
    if isinstance(value, (list, tuple)):
        return [str(item) for item in value]
    return [str(value)]


def _result_serving_handover(result: Any) -> bool:
    """Did the address change hands during the look that produced *result*?

    The answer is in the result's own evidence — the two snapshots the
    dispatch took around the request.  A result that carries no
    snapshot at all (an older entry, a point that never reached a
    service) has no handover to report.
    """
    evidence = _result_evidence(result)
    before = evidence.get(SERVING_BEFORE_FIELD)
    after = evidence.get(SERVING_AFTER_FIELD)
    if not isinstance(before, dict) and not isinstance(after, dict):
        return False
    return _serving_handover(before, after)


def _environment_block_reason_code(result: Any) -> str:
    """The reason code that says the environment stopped this result.

    The **per-point** code wins over the round's own.  A round that was
    blocked as a whole rewrites every result's ``reason_code`` to
    ``environment_blocked`` — and a point that genuinely failed (the
    product answered and broke the contract) must not be re-read as
    "the environment stopped it" just because it sat in that round.
    ``original_reason_code`` is where the per-point code is kept.
    """
    evidence = _result_evidence(result)
    if "original_reason_code" in evidence:
        code = evidence.get("original_reason_code")
    else:
        code = evidence.get("reason_code") or evidence.get("error_kind")
    return str(code or "")


def _failed_case_ids_from_evidence(evidence: Any) -> List[str]:
    """The ids of the cases that failed, read out of the gate's evidence.

    The gate writes them under ``failed_cases`` — the machine-written
    identity of the failing set.  It also writes the raw per-case
    records under ``junit_failures`` (one record per failing case,
    carrying the phase, the node id, the kind and the first line); only
    the **node id** is the identity of the failure: the phase and the
    first line are prose, and prose changes from run to run.

    ``failed_cases`` is read first because it is the one key that means
    the same thing on **both** paths: the gate that ran (node ids) and
    the gate that never ran because the entry was rejected (the schema
    rule that fired).  The junit fallback stays for evidence written by
    an older runner, which knew only the junit key.

    2026-11-04: ``failure_identity`` is read **first**.  It is the
    runner's own statement of what broke, and it also covers the gate
    that never ran at all (rejected by the schema) — which has no
    junit report to offer.  The junit node ids are the fallback, so
    evidence written by earlier rounds keeps working.

    The set is deduplicated and sorted: the same case reported by two
    phases is one case, and a set is not a sequence.
    """
    if not isinstance(evidence, dict):
        return []
    machine_written = evidence.get("failed_cases")
    if isinstance(machine_written, (list, tuple)):
        ids = {
            str(item).strip() for item in machine_written
            if str(item).strip()
        }
        if ids:
            return sorted(ids)
    identity = evidence.get("failure_identity")
    if isinstance(identity, list):
        ids = {
            text for text in
            (str(item or "").strip() for item in identity)
            if text
        }
        if ids:
            return sorted(ids)
    failures = evidence.get("junit_failures")
    if not isinstance(failures, list):
        return []
    ids = set()
    for failure in failures:
        if not isinstance(failure, dict):
            continue
        node_id = str(failure.get("node_id") or "").strip()
        if node_id:
            ids.add(node_id)
    return sorted(ids)


def _is_environment_blocked_result(result: Any) -> bool:
    """Is this result a BLOCKED entry whose cause is the environment?

    The two halves have to agree: the status says the verdict was not
    a verdict about the product, and the reason code says **why**.
    A BLOCKED entry with no reason code (a stale binary, a retired
    method) is blocked for a different reason and is left alone.
    """
    if not isinstance(result, dict):
        return False
    if str(result.get("status") or "") != "BLOCKED":
        return False
    return _environment_block_reason_code(result) in ENVIRONMENT_REASON_CODES


def _entry_is_environment_blocked(entry: Any) -> bool:
    """Is this entry one the environment took out of the round?

    The **status is not consulted** here, and that is the whole point:
    the accounting layer rewrites a blocked entry's status before the
    round's verdict is derived, so a rule that read the status would
    read a blocked entry as an ordinary skip — and call the round
    green.  Two things say the environment stopped this entry instead:

      * the entry says so itself (``environment_blocked`` is True);
      * its evidence carries a reason code the environment owns.

    This is deliberately **not** :func:`_is_environment_blocked_result`:
    that one insists on the status being ``BLOCKED``, which is exactly
    the condition the accounting layer does not leave standing.
    """
    if not isinstance(entry, dict):
        return False
    if entry.get("environment_blocked") is True:
        return True
    evidence = _result_evidence(entry)
    return str(evidence.get("reason_code") or "") in ENVIRONMENT_REASON_CODES


def _entry_is_infrastructure_unresolved(entry: Any) -> bool:
    """Is this entry one the environment never let the round judge?

    The infra terminal (2026-11-03) is the report-side counterpart of
    the environment block: the point did not fail, it was **never
    asked** — its environment kept breaking until the cross-round
    retry budget ran out.

    It is read from the entry's own fields, the same way
    :func:`_entry_is_environment_blocked` reads the environment block:
    the marker itself (``infrastructure_unresolved``), the terminal it
    names (``failure_terminal``), or the reason code it writes.  The
    **status is not consulted** — the status says ``BLOCKED``, which
    on its own says nothing about *why*.
    """
    if not isinstance(entry, dict):
        return False
    from verification.failure_triage import INFRA_UNRESOLVED_TERMINAL

    if entry.get("infrastructure_unresolved") is True:
        return True
    if str(entry.get("failure_terminal") or "") == INFRA_UNRESOLVED_TERMINAL:
        return True
    return str(entry.get("reason_code") or "") == INFRA_UNRESOLVED_TERMINAL


#: The verdict the CI gate writes when it ran out of budget and could
#: not decide (``verification_ci_runner.STATUS_INCONCLUSIVE``).  Spelled
#: here rather than imported so reading a report does not drag the CI
#: runner — and the subprocess machinery behind it — into this module's
#: import time (same reason as ``verification.orchestrator``).
STATUS_INCONCLUSIVE = "INCONCLUSIVE"


def _derive_overall_status(entries: Any, deviations: Any = None) -> str:
    """The round's verdict, derived from the round's entries.

    **One** derivation, two call sites: where the report is built, and
    where the environment-blocked entries are taken out of the failure
    statistics
    (:meth:`Orchestrator._exclude_environment_blocked_from_failures`).
    Both used to answer the same question with an ad-hoc branch of
    their own, and both read "otherwise" as ``PASSED`` — so a round
    that judged **nothing** (ten points passed, eleven skipped, two
    deferred) came back as a verdict about a product nobody asked.

    The order of the decision:

      * a FAILED entry          -> ``FAILED``
      * a PARTIAL entry         -> ``PARTIAL``
      * a requirement deviation -> ``PARTIAL``
      * a DEFERRED entry, an
        UNKNOWN entry, an
        environment-blocked one, an infra-unresolved one, or an
        INCONCLUSIVE one
                                 -> ``SKIPPED``
      * anything else           -> ``PASSED``

    An entry the round could not judge does not make the round red —
    it makes the round **unjudged**, and an unjudged round says
    ``SKIPPED``.  A plain ``SKIPPED`` is not that: it is a point the
    round did not need to ask, and it leaves the verdict alone.

    An UNKNOWN entry joins the unjudged tier for the same reason a
    DEFERRED entry does.  ``VERDICT_UNKNOWN`` is what the sub-agent
    writes when its answer was not a verdict at all: the point
    established **nothing** about the deliverable — it did not pass and
    it did not fail.  Filing such a point as FAILED would charge the
    deliverable for the sub-agent's own malfunction, and reading it as
    "otherwise" would count a point nobody judged as a point that
    passed.  It is read from the shared constant
    :data:`verification_subagent.VERDICT_UNKNOWN`, so the verdict has
    one spelling shared with the layer that writes it.

    The infra terminal (2026-11-03) joins the unjudged tier for the
    same reason a DEFERRED entry does: the point carries no verdict
    about the deliverable, because the product was never asked.  It is
    **not** the environment block — it says the environment kept
    breaking, not that one outage took the round out — and the two are
    read from different fields, so neither can be mistaken for the
    other.

    ``INCONCLUSIVE`` (2026-11-10) joins them too, for the same reason:
    a gate that ran out of budget did not decide anything, so the
    round did not judge that point.  A round that says ``PASSED``
    about a gate that could not decide is a verdict nobody earned.

    2026-12-12 (second review): a **requirement deviation** joins the
    ``PARTIAL`` tier.  A deviation says "this point does not do what
    the requirement asked" — it is a failure of the deliverable, and
    the orchestrator's own failure set has counted it as one since
    2026-09-08.  The derivation did not read them, so a round whose
    points all **passed** and which nevertheless deviated from the
    requirement came back as ``PASSED``: the report said the round was
    fine, and the repair path — which reads the same report — never
    ran.  The verdict is now the **one** truth about the round: a round
    with a deviation is not a passed round.

    A round with no entry at all stays ``PASSED``: a round with no
    verification point has no verdict to give, and that behaviour is
    out of scope here.  An entry that is not a dict, or that carries
    no status, takes part in no tier at all.

    Args:
        entries: The round's result entries.
        deviations: The round's requirement deviations (the report's
            ``requirement_deviations`` list).  ``None`` means "the
            caller knows of none" — the behaviour every caller had
            before this parameter existed.
    """
    if not isinstance(entries, (list, tuple)):
        return "PASSED"
    statuses: List[str] = []
    unjudged = False
    for entry in entries:
        if not isinstance(entry, dict):
            continue
        status = entry.get("status")
        if not status:
            continue
        statuses.append(str(status))
        if (
            str(status) == "DEFERRED"
            or str(status) == VERDICT_UNKNOWN
            or str(status) == STATUS_INCONCLUSIVE
            or _entry_is_environment_blocked(entry)
            or _entry_is_infrastructure_unresolved(entry)
        ):
            unjudged = True
    if any(status == "FAILED" for status in statuses):
        return "FAILED"
    if any(status == "PARTIAL" for status in statuses):
        return "PARTIAL"
    if _has_requirement_deviations(deviations):
        return "PARTIAL"
    if unjudged:
        return "SKIPPED"
    if statuses and not any(status == "PASSED" for status in statuses):
        # Nothing passed and nothing failed: every point was skipped.
        # A round where no point was judged is not a pass either — the
        # same reason DEFERRED does not make one.
        return "SKIPPED"
    return "PASSED"


def _drop_unasked_verdicts(
    report_data: Dict[str, Any], execution_results: Dict[str, Any],
) -> Tuple[Dict[str, Any], List[str]]:
    """Take the criteria the judgment layer invented out of the round's report.

    2026-12-15 (production incident — a plan whose verification round 3
    judged 56 points and passed all 56).
    The report it wrote
    said ``FAILED`` — and it carried **three more entries than the round
    judged**: VP-019, VP-026 and VP-027.  All three are criteria the plan
    had retired in round 1 (``obsolete: true``), and VP-027's entry was the
    *old* verdict from 2026-12-13 (a remote CI run that has been green
    since — the root cause was fixed afterwards and the case passes at
    HEAD).

    **Where they came from** — not the ledger:

    * the round's envelope (the account of what the round judged) held
      exactly 56 entries, none of them those three (``executor_facts.jsonl``
      — epoch 34, seq 4210 — ``verification_points`` 56 /
      ``execution_results`` 56, all ``PASSED``);
    * the round log has 56 ``vp_complete`` events and **no** execution
      event for any of the three;
    * the Phase-3 judgment layer runs as a coding agent with full tool
      access, so it read ``verification_plan.json`` (59 points, three of
      them marked obsolete) and the **previous** round's
      ``verification_report.json`` — which still listed VP-027 as FAILED —
      and wrote entries for three criteria this round never asked about.
      Its own evidence line says so, verbatim: ``verifier ledger
      (plans/.../verification_report.json#/verification_results/VP-027)``.

    The judgment layer may **judge** this round's results; it may not
    **add** criteria.  The round's ledger is the account of what the
    round judged, and a verdict about a criterion the round never asked
    about is not this round's evidence — it is a copy of an older file.
    Left in, one retired criterion's stale verdict decides the whole
    round: the derivation (:func:`_derive_overall_status`) reads the
    entries, sees a FAILED one, and calls the round FAILED — while every
    point the plan still asks for passed.

    So the entries the round never asked about are taken out here — before
    the verdict is derived, before the failure classes are backfilled,
    before anything downstream reads the report.  The dropped ids are
    handed back to the caller so the round can name them: the operator
    still sees that the judgment layer went looking for criteria it was
    not given.

    The same rule applies to the requirement deviations: a deviation about
    a criterion the round never asked about is not a deviation of this
    round's deliverable either.

    The scope is the round's own account of what it judged — the
    envelope's points **and** its results.  When that account is empty
    (no plan, no ledger) nothing is dropped: an unknown scope cannot
    tell an invented entry from a real one.

    Args:
        report_data: The judgment layer's report.  Mutated in place.
        execution_results: The round's execution envelope.

    Returns:
        ``(report_data, dropped_ids)`` — the report and the ids that were
        taken out of it (sorted, unique).
    """
    points = execution_results.get("verification_points") or []
    results = execution_results.get("execution_results") or []

    judged: Set[str] = set()

    def _add(entry: Any) -> None:
        """The ids an envelope entry speaks about.

        Three of them: the entry's own id, the clauses it was split into
        (a split parent's aggregation rolls the clauses up into the
        parent, and the per-clause deviation names the clause — not the
        parent), and the criteria the entry's own deviations name.
        """
        if not isinstance(entry, dict):
            return
        vp_id = str(entry.get("id") or "").strip()
        if vp_id:
            judged.add(vp_id)
        children = entry.get("child_results")
        if isinstance(children, (list, tuple)):
            for child in children:
                _add(child)
        deviations = entry.get("requirement_deviations")
        if isinstance(deviations, (list, tuple)):
            for deviation in deviations:
                if not isinstance(deviation, dict):
                    continue
                named = str(
                    deviation.get("verification_point_id") or ""
                ).strip()
                if named:
                    judged.add(named)

    for point in points:
        _add(point)
    for entry in results:
        _add(entry)
    for deviation in (execution_results.get("requirement_deviations") or []):
        _add({"id": deviation.get("verification_point_id")})

    if not judged:
        # The round's scope is unknown (no plan, no ledger): nothing can
        # be told apart from an invented entry.
        return report_data, []

    dropped: List[str] = []

    entries = report_data.get("verification_results")
    if isinstance(entries, list):
        kept: List[Dict[str, Any]] = []
        for entry in entries:
            if not isinstance(entry, dict):
                kept.append(entry)
                continue
            vp_id = str(entry.get("id") or "").strip()
            if vp_id and vp_id not in judged:
                dropped.append(vp_id)
                continue
            kept.append(entry)
        report_data["verification_results"] = kept

    deviations = report_data.get("requirement_deviations")
    if isinstance(deviations, list):
        kept_deviations: List[Dict[str, Any]] = []
        for deviation in deviations:
            if not isinstance(deviation, dict):
                kept_deviations.append(deviation)
                continue
            vp_id = str(
                deviation.get("verification_point_id") or ""
            ).strip()
            if vp_id and vp_id not in judged:
                dropped.append(vp_id)
                continue
            kept_deviations.append(deviation)
        report_data["requirement_deviations"] = kept_deviations

    return report_data, sorted(set(dropped))


def _has_requirement_deviations(deviations: Any) -> bool:
    """Does this list hold a requirement deviation?

    2026-12-12 (second review).  A deviation the report names with no
    point is not a deviation of anything, so it does not make the round
    partial; a deviation that names a point does.
    """
    if not isinstance(deviations, (list, tuple)):
        return False
    for deviation in deviations:
        if not isinstance(deviation, dict):
            continue
        if str(deviation.get("verification_point_id") or "").strip():
            return True
    return False


def _mark_infrastructure_unresolved(
    report_data: dict, vp_ids: Iterable[str],
) -> dict:
    """Mark the listed points as infra-unresolved terminals, in place.

    A point whose environment never let it be judged has **no verdict
    about the deliverable** — the product was never asked — so the
    report must say that in a word of its own.  The word is
    :data:`verification.failure_triage.INFRA_UNRESOLVED_TERMINAL`, and
    the entry carries it in three places a reader can reach:

      * ``status`` becomes ``BLOCKED`` — not ``FAILED``.  A FAILED
        entry is a verdict about the code, and this is not one;
      * ``failure_terminal`` / ``reason_code`` name the terminal, so
        the entry says *why* it was blocked;
      * ``failure_class`` is ``infra`` and its source is
        ``deterministic`` — the same two fields the failure-class
        layer reads, so the entry is counted as an environment failure
        and not as a broken deliverable.

    The round's verdict is re-derived afterwards
    (:func:`_derive_overall_status`), which makes the round
    **unjudged** — ``SKIPPED``.  A passing point elsewhere in the
    round does not turn it back into ``PASSED``: the round judged
    something it did not manage to judge.

    Only the listed points are touched.  A point that was not listed
    keeps every field it had, and a genuine failure keeps the round
    red — the marker must never swallow a real defect.

    The report is the only thing written: no database row, no schema,
    and no stop reason.  Stopping the chain is a different decision
    with a different vocabulary (see
    :data:`verification.failure_triage.INFRA_UNRESOLVED_TERMINAL`).

    Args:
        report_data: The verification report.  Mutated in place and
            returned, the way :meth:`Orchestrator._backfill_failure_classes`
            does it.
        vp_ids: The ids of the points that exhausted their infra
            budget.  An empty set is a no-op — including
            ``overall_status``, which is left exactly as it was.

    Returns:
        The report, with the listed entries marked.
    """
    from verification.failure_triage import INFRA_UNRESOLVED_TERMINAL

    if not isinstance(report_data, dict):
        return report_data
    entries = report_data.get("verification_results")
    if not isinstance(entries, list):
        return report_data
    if vp_ids is None:
        return report_data
    targets = {str(vp_id) for vp_id in vp_ids}
    if not targets:
        return report_data

    for entry in entries:
        if not isinstance(entry, dict):
            continue
        if str(entry.get("id") or "") not in targets:
            continue
        entry["status"] = "BLOCKED"
        entry["infrastructure_unresolved"] = True
        entry["failure_terminal"] = INFRA_UNRESOLVED_TERMINAL
        entry["reason_code"] = INFRA_UNRESOLVED_TERMINAL
        # The terminal *is* an environment failure — the point was
        # never judged because the environment kept breaking — so the
        # class is stated rather than inherited.  Leaving a stale
        # ``deliverable_defect`` next to an infra terminal would be
        # exactly the ambiguity this terminal exists to remove.
        entry["failure_class"] = INFRA_FAILURE_CLASS
        entry["failure_class_source"] = DETERMINISTIC_FAILURE_CLASS_SOURCE

    report_data["overall_status"] = _derive_overall_status(
        entries, report_data.get("requirement_deviations"),
    )
    return report_data


# ---------------------------------------------------------------------------
# The round's own evidence, checked against itself (2026-10-26)
# ---------------------------------------------------------------------------
#
# The 02:25 round held two facts that cannot both be true.  Twelve
# ``api_test`` points were refused the connection on port 64469 at
# 02:25:01 — every one of them with the transport's own ``URLError
# [Errno 61]``.  The ``ui_validation`` point verified **the same
# address** from 02:25:01 onwards for twelve minutes without a hitch,
# and the round's own probe answered 200 at 02:37:49.
#
# A refused connection and a served one cannot both be true of one
# address at one moment.  The framework took both at face value, so the
# twelve refusals were written down as twelve product defects.
#
# So the round now checks its own evidence before the report is built.  A
# connection-class failure whose address was **served** somewhere in the
# same round is not a verdict about the product: it is marked
# ``invalid_env`` and gets one more look — the service is re-ensured and
# the point is run again by the round's own dispatcher, under the same
# criteria.  What the second look says is what lands.
#
# The contradiction is written down as it is found
# (``round_evidence_conflict``), because a contradiction nobody can find
# afterwards is a contradiction that will be found again.

#: The status a verification point carries when the round's own evidence
#: contradicts its failure.  A **code**, not prose: a report reader has
#: to be able to match on it.
INVALID_ENV = "invalid_env"

#: The event a round writes when it finds its own evidence contradicting
#: itself.
ROUND_EVIDENCE_CONFLICT_EVENT = "round_evidence_conflict"


def _invalid_env_message(conflict: Dict[str, Any]) -> str:
    """The sentence that says "this is not a verdict about the product".

    Two kinds of contradiction say it, and they say it differently:

      * the address was **refused and served** in the same round — the
        round's own evidence disagrees with itself; and
      * the instance serving the address **changed hands** while the
        point was being verified — the answer cannot be attributed to
        the instance the round started.

    A third says it from the round's side: the round's **instance
    epoch** moved, so the answer was obtained under an epoch the round
    no longer holds.

    All end the same way: the point is given one more look before
    anything is written down about it.
    """
    if str(conflict.get("kind") or "") == "instance_handover":
        before = conflict.get(SERVING_BEFORE_FIELD) or {}
        after = conflict.get(SERVING_AFTER_FIELD) or {}
        return (
            f"{INVALID_ENV}: the instance serving "
            f"{conflict.get('url') or 'the address'} changed hands while "
            f"this point was being verified — boot "
            f"{before.get('boot_id') or '?'} before, boot "
            f"{after.get('boot_id') or '?'} after. The answer this point "
            f"got cannot be attributed to the instance the round started, "
            f"so it is not a verdict about the product; the point is "
            f"given one more look before anything is written down about it."
        )
    if str(conflict.get("kind") or "") == EPOCH_CHANGED_CONFLICT_KIND:
        before = conflict.get("epoch_before") or {}
        after = conflict.get("epoch_after") or {}
        return (
            f"{INVALID_ENV}: the round's instance epoch moved while this "
            f"point was being verified — boot "
            f"{before.get('boot_id') or '?'} before, boot "
            f"{after.get('boot_id') or '?'} after. The answer this point "
            f"got was obtained under an epoch the round no longer holds, "
            f"so it is not a verdict about the product; the point is "
            f"given one more look before anything is written down about it."
        )
    return (
        f"{INVALID_ENV}: the round's own evidence contradicts this "
        f"failure — {conflict.get('url') or 'the address'} was refused "
        f"here but was served for {conflict.get('succeeded_vp')} in the "
        f"same round. This is not a verdict about the product; the "
        f"point is given one more look before anything is written "
        f"down about it."
    )


def _url_origin(url: str) -> str:
    """The address a URL names, reduced to ``scheme://host:port``.

    Two URLs that name the same address are the same address, whatever
    path they carry: a refusal to ``/api/plans`` and a 200 from
    ``/health`` are two facts about one place, and one place cannot
    refuse one request and serve another at the same moment.
    """
    text = str(url or "").strip()
    if not text:
        return ""
    if "://" not in text:
        text = f"http://{text}"
    try:
        parts = urlsplit(text)
        host = parts.hostname or ""
        port = parts.port
    except ValueError:
        # A URL with a port that is not a number names no address.
        return ""
    if not host:
        return ""
    scheme = (parts.scheme or "http").lower()
    # The default port names the same address as no port at all.
    default_port = {"http": 80, "https": 443, "ws": 80, "wss": 443}.get(scheme)
    if port and port != default_port:
        return f"{scheme}://{host}:{port}"
    return f"{scheme}://{host}"


def _evidence_url(evidence: Dict[str, Any]) -> str:
    """The URL a piece of evidence says was called."""
    if not isinstance(evidence, dict):
        return ""
    request = evidence.get("request")
    if isinstance(request, dict):
        url = str(request.get("url") or "")
        if url:
            return url
    return str(evidence.get("url") or "")


def _vp_url(vp: Any) -> str:
    """The address a verification point declares it will talk to.

    The ``ui_validation`` point names its address in ``target_url``;
    the ``api_test`` point names it inside its ``request``.  Both are
    declarations the plan made, and both are what a reader checks the
    round's evidence against.
    """
    if not isinstance(vp, dict):
        return ""
    for key in ("target_url", "url"):
        url = str(vp.get(key) or "")
        if url:
            return url
    request = vp.get("request")
    if isinstance(request, dict):
        return str(request.get("url") or "")
    return ""


def _is_invalid_env_result(result: Any) -> bool:
    """Is this result one the round's own evidence contradicted?

    The status is the whole of the claim: ``invalid_env`` says the
    round could not judge this point, and says nothing about the
    product.
    """
    if not isinstance(result, dict):
        return False
    return str(result.get("status") or "") == INVALID_ENV


def _is_passed_result(result: Any) -> bool:
    """Did this point really pass?

    A round that was blocked as a whole rewrites every one of its
    results to BLOCKED and keeps the verdict each one really got in
    the evidence (``original_status``).  The witness is the **verdict**,
    not the rewrite: a point that really passed is still a point that
    passed, and it can still say that the address was served.

    This is the production shape: the round was blocked as a whole
    because twelve points were refused, and the one point that was
    served on the same address was rewritten to BLOCKED with it.  The
    two facts cannot both be true, and the point that was served is
    the one that says which of them is wrong.
    """
    if not isinstance(result, dict):
        return False
    if str(result.get("status") or "") == "PASSED":
        return True
    return str(_result_evidence(result).get("original_status") or "") == "PASSED"


def _result_is_connection_failure(result: Any) -> bool:
    """Did this result's request never reach the service?

    The rule the classification layer uses: the evidence must carry the
    transport's error and **no** ``status_code`` — a response came back
    iff the runner recorded one, and a response that came back means
    the transport reached the service and the assertions decided.
    """
    if not isinstance(result, dict):
        return False
    evidence = _result_evidence(result)
    if evidence.get("status_code") is not None:
        return False
    error_text = str(evidence.get("error") or "")
    if not error_text:
        error_text = str(result.get("actual_result") or "")
    return _is_transport_failure(error_text)


def _tcp_reachable(
    port: int,
    timeout: float = _REENSURE_CONNECT_TIMEOUT_SECONDS,
) -> bool:
    """Can a TCP connection be opened to *port* on the loopback?

    The fast answer to "is anything serving there".  It says nothing
    about *who* is serving — that is the health URL's job.
    """
    import socket

    try:
        with socket.create_connection(
            ("127.0.0.1", int(port)), timeout=timeout,
        ):
            return True
    except Exception:  # noqa: BLE001 - a refused connect is the answer
        return False


def _health_url_answers(
    url: str,
    timeout: float = _REENSURE_HEALTH_TIMEOUT_SECONDS,
) -> bool:
    """Does *url* answer **200** when asked with the request guard's header?

    The header is the one a VP's own request carries (:mod:`request_guard`),
    so the probe travels the same road the request will travel.
    """
    import urllib.error
    import urllib.request

    try:
        from request_guard import REQUEST_HEADER, REQUEST_HEADER_VALUE
    except Exception:  # pragma: no cover - defensive
        REQUEST_HEADER, REQUEST_HEADER_VALUE = "X-PDT-Request", "1"
    request = urllib.request.Request(url, method="GET")
    request.add_header(REQUEST_HEADER, REQUEST_HEADER_VALUE)
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            return int(response.status) == 200
    except urllib.error.HTTPError as exc:
        # A non-200 is an answer too — it just is not the answer the
        # health URL was supposed to give.
        return int(exc.code) == 200
    except Exception:  # noqa: BLE001 - a probe never raises
        return False


def _health_data_instance(
    port: int,
    timeout: float = _REENSURE_HEALTH_TIMEOUT_SECONDS,
) -> Optional[Dict[str, Any]]:
    """The ``instance`` block the service on *port* publishes about itself.

    ``None`` when the service does not answer, does not answer with
    JSON, or answers without an ``instance`` block — a service that
    does not identify itself cannot be compared with anything, so it is
    left alone rather than blocked.

    The block is the answering process's own fact sheet: the boot id
    minted when it started, the plans tree it serves, the state
    database it reads.  Every field is a fact about **that** process,
    so two answers can be compared field by field.
    """
    import urllib.error
    import urllib.request

    url = f"http://127.0.0.1:{int(port)}/health/data"
    request = urllib.request.Request(url, method="GET")
    try:
        from request_guard import REQUEST_HEADER, REQUEST_HEADER_VALUE
    except Exception:  # pragma: no cover - defensive
        REQUEST_HEADER, REQUEST_HEADER_VALUE = "X-PDT-Request", "1"
    request.add_header(REQUEST_HEADER, REQUEST_HEADER_VALUE)
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            if int(response.status) != 200:
                return None
            raw = response.read().decode("utf-8", errors="replace")
    except urllib.error.HTTPError:
        return None
    except Exception:  # noqa: BLE001 - a probe never raises
        return None
    try:
        body = json.loads(raw)
    except Exception:  # noqa: BLE001 - a probe never raises
        return None
    if not isinstance(body, dict):
        return None
    instance = body.get("instance")
    if not isinstance(instance, dict):
        return None
    return instance


# ---------------------------------------------------------------------------
# The ONE service precondition (2026-10-26)
# ---------------------------------------------------------------------------
#
# A verification round has exactly one question before it may dispatch a
# verification point: **is the service this point is about to talk to
# actually serving?**  On 2026-10-26 the round answered that question
# three different ways, and the disagreement is what cost it:
#
#   * the round-start ensure wrote ``services_ensured`` and said the
#     ``api`` service was ready on port 64469;
#   * every verification point was preceded by ``binary_freshness_pass``
#     — a statement about the binary **on disk**, not about the port;
#   * the twelve ``api_test`` points that followed were all refused the
#     connection.
#
# The same URL was verified for twelve minutes by the ``ui_validation``
# path and passed, so the service *was* there — and the ``api_test``
# path's own precondition did not know it.
#
# So there is now **one** precondition, and every path uses it:
#
#   1. probe the port — is anybody serving there?;
#   2. if nobody is, bring the service up through the round's own start
#      path, stamped with **this round's** token, so the ledger says who
#      owns the instance and a later reap sweep leaves it alone;
#   3. send **the request a verification point would send** — the same
#      client, the same headers — and require a 200.
#
# A round that cannot get that 200 dispatches nothing: a refused
# connection is a statement about the plumbing, not about the product.

#: How long the self-check waits for the health URL.  A local service
#: answers in milliseconds; a slow answer is a broken service.
SERVICE_SELF_CHECK_TIMEOUT_SECONDS = 10.0


def _service_health_url(decl: Any, port: int) -> str:
    """Where to ask the service whether it is alive.

    The declaration's own health URL, moved to the port the service
    really listens on — a service that was relocated answers on its
    new address.

    **Empty** when the declaration names no health URL.  That is the
    plan's own convention, spelled out in the plan prompt: ``health_url``
    is optional, and a service that declares none is judged by TCP
    reachability alone.  Guessing ``/health`` for such a service would
    ask a question the plan never asked, and a service that serves no
    ``/health`` would be blocked for not answering one.
    """
    url = str(getattr(decl, "health_url", "") or "")
    if not url:
        return ""
    try:
        declared = int(getattr(decl, "port", 0) or 0)
    except (TypeError, ValueError):
        declared = 0
    if declared and int(port) != declared:
        try:
            from service_manager import rewrite_port

            url = rewrite_port(url, declared, int(port))
        except Exception:  # pragma: no cover - defensive
            pass
    return url


def _service_port_is_live(port: int) -> bool:
    """Is anything serving on *port*?

    Two oracles, and either one saying "yes" is enough: the direct
    TCP connect (the fast answer) and the round's own liveness probe,
    which names the process behind the port.  The probe is the one the
    round already trusts everywhere else, so the shared precondition
    asks the same question the rest of the round asks — and a project
    that stubs the probe in a test gets the same answer here.
    """
    if _tcp_reachable(int(port)):
        return True
    try:
        from service_freshness import probe_port

        return bool(getattr(probe_port(int(port)), "listening", False))
    except Exception as exc:  # noqa: BLE001 - a probe never raises
        logger.warning(
            "[service_precondition] could not probe port %s: %s", port, exc,
        )
        return False


def _service_self_check(
    url: str, timeout: float = SERVICE_SELF_CHECK_TIMEOUT_SECONDS,
) -> Dict[str, Any]:
    """Send **the request a verification point would send** and read it.

    Same client (:mod:`urllib.request` — the one the ``api_test``
    runner uses) and the same headers (the request guard's), so the
    probe travels the same road the request will travel: a service
    that would refuse that request is refused here too.

    Never raises — a probe that fails is a service that is not ready,
    not a broken round.
    """
    import urllib.error
    import urllib.request

    result: Dict[str, Any] = {
        "asked": False,
        "status_code": None,
        "content_type": "",
        "body_status": "",
        "error": "",
        # 2026-10-26: the address that answered.  The round's own
        # probe is a **witness** — it says this address was being
        # served — and a witness that does not say which address it
        # was cannot contradict anything.
        "url": "",
    }
    if not url:
        result["error"] = "the service declares no health URL to ask"
        return result
    result["asked"] = True
    result["url"] = url
    try:
        from request_guard import REQUEST_HEADER, REQUEST_HEADER_VALUE
    except Exception:  # pragma: no cover - defensive
        REQUEST_HEADER, REQUEST_HEADER_VALUE = "X-PDT-Request", "1"
    request = urllib.request.Request(url, method="GET")
    request.add_header(REQUEST_HEADER, REQUEST_HEADER_VALUE)
    raw = ""
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            result["status_code"] = int(response.status)
            result["content_type"] = str(
                response.headers.get("Content-Type") or ""
            )
            raw = response.read().decode("utf-8", errors="replace")
    except urllib.error.HTTPError as exc:
        # A non-200 is an answer too — it just is not the answer the
        # health URL was supposed to give.
        result["status_code"] = int(exc.code)
        try:
            result["content_type"] = str(
                (exc.headers or {}).get("Content-Type") or ""
            )
        except Exception:  # pragma: no cover - defensive
            result["content_type"] = ""
        try:
            raw = exc.read().decode("utf-8", errors="replace")
        except Exception:  # noqa: BLE001 - a body is a nicety
            raw = ""
    except Exception as exc:  # noqa: BLE001 - a probe never raises
        result["error"] = f"{type(exc).__name__}: {exc}"
        return result
    try:
        body = json.loads(raw)
    except Exception:  # noqa: BLE001 - a non-JSON body is a fact
        body = None
    if isinstance(body, dict):
        result["body_status"] = str(body.get("status") or "")
    return result


def _claim_round_token(
    service_manager: Any, plan_dir: Optional[Path], round_token: str,
) -> None:
    """Make the round's token the plan's **current** owner, if nobody holds it.

    The ledger stamps the services it records with the plan's current
    owner token, and a service recorded without one belongs to nobody —
    so the first reaper that comes along may stop it.  That is one of
    the ways the 2026-10-26 round lost its api service between the
    round's own ensure and its first verification point.

    A token is only claimed when the plan has **no** current owner:
    stealing it from a live round would make that round's services
    reapable, which is the very damage this is here to prevent.
    """
    if not round_token or plan_dir is None:
        return
    register = getattr(service_manager, "register_service_owner", None)
    read = getattr(service_manager, "read_owners", None)
    if register is None or read is None:
        return
    try:
        owners = read(Path(plan_dir))
    except Exception:  # noqa: BLE001 - a damaged registry must not block
        return
    if not isinstance(owners, dict):
        return
    if owners.get("current_owner"):
        return
    try:
        register(Path(plan_dir), round_token, current=True)
    except Exception:  # noqa: BLE001 - a claim that fails is not fatal
        logger.warning(
            "[service_precondition] could not claim the round's token "
            "for %s", plan_dir,
        )


def _default_service_starter(
    decl: Any,
    *,
    plan_dir: Optional[Path],
    round_token: str,
    project_dir: Optional[Path],
    round_number: int,
    plan_id: str,
    service_manager: Any,
) -> Dict[str, Any]:
    """Bring the service up through the project's own service manager.

    The start happens inside the module's own address-event context, so
    the address event carries **this round's** token: the ledger then
    says who owns the instance, and the reap sweep leaves it alone.
    """
    sm = service_manager
    if sm is None:
        try:
            sm = _load_service_manager(project_dir)
        except Exception as exc:  # noqa: BLE001 - a fallback, never a failure
            return {
                "ok": False, "port": 0, "pid": None,
                "detail": f"could not load the service manager: {exc}",
            }
    root = Path(project_dir) if project_dir else Path(".")
    _claim_round_token(sm, plan_dir, round_token)
    context = getattr(sm, "address_event_context", None)
    try:
        if context is not None and plan_dir is not None:
            with context(
                Path(plan_dir), run_id=plan_id, round_token=round_token,
            ):
                runtime_map = sm.ensure_services(
                    root, {decl.name: decl}, round_number=round_number,
                    plan_dir=Path(plan_dir), plan_id=plan_id,
                )
        else:
            runtime_map = sm.ensure_services(
                root, {decl.name: decl}, round_number=round_number,
                plan_dir=Path(plan_dir) if plan_dir is not None else None,
                plan_id=plan_id,
            )
    except TypeError:
        # A project whose service manager has a narrower signature.
        try:
            runtime_map = sm.ensure_services(
                root, {decl.name: decl}, round_number=round_number,
            )
        except Exception as exc:  # noqa: BLE001 - a failed start is a fact
            return {
                "ok": False, "port": 0, "pid": None,
                "detail": f"{type(exc).__name__}: {exc}",
            }
    except Exception as exc:  # noqa: BLE001 - a failed start is a fact
        return {
            "ok": False, "port": 0, "pid": None,
            "detail": f"{type(exc).__name__}: {exc}",
        }
    runtime = (getattr(runtime_map, "runtimes", None) or {}).get(decl.name)
    if runtime is None:
        return {
            "ok": False, "port": 0, "pid": None,
            "detail": "the start attempt reported no runtime for the service",
        }
    port = int(getattr(runtime, "port", 0) or 0)
    pid = getattr(runtime, "pid", None)
    ready = bool(getattr(runtime, "ready", False))
    detail = str(getattr(runtime, "detail", "") or "")
    if not ready:
        return {
            "ok": False, "port": port, "pid": pid,
            "detail": detail or "the service did not come up",
        }
    return {"ok": True, "port": port, "pid": pid, "detail": detail}


def _default_health_check(decl: Any, port: int) -> Dict[str, Any]:
    """Ask the service whether it is alive, over the guarded road.

    The declaration's own health URL, asked with the request guard's
    header — the same header a verification point's request carries, so
    the probe travels the same road the request will travel.  A
    declaration that names no health URL is asked nothing.
    """
    return _service_self_check(_service_health_url(decl, port))


def ensure_service_ready(
    decl: Any,
    plan_dir: Optional[Path] = None,
    round_token: str = "",
    *,
    project_dir: Optional[Path] = None,
    round_number: int = 0,
    plan_id: str = "",
    service_manager: Any = None,
    starter: Optional[Callable[[Any], Dict[str, Any]]] = None,
    liveness: Optional[Callable[[int], bool]] = None,
    health: Optional[Callable[[Any, int], Dict[str, Any]]] = None,
) -> Dict[str, Any]:
    """The one precondition every verification path shares.

    Three steps, in this order:

      1. **Probe the port.**  Is anybody serving there?
      2. **Bring the service up** if nobody is — through the round's
         own start path, stamped with *round_token* so the ledger says
         who owns the instance.
      3. **Ask the service itself.**  The very request a verification
         point would send — same client, same headers — and a 200 is
         required.  A fresh binary on disk is not an answer; the
         service answering is.

    A service that declares no health URL is asked nothing: the plan's
    convention is that such a service is judged by TCP reachability
    alone (see :func:`_service_health_url`).

    Args:
        decl: the service declaration (``port``, ``name``, ``health_url``).
        plan_dir: the plan's directory — where the ledger and the
            address events live.
        round_token: the token this round's services are recorded
            under.
        project_dir: the project the service belongs to.
        round_number: the round this start belongs to.
        plan_id: the plan's id (the ledger's ``run_id``).
        service_manager: the project's own ``service_manager`` module.
        starter: an optional callable that performs the start instead of
            the default one.  It is called with the declaration and
            returns ``{"ok": bool, "port": int, "pid": int | None,
            "detail": str, "health_record": dict}``.
        liveness: an optional callable answering "is anything serving
            on this port?".  Defaults to :func:`_service_port_is_live`.
        health: an optional callable that asks the service whether it
            is alive and returns the self-check record.  It is called
            with the declaration and the port.

    Returns:
        A record with ``ready`` (the verdict), ``service``, ``port``,
        ``pid``, ``error_kind``, ``detail``, ``status_code``,
        ``content_type`` and ``body_status`` — the last three are what
        the service actually answered, so a reader can see the 200 (or
        the absence of one) rather than take it on trust.
    """
    record: Dict[str, Any] = {
        "ready": False,
        "service": str(getattr(decl, "name", "") or ""),
        "port": 0,
        "pid": None,
        "error_kind": "",
        "detail": "",
        "status_code": None,
        "content_type": "",
        "body_status": "",
        "start_attempted": False,
    }
    try:
        port = int(getattr(decl, "port", 0) or 0)
    except (TypeError, ValueError):
        port = 0
    record["port"] = port
    if not port:
        record["error_kind"] = "no_address"
        record["detail"] = "the declaration carries no port to probe"
        return record

    is_live = liveness or _service_port_is_live
    ask_health = health or _default_health_check
    probe: Dict[str, Any] = {}

    if not is_live(port):
        record["start_attempted"] = True
        if starter is not None:
            try:
                outcome = starter(decl)
            except Exception as exc:  # noqa: BLE001 - a failed start is a fact
                outcome = {
                    "ok": False, "port": 0, "pid": None,
                    "detail": f"{type(exc).__name__}: {exc}",
                }
            if not isinstance(outcome, dict):
                outcome = {
                    "ok": False, "port": 0, "pid": None,
                    "detail": "the start attempt returned no result",
                }
        else:
            outcome = _default_service_starter(
                decl,
                plan_dir=plan_dir,
                round_token=round_token,
                project_dir=project_dir,
                round_number=round_number,
                plan_id=plan_id,
                service_manager=service_manager,
            )
        record["pid"] = outcome.get("pid")
        started_port = int(outcome.get("port") or 0)
        if started_port:
            record["port"] = started_port
            port = started_port
        if not outcome.get("ok"):
            record["error_kind"] = "tcp_connect_failed"
            record["detail"] = (
                f"nothing accepted a TCP connection on port {port}"
                + (
                    f"; the start attempt did not bring it back: "
                    f"{outcome.get('detail')}"
                    if outcome.get("detail") else ""
                )
            )
            return record
        # The service says it is up.  Ask the port, not the runtime:
        # a runtime that says "ready" on a port nobody listens on is
        # not a service.
        if not is_live(port):
            record["error_kind"] = "tcp_connect_failed"
            record["detail"] = (
                f"nothing accepted a TCP connection on port {port} after "
                f"the start attempt"
            )
            return record
        # The start asked the service itself already — the round's
        # adoption gates do exactly that.  Asking a second time would
        # be a second check, and one check is the point.
        asked = outcome.get("health_record")
        if isinstance(asked, dict):
            probe = asked

    if not probe:
        try:
            probe = ask_health(decl, port)
        except Exception as exc:  # noqa: BLE001 - a probe never raises
            record["error_kind"] = "health_unanswered"
            record["detail"] = (
                f"the health check of service {record['service']!r} raised: "
                f"{type(exc).__name__}: {exc}"
            )
            return record
    if not isinstance(probe, dict):
        probe = {}
    record["status_code"] = probe.get("status_code")
    record["content_type"] = str(probe.get("content_type") or "")
    record["body_status"] = str(probe.get("body_status") or "")
    if probe.get("asked") and probe.get("status_code") != 200:
        record["error_kind"] = "health_unanswered"
        record["detail"] = (
            f"the health URL of service {record['service']!r} did not "
            f"answer 200"
            + (
                f" ({probe.get('error')})" if probe.get("error")
                else f" (it answered {probe.get('status_code')})"
            )
        )
        return record
    record["ready"] = True
    record["detail"] = (
        "the service answers 200 on its health URL"
        if probe.get("asked")
        else "the service accepts connections and declares no health URL"
    )
    return record


#
# Refactor note (Phase C7 → Orchestrator): the historical class name
# ``VerificationAgent`` is kept as a backward-compatibility alias of the
# canonical ``Orchestrator`` class. The 6 phase classes live under
# ``backend/verification/{interview,prd,arch,test,tasks,verification}.py``
# and ``Orchestrator`` is the thin wiring layer that delegates to them.
# Downstream callers that already imported ``VerificationAgent`` keep
# working unchanged because ``VerificationAgent = Orchestrator`` at
# the bottom of this module resolves the symbol for them.

class _RebuildOutcome:
    """What this round's ONE rebuild attempt produced for a key.

    ``result`` is the :class:`binary_rebuild_agent.RebuildResult`;
    ``error`` is set instead when the attempt itself raised. Both are
    recorded even on failure, because the single-flight contract is
    "attempted at most once per round, win or lose" — a failure must
    not turn into a retry storm.

    The error travels inside the outcome rather than as the future's
    own exception on purpose: a leader that dies with no follower
    attached would otherwise leave an unretrieved exception on a future
    nobody awaits, which asyncio reports at GC time as a spurious
    error on an otherwise healthy round.
    """

    __slots__ = ("result", "error")

    def __init__(self, result: Any = None, error: Optional[BaseException] = None):
        self.result = result
        self.error = error

    def unwrap(self) -> Any:
        """The attempt's result, or re-raise the attempt's error."""
        if self.error is not None:
            raise self.error
        return self.result


class _BinaryRebuildCoordinator:
    """Per-round single-flight for binary rebuilds.

    N VPs in ONE round can all judge the same native library stale, each
    spawns its own ``BinaryRebuildAgent``, and each runs ``cargo build``
    against the same ``target/debug``. cargo's artifact-directory file
    lock turns those into a queue as deep as the VP count; while it is
    queued not one VP emits a log line, and the watchdog fails the round
    by design.

    The build being slow is not the root cause. The root cause is that a
    round had no notion of "this binary has already been rebuilt", so
    every verification point that reached a stale verdict started its own
    rebuild. The check is deterministic, and two points that ask while
    the binary is still untouched both see the same mtime and both
    answer "stale" — that is a correct check doing its job, not one point
    interfering with another.

    :class:`binary_freshness.FreshnessCache` is not what fanned them out.
    It records every check and is never read back — it has no read path —
    so it cannot hand one point a verdict that another point computed.
    Its key embedding the binary's mtime is the same phenomenon seen
    from the other side: nothing has rebuilt yet, so the mtime, and with
    it the key, cannot move. That is a consequence of the missing
    single-flight, not a second cause of it. What actually collapses the
    fan-out is this coordinator.

    Semantics (the intended shape: one VP per round exists purely to
    rebuild; once it has rebuilt, the VPs after it must not):

      * key = ``(str(project_dir), kind)`` — the same two quantities the
        stale verdict was derived from;
      * the first caller to reach a key actually runs the rebuild, in
        ``asyncio.to_thread`` (it shells out to cargo / maturin and can
        spawn an LLM sub-agent; a synchronous call freezes every sibling
        VP on the round's single event loop);
      * callers arriving while it runs await the same future and get the
        SAME ``RebuildResult`` object;
      * a key runs at most once per round. Once it has run — succeeded or
        failed — later VPs trigger no new rebuild, but they still run
        their OWN ``check_binary_freshness``: fresh passes, stale is
        BLOCKED.

    Lifecycle: one instance on :class:`Orchestrator` (built in
    ``__init__``), ``clear()``-ed at the top of every round by
    :meth:`Orchestrator.run_full_verification`. The clear must happen
    BEFORE the round-start preflight, or the preflight's own rebuild
    looks like last round's residue, gets wiped, and the VPs of this
    round get a second build.

    The preflight arm (:meth:`Orchestrator._maybe_rebuild_before_service_start`)
    uses :meth:`run_once_sync`: it runs before the loop exists, so it stays
    synchronous — pinned by ``test_preflight_rebuild_really_runs_with_no_event_loop``
    in ``tests/unit/test_verification_rebuild_offloop.py``. Both arms write
    the same table, which is the whole point: a binary the preflight rebuilt
    is not rebuilt again by a VP.
    """

    def __init__(self) -> None:
        # key -> the one attempt that already finished (failed ones included).
        self._done: Dict[Tuple[str, str], _RebuildOutcome] = {}
        # key -> the in-flight attempt's future. The leader creates it,
        # the followers await it.
        self._inflight: Dict[Tuple[str, str], "asyncio.Future"] = {}

    @staticmethod
    def key_for(project_dir: Path, kind: str) -> Tuple[str, str]:
        """The single-flight key: which binary family, in which project."""
        return (str(project_dir), kind or "")

    def attempted(self, key: Tuple[str, str]) -> bool:
        """Whether this round already ran (or is running) a rebuild."""
        return key in self._done or key in self._inflight

    def clear(self) -> None:
        """Start a new round. Called once per round by the orchestrator."""
        self._done.clear()
        self._inflight.clear()

    async def run_once(self, key: Tuple[str, str], factory: Callable[[], Any]) -> Any:
        """Run ``factory`` at most once per key per round; share the result.

        Awaitable. The leader runs ``factory`` via ``asyncio.to_thread``;
        concurrent callers await the leader's future and receive the
        leader's own ``RebuildResult`` object.
        """
        done = self._done.get(key)
        if done is not None:
            return done.unwrap()

        fut = self._inflight.get(key)
        if fut is not None:
            # ``shield`` is load-bearing: a follower being cancelled must
            # not cancel the shared future out from under the other
            # followers and the leader.
            return (await asyncio.shield(fut)).unwrap()

        fut = asyncio.get_event_loop().create_future()
        self._inflight[key] = fut
        try:
            result = await asyncio.to_thread(factory)
        except BaseException as exc:  # noqa: BLE001 — recorded, then re-raised
            outcome = _RebuildOutcome(error=exc)
            self._done[key] = outcome
            if not fut.done():
                fut.set_result(outcome)
            self._inflight.pop(key, None)
            raise
        outcome = _RebuildOutcome(result=result)
        self._done[key] = outcome
        if not fut.done():
            fut.set_result(outcome)
        self._inflight.pop(key, None)
        return result

    def run_once_sync(self, key: Tuple[str, str], factory: Callable[[], Any]) -> Any:
        """Synchronous arm for the preflight — no event loop is running.

        Only reachable from :meth:`Orchestrator._maybe_rebuild_before_service_start`,
        which ``run_full_verification`` calls BEFORE handing the round to
        the executor, so no VP can be inside :meth:`run_once` yet and there
        is nothing to share with. The record it writes is the one the VP
        arms read.
        """
        done = self._done.get(key)
        if done is not None:
            return done.unwrap()
        if key in self._inflight:
            # Unreachable today (see above). If a refactor ever moves the
            # preflight onto the loop, "do not start a second rebuild" is
            # the conservative reading of the contract — but a sync caller
            # cannot await the leader, so refuse rather than build twice.
            raise RuntimeError(
                f"binary rebuild already in flight for {key!r}; the "
                f"synchronous preflight arm cannot join it"
            )
        try:
            result = factory()
        except BaseException as exc:  # noqa: BLE001 — recorded, then re-raised
            self._done[key] = _RebuildOutcome(error=exc)
            raise
        self._done[key] = _RebuildOutcome(result=result)
        return result


# ---------------------------------------------------------------------------
# api_test — the service has to be there before the question is asked
# ---------------------------------------------------------------------------
#
# 2026-10-24: the round-start preflight starts the declared services
# **once**.  A service that dies half-way through the round is then left
# to the VPs that need it, and the first one to arrive finds a dead
# port: the request is refused at the TCP level, **not one assertion
# runs**, and the verdict still comes out as a plain FAILED — which the
# four-class triage files as ``deliverable_defect``, the class that
# counts against the same-cause threshold.  The environment was broken;
# the deliverable was not.
#
# So an api_test checks its declared service immediately before it asks,
# starts it if it is down, and blocks the point (rather than faking an
# assertion failure) when it cannot be brought up.

#: The signal an api_test carries when the service it needs is not
#: answering.  It is one of ``verification.failure_triage``'s known
#: signals, so tier A decides it by rule: ``infra``, which does not
#: count against the same-cause threshold.
API_TEST_SERVICE_NOT_READY_SIGNAL = "service_not_ready"

#: The port of a request URL, or ``None`` when the URL names none.
#: ``{{svc.<name>.url}}`` has already been resolved by the time an
#: api_test runs, so the URL is the only place the port is left.
_URL_PORT_RE = re.compile(r"^[a-zA-Z][a-zA-Z0-9+.\-]*://[^/]*?:(\d{1,5})")


def _port_from_url(url: str) -> Optional[int]:
    """The port a request URL points at, or ``None``."""
    match = _URL_PORT_RE.match(str(url or "").strip())
    if not match:
        return None
    try:
        return int(match.group(1))
    except (TypeError, ValueError):  # pragma: no cover - the regex is tight
        return None


def _health_endpoint_answers(health_url: str, timeout: float = 3.0) -> bool:
    """Whether the service's health endpoint answers with a 2xx/3xx.

    A port that accepts a connection is not a service that works: the
    2026-09-23 outage had ``/health`` answering 200 while every data
    endpoint returned 500.  So the port check is corroborated by the
    endpoint the plan declared.
    """
    import urllib.request

    try:
        with urllib.request.urlopen(health_url, timeout=timeout) as resp:
            return 200 <= int(resp.status) < 400
    except Exception:  # noqa: BLE001 - any failure means "not answering"
        return False


class _EventLoggerShim:
    """Give any logger the ``info(event, message, **kwargs)`` shape.

    ``ExecutionLogger`` already has that shape; a stdlib logger does not
    (its ``info`` takes one message and no ``data=``).  The heartbeat is
    a side channel: it has to work with either, and it must never take
    the dispatch down with it.
    """

    def __init__(self, logger):
        self._logger = logger

    def info(self, event: str, message: str, **kwargs) -> None:
        try:
            self._logger.info(event, message, **kwargs)
        except TypeError:
            # A stdlib logger: one message, no structured fields.
            self._logger.info("%s %s", event, message)


def _runner_accepts_kwarg(runner: Callable[..., Any], name: str) -> bool:
    """Does ``runner`` take the keyword argument ``name``?

    The runner that judges a round may be the tree under test's own copy
    (see :mod:`verification_ci_runner_loader`), and a copy from before
    the CI contract existed does not take ``plan_dir``.  Handing it a
    keyword it does not know would raise a ``TypeError`` and turn a
    gradeable round into a crash — so the keyword is only handed over to
    a runner that can use it.  An unreadable signature counts as "yes":
    the call itself is the only place the answer can be trusted.
    """
    try:
        parameters = inspect.signature(runner).parameters
    except (TypeError, ValueError):
        return True
    if name in parameters:
        return True
    return any(
        parameter.kind is inspect.Parameter.VAR_KEYWORD
        for parameter in parameters.values()
    )


def _closes_round_start_marker(method):
    """把"这一轮结束了"接在轮次方法上。

    2026-11-06（本轮起点）：轮次起点（``_round_started_at``，以及盘上的
    ``vp_write_scope/rounds/round-<n>.started``）是**这一次尝试**的起点，
    不是"这个轮次号"的起点。轮次号可以退回（operator 把轮次计数器拨回 1），
    而 ``round-<n>/`` 下的拒绝记录不会跟着清 —— 于是上一次尝试（可能是昨
    天、可能是上一次 reset）留下的记录会被当成这一轮的证据，把整轮 VP 误
    判成 ``verifier_mutated_tree``。

    所以这一轮**结束**（正常结束还是抛异常）就把起点标记收掉：下一次对同一
    个轮次号的尝试是一次**新**尝试，它有它自己的起点。上一次尝试留下的
    记录也就不该算进这一次尝试的证据 —— 正是这个改动要修的坑。

    轮次**中途**重启后端不会走到这里（进程被杀了），起点标记留在盘上，接着
    跑的那一轮因此仍然用原来的起点 —— 那一轮中途已经发生的越权写不会被
    "起点往前挪"排除掉。

    **为什么不把真身挪到另一个方法名、在这里只留一个壳。** 仓库里有好几处
    测试**直接读这个方法的源码**（``inspect.getsource`` 与 AST）来钉住"顺序
    承重"的事实 —— 比如"重建协调器的清理必须在预检之前"、"轮次收尾必须先
    隔离再重跑"、"预检必须在第一次 ``asyncio.run`` 之前"。真身挪走之后，那
    些检查就改成看**壳**，钉住的东西悄悄没了（而且仍然是绿的）。

    所以这里只**包**一层，不挪走真身：``functools.wraps`` 保留
    ``__wrapped__``，``inspect.getsource`` 顺着它回到真身源码，AST 也照样
    找得到这个 def —— 检查的对象没有变。包装在**类定义之后**做（不在 ``def``
    上面写 ``@``），理由见类后面的那段注释。

    Args:
        method: The round method to wrap.

    Returns:
        The wrapped method.
    """

    @functools.wraps(method)
    def wrapper(self, *args, **kwargs):
        try:
            return method(self, *args, **kwargs)
        finally:
            # 轮次号从参数里取，不用 ``self._current_round``：轮次方法在
            # ``start_verification_round`` 之前就可能抛（清缓存失败），那时
            # ``_current_round`` 还是**上一轮**的值，拿它去收标记会收错。
            round_number = kwargs.get("round_number", args[0] if args else 1)
            self._clear_round_started_at(round_number)

    return wrapper


# ---------------------------------------------------------------------------
# Phase 2 全量关卡的本轮身份（2026-11-09，判定/记账层）
# ---------------------------------------------------------------------------
#
# 「本轮没被问过」的判据 = 计划自己的相位契约（``backend/verification_phases.py``）：
#
# * Phase 2 的关卡只有在「它之前的一切都已终态成功」时才被派发 ——
#   Phase 1 的验证点，以及 ``phase_order`` 更小的关卡；
# * 所以前置不满足 ⇒ 这个关卡本轮**根本没被问过** ⇒ 它的身份是
#   ``DEFERRED``（本轮延后，下轮重跑），不是 FAILED、不是 SKIPPED。
#
# 为什么不能只问「执行器的裁决表里有没有它」：那张表是**跨轮**的（每个
# 验证点只留最新一条）。上一轮残留的裁决会让一个本轮根本没被派发的关卡
# 看起来「被问过」—— 于是它以 FAILED 的身份留在账本里，判定层照抄，报告
# 层再判一次 FAILED。「没跑过的门禁」于是被当成「跑挂了的门禁」，凭空
# 买下一条去修它的任务（2026-11-09：本计划第 16 轮的 VP-016）。
#
# 两个还原层（投影层与报告层）共用这一份判据 —— 两处各写一份，早晚会漂成
# 「一处判延后、一处判失败」，同一个验证点又有了两个身份。


def _phase2_gates_never_asked(
    verification_points: List[Mapping[str, Any]],
    statuses: Mapping[str, Optional[str]],
    *,
    not_dispatched: Iterable[str] = (),
    missing_blocks: bool = True,
    asked_this_round: Iterable[str] = (),
) -> Dict[str, str]:
    """本轮**没被问过**的 Phase 2 全量关卡 → ``{vp_id: 理由}``。

    Args:
        verification_points: 计划自己的验证点列表（LLM schema）。
        statuses: 本轮的裁决状态（``vp_id`` → status）。
        not_dispatched: 执行器真不会派发的验证点 id（计划作废 /
            主题外移除）—— 它们永远产生不了结论，不能拿来挡门禁。
        missing_blocks: 「前置**没有**结论」算不算挡路。投影层知道执行器
            真会派发哪些验证点，缺一条就是「没跑成」⇒ 挡路（``True``）；
            报告层只有账本，「查无此条」分不清「没跑」与「根本不会被派
            发」，所以只认**已知**的失败（``False``）—— 宁可少判一次延后，
            也不能把真失败洗成延后。
        asked_this_round: **本轮真被问过**的关卡 id（它自己有一条本轮的
            真实裁决）。判据的第一位是「本轮有没有裁决」：有 ⇒ 它被问过
            ⇒ 它真失败了就记 FAILED，绝不因为账本里别处不完整而把它说成
            「本轮没被问过」。
            **唯一的例外**：更早的关卡本轮已知是红的（相位契约：关卡按
            ``phase_order`` 串行，前置红 ⇒ 后面的根本没被派发）—— 这时
            它自己那条裁决只可能是上一轮的残留，它的身份仍是 DEFERRED。

    Returns:
        ``{vp_id: 理由}`` —— 只含 Phase 2 关卡。
    """
    skip = {str(vid) for vid in not_dispatched}
    asked = {str(vid) for vid in asked_this_round}
    core: List[Mapping[str, Any]] = []
    gates: List[Mapping[str, Any]] = []
    for vp in verification_points or []:
        if not isinstance(vp, dict):
            continue
        if _is_final_gate(vp):
            gates.append(vp)
        else:
            core.append(vp)

    # 关卡按 ``phase_order`` 串行（先 Nightly 后 E2E）；缺 ``phase_order``
    # 时按计划里的位置兜底 —— 与 ``verification_phases.split_by_phase``
    # 同一口径。
    gates = [
        vp for _, vp in sorted(
            enumerate(gates),
            key=lambda pair: (_infer_phase_order(pair[1], pair[0]), pair[0]),
        )
    ]

    deferred: Dict[str, str] = {}
    effective: Dict[str, Optional[str]] = {}
    earlier_gates: List[str] = []

    for gate in gates:
        gate_id = str(gate.get("id") or "")
        if not gate_id or gate_id in skip:
            continue
        own = statuses.get(gate_id)
        # 2026-11-09（VP-029）：**更早的关卡**本轮已知红了 ⇒ 这个关卡本轮
        # 根本没被派发（相位契约：关卡按 ``phase_order`` 串行，前置红 ⇒
        # 后面的不会被派发）—— 它自己那条裁决只可能是**上一轮**的残留。
        #
        # 所以这条检查必须排在「它被问过」之前：真失败绝不进延后，但**被
        # 前置挡住的**关卡的「失败」不是本轮的（2026-11-09：本计划第 15
        # 轮，Nightly 关卡真跑了并红了，E2E 关卡没轮到 —— E2E 在账本里那条
        # FAILED 是上一轮的残留，它本轮的身份是 DEFERRED，不是 FAILED）。
        blocked_by_earlier = any(
            effective.get(earlier_id) is not None
            and effective.get(earlier_id) not in _TERMINAL_SUCCESS_STATUSES
            for earlier_id in earlier_gates
        )
        if gate_id in asked and not blocked_by_earlier:
            # 它本轮有一条**真实裁决** ⇒ 它被问过 ⇒ 它的身份就是那条裁决
            # （真失败就记 FAILED）。「本轮没被问过」对它不成立。
            effective[gate_id] = own
            earlier_gates.append(gate_id)
            continue
        reason = ""
        for vp in core:
            vp_id = str(vp.get("id") or "")
            if not vp_id or vp_id in skip:
                continue
            status = statuses.get(vp_id)
            if status is None:
                if not missing_blocks:
                    continue
                reason = f"Phase 1 的 {vp_id} 尚未产生结论"
                break
            if status not in _TERMINAL_SUCCESS_STATUSES:
                reason = f"Phase 1 的 {vp_id} 结论为 {status}"
                break
        if not reason:
            for earlier_id in earlier_gates:
                status = effective.get(earlier_id)
                if status is None:
                    if not missing_blocks:
                        continue
                    reason = f"更早的全量关卡 {earlier_id} 尚未执行"
                    break
                if status not in _TERMINAL_SUCCESS_STATUSES:
                    reason = f"更早的全量关卡 {earlier_id} 结论为 {status}"
                    break
        if not reason and own is None:
            reason = "本轮没有裁决：它根本没被派发"
        if not reason and own == "DEFERRED":
            reason = "本轮被前置关卡挡住，没被派发"
        if reason:
            deferred[gate_id] = reason
            # 延后的关卡对更早的关卡来说也是「没通过」—— 后面那道关卡
            # 同样不会被派发。
            effective[gate_id] = "DEFERRED"
        else:
            effective[gate_id] = own
        earlier_gates.append(gate_id)

    return deferred


def _not_dispatched_vp_ids(
    executor: Any, plan_data: Mapping[str, Any],
) -> Set[str]:
    """执行器真不会派发的验证点 id（计划作废 / 主题外移除）。

    判据从执行器借（``_vp_is_not_dispatched``）—— 门禁只能向执行器真会跑
    的验证点要结论，这两处必须共用同一份判据（执行器侧的门禁与投影侧
    的记账各写一份，早晚漂成「一处跳过、一处照问」，把门禁锁死）。
    """
    checker = getattr(executor, "_vp_is_not_dispatched", None)
    if not callable(checker):
        return set()
    ids: Set[str] = set()
    for vp in plan_data.get("verification_points", []) or []:
        if not isinstance(vp, dict):
            continue
        try:
            if checker(vp):
                vp_id = str(vp.get("id") or "")
                if vp_id:
                    ids.add(vp_id)
        except Exception:  # noqa: BLE001 — 判据读不出来就当「会派发」
            continue
    return ids


def _deferred_gate_ids(
    execution_results: Mapping[str, Any],
    ledger: Mapping[str, Any],
) -> Set[str]:
    """本轮没被问过的 Phase 2 关卡 id 全集（报告层用）。

    四条证据，任何一条成立就算「没被问过」：

    1. 账本里它已经标成 ``DEFERRED``；
    2. 账本里**查无此关卡**（计划里有、本轮没有裁决）；
    3. 信封里记着 ``deferred_vp_ids``（投影层算出来的权威答案）；
    4. 它的前置（Phase 1 + 更早的关卡）本轮**已知**是失败的 —— 按相位
       契约，一个前置红了的关卡本轮不会被派发，它账本里那条结论只可能
       是上一轮残留的。

    第 4 条认的是「已知失败」而不是「没有结论」：账本里查无此条分不清
    「没跑」与「根本不会被派发」（主题外移除的验证点属于后者），把「没
    结论」当挡路条件会把真失败洗成延后 —— 那比少判一次延后贵得多。

    判据还有第 5 条（``asked_this_round``）：关卡自己有一条**真裁决**
    ⇒ 它本轮被问过 ⇒ 它的身份就是那条裁决（真失败就记 FAILED）。Phase 1
    的前置红不改变它「被问过」的事实 —— 少了这道保护，第 4 条会把一条真
    跑过并红了的关卡洗成延后，修复环于是永远不收敛（真失败没人修）。
    唯一的例外是**更早的关卡**红了：那时的它本轮根本没被派发，账本里那
    条裁决只可能是上一轮的残留（见 :func:`_phase2_gates_never_asked`）。
    """
    points = list(execution_results.get("verification_points") or [])
    statuses = {str(vid): status for vid, status in (ledger or {}).items()}
    deferred = {
        vid for vid, status in statuses.items() if status == "DEFERRED"
    }
    gate_ids = {
        str(vp.get("id")) for vp in points
        if isinstance(vp, dict) and _is_final_gate(vp)
    }
    deferred |= {vid for vid in gate_ids if vid not in statuses}
    deferred |= {
        str(vid) for vid in (execution_results.get("deferred_vp_ids") or [])
    }
    deferred |= set(_phase2_gates_never_asked(
        points, statuses, missing_blocks=False,
        # 账本里有裁决 ⇒ 它被问过 ⇒ 它的身份就是那条裁决。DEFERRED 不算
        # （那不是裁决，是「本轮没问过」的记账）。
        asked_this_round={
            vid for vid, status in statuses.items()
            if status and str(status) != "DEFERRED"
        },
    ))
    return deferred


def _conclusion_ran_this_round(entry: Mapping[str, Any]) -> bool:
    """账本里这条结论是不是**本轮真跑**出来的。

    判据是 ``reused_from_round``，口径与
    :meth:`Orchestrator._reused_from_round` 完全一致：缺这个字段、或者它是
    ``None`` / 不是一个正整数，就是**本轮真跑** —— 复用是例外，而例外必须
    说得出凭什么，凭什么就是来源轮次。

    一条复用来的结论证明的是**上一轮**跑过：拿它当「本轮跑过」的证据，等于
    让上一轮替这一轮说话，而那正是本层要治的病。

    :param entry: 账本里的一条执行结果。
    :return: ``True`` = 本轮真跑；``False`` = 从别的轮次复用来的。
    """
    raw = entry.get(REUSED_FROM_ROUND_FIELD)
    if raw is None or isinstance(raw, bool):
        return True
    try:
        return int(raw) <= 0
    except (TypeError, ValueError):
        return True


def _restore_ran_gate_failures(
    report_data: Dict[str, Any],
    execution_results: Mapping[str, Any],
) -> bool:
    """判定层把「真跑了并红了的关卡」写成 DEFERRED 时，按账本还原成 FAILED。

    账本是「它到底跑了没有」的证据：账本里 ``FAILED`` 意味着执行器真跑了
    它、它真红了。判定层写 DEFERRED 是把「没被问过」套到了一个**被问过**
    的关卡上 —— 报告必须按账本还原：状态回 FAILED，``actual_result`` 换成
    账本里的原文（判定层那段「本轮没被问过」的散文描述的是一件没发生的事）。

    「真失败被洗成延后」比「延后被记成真失败」更贵：前者让修复环永远不收
    敛（真失败没人修），后者只是多买一条任务。

    2026-12-07（VP-049 事故）：**判据从「不在延后名单里」改成「本轮到底有没有
    真跑」**。原来的跳过条件 ``vid in deferred`` 把那份名单当成了「这一轮没
    跑」的证据 —— 而它恰恰是本函数存在的那个场景的**唯一**入口：报告层正是
    照着同一份名单把真失败写成 DEFERRED 的，于是这个负控对唯一需要它的情况
    永远空转（真跑真红的 VP-049 被跳过，账本里那条 FAILED 永远还原不回来）。

    那份名单是**投影层在派发之前**算出来的、并且**持久化**的答案（见
    :meth:`Orchestrator._merge_dispatched_gate_results` 里对晚收口路径的
    刷新）；它可以陈旧，账本不会。所以判据只认账本：账本里有一条**本轮真跑**
    出来的 ``FAILED``（:func:`_conclusion_ran_this_round`），就还原。

    Returns:
        是否改动了任何一条。
    """
    ledger = {
        str(er.get("id")): er
        for er in (execution_results.get("execution_results") or [])
        if isinstance(er, dict)
    }
    restored = False
    for vr in report_data.get("verification_results", []) or []:
        if not isinstance(vr, dict):
            continue
        vid = str(vr.get("id") or "")
        if not vid:
            continue
        entry = ledger.get(vid) or {}
        if str(entry.get("status")) != "FAILED":
            continue
        # 「本轮跑过」是这一层的全部判据：一条从别的轮次复用来的 FAILED
        # 证明的是上一轮跑过，不得替这一轮说话。
        if not _conclusion_ran_this_round(entry):
            continue
        if str(vr.get("status")) != "DEFERRED":
            continue
        vr["status"] = "FAILED"
        actual = str(entry.get("actual_result") or "").strip()
        if actual:
            vr["actual_result"] = actual
        restored = True
    return restored


def _deviation_failure_class(
    deviation: Mapping[str, Any],
    defined_vp_ids: Optional[Any] = None,
) -> str:
    """The failure class of one requirement deviation.

    2026-12-13（第三轮）：**读者自己的那一条规则**，不另造一份 ——
    :func:`verification.verification_report_reader.deviation_failure_class`
    决定它（判据本身坏了 → ``criterion_defect``；否则
    ``deliverable_defect``）。报告写入端和修复路径读的那份候选清单因此
    不可能对同一条偏离给出两个答案。

    导入是**延迟**的：``verification_agent`` 被 ``verification.orchestrator``
    在模块层导入，而 ``verification`` 包又导入编排器 —— 模块层互相导入会成环。
    """
    from verification.verification_report_reader import deviation_failure_class

    failure_class, _reason = deviation_failure_class(
        deviation, defined_vp_ids,
    )
    return failure_class


def _confirmed_defects(
    report_data: Mapping[str, Any],
    defined_vp_ids: Optional[Any] = None,
) -> List[Dict[str, Any]]:
    """本轮确认下来的缺陷 —— 报告自己说「这些是缺陷」的那份名单。

    ``confirmed_defects`` 有生产读者：写边界的
    :meth:`VerificationPersistenceManager._build_repair_records` 拿它的
    ``vp_id`` / ``repair_task_id`` 去和计划任务的 commit 对账（修复记录说
    「哪条修复任务修好了哪个缺陷」）。而判定层从来不写它 —— 写边界于是
    把它补成 ``[]``（见 ``_REPORT_LIST_FIELDS``）。后果是：一份有真失败的
    报告，在那个读者眼里和一份没有失败的报告**长得一模一样**，读者只能靠
    计划任务那一侧把记录补回来。

    判据取自框架自己的词表，不另造一份：

      * 条目的**终态**是 ``FAILED`` —— 必须跑在每一层还原**之后**
        （延后、复用、INCONCLUSIVE、UNKNOWN、环境阻塞排除）。跑完之后
        仍然是 FAILED 的，才是这一轮真的判下来的失败；
      * 分类**不是** :data:`verification.failure_history.SUPERSEDED_FAILURE_CLASSES`
        （``infra`` / ``criterion_defect``）—— 这两类框架明说**不生成修复
        任务**（该重试的是验证本身 / 该由人重新表达判据）。把它们算成缺陷，
        等于给一份不会有人修的东西开一条修复记录。

    ``repair_task_id`` 留空：本轮确认的缺陷**此刻还没有修复任务**（修复任务
    在报告写完之后才生成）。读者明确支持这一种 —— 「一个修复任务还没写下来
    的缺陷照样得到一条记录」，它会按 ``vp_id`` 去计划任务里找。

    2026-12-13（第三轮）：**需求偏离**也算本轮确认下来的缺陷。

    偏离说「这个点没有做到要求说的那件事」—— 它是关于交付物的判决，而这份
    名单此前只读条目，于是**只有偏离**的报告写出来的 ``confirmed_defects``
    是空的：读者眼里，一份有真失败的报告和一份没有失败的报告长得一模一样。

    分类用**读者自己的那一条规则**
    （:func:`verification.verification_report_reader.deviation_failure_class`），
    不另造一份：判据本身坏了的偏离（``criterion_defect``）照旧不算缺陷 ——
    它买的是一条修复记录，而不是一次返工。

    这是**确定性派生**，不是新事实：它只读条目和偏离，不改任何裁决。条目才是证据，
    这份名单只是把条目已经说过的话按读者要的形状再说一遍。

    :param report_data: 判定层的报告（只读）。
    :param defined_vp_ids: 计划里定义着的验证点 id（``None`` = 计划未知，
        未知对「这个点定义了吗」这个问题没有发言权）。
    :return: ``[{"vp_id": ..., "repair_task_id": ""}, ...]``，按条目顺序。
    """
    from verification.failure_history import SUPERSEDED_FAILURE_CLASSES

    defects: List[Dict[str, Any]] = []
    seen: Set[str] = set()
    failed_entry_ids: Set[str] = set()
    for entry in report_data.get("verification_results") or []:
        if not isinstance(entry, dict):
            continue
        if str(entry.get("status") or "").strip().upper() != "FAILED":
            continue
        vp_id = str(entry.get("id") or entry.get("vp_id") or "").strip()
        if not vp_id:
            continue
        failed_entry_ids.add(vp_id)
        if vp_id in seen:
            continue
        failure_class = str(entry.get("failure_class") or "").strip()
        if failure_class in SUPERSEDED_FAILURE_CLASSES:
            continue
        seen.add(vp_id)
        defects.append({"vp_id": vp_id, "repair_task_id": ""})
    # 2026-12-13（第三轮）：偏离也是缺陷。一个点**既** FAILED **又**偏离
    # 仍然只是一条缺陷 —— 条目已经代表了这个点的失败。
    for deviation in report_data.get("requirement_deviations") or []:
        if not isinstance(deviation, dict):
            continue
        vp_id = str(deviation.get("verification_point_id") or "").strip()
        if not vp_id or vp_id in seen or vp_id in failed_entry_ids:
            continue
        failure_class = _deviation_failure_class(deviation, defined_vp_ids)
        if failure_class in SUPERSEDED_FAILURE_CLASSES:
            continue
        seen.add(vp_id)
        defects.append({"vp_id": vp_id, "repair_task_id": ""})
    return defects


def _inconclusive_ledger_ids(
    execution_results: Mapping[str, Any],
) -> Set[str]:
    """账本里 status == ``INCONCLUSIVE`` 的验证点 id 全集。

    账本是「门禁到底判了没有」的证据：门禁预算用尽时它写下
    ``INCONCLUSIVE``（``verification_ci_runner.STATUS_INCONCLUSIVE``），
    意思是「**没能下结论**」—— 不是「交付物坏了」。

    判定层（Phase 3 的 LLM）的词表里根本没有这个状态（只有 PASSED /
    FAILED / SKIPPED / PARTIAL），所以它对一条 INCONCLUSIVE 只能猜一个
    SKIPPED。报告层按账本还原它的身份，与 DEFERRED 的还原同形。
    """
    ids: Set[str] = set()
    for result in (execution_results or {}).get("execution_results") or []:
        if not isinstance(result, dict):
            continue
        if str(result.get("status") or "") != STATUS_INCONCLUSIVE:
            continue
        vp_id = str(result.get("id") or "").strip()
        if vp_id:
            ids.add(vp_id)
    return ids


def _restore_inconclusive_verdicts(
    report_data: Dict[str, Any],
    execution_results: Mapping[str, Any],
) -> bool:
    """把账本里的 INCONCLUSIVE 还原到报告条目上（与 DEFERRED 同形）。

    判定层没有 INCONCLUSIVE 这个词，只能对预算用尽的门禁猜一个 SKIPPED。
    报告必须按账本还原：

      * 状态回 ``INCONCLUSIVE``；
      * ``actual_result`` 换成账本原文（判定层那段「功能未验证」描述的是
        一件没发生的事）；
      * 证据换成账本的证据（门禁跑的是哪一段、超时多久，只有账本知道）；
      * 报告里**根本没有这一条**时按账本补一条 —— 不许让它消失
        （VP-016 那轮的教训：少一条，门禁的「没结论」就变成了「没跑过」）。

    这些 id 同时从 ``requirement_deviations`` 里摘掉：一条「偏离」是对
    交付物的判决，而「门禁预算用尽」说的不是交付物。

    只还原**账本自己写下的**那条结论：真跑了并红了的点仍然是 FAILED，
    空轮 / 全 PASSED 轮 / DEFERRED 轮的行为一个字都不变。

    Returns:
        是否改动了任何一条。
    """
    inconclusive_ids = _inconclusive_ledger_ids(execution_results)
    if not inconclusive_ids:
        return False

    ledger = {
        str(er.get("id") or "").strip(): er
        for er in (execution_results or {}).get("execution_results") or []
        if isinstance(er, dict)
    }

    report_results = report_data.get("verification_results")
    if not isinstance(report_results, list):
        report_results = []

    restored = False
    for vp_id in sorted(inconclusive_ids):
        source = ledger.get(vp_id) or {}
        entry = None
        for candidate in report_results:
            if not isinstance(candidate, dict):
                continue
            if str(candidate.get("id") or "").strip() == vp_id:
                entry = candidate
                break
        if entry is None:
            # 报告里没有这一条 —— 按账本补一条。少一条就等于把门禁的
            # 「没结论」说成「没跑过」，而那正是这一层要挡住的事。
            entry = {"id": vp_id}
            report_results.append(entry)
        entry["status"] = STATUS_INCONCLUSIVE
        actual = str(source.get("actual_result") or "").strip()
        if actual:
            entry["actual_result"] = actual
        evidence = source.get("evidence")
        if evidence:
            entry["evidence"] = evidence
        restored = True

    if not restored:
        return False

    report_data["verification_results"] = report_results
    report_data["requirement_deviations"] = [
        d for d in (report_data.get("requirement_deviations") or [])
        if str(d.get("verification_point_id")) not in inconclusive_ids
    ]
    # 轮次的结论由**同一份**派生算出来（:func:`_derive_overall_status`），
    # 不由判定层那句摘要算 —— 条目才是证据。
    report_data["overall_status"] = _derive_overall_status(
        report_results, report_data.get("requirement_deviations"),
    )
    return True


# ---------------------------------------------------------------------------
# "本轮没拿到结论" is not a code failure (2026-11-18, VP-032)
# ---------------------------------------------------------------------------
#
# 2026-11-18 incident (VP-032): the round produced
# **no conclusion at all** — the progress log carried no pytest summary
# line and no exit status could be derived — and the report filed that
# round as ``FAILED`` with the *defaulted* class ``deliverable_defect``.
# That class is the one that buys a repair task, so the plan sent a
# repair after a deliverable nobody had found anything wrong with.
#
# The framework already has the right word for it: ``UNKNOWN`` means
# "this attempt produced no verdict" and it enters **no** bucket (see
# ``verification_buckets``).  What was missing is the report layer
# recognising its own sentence — "未产生任何结论 / no conclusion" — and
# giving the entry that identity instead of inventing a failure.
#
# Two edges keep the rule from washing a real defect:
#
#   * an entry that states a **deliverable defect** is left alone;
#   * an entry the **executor** concluded on is left alone — the ledger
#     is the authority on "did this run produce a verdict".
#
# 2026-11-19 (VP-045): the rule over-reached, because its vocabulary held
# **two** families of sentence.  "这一轮没有拿到结论" says *this round
# reached no verdict*; "须重跑 / no verdict / must be re-run" says *run
# it again* — which is what one says **after** a verdict.  A ledger that
# said only "须重跑" was therefore washed into ``UNKNOWN``, and the
# ``deliverable_defect`` classification that buys the repair task went
# with it.  The two families now live in two constants, and an entry
# that states the deliverable's defect **in its own words** ("断言缺失 /
# 行为不符 / 实现缺失") is recognised as a conclusion as well.

#: The sentences that say a round produced **no conclusion**.  Chinese
#: and English spellings, because the judgment LLM writes in both.
#:
#: The set is deliberately a **constant**: the marker vocabulary is
#: policy, and policy that lives in one call site is policy that drifts.
#:
#: Only sentences that *plainly* say "this round reached no verdict"
#: belong here.  "须重跑 / no verdict / must be re-run" say something
#: else — they say **run it again**, which is what one does **after** a
#: verdict — so they live in :data:`RE_RUN_MARKERS` and never trigger
#: the restore (VP-045, 2026-11-19).
NO_CONCLUSION_MARKERS: Tuple[str, ...] = (
    # 中文
    "未产生任何结论",
    "没有产生任何结论",
    "没有拿到结论",
    "未拿到结论",
    "没能下结论",
    "未能下结论",
    "无法下结论",
    "没有得到结论",
    "未产生结论",
    "没有结论",
    "无退出码可推导",
    "没有退出码可推导",
    # English
    "no conclusion",
    "no conclusive",
    "could not conclude",
    "cannot conclude",
    "did not produce a conclusion",
    "no exit status can be derived",
    "no pytest summary line",
)

#: The sentences that say **"run it again"** — not "this round reached
#: no conclusion".
#:
#: They are a **different family**: the round concluded (the deliverable
#: is incomplete) and the next round is due.  Reading them as "no
#: conclusion" washed the executor's verdict into ``UNKNOWN`` and threw
#: away the ``deliverable_defect`` classification that buys the repair
#: task (VP-045, 2026-11-19).  They are kept as a constant so the
#: vocabulary is visible — but they never trigger the restore.
RE_RUN_MARKERS: Tuple[str, ...] = (
    "须重跑",
    "需重跑",
    "需要重跑",
    "no verdict",
    "must be re-run",
    "needs to be re-run",
    "has to be re-run",
)

#: The sentences that say the **deliverable** is at fault.  A round that
#: says one of these *did* conclude something — the rule below must not
#: wash it.
#:
#: The vocabulary has to name the **deliverable**, not merely a
#: mismatch: "断言缺失 / 行为不符 / 实现缺失" are the deliverable's
#: defects said plainly, and a round that says one of them *did*
#: conclude (VP-045, 2026-11-19).  The generic words ("不符 /
#: 不一致 / 失败 / 缺失") are **not** markers on their own — "退出码与
#: 预期不符" describes the environment, not the deliverable, and
#: reading it as a defect would keep the 2026-11-18 round red.
DELIVERABLE_DEFECT_MARKERS: Tuple[str, ...] = (
    # 中文
    "交付物缺陷",
    "交付物坏了",
    "缺陷",
    "断言缺失",
    "断言不存在",
    "断言未通过",
    "断言不符",
    "断言失败",
    "行为不符",
    "行为不一致",
    "实现缺失",
    "未实现",
    "功能缺失",
    "功能不符",
    # English
    "deliverable defect",
    "deliverable_defect",
    "broken deliverable",
    "product defect",
    "code defect",
    "assertion missing",
    "assertion failed",
    "assertion mismatch",
    "assertion not satisfied",
    "behaviour mismatch",
    "behavior mismatch",
    "implementation missing",
    "not implemented",
)

#: The negations that turn a defect sentence into its opposite.
#:
#: "依规不登记为交付物缺陷，但须重跑" is the 2026-11-18 evidence verbatim:
#: it names the defect vocabulary and says the opposite.  A naive
#: substring match reads it as a defect claim, and then the round stays
#: a code failure — which is the whole bug.
#:
#: ``未`` is deliberately **not** in the list: in Chinese it usually
#: negates the *verb* in front of the noun ("未能复现该缺陷" — the
#: defect could not be reproduced — is a defect claim, not the denial of
#: one).  Leaving it out costs a rare denial ("未发现缺陷"); taking it
#: in would wash real defects, which is the far more expensive error.
_NEGATION_PATTERN = re.compile(
    r"(不|没|非|"
    r"\b(?:not|no|never|cannot|without|isn't|aren't|wasn't|weren't|doesn't|don't)\b)",
    re.IGNORECASE,
)

#: The clause boundaries.  A negation in **another** clause does not
#: negate this phrase: "该修复不完整，交付物缺陷仍在" is a defect claim,
#: and the "不" in it belongs to the clause before the comma.
_CLAUSE_BOUNDARY = re.compile(r"[，,、；;。.!！?？\n]")

#: How far back the negation is looked for.  Long enough for the
#: English "not a deliverable defect" and for the Chinese "不登记为交付物缺陷".
_NEGATION_LOOKBACK = 8


def _entry_text(entry: Mapping[str, Any]) -> str:
    """Every prose field of one report entry, joined into one text.

    The judgment LLM spreads its sentence over several fields
    (``actual_result`` / ``evidence`` / ``reasons``), and the marker
    vocabulary has to be read against all of them — the 2026-11-18
    round put "未产生任何结论" in ``actual_result`` and "no conclusion"
    in ``evidence``.

    :param entry: One report entry (or one ledger entry).
    :return: The joined text; ``""`` when the entry says nothing.
    """
    if not isinstance(entry, Mapping):
        return ""
    parts: List[str] = []
    for key in (
        "actual_result",
        "evidence",
        "reason",
        "reasons",
        "detail",
        "details",
        "summary",
    ):
        value = entry.get(key)
        if isinstance(value, (list, tuple)):
            parts.extend(str(item) for item in value if item)
        elif value:
            parts.append(str(value))
    return "\n".join(parts)


def _contains_marker(text: str, markers: Iterable[str]) -> bool:
    """Does ``text`` contain any of ``markers``?  Case-insensitive.

    :param text: The text to read.
    :param markers: The marker phrases.
    :return: ``True`` when at least one marker occurs.
    """
    if not text:
        return False
    lowered = text.lower()
    return any(str(marker).lower() in lowered for marker in markers)


def _negated_before(lowered: str, at: int) -> bool:
    """Is the phrase at ``at`` negated by what comes right before it?

    The negation has to be **in the same clause**: the last clause
    boundary in front of the phrase cuts the window, so "该修复不完整，
    交付物缺陷仍在" keeps its defect claim (the "不" belongs to the
    previous clause) while "依规不登记为交付物缺陷" loses it.

    :param lowered: The lower-cased text.
    :param at: Where the marker phrase starts.
    :return: ``True`` when a negation governs the phrase.
    """
    prefix = lowered[:at]
    cut = 0
    for boundary in _CLAUSE_BOUNDARY.finditer(prefix):
        cut = boundary.end()
    window = prefix[max(cut, at - _NEGATION_LOOKBACK):at]
    return bool(_NEGATION_PATTERN.search(window))


def _claims_deliverable_defect(text: str) -> bool:
    """Does this text state that the **deliverable** is at fault?

    Negation-aware: "依规不登记为交付物缺陷" says the opposite, and a
    naive substring match would read it as a defect claim — which would
    keep a "no conclusion" round filed as a code failure, i.e. the
    2026-11-18 bug.

    Two rules make the reading exact enough:

      * the **longest** marker decides its phrase — "交付物缺陷" is one
        phrase, and the bare "缺陷" inside it is part of that same
        phrase, not a second claim to judge on its own;
      * a negation counts only when it sits right in front of the
        marker, in the marker's own clause ("不登记为交付物缺陷").

    :param text: The text to read.
    :return: ``True`` when at least one **unnegated** defect marker
        occurs.
    """
    if not text:
        return False
    lowered = text.lower()
    # Longest first: the longer marker covers the shorter one inside it.
    markers = sorted(
        DELIVERABLE_DEFECT_MARKERS, key=lambda m: len(str(m)), reverse=True,
    )
    decided: List[Tuple[int, int]] = []
    for marker in markers:
        needle = str(marker).lower()
        start = 0
        while True:
            at = lowered.find(needle, start)
            if at == -1:
                break
            start = at + 1
            span_end = at + len(needle)
            if any(begin <= at and span_end <= end for begin, end in decided):
                # A longer marker already judged this phrase.
                continue
            decided.append((at, span_end))
            if not _negated_before(lowered, at):
                return True
    return False


def _restore_no_conclusion_verdicts(
    report_data: Dict[str, Any],
    execution_results: Mapping[str, Any],
) -> bool:
    """把「本轮没拿到结论」的条目还原成 ``UNKNOWN``（不是失败）。

    判定层（Phase 3 的 LLM）的词表里没有 UNKNOWN —— 它只有 PASSED /
    FAILED / SKIPPED / PARTIAL —— 所以一轮**什么都没验出来**的时候，
    它只能猜一个 FAILED，而 FAILED 带着默认的 ``deliverable_defect``
    落进报告，买下一条去修一个没人验过的东西的任务（2026-11-18 的
    VP-032 就是这样长出一条针对交付物的修复任务的）。

    还原的判定顺序是**账本优先 + 五步**（VP-045 要求这个顺序是可检查的）：

      ⓪ **账本优先**（2026-12-16）：账本说 ``UNKNOWN`` 的点，判定层
         写什么都是猜 —— 判定层的词表里没有 UNKNOWN（见上），所以一个
         「执行器没判出来」的点，它只能猜一个 FAILED 或 PARTIAL。猜出来
         的那个状态一律作废：还原成 ``UNKNOWN`` / ``infra`` /
         ``deterministic``。这一步**先于**下面五步，与它们的顺序无关。
         （2026-12-16 的两个例子都栽在这一步之前：一条被判定层写成
         FAILED 并登记了一条需求偏离，一条被写成 PARTIAL —— 两条的账本
         都是 ``UNKNOWN``，理由都是「执行器的裁决解析不出来」，而两条都
         因此走进了失败路径。）
      ① 条目不是 ``FAILED`` → 跳过（只有被判失败的条目才可能是
         「被误判成失败」的那一条）；
      ② 条目**自述交付物缺陷** → 跳过（它说了交付物有毛病，说明它
         是有结论的；保持 FAILED 与它原来的分类）；
      ③ 条目没命中强「没拿到结论」标记 → 跳过（它没说这一轮没结论）；
      ④ 账本 status=FAILED 时：账本**自述交付物缺陷** → 跳过；账本
         文案**没命中**强标记 → 跳过 —— 执行器跑完了、给了裁决，
         那就是结论，不许洗；
      ⑤ 其余才还原成 ``UNKNOWN`` / ``infra`` / ``deterministic``。

    这里的「强标记」是 :data:`NO_CONCLUSION_MARKERS`：只收**明说没
    拿到结论**的句子。「须重跑 / no verdict / must be re-run」那一族
    （:data:`RE_RUN_MARKERS`）说的是「再跑一遍」—— 那是有结论**之后**
    的动作，不是「这一轮没有结论」，因此不触发还原。

    还原做三件事：状态回 ``UNKNOWN``，类落成 ``infra`` /
    ``deterministic``，以及把这一条从需求偏离里摘掉（一条「偏离」是
    对交付物的判决，而这一条没有判决可下）。轮次的结论随后由
    :func:`_derive_overall_status` 重推 —— 一轮「没判」是 ``SKIPPED``，
    不是 ``FAILED``。

    Returns:
        是否改动了任何一条。
    """
    report_results = report_data.get("verification_results")
    if not isinstance(report_results, list):
        return False

    ledger = {
        str(er.get("id") or "").strip(): er
        for er in ((execution_results or {}).get("execution_results") or [])
        if isinstance(er, dict)
    }

    restored = False
    restored_ids: Set[str] = set()
    for entry in report_results:
        if not isinstance(entry, dict):
            continue
        vp_id = str(entry.get("id") or "").strip()
        # ⓪ 账本优先：账本说 UNKNOWN 的点，判定层写什么都是猜 ——
        #    还原成 UNKNOWN / infra / deterministic，摘掉它的需求偏离。
        ledger_entry = ledger.get(vp_id) if vp_id else None
        if ledger_entry is not None and str(
            ledger_entry.get("status") or ""
        ).strip().upper() == VERDICT_UNKNOWN:
            entry["status"] = VERDICT_UNKNOWN
            entry["failure_class"] = INFRA_FAILURE_CLASS
            entry["failure_class_source"] = DETERMINISTIC_FAILURE_CLASS_SOURCE
            restored = True
            restored_ids.add(vp_id)
            continue
        # ① 只有 FAILED 的条目才可能被误判成失败。
        if str(entry.get("status") or "").strip().upper() != "FAILED":
            continue
        text = _entry_text(entry)
        # ② 条目自己说了交付物的毛病 → 它是有结论的，不许洗成 UNKNOWN。
        if _claims_deliverable_defect(text):
            continue
        # ③ 条目没有**明说**本轮没拿到结论 → 没触发条件，不许动它。
        if not _contains_marker(text, NO_CONCLUSION_MARKERS):
            continue
        source = ledger.get(vp_id)
        if source is not None and str(
            source.get("status") or ""
        ).strip().upper() == "FAILED":
            ledger_text = _entry_text(source)
            # ④ 账本自己判了失败 —— 它要么说的是交付物的毛病（那是
            #    结论），要么根本没提「没拿到结论」（那也是结论：执行器
            #    跑完了，给了裁决）。两种都不许洗。
            if _claims_deliverable_defect(ledger_text):
                continue
            if not _contains_marker(ledger_text, NO_CONCLUSION_MARKERS):
                continue
        # ⑤ 到这里才是「这一轮确实没拿到结论」。
        entry["status"] = VERDICT_UNKNOWN
        entry["failure_class"] = INFRA_FAILURE_CLASS
        entry["failure_class_source"] = DETERMINISTIC_FAILURE_CLASS_SOURCE
        restored = True
        if vp_id:
            restored_ids.add(vp_id)

    if not restored:
        return False

    report_data["verification_results"] = report_results
    report_data["requirement_deviations"] = [
        d for d in (report_data.get("requirement_deviations") or [])
        if str(d.get("verification_point_id")) not in restored_ids
    ]
    # 轮次的结论由**同一份**派生算出来（:func:`_derive_overall_status），
    # 不由判定层那句摘要算 —— 条目才是证据。
    report_data["overall_status"] = _derive_overall_status(
        report_results, report_data.get("requirement_deviations"),
    )
    return True


def _runner_accepts_round(runner: Any) -> bool:
    """Can this runner be handed a ``round_no`` keyword?

    2026-11-10（生产者轮次传递）：``run_ci_verification`` 认 ``round_no``
    —— 它据此把本轮的 ``ci_output.json`` 另存一份
    ``ci_output.round-<n>.json``（证据目录跨轮复用，不另存就会被下一轮覆盖）。

    但**判分的那份 runner 不一定是本框架这份**：加载器每轮重新加载**被测树**
    里的 ``verification_ci_runner``，所以一棵还没升级的树会给回一份**旧
    runner**，签名里没有 ``round_no``。硬传就是 ``TypeError`` —— 而
    ``_run_full_ci_vp`` 把调用包在 ``try``/``except`` 里，进程不会崩，
    **每个 full_ci VP 都会变成 FAILED**（``full_ci runner crashed:
    TypeError``）：一份旧判分器会伪装成一份坏产品。

    所以这里只读**签名**，不猜：

    * 签名里有 ``round_no``（位置或关键字均可）→ 接受；
    * 签名里有 ``**kwargs`` → 接受（它什么都收）；
    * 签名**读不出来**（``TypeError`` / ``ValueError``）→ **不接受** ——
      读不出来的签名不是猜的许可证；
    * ``*args`` 里的 ``round_no`` 不算：那个位置传不进去。

    Args:
        runner: The callable that will be invoked as the runner.

    Returns:
        True when ``round_no`` can be passed as a keyword.
    """
    try:
        signature = inspect.signature(runner)
    except (TypeError, ValueError):
        return False

    for parameter in signature.parameters.values():
        if parameter.kind is inspect.Parameter.VAR_KEYWORD:
            return True
        if parameter.name != "round_no":
            continue
        if parameter.kind in (
            inspect.Parameter.POSITIONAL_OR_KEYWORD,
            inspect.Parameter.KEYWORD_ONLY,
        ):
            return True
    return False


def _ci_runner_kwargs(
    *,
    runner: Any,
    project_dir: Any,
    artifact_dir: Any,
    round_no: Any,
) -> Dict[str, Any]:
    """The keyword arguments to call the CI runner with.

    2026-11-10（生产者轮次传递）：轮次号只在两个条件都成立时才传 ——
    **这一轮有号**（正整数），且**这份 runner 收得下**。少一个都不传：
    传了旧 runner 收不下的参数会把每个 full_ci VP 打成 FAILED，而传了
    第 0 轮会写出一份契约里没有名字的 ``ci_output.round-0.json``。

    Args:
        runner: The runner that will be invoked.
        project_dir: The project the gate runs in.
        artifact_dir: Where the artifacts are written.
        round_no: The round this run belongs to.

    Returns:
        The keyword arguments for the runner call.
    """
    kwargs: Dict[str, Any] = {
        "project_dir": project_dir,
        "artifact_dir": artifact_dir,
    }
    if isinstance(round_no, bool) or not isinstance(round_no, int):
        return kwargs
    if round_no <= 0:
        return kwargs
    if not _runner_accepts_round(runner):
        return kwargs
    kwargs["round_no"] = round_no
    return kwargs



class Orchestrator:
    """Three-phase verification orchestrator for quality assurance.

    The orchestrator owns the end-to-end verification pipeline (planning
    → execution → judgment) and delegates per-VP work to a sub-agent
    surface (``VerificationSubAgent``).  After the Phase C7 split the
    6 phase concerns live under ``backend/verification/``; this class
    is the wire-up point that orchestrates them.
    """

    def __init__(self, plan_dir: Path, project_dir: Path,
                 coding_tool: Optional[CodingTool] = None,
                 verif_repo: Optional[Any] = None,
                 vp_capacity_resolver: Optional[Callable[[], Optional[int]]] = None):
        """
        Initialize verification agent.

        Args:
            plan_dir: Plan directory containing PRD/arch/test documents
            project_dir: Project directory to verify
            coding_tool: Optional coding tool (defaults to ClaudeCodingTool)
            verif_repo: Optional VerificationRepository handle. When
                provided, the per-VP verdict callback routes through
                ``verif_repo.append_verdict`` (single BEGIN IMMEDIATE +
                COMMIT) and produces zero ``verification_*_state.json``
                files.  ``None`` keeps the legacy JSON persistence path.
            vp_capacity_resolver: Returns how many VPs the verification
                scene's providers can serve right now, or ``None`` when
                nothing is derivable. Defaults to
                :func:`_verification_vp_capacity`, which reads the live
                provider set and what is left of their 5-hour budget.
                Injectable because a test that wants to pin a *width*
                should not have to stand up a CC Switch database to do
                it — and because "no bound is derivable" is a real
                answer, which the fallback path has to be exercised
                against.

                **Legacy-path width only (2026-10-13).** The live round
                does not read this: :meth:`run_full_verification` builds
                no width at all, because the provider slot pool decides
                per dispatch. This resolver feeds the gate on the
                production-dead per-group path
                (:meth:`execute_verification_plan_async` →
                :meth:`_execute_group`), which tests and e2e still drive.
                It is retained for that path rather than deleted with it.
        """
        self.plan_dir = Path(plan_dir)
        self.project_dir = Path(project_dir)
        # 2026-10-29 — the tool names the tree under verification.  A
        # tool built without a working root runs its child in the
        # backend server's working directory, which is a different
        # checkout.
        self.coding_tool = coding_tool or ClaudeCodingTool(cwd=self.project_dir, scene="verification")
        self.vp_capacity_resolver = (
            vp_capacity_resolver or _verification_vp_capacity
        )
        # The concurrency the last round actually reached — measured, not
        # declared (see :meth:`_note_vp_capacity`). ``None`` until a
        # round has run; the report paths publish it as-is rather than
        # deriving something, so a report cannot describe a round with a
        # number the round never had.
        self._last_vp_capacity: Optional[int] = None
        # 2026-10-23（工作树指纹基线）：本轮开始时工作树的内容指纹。依据
        # 核对读的是活的树，基线用来判断"读到的还是不是这一轮的那棵树"。
        # ``None`` = 没有基线（非 git 目录 / 探测失败）→ 沿用核对的前一种
        # 行为，不挂起。
        self._round_tree_fingerprint: Optional[str] = None
        # 2026-10-23（挂起的依据核对）：树在核对期间被改过时，这次核对
        # 不能据以降级 —— 它被挂到这里等人工复核，子 agent 的原结论保留。
        # 每一项是 ``(vp_id, vp, verdict)``；不去重、不覆盖：同一个 VP
        # 多次进入核对是多次独立观察，都要留住。
        self._deferred_evidence_checks: list[tuple[str, dict, dict]] = []
        # Task-11 subagent callback chain: when set, the executor's
        # verdict recording path writes via VerificationRepository
        # instead of ``atomic_write_json`` to a per-plan JSON file.
        self.verif_repo = verif_repo

        # Prepend project's venv bin to PATH so that the LLM sub-agent's
        # Bash tool calls (which inherit the backend's environment via
        # subprocess inheritance) can resolve `pytest`, `python`, etc.
        # without requiring the LLM to manually `source` the venv.
        # _wrap_command_with_env handles the automated_test path; this
        # handles the ui_validation/code_review LLM-Bash path.
        # The venv-detection logic is duplicated here intentionally —
        # keeping it minimal (one line of PATH prepend) and idempotent
        # (if the venv bin is already on PATH, this is a no-op).
        if self.project_dir:
            venv_bin = None
            for rel in ["venv1/bin", "venv/bin", ".venv/bin"]:
                candidate = self.project_dir / rel
                if candidate.is_dir():
                    venv_bin = str(candidate.resolve())
                    break
            if venv_bin:
                current_path = os.environ.get("PATH", "")
                if venv_bin not in current_path.split(":"):
                    os.environ["PATH"] = f"{venv_bin}:{current_path}"
                    if hasattr(self, 'persistence') and self.persistence:
                        try:
                            self.persistence.write_verification_point_log(
                                "__init__",
                                "venv_path_prepended",
                                {"venv_bin": venv_bin, "new_path_prefix": venv_bin},
                            )
                        except Exception:
                            pass

        # File paths
        self.prd_file = self.plan_dir / "prd.md"
        # Structured logger for the hard-timeout routing events
        # (``vp_hard_timeout_routing_to_split`` etc.). The call sites
        # use the ``ExecutionLogger`` event-style signature — without
        # a logger assigned, the ``if self.logger`` guards in
        # ``_run_single_vp_async`` raised AttributeError on the
        # *first* hard timeout and the split path silently degraded
        # to a generic FAILED result (2026-09-13 bugfix, surfaced by
        # TestSplitOnTimeout). Falls back to a stdlib logger when the
        # ExecutionLogger cannot write (e.g. read-only plans dir) so
        # the attribute always exists.
        self.prd_json_file = self.plan_dir / "prd.json"
        self.arch_file = self.plan_dir / "arch-design.md"
        self.test_file = self.plan_dir / "test-design.md"
        self.verification_plan_file = self.plan_dir / "verification_plan.json"
        self.verification_report_file = self.plan_dir / "verification_report.json"

        # Persistence manager
        self.persistence = VerificationPersistenceManager(self.plan_dir)

        # Structured event logger (same convention as ``agent.py``):
        # writes JSON lines to ``<plans_dir>/<plan_id>/execution.log``.
        # The hard-timeout call sites pass ``vp_id=...`` which only
        # ``ExecutionLogger``-style loggers understand, so the stdlib
        # fallback is wrapped in an adapter that drops unknown kwargs.
        try:
            from execution_logger import ExecutionLogger
            self.logger = ExecutionLogger(self.plan_dir.name)
        except Exception:  # noqa: BLE001 — logging must never break init
            self.logger = logging.getLogger(
                f"verification.{self.plan_dir.name}"
            )

        # Timeout policy (per-VP override > per-method default > global default).
        # Loaded from verification.yaml when present; falls back to the
        # hard-coded numbers that were previously inlined in
        # ``_execute_*`` so behaviour is unchanged for callers that do
        # not provide a yaml.
        self.timeout_policy: TimeoutPolicy = TimeoutPolicy.from_yaml(
            os.getenv(
                "VERIFICATION_CONFIG_PATH",
                str(Path(__file__).parent / "configs" / "verification.yaml"),
            )
        )

        # Current round number (will be set when running verification)
        self._current_round = 0

        # 2026-11-09（VP-049）：本轮判定用的模块的解析缓存（按
        # ``(project_dir, round)`` 记）。轮次开始时整个丢掉，每轮重新解析
        # —— 长驻进程不能拿着一份陈旧的模块判定一整轮。
        self._harness_modules_cache: Dict[Any, LoadedHarness] = {}

        # 2026-11-06（本轮起点）：本轮**开始**的时刻（ISO-8601 UTC）。
        #
        # 轮次可以退回（``reset_rounds`` 把轮次号拨回 1），而
        # ``round-<n>/`` 下的拒绝记录不会跟着清 —— 于是昨天留下的记录会被
        # 当成今天的证据，把整轮 VP 误判成 ``verifier_mutated_tree``。
        # 读拒绝账本时按这个起点过滤掉"本轮开工之前"写的记录。
        #
        # 它在**轮次开始时**记下，并落盘到
        # ``<plan_dir>/vp_write_scope/rounds/round-<n>.started``：中途重启
        # 后端后，这一轮是**接着跑的**，起点必须还是那个起点，不能因为进程
        # 换了一个就退化成"全读"。
        self._round_started_at: Optional[str] = None

        # 2026-11-03（arch 决策点 2 —— infra 的跨轮有界重试与 provider
        # 重选）：这一轮的 infra 尝试记在哪个账本上，以及上一次尝试用的
        # 哪家 provider。
        #
        # 账本落在 plan 目录里（跨轮落盘），因为自动循环的每一轮都会新建
        # orchestrator 实例 —— 存在实例内存里的账本每轮都是空的。
        #
        # ``verification.infra_retry`` 在 ``verification`` 包里，而那个包的
        # ``__init__`` 会导入 ``verification.orchestrator``，后者又导入
        # **本模块** —— 所以模块级 import 是环。这里 import：环只在模块
        # 导入期成立，运行时早就安全了。
        from verification.infra_retry import InfraRetryLedger

        self._infra_retry_ledger = InfraRetryLedger(self.plan_dir)
        # VP → provider 的映射："这个 VP 上一次是用哪家 provider 试的"。
        # 记账时要记它（下一轮换家的依据），排除集要从它算出来。
        self._last_attempt_provider: Dict[str, str] = {}

        # Per-verification-round memoisation for the binary
        # freshness check.
        #
        # 2026-10-14: the comment that used to sit here claimed
        # ``run_two_phase_loop`` cleared this at the start of each
        # round. It never did — nothing in the codebase called
        # ``FreshnessCache.clear()``, so one cache lived from ``__init__``
        # until the orchestrator died and last round's stale verdict was
        # carried into the next one. ``run_full_verification`` now calls
        # ``clear()`` at the top of each round (see there).
        self._freshness_cache = FreshnessCache()

        # 2026-10-14: at most ONE rebuild per
        # (project, kind) per round, shared by the preflight arm and
        # every VP arm. Before this, N VPs judging the same binary stale
        # each ran their own BinaryRebuildAgent against the same
        # target/debug, and cargo's file lock serialised them into a
        # queue that starved the round. See
        # :class:`_BinaryRebuildCoordinator`.
        self._rebuild_coordinator = _BinaryRebuildCoordinator()

        # 2026-10-29（base drift 预检）：本轮最后一次漂移检查的报告。
        # ``None`` = 还没查过（或者查的那次没能给出报告）。
        #
        # 读它的地方一律用 ``getattr(self, "_last_base_drift_report", None)``：
        # 有一批测试是用 ``Orchestrator.__new__`` 造实例的，那条路上
        # ``__init__`` 根本没跑过，直接 ``self._last_base_drift_report``
        # 会抛 AttributeError。
        self._last_base_drift_report = None

        # 2026-09-16 service-freshness preflight ("VP0") state. The
        # round-start preflight (``_preflight_service_freshness``)
        # fills ``_blocked_service_ports`` when a service port the
        # plan depends on could not be restarted; the per-VP runner
        # then short-circuits any VP referencing a blocked port to a
        # BLOCKED verdict instead of burning a sub-agent on a
        # connection-refused failure. Reset on every preflight run.
        self._blocked_service_ports: set = set()
        self._last_service_freshness_report: Optional[Any] = None
        #: 2026-09-18 plan-level service declarations (C1). Parsed once
        #: per round by :meth:`_normalize_service_declarations` from the
        #: plan's ``services`` block; keyed by service name. The
        #: preflight starts these services and the executor resolves
        #: ``{{svc.<name>.<field>}}`` placeholders through them.
        #: Empty for legacy plans (no ``services`` block), which keep
        #: the old regex-scrape behaviour.
        self._service_declarations: Dict[str, Any] = {}
        self._service_declaration_report: Optional[Any] = None
        #: 2026-09-18 C2: what the round's declared services look like
        #: after the preflight tried to bring them up (who was spawned,
        #: who was adopted, which ports are blocked). ``None`` for
        #: legacy plans, which use the scrape-and-restart path instead.
        self._service_runtime_map: Optional[Any] = None
        #: 2026-10-25 (repair-r1-22) — the service instance each
        #: declared service is **bound** to for this round.  The
        #: binding is what a VP's request is built from: it is the
        #: runtime object the ``ensure`` returned, so a runtime map
        #: that is rewritten later cannot move the address under a VP
        #: that is talking to a healthy instance.  Keyed by service
        #: name; empty for legacy plans (no ``services`` block).
        self._service_bindings: Dict[str, _BoundService] = {}
        #: 2026-10-24 — per-VP service liveness recovery.  The
        #: round-start preflight starts the declared services **once**;
        #: a service that dies *after* that stays dead for the rest of
        #: the round, and every VP that talks to it is graded on the
        #: connection refusal.  These carry the recovery's state:
        #: the lock that keeps N concurrent VPs from starting N copies
        #: of the same service, and the services whose recovery already
        #: failed this round (one attempt each — a service that cannot
        #: be brought back must not be retried by every later VP).
        self._service_reensure_lock: Optional["asyncio.Lock"] = None
        self._service_reensure_lock_loop: Optional[Any] = None
        self._service_reensure_failed: set = set()
        #: 2026-10-26 — the **self-check** records: what each service
        #: answered when it was last asked over the guarded road, keyed
        #: by ``(service, port)``.  The record is what the round's
        #: adoption gates produce, and the one precondition reuses it
        #: instead of asking the same service a second time.
        self._service_self_check_records: Dict[Tuple[str, int], Dict[str, Any]] = {}
        #: 2026-10-25 (repair-r1-24) — the ports whose service the round
        #: could **not** reach after a re-ensure, and why.  The
        #: blocked-port gate turns these into BLOCKED verdicts that carry
        #: the ``service_unreachable`` code, so a report reader can tell
        #: "the plumbing died" from "the project answered wrong".
        self._service_unreachable: Dict[int, str] = {}
        #: 2026-10-25 (repair-r1-26) — did the **environment** fail this
        #: round?  A request that never reached its service is not a
        #: verdict about the product, so it is BLOCKED, and the round
        #: that produced it is blocked as a whole: every one of its
        #: results is recorded BLOCKED and the upper layer re-runs the
        #: round instead of repairing a product that was never asked.
        #: The per-VP details say which address was called and what the
        #: transport said about it.
        self._environment_blocked: bool = False
        self._environment_blocked_details: List[Dict[str, Any]] = []
        #: The round event is written once per round, not once per VP.
        self._environment_blocked_event_written: bool = False
        #: 2026-10-25 (repair-r1-32) — has this round already spent its
        #: one automatic re-run of the points the environment blocked?
        #: At most one: a second look at a service that is still not
        #: serving buys nothing but cost.
        self._environment_rerun_attempted: bool = False
        #: 2026-10-26 — has this round already checked its own evidence
        #: against itself?  At most once: a second look at the same
        #: evidence buys nothing but cost, and the point of the check is
        #: that it happens **before** the report is built.
        self._round_evidence_reconciled: bool = False
        #: The round's own per-point dispatcher, kept so the re-run can
        #: grade the points it re-runs by exactly the rules the first
        #: attempt used.
        self._vp_dispatch_runner: Optional[Any] = None
        #: The plan **before** its ``{{svc.*}}`` placeholders were
        #: resolved.  Re-resolving after a service moved needs the
        #: unresolved source — a resolved copy cannot be resolved again.
        self._unresolved_plan_data: Optional[dict] = None
        #: The executor's VPs by id — where a re-resolution writes the
        #: service's new address.
        self._executor_vps_by_id: Dict[str, dict] = {}
        #: 2026-10-24 — the data plane each declared service was serving
        #: when the round started.  A live port is **not** proof that the
        #: right instance is behind it: the production round talked to
        #: an instance whose ``/health/data`` answered with an empty
        #: database, and every assertion after that ran against the
        #: wrong data.  Keyed by service name; only the services that
        #: answered the probe are recorded — a service that does not
        #: speak ``/health/data`` is never gated.
        self._data_plane_fingerprints: Dict[str, Any] = {}
        #: The services whose one re-ensure this round already spent.
        #: The round may bring a lost instance back **once**; the VPs
        #: after that go straight to BLOCKED instead of each paying for
        #: another start.
        self._data_plane_reensure_spent: set = set()
        #: 2026-10-25 — the **identity** of the instance each declared
        #: service was serving when the round's ``ensure`` produced it.
        #: A live port is not proof that the round's own instance is
        #: behind it: the production round's address belonged to an
        #: instance it had never started, and no amount of ``200 OK``
        #: makes the two the same.  The ``instance`` block the service
        #: publishes about itself is what settles it — the boot id says
        #: *which process*, the plans tree and the state database's
        #: inode say *which data*.  Keyed by service name; a service
        #: that publishes no block is never gated.
        self._service_instance_identity: Dict[str, Dict[str, Any]] = {}
        #: 2026-10-25 (repair-r1-31) — **where every VP of this round
        #: was sent**.  The production round's evidence said only
        #: ``Errno 61``, which cannot tell "the service is down" from
        #: "the request never reached the code under test".  Each
        #: record carries the URL, the port it names, the port the
        #: round's ``ensure`` bound, the pid and boot id behind that
        #: binding, and how many times the request was attempted.
        #: Keyed by vp id; empty for a VP that never dispatched.
        self._vp_address_records: Dict[str, Dict[str, Any]] = {}
        #: How many times each VP's request was **attempted** this
        #: round.  ``0`` means "no request was ever sent" — the
        #: difference between a request that failed and a request that
        #: never happened.
        self._vp_attempts: Dict[str, int] = {}
        #: The round's own request id — one for every VP of the round,
        #: so their evidence can be compared horizontally.
        self._round_request_id: str = ""
        #: The instance blocks the round has **observed** this round,
        #: keyed by the port they were read from.  The round reads
        #: ``/health/data`` anyway when it gates on an instance's
        #: identity; the answer it gets there is the answer to "who is
        #: listening on that port", and a bookkeeping field must not
        #: make the service answer a **new** question.
        self._observed_instances: Dict[int, Dict[str, Any]] = {}
        #: 2026-10-26 — **who was serving the address**, on both sides of
        #: every dispatch.  The production round knew the address it
        #: aimed at and nothing about the instance answering there, so a
        #: refusal on that address could not be told apart from "the
        #: port changed hands while the request was in flight".  Each
        #: record carries the snapshot taken before the request and the
        #: one taken after it.  Keyed by vp id.
        self._vp_serving_snapshots: Dict[str, Dict[str, Any]] = {}
        #: The instance that served the round's **first** dispatch — the
        #: "before" of the round-level handover record.
        self._round_serving_snapshot: Optional[Dict[str, Any]] = None
        #: The port that snapshot was read from, so the round can ask
        #: the same address again when the round ends.
        self._round_serving_port: Optional[int] = None
        #: The handovers the round saw, one per dispatch whose address
        #: changed hands.  The round's own reconciliation reads them, so
        #: a contradicted point gets the **one** second look every other
        #: contradicted point gets.
        self._instance_handover_conflicts: List[Dict[str, Any]] = []
        #: 2026-10-26 — the round's **instance epoch**: the identity of the
        #: instance whose answers this round accepts.  Established from the
        #: first successful read of ``/health/data`` and compared before
        #: every dispatch after that.  ``None`` means the round has not
        #: named an instance yet — either it has no service to ask, or the
        #: service does not identify itself.
        self._instance_epoch: Optional[Dict[str, Any]] = None
        #: The comparable form of the epoch — ``pid@boot_id``.
        self._instance_epoch_token: str = ""
        #: The epoch each verification point was dispatched under, keyed by
        #: vp id.  A point whose epoch is no longer the round's was
        #: answered by an instance the round cannot place.
        self._vp_epoch_tokens: Dict[str, str] = {}
        #: The epoch changes the round saw.  The round's own reconciliation
        #: reads them, so a point answered under a stale epoch gets the
        #: **one** second look every other contradicted point gets.
        self._instance_epoch_conflicts: List[Dict[str, Any]] = []

        #: 2026-10-24 (repair-r3-16): **why** a port is blocked.  The
        #: preflight's diagnosis (exit code, first error, log tail) used
        #: to die in a ``logger.warning`` with the process; a blocked
        #: port now carries its reason all the way into the verdict's
        #: evidence, so the next round — and the operator — can read it.
        self._blocked_service_details: Dict[int, str] = {}
        #: 2026-10-24: per-round single-flight for the **recoverable**
        #: service gate.  A round has a dozen VPs pointing at the same
        #: declared service; they must share ONE start attempt, or they
        #: start a dozen copies that fight over the port — and the
        #: losers of that fight are the ones whose start command exits
        #: with EADDRINUSE, which is how "the service can start" turns
        #: into "the service cannot start".
        self._service_recovery_locks: Dict[int, threading.Lock] = {}
        self._service_recovery_guard = threading.Lock()
        #: port → whether this round's recovery attempt brought it up.
        self._service_recovery_outcomes: Dict[int, bool] = {}
        #: 阶段归一化摘要（Phase 1/2 计数 + 被兜底提升的 VP），由
        #: :meth:`generate_verification_plan` 填充，供审计/展示读取。
        self._last_phase_summary: Dict[str, Any] = {}
        #: 2026-10-25 (repair-r1-33) — the round's **service
        #: preflight**: the question "may this round dispatch its
        #: verification points at all?".  Installed by the verification
        #: loop (which owns the question) and called by the agent
        #: (which owns the services) right after the round-start
        #: preflight has brought the services up, and before the first
        #: verification point is dispatched.  ``None`` means no
        #: preflight was installed — the round runs as it always did.
        self._round_service_preflight: Optional[
            Callable[[], Optional[Dict[str, Any]]]
        ] = None

    def _note_vp_capacity(self, peak: Optional[int]) -> None:
        """Record the concurrency the round reached, for the report to quote.

        **Measured, not declared.** The round carries no width any more,
        so there is nothing to note *before* it and nothing to derive
        during it: the provider slot pool decides, per dispatch, how many
        verification points may be in flight
        (:func:`dynamic_provider_concurrency.acquire_provider_with_dynamic_capacity`).
        What the round actually reached is
        :attr:`base_executor.BaseExecutor.peak_in_flight` — items inside
        the runner at the same moment — and that is what this records.

        The alternative was to re-read the live pool at report time, and
        it is wrong twice over: it costs a CC Switch round-trip to
        describe a run that is already over, and it answers a *different*
        question — what the fleet looks like now — while claiming to
        describe what the run did. A measured peak cannot have that
        problem, because it is not a claim about anything but the past.

        ``None`` means "nothing measured" and is never recorded: a report
        built before the round (or on a plan with nothing to run) has no
        peak, and publishing a number there would be inventing one.
        """
        if peak is not None:
            self._last_vp_capacity = int(peak)

    def _report_vp_capacity(self) -> Optional[int]:
        """The concurrency to publish: what the round measured, else ``None``.

        No live fallback. The old one answered "what would the gate use
        if a round started now", which was a width; this field is a
        measurement of a round that happened. Substituting one for the
        other would put the old lie back under a new name.
        """
        return self._last_vp_capacity

    def _normalize_service_declarations(self, plan_data: dict) -> dict:
        """Parse + validate the plan's ``services`` block and annotate
        the plan with what it says (2026-09-18 C1).

        Runs on **both** plan paths — the fresh-generation path and the
        on-disk-reuse path — so a plan written before this schema
        existed is inspected with exactly the same rules as a new one.
        A legacy plan simply has no ``services`` key, parses to an
        empty :class:`DeclarationParseResult` with ``block_present =
        False``, and keeps the old scrape-the-command-text behaviour.

        What it does:

          * stores the declarations on ``self`` for the preflight
            (C2 start-once) and the executor (placeholder resolution);
          * logs one ``service_declarations_parsed`` event with the
            full parse result, so the round's JSONL shows what the
            system believed the plan's services were;
          * logs each rejected entry (``service_declaration_rejected``)
           — a silently dropped declaration is how a round ends up
            running against a port nobody started;
          * annotates every VP that references a service wrongly
            (unknown name, unknown field, or a hardcoded port belonging
            to a declared service) with ``service_reference_issues``,
            and logs each one. The annotation is *not* a verdict — C2
            turns an unresolved reference into a BLOCKED verdict at
            execution time; here it is only made visible.

        Never raises: a malformed block must not take the round down.
        """
        try:
            from service_declaration import (
                find_reference_issues,
                parse_declarations,
            )
        except Exception as exc:  # pragma: no cover - defensive
            logger.warning(
                "[service_declaration] unavailable (%s); plan services "
                "will not be validated this round", exc,
            )
            return plan_data

        try:
            result = parse_declarations(plan_data, self.project_dir)
        except Exception as exc:  # pragma: no cover - parse never raises
            logger.warning(
                "[service_declaration] parse failed (%s); continuing", exc,
            )
            return plan_data

        self._service_declaration_report = result
        self._service_declarations = result.by_name()

        self._safe_log_freshness_event(
            "__plan__", "service_declarations_parsed", result.to_dict(),
        )
        for issue in result.issues:
            logger.warning(
                "[service_declaration] rejected entry #%s (%s): %s",
                issue.index, issue.name or "<unnamed>", issue.reason,
            )
            self._safe_log_freshness_event(
                "__plan__", "service_declaration_rejected", issue.to_dict(),
            )

        if not isinstance(plan_data, dict):
            return plan_data
        try:
            ref_issues = find_reference_issues(plan_data, self._service_declarations)
        except Exception as exc:  # pragma: no cover - defensive
            logger.warning(
                "[service_declaration] reference check failed (%s)", exc,
            )
            return plan_data
        if ref_issues:
            by_vp: Dict[str, List[Dict[str, Any]]] = {}
            for issue in ref_issues:
                by_vp.setdefault(issue.vp_id, []).append(issue.to_dict())
                self._safe_log_freshness_event(
                    issue.vp_id, "service_reference_issue", issue.to_dict(),
                )
            annotated_vps = plan_data.get("verification_points")
            if not isinstance(annotated_vps, list):
                return plan_data
            for vp in annotated_vps:
                if isinstance(vp, dict) and str(vp.get("id")) in by_vp:
                    vp["service_reference_issues"] = by_vp[str(vp.get("id"))]
        return plan_data

    def _service_reference_report(self, plan_data: dict) -> List[Dict[str, Any]]:
        """Per-VP service-reference violations, shaped for the plan
        regeneration feedback (2026-09-18 C2).

        Reads the ``service_reference_issues`` annotations that
        :meth:`_normalize_service_declarations` just wrote. Kept as a
        separate pass rather than returned from the normaliser because
        the reuse path and the generate path both call the normaliser
        but only the generate path can regenerate.
        """
        if not isinstance(plan_data, dict):
            return []
        report: List[Dict[str, Any]] = []
        vps = plan_data.get("verification_points")
        if not isinstance(vps, list):
            return report
        for vp in vps:
            if not isinstance(vp, dict):
                continue
            issues = vp.get("service_reference_issues")
            if not issues:
                continue
            report.append({
                "id": str(vp.get("id", "unknown")),
                "title": str(vp.get("title", "")),
                "issues": [
                    str(i.get("detail", i)) if isinstance(i, dict) else str(i)
                    for i in issues
                ],
            })
        return report

    def _api_schema_report(self, plan_data: dict) -> List[Dict[str, Any]]:
        """``api_test`` VPs whose request/assertions schema is unusable.

        Shaped like :meth:`_service_reference_report` so both can ride
        the same regeneration loop. Without this the planner could emit
        an ``api_test`` with no assertions — which the deterministic
        runner would then grade FAILED — and the round would burn a
        cycle discovering a plan defect the generator could have been
        told about for free.
        """
        if not isinstance(plan_data, dict):
            return []
        try:
            from verification_api_runner import validate_vp
        except Exception as exc:  # pragma: no cover - defensive
            logger.warning("[api_runner] schema validator unavailable: %s", exc)
            return []
        report: List[Dict[str, Any]] = []
        vps = plan_data.get("verification_points")
        if not isinstance(vps, list):
            return report
        for vp in vps:
            if not isinstance(vp, dict):
                continue
            if str(vp.get("verification_method") or "") != "api_test":
                continue
            issues = validate_vp(vp)
            if not issues:
                continue
            report.append({
                "id": str(vp.get("id", "unknown")),
                "title": str(vp.get("title", "")),
                "issues": [i.detail for i in issues],
            })
        return report

    def _ci_entry_report(self, plan_data: dict) -> List[Dict[str, Any]]:
        """``full_ci`` VPs whose ``ci_entry`` cannot be run as written.

        Shaped like :meth:`_api_schema_report` so both ride the same
        regeneration loop.  Without this a plan can carry an entry that
        was never going to work — an inline compound command, an entry
        that narrows the gate, an entry pointing at a script the repo
        does not have — and the defect only shows up in the **execution**
        phase, where it costs a whole round.

        ``verification_ci_runner.validate_vp`` promised to be "called at
        plan-generation time" since 2026-11-05; this method is that call
        site.  The **shape** contract (one call to the project's adapter
        script) is what makes it worth wiring: the entry a planner
        writes is the thing the whole-repo gate is judged by.

        ``project_dir`` is passed so the existence check is real: an
        entry naming a repo script that does not exist cannot pass, and
        finding that out now is far cheaper than finding it out after a
        40-minute round.

        The **execution**-time contract is deliberately different:
        ``run_ci_verification`` calls ``validate_vp`` with
        ``require_single_entry=False`` so that historical plans with a
        compound entry still run.  Plan time rejects the shape; run time
        accepts it.
        """
        if not isinstance(plan_data, dict):
            return []
        try:
            from verification_ci_runner import validate_vp
        except Exception as exc:  # pragma: no cover - defensive
            logger.warning("[ci_runner] schema validator unavailable: %s", exc)
            return []
        report: List[Dict[str, Any]] = []
        vps = plan_data.get("verification_points")
        if not isinstance(vps, list):
            return report
        for vp in vps:
            if not isinstance(vp, dict):
                continue
            if str(vp.get("verification_method") or "") != "full_ci":
                continue
            try:
                issues = validate_vp(vp, project_dir=self.project_dir)
            except Exception as exc:  # pragma: no cover - defensive
                logger.warning(
                    "[ci_runner] could not validate %s: %s",
                    vp.get("id"), exc,
                )
                continue
            if not issues:
                continue
            report.append({
                "id": str(vp.get("id", "unknown")),
                "title": str(vp.get("title", "")),
                "issues": [i.detail for i in issues],
            })
        return report

    def _annotate_reused_ci_entry_violations(
        self, plan_data: dict,
    ) -> List[Dict[str, Any]]:
        """Write the ``ci_entry`` violations onto a reused plan (in place).

        The reuse path **annotates, never blocks** — same intent as
        :meth:`_annotate_gate_completeness`, opposite strength from
        :class:`ApiTestSchemaViolation`.

        Why the strength differs: an ``api_test`` VP whose assertions the
        runner cannot parse is judged FAILED no matter what the service
        does — the runner will never be able to decide it, so refusing
        to reuse the plan is the only honest move.  A ``ci_entry`` that
        breaks the *shape* contract is different: the frozen entry on
        disk **runs** (the execution-time contract does not check the
        shape), so blocking it would fail this round for a defect the
        runner can actually work around.  The gap must be visible, but
        it must not stop the round.
        """
        violations = self._ci_entry_report(plan_data)
        if not violations:
            return []
        vps = plan_data.get("verification_points")
        if isinstance(vps, list):
            by_id = {}
            for vp in vps:
                if isinstance(vp, dict):
                    by_id.setdefault(str(vp.get("id", "unknown")), vp)
            for violation in violations:
                vp = by_id.get(str(violation.get("id")))
                if vp is not None:
                    vp[CI_ENTRY_ISSUES_FIELD] = list(violation["issues"])
        plan_data[CI_ENTRY_VIOLATION_FIELD] = {"violations": violations}
        logger.warning(
            "[Verification] reused plan has %d full_ci VP(s) whose ci_entry "
            "does not meet the plan contract (annotated, not blocking): %s",
            len(violations),
            [v["id"] for v in violations],
        )
        # 注解只在内存里 —— 复用路径不写盘。缺口要**看得见**，就得进那一轮
        # 的日志（与 ``_annotate_gate_completeness`` 同一套路）。
        self._safe_log_freshness_event(
            "__plan__",
            "ci_entry_violation_on_reused_plan",
            {"violations": violations},
        )
        return violations

    def _collect_prd_acceptance(self) -> List[str]:
        """The PRD's acceptance criteria, as plain strings.

        Read from ``prd.json`` rather than from the markdown so the
        coverage check sees the same list the planner was shown. An
        unreadable or absent PRD yields ``[]``, which disables the
        check rather than failing the round — a plan that exists
        without a PRD is already reported elsewhere.
        """
        from verification_plan_delta import collect_acceptance

        try:
            return collect_acceptance(self.plan_dir)
        except Exception:  # noqa: BLE001 - never fail planning on this
            logger.warning(
                "[verification] could not read PRD acceptance criteria; "
                "the coverage check is disabled for this round",
                exc_info=True,
            )
            return []

    def _violation_fix_guidance(
        self,
        service_violations: List[Dict[str, Any]],
        api_schema_violations: Optional[List[Dict[str, Any]]] = None,
        gate_gaps: Optional[List[Dict[str, Any]]] = None,
        ci_entry_violations: Optional[List[Dict[str, Any]]] = None,
    ) -> str:
        """The "how to fix it" half of the regeneration prompt.

        Split out so every violation family can carry its own guidance
        without one family's wording leaking into another's case — a
        plan rejected only for a missing service declaration should not
        be lectured about bounded commands.
        """
        parts: List[str] = []
        if service_violations:
            names = ", ".join(sorted(self._service_declarations)) or "(none)"
            parts.append(
                "对「服务引用违规」的那些：端口只能在计划顶层的 "
                "`services` 数组里声明一次，VP 不得写死端口、也不得用 "
                "`nohup ... &` 之类自己启动服务——服务由系统统一启动一次，"
                f"VP 只能按名字引用。当前已声明的服务：{names}。"
                "可用的占位符：`{{svc.<name>.url}}` / `{{svc.<name>.port}}` "
                "/ `{{svc.<name>.host}}` / `{{svc.<name>.health_url}}`。"
                "如果某条 VP 依赖的服务还没有声明，请先把它加进 `services` "
                "（给出 `name` / `port` / `start_cmd`），再在 VP 里按名字引用。"
            )
        if api_schema_violations:
            parts.append(
                "对「api_test 断言不合规」的那些：`api_test` 由框架执行、"
                "没有 LLM 参与判定，所以每条 VP 必须给出：\n"
                "  · `request`：`{\"method\": \"GET|POST|PUT|PATCH|DELETE\", "
                "\"url\": \"{{svc.<name>.url}}/路径\"}`，url 里不要写死主机端口；\n"
                "  · `assertions`：非空列表。每条 = 一个主语 + 一个比较符。\n"
                "      自带期望值的主语：`{\"status\": 200}` / "
                "`{\"status\": [200, 201]}` / `{\"body_contains\": \"…\"}` / "
                "`{\"body_not_contains\": \"…\"}`（不要再加比较符）；\n"
                "      需要比较符的主语：`{\"json_path\": \"$.a.b\", \"equals\": \"…\"}`、"
                "`{\"header\": \"content-type\", \"contains\": \"json\"}`。\n"
                "    可选比较符：equals / not_equals / contains / not_contains / "
                "exists / matches / in / not_in / gt / gte / lt / lte / "
                "length_gte / length_lte / length_equals。\n"
                "  **主语只能用上面这几个，不要自己发明拼法。** 表外的键（哪怕"
                "看起来很对称）会让**整条 VP** 在 schema 阶段被拒，一条断言都发不"
                "出去，包括同一 VP 里本来正确的那些。负向契约（响应体里不得出现"
                "某个串）写成 `{\"body_not_contains\": \"…\"}` —— "
                "`json_path` + `not_contains` **不是替代品**：它要求响应是 JSON "
                "且该路径可解析，而泄露发生在原始响应体上。\n"
                "  只写主语不写比较符（如 `{\"json_path\": \"$.a\"}`）不合规 —— "
                "它永远不会失败。期望的 4xx/5xx 也是合法断言。"
            )
        if gate_gaps:
            parts.append(
                "对「Phase 2 全量关卡缺失」的那些：项目里存在全量入口就必须有"
                "对应关卡 —— \n"
                "  · CI 总入口 → `verification_phase: 2` / `phase_order: 1` / "
                "`verification_method: \"full_ci\"`，并给出 `ci_entry`"
                "（该入口在项目根目录下可直接执行的命令）；\n"
                "  · 全量 E2E 套件 → `verification_phase: 2` / "
                "`phase_order: 2` / `verification_method: \"e2e\"`，"
                "`target_url` 用服务占位符写。\n"
                "  **只补缺的那几条关卡，其余 VP 原样保留。**"
            )
        if ci_entry_violations:
            parts.append(
                "对「整仓门禁入口不合规」的那些：`ci_entry` 必须是**一条命令** —— "
                "对项目门禁脚本的**一次调用**（示例：`bash scripts/ci_gate.sh`，"
                "即项目提供的 CI 适配脚本）。\n"
                "  · **不要写内联复合命令**：`&&` / `||` / `;` / 管道 / 重定向 "
                "一律判为计划不合规 —— 整仓门禁只能由那条适配脚本执行；\n"
                "  · **不要写绝对路径**：入口要写成**仓库内、相对仓库根**的路径"
                "（绝对路径不可移植，而框架对绝对路径不做存在性检查，写错了"
                "不会有人告诉你）；\n"
                "  · **不要在入口里自己造环境**（`ln -sfn` / `mkdir` 之类）："
                "环境由 harness 的 service 启动脚本准备，`ci_entry` 只写仓库里"
                "那条门禁入口；\n"
                "  · 入口不得收窄（点名单个测试文件 / `-k` 选择器 / `::` 节点 "
                "都是 Phase 1 的粒度）。\n"
                "  如果项目里的门禁脚本不叫 `scripts/ci_gate.sh`，就写它自己的"
                "路径（同样必须是仓库内的相对路径），但**只能调用一次**。"
                + self._detected_ci_entry_hints()
            )
        return "".join("\n\n" + p for p in parts)

    def _detected_ci_entry_hints(self) -> str:
        """The gate scripts this repo actually has, as a hint for the planner.

        Without it the guidance can only say "call the adapter script",
        which is useless for a repo whose adapter is called something
        else — the planner would re-emit the same unusable entry on every
        attempt and the regeneration loop would spin.  Never raises: a
        hint is not worth failing a plan over.
        """
        try:
            entries = [
                e for e in detect_full_gate_entries(self.project_dir)
                if e.kind == "ci"
            ]
        except Exception:  # pragma: no cover - defensive
            return ""
        paths: List[str] = []
        for entry in entries:
            evidence = str(entry.evidence)
            if "*" in evidence:
                # 探测到的是**模式**（`scripts/*nightly*`），不是具体文件 ——
                # 把通配符交给规划 LLM，它只会再写一条跑不起来的入口。
                evidence = self._resolve_gate_glob(evidence) or ""
            # 只列**可以直接调用**的门禁脚本：CI workflow 文件不是入口。
            if not evidence.startswith("scripts/"):
                continue
            if evidence not in paths:
                paths.append(evidence)
        if not paths:
            return ""
        return (
            "\n  本仓库里探测到的门禁脚本（入口必须调用其中一条，且只调一次）："
            + "、".join(f"`{p}`" for p in paths)
            + "。"
        )

    def _resolve_gate_glob(self, pattern: str) -> Optional[str]:
        """Resolve a detected gate *pattern* to the file it stands for."""
        try:
            root = Path(self.project_dir)
            prefix, _, tail = pattern.rpartition("/")
            base = root / prefix if prefix else root
            if not base.is_dir():
                return None
            for hit in sorted(base.glob(tail)):
                if hit.is_file():
                    return str(hit.relative_to(root))
        except Exception:  # pragma: no cover - defensive
            return None
        return None

    def _normalize_legacy_methods(self, plan_data: dict) -> dict:
        """Retire VPs whose ``verification_method`` no longer exists.

        ``automated_test`` and ``manual_check`` were removed on
        2026-09-18 (see ``verification_subagent.SUPPORTED_METHODS`` for
        why). A plan written before that — or one the planner still
        emits them in, until the prompt change takes effect — would
        otherwise blow up at the template lookup.

        Retiring rather than rewriting is deliberate, and it follows the
        2026-09-18 decision that a VP's declared fields are immutable:
        the honest treatment of "this assertion's verification method no
        longer exists" is to mark the point unverified and say so, not
        to silently re-express it as something the framework can pass.
        **The assertion still needs coverage** — the log line and the
        report both name the VP and what it was asserting, so an
        operator can re-express it as ``api_test`` (preferred),
        ``ui_validation`` or ``code_review``.

        Never raises: a malformed plan must not take the round down.
        """
        if not isinstance(plan_data, dict):
            return plan_data
        # 2026-09-18（D2）：这里原本有一个 `except Exception` 兜底，把方法
        # 清单复制了一份字面量。词汇表扩到 5 个方法之后那份拷贝就是陷阱 ——
        # 它会让用新方法的 VP 在归一化路径上被判 obsolete，而执行器照样会
        # 跑它。`verification_subagent` 在同一条 import 路径上、执行期本来
        # 就必须可导入（下面第 3600 行附近就是无条件导入），所以兜底是死
        # 代码，直接去掉。
        # 2026-11-09（VP-049）：方法表跟着**本轮判定用的那一份**走 ——
        # 与子 agent、执行器同一份模块（见 :meth:`_method_tables`）。
        supported_methods, legacy_methods = self._method_tables()

        vps = plan_data.get("verification_points")
        if not isinstance(vps, list):
            return plan_data

        retired: List[Dict[str, Any]] = []
        for vp in vps:
            if not isinstance(vp, dict):
                continue
            method = str(vp.get("verification_method") or "").strip()
            if method in supported_methods:
                continue
            if method in legacy_methods:
                reason = (
                    f"verification_method {method!r} was retired on "
                    f"2026-09-18; this assertion is no longer verified — "
                    f"re-express it as api_test / ui_validation / code_review"
                )
            elif not method:
                reason = (
                    "verification_method is missing; this VP cannot be "
                    "executed — declare one of api_test / ui_validation / "
                    "code_review"
                )
            else:
                reason = (
                    f"verification_method {method!r} is not one of "
                    f"{list(supported_methods)}; this VP cannot be executed"
                )
            vp["obsolete"] = True
            vp["obsolete_reason"] = reason
            retired.append({
                "id": str(vp.get("id", "unknown")),
                "title": str(vp.get("title", "")),
                "method": method or "(missing)",
            })

        if retired:
            logger.warning(
                "[method_retirement] %d VP(s) cannot be executed and will "
                "NOT run: %s",
                len(retired),
                ", ".join(f"{r['id']}({r['method']})" for r in retired),
            )
            for item in retired:
                self._safe_log_freshness_event(
                    item["id"], "verification_method_retired", item,
                )
        return plan_data

    def _maybe_evaluate_plan_delta(
        self,
        plan_data: dict,
        expected_digest: Optional[str] = None,
    ) -> Dict[str, Any]:
        """每轮验证开始前评估 VP 方案的增量（新增 / 废弃）。

        （2026-09-16）：验证是以黑盒角度进行的，VP 阶段的一个 VP 对应的
        是功能而不是某个 task，所以每轮验证开始前都要重新评估当前 VP
        方案的合理性、是否需要增减 VP。新增和废弃 VP 只需要有日志记录，
        不允许修改已有的 VP。

        语义约束（全部由 :mod:`verification_plan_delta` 就地强制执行）：

        * 只允许 ``add`` / ``obsolete``，**修改已有 VP 一律拒绝**并留痕；
        * 新增必须有依据（缺 ``reason`` 直接丢弃）；
        * 新增的 VP 同样要过有界命令门禁 + 语义审计，违规的丢弃并记日志。

        只在**确实有新增任务**时才调用 LLM（第一轮只记基线），失败绝不阻断
        验证——评估是增益，不是门禁。

        增量必须**落盘**（2026-10-22）：以前这里调的是裸 ``apply_delta``
        （只改内存），磁盘上的 ``verification_plan.json`` 一个字节都没动 ——
        于是"作废"下一轮必然复活，替换 VP 也跟着消失，修复任务照旧围绕一条
        已经不成立的判据生成。现在走 :func:`apply_delta_persisted`：读-改-写
        合成一步，失败时磁盘与内存都保持原样。

        Args:
            plan_data: 调用方持有的计划对象（复用路径上是从磁盘读进来的
                那份）。落盘成功后它的内容被换成磁盘上的那一份。
            expected_digest: 读入计划时记下的 sha256。写盘前复核一次：
                计划在增量评估期间被外部改过就放弃这一轮增量，而不是覆盖
                掉别人的改动。
        """
        try:
            from verification_plan_delta import (
                DELTA_SYSTEM_PROMPT,
                PlanDeltaPersistError,
                allocated_vp_ids,
                apply_delta_persisted,
                build_delta_prompt,
                collect_acceptance,
                collect_new_tasks,
                load_delta_state,
                merge_allocated_ids,
                parse_delta_payload,
                save_delta_state,
            )

            state = load_delta_state(self.plan_dir)
            seen = state.get("seen_task_ids")
            # 2026-10-24: 历轮分配出去的 VP id。基础计划（磁盘上的
            # ``verification_plan.json``）每轮被整份复用，增量条目只活在内存
            # 里 —— 不把它们当占位，同一个 id 就会被分两轮（第 3 轮的
            # VP-021/VP-022 在第 4 轮被又分了一次）。而这两个 id 上一轮已经
            # PASSED，resume 路径按 id 跳过执行，报告里留下的就是上一轮的
            # actual_result，被拿去和新 expected_result 比对后判成「验证对象
            # 错位」。占位只落在 delta state，**不改写基础计划**。
            reserved = allocated_vp_ids(state)
            # 2026-10-25（VP-031）：**发号账本**。
            #
            # 这些号已经发出去过 —— 有的落进了计划，有的没有（VP-031 那样
            # 被护栏整条丢掉，只剩一个号）。它们必须被避开：重新发同一个号，
            # 新验证点会继承那个号在 SQLite 里的旧裁决 —— 一次都没跑就记成
            # 失败，或者一次都没跑就被当成"验证通过"而跳过。
            #
            # 账本与上面那份占位读的是**同一个键**（``allocated_vp_ids``）：
            # 一份是过滤过的 id 集合（跳过非 VP-0NN 的脏值），一份是原样的
            # 列表。两边都要 —— 占位用来拒绝"复用旧号"，账本用来避开"发过的
            # 号"。
            avoid_ids = state.get("allocated_vp_ids") or []
            new_tasks, all_ids = collect_new_tasks(
                self.plan_dir, seen or [],
            )
            round_number = self._current_round or 1

            # 首轮（尚无基线）：只记录"已经看过哪些任务"，不评估——此时
            # 不存在"新增任务"，评估只会浪费一次 LLM 调用。
            if not seen:
                save_delta_state(self.plan_dir, {
                    "seen_task_ids": all_ids,
                    "round": round_number,
                    "allocated_vp_ids": merge_allocated_ids(state),
                })
                return {}

            if not new_tasks:
                save_delta_state(self.plan_dir, {
                    "seen_task_ids": all_ids,
                    "round": round_number,
                    "allocated_vp_ids": merge_allocated_ids(state),
                })
                return {}

            acceptance = collect_acceptance(self.plan_dir)
            raw = self.coding_tool.query_json(
                prompt=build_delta_prompt(
                    plan_data, new_tasks, acceptance, round_number,
                ),
                system_instruction=DELTA_SYSTEM_PROMPT,
                scene="verification_plan_delta",
            )
            delta = parse_delta_payload(raw, plan_data, reserved_ids=reserved)

            # 2026-10-22：增量必须**落盘**。
            #
            # 以前这里调的是裸 ``apply_delta`` —— 只改内存。复用路径跑完就
            # 返回，磁盘上的 ``verification_plan.json`` 一个字节都没动，于是
            # "作废"下一轮必然复活，替换 VP 也跟着消失。
            #
            # ``apply_delta_persisted`` 是"应用增量 + 让增量留下来"合成的一
            # 步：先在深拷贝上应用，校验通过后原子替换磁盘上的计划文件，
            # **只有写成功了**才让本函数手里的 ``plan_data`` 换内容。任何一
            # 步失败，磁盘与内存都保持调用前的原样 —— 内存永远不领先磁盘。
            try:
                summary = apply_delta_persisted(
                    self.verification_plan_file,
                    plan_data,
                    delta,
                    round_number,
                    post_apply=self._plan_delta_guard,
                    expected_digest=expected_digest,
                    avoid_ids=avoid_ids,
                    reserved_ids=reserved,
                )
            except PlanDeltaPersistError as exc:
                # 这次增量**没有**落盘（写失败，或计划在评估期间被外部改写）。
                # 磁盘与内存都还是原样：验证继续用现有计划（增量评估是增益，
                # 不是门禁），而且增量状态不更新 —— 任务不算"已看过"，下一
                # 轮会再评估一次，这次增量不会因为一次写失败就永远丢掉。
                logger.warning(
                    "[Verification] plan delta was NOT persisted: %s; "
                    "continuing with the existing plan", exc,
                )
                self._safe_log_freshness_event(
                    "__plan_delta__", "plan_delta_persist_failed",
                    {"error": f"{type(exc).__name__}: {exc}"},
                )
                return {}

            # 摘要里带上"这次增量真的落盘了吗"：审计时能一眼分清"评估过"
            # 与"生效了"（全被拒的增量不写盘）。
            summary["persisted"] = bool(
                summary.get("added") or summary.get("obsoleted")
            )

            # 2026-10-25（VP-031）：发号账本。**本函数是这个状态文件的
            # 主人**（"看过哪些任务"每轮都写它），所以账本也在这里落盘 ——
            # 而且要写**合并后**的整份账本：只写这一轮新发的号会把之前
            # 发出去的号抹掉。
            ledger: List[str] = []
            for vp_id in list(state.get("allocated_vp_ids") or []) + list(
                summary.get("allocated_vp_ids") or []
            ):
                key = str(vp_id or "").strip()
                if key and key not in ledger:
                    ledger.append(key)

            save_delta_state(self.plan_dir, {
                "seen_task_ids": all_ids,
                "round": round_number,
                "last_delta": summary,
                # 本轮分配出去的 id 累加进去 —— 下一轮据此跳过它们，id 才
                # 跨轮单调（2026-10-24）。写的是**合并后**的整份账本：只写
                # 这一轮新发的号会把之前发出去的号抹掉。
                "allocated_vp_ids": ledger,
            })
            self._safe_log_freshness_event(
                "__plan_delta__", "plan_delta_evaluated", summary,
            )
            if summary["added"] or summary["obsoleted"]:
                print(
                    "[Verification] 计划增量评估："
                    f"新增 {len(summary['added'])} 条、"
                    f"废弃 {len(summary['obsoleted'])} 条"
                    + ("（已落盘）" if summary.get("persisted") else "")
                )
            return summary
        except Exception as exc:  # noqa: BLE001 — 评估失败绝不阻断验证
            logger.warning(
                "[Verification] plan delta evaluation failed: %s; "
                "continuing with the existing plan", exc,
            )
            self._safe_log_freshness_event(
                "__plan_delta__", "plan_delta_failed",
                {"error": f"{type(exc).__name__}: {exc}"},
            )
            return {}

    def _plan_delta_guard(
        self, candidate: dict, summary: Dict[str, Any],
    ) -> None:
        """增量护栏：在**落盘之前**判定新增的 VP 能不能用。

        它拿到的是 :func:`verification_plan_delta.apply_delta_persisted` 的
        **候选计划**（深拷贝），不是调用方手里那份 —— 护栏在写盘之前跑，
        所以"不合格的 VP"不会先落盘再被撤。

        判定内容与主生成路径一致：

        * ``api_test`` 的 request/assertions 必须过 schema；
        * ``verification_method`` 必须在 ``SUPPORTED_METHODS`` 里；
        * 不合格的**整条丢弃**（宁可少一条 VP，也不要一条永远跑不出结论的
          验收点），丢弃的 id 记进 ``summary["rejected_by_guard"]``；
        * 新增条目还要过阶段归一化（见下）。

        新增的 VP 必须和初次生成时一样过护栏（2026-09-18 定下）：每轮跑之前
        都要先过护栏，因为这一轮会生成新的 VP。护栏的内容随方法收敛而变：
        VP 不再有 test_command，所以查的是 **method 的契约** —— 不支持的
        method，以及 api_test 的 request/assertions 是否合规。
        """
        if not summary.get("added"):
            return

        added_ids = [a["id"] for a in summary["added"]]
        by_id = {
            str(vp.get("id")): vp
            for vp in candidate.get("verification_points") or []
            if isinstance(vp, dict)
        }
        candidates = {
            "verification_points": [by_id[i] for i in added_ids if i in by_id],
        }
        bad_ids = {f["id"] for f in self._api_schema_report(candidates)}
        # 2026-11-09（VP-049）：新增条目按**本轮判定用的那一份**方法表核。
        supported_methods, _ = self._method_tables()
        for vp in candidates["verification_points"]:
            if str(vp.get("verification_method") or "") not in supported_methods:
                bad_ids.add(str(vp.get("id")))
        if bad_ids:
            candidate["verification_points"] = [
                vp for vp in candidate.get("verification_points") or []
                if str(vp.get("id")) not in bad_ids
            ]
            summary["added"] = [
                a for a in summary["added"] if a["id"] not in bad_ids
            ]
            summary["rejected_by_guard"] = sorted(bad_ids)

        # 2026-09-19: 新增条目也要过阶段归一化。主生成路径本来就会跑它 ——
        # 那条"声明驱动"的规则是"Phase 1 上写了 e2e / full_ci 就说明它自己
        # 声明了'我是全量关卡'，就地提升到 Phase 2"。增量路径漏了这一步，
        # 于是一条整仓门禁型的新增会被按 Phase 1 排进去，在每条子功能都还
        # 没验完时就开跑，把整轮堵死（那一轮的「Nightly CI 全过」就是这个
        # 下场）。
        try:
            from verification_phases import (
                normalize_plan_phases as _normalize_phases,
            )
            _phase_summary = _normalize_phases(candidate)
            if _phase_summary.get("phase_promoted"):
                summary["phase_promoted"] = _phase_summary["phase_promoted"]
        except Exception:
            logger.warning(
                "[plan_delta] phase normalization failed; "
                "added VPs keep their declared phase",
                exc_info=True,
            )

        # 2026-12-19：增量新增的 VP 不经过 ``_attach_covers_paths`` ——
        # 从文本明确点名的路径补范围（缺 / 空都补，已有非空不动），在
        # 写盘之前完成，落盘的增量条目因此带着 covers_paths。推断失败
        # 只留下原样（每轮重跑，安全侧），绝不阻断增量落盘。
        _filled_scope = _fill_covers_paths_from_text(
            candidate.get("verification_points"),
            self.plan_dir,
            task_rows=_load_task_rows(self.plan_dir),
            project_dir=self.project_dir,
        )
        if _filled_scope:
            logger.info(
                "[plan_delta] filled covers_paths from VP text for %d "
                "verification point(s)",
                _filled_scope,
            )

    # -----------------------------------------------------------------------
    # Phase 1: Planning
    # -----------------------------------------------------------------------

    def _persist_verification_plan(self, plan_data: dict) -> None:
        """把验证计划落盘，落盘**前**先跑一次重复检测（R3）。

        这是验证计划落盘的**唯一**入口 —— ``generate_verification_plan``
        收口在这里。落盘前的那次检测回答的是一个很具体的问题："这一轮
        生成出来的计划里有没有重复的验证点"。此刻计划还没写下去，判出来
        的重复就是**这一轮生成出来的**重复，而不是从磁盘上读回来的旧货。

        检测是**只读**的：``plan_data`` 一个字节都不动（R3：「不改变已有
        验证点的编号与内容」）。有重复组时报告落到计划**旁边**
        （``verification_plan_dedup.json`` + 一行摘要），日志里打一条
        WARNING。

        开关（``PDT_PLAN_DEDUP``）**默认开启**；关闭时行为与今天**完全
        一致** —— 只写计划文件，目录里不多出任何报告文件，计划字节不变。

        报告写盘的异常**不吞**：写盘失败要让人看见。悄悄吞掉等于"以为查
        过了"，而这条检查的失败模式恰恰是"没人看"。
        """
        plan_dir = self.verification_plan_file.parent

        # R3：检测在**落盘前**跑 —— 计划刚生成完、还没写下去。
        write_verification_dedup_report(plan_data, plan_dir)

        plan_dir.mkdir(parents=True, exist_ok=True)
        with open(self.verification_plan_file, "w", encoding="utf-8") as f:
            json.dump(plan_data, f, indent=2, ensure_ascii=False)

    def _quota_exhaustion_signal(
        self, exc: BaseException,
    ) -> Optional[QuotaWaitExhausted]:
        """The typed quota-exhaustion signal for ``exc`` — or ``None``.

        2026-12-12.  One rule, asked in one place: "did the provider
        chain run out of budget, and for how long?".

        The decision is made by the shared classifier
        (:func:`coding_tool.quota_exhaustion_signal`), which reads the
        LIVE quota reading for the kind and the length of the wait.  The
        vendor's own wording never decides it: a refusal that says
        "insufficient balance" is not a hard cap when the reading says a
        five-hour window is what ran out, and a reading that cannot be
        read gets the conservative default without claiming that a
        person has to act.

        ``None`` means "not a quota exhaustion" — the caller keeps its
        own handling.

        The reading is fetched here (and not inside the classifier) so
        the classifier itself does no I/O and can be asked the same
        question in a test without a provider endpoint.

        2026-12-13 (review round 3, finding 6): the context resolution
        (the chain + the reading) moved NEXT to the classifier, into
        :func:`coding_tool.quota_exhaustion_signal_for_tool`.  It used
        to be written out here AND in the route that translates a
        reviewed plan document, and two copies of a resolution are two
        answers to "which providers does this scene route to".  The
        behaviour is unchanged — this method is now the thin door onto
        the shared one.

        **The chain, not one provider** (2026-12-12).  The kind and
        the length of the wait are read from the reading of the WHOLE
        scene chain — the same chain the executor resolves
        (:func:`provider_routing.provider_chain_for_scene`), so the two
        sides answer the same question with the same answer.

        One provider name cannot do that job.  ``current_call_provider``
        is ``None`` when the refusal came from the scene gate, it is a
        label nobody meters when the refusal named a plan rather than a
        provider, and in both cases the reading of that one name is
        ``None`` — which the classifier answers with the conservative
        ``WAIT_UNKNOWN``.  So a fleet that was entirely at a hard cap
        read as "we cannot tell", and a chain that was on a real window
        read as "we cannot tell" too.  The chain is what says which of
        the two it was.
        """
        try:
            tool = self.coding_tool
        except Exception:  # noqa: BLE001 — no tool is no context
            tool = None
        return quota_exhaustion_signal_for_tool(exc, tool)

    def generate_verification_plan(
        self, retry_llm: int = 3, *, regenerate: bool = False
    ) -> dict:
        """
        Phase 1: Generate verification plan from PRD/arch/test documents.

        走哪条路由**来源**决定（2026-11-12）——
        :func:`plan_artifacts.resolve_plan_source` 判出来的三态互斥，且由磁盘
        状态唯一决定：

        * ``REVIEWED``（计划书在）→ 只读加载盘上那份机器计划（见
          :meth:`_load_verification_branch_plan`）：不退回 LLM、不做增量评估、
          不做方法归一化、不按任务清单重算范围，这一趟只读不写。
        * ``MACHINE_ONLY``（只有机器计划）→ 既有的磁盘复用语义。
        * ``NONE``（两者都没有）→ 既有的 LLM Phase-1 生成路径。

        已审阅的计划书那条路早于本次改动就存在（2026-10-25，当时只覆盖纯验证
        分支）；2026-11-12 把判据从**分支**换成**来源**，于是共存目录也走它。

        Args:
            retry_llm: Number of retries for LLM calls
            regenerate: 跳过「盘上已有机器计划 → 复用它」那条路，重新问一次
                模型（2026-12-19）。

                **它只跳过复用，不跳过别的东西**：``REVIEWED`` 那条路仍然
                只读加载盘上那份（计划书是真源，模型计划是它的派生物 ——
                重新生成一份模型计划只会与计划书不等价）。

                为什么要这个开关：``generate_verification_plan`` 是验证轮与
                「提前生成」那条路**共用**的入口，而「盘上已有机器计划就复用」
                正是验证轮要的语义（不重复问一次模型）。但「显式重新生成」
                （操作者改了 PRD 之后要一份新的）需要绕过它，而**绕过的方式
                不能是另一条 schema** —— 那是「机器计划该长成什么样」的第二份
                抄写，两份早晚会漂。

                失败时盘上那份**不动**：生成失败走的是「返回失败占位计划、
                不落盘」那条路（见 :meth:`_generate_minimal_plan`），所以旧的
                机器计划还在盘上。

        Returns:
            Verification plan dict
        """
        # 2026-10-25（验证分支输入路径）：验证分支的验证点集合不是这里生成
        # 的 —— 它是审核过的计划书翻译出来、逐条比对过的一份 JSON。生成它会
        # 把审核过的那批验证点换成一批谁都没审过的，而没有任何一步会告诉
        # 操作者这件事发生过。所以验证分支直接读盘上那份。
        #
        # 2026-11-12（消费语义由来源决定）：判据从**分支**换成**来源**。
        #
        # 旧判据 ``is_verification_branch()`` 只认「目录里**只有**计划书」，
        # 于是共存目录（``tasks.json`` + ``verification-plan.md``）落到下面
        # 那条开发复用路径上：方法归一化把计划书里人写的验证方法判成退休方法
        # （每一条验证点都变成"不验"）、``covers_paths`` 按任务清单重算（审核
        # 过的执行范围被改写）、增量评估把计划**原子改写**回盘上 —— 审核过的
        # 东西在这一趟被换掉。
        #
        # 现在按来源分派，三条路互斥，且由磁盘状态唯一决定：
        #
        # * ``REVIEWED`` —— 计划书在（机器计划在不在都一样）：只读加载器。
        #   计划书是**真源**，机器计划是它的派生物；这一趟只读不写。
        # * ``MACHINE_ONLY`` —— 只有机器计划：既有的磁盘复用语义（下面那条）。
        # * ``NONE`` —— 两者都没有：既有的 LLM Phase-1 生成路径。
        source = resolve_plan_source(self.plan_dir)
        if source is PlanSource.REVIEWED:
            return self._load_verification_branch_plan()

        print("[Verification] Phase 1: Generating verification plan...")

        # 验证点的范围（``covers_paths``）由**验证点自己声明**（目录级），
        # 派生只是兜底（作者没声明时，从 ``source_task_ids`` 对应任务的
        # ``files_to_modify`` 算）。
        #
        # 任务行读自 plan 目录的 ``tasks.json``。读不到 / 解析失败 → **空表**，
        # 不是错误：派生不出范围 → 那些验证点每轮重跑 —— 这是安全的一侧。
        task_rows = _load_task_rows(self.plan_dir)

        # Reuse the on-disk plan when present and structurally valid so a
        # restart after a failed round does NOT silently re-run the LLM
        # Phase-1 (which can introduce new VPs the executor hasn't seen
        # before and which the on-disk progress / executor state cannot
        # correlate). This is the canonical "skip already-run VPs"
        # optimisation: the disk plan is the LLM's last answer and is
        # at least as authoritative as a fresh regeneration.
        #
        # 2026-12-19（``regenerate``）：这条复用语义是验证轮要的，也是「提前
        # 生成」那条路**默认**要的（预取过就别再问一次模型）。但「显式重新
        # 生成」必须能绕过它 —— 所以绕过是这个**开关**，而不是另一条生成路径：
        # 机器计划的形状只有一份实现（就是下面这段）。
        if not regenerate and self.verification_plan_file.exists():
            try:
                # 2026-10-22：读入时记下计划文件的 sha256，作为增量落盘的
                # ``expected_digest`` 透传下去（写回前复核一次：计划在增量
                # 评估期间被外部改写过就放弃这一轮增量，而不是覆盖它）。
                #
                # 摘要取自**本次读到的字节**，不是另算一次文件内容：另算会
                # 留下一个窗口 —— 文件在"读"与"算"之间被改写时，算出来的摘要
                # 描述的是新内容，写回时就会把别人的改动覆盖掉。
                _plan_bytes = self.verification_plan_file.read_bytes()
                expected_digest = hashlib.sha256(_plan_bytes).hexdigest()
                disk_plan = json.loads(_plan_bytes)
                if isinstance(disk_plan, dict) and disk_plan.get("verification_points"):
                    print(
                        f"[Verification] Reusing on-disk plan "
                        f"({len(disk_plan['verification_points'])} VPs) — skipping Phase-1 LLM"
                    )
                    # Apply the manual_check auto-downgrade pass even on
                    # the cache path: a plan cached before this fix landed
                    # carries the over-conservative manual_check labels,
                    # so the executor would otherwise SKIP them. Re-running
                    # the deterministic regex is cheap (microseconds) and
                    # idempotent.
                    disk_plan = self._normalize_legacy_methods(disk_plan)
                    # 范围：复用路径上，已经带着范围的那些验证点**保留自己
                    # 声明的范围**（只归一化）；没有声明的那些按任务声明
                    # 重算 —— 磁盘上那份计划可能是这次改动之前写的（没有
                    # 范围）。派生不出范围的验证点不动（复用路径不改写计划
                    # 的结构，见 ``create_empty=False``）。
                    #
                    # 放在增量评估**之前**：增量会把计划写回磁盘，范围一并
                    # 落盘，下一轮读到的就是带范围的那份。
                    _disk_points = disk_plan.get("verification_points")
                    if isinstance(_disk_points, list):
                        disk_plan["verification_points"] = _attach_covers_paths(
                            _disk_points, task_rows, create_empty=False,
                        )
                        # 2026-12-19：缺键 / 空列表的 VP 从文本明确点名的
                        # 路径补范围。放在增量评估**之前** —— 增量落盘时
                        # 补好的范围一并写回磁盘；拿不到仓库布局则不写。
                        _filled_scope = _fill_covers_paths_from_text(
                            disk_plan["verification_points"],
                            self.plan_dir,
                            task_rows=task_rows,
                            project_dir=self.project_dir,
                        )
                        if _filled_scope:
                            logger.info(
                                "[Verification] reused plan: filled covers_paths "
                                "from VP text for %d verification point(s)",
                                _filled_scope,
                            )
                    # 2026-09-16: 阶段字段在复用路径上同样要归一化——老计划
                    # 没有 ``verification_phase``，一律按 Phase 1 处理。
                    # 归一化只让字段自洽，**不判定阶段**：阶段由规划 LLM 在
                    # 生成时给出（见 verification_phases 模块 docstring 里
                    # 关于字符匹配兜底被实测推翻的记录）。
                    _phase_summary = normalize_plan_phases(disk_plan)
                    self._last_phase_summary = _phase_summary
                    _log_phase_distribution("复用磁盘计划", _phase_summary)
                    # 2026-09-16：每轮验证开始前评估一次 VP 方案的增量。
                    # 修复轮新增的任务（repair-r*）不会自动带出 VP，没有这一步
                    # "修好了一个没人验的东西"在机制上不可见。评估只允许
                    # 新增/废弃，绝不动已有 VP（见 verification_plan_delta）。
                    #
                    # 2026-10-22：增量现在会**落盘**（此前只改内存，于是"作废"
                    # 下一轮必然复活）。写回前用读入时记下的 sha256 复核磁盘
                    # 上的计划没被别人改过。
                    self._maybe_evaluate_plan_delta(
                        disk_plan, expected_digest=expected_digest,
                    )
                    # 2026-09-18 C1：服务声明在增量评估**之后**解析，
                    # 这样 delta 新加进来的 VP 也会被引用检查覆盖。
                    self._normalize_service_declarations(disk_plan)
                    # 2026-09-18（D5）：复用路径上**只标注、不重问**。
                    # 磁盘上的计划是上一轮已经跑过的东西，重生成会引入
                    # 执行器没见过的 VP，而 resume / 增量语义都建在"计划
                    # 稳定"之上。但缺口必须可见 —— 它决定了下一轮是不是
                    # 少跑了一道关。
                    _reused_missing = find_missing_gates(
                        disk_plan, detect_full_gate_entries(self.project_dir),
                    )
                    if _annotate_gate_completeness(disk_plan, _reused_missing):
                        logger.warning(
                            "[Verification] reused plan is missing %d Phase-2 "
                            "gate(s): %s",
                            len(_reused_missing),
                            [m.evidence for m in _reused_missing],
                        )
                        self._safe_log_freshness_event(
                            "__plan__", "phase2_gate_missing_on_reused_plan",
                            {"missing": [m.to_dict() for m in _reused_missing]},
                        )
                    # 2026-09-27 api_test schema gate on the load path.
                    # A persisted plan whose api_test VPs fail schema
                    # validation against the *current* ``verify_vp``
                    # vocabulary cannot be re-used — the runner will
                    # mark every such VP FAILED regardless of the live
                    # service. Catching the issue here (instead of at
                    # execution time) surfaces the drift to the operator
                    # who decides whether to re-generate or hand-edit.
                    _disk_api_violations = self._api_schema_report(disk_plan)
                    if _disk_api_violations:
                        _ids = ", ".join(
                            v["id"] for v in _disk_api_violations
                        )
                        _first_issues = "; ".join(
                            f"{v['id']}: {d}"
                            for v in _disk_api_violations
                            for d in v["issues"]
                        )
                        raise ApiTestSchemaViolation(
                            f"on-disk plan has api_test VPs that fail schema "
                            f"validation (runner vocabulary drift, hand "
                            f"edit, or stale persisted plan): offending VPs: "
                            f"{_ids}. First issues: {_first_issues}",
                            violations=_disk_api_violations,
                        )
                    # 2026-11-06：复用路径上的 ``ci_entry`` 形态检查 ——
                    # **只标注、不阻断**。
                    #
                    # 强度与上面那条**故意不同**：``api_test`` 断言不合规 =
                    # 运行器永远判不了（无论服务怎么答都会 FAILED），所以必须
                    # 拒绝落盘；而 ``ci_entry`` 不合规 ≠ 永远判不了 —— 盘上那条
                    # 冻结入口在运行器修好之后**是能跑的**（执行期不做形态检查），
                    # 阻断它等于让这一轮原地失败。缺口必须可见，轮次必须能跑完。
                    self._annotate_reused_ci_entry_violations(disk_plan)
                    return disk_plan
            except (OSError, json.JSONDecodeError) as e:
                print(f"[Verification] Disk plan unreadable, regenerating: {e}")

        # Load documents
        documents = self._load_documents()

        # 2026-11-05（改动面注入，缺陷 B 第 1 条后半）：生成器要判断"这次改动
        # 该生成哪类 E2E"，前提是它知道**这次改动碰了哪些文件**。这个事实只
        # 存在于 plan 目录的 ``tasks.json``（``tasks[].files_to_modify``），
        # 由 ``load_change_surface`` 解析成结构化的改动面。
        #
        # 读不到 / 解析失败 → 空改动面（不是错误）：改动面是辅助输入，读不到
        # 时提示词里**改动面那一段**整段略去（输出约束段仍在 —— 它讲的是
        # "计划该长成什么样"，不是"这次改动长什么样"）。
        surface = load_change_surface(self.plan_dir)

        # Generate plan using LLM
        prompt = self._build_planning_prompt(
            documents, surface=surface, task_rows=task_rows,
        )

        # Plan generation reads full PRD/arch/test docs, so the LLM needs
        # headroom. 2026-09-15: do NOT pass ``timeout`` —
        # the call inherits the unified coding-tool rules (900s adaptive
        # silence watcher: it only fires when NO stdout line arrives for
        # the whole window, so a streaming call never trips it; plus the
        # 1800s idle-pipe guard and the verification layer's 1-hour
        # ceiling). An explicit value REPLACES that window instead of
        # nesting inside it, which is how healthy-but-slow calls died.
        #
        # 2026-09-15 (bounded-command guard): ``base_prompt`` is kept
        # pristine so a rejected plan can be re-asked with the violation
        # list appended, without accumulating feedback across attempts.
        base_prompt = prompt
        #: 拿到过的「违规最少」的那一版计划。重试若更差就回退到它——
        #: 反馈重试有可能把一份只有 1 个无界 VP 的计划，换成一份有 3 个的。
        _best_plan: dict | None = None
        _best_violations: int | None = None
        # 2026-09-18（D5）：全量关卡的存在性是**项目事实**，与本次生成无关，
        # 所以在循环外探测一次即可（几十次 stat）。缺失的关卡进与「服务引用
        # 违规」「api_test 断言不合规」同一条重生成回路。
        _gate_entries = detect_full_gate_entries(self.project_dir)
        for attempt in range(retry_llm):
            try:
                plan_data = self._query_with_heartbeat(
                    prompt=prompt,
                    system_instruction=VERIFICATION_PLAN_SYSTEM_PROMPT,
                    phase="planning",
                )

                # Validate structure
                if "verification_points" not in plan_data:
                    raise ValueError("Missing verification_points in response")

                # 2026-09-18（method 收敛）：`manual_check` 与
                # `automated_test` 都已退役。前者必然失败（parse_verdict
                # 把 SKIPPED 无条件强转 FAILED），后者是执行阶段自测的重复
                # 且要为此拉一个完整子 agent。用统一的老方法归一化处理：
                # 标注 obsolete + 大声记录，而不是就地改写（VP 的字段不可变）。
                plan_data = self._normalize_legacy_methods(plan_data)

                # 2026-09-18 C1：解析并校验计划级 `services` 声明。
                # 放在这里（早于护栏与阶段归一化）是因为后续所有基于端口
                # 的判定都要读它；声明本身非法只会丢弃该条目，不会中断
                # 生成。
                plan_data = self._normalize_service_declarations(plan_data)

                # 2026-09-16: 阶段归一化（两阶段迭代）。
                #
                # **判定权在规划 LLM**——它在同一个生成调用里已经写下了每个
                # VP 的 ``verification_phase``（见 prompts 的"两阶段结构"）。
                # 这里只做字段自洽，不做任何字符匹配推断。第一版曾按命令/
                # 标题特征做"确定性提升"，on that plan把 9 条本该留在
                # Phase 1 的 VP 误提升（裸 `e2e` 命中路径 `tests/e2e/*.spec.ts`、
                # 标题 `端到端` 把方法词当范围词），Phase 2 从 2 条涨到 11 条。
                # 详见 verification_phases 模块 docstring。
                #
                # 必须在护栏之前跑：护栏对 Phase 2（全量关卡）豁免，
                # 而"哪些 VP 是 Phase 2"由模型标注决定。
                _phase_summary = normalize_plan_phases(plan_data)
                _log_phase_distribution("生成路径", _phase_summary)
                self._last_phase_summary = _phase_summary

                # 2026-09-15: reject acceptance commands
                # that would run an unbounded test tree — the whole suite,
                # ``cargo test --workspace``, bare ``pytest``.
                #
                #     "我觉得以后 VP 其实没有必要去跑整个 nightly CI，
                #      太久了。把门禁的 CI 跑过就可以。"
                #
                # Why mechanical, when the prompt already says so:
                # ``VERIFICATION_PLAN_SYSTEM_PROMPT`` has carried a
                # "single test_command ≤15 min" rule the whole time, and
                # commands that blow that budget ship anyway — the prompt
                # says it and nothing enforces it. The prompt is not a
                # gate, and reading it as one is what let the overruns
                # through.
                #
                # The guard only REPORTS — it never rewrites a command.
                # Guessing a "correct" command in the LLM's place is its
                # own kind of overreach: VP-013's ``cargo test --lib
                # <integration test>`` was exactly that, and it took a
                # whole round plus a 51-minute repair execution before the
                # system noticed its own spec was wrong.
                # 2026-09-18：VP 侧的「有界命令」门禁整条撤除 —— VP 不再有
                # test_command，护栏没有对象可查。命令有界性仍然管**任务**的
                # test_command（``verification_command_guard`` 由
                # ``test_command_quality`` 复用），只是不再管 VP。
                #
                # 2026-09-18 C2：服务引用违规（写死已声明端口 / 引用了不存在
                # 的服务或字段）。C1 只做检测并把问题挂在 VP 上，这里把它接进
                # 同一条重生成回路 —— 否则一份「每条 VP 各自 nohup 起服务」的
                # 计划会照原样落盘，preflight 起的那个实例被三条 VP 各起一份
                # 抢端口，正是那一轮 VP-019/020/021 的场面。
                _service_violations = self._service_reference_report(plan_data)
                # 2026-09-18（VP 判定重构）：api_test 由框架执行，断言不合规
                # 的计划跑起来只会烧掉一轮。跟上面两类走同一条重生成回路。
                _api_schema_violations = self._api_schema_report(plan_data)
                # 2026-11-06：整仓门禁的入口形态（第 5 类违规）。
                # 入口是整仓门禁**唯一的判定依据** —— 它不合法，VP 就跑不成；
                # 而它在执行期第一次被看见的代价是整整一轮。计划期打回，
                # 比第 4 轮才发现便宜一个数量级。
                _ci_entry_violations = self._ci_entry_report(plan_data)
                # 2026-09-18（D5）：项目里有全量 CI / E2E 入口，计划里却没有
                # 对应的 Phase 2 关卡 —— that run's Nightly CI 关卡就是这么丢的。
                _gate_gaps = find_missing_gates(plan_data, _gate_entries)
                # 2026-10-06：PRD 验收标准里有、计划里没有任何 VP 引用它。
                # 同一条重生成回路。that run 的「FD 传递·多级」在计划阶段
                # 一条 VP 都没有，靠执行期的增量评估才补上 —— 也就是说测
                # 试设计阶段漏掉一整条验收标准，报告仍然 PASSED。
                _acceptance_items = self._collect_prd_acceptance()
                _ac_gaps = (
                    find_uncovered_criteria(plan_data, _acceptance_items)
                    if _acceptance_items else []
                )
                _violation_count = (
                    len(_service_violations) + len(_api_schema_violations)
                    + len(_ci_entry_violations) + len(_gate_gaps)
                    + len(_ac_gaps)
                )
                if _violation_count:
                    _sections: List[str] = []
                    if _service_violations:
                        _sections.append(
                            "### 服务引用违规\n"
                            + "\n".join(
                                f"  - {f['id']}「{f['title']}」"
                                + "".join(
                                    f"\n      · {d}" for d in f["issues"]
                                )
                                for f in _service_violations
                            )
                        )
                    if _api_schema_violations:
                        _sections.append(
                            "### api_test 断言不合规\n"
                            + "\n".join(
                                f"  - {f['id']}「{f['title']}」"
                                + "".join(
                                    f"\n      · {d}" for d in f["issues"]
                                )
                                for f in _api_schema_violations
                            )
                        )
                    if _ci_entry_violations:
                        _sections.append(
                            "### 整仓门禁入口不合规\n"
                            + "\n".join(
                                f"  - {f['id']}「{f['title']}」"
                                + "".join(
                                    f"\n      · {d}" for d in f["issues"]
                                )
                                for f in _ci_entry_violations
                            )
                        )
                    if _gate_gaps:
                        _sections.append(
                            render_gap_feedback(_gate_gaps)
                        )
                    if _ac_gaps:
                        _sections.append(
                            render_acceptance_gap_feedback(_ac_gaps)
                        )
                    _report = "\n".join(_sections)
                    print(
                        f"[Verification] {_violation_count} verification "
                        f"point(s) violate the plan contract "
                        f"({len(_service_violations)} service reference "
                        f"issue(s), {len(_api_schema_violations)} api_test "
                        f"schema issue(s), {len(_ci_entry_violations)} ci_entry "
                        f"issue(s), {len(_gate_gaps)} missing "
                        f"Phase-2 gate(s), {len(_ac_gaps)} uncovered PRD "
                        f"acceptance criterion/criteria):\n{_report}"
                    )
                    if (
                        _best_violations is None
                        or _violation_count < _best_violations
                    ):
                        _best_plan = plan_data
                        _best_violations = _violation_count
                    if attempt < retry_llm - 1:
                        print(
                            "[Verification] re-generating with the "
                            f"violation list fed back "
                            f"(attempt {attempt + 2}/{retry_llm})"
                        )
                        prompt = (
                            base_prompt
                            + "\n\n## 上一版计划被护栏拒绝\n\n"
                            + _report
                            + "\n\n请针对上面每一条修正，重新输出完整 JSON"
                            + "（其余部分保持不变）。"
                            + self._violation_fix_guidance(
                                _service_violations, _api_schema_violations,
                                _gate_gaps, _ci_entry_violations,
                            )
                        )
                        continue
                    # 重试额度用尽：先看 api_test 断言是否合规。
                    # 服务引用违规 / Phase 2 缺关卡可以走"最不坏"路径——
                    # 这两类**不会**让框架无法跑 VP。
                    # 但 api_test 断言不合规时，运行器认不出该主语或比较符，
                    # 该 VP 永远判不了，必须**回到生成方**，不允许带着
                    # 这条 VP 进入执行阶段（VP-007 就是这样走过了一条回路
                    # 才被记 FAILED）。
                    if _api_schema_violations:
                        # 不调用 plan_data = _best_plan / 不 ``continue``
                        # 到下面的写盘——直接抛异常，调用方必须看到。
                        _ids = ", ".join(
                            v["id"] for v in _api_schema_violations
                        )
                        _first_issues = "; ".join(
                            f"{v['id']}: {d}"
                            for v in _api_schema_violations
                            for d in v["issues"]
                        )
                        raise ApiTestSchemaViolation(
                            f"api_test VPs failed schema validation after "
                            f"{retry_llm} retries — refusing to persist or "
                            f"execute a plan the deterministic runner cannot "
                            f"grade. Offending VPs: {_ids}. First issues: "
                            f"{_first_issues}",
                            violations=_api_schema_violations,
                        )
                    # 重试额度用尽：保存「最不坏」的那一版，并把违规标注
                    # 留在计划里（``annotate_plan`` 已就地写入
                    # ``command_guard``），便于操作者一眼看到。
                    print(
                        "[Verification] out of retries — keeping the plan "
                        "with the fewest violations "
                        f"({_best_violations}); it stays annotated"
                    )
                    plan_data = _best_plan if _best_plan else plan_data
                else:
                    _best_plan = plan_data

                # 2026-11-05（缺陷 B 第 2 条）：纯后端改动不该生成
                # ``ui_validation`` —— 它要起浏览器、要占机器，而这次改动连
                # 界面都没碰。任务 9 把改动面注进了提示词，但提示词不是门禁：
                # 规划 LLM 仍然可能为纯后端改动生成它。这里按改动面把那份
                # 过度产出裁掉。
                #
                # **裁掉必须留痕**：同一次写一条 ``ui_validation_skipped``
                # （原因 + 被检查的文件 + 被裁掉的验证点 + 一句人话），随计划
                # 落盘 —— 一份"全绿"的报告里不该藏着"这轮少验了一件事"。
                #
                # 放在重试回路**之后**、阶段完整性检查**之前**：裁完如果
                # Phase 2 因此没了门禁，那是既有 completeness 检查该报的缺口，
                # 这里不替生成器补验证点（补一条等于替它猜一条"正确的"）。
                plan_data = _apply_ui_validation_policy(plan_data, surface)
                _ui_skipped = plan_data.get(UI_VALIDATION_SKIPPED_FIELD)
                if isinstance(_ui_skipped, dict):
                    logger.warning(
                        "[Verification] dropped %d ui_validation "
                        "verification point(s) — this change touches no UI "
                        "surface (%s); recorded in the plan as %s: %s",
                        len(_ui_skipped.get("dropped", [])),
                        UI_VALIDATION_SKIP_REASON,
                        UI_VALIDATION_SKIPPED_FIELD,
                        _ui_skipped.get("detail", ""),
                    )

                # 2026-11-05（缺陷 B 第 1、3、4 条的生成侧）：提示词说了不等于
                # 生成器照做 —— 规划 LLM 仍可能产出"没有 ``e2e_kind`` 的 e2e"、
                # "没写 ``cost``"的验证点。那样的话，执行器那两套能力（command
                # 类 e2e、成本闸）在真实计划里**永远不被触发**：判定依据是空的，
                # 成本永远读成缺省。这里做一次确定性归一化。
                #
                # **顺序**：先裁 ``ui_validation``、再归一化 —— 被裁掉的那条
                # 验证点不该再进归一化。
                plan_data = _apply_method_policy(plan_data, surface)

                # Enrich each VP with execution metadata (timeout_seconds
                # + execution_group) so the orchestrator and the bridge
                # UI can render a per-VP execution budget without
                # re-walking the plan. The enrichment is deterministic
                # and uses the same TimeoutPolicy the executor uses, so
                # a VP's planned timeout always matches the executor's
                # resolved timeout.
                plan_data = self._enrich_vps_with_execution_metadata(plan_data)

                # 2026-09-18（D5）：重试额度用尽后仍然缺关卡 → 标注在计划上
                # （``phase2_gap``）并大声记录。计划照存 —— 一份能跑的计划
                # 好过没有计划 —— 但操作员必须能一眼看到这一轮少了哪道关，
                # 而不是从一份"全绿"的报告里反推。
                _missing_gates = find_missing_gates(plan_data, _gate_entries)
                if _annotate_gate_completeness(plan_data, _missing_gates):
                    logger.warning(
                        "[Verification] plan is missing %d Phase-2 gate(s) "
                        "the project has entry points for: %s",
                        len(_missing_gates),
                        [m.evidence for m in _missing_gates],
                    )

                # 同理：重试额度用尽后仍有 PRD 验收标准没有任何 VP 覆盖 →
                # 标注在计划上（``acceptance_gap``）并大声记录。这不是
                # 阻断性的 —— 计划照存，VP 照跑 —— 但"这轮少验了一条验收
                # 标准"必须写在计划里，而不是让人从一份全绿的报告反推。
                _uncovered = find_uncovered_criteria(
                    plan_data, self._collect_prd_acceptance(),
                )
                if _annotate_acceptance_gap(plan_data, _uncovered):
                    logger.warning(
                        "[Verification] plan leaves %d PRD acceptance "
                        "criterion/criteria unverified by any VP: %s",
                        len(_uncovered),
                        [m.evidence for m in _uncovered],
                    )
                    print(
                        f"[Verification] WARNING: {len(_uncovered)} PRD "
                        f"acceptance criterion/criteria have no VP — "
                        f"recorded in the plan as acceptance_gap:\n"
                        + "\n".join(f"  - {m.evidence}" for m in _uncovered)
                    )

                # 范围：验证点自己声明的 ``covers_paths`` 保留（只归一化），
                # 没声明的才从任务声明派生（兜底）。
                #
                # 放在重试回路之后、被裁掉的验证点之后：范围是最终那份计划上
                # 每条验证点的属性，早一步算出来的范围会被后来的增删作废。
                _points = plan_data.get("verification_points")
                if isinstance(_points, list):
                    plan_data["verification_points"] = _attach_covers_paths(
                        _points, task_rows,
                    )
                    # 2026-12-19：生成路径上 ``create_empty=True`` 让每条 VP
                    # 都带 ``covers_paths``（可能是空列表）。作者没声明、任务
                    # 也派生不出时，再从 VP 文本**明确点名的路径**推断一次
                    # （生成期补空；已有非空范围不动）。落盘前完成，下一轮
                    # 读到的就是带范围的那份。拿不到仓库布局则不写。
                    _filled_scope = _fill_covers_paths_from_text(
                        plan_data["verification_points"],
                        self.plan_dir,
                        task_rows=task_rows,
                        project_dir=self.project_dir,
                    )
                    if _filled_scope:
                        logger.info(
                            "[Verification] filled covers_paths from VP text "
                            "for %d verification point(s)",
                            _filled_scope,
                        )

                # Save plan
                self._persist_verification_plan(plan_data)

                # NOTE: legacy double-write to
                # ``plan_dir/project/verification_plan.json`` was removed
                # (task #3.6). The verification-point test commands use
                # the ``project/`` prefix via the executor's path
                # resolution layer; that layer must now derive the plan
                # from ``self.verification_plan_file`` (the canonical
                # location) instead of from ``project/`` — see
                # ``verification_executor._select_pending_vps``.
                print(f"[Verification] Generated {len(plan_data['verification_points'])} verification points")
                return plan_data

            except ApiError as e:
                # 2026-12-12 — a provider chain that ran out of budget is
                # NOT a reason to spend three attempts on a prompt nobody
                # can serve.  The executor's own answer to the same
                # refusal is to wait and come back, and the verification
                # side now parks on the SAME typed signal instead of
                # wearing a plain ApiError's clothes all the way to a
                # ``post_repair_verification_crashed`` verdict.
                #
                # The kind and the length of the wait are read from the
                # live quota reading by the one shared classifier
                # (:func:`coding_tool.quota_exhaustion_signal`), never
                # from the vendor's wording.
                _quota_exhausted = self._quota_exhaustion_signal(e)
                if _quota_exhausted is not None:
                    raise _quota_exhausted from e
                print(f"[Verification] LLM API error (attempt {attempt + 1}/{retry_llm}): {e}")
                if attempt == retry_llm - 1:
                    raise
            except ApiTestSchemaViolation:
                # Hard gate: a plan with api_test VPs the runner cannot
                # grade must NEVER fall back to a minimal plan or get
                # saved as 'best of bad'. Surface the violation straight
                # through so the operator sees exactly which spellings
                # the LLM produced and which the runner rejects (a
                # downstream of the 2026-09-27 contract: the framework
                # refuses to ship an unjudgeable plan).
                raise
            except Exception as e:
                # The typed quota signal is NOT "something went wrong
                # generating the plan".  It is the chain running dry, and
                # it has to reach the caller as itself so the round is
                # PARKED — a minimal plan that says nothing about why
                # would turn "come back later" into "we checked and there
                # is nothing to check".
                #
                # 2026-12-13 (review round 3, finding 2).  The classifier
                # is asked about EVERY exception here, not only about the
                # ``ApiError`` the arm above handles.  The scene gate
                # refuses with ``SceneProviderUnavailable`` — "every
                # provider this scene approves is parked or out of width"
                # — and that refusal is made by no HTTP request at all,
                # so it is not an ``ApiError`` and used to land here.
                #
                # The two CAPACITY reasons (``all_candidates_skipped`` /
                # ``no_capacity``) say the same fact as a capacity
                # ``ApiError`` does: the provider side has no room right
                # now.  The configuration reasons (``no_tier_match`` /
                # ``chain_unresolved``) are a different fact — a tier
                # table that approves nobody cannot be healed by waiting
                # — and they keep their old handling.
                if isinstance(e, QuotaWaitExhausted):
                    raise
                _quota_exhausted = self._quota_exhaustion_signal(e)
                if _quota_exhausted is not None:
                    raise _quota_exhausted from e
                print(f"[Verification] Error generating plan (attempt {attempt + 1}/{retry_llm}): {e}")
                if attempt == retry_llm - 1:
                    # Return minimal plan on total failure
                    return self._generate_minimal_plan(documents)

        return self._generate_minimal_plan(documents)

    def _load_verification_branch_plan(self) -> dict:
        """已审阅计划的机器计划：读盘上那一份，校验它，**不问模型**。

        服务的是**来源**判定为 ``REVIEWED`` 的目录（2026-11-12）：计划书在 ——
        机器计划在不在都一样。计划书是**真源**，机器计划是它的派生物，验证回路
        对它的职责只有「读出来并校验」一件事。

        与开发分支的「磁盘复用」路径相比，只有三处不同，其余处理一致：

        * **不退回 LLM** —— 读不出来 / 校验不过一律抛错；
        * **不做增量评估**（``_maybe_evaluate_plan_delta``）—— 增量条目是
          「这轮多了什么任务」的产物，而任务清单是开发分支的产物；已审阅的
          那份凭空加出来的验证点不在审核过的计划书里；
        * **不做方法归一化**（``_normalize_legacy_methods``）—— 那一趟是为
          「模型生成的计划」准备的：模型用的是框架的方法词表
          （``api_test`` / ``code_review`` / …），词表外的方法说明它是早就
          退休的方法。而已审阅的机器计划里，方法字段是**计划书里人写的
          自由文本**（"单元测试" / "以手工核验为主"），它与框架词表之间的
          映射是另一件事。拿退休检查去处理它，会把审核过的每一条验证点都
          标成 ``obsolete`` —— 验证回路于是"跑完了"，一条也没验。

        范围（``covers_paths``）也**不按任务清单重算**：审核过的执行范围是
        审核过的一部分，重算等于用任务清单改写它。

        盘上那份**原样留着**：它是审核过的产物，这一趟只读不写。

        Returns:
            盘上那份计划（就地归一化过阶段字段与服务声明）。

        Raises:
            VerificationBranchPlanError: 计划文件不存在 / 读不出来 / 不是
                一个对象 / 没有验证点 / 有一条验证点没有 id。
            ApiTestSchemaViolation: ``api_test`` 验证点的断言不合规 ——
                运行器认不出来，那条 VP 永远判不了。
        """
        path = self.verification_plan_file
        if not path.exists():
            raise VerificationBranchPlanError(
                f"验证分支缺少机器计划：{path} 不存在。验证分支的验证点集合"
                "来自审核过的验证计划书，不退回 LLM 重新生成。"
            )

        try:
            with open(path, "r", encoding="utf-8") as f:
                plan = json.load(f)
        except (OSError, json.JSONDecodeError) as exc:
            raise VerificationBranchPlanError(
                f"验证分支的机器计划读不出来：{path} —— {exc}"
            ) from exc

        if not isinstance(plan, dict):
            raise VerificationBranchPlanError(
                f"验证分支的机器计划不是一个对象：{path}"
            )

        points = plan.get("verification_points")
        if not isinstance(points, list) or not points:
            raise VerificationBranchPlanError(
                f"验证分支的机器计划里没有验证点数组（verification_points）："
                f"{path}"
            )
        for vp in points:
            if not isinstance(vp, dict) or not str(vp.get("id") or "").strip():
                raise VerificationBranchPlanError(
                    f"验证分支的机器计划里有一条验证点没有 id：{path}"
                )

        # 阶段归一化（纯函数：不问模型、不碰磁盘）。老计划没有
        # ``verification_phase``，一律按 Phase 1 处理。
        _phase_summary = normalize_plan_phases(plan)
        self._last_phase_summary = _phase_summary
        _log_phase_distribution("验证分支磁盘计划", _phase_summary)

        # 服务声明：解析 + 引用检查。执行器解析 ``{{svc.<name>.<field>}}``
        # 占位符时读的就是这里解析出来的声明 —— 不跑这一趟，占位符永远解析
        # 不成，api_test 验证点会对着字面量 ``{{svc.quota.url}}`` 发请求。
        self._normalize_service_declarations(plan)

        # api_test 断言契约：运行器认不出来的 VP 一条都不许进执行阶段
        # （它会被永远判成 FAILED —— 那是计划缺陷，不是产品缺陷）。
        _api_violations = self._api_schema_report(plan)
        if _api_violations:
            _ids = ", ".join(v["id"] for v in _api_violations)
            _first_issues = "; ".join(
                f"{v['id']}: {d}"
                for v in _api_violations
                for d in v["issues"]
            )
            raise ApiTestSchemaViolation(
                f"验证分支的机器计划里 api_test 验证点不合规（运行器词表漂移"
                f"或手工改动）：{_ids}. First issues: {_first_issues}",
                violations=_api_violations,
            )

        print(
            f"[Verification] Verification branch: loaded "
            f"{len(points)} VPs from {path.name} — no Phase-1 LLM call"
        )
        return plan

    #: 按改动面裁掉用不上的 ``ui_validation`` 验证点（缺陷 B 第 2 条）。
    #:
    #: 实现是模块级的纯函数（不碰 agent 的任何状态），这里挂一个
    #: ``staticmethod`` 别名，让 ``verification_agent.
    #: _apply_ui_validation_policy(plan, surface)`` 与
    #: ``agent._apply_ui_validation_policy(plan, surface)`` 两种写法都成立 ——
    #: 调用点与测试用哪种都不该成为"这个功能能不能用"的前提。
    _apply_ui_validation_policy = staticmethod(_apply_ui_validation_policy)

    #: 按改动面把验证方法字段归一化（缺陷 B 第 1、3、4 条的生成侧）。
    #:
    #: 与 :func:`_apply_ui_validation_policy` 同一个理由挂成 ``staticmethod``
    #: 别名：两种写法都成立，调用点与测试用哪种都不该成为"这个功能能不能用"
    #: 的前提。
    _apply_method_policy = staticmethod(_apply_method_policy)

    def _enrich_vps_with_execution_metadata(self, plan_data: dict) -> dict:
        """Annotate each verification point with ``timeout_seconds`` and ``execution_group``.

        Two fields are added in-place on every VP:

        * ``timeout_seconds`` — the per-VP timeout as resolved by
          :class:`TimeoutPolicy` (per-VP override > per-method default
          > global default). Mirrors the executor's ``wait_for`` boundary
          so the saved plan is the single source of truth.
        * ``execution_group`` — the 0-based index of the group this VP
          belongs to in :class:`ExecutionProfileGenerator`'s group
          order. VPs sharing an index run in the same concurrency slot.

        The enrichment is a pure function over ``plan_data`` and the
        agent's :attr:`timeout_policy` — no I/O, no LLM. A plan with no
        ``verification_points`` (or non-dict entries) is returned
        unchanged so this method is safe to call on partially-parsed
        LLM output.

        Required field validation: For ``automated_test`` VPs, ``test_command``
        is mandatory; ``title`` and ``expected_result`` are mandatory for all VPs.
        Missing fields are filled with sensible defaults to prevent downstream
        failures from empty LLM output.
        """
        verification_points = plan_data.get("verification_points") if isinstance(plan_data, dict) else None
        if not isinstance(verification_points, list) or not verification_points:
            return plan_data

        # Build a vp_id → group_index map by walking the profile's
        # group_profiles (which preserves first-seen method order).
        #
        # No capacity rides along, and this is the whole story now: the
        # round has no width to declare, so the value object is not told
        # one. It used to be handed ``self._live_vp_capacity()`` here —
        # a live read whose only purpose was to stop the profile
        # publishing some other number as if it were the width, and with
        # ``parallelism_cap`` gone there is no other number left to
        # contradict. Passing nothing also saves a CC Switch round-trip
        # on a path that only needs group indices.
        profile = ExecutionProfileGenerator(
            plan_data,
            timeout_policy=self.timeout_policy,
        ).build()
        vp_to_group_index: Dict[str, int] = {}
        for group_index, group in enumerate(profile.get("group_profiles", []) or []):
            for vp_id in group.get("vp_ids", []) or []:
                vp_to_group_index[str(vp_id)] = int(group_index)

        for vp in verification_points:
            if not isinstance(vp, dict):
                continue
            method = str(vp.get("verification_method", "") or "").strip() or "manual_check"
            vp_id = str(vp.get("id", "") or "")

            # Required field validation: fill defaults for empty fields
            if not vp.get("title"):
                vp["title"] = f"验证点 {vp_id}"
            if not vp.get("expected_result"):
                vp["expected_result"] = "验证通过"
            # 2026-09-18（method 收敛）：`echo 'Basic functionality check'`
            # 兜底整条删除。它退出 0 却什么都没验，而零测试门禁随后必然把
            # 这样一条 VP 判死 —— an earlier plan 28 条 VP 里有 10 条是这么来的，
            # 且从生成那一刻起就注定 FAILED。现在缺命令/缺断言的 VP 会被
            # `_api_schema_report`（api_test）或 `_normalize_legacy_methods`
            # （退役 method）显式报出来，不再用假命令糊过去。

            vp["timeout_seconds"] = int(self.timeout_policy.resolve(method))
            vp["execution_group"] = int(vp_to_group_index.get(vp_id, 0))

        return plan_data

    def _load_documents(self) -> Dict[str, str]:
        """Load PRD, architecture, and test design documents."""
        documents = {}

        # Try PRD JSON first, fallback to markdown
        if self.prd_json_file.exists():
            with open(self.prd_json_file, "r", encoding="utf-8") as f:
                prd_data = json.load(f)
            documents["prd"] = json.dumps(prd_data, ensure_ascii=False, indent=2)
        elif self.prd_file.exists():
            with open(self.prd_file, "r", encoding="utf-8") as f:
                documents["prd"] = f.read()

        # Architecture design
        if self.arch_file.exists():
            with open(self.arch_file, "r", encoding="utf-8") as f:
                documents["arch"] = f.read()

        # Test design
        if self.test_file.exists():
            with open(self.test_file, "r", encoding="utf-8") as f:
                documents["test"] = f.read()

        return documents

    #: 语义审计一次最多送多少个 VP 进去（防止单次 prompt 过长）。
    _SEMANTIC_AUDIT_BATCH = 12

    def _llm_audit_commands(self, plan_data: dict) -> List[Dict[str, Any]]:
        """LLM semantic audit of VP acceptance commands.

        **No longer on any live path (2026-09-18).** VP 已经没有
        ``test_command`` 了，这个方法没有对象可查，生成回路与增量回路都不再
        调用它。保留而不删除是因为它连同 :mod:`verification_command_guard`
        是一套完整、有测试的护栏（静态形态 + LLM 语义两层），删掉它是一个
        独立的判断：要么彻底退役这套护栏，要么让 ``evidence_command`` 之类
        的 VP 侧命令重新用上它。等这个决定做了再删，别顺手删。

        The method is kept working (its tests still pass) so that decision
        stays cheap to reverse.
        """

        """对静态层 abstain 的命令做一次 LLM **语义**审计（2026-09-15）。

        当固定代码无法判断一条验收命令是否真的界定了范围时，就只能读懂它
        再去判断。这类判断的要求高，所以走 high 档（``HiProvider`` 在旧
        命名下对应的档位），通过 per-call 场景覆盖请求。

        触发条件是 :func:`needs_semantic_review` —— 命令里没有任何认得出来的
        测试 runner，静态规则无从判断它的范围。典型是自定义脚本 / shell 审计：
        VP-020 的 ``python tools/verify_fixture_integrity.py`` 退出 0 但采样
        0 个 fixture；VP-017 的 ``grep ... frontend/ || echo CLEAN`` 扫一个
        不存在的目录还把退出码吞掉。**两者都不是"无界"，是"看起来跑了、其实
        什么都没验"** —— 形态检查抓不到，只能读懂语义。

        走 ``verification_command_audit`` 场景（``provider_routing.yaml``
        映射到 ``high`` 档）。

        返回与 :func:`annotate_plan` 同形状的 findings，并**就地**给判定无效的
        VP 写 ``command_guard``。审计是**增益**：provider 不可用、返回不是
        JSON、判定结果缺字段 —— 任何失败都静默跳过，绝不能让计划生成因此挂掉。
        """
        points = plan_data.get("verification_points")
        if not isinstance(points, list):
            return []

        # 2026-09-16: Phase 2 豁免语义审计。全量关卡（nightly CI / 全量 E2E）
        # 的"范围"本来就是整仓，语义审计按"这条命令证明得了它的断言吗"去判
        # 会把合法的全量命令判成无效，与提示词要求直接冲突。
        from verification_phases import is_final_gate

        candidates = [
            vp for vp in points
            if isinstance(vp, dict)
            and not is_final_gate(vp)
            and _needs_semantic_review(vp.get("test_command"))
        ]
        if not candidates:
            return []

        findings: List[Dict[str, Any]] = []
        for start in range(0, len(candidates), self._SEMANTIC_AUDIT_BATCH):
            findings.extend(
                self._audit_command_batch(
                    candidates[start:start + self._SEMANTIC_AUDIT_BATCH]
                )
            )
        return findings

    def _audit_command_batch(
        self, batch: List[Dict[str, Any]],
    ) -> List[Dict[str, Any]]:
        """审计一批 VP；返回被判 ``bounded: false`` 的那些。"""
        payload = {
            "verification_points": [
                {
                    "id": vp.get("id"),
                    "title": vp.get("title"),
                    "expected_result": vp.get("expected_result"),
                    "test_command": vp.get("test_command"),
                }
                for vp in batch
            ],
        }
        try:
            # 复用 agent 自己的 coding_tool，只做 **per-call 场景覆盖**。
            #
            # 早先的写法是另起一个 ``create_coding_tool(scene=...)`` —— 那在
            # 测试里会建出**真实**工具、真的打一次 provider（实测发生过，
            # 单测里跑出了真实的 LLM 判定）。复用同一个工具就没有这个缝。
            #
            # 不传 timeout —— 继承统一的 900s 静默 / 1800s idle / 1h 规则
            # （2026-09-15，：显式值会**替换**而不是嵌套那套窗口）。
            result = self.coding_tool.query_json(
                prompt=json.dumps(payload, ensure_ascii=False, indent=2),
                system_instruction=VERIFICATION_COMMAND_AUDIT_SYSTEM_PROMPT,
                scene="verification_command_audit",
            )
        except Exception as exc:  # noqa: BLE001 — 审计失败绝不阻断计划生成
            print(
                "[Verification] command audit skipped "
                f"({type(exc).__name__}: {exc})"
            )
            return []

        if not isinstance(result, dict):
            return []
        by_id = {
            str(item.get("id")): item
            for item in (result.get("results") or [])
            if isinstance(item, dict)
        }

        findings: List[Dict[str, Any]] = []
        for vp in batch:
            verdict = by_id.get(str(vp.get("id")))
            # 只有**明确的 false** 才作数：字段缺失、类型不对、true —— 一律
            # 当没判过。宁可漏报也不误报（误报会让 LLM 为过检查空转）。
            if not isinstance(verdict, dict) or verdict.get("bounded") is not False:
                continue
            reason = str(verdict.get("reason") or "").strip() or "(未给理由)"
            violation = {
                "code": "llm_semantic_audit",
                "detail": (
                    "语义审计判定这条命令不能真正验证该断言："
                    f"{reason}。请改写成一条确实会检查这条断言的命令。"
                ),
            }
            vp["command_guard"] = {"violations": [violation]}
            findings.append({
                "id": vp.get("id"),
                "title": vp.get("title"),
                "test_command": vp.get("test_command"),
                "violations": [violation["code"]],
            })
        return findings

    def _build_planning_prompt(
        self,
        documents: Dict[str, str],
        surface: Optional[ChangeSurface] = None,
        task_rows: Optional[List[Dict[str, Any]]] = None,
    ) -> str:
        """Build prompt for verification plan generation.

        Args:
            documents: PRD / 架构 / 测试文档。
            surface: 本次改动面（文件清单 + 分类 + 是否触及界面）。**可选** ——
                空改动面（或 ``None``）时整段略去，老提示词逐字节不变。
            task_rows: 本次任务清单（``id`` + ``title`` + ``files_to_modify``）。
                **可选** —— 空清单时整段略去，老提示词逐字节不变。生成器据此
                在每条验证点上填 ``source_task_ids``（可选；范围由验证点
                自己声明 ``covers_paths``）。
        """
        parts = []

        if "prd" in documents:
            parts.append(f"## PRD 文档\n\n{documents['prd']}")

        if "arch" in documents:
            parts.append(f"## 架构设计文档\n\n{documents['arch']}")

        if "test" in documents:
            parts.append(f"## 测试设计文档\n\n{documents['test']}")

        # 2026-11-05（改动面注入）：改动面是生成器判断"用什么方式验"的唯一
        # 依据 —— 它不进提示词，生成器就仍然只看 PRD / 架构 / 测试文档。
        surface_block = _render_change_surface(surface)
        if surface_block:
            parts.append(surface_block)

        # 生成器可以声明"我验的是哪几个任务"（``source_task_ids``），前提是
        # 它知道有哪些任务、id 是多少。这段是纯输入注入；范围的第一来源是
        # 验证点自己声明的 ``covers_paths``，任务清单只是派生兜底。
        task_block = _render_task_catalog(task_rows)
        if task_block:
            parts.append(task_block)

        if not parts:
            return "请基于当前项目生成基础验证计划。"

        # 2026-11-05（缺陷 B 第 1、3、4 条的生成侧）：输出约束段讲的是"计划该
        # 长成什么样" —— ``e2e_kind`` / ``entry_command`` / ``cost`` 这些字段
        # 不讲清楚，执行器那两套能力（command 类 e2e、成本闸）在真实计划里就
        # 永远不会被触发。
        #
        # 放在"没有文档"那条兜底**之后**：没有任何输入时提示词是那句固定的
        # "生成基础验证计划"，那一行一个字都不许动。
        parts.append(_render_output_constraints(surface))

        return "\n\n".join(parts)

    def _generate_minimal_plan(self, documents: Dict[str, str]) -> dict:
        """Fallback plan for when Phase 1 planning fails outright.

        2026-09-18: this used to emit a single ``automated_test`` VP whose
        ``test_command`` was ``echo 'Basic functionality check'``. That
        method is retired, and the echo proved nothing — it exited 0 and
        the zero-tests gate then failed the VP, so the round failed for a
        reason nobody could act on.

        The honest shape of "we could not plan this round" is a VP that
        says so. ``code_review`` is used because it is the one remaining
        method that can be judged without a runnable artifact, and its
        criterion here is literally "planning failed", which a reviewer
        will correctly grade FAILED.
        """
        plan = {
            "verification_points": [
                {
                    "id": "VP-001",
                    "title": "验证计划生成失败",
                    "related_prd_criteria": "(无法生成验证计划)",
                    "verification_method": "code_review",
                    "priority": "high",
                    "expected_result": (
                        "本轮的验证计划未能生成（Phase 1 LLM 多次失败）。"
                        "本 VP 存在的唯一目的是把这一失败显式暴露出来，"
                        "而不是让它伪装成一次通过。"
                    ),
                }
            ],
            "plan_generation_failed": True,
        }
        print(
            "[Verification] WARNING: falling back to the minimal plan — "
            "Phase 1 could not produce a real verification plan this round"
        )
        return self._enrich_vps_with_execution_metadata(plan)

    # -----------------------------------------------------------------------
    # Which copy judges this round (VP-049, 2026-11-09)
    # -----------------------------------------------------------------------

    def _harness_modules(self) -> LoadedHarness:
        """The modules that judge **this** round — and where they came from.

        2026-11-09（VP-049）：验证轮由 harness 里的**长驻进程**执行
        （AC server 常年不重启），它通过 ``sys.path`` 解析
        ``verification_subagent`` / ``verification_executor``，拿到的是
        **harness 自己那份**——不是被测树里修好的那份。于是"修复停在分支
        上、判定跑的是旧代码"，而报告里看不出任何异样。

        所以判定用的模块必须**按被测树解析**：候选路径、框架检出判定、加载
        纪律与回落规则全在 :mod:`verification_harness_loader` 里（那里逐字
        记录了同一失效类）。本方法只负责接线：

        * **每轮重新解析** —— 缓存的键是 ``(project_dir, round)``，轮次开始
          时整个丢弃；长驻进程不会拿着一份陈旧的模块判定一整轮；
        * **解析不了不打断这一轮** —— 异常一律回落 harness 自己那一份，
          并把原因写进出处（回落是事实，不是失败）。

        Returns:
            The resolved modules and their provenance.
        """
        key = (
            str(getattr(self, "project_dir", "") or ""),
            int(getattr(self, "_current_round", 0) or 0),
        )
        cache = getattr(self, "_harness_modules_cache", None)
        if not isinstance(cache, dict):
            cache = {}
            self._harness_modules_cache = cache
        cached = cache.get(key)
        if cached is not None:
            return cached
        try:
            loaded = load_harness_modules(getattr(self, "project_dir", None))
        except Exception as exc:  # noqa: BLE001 - a fallback, never a failure
            logger.warning(
                "[harness_loader] could not resolve the modules for round %s; "
                "falling back to the harness' own copies: %s",
                key[1], exc,
            )
            loaded = _fallback_harness_modules(exc)
        cache[key] = loaded
        return loaded

    def _verification_subagent_class(self) -> Any:
        """The ``VerificationSubAgent`` class that judges this round.

        解析到**被测树**那份时用它；回落时**晚绑定**到模块全局
        （``globals()["VerificationSubAgent"]``）—— 晚绑定是必须的：
        harness 自己那一份是框架的**注入点**（框架的测试替换
        ``verification_agent.VerificationSubAgent``），早绑定会把那次替换
        悄悄丢掉。
        """
        loaded = self._harness_modules()
        provenance = dict(getattr(loaded, "provenance", {}) or {})
        subagent = dict(provenance.get("subagent") or {})
        if subagent.get("resolution") == RESOLUTION_PROJECT:
            resolved = getattr(
                getattr(loaded, "subagent_module", None),
                "VerificationSubAgent",
                None,
            )
            if resolved is not None:
                return resolved
        return _late_bound("VerificationSubAgent")

    def _verification_executor_class(self) -> Any:
        """The ``VerificationExecutor`` class that judges this round.

        与 :meth:`_verification_subagent_class` 同一套规则：解析到被测树
        那份时用它，回落时晚绑定到模块全局。
        """
        loaded = self._harness_modules()
        provenance = dict(getattr(loaded, "provenance", {}) or {})
        executor = dict(provenance.get("executor") or {})
        if executor.get("resolution") == RESOLUTION_PROJECT:
            resolved = getattr(
                getattr(loaded, "executor_module", None),
                "VerificationExecutor",
                None,
            )
            if resolved is not None:
                return resolved
        return _late_bound("VerificationExecutor")

    def _method_tables(self) -> Tuple[Tuple[str, ...], Tuple[str, ...]]:
        """The method table of the module that judges this round.

        **同一份**：方法表与子 agent、执行器必须来自同一个模块 ——
        一份词汇表配一个别的执行器，等于用两种语言判同一条 VP。方法表住在
        ``verification_subagent`` 里（``SUPPORTED_METHODS`` /
        ``LEGACY_METHODS``），所以它跟着子 agent 那一份走。

        解析到的那份没有方法表时回落 harness 自己那份：一张**空表**会把
        每一条 VP 都判成"方法不存在"，那是比回落更坏的结果。
        """
        loaded = self._harness_modules()
        module = getattr(loaded, "subagent_module", None)
        supported = tuple(getattr(module, "SUPPORTED_METHODS", ()) or ())
        legacy = tuple(getattr(module, "LEGACY_METHODS", ()) or ())
        if supported:
            return supported, legacy
        return _harness_method_tables()

    def _supported_methods(self) -> Tuple[str, ...]:
        """The methods this round's copy of the framework can execute."""
        return self._method_tables()[0]

    def _legacy_methods(self) -> Tuple[str, ...]:
        """The methods this round's copy of the framework has retired."""
        return self._method_tables()[1]

    def _record_harness_provenance(self) -> None:
        """Write "which copy judged this round" where it cannot be lost.

        2026-11-09（VP-049）：出处不是可有可无的日志行 —— 上一轮失效的
        根因正是"报告里看不出判定跑的是哪份代码"，于是修复停在分支上而
        判定照旧跑旧代码。出处落两处：

        * 轮日志（``logs/verification_<n>_<ts>.log``）—— 读这一轮的人看得到；
        * 持久化审计事件（``logs/audit_events.jsonl``）—— 不依赖轮日志是否
          打开，事件不会因为"当时没有日志文件"而丢。

        写失败被吞掉（与 :meth:`_record_verifier_provenance` 同一处置）：
        出处写不进去是**这一轮的事实**，不是这一轮的失败。
        """
        try:
            loaded = self._harness_modules()
        except Exception:  # noqa: BLE001 - provenance never fails a round
            logger.debug(
                "[harness_loader] could not resolve the modules to record",
                exc_info=True,
            )
            return
        provenance = dict(getattr(loaded, "provenance", {}) or {})
        for key in ("subagent", "executor"):
            data = dict(provenance.get(key) or {})
            if not data:
                continue
            try:
                from verification_persistence import write_audit_event

                write_audit_event(
                    self.plan_dir,
                    f"harness_{key}",
                    "harness_provenance_recorded",
                    data,
                )
            except Exception:  # noqa: BLE001 - provenance never fails a round
                logger.debug(
                    "[harness_loader] could not record the %s provenance in "
                    "the audit trail", key, exc_info=True,
                )
            try:
                self.persistence.write_verification_point_log(
                    f"harness_{key}",
                    "harness_provenance_recorded",
                    data,
                )
            except Exception:  # noqa: BLE001 - provenance never fails a round
                logger.debug(
                    "[harness_loader] could not record the %s provenance in "
                    "the round log", key, exc_info=True,
                )

    # -----------------------------------------------------------------------
    # Phase 2: Execution
    # -----------------------------------------------------------------------

    def start_verification_round(self, round_number: int) -> Path:
        """
        Start a new verification round. Creates log file and archives old data.

        Args:
            round_number: Current round number (1-indexed)

        Returns:
            Path to the new log file
        """
        self._current_round = round_number
        # 2026-11-09（VP-049）：**每轮重新解析**判定用的模块。缓存整个
        # 丢掉 —— 树在两轮之间改了，这一轮判的就必须是改过的那一份；留着
        # 上一轮解析出来的模块，等于让长驻进程拿着旧代码判新一轮。
        self._harness_modules_cache = {}
        # 2026-11-06（本轮起点）：本轮开工的时刻 —— 读拒绝账本时用它把
        # "本轮之前写的记录"（轮次退回后残留的旧证据）剔掉。记在这里，
        # 因为这里是 ``_current_round`` 被定下来的那一步，也就是"本轮开始"
        # 的那一步。
        self._round_started_at = self._record_round_started_at(round_number)
        # 2026-10-25 (repair-r1-26): the environment verdict is a
        # **round** verdict.  Last round's blocked round says nothing
        # about this one — the service may be up now — so the record
        # starts empty every round, exactly like the round's other
        # per-round state.
        self._environment_blocked = False
        self._environment_blocked_details = []
        self._environment_blocked_event_written = False
        # 2026-10-25 (repair-r1-32): the one automatic re-run is a
        # **round's** allowance — a new round gets a new one.
        self._environment_rerun_attempted = False
        # 2026-10-26: the round's own evidence is checked **once** per
        # round.  A new round gets a new check: last round's evidence
        # says nothing about this one.
        self._round_evidence_reconciled = False
        # 2026-10-25 (repair-r1-31): the address record is a **round's**
        # record.  Last round's addresses say nothing about this one —
        # the service may be on another port now — so the table starts
        # empty, and the round gets its own request id to hang its
        # evidence on.
        self._vp_address_records = {}
        self._vp_attempts = {}
        self._observed_instances = {}
        self._round_request_id = _mint_request_id(
            self.plan_dir.name, round_number,
        )
        log_path = self.persistence.start_round(round_number)
        # 2026-11-09（VP-049）：本轮判定用的模块出处必须**落盘** —— 轮
        # 日志与持久化审计事件各一份。放在 ``start_round`` 之后，因为轮
        # 日志那时才打开（写不进去也不影响这一轮：出处写失败被吞掉）。
        self._record_harness_provenance()
        # 2026-11-05（轮次作用域）：这一轮的 HEAD、上一轮的 HEAD、以及
        # "这一轮相对上一轮改了什么"必须**在轮次开始时**记下来 ——
        # 复用判定要拿它跟上一轮的 verdict 对照，而上一轮那些改动正是本轮
        # 开工前就已经存在的。轮次跑完再记就晚了：那时候记到的是本轮自己
        # 造成的改动，不是"本轮开工时相对上一轮"的那批。
        self._record_round_scope(round_number)
        return log_path

    def _record_round_started_at(self, round_number: int) -> Optional[str]:
        """记下本轮开工的时刻（ISO-8601 UTC），并落盘。

        落盘位置：``<plan_dir>/vp_write_scope/rounds/round-<n>.started``
        （一行 ISO 串）。

        **文件已存在 → 用文件里的时间。** 那说明这一轮是重启后接着跑的
        （后端重启、或者同一轮被再次启动）：起点必须还是原来那个起点。
        换成"现在"会把本轮中途已经发生的拒绝记录排除在本轮之外 —— 起点
        一旦往前挪，越权写就查不出来了；而且重启之后会退化成"全读"，正是
        这个改动要修的坑。

        文件不存在 → 写当前时间。

        落盘失败不是致命的：起点退回"这次进程记下的时刻"，内存里仍然可用
        （只是下次重启后会退化）。返回 ``None`` 表示"完全拿不到起点"，
        读账本时按全量读处理 —— 与这个参数存在之前的行为一致。

        Args:
            round_number: The round that is starting.

        Returns:
            The round's start stamp, or ``None`` when it cannot be
            determined at all.
        """
        try:
            now = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        except Exception:  # pragma: no cover - defensive
            logger.exception(
                "[verification_write_guard] could not read the clock for "
                "round %s's start stamp",
                round_number,
            )
            return None

        try:
            marker = Path(self.plan_dir) / "vp_write_scope" / "rounds" / (
                f"round-{int(round_number)}.started"
            )
            if marker.is_file():
                existing = marker.read_text(encoding="utf-8").strip()
                if existing:
                    # This round is being resumed — keep its original start.
                    return existing
            marker.parent.mkdir(parents=True, exist_ok=True)
            marker.write_text(now + "\n", encoding="utf-8")
        except Exception:  # pragma: no cover - defensive
            logger.exception(
                "[verification_write_guard] could not persist round %s's "
                "start stamp",
                round_number,
            )
            return now
        return now

    def _clear_round_started_at(self, round_number: int) -> None:
        """收掉这一轮尝试的起点标记。

        这一轮**结束**了 —— 于是"下一个对同一个轮次号的尝试"是一次新的
        尝试，它该有自己的起点。没有这一步的话，``reset_rounds`` 之后的
        那一轮会接着用上一次尝试的起点（比上一次还早），上一次尝试留下的
        拒绝记录就又算进了这一轮的证据里 —— 正是这个改动要修的坑。

        删不掉不算失败：起点标记留着只是让下一次尝试的起点偏早（多算证据，
        不会少算），而这一轮已经结束、它的裁决已经写完了。

        Args:
            round_number: The round that just ended.
        """
        plan_dir = getattr(self, "plan_dir", None)
        if plan_dir is None:
            # 没有 plan 目录的实例（测试里的残缺 stub）没有标记可收。
            # 这一步跑在轮次方法的 ``finally`` 里 —— 在这里抛会把轮次真正的
            # 失败原因盖掉，所以拿不到就什么都不做。
            return
        try:
            marker = Path(plan_dir) / "vp_write_scope" / "rounds" / (
                f"round-{int(round_number)}.started"
            )
            if marker.exists():
                marker.unlink()
        except Exception:  # pragma: no cover - defensive
            logger.exception(
                "[verification_write_guard] could not clear round %s's "
                "start stamp",
                round_number,
            )

    def _record_round_scope(self, round_number: int) -> None:
        """记录本轮的轮次作用域（HEAD / 上一轮 HEAD / 变更集）。

        变更集 = ``diff(上一轮 HEAD → 本轮 HEAD)`` ∪ 工作区的脏文件
        （口径在 :mod:`verification_round_scope` 里，读的人与算的人因此
        是同一份）。

        上一轮的记录缺失 → ``prev_head_sha`` 是 ``None``、变更集是空的 ——
        空在这里意味着**"不知道变了什么"**而不是"什么都没变"，读记录的人
        必须按前者处理（未知 → 全量重跑）。

        记录失败不得阻断轮次启动：作用域记录是复用判据的**输入**，缺了它
        只是"下一轮全量跑"，不是"这一轮跑不起来"。
        """
        try:
            repo_root = Path(self.project_dir)
            head_sha = current_head_sha(repo_root)

            previous = load_round_scope(self.plan_dir, round_number - 1)
            prev_head_sha: Optional[str] = None
            if isinstance(previous, dict):
                candidate = previous.get("head_sha")
                if isinstance(candidate, str) and candidate.strip():
                    prev_head_sha = candidate.strip()

            changed: Tuple[str, ...] = ()
            if head_sha and prev_head_sha:
                changed = changed_files(repo_root, prev_head_sha, head_sha)

            record_round_scope(
                self.plan_dir,
                round_number,
                head_sha=head_sha,
                prev_head_sha=prev_head_sha,
                changed=changed,
            )
        except Exception as exc:  # noqa: BLE001 — 记录失败不阻断轮次
            logger.warning(
                "verification round scope record failed (round=%s): %s",
                round_number, exc,
            )

    def execute_verification_plan(self, plan_data: Optional[dict] = None) -> dict:
        """
        Phase 2: Execute verification plan (sync entry point).

        Args:
            plan_data: Optional verification plan (loads from file if not provided)

        Returns:
            Execution results dict with verification point results

        This is the synchronous wrapper around :meth:`execute_verification_plan_async`
        so existing call-sites (and tests) that treat verification as a
        blocking step keep working unchanged. The async version is the
        canonical implementation that groups VPs by method and runs
        each group concurrently behind a gate sized from the live
        provider fleet.

        As with :meth:`_execute_verification_point`, when this method
        is called from inside a running event loop (under
        ``pytest-asyncio`` or any async context), ``asyncio.run``
        would raise. We fall back to ``nest_asyncio`` (now installed
        in the dev environment) which patches the running loop to
        allow nested ``run_until_complete`` calls.
        """
        if self.persistence._log_file is None:
            self.start_verification_round(self._current_round or 1)
        try:
            asyncio.get_running_loop()
        except RuntimeError:
            return asyncio.run(self.execute_verification_plan_async(plan_data))
        # Loop is running: schedule on it and wait via run_coroutine_threadsafe
        # (which works even from the same thread for completion
        # notification).
        import nest_asyncio  # type: ignore
        nest_asyncio.apply()
        return asyncio.run(self.execute_verification_plan_async(plan_data))

    async def execute_verification_plan_async(
        self, plan_data: Optional[dict] = None
    ) -> dict:
        """Async version of :meth:`execute_verification_plan`.

        .. warning::
           **Legacy path — not the live verification round.** The live
           round is :meth:`run_full_verification`, which goes through
           :class:`VerificationExecutor` and builds no width at all
           (2026-10-13). This method is kept because tests and e2e still
           drive it, and deleting it was not in scope. It retains a
           gate-based bound, so its width semantics are *not* the live
           round's.

        Pipeline:

        1. Load the plan (or use the one passed in).
        2. :meth:`_partition_vps_by_method` buckets VPs by their
           ``verification_method`` field, preserving first-seen order.
        3. ``manual_check`` groups short-circuit to ``SKIPPED`` and
           never enter the gather / gate path.
        4. Each remaining group is dispatched via
           :func:`asyncio.gather` so multiple groups run in parallel,
           and the in-flight VPs are rate-limited by two bounds, both
           re-read every time either binds: the plan-wide one and each
           group's own. Both come from the verification scene's
           providers — how many VPs the fleet can actually serve this
           second — and both fall back to the declared fleet ceiling
           only when that scene cannot be resolved at all
           (:func:`_verification_vp_capacity`).
        5. :meth:`_execute_group` emits a ``group_started`` and
           ``group_completed`` event on the persistence log so
           downstream observers (the JSONL log parser, the
           ExecutionProfileGenerator, the bridge UI) can correlate
           per-VP events with the group they ran in.
        """
        print("[Verification] Phase 2: Executing verification plan...")

        if plan_data is None:
            if not self.verification_plan_file.exists():
                raise FileNotFoundError("Verification plan not found. Run generate_verification_plan first.")
            with open(self.verification_plan_file, "r", encoding="utf-8") as f:
                plan_data = json.load(f)

        verification_points = plan_data.get("verification_points", [])

        groups = self._partition_vps_by_method(plan_data)

        all_results: List[Dict[str, Any]] = []
        # Track per-VP errors so a single misbehaving VP doesn't
        # bring the whole batch down — the same defensive policy as
        # the legacy sync loop.
        for vp in verification_points:
            vp_id = vp.get("id", "unknown")
            method = vp.get("verification_method", "manual_check")
            print(f"[Verification] Executing {vp_id}: {vp.get('title', '')} ({method})")

        # manual_check: short-circuit to SKIPPED, do not enter the
        # parallel pipeline (no async work, no timeout, no
        # group events — they would be misleading because the
        # "group" never actually ran anything).
        for method, group_vps in groups.items():
            if method == "manual_check":
                for vp in group_vps:
                    all_results.append(
                        {
                            "id": vp.get("id", "unknown"),
                            "status": "SKIPPED",
                            "actual_result": "需要人工验证",
                            "reasons": ["需要人工验证"],
                            "evidence": "验证方法为 manual_check，需要人工介入",
                        }
                    )

        non_manual_groups = [
            (method, vps) for method, vps in groups.items() if method != "manual_check"
        ]

        if non_manual_groups:
            # ONE plan-wide bound, shared by every group, layered over
            # each group's own bound.
            #
            # The per-group bound alone does not bound the plan: it is
            # applied once per group and the groups are gathered
            # together, so the real fan-out is ``group_cap ×
            # group_count``. Four groups at 4 gives 16, and a fifth and
            # sixth group would give 24 — each in-flight VP is a
            # ``claude`` subprocess competing for the same provider slots.
            #
            # Both bounds are the *same live number* while the scene can
            # be resolved (:func:`_verification_vp_capacity`), read
            # again each time either one binds. That is deliberate: two
            # layers reading different figures is how the plan bound
            # becomes the new ceiling — the per-group bound used to hold
            # a machine with twenty provider slots to four, and a
            # declared ceiling underneath it would have held it to
            # whatever the operator happened to have written in
            # ``provider_capacity.yaml`` instead. When the scene cannot
            # be resolved, both fall back to that declared ceiling
            # (``parallelism_cap``, the per-group fallback until
            # 2026-10-13, is gone).
            plan_gate = _plan_wide_bound(self.vp_capacity_resolver)
            coros = [
                self._execute_group(method, vps, plan_gate)
                for method, vps in non_manual_groups
            ]
            group_results = await asyncio.gather(*coros, return_exceptions=True)
            for result in group_results:
                if isinstance(result, Exception):
                    # Group-level failure (shouldn't happen, but
                    # don't let one bad group kill the batch).
                    self.persistence.write_verification_point_log(
                        "__group__",
                        "group_exception",
                        {"error": str(result)},
                    )
                    continue
                all_results.extend(result)

        # Stable, plan-order output: the gather order is the
        # group-partition order, but the per-VP order within a
        # group is the order the coroutines completed. Re-sort by
        # the plan's original index so downstream consumers (the
        # report, the bridge UI) see a predictable sequence.
        original_index = {
            vp.get("id", ""): index for index, vp in enumerate(verification_points)
        }
        all_results.sort(
            key=lambda r: original_index.get(r.get("id", ""), len(original_index))
        )

        # 2026-10-25 (repair-r1-26): same rule as the live round — a
        # round that could not reach the service is blocked as a whole.
        if self._environment_blocked:
            self._write_environment_blocked_event()
            all_results = self._mark_results_environment_blocked(all_results)

        print(f"[Verification] Completed {len(all_results)} verification points")

        execution_results = {
            "verification_points": verification_points,
            "execution_results": all_results,
            "executed_at": datetime.now().isoformat(),
        }

        # Persist the full execution envelope to SQLite
        # (``plan_verification.execution_results``) so Phase 3 can read it
        # back without touching disk. The legacy on-disk cache at
        # ``plans/{id}/verification_execution_results.json`` is no
        # longer written here — see task #3.5.
        if self.verif_repo is not None:
            try:
                self.verif_repo.save_execution_results(self.plan_dir.name, execution_results)
            except Exception:  # noqa: BLE001
                # SQLite write failures should not abort the verification
                # pipeline; the legacy cache fall-through (Phase 3 reader
                # will fall back to disk if SQLite is unavailable) is
                # the historical safety net. Logged via the surrounding
                # caller's exception handler.
                pass

        return execution_results

    async def execute_phase2_parallel(
        self, vps: List[Dict[str, Any]]
    ) -> Dict[str, Any]:
        """Top-level concurrent runner for Phase 2 execution.

        Where :meth:`execute_verification_plan_async` already gives us
        *intra-group* concurrency (VPs sharing a method run in parallel
        under a per-group :class:`asyncio.Semaphore`), this method
        layers *inter-group* concurrency on top — the four method
        groups (``ui_validation``, ``code_review``, ``automated_test``,
        ``api_test``) are dispatched in parallel via
        :func:`asyncio.gather` so the total wall-clock time is
        ``max(group_time)`` rather than the serial sum.

        Pipeline:

        1. Empty input short-circuits to ``{"results": [], "wall_seconds": 0.0}``
          — the documented "no VPs to run" contract that the
           orchestrator relies on for empty plans.
        2. :meth:`_partition_vps_by_method` buckets VPs by
           ``verification_method`` (preserving first-seen order).
        3. ``manual_check`` groups are short-circuited to ``SKIPPED``
           entries — they never enter the gather / semaphore path.
        4. **Empty groups are skipped** — a method with zero VPs in
           the input list does not produce a gather task at all.
           This is the TDD-pinned boundary that prevents zero-iteration
           coroutines from showing up as ``group_started`` events with
           ``count=0``.
        5. Each remaining non-empty group is scheduled as
           ``self._execute_group(method, vps)`` and the resulting
           coroutines are dispatched via
           ``asyncio.gather(..., return_exceptions=True)`` so a
           misbehaving group cannot terminate its peers.
        6. Group-level exceptions are caught at the boundary and
           logged via :meth:`persistence.write_verification_point_log`
           with a ``group_exception`` event so the JSONL audit trail
           captures the failure without crashing the batch.
        7. Results are re-sorted into the original plan order before
           being returned so downstream consumers (the report
           generator, the bridge UI) see a predictable sequence.

        Args:
            vps: Flat list of verification points, each carrying at
                minimum ``id`` and ``verification_method``. This is
                the same shape that ``verification_plan.json``
                ``["verification_points"]`` stores, so callers can
                pass the plan's list directly without wrapping it.

        Returns:
            ``{"results": [<one entry per input VP>], "wall_seconds": <float>}``

            ``wall_seconds`` is the wall-clock duration of the gather
            (start of the first group task to completion of the last).
            For an empty input it is ``0.0``.
        """
        if not vps:
            return {"results": [], "wall_seconds": 0.0}

        groups = self._partition_vps_by_method({"verification_points": vps})

        all_results: List[Dict[str, Any]] = []

        # manual_check: short-circuit to SKIPPED, do not enter the
        # parallel pipeline. Mirrors the policy in
        # execute_verification_plan_async — manual review cannot be
        # driven by an automated sub-agent, so we synthesise the
        # SKIPPED row here instead of scheduling a no-op coroutine.
        for method, group_vps in groups.items():
            if method == "manual_check":
                for vp in group_vps:
                    all_results.append(
                        {
                            "id": vp.get("id", "unknown"),
                            "status": "SKIPPED",
                            "actual_result": "需要人工验证",
                            "reasons": ["需要人工验证"],
                            "evidence": "验证方法为 manual_check，需要人工介入",
                        }
                    )

        # Build the gather payload: one coroutine per *non-empty,
        # non-manual* group. Empty groups are intentionally skipped
        # so we don't schedule a zero-iteration coroutine (which
        # would still emit a misleading ``group_started`` /
        # ``group_completed`` event pair with count=0).
        non_manual_groups = [
            (method, group_vps)
            for method, group_vps in groups.items()
            if method != "manual_check" and group_vps
        ]

        started_at = datetime.now()

        if non_manual_groups:
            coros = [
                self._execute_group(method, group_vps)
                for method, group_vps in non_manual_groups
            ]
            group_outcomes = await asyncio.gather(
                *coros, return_exceptions=True
            )
            for outcome in group_outcomes:
                if isinstance(outcome, Exception):
                    # Group-level failure — log the failure but do
                    # not abort the batch. ``return_exceptions=True``
                    # guarantees that other groups' results are
                    # delivered to us intact.
                    try:
                        self.persistence.write_verification_point_log(
                            "__group__",
                            "group_exception",
                            {"error": str(outcome)},
                        )
                    except Exception:
                        pass
                    continue
                all_results.extend(outcome)

        finished_at = datetime.now()
        wall_seconds = (finished_at - started_at).total_seconds()

        # Stable, plan-order output: the gather order is the
        # group-partition order, but per-VP order within a group is
        # the order coroutines completed. Re-sort by the plan's
        # original index so downstream consumers see a predictable
        # sequence (matches the convention in
        # execute_verification_plan_async).
        original_index = {
            vp.get("id", ""): index for index, vp in enumerate(vps)
        }
        all_results.sort(
            key=lambda r: original_index.get(r.get("id", ""), len(original_index))
        )

        return {"results": all_results, "wall_seconds": wall_seconds}

    def _partition_vps_by_method(
        self, plan_data: Optional[dict]
    ) -> "Dict[str, List[Dict[str, Any]]]":
        """Group verification points by ``verification_method``.

        Returns an :class:`OrderedDict`-style mapping
        ``{method: [vp, ...]}`` whose keys appear in the order the
        methods are first encountered in the plan. This is the
        stability guarantee downstream log parsers and the
        ExecutionProfileGenerator rely on — the group order in the
        persistence log must match the plan order so an observer
        can reconstruct the timeline.

        Boundary semantics:

        * ``plan_data is None`` or empty → ``{}``.
        * Missing ``verification_points`` key → ``{}``.
        * VP with no ``verification_method`` → bucketed under
          ``"manual_check"`` (the documented fallback in
          :meth:`_run_single_vp_async`).
        * Duplicate methods are *not* deduplicated — the VPs are
          appended to whichever group matches their method.
        """
        if not plan_data or not isinstance(plan_data, dict):
            return {}

        verification_points = plan_data.get("verification_points", [])
        if not verification_points:
            return {}

        # Plain dict preserves insertion order in Python 3.7+,
        # which is the order the methods are first encountered.
        groups: Dict[str, List[Dict[str, Any]]] = {}
        for vp in verification_points:
            if not isinstance(vp, dict):
                continue
            method = vp.get("verification_method", "manual_check")
            if not isinstance(method, str) or not method:
                method = "manual_check"
            groups.setdefault(method, []).append(vp)
        return groups

    def _emit_group_log(
        self,
        event_name: str,
        group_name: str,
        vps: List[Dict[str, Any]],
        ts: Any,
        data: Optional[Dict[str, Any]] = None,
    ) -> None:
        """Emit a group-level event to the active round log as a JSON line.

        Writes one entry per call, appending to the same log file the
        per-VP :meth:`verification_persistence.VerificationPersistenceManager.write_verification_point_log`
        writes to, but with a different schema so the round-level
        trace can be queried directly:

        ``GET /api/execution/{id}/logs?event=group_started`` already
        exists for the old ``event_type`` schema; the new schema
        makes ``event`` a top-level field and surfaces ``group_name``
        + ``vp_count`` + ``data`` next to the timestamp so that an
        operator scanning the log can size each group at a glance.

        The write goes through :func:`bounded_log.append_bounded_line`,
        so the round log stays bounded: the file has two writers, and
        a file is only as bounded as the least bounded of them.  The
        bounded writer also takes the same per-path lock as the
        persistence manager's, so the two writers cannot tear each
        other's lines apart when one of them rotates the file.

        Output schema (one JSON object, one line, ``\\n`` terminated):

        ::

            {
              "ts": "<ISO-8601 timestamp>",
              "level": "INFO",
              "event": "<event_name>",
              "group_name": "<group_name>",
              "vp_count": <len(vps)>,
              "data": {<caller-supplied dict>}
            }

        For ``event_name == "group_completed"`` the caller is
        expected to pass ``data={"wall_seconds": <float>}``; for
        ``group_started`` an empty ``data`` (``{}``) is the default.

        Boundary contract:

        * **Log file unwritable** — ``OSError``/``PermissionError``
          from the underlying bounded write propagates to the
          caller verbatim. The caller is expected to catch it
          locally so the VP execution loop is not affected; this
          function deliberately does **not** swallow the error.
        * **Same group, multiple emits** — the timestamp is taken
          from the ``ts`` argument verbatim (ISO-formatted for
          ``datetime`` inputs). The function does not deduplicate or
          overwrite prior entries, so consecutive emits with
          strictly-increasing ``ts`` values produce strictly-
          increasing entries in the log file.
        * **Missing fields** — the function unconditionally writes
          all six top-level keys (``ts``, ``level``, ``event``,
          ``group_name``, ``vp_count``, ``data``). There is no code
          path that omits ``ts``/``level``/``event``/``group_name``,
          so a JSON-line parser can rely on the schema holding.
        """
        log_file = self.persistence._log_file
        if log_file is None:
            raise RuntimeError(
                "No log file active. Call persistence.start_round() first."
            )

        if isinstance(ts, datetime):
            ts_str = ts.isoformat()
        else:
            ts_str = str(ts)

        if data is None:
            data = {}

        entry = {
            "ts": ts_str,
            "level": "INFO",
            "event": event_name,
            "group_name": group_name,
            "vp_count": len(vps),
            "data": data,
        }

        append_bounded_line(
            log_file,
            json.dumps(entry, ensure_ascii=False) + "\n",
        )

    async def _execute_group(
        self,
        method: str,
        vps: List[Dict[str, Any]],
        plan_gate: Optional["_VpCapacityGate"] = None,
    ) -> List[Dict[str, Any]]:
        """Run all VPs in a single method-group in parallel.

        Two bounds apply, nested:

        * ``plan_gate`` — the plan-wide fleet ceiling, built once in
          :meth:`execute_verification_plan_async` and shared by every
          group. Without it the per-group caps multiply (cap × groups).
        * this group's own gate — the same live number as the plan's
          while the verification scene resolves, so the plan bound can
          never become the tighter of the two.

        Both are :class:`_VpCapacityGate`, which re-reads its width each
        time it binds rather than fixing it at construction. That is the
        point: a group used to be held to a number typed into
        ``verification.yaml``, and four was far below what one provider
        declaring ten can serve — so four verification points could be
        in flight while doing nothing at all, each asleep on a closed
        quota window, and the fifth would never get a turn. The width now
        tracks the fleet: what the scene's providers can serve this
        second, scaling with their remaining 5-hour budget and losing a
        provider's share entirely the moment that provider is shut.

        ``plan_gate`` is passed in rather than constructed here, but still
        defaulted: a caller driving a single group directly (tests,
        ad-hoc repros) gets a correctly-sized one instead of an unbounded
        gather. For a single group the two coincide anyway.

        Two persistence events bracket the run:

        * ``group_started`` — emitted *before* the gather, with
          ``method`` and ``count`` so consumers can size the group
          up front.
        * ``group_completed`` — emitted *after* the gather, with
          ``method``/``count``/``status_counts``/``duration_sec``
          so the JSONL log parser and the bridge UI can render
          "X passed, Y failed" badges per group.

        The ``__group__`` sentinel ``vp_id`` is reused for every
        group event so the existing log-reader query
        ``.filter(event="group_started")`` picks them up without
        needing a new schema.
        """
        if not vps:
            return []

        # Emit group_started before the gather so a downstream
        # consumer that starts reading mid-run can still see what
        # the agent is about to do.
        self.persistence.write_verification_point_log(
            "__group__",
            "group_started",
            {"method": method, "count": len(vps)},
        )

        # New-schema group_started entry: top-level ``event`` +
        # ``group_name`` + ``vp_count`` so
        # ``GET /api/execution/{id}/logs?event=group_started``
        # surfaces the group trace directly. The OSError is caught
        # locally so an unwritable log directory never blocks the
        # VP execution loop.
        try:
            self._emit_group_log(
                "group_started",
                method,
                vps,
                datetime.now(),
            )
        except OSError:
            pass

        if plan_gate is None:
            plan_gate = _plan_wide_bound(self.vp_capacity_resolver)

        # Two bounds, and they say the same thing whenever the scene can
        # be resolved. The group's own reader is the live scene with the
        # declared fleet ceiling behind it — the same pair
        # :func:`_plan_wide_bound` uses. Its fallback used to be
        # ``parallelism_cap``, an operator-typed number kept alive
        # precisely for a chain that cannot be resolved; that number is
        # gone (2026-10-13), and the declared ceiling is what is left to
        # stand behind an unresolvable chain.
        #
        # NOTE: this is the legacy per-group path, not the live round.
        # ``run_full_verification`` builds no gate at all — see there.
        # This survives because :meth:`execute_verification_plan_async`
        # and :meth:`execute_phase2_parallel` still call it, and deleting
        # that path is not this change's business. It is production-dead
        # (no production caller reaches either of those two methods).
        group_gate = _plan_wide_bound(self.vp_capacity_resolver)
        # No ``_note_vp_capacity`` here, unlike the live path. That field
        # is a *measurement* of a round that ran; a gate's configured
        # width is not one, and recording it would publish a derived
        # number under a name that promises an observed one.
        _ = group_gate

        async def _run_with_semaphore(vp: Dict[str, Any]) -> Dict[str, Any]:
            # The semantic this loop exists to establish: a gate slot means
            # "a verification point is WORKING", not "a verification point
            # is in flight". It used to mean the latter, and the two come
            # apart the moment a point is asleep in the provider slot queue
            # — which it is, for as long as the tier stays saturated, while
            # both of its gates stay taken. A round whose points are all
            # queued reads from the outside as a fully-busy fleet and
            # produces nothing, so the gate was spending its width on points
            # that were not doing anything with it.
            #
            # ``ProviderSlotWaitExpired`` is the signal that separates the
            # two, and it can only be raised while a point is waiting: the
            # dispatch raises it inside the queue loop, which is reached
            # only before a provider is chosen, and the loop is left behind
            # the moment one is. Nothing that is running can raise it. So
            # re-queueing on it costs at most the wait that already
            # happened, and it can never interrupt a working point — which
            # is exactly the property an ``asyncio.wait_for`` around the
            # whole VP could not have.
            #
            # The two ``finally`` arms do the hand-back; the ``except`` arm
            # only decides what happens next, and re-queueing is a decision,
            # not a verdict: no result is written, no FAILED is recorded, and
            # the same ``vp`` goes round again. The point that cannot get a
            # slot is not a point that did the work badly.
            #
            # The flag, rather than a bare ``continue`` in the ``except``
            # arm, is load-bearing. The hand-back lives in the ``finally``
            # arms, and a ``finally`` runs *after* the ``except`` body: a
            # yield point written inside the ``except`` arm would therefore
            # resume while this point still holds the group gate, so the
            # waiter it yielded to would bounce off a gate that was about to
            # open, and the yield would achieve the opposite of what it is
            # there for. Deciding here and yielding after the block means
            # both gates are already back before anything else runs.
            while True:
                requeue = False
                await group_gate.acquire()
                try:
                    await plan_gate.acquire()
                    try:
                        return await self._run_single_vp_async(vp)
                    finally:
                        plan_gate.release()
                except ProviderSlotWaitExpired:
                    requeue = True
                finally:
                    group_gate.release()

                # Back of the queue, not straight back to the front.
                # ``acquire`` hands the slot straight back when the gate has
                # room, and the arm above returns into it without a yield
                # point -- so a point that re-queued without this would take
                # its own gate again immediately and starve whichever point
                # was already queued behind it, repeating that for as long as
                # it kept missing a slot. Yielding once puts this point
                # behind every waiter that a release has already woken, which
                # is what re-queued means. The alternative -- a fairness
                # counter on the gate -- would change the gate for every
                # caller, including the ones that never re-queue.
                await asyncio.sleep(0)

        started_at = datetime.now()
        try:
            results = await asyncio.gather(
                *[_run_with_semaphore(vp) for vp in vps],
                return_exceptions=True,
            )
        except Exception as e:  # noqa: BLE001
            # ``gather(..., return_exceptions=True)`` shouldn't
            # raise, but a defensive outer try keeps the
            # group_completed event honest even if it does.
            self.persistence.write_verification_point_log(
                "__group__",
                "group_exception",
                {"method": method, "error": str(e)},
            )
            results = []

        finished_at = datetime.now()
        duration_sec = (finished_at - started_at).total_seconds()

        # Collapse exceptions into FAILED entries so the result
        # list always has one entry per input VP — downstream
        # code (the report generator, the orchestrator's
        # _extract_failed_ids) iterates with the assumption that
        # the length matches the plan's VP count.
        normalised: List[Dict[str, Any]] = []
        status_counts: Dict[str, int] = {}
        for index, result in enumerate(results):
            if isinstance(result, Exception):
                vp_id = vps[index].get("id", "unknown") if index < len(vps) else "unknown"
                exc_msg = str(result)
                result = {
                    "id": vp_id,
                    "status": "FAILED",
                    "actual_result": f"group execution raised {type(result).__name__}: {exc_msg}",
                    "reasons": [f"group execution raised {type(result).__name__}: {exc_msg}"],
                    "evidence": exc_msg,
                }
            normalised.append(result)
            status = result.get("status", "UNKNOWN")
            status_counts[status] = status_counts.get(status, 0) + 1

        self.persistence.write_verification_point_log(
            "__group__",
            "group_completed",
            {
                "method": method,
                "count": len(vps),
                "status_counts": status_counts,
                "duration_sec": duration_sec,
            },
        )

        # New-schema group_completed entry: carries ``wall_seconds``
        # in ``data`` so the JSONL parser and the bridge UI can
        # render the per-group wall-clock without re-deriving it
        # from log mtime. Same OSError-swallow contract as
        # group_started above.
        try:
            self._emit_group_log(
                "group_completed",
                method,
                vps,
                datetime.now(),
                data={"wall_seconds": duration_sec},
            )
        except OSError:
            pass

        return normalised

    def _execute_verification_point(self, vp: dict) -> dict:
        """Synchronous entry point — delegates to the async executor.

        Kept as the legacy entry point so existing call-sites (the
        in-test ``verification_agent._execute_verification_point(vp)``
        invocations, ad-hoc scripts) keep working unchanged.

        ``asyncio.run`` cannot be called from inside a running event
        loop (raises ``RuntimeError: asyncio.run() cannot be called
        from a running event loop``). When this method is invoked
        inside an async test (under ``pytest-asyncio``) or any
        async-context, we fall back to ``nest_asyncio`` if available,
        otherwise to the slow-but-safe path of running a fresh loop
        in a separate thread. The original sync callers (scripts,
        ``execute_verification_plan``'s sync wrapper) hit the
        ``asyncio.run`` branch unchanged.
        """
        try:
            asyncio.get_running_loop()
        except RuntimeError:
            # No running loop: original sync path is correct.
            return asyncio.run(self._run_single_vp_async(vp))

        # We are inside a running loop (async test or async caller).
        # Use nest_asyncio if it's installed; otherwise fail loud
        # with a clear message rather than silently re-entering
        # asyncio.run().
        try:
            import nest_asyncio  # type: ignore
            nest_asyncio.apply()
            return asyncio.run(self._run_single_vp_async(vp))
        except ImportError:
            raise RuntimeError(
                "_execute_verification_point was called from inside a "
                "running event loop, but nest_asyncio is not installed. "
                "Either install nest_asyncio (`pip install nest_asyncio`) "
                "or call ``await agent._run_single_vp_async(vp)`` "
                "directly from async code."
            )

    def _attach_evidence_command(self, vp: dict, verdict: dict) -> dict:
        """Run the VP's optional ``evidence_command`` and attach the result.

        2026-09-18: the sanctioned residue of the retired VP
        ``test_command`` — the minority case where an existing test *is*
        the only evidence for an assertion. The **framework** runs it (no
        sub-agent, no LLM), so its result cannot be reported dishonestly.

        It does **not** influence the verdict. The old design let a
        command's exit code override the reviewer's conclusion — and
        because the reviewer both produced and interpreted that number,
        the same artifact could flip verdict between rounds. Evidence is
        evidence.

        Never raises: a timeout or missing binary is attached as a note.
        """
        command = str(vp.get("evidence_command") or "").strip()
        if not command:
            return verdict
        vp_id = str(vp.get("id", "unknown"))
        try:
            from verification_evidence import attach_evidence_command
            return attach_evidence_command(verdict, vp, self.project_dir)
        except Exception:  # pragma: no cover - attach never raises
            logger.exception(
                "[evidence_command] attach failed for %s", vp_id,
            )
            return verdict

    def _effective_declarations(self) -> Dict[str, Any]:
        """The declarations as this round actually runs them.

        Identical to the plan's declarations except where the preflight had
        to relocate a service off a port a foreign process was holding —
        then the entry carries the port the service really listens on.
        Everything downstream (placeholder resolution, the VP prompt's
        service block) reads through here, so there is exactly one place
        that knows where a service actually lives.
        """
        runtime_map = self._service_runtime_map
        if runtime_map is None and not self._service_bindings:
            return self._service_declarations
        try:
            from service_manager import render_declaration
        except Exception:  # pragma: no cover - defensive
            return self._service_declarations

        effective: Dict[str, Any] = {}
        for name, decl in self._service_declarations.items():
            runtime = None
            if runtime_map is not None:
                runtime = (runtime_map.runtimes or {}).get(name)
            if _runtime_is_unusable(runtime):
                # 2026-10-25 (repair-r1-29): this service has **no
                # address**.  The port its runtime names is the
                # declared one, and the declared one belongs to
                # somebody else — so it is not a fallback: falling
                # back to it would aim the round's VPs at the
                # stranger.  The entry is left out of the table, and
                # the VPs that need this service are blocked by name
                # (see :meth:`_unusable_services`).
                continue
            # The **binding** first: it is the instance the round's
            # ensure produced, and it is what the VPs are dispatched
            # to.  The runtime map is only consulted for a service
            # that was never bound (a legacy path, or a test that
            # installs a map directly) — a map that is rewritten
            # afterwards must not be able to move a bound service.
            port = self._bound_service_port(name)
            if port is None and _runtime_is_usable(runtime):
                port = getattr(runtime, "port", None)
            if port and int(port) != decl.port:
                effective[name] = render_declaration(decl, int(port))
            else:
                effective[name] = decl
        return effective

    def _unusable_services(self) -> Dict[str, Dict[str, Any]]:
        """The services the round could not place.

        ``{name: {"port": int, "reason": str}}`` — the name is
        lower-cased, the port is the **declared** one (the port the
        stranger holds), and the reason is the runtime's own sentence.

        A runtime that is explicitly unusable names no address: there is
        nowhere to send a VP that needs it, and the VPs that name it
        are blocked — by name, because the placeholder that named it
        never resolved and there is no port left to match on.
        """
        runtime_map = self._service_runtime_map
        if runtime_map is None:
            return {}
        out: Dict[str, Dict[str, Any]] = {}
        runtimes = getattr(runtime_map, "runtimes", None) or {}
        for name, runtime in runtimes.items():
            if not _runtime_is_unusable(runtime):
                continue
            declared = getattr(runtime, "declared_port", None)
            port = getattr(runtime, "port", None)
            out[str(name).lower()] = {
                "port": int(declared or port or 0),
                "reason": str(
                    getattr(runtime, "failure_reason", "")
                    or getattr(runtime, "detail", "")
                    or "no detail"
                ),
            }
        return out

    # ------------------------------------------------------------------
    # The round's service binding (2026-10-25, repair-r1-22)
    # ------------------------------------------------------------------
    #
    # The address a VP is dispatched to is decided **once**, by the
    # ``ensure`` that produced the instance, and it is carried by that
    # instance's runtime object.  Everything below exists so that no
    # later step can quietly re-derive the address from the runtime
    # map — the map is a record of what happened, not an instruction
    # about where to send a request.

    def _bind_service_runtime(
        self, name: str, runtime: Any,
    ) -> Optional[_BoundService]:
        """Bind *name* to the instance *runtime* describes.

        Only a runtime that is **ready** and carries a port can be
        bound: an address nobody listens on is not a service, and
        binding one would send the round's VPs to a dead port.

        Returns the binding, or ``None`` when the runtime was refused
        (a previous binding — if any — is left alone; the caller that
        knows the service is gone releases it explicitly).
        """
        if runtime is None:
            return None
        if _runtime_is_unusable(runtime):
            # 2026-10-25 (repair-r1-29): a runtime that says "this
            # names no address" is never bound — the port it carries is
            # the declared one, and the declared one is somebody else's.
            return None
        if not getattr(runtime, "ready", False):
            return None
        port = getattr(runtime, "port", None)
        if not port:
            return None
        key = str(name).lower()
        pid = getattr(runtime, "pid", None)
        binding = _BoundService(
            name=key,
            port=int(port),
            pid=int(pid) if pid else None,
            health_url=self._bound_health_url(key, int(port)),
            boot_id=self._runtime_boot_id(runtime),
            runtime_id=f"{key}:{int(port)}:{pid}",
            runtime=runtime,
        )
        self._service_bindings[key] = binding
        return binding

    @staticmethod
    def _runtime_boot_id(runtime: Any) -> str:
        """The **boot identity** of a runtime: pid + process start epoch.

        A pid alone cannot tell two runs of the same pid apart, and
        "the service was restarted" is exactly the question a log reader
        has to be able to answer.
        """
        pid = getattr(runtime, "pid", None)
        start_epoch = getattr(runtime, "start_epoch", None)
        if pid and start_epoch:
            return f"{int(pid)}@{int(start_epoch)}"
        if pid:
            return str(int(pid))
        return ""

    def _release_service_binding(self, name: str) -> None:
        """Unbind *name*: the round has no usable instance of it.

        A released service falls back to its declared address, which
        the blocked-port gate turns into a BLOCKED verdict — which is
        the truth: the round has no service to talk to.
        """
        self._service_bindings.pop(str(name).lower(), None)

    def _bound_service_port(self, name: str) -> Optional[int]:
        """The port the bound instance of *name* listens on."""
        binding = self._service_bindings.get(str(name).lower())
        if binding is None:
            return None
        return binding.port

    def _bound_health_url(self, name: str, port: int) -> str:
        """The health URL of the bound instance (the declaration, moved
        to the bound port)."""
        decl = self._service_declarations.get(str(name).lower())
        if decl is None:
            return f"http://127.0.0.1:{int(port)}"
        try:
            from service_manager import render_declaration

            return render_declaration(decl, int(port)).health_url
        except Exception:  # pragma: no cover - defensive
            return f"http://127.0.0.1:{int(port)}"

    def _service_for_vp(self, vp: dict, url: str) -> Optional[str]:
        """Which bound service does this VP's request talk to?

        Two ways a VP names a service, and both are honoured:

          * ``uses_services`` — the plan's explicit list of service
            names;
          * a **port literal** in the request URL that belongs to a
            declared service.
        """
        uses = vp.get("uses_services")
        if isinstance(uses, list):
            for name in uses:
                key = str(name).lower()
                if key in self._service_bindings:
                    return key
        port = _url_port(url)
        if port is None:
            return None
        for key, binding in self._service_bindings.items():
            if binding.port == port:
                return key
        for key, decl in self._service_declarations.items():
            if getattr(decl, "port", None) == port:
                return key
        return None

    def _bind_vp_service_address(self, vp: dict) -> dict:
        """Point this VP's request at the instance the round bound.

        The URL a VP carries was resolved when the plan was resolved —
        against whatever the declarations said *then*.  The bound
        instance is the one the round's ``ensure`` produced, and it is
        the one the VP must talk to: a rewritten runtime map must not
        be able to move the request to an address the round never
        verified.

        Returns the VP — a copy when the URL had to be retargeted, the
        same dict when it was already pointing at the bound instance.
        """
        if not self._service_bindings:
            return vp
        request = vp.get("request")
        if not isinstance(request, dict):
            return vp
        url = request.get("url")
        if not isinstance(url, str) or not url.strip():
            return vp
        vp_id = str(vp.get("id", "unknown"))

        name = self._service_for_vp(vp, url)
        if name is None:
            return vp
        binding = self._service_bindings.get(name)
        if binding is None:
            return vp

        bound_url = _retarget_url_port(url, binding.port)
        if bound_url is not None and bound_url != url:
            new_request = dict(request)
            new_request["url"] = bound_url
            new_vp = dict(vp)
            new_vp["request"] = new_request
            self._log_service_dispatch_bound(
                vp_id, binding, request_url=bound_url, retargeted_from=url,
            )
            return new_vp

        self._log_service_dispatch_bound(vp_id, binding, request_url=url)
        return vp

    def _log_service_dispatch_bound(
        self, vp_id: str, binding: _BoundService, **extra: Any,
    ) -> None:
        """Say which instance this VP was dispatched to.

        The 2026-10-24 round could not answer "which service did this
        VP talk to" from its log — the address was there, but nothing
        said which instance it belonged to.  The binding says it, and
        says it per VP.
        """
        data = {
            "plan_id": self.plan_dir.name,
            "vp_id": vp_id,
        }
        data.update(binding.to_dict())
        data.update(extra)
        self._safe_log_freshness_event(vp_id, "service_dispatch_bound", data)

    # ------------------------------------------------------------------
    # The address every VP's evidence records (2026-10-25, repair-r1-31)
    # ------------------------------------------------------------------

    def _address_records(self) -> Dict[str, Dict[str, Any]]:
        """The address records of the round, keyed by vp id.

        ``getattr`` for the same reason as :meth:`_serving_snapshots`:
        an orchestrator built without ``__init__`` has recorded no
        address yet, and "no address recorded" means "no address facts"
        — not an ``AttributeError``.  The attribute is created on first
        use so the writers and the readers always share one dict.
        """
        records = getattr(self, "_vp_address_records", None)
        if records is None:
            records = {}
            self._vp_address_records = records
        return records

    def _record_vp_address(self, vp_id: str, vp: dict) -> Dict[str, Any]:
        """Remember where this VP's request went (or was going to go).

        The record is written **twice** per api_test VP on purpose:
        once when the VP is about to be dispatched (the address the
        plan asked for) and once after the request was bound (the
        address it really went to).  The second write wins, because it
        is the one the transport saw.

        The service is looked up the way the dispatch looks it up —
        by ``uses_services`` first, then by the port the URL names —
        so the address and the binding can never disagree about which
        service they are talking about.
        """
        request = vp.get("request") if isinstance(vp, dict) else None
        request = request if isinstance(request, dict) else {}
        url = str(request.get("url") or "")
        resolved_port = _url_port(url) if url else None

        name = self._service_for_vp(vp, url) if url else None
        binding = self._service_bindings.get(name) if name else None
        declaration = self._service_declarations.get(name) if name else None

        ensure_port: Optional[int] = None
        pid: Optional[int] = None
        boot_id = ""
        if binding is not None:
            ensure_port = int(binding.port)
            pid = binding.pid
            boot_id = str(binding.boot_id or "")
        elif declaration is not None:
            # The service was never bound (it could not be placed, or
            # the round released it).  The **declared** port is still
            # worth recording: it is the address the plan expected.
            try:
                ensure_port = int(declaration.port)
            except (TypeError, ValueError):
                ensure_port = None

        record = {
            "requested_url": url,
            "resolved_port": resolved_port,
            "ensure_port": ensure_port,
            "pid": pid,
            "boot_id": boot_id,
            "service": str(name or ""),
        }
        self._address_records()[str(vp_id)] = record
        return record

    def _attempt_counts(self) -> Dict[str, int]:
        """How many times each VP was asked this round.

        ``getattr`` for the same reason as :meth:`_address_records`:
        an orchestrator built without ``__init__`` has asked nobody
        anything, and "no attempt" is a fact — not an
        ``AttributeError``.
        """
        counts = getattr(self, "_vp_attempts", None)
        if counts is None:
            counts = {}
            self._vp_attempts = counts
        return counts

    def _note_vp_attempt(self, vp_id: str) -> int:
        """Count this VP's request attempt in this round.

        ``1`` means the request was sent once.  ``0`` — the value a
        VP that was blocked before dispatch keeps — means **no request
        was ever made**, which is a different fact from "the request
        failed".
        """
        key = str(vp_id)
        counts = self._attempt_counts()
        attempt = int(counts.get(key, 0)) + 1
        counts[key] = attempt
        return attempt

    def _answering_boot_id(self, port: Optional[int]) -> str:
        """The boot id of the instance that answered on *port*.

        The round does not ask the service a **new** question for a
        bookkeeping field: the answer is the instance block the round
        has already read for that address — the one its own pre-dispatch
        identity check fetches from ``/health/data``, moments before
        the request goes out.  A service's request pattern must not
        change because a report wants one more field.

        Empty when the round has not identified the instance at that
        address: "not obtainable" is a real answer, and it is not the
        same as "the answering instance is the one the round started".
        """
        if not port:
            return ""
        instance = self._observed_instances.get(int(port)) or {}
        return str(instance.get("boot_id") or "")

    def _address_evidence_block(
        self, vp_id: str, evidence: Dict[str, Any],
    ) -> Dict[str, Any]:
        """The address facts one VP's evidence carries.

        ``error_kind`` and ``errno`` are read **out of** the evidence
        the verdict already produced — the classification layer owns
        those two, and this layer only makes sure they are present
        under a name every reader can match on.
        """
        record = self._address_records().get(str(vp_id)) or {}
        requested_url = str(record.get("requested_url") or "")
        resolved_port = record.get("resolved_port")
        if resolved_port is None and requested_url:
            resolved_port = _url_port(requested_url)

        errno_value = evidence.get("errno")
        if errno_value is None:
            error_text = str(evidence.get("error") or "")
            if error_text:
                errno_value = _errno_from_error(error_text)

        answering = record.get("answering_boot_id")
        serving = (
            getattr(self, "_vp_serving_snapshots", None) or {}
        ).get(str(vp_id)) or {}
        values: Dict[str, Any] = {
            "requested_url": requested_url,
            "resolved_port": resolved_port,
            "ensure_port": record.get("ensure_port"),
            "pid": record.get("pid"),
            "boot_id": str(record.get("boot_id") or evidence.get("boot_id") or ""),
            "attempt_no": int(self._attempt_counts().get(str(vp_id), 0)),
            "error_kind": evidence.get("error_kind"),
            "errno": errno_value,
            "request_id": getattr(self, "_round_request_id", "") or "",
            # ``None`` when no response came back: there was no
            # answering instance to name.  That is a fact, not a gap.
            "answering_boot_id": str(answering) if answering else None,
            # The instance on **both** sides of this dispatch.  ``None``
            # means the service did not identify itself — not "there was
            # nothing there".
            SERVING_BEFORE_FIELD: serving.get(SERVING_BEFORE_FIELD),
            SERVING_AFTER_FIELD: serving.get(SERVING_AFTER_FIELD),
        }
        # The contract's field list, in the contract's order: a reader
        # that knows the list finds every field where it expects it,
        # and a field that is absent never reads as "nobody looked".
        return {field: values.get(field) for field in ADDRESS_EVIDENCE_FIELDS}

    def _enrich_evidence_with_address(
        self, vp_id: str, evidence: Any, vp: Optional[dict] = None,
    ) -> str:
        """One VP's recorded evidence, with the address attached.

        The evidence stays a **string** — the legacy Phase 3 judgment
        prompt slices it — but it now carries the address facts as a
        serialized fragment.  Evidence that was not JSON becomes
        ``{"raw_evidence": ...}`` plus the block, so the shape is the
        same for every VP of the round.
        """
        parsed: Dict[str, Any]
        if isinstance(evidence, str):
            text = evidence
            try:
                loaded = json.loads(text) if text.strip() else {}
            except (json.JSONDecodeError, TypeError, ValueError):
                loaded = None
            parsed = loaded if isinstance(loaded, dict) else {"raw_evidence": text}
        elif isinstance(evidence, dict):
            parsed = dict(evidence)
        else:
            parsed = {}

        # A VP that never dispatched has no record of its own; the
        # plan's request is still the address it was *going to* use,
        # and saying so is what makes "never sent" readable.
        if not parsed.get("requested_url") and isinstance(vp, dict):
            request = vp.get("request")
            if isinstance(request, dict):
                planned_url = str(request.get("url") or "")
                if planned_url:
                    record = self._address_records().setdefault(
                        str(vp_id), {},
                    )
                    if not record.get("requested_url"):
                        record["requested_url"] = planned_url
                        if record.get("resolved_port") is None:
                            record["resolved_port"] = _url_port(planned_url)

        parsed.update(self._address_evidence_block(vp_id, parsed))
        try:
            return json.dumps(parsed, ensure_ascii=False)
        except (TypeError, ValueError):  # pragma: no cover - defensive
            return str(evidence)

    # ------------------------------------------------------------------
    # The instance behind the address (2026-10-26)
    # ------------------------------------------------------------------
    #
    # The production round aimed at an address and was refused, while a
    # later point of the **same** round was served on that very
    # address.  The only explanation the framework had was "the port
    # was taken over by another instance", and it could not say so —
    # because it had never asked **who** was serving the address.
    #
    # These four methods are that question, asked on both sides of
    # every dispatch.  The answer is written into the VP's evidence, so
    # a reader can place the answer they are looking at.

    def _serving_snapshots(self) -> Dict[str, Dict[str, Any]]:
        """The snapshots the round has taken, keyed by vp id.

        ``getattr`` for the same reason as elsewhere in this module: an
        orchestrator built without ``__init__`` has taken no snapshots
        yet, and "no snapshots" means "nothing to compare".
        """
        snapshots = getattr(self, "_vp_serving_snapshots", None)
        if snapshots is None:
            snapshots = {}
            self._vp_serving_snapshots = snapshots
        return snapshots

    def _handover_conflicts(self) -> List[Dict[str, Any]]:
        """The handovers the round has seen, one per dispatch.

        ``getattr`` for the same reason as :meth:`_serving_snapshots`.
        """
        conflicts = getattr(self, "_instance_handover_conflicts", None)
        if conflicts is None:
            conflicts = []
            self._instance_handover_conflicts = conflicts
        return conflicts

    def _serving_port_for_vp(
        self, vp: dict, vp_id: str,
    ) -> Optional[int]:
        """The port whose instance this VP's snapshot is about.

        The same three sources the address record uses, in the same
        order: what the request really went to, what the plan's URL
        names, and what the round bound for the service the VP uses.
        """
        record = self._address_records().get(str(vp_id)) or {}
        resolved = record.get("resolved_port")
        if resolved:
            try:
                return int(resolved)
            except (TypeError, ValueError):
                pass

        request = vp.get("request") if isinstance(vp, dict) else None
        request = request if isinstance(request, dict) else {}
        url = str(request.get("url") or "")
        port = _url_port(url) if url else None
        if port:
            return int(port)

        name = self._service_for_vp(vp, url) if url else None
        if name is None:
            uses = vp.get("uses_services") if isinstance(vp, dict) else None
            if isinstance(uses, list):
                for candidate in uses:
                    key = str(candidate).lower()
                    if key in self._service_bindings or key in self._service_declarations:
                        name = key
                        break
        if name:
            binding = self._service_bindings.get(name)
            if binding is not None:
                try:
                    return int(binding.port)
                except (TypeError, ValueError):
                    return None
            declaration = self._service_declarations.get(name)
            if declaration is not None:
                try:
                    return int(declaration.port)
                except (TypeError, ValueError):
                    return None
        return None

    def _capture_serving_snapshot(
        self, vp: dict, vp_id: str,
    ) -> Optional[Dict[str, Any]]:
        """Ask the address who is serving it, right now.

        The question is asked over the same road the request travels
        (``/health/data`` on the port the VP is about to use), and the
        answer is the service's **own** statement about itself.

        A fresh read is what makes this worth anything: the round's
        cached observation of a port is a statement about the past, and
        a handover that happened **during** the dispatch is invisible
        to it.  The snapshot is therefore taken on both sides of the
        request, not once at the start of the round.

        Only a service the round has already seen identify itself is
        asked again.  A service that publishes no ``instance`` block has
        no instance to have changed hands, so it is not asked a second
        question and it is never gated — the same rule the round's own
        data-plane fingerprint follows.
        """
        port = self._serving_port_for_vp(vp, vp_id)
        if not port:
            return None
        if int(port) not in (getattr(self, "_observed_instances", None) or {}):
            # The round has never seen this address identify itself, so
            # there is nothing to compare and nothing to gate.
            return None
        snapshot = _serving_snapshot(_health_data_instance(int(port)))
        if getattr(self, "_round_serving_port", None) is None:
            # The round's own "before": the first instance that served
            # one of its addresses.  The round-level handover record is
            # built from this one and a fresh read at the round's end.
            self._round_serving_port = int(port)
            self._round_serving_snapshot = snapshot
        return snapshot

    def _apply_serving_handover(
        self,
        vp_id: str,
        before: Optional[Dict[str, Any]],
        after: Optional[Dict[str, Any]],
        verdict: Any,
    ) -> Any:
        """Say whose instance answered — and refuse to judge a handover.

        The two snapshots go into the evidence under their contract
        names, whatever the verdict says.

        When the address changed hands, the round's own evidence
        contradicts the verdict: the answer came from an instance the
        round cannot place (or the instance could not be placed at
        all).  So the handover is recorded as a **contradiction** — the
        same shape as the "refused here but served there" one — and the
        round's own reconciliation marks the point ``invalid_env`` and
        gives it the **one** second look every other contradicted point
        gets.  What the second look says is what lands.

        The verdict's own status is not touched here.  ``invalid_env``
        is the round's word for "this is not about the product", and it
        is written on the round's **results** — after the executor has
        collected the verdicts, which only accept the statuses they
        accept.
        """
        key = str(vp_id)
        self._serving_snapshots()[key] = {
            SERVING_BEFORE_FIELD: before,
            SERVING_AFTER_FIELD: after,
        }
        if not isinstance(verdict, dict):
            return verdict

        # The verdict itself is **not** rewritten: the dispatcher's
        # verdict is what the downstream handed over, and the round's own
        # evidence contract is where the address facts live (see
        # ``_address_evidence_block``).  The two snapshots travel with
        # the address block, which every VP's recorded evidence carries.
        evidence = verdict.get("evidence")
        evidence = dict(evidence) if isinstance(evidence, dict) else {}

        if not _serving_handover(before, after):
            return verdict

        # The address the request went to — the record the dispatch
        # wrote, because the verdict's own evidence does not carry the
        # URL (that is the result layer's job).
        record = self._address_records().get(key) or {}
        url = str(
            evidence.get("requested_url") or record.get("requested_url") or ""
        )
        conflict = {
            "kind": "instance_handover",
            "url": url,
            "origin": _url_origin(url),
            "failed_vps": [key],
            "succeeded_vp": None,
            SERVING_BEFORE_FIELD: before,
            SERVING_AFTER_FIELD: after,
        }
        self._handover_conflicts().append(conflict)
        self._safe_log_freshness_event(
            key, "service_instance_handover",
            {
                "plan_id": self.plan_dir.name,
                "vp_id": key,
                SERVING_BEFORE_FIELD: before,
                SERVING_AFTER_FIELD: after,
            },
        )
        logger.warning(
            "[verification] the instance serving %s changed hands while %s "
            "was being verified (boot %s before, boot %s after); the answer "
            "is not a verdict about the product",
            conflict.get("url") or "the address", key,
            (before or {}).get("boot_id") or "?", (after or {}).get("boot_id") or "?",
        )
        return verdict

    def round_instance_handover(self) -> Dict[str, Any]:
        """The instance that served this round, and the one serving it now.

        ``before`` is the snapshot the round took when it first talked
        to its own address; ``after`` is a fresh read of that same
        address.  Both are ``None`` when the round never reached a
        service that identifies itself — "nobody said" is an answer,
        and it is not the same as "somebody else said".
        """
        before = getattr(self, "_round_serving_snapshot", None)
        after: Optional[Dict[str, Any]] = None
        port = getattr(self, "_round_serving_port", None)
        if port:
            after = _serving_snapshot(_health_data_instance(int(port)))
        return {
            "before": before,
            "after": after,
        }

    def _service_env_for_vps(self) -> Dict[str, str]:
        """``PDT_SVC_<NAME>_*`` for every ready service, for the VP prompt.

        The env vars are the belt to the placeholder braces: a VP (or a
        script it invokes) can read where a service actually listens even
        if the round had to relocate it.
        """
        runtime_map = self._service_runtime_map
        if runtime_map is None:
            return {}
        try:
            from service_manager import service_env
        except Exception:  # pragma: no cover - defensive
            return {}
        env: Dict[str, str] = {}
        for name, decl in self._effective_declarations().items():
            runtime = (runtime_map.runtimes or {}).get(name)
            if runtime is not None and runtime.ready:
                env.update(service_env(decl))
        return env

    def _apply_evidence_check(self, vp: dict, verdict: dict) -> dict:
        """Verify the artifact ``verification_evidence`` requires.

        ``code_review`` and ``ui_validation`` both rest on an LLM's
        conclusion. The anti-false-positive job the old cross-verify
        overlay did — refusing to accept a PASSED that nothing supports
       — is re-anchored here on the artifact the method was supposed to
        produce, instead of on a self-reported exit code.

        Never raises: an evidence-check failure downgrades the verdict
        (when it was PASSED) and records why; it never aborts the VP.

        **A mutated working tree defers the check** (2026-10-23).  The
        check reads the *live* tree, and several verification processes
        can share one worktree: a concurrent writer (a "变异负控"
        running in parallel) can rewrite a file between the moment a
        verdict was produced and the moment its citations are read — and
        the check then reads a tree that belongs to nobody.  The 2026-10-23
        production round hit exactly that: a ``code_review`` VP handed
        back PASSED, and 7.5 ms later the framework downgraded it
        because ``citations[8]`` pointed at a line the concurrent writer
        had already removed.  That downgrade is a *false* FAILED — the
        reviewer said nothing untrue, the tree simply moved under it.

        So when the round's baseline fingerprint says the tree moved, the
        check does not downgrade: the sub-agent's original verdict stands,
        the check is held for review in ``_deferred_evidence_checks``, and
        an auditable event records the deferral.
        """
        method = str(
            vp.get("verification_method") or vp.get("method") or ""
        ).strip()
        # 2026-11-06（VP-015 根因 · 层五）：方法过滤器以
        # ``verification_evidence.EVIDENCE_REQUIRED_METHODS`` 为准 ——
        # 那份常量已经含 ``e2e``，``verify_evidence`` 也已经有 ``e2e``
        # 分支，但调用方写死的是 ``("code_review", "ui_validation")``，
        # 于是浏览器腿的证据契约**从来没有被执行过**：一份没有
        # ``checkpoints.json`` 的 e2e PASSED 照样通过。
        # 这里不再手写第三份列表。
        try:
            from verification_evidence import EVIDENCE_REQUIRED_METHODS
        except Exception:  # pragma: no cover - defensive
            EVIDENCE_REQUIRED_METHODS = ("code_review", "ui_validation")
        if method not in tuple(EVIDENCE_REQUIRED_METHODS):
            return verdict

        vp_id = str(vp.get("id", "unknown"))

        # The tree moved under the check → do not downgrade on that basis.
        # This is *before* ``apply_to_verdict``: the check must not run at
        # all against a tree that is not the one the round produced its
        # citations against.
        if self._tree_mutated_since_baseline():
            self._defer_evidence_check(vp_id, vp, verdict, method)
            return verdict

        # 2026-11-19（VP-043 根因）：本轮之前写的产物**不是本轮的结论**。
        # 验证点的产物目录跨轮复用，框架读到的那个文件可能是上一次尝试
        # 留下的 —— 拿它跟当前的树逐条比对，比出来的是"树动了"，不是
        # "交付物坏了"。那一轮就是这样把一份 PASSED 记成了 FAILED，并
        # 归档成交付物缺陷。
        #
        # 所以产物早于本轮起点时，本轮就**没有拿到结论**：结论保留（没有
        # 结论可核对，就没有可改判的东西），依据记为 unavailable，事件
        # 留档。形状与上面的树突变守卫同构 —— 不新造状态、不加第二套
        # 机制。
        stale = self._stale_evidence_artifact(vp_id, method, vp)
        if stale is not None:
            self._safe_log_freshness_event(
                vp_id, "evidence_check_stale_artifact",
                {
                    "method": method,
                    "artifact": stale.get("artifact"),
                    "artifact_mtime": stale.get("mtime"),
                    "round_started_at": stale.get("round_started_at"),
                    "status": (verdict or {}).get("status"),
                },
            )
            return verdict

        try:
            from verification_evidence import apply_to_verdict
        except Exception as exc:  # pragma: no cover - defensive
            logger.warning(
                "[verification_evidence] unavailable (%s); skipping the "
                "evidence check for %s", exc, vp_id,
            )
            return verdict

        try:
            checked = apply_to_verdict(
                verdict, method, self.plan_dir, self.project_dir, vp_id,
                vp=vp,
            )
        except Exception:  # pragma: no cover - apply never raises
            logger.exception(
                "[verification_evidence] check crashed for %s", vp_id,
            )
            return verdict

        if checked is not None and checked is not verdict and (
            str(checked.get("status")) != str((verdict or {}).get("status"))
        ):
            self._safe_log_freshness_event(
                vp_id, "evidence_check_downgraded",
                {
                    "method": method,
                    "from": (verdict or {}).get("status"),
                    "to": checked.get("status"),
                    "issues": (checked.get("evidence") or {}).get(
                        "evidence_check", {}
                    ),
                },
            )
        # 2026-11-07（第 4 轮 · VP-028）：依据站得住 ≠ 答的是这道题。
        # 那一轮里子 agent 交回一份 PASSED，11 条理由讲的全是另一个验证点
        # 的文件 —— 依据解得开、产物在、状态是 PASSED，而**没有一道闸问过
        # 「这条裁决答的是不是这道题」**。这里补上那一闸：答错了题的通过
        # 只能改判，不能带着 PASSED 进最终报告。
        return self._apply_subject_check(
            vp, checked if checked is not None else verdict,
        )

    def _apply_subject_check(self, vp: dict, verdict: dict) -> dict:
        """Downgrade a verdict that answered a different question.

        2026-11-07（第 4 轮 · VP-028）：那一条 PASSED 的 11 条理由讲的
        全是 ``backend/routes/verification.py`` —— 另一个验证点（VP-038）
        的题目，而问题问的是 ``backend/verification_executor.py``。别的
        闸门都满意了：引用解得开、产物在、状态是 PASSED。于是它以「已验证
        的通过」进了最终报告。

        这一闸只做 **downgrade**：PASSED → FAILED，并追加一条点明双方
        路径的理由。FAILED / SKIPPED 一律不动，绝不把失败升成通过，也不
        新增任何修复语义 —— 判错了的验证点下一轮可以重新审查。

        Never raises: a subject-check failure leaves the verdict alone and
        records why; it never aborts the VP.
        """
        if not isinstance(verdict, dict) or not isinstance(vp, dict):
            return verdict
        vp_id = str(vp.get("id", "unknown"))
        try:
            from verification_evidence import (
                apply_subject_check_to_verdict,
                read_citation_files,
            )
        except Exception as exc:  # pragma: no cover - defensive
            logger.warning(
                "[verification_subject] unavailable (%s); skipping the "
                "subject check for %s", exc, vp_id,
            )
            return verdict

        try:
            cited = read_citation_files(self.plan_dir, vp_id)
        except Exception:  # pragma: no cover - defensive
            cited = []

        try:
            checked = apply_subject_check_to_verdict(
                verdict, vp, self.project_dir, cited,
            )
        except Exception:  # pragma: no cover - the check never raises
            logger.exception(
                "[verification_subject] subject check crashed for %s", vp_id,
            )
            return verdict

        if checked is not None and checked is not verdict and (
            str(checked.get("status")) != str((verdict or {}).get("status"))
        ):
            self._safe_log_freshness_event(
                vp_id, "subject_check_downgraded",
                {
                    "method": str(
                        vp.get("verification_method")
                        or vp.get("method")
                        or ""
                    ),
                    "from": (verdict or {}).get("status"),
                    "to": checked.get("status"),
                    "subject_check": (checked.get("evidence") or {}).get(
                        "subject_check", {},
                    ),
                },
            )
        return checked if checked is not None else verdict

    def _stale_evidence_artifact(
        self, vp_id: str, method: str, vp: Optional[dict] = None,
    ) -> Optional[Dict[str, Any]]:
        """The artifact this attempt would be judged on, when it is older
        than the attempt itself.

        The sibling of :meth:`_tree_mutated_since_baseline`, on the time
        axis instead of the content axis: both answer "can this check
        still be trusted?", and both answer "no" by refusing to judge
        rather than by producing a verdict nobody can reproduce
        (2026-11-19, VP-043).

        ``None`` — "there is nothing to say" — when the round's start
        cannot be determined (the caller keeps the behaviour it had
        before this rule existed), when the artifact is current, or when
        the probe itself fails.
        """
        round_started_at = getattr(self, "_round_started_at", None)
        if not round_started_at:
            return None
        try:
            from verification_evidence import stale_artifact_finding
        except Exception as exc:  # pragma: no cover - defensive
            logger.warning(
                "[verification_evidence] unavailable (%s); skipping the "
                "staleness probe for %s", exc, vp_id,
            )
            return None
        try:
            return stale_artifact_finding(
                method, self.plan_dir, vp_id, vp=vp,
                round_started_at=round_started_at,
            )
        except Exception:  # pragma: no cover - the probe never raises
            logger.exception(
                "[verification_evidence] staleness probe failed for %s",
                vp_id,
            )
            return None

    def _tree_mutated_since_baseline(self) -> bool:
        """Has the working tree moved away from the round's baseline?

        ``False`` — "cannot tell, so do not defer" — when there is no
        baseline (the project is not a git tree, or the round never
        recorded one), when the project directory is unknown, or when the
        probe itself fails.  A caller that cannot establish a baseline
        keeps the behaviour it had before the fingerprint existed: it
        does not start refusing to check work on the strength of a
        missing measurement.

        ``True`` means the tree moved: either HEAD changed or the status
        changed.  That is the signal the caller needs to hold the check
        until the concurrent writer is done.
        """
        baseline = getattr(self, "_round_tree_fingerprint", None)
        if not baseline:
            return False
        project_dir = getattr(self, "project_dir", None)
        if not project_dir:
            return False
        try:
            return bool(tree_mutated(project_dir, baseline))
        except Exception:  # pragma: no cover - the probe never raises
            logger.exception(
                "[verification_evidence] tree probe failed for %s",
                project_dir,
            )
            return False

    def _defer_evidence_check(
        self, vp_id: str, vp: dict, verdict: dict, method: str,
    ) -> None:
        """Hold one evidence check for review; keep every entry.

        The deferred check is *not* dropped and *not* de-duplicated: the
        same VP may enter the check more than once in a round, and each
        occurrence is a separate observation of the tree moving under a
        verdict.  Every one of them is kept.

        The append happens on the round's single event loop (the
        executor dispatches VPs through one loop), so no lock is needed —
        and a lock here would be a lie about where the concurrency is.
        """
        deferred = getattr(self, "_deferred_evidence_checks", None)
        if deferred is None:
            deferred = []
            self._deferred_evidence_checks = deferred
        deferred.append((vp_id, vp, verdict))
        self._safe_log_freshness_event(
            vp_id, "evidence_check_deferred_tree_mutated",
            {
                "method": method,
                "status": (verdict or {}).get("status"),
                "baseline": getattr(self, "_round_tree_fingerprint", None),
                "current": self._current_tree_fingerprint(),
            },
        )

    def _current_tree_fingerprint(self) -> Optional[str]:
        """The tree's fingerprint right now, for the audit trail.

        ``None`` when it cannot be read — an unreadable tree is not a
        claim about the tree.
        """
        project_dir = getattr(self, "project_dir", None)
        if not project_dir:
            return None
        try:
            return tree_fingerprint(project_dir)
        except Exception:  # pragma: no cover - the probe never raises
            logger.exception(
                "[verification_evidence] tree fingerprint failed for %s",
                project_dir,
            )
            return None

    def _quarantine_round_tree_mutation(self, executor: Any) -> Optional[Path]:
        """Undo a verifier's mutation of the tree it was supposed to read.

        The write guard (``verification_write_guard``) refuses an
        out-of-scope write and leaves the refusal on record under
        ``<plan>/vp_write_scope/refusals/round-<n>/<vp>.jsonl``.  A
        refusal is evidence, not a guarantee: the guard only knows the
        write paths it can recognise, and a sub-agent that slips past it
        leaves the tree it was supposed to only read changed.

        So the round settles the question at its end.  If the round has
        refusal evidence, whatever the tree is carrying is quarantined:
        the mutation is saved as a patch under the plan directory and the
        tree goes back to the commit it was on.  The patch is what makes
        that safe — the mutation is not thrown away, it is filed, where
        it can be looked at and replayed.

        Three outcomes, and each of them is a fact worth recording:

          * **no refusals** → nothing is touched.  The tree may be dirty
            because somebody else is working in it, and this method does
            not get to decide that somebody else's change is garbage.
          * **refusals, clean tree** → the guard did its job; there is
            nothing to save.  The event still goes out, because "the
            verifier tried to write and was stopped" is exactly what the
            operator has to know.
          * **refusals, dirty tree** → the mutation is saved as a patch
            and the tree is restored.

        Never raises.  A quarantine that cannot be completed is recorded
        with its reason in the event's ``error`` field and the round
        carries on: the round's own verdict must not be replaced by a
        failure of the clean-up.

        Position matters: this must run **before** the deferred evidence
        checks are flushed.  The flush re-runs those checks against the
        tree, and it can only answer about a tree that is back where it
        belongs.

        Args:
            executor: The executor that ran the round.  Consulted for the
                round number when the orchestrator does not know it.

        Returns:
            The path of the patch the mutation was saved as, or ``None``
            when there was nothing to save.
        """
        round_no = getattr(self, "_current_round", 0) or 0
        if not round_no:
            round_no = getattr(executor, "_round_no", 0) or 0

        plan_dir = getattr(self, "plan_dir", None)
        if not plan_dir:
            return None

        try:
            refusals = read_refusals(
                plan_dir, round_no,
                since=getattr(self, "_round_started_at", None),
            )
        except Exception:  # pragma: no cover - defensive
            logger.exception(
                "[verification_quarantine] could not read the round's refusals",
            )
            return None

        if not refusals:
            # No refusal evidence → the tree is not this method's business.
            return None

        vps = sorted({
            str(record.get("vp_id") or "").strip()
            for record in refusals
            if isinstance(record, dict) and str(record.get("vp_id") or "").strip()
        })

        patch_path: Optional[Path] = None
        restored: List[str] = []
        failed: List[str] = []
        clean = False
        error = ""
        try:
            result = quarantine_and_restore(
                getattr(self, "project_dir", None),
                plan_dir,
                f"round-{round_no}",
            )
            patch_path = result.patch_path
            restored = list(result.restored)
            failed = list(result.failed)
            clean = result.clean
            error = result.error
        except Exception as exc:  # pragma: no cover - defensive
            logger.exception(
                "[verification_quarantine] the round-end quarantine failed",
            )
            error = f"the quarantine could not be completed: {exc}"

        event: Dict[str, Any] = {
            "plan_id": Path(plan_dir).name,
            "round": round_no,
            "patch": str(patch_path) if patch_path else None,
            "restored": restored,
            "vps": vps,
            "clean": clean,
        }
        if failed:
            event["failed"] = failed
        if error:
            event["error"] = error

        try:
            self._safe_log_freshness_event(
                "__round__",
                "verifier_mutated_tree_quarantined",
                event,
            )
        except Exception:  # pragma: no cover - defensive
            # The tree is already back where it belongs; losing the event
            # is bad, but losing the round over it is worse.
            logger.exception(
                "[verification_quarantine] could not record the quarantine event",
            )

        return patch_path

    def _flush_deferred_evidence_checks(
        self, executor: Any,
    ) -> List[str]:
        """Re-run the evidence checks this round deferred, and write back.

        A deferred check is this round's debt: the check was held back
        because the working tree moved under it, and the round owes the
        operator an answer.  By the end of the round the concurrent
        writer is normally done, so the tree is back where the round
        found it — and the check can be re-run against *that* tree.

        Two outcomes, and they are not symmetric:

          * **tree restored** → the check runs again.  If it now says
            the basis does not hold, the verdict is downgraded and
            written back into the executor's verdict table (through
            the executor, so the index buckets follow the verdict).
          * **tree still different** → the check stays *inconclusive*.
            The sub-agent's original conclusion is kept: an unverified
            PASSED is a smaller lie than a FAILED nobody can
            reproduce.  The inconclusive state is recorded as an event
            so the operator knows a verdict is unverified.

        Never raises.  The flush runs in a ``finally`` next to
        ``executor.run`` — an exception here would replace the round's
        own exception and hide the real failure.

        Args:
            executor: The executor that ran the round — the holder of
                the verdict table the corrections are written back to.

        Returns:
            The ids that were downgraded and written back.
        """
        deferred = list(getattr(self, "_deferred_evidence_checks", None) or [])
        # The table is this round's debt and it is settled here: clear it
        # first, so a flush that dies half-way cannot bill the same
        # check twice (and a second flush is a no-op).
        self._deferred_evidence_checks = []
        if not deferred:
            return []

        # One reading for the whole flush: the tree either came back or
        # it did not.  Re-probing per VP would race against a writer
        # that is still running.
        tree_still_moved = self._tree_mutated_since_baseline()

        updates: Dict[str, Dict[str, Any]] = {}

        for vp_id, vp, verdict in deferred:
            method = str(
                (vp or {}).get("verification_method")
                or (vp or {}).get("method")
                or ""
            ).strip()
            try:
                if tree_still_moved:
                    self._log_inconclusive_evidence_check(
                        vp_id, method, verdict,
                    )
                    continue

                checked = self._recheck_deferred_evidence(
                    vp_id, method, verdict, vp,
                )
                if checked is None:
                    continue
                if str(checked.get("status")) == str(
                    (verdict or {}).get("status")
                ):
                    # The check ran and the basis holds: nothing changes,
                    # so nothing is written and nothing is logged.
                    continue
                if not (checked.get("evidence") or {}).get("subject_check"):
                    # The evidence check did it.  (When the *subject*
                    # check did it, it logged its own event — one
                    # downgrade, one event.)
                    self._safe_log_freshness_event(
                        vp_id, "evidence_check_downgraded",
                        {
                            "method": method,
                            "from": (verdict or {}).get("status"),
                            "to": checked.get("status"),
                            "issues": (checked.get("evidence") or {}).get(
                                "evidence_check", {},
                            ),
                            "phase": "round_end_flush",
                        },
                    )
                updates[vp_id] = checked
            except Exception:  # pragma: no cover - defensive
                logger.exception(
                    "[verification_evidence] deferred check failed for %s",
                    vp_id,
                )
                continue

        if not updates:
            return []
        if executor is None:
            return []
        try:
            applied = executor.apply_verdict_updates(updates)
        except Exception:  # pragma: no cover - defensive
            logger.exception(
                "[verification_evidence] writing back the downgraded "
                "verdicts failed",
            )
            return []
        logger.info(
            "[verification_evidence] round-end flush downgraded %s",
            ", ".join(str(vp_id) for vp_id in applied) if applied else "(nothing)",
        )
        return [str(vp_id) for vp_id in applied]

    def _give_round_execution_results_to_executor(self, executor: Any) -> None:
        """Hand the round's execution envelope to the executor's gate.

        2026-11-28（缺陷：门禁按过期结论延后）：轮次收口的门禁重算必须看到
        **本轮最终结论**。裁决表（``executor._verdicts``）是**跨轮**表 ——
        同一个 VP 在别的轮次留下的旧 ``BLOCKED`` 还躺在里面，而它不代表本轮。
        信封是本轮的账，**报告读的就是它**：收口重算与报告必须看同一份账，
        两份账本撕裂时以本轮最终结论为准。

        信封取自 :meth:`VerificationExecutor.round_execution_envelope` ——
        与 :meth:`_build_execution_results_from_executor`（报告的信封）
        **同一个来源**，只是这里只取「id + 状态」：门禁只需要知道「它过没
        过」。

        轮次隔离由信封自己带（``round``）：轮次已知时只收**本轮**的结论
        （与报告侧同一道筛）；轮次未知时不筛（不知道轮次不等于没有结论）。

        绝不抛异常：这一段跑在轮次收口的 ``finally`` 里，抛出去会替换掉
        这一轮真正的失败原因。
        """
        setter = getattr(executor, "set_round_execution_results", None)
        builder = getattr(executor, "round_execution_envelope", None)
        if setter is None or builder is None:  # pragma: no cover - defensive
            return
        try:
            envelope = builder()
        except Exception:  # noqa: BLE001 - 读不到账本不是致命的
            logger.exception(
                "[verification_executor] could not read the round's "
                "verdicts for the gate decision",
            )
            return
        if not isinstance(envelope, Mapping):
            # 不是执行器（替身 / 旧版本）：没有信封就没有本轮的账 ——
            # 门禁维持既有行为。
            return
        try:
            setter(envelope, round_no=envelope.get("round") or None)
        except Exception:  # noqa: BLE001 - 交账失败不是致命的
            logger.exception(
                "[verification_executor] handing the round's execution "
                "envelope to the gate failed",
            )

    def _close_round_gate_layers(self, executor: Any) -> List[str]:
        """Round close: re-decide the deferred gate layers, and run them.

        The gate is decided by Phase 1's **final** conclusion, so the
        decision belongs to the round's close — not to the moment the
        layer was short-circuited.  A blocker that turns green after
        the executor's own close (a verdict corrected later in the
        round, a re-checked evidence verdict) must still let the layer
        run **this round**: ``DEFERRED`` says "this layer has not run
        yet", and a layer that never runs is a gate that was never
        asked (2026-11-25, two production rounds whose green
        deliverable was reported as SKIPPED because the deferred gate
        quoted a stale ``BLOCKED`` reason).

        The dispatch itself is the executor's
        :meth:`VerificationExecutor.rerun_deferred_gate_layers` — one
        implementation of "deferred means not yet run", used by the
        round's close and by this one.

        Never raises: this runs next to ``executor.run`` in a
        ``finally``; an exception here would replace the round's own
        exception and hide the real failure.

        Args:
            executor: The executor that ran the round — the holder of
                the verdict table and of the deferred-layer list.

        Returns:
            The ids of the gate layers that were really dispatched.
        """
        if executor is None:
            return []
        rerun = getattr(executor, "rerun_deferred_gate_layers", None)
        if rerun is None:  # pragma: no cover - defensive
            return []
        try:
            asyncio.get_running_loop()
        except RuntimeError:
            return list(asyncio.run(rerun()))
        # A loop is already running (e.g. a pytest-asyncio test): the
        # same accommodation ``executor.run`` gets a few lines above.
        import nest_asyncio  # type: ignore

        nest_asyncio.apply()
        return list(asyncio.run(rerun()))

    def _close_round_gate_layers_late(
        self,
        executor: Any,
        plan_data: dict,
        execution_results: dict,
    ) -> dict:
        """轮次**尾巴**上的晚收口：环境受阻重跑之后再判一次门禁。

        2026-11-28（缺陷：门禁按过期结论延后 —— 顺序上的缝）：收口重算
        跑在 ``_rerun_environment_blocked_vps`` **之前**，而环境受阻重跑会
        把一个被环境 BLOCKED 的 Phase 1 验证点**翻成 PASSED**。于是收口
        重算看到的是**旧的** BLOCKED，被延后的全量门禁层仍然不被派发
        （2026-11-28 生产实测：VP-017 / VP-018 一次都没被派发，整轮
        SKIPPED，报告里那条 DEFERRED 还带着过期的理由）。

        晚收口把**最终**的那份执行信封交给门禁，再判一次：

        1. ``set_round_execution_results`` —— 把本轮**最终**结论交给执行器
           （门禁判定读的就是它；轮次取执行器本轮号，取不到就 ``None``）；
        2. ``_close_round_gate_layers`` —— 重新判定并派发被延后的层；
        3. 只有真的派发出去（列表非空）才重建信封，并把**派发层**的条目
           合并回最终字典 —— 其余条目原样保留（尤其不许覆盖环境受阻
           重跑刚翻绿的那些）。

        早先那次收口**保留**：常见路径仍然在执行器收口时就解决；这里是
        **补缝**，靠 ``rerun_deferred_gate_layers`` 的幂等保证不重复派发。

        绝不抛异常：这一段跑在轮次尾巴上 —— 异常只能记日志，替换掉轮次
        真正的结果比不收口更糟。
        """
        if executor is None or not isinstance(execution_results, dict):
            return execution_results
        setter = getattr(executor, "set_round_execution_results", None)
        if setter is None:  # pragma: no cover - defensive
            return execution_results
        round_no = self._executor_round_no(executor) or None
        try:
            setter(execution_results, round_no=round_no)
        except Exception:  # noqa: BLE001 - 交账失败不是致命的
            logger.exception(
                "[verification_executor] handing the round's final "
                "execution results to the gate failed",
            )
            return execution_results
        try:
            dispatched = self._close_round_gate_layers(executor)
        except Exception:  # noqa: BLE001 - 派发失败不是致命的
            logger.exception(
                "[verification_executor] late round-close gate dispatch "
                "failed",
            )
            return execution_results
        if not dispatched:
            return execution_results
        logger.info(
            "[verification_executor] the late round close dispatched %s",
            ", ".join(str(layer_id) for layer_id in dispatched),
        )
        try:
            rebuilt = self._build_execution_results_from_executor(
                plan_data, executor,
            )
        except Exception:  # noqa: BLE001 - 重建失败不是致命的
            logger.exception(
                "[verification_executor] rebuilding the execution results "
                "after the late round close failed",
            )
            return execution_results
        execution_results = self._merge_dispatched_gate_results(
            execution_results, rebuilt, dispatched,
        )
        try:
            execution_results = self._reconcile_round_evidence_conflicts(
                plan_data, execution_results,
            )
        except Exception:  # noqa: BLE001 - 核对失败不是致命的
            logger.exception(
                "[verification_executor] reconciling the round's evidence "
                "after the late round close failed",
            )
            return execution_results
        self._save_execution_results(execution_results)
        return execution_results

    @staticmethod
    def _merge_dispatched_gate_results(
        execution_results: dict,
        rebuilt: dict,
        dispatched: List[str],
    ) -> dict:
        """把**派发层**的条目合并进最终的执行结果。

        只动派发层（按 id 匹配）：其余条目**原样保留** —— 尤其不许覆盖
        环境受阻重跑刚翻绿的那些验证点（它们不在派发层里，而它们是这一轮
        唯一的绿）。合并在**原字典**上就地做，返回的还是同一个字典。
        """
        wanted = {str(layer_id) for layer_id in dispatched or []}
        if not wanted:
            return execution_results
        entries = execution_results.get("execution_results")
        if not isinstance(entries, list):
            return execution_results
        rebuilt_entries = (rebuilt or {}).get("execution_results") or []
        by_id: Dict[str, Dict[str, Any]] = {}
        for entry in rebuilt_entries:
            if not isinstance(entry, dict):
                continue
            vp_id = entry.get("id", entry.get("vp_id"))
            if vp_id is None:
                continue
            by_id[str(vp_id)] = entry
        if not (wanted & set(by_id)):
            return execution_results
        merged: List[Any] = []
        replaced = set()
        for entry in entries:
            if not isinstance(entry, dict):
                merged.append(entry)
                continue
            vp_id = entry.get("id", entry.get("vp_id"))
            key = str(vp_id) if vp_id is not None else None
            if key is not None and key in wanted and key in by_id:
                merged.append({**entry, **by_id[key]})
                replaced.add(key)
                continue
            merged.append(entry)
        for key in wanted:
            if key in by_id and key not in replaced:
                merged.append(by_id[key])
        execution_results["execution_results"] = merged

        # 2026-12-07（VP-049 事故）：合并派发层的真结论时**必须同步刷新
        # ``deferred_vp_ids``** —— 一个已经被真正派发并跑过的 VP 不再是 deferred。
        #
        # 那份名单是投影层在**派发之前**算出来的（信封的 ``executed_at`` 早于
        # 被派发的那条关卡起跑的时刻），而晚收口是在那之后才把真结论合并回来的。
        # 只动条目、不动名单，报告层就会照着这份陈旧名单（:func:`_deferred_gate_ids`
        # 的第 3 条判据）把一条真跑出来的 FAILED 改回 ``DEFERRED``，连带把它的
        # 需求偏离一起摘掉；``_derive_overall_status`` 于是算出 ``SKIPPED``，
        # 编排器判「本轮什么都没判」→ ``loop_stopped`` → 修复生成分支根本没走到。
        #
        # 判据是「它被派发了**并且**合并进来的条目带着一条真结论」—— 只是出现在
        # ``dispatched`` 里不够：一次崩溃的派发什么都没问出来，把这样的关卡报成
        # 跑过，和把真失败洗成延后一样贵。状态是 ``DEFERRED`` 的条目同样不算
        # 结论（那是「本轮没被问过」的记账，不是裁决）。
        stale = execution_results.get("deferred_vp_ids")
        if isinstance(stale, list) and stale:
            concluded = set()
            for entry in merged:
                if not isinstance(entry, dict):
                    continue
                vp_id = entry.get("id", entry.get("vp_id"))
                if vp_id is None:
                    continue
                key = str(vp_id)
                if key not in wanted:
                    continue
                status = str(entry.get("status") or "").strip().upper()
                if not status or status == "DEFERRED":
                    continue
                concluded.add(key)
            if concluded:
                execution_results["deferred_vp_ids"] = [
                    vid for vid in stale if str(vid) not in concluded
                ]
        return execution_results

    def _recheck_deferred_evidence(
        self, vp_id: str, method: str, verdict: dict,
        vp: Optional[dict] = None,
    ) -> Optional[dict]:
        """Re-run one deferred evidence check; ``None`` when it cannot run.

        A check that crashes is not a downgrade — it is a check that did
        not happen.  The original conclusion stands and the crash is
        logged; the round must not die over it.

        The deferred check carries the whole gate, not just half of it:
        the subject check (2026-11-07, VP-028) is part of it, so a
        deferred verdict that answered another question is downgraded
        here too — the round owes the operator an answer either way.

        ``vp`` travels with the deferred entry for the same reason: it is
        what tells an ``e2e`` ``command`` point apart from an ``e2e``
        ``browser`` one, and the two owe different artifacts.  A deferred
        check that lost the point would fall back to the browser
        contract and judge a deterministic PASSED FAILED for a file it
        was never going to write.

        The round's start travels with it too (2026-11-19, VP-043): the
        flush runs at the end of the round, and by then the artifact may
        be a *previous* attempt's — the same staleness rule that guards
        the in-round check has to guard the round-end one, or the flush
        would reintroduce the false FAILED the guard just prevented.
        """
        apply_fn = _resolve_apply_to_verdict()
        if apply_fn is None:  # pragma: no cover - defensive
            return None
        round_started_at = getattr(self, "_round_started_at", None)
        try:
            checked = apply_fn(
                verdict, method, self.plan_dir, self.project_dir, vp_id,
                vp=vp,
                round_started_at=round_started_at,
            )
        except TypeError as exc:
            if "round_started_at" not in str(exc):
                logger.exception(
                    "[verification_evidence] deferred check crashed for %s",
                    vp_id,
                )
                return None
            # A check that predates the parameter (a stub, or an older
            # build): run it the way it was always run.
            try:
                checked = apply_fn(
                    verdict, method, self.plan_dir, self.project_dir, vp_id,
                    vp=vp,
                )
            except Exception:
                logger.exception(
                    "[verification_evidence] deferred check crashed for %s",
                    vp_id,
                )
                return None
        except Exception:
            logger.exception(
                "[verification_evidence] deferred check crashed for %s",
                vp_id,
            )
            return None
        if checked is None:
            return None
        self._log_stale_evidence_check(vp_id, method, verdict, checked)
        if vp is None:
            return checked
        return self._apply_subject_check(vp, checked)

    def _log_stale_evidence_check(
        self, vp_id: str, method: str, verdict: dict, checked: dict,
    ) -> None:
        """Record a re-check that could not run because the artifact is old.

        The verdict is **not** touched: the sub-agent's conclusion is
        kept, and the operator gets an event saying the conclusion was
        never checked — the same shape as the inconclusive event the
        tree-mutation path leaves behind.
        """
        if not isinstance(checked, dict):
            return
        evidence = checked.get("evidence")
        record = evidence.get("evidence_check") if isinstance(
            evidence, dict,
        ) else None
        if not isinstance(record, dict):
            return
        if record.get("reason") != "stale_artifact":
            return
        self._safe_log_freshness_event(
            vp_id, "evidence_check_stale_artifact",
            {
                "method": method,
                "artifact": record.get("artifact"),
                "round_started_at": record.get("round_started_at"),
                "status": (verdict or {}).get("status"),
                "phase": "round_end_flush",
            },
        )

    def _log_inconclusive_evidence_check(
        self, vp_id: str, method: str, verdict: dict,
    ) -> None:
        """Record a check that stays inconclusive (the tree never came back).

        The verdict is **not** touched: the sub-agent's conclusion is
        kept, and the operator gets an event saying the conclusion was
        never checked.
        """
        self._safe_log_freshness_event(
            vp_id, "evidence_check_inconclusive",
            {
                "method": method,
                "status": (verdict or {}).get("status"),
                "baseline": getattr(self, "_round_tree_fingerprint", None),
                "current": self._current_tree_fingerprint(),
                "reason": (
                    "the working tree still differs from the round "
                    "baseline at round end — the evidence check could "
                    "not be re-run"
                ),
            },
        )

    def _run_api_test_vp(self, vp: dict) -> dict:
        """Grade an ``api_test`` VP without an LLM (2026-09-18).

        Runs on the executor's thread pool, so it stays synchronous —
        the round already has a plan-wide concurrency cap and the
        request is bounded by the VP's own ``request.timeout_seconds``.

        The verdict is a pure function of (request, response,
        assertions), which is what makes it reproducible across rounds;
        the raw response is written to
        ``plans/<id>/vp_artifacts/<vp_id>/api_response.json`` so an
        operator can check the verdict's basis afterwards.

        2026-10-24: two things changed around that purity, both of
        them about *where* the verdict comes from rather than what it
        says.

        * The service is checked **before** the request goes out, and
          started if it is down (see
          :meth:`_ensure_api_test_services`).  A request to a dead
          port answers nothing, so there is no verdict to compute.
        * A request that fails at the transport layer carries a
          machine-readable ``signal``, and the verdict is classified by
          that signal: the environment failed, not the deliverable.

        Never raises — :func:`verification_api_runner.run_api_verification`
        turns every failure mode into a FAILED verdict carrying its
        reason, and the guard below turns an unreachable service into a
        BLOCKED verdict.
        """
        from verification_api_runner import run_api_verification

        vp_id = str(vp.get("id", "unknown"))
        # 2026-10-26 (merge): main 的 api_test 前置门禁 + 本分支的绑定/记账，
        # 两边都要，顺序有讲究：
        #
        # 1) **先**问 main 的门禁（``_ensure_api_test_services``）：它可能直接
        #    判 BLOCKED —— 那时请求一次都没发出去，所以本分支的 attempt 计数
        #    必须是 0（「0 = 从没发过请求」这条不变量不能破）。
        # 2) **再**做本分支的绑定与记账：门禁放行之后请求确实会发出去，
        #    这时才记录地址（这个 VP 会被发到哪儿、绑定的是哪个实例）并把
        #    attempt 计数 +1。

        # The service has to be there before the question is asked.
        blocked_ports, detail = self._ensure_api_test_services(vp)
        if blocked_ports:
            self._safe_log_freshness_event(
                vp_id, "api_test_service_blocked",
                {"ports": blocked_ports, "detail": detail},
            )
            return self._build_api_test_blocked_verdict(
                vp_id, blocked_ports, detail,
            )

        # 2026-10-25 (repair-r1-22): the request is built from the
        # instance the round bound — the one its ensure produced.  The
        # URL the VP carries was resolved when the plan was resolved;
        # this is the last word on where it points.
        vp = self._bind_vp_service_address(vp)
        # 2026-10-25 (repair-r1-31): the address this request goes to
        # is recorded **before** it goes there — the transport's own
        # complaint ("Errno 61") says nothing about which port it was
        # aimed at, and the reader needs both.
        address = self._record_vp_address(vp_id, vp)
        self._note_vp_attempt(vp_id)
        try:
            result = run_api_verification(
                vp,
                artifact_dir=self.plan_dir / "vp_artifacts",
            )
        except Exception as exc:  # noqa: BLE001 - runner never raises
            logger.exception(
                "[api_runner] unexpected failure for %s", vp_id,
            )
            return {
                "status": "FAILED",
                "reasons": [
                    f"api_test runner crashed: {type(exc).__name__}: {exc}"
                ],
                "evidence": {"vp_id": vp_id},
            }

        # 2026-10-25 (repair-r1-31): a response came back, so the
        # instance that answered can be named.  Its boot id is what
        # separates "the round's own instance answered" from "somebody
        # else answered" — and it is the round's **own observation** of
        # that port (the block it read from ``/health/data`` while it
        # gated on the instance), not a new question to the service.
        if result.evidence.get("status_code") is not None:
            answering = self._answering_boot_id(address.get("resolved_port"))
            if answering:
                address["answering_boot_id"] = answering

        verdict = result.to_verdict_dict()
        # 2026-10-25 (repair-r1-26): a request that never reached the
        # service is not a verdict about the product.  The
        # classification layer runs **before** the verdict is recorded,
        # so what lands on disk is BLOCKED, not FAILED.
        verdict = self._classify_transport_failure(vp_id, verdict)

        # 2026-10-26 (merge): main 的分类在**之后**：它只往裁决上补两个键
        # （``failure_class`` / ``failure_class_source``），是就地改写；而本分支
        # 的分类会把 FAILED 换成一个**新的**裁决字典 —— 所以必须本分支先跑，
        # 否则 main 补的键会被新字典丢掉。
        self._classify_api_test_verdict(verdict, result)
        self._safe_log_freshness_event(
            vp_id, "api_test_executed",
            {
                "status": verdict["status"],
                "status_code": result.evidence.get("status_code"),
                "assertions_failed": result.evidence.get("assertions_failed"),
                "signal": result.evidence.get("signal"),
            },
        )
        return verdict

    def _classify_transport_failure(
        self, vp_id: str, verdict: dict,
    ) -> dict:
        """Turn "the service was not there" into BLOCKED.

        The api runner never raises: a request that could not be sent
        comes back as a FAILED verdict carrying the transport's own
        words in ``evidence["error"]``.  That is a statement about the
        **plumbing**, not about the product's behaviour, and the
        production round paid for the difference: twelve identical
        connection refusals were recorded as twelve contract
        violations.

        The rule is deliberately narrow:

          * the verdict must be FAILED (a PASSED is never touched);
          * the evidence must carry the transport's error and **no**
            ``status_code`` — a response came back iff the runner
            recorded one, and a response that came back means the
            assertions decided, which this layer does not re-judge;
          * the error must name a transport failure (a refused
            connection, a name that does not resolve, a socket that
            died).  A timeout is excluded on purpose: the service may
            be up and too slow, and that can be a real defect.

        A verdict that passes all of those is reclassified to BLOCKED
        with ``error_kind = service_unreachable``, and the round is
        marked environment blocked (see
        :meth:`_mark_round_environment_blocked`).
        """
        if not isinstance(verdict, dict):
            return verdict
        if str(verdict.get("status")) != "FAILED":
            return verdict
        evidence = verdict.get("evidence")
        if not isinstance(evidence, dict):
            return verdict
        error_text = str(evidence.get("error") or "")
        if not error_text:
            return verdict
        if "status_code" in evidence:
            # A response came back — the assertions decided, and the
            # verdict stands as it is.
            return verdict
        if not _is_transport_failure(error_text):
            return verdict

        request = evidence.get("request")
        if not isinstance(request, dict):
            request = {}
        url = str(request.get("url") or evidence.get("url") or "")
        errno_value = _errno_from_error(error_text)

        new_evidence = dict(evidence)
        new_evidence["error_kind"] = ENVIRONMENT_ERROR_KIND
        new_evidence["reason_code"] = SERVICE_UNREACHABLE
        new_evidence["url"] = url
        if errno_value is not None:
            new_evidence["errno"] = errno_value

        self._mark_round_environment_blocked(
            vp_id, url=url, errno=errno_value, error=error_text,
        )
        return {
            "status": "BLOCKED",
            "reasons": [blocked_reason(
                f"{SERVICE_UNREACHABLE} — the request never reached the "
                f"service ({url or 'no url'}: {error_text})"
            )],
            "actual_result": (
                f"{SERVICE_UNREACHABLE}: the request to {url or '(no url)'} "
                f"never reached the service — {error_text}. The environment, "
                f"not the product, is what failed; this verification point "
                f"is BLOCKED and the round is re-run rather than repaired."
            ),
            "evidence": new_evidence,
            "framework_checks": [],
        }

    def _mark_round_environment_blocked(
        self,
        vp_id: str,
        *,
        url: str = "",
        errno: Optional[int] = None,
        error: str = "",
    ) -> None:
        """Record that the environment — not the product — failed a VP.

        The record is what turns one blocked VP into a blocked **round**:
        the round's results are all rewritten to BLOCKED and the round
        writes its ``verification_round_blocked`` event, so the upper
        layer re-runs the round instead of repairing against verdicts
        that were measured against a broken environment.
        """
        self._environment_blocked = True
        self._environment_blocked_details.append({
            "vp_id": vp_id,
            "url": url,
            "errno": errno,
            "error": error,
        })

    def _environment_blocked_summary(self) -> str:
        """One sentence naming what the environment did to this round."""
        details = self._environment_blocked_details or []
        if not details:
            return (
                "the round could not reach the service the verification "
                "points were sent to"
            )
        parts = []
        for detail in details:
            url = detail.get("url") or "(no url)"
            errno_value = detail.get("errno")
            if errno_value is None:
                parts.append(f"{url}: {detail.get('error') or 'unreachable'}")
            else:
                parts.append(f"{url}: errno {errno_value}")
        return (
            f"the round could not reach the service "
            f"({len(details)} blocked verification point(s): "
            + "; ".join(parts)
            + ")"
        )

    def _write_environment_blocked_event(self) -> None:
        """Tell the round log that the environment took this round out.

        One event per round — not one per VP: the question a log reader
        has is "was this round about the product or about the
        plumbing", and the answer is a property of the round.
        """
        if self._environment_blocked_event_written:
            return
        self._environment_blocked_event_written = True
        self._safe_log_freshness_event(
            "__round__",
            ROUND_BLOCKED_EVENT,
            {
                "plan_id": self.plan_dir.name,
                "round": self._current_round,
                "status": ENVIRONMENT_BLOCKED,
                "error_kind": ENVIRONMENT_ERROR_KIND,
                "reason": self._environment_blocked_summary(),
                "blocked_vps": [
                    detail.get("vp_id")
                    for detail in self._environment_blocked_details
                ],
                "details": list(self._environment_blocked_details),
            },
        )

    def _mark_results_environment_blocked(
        self, results: List[Dict[str, Any]],
    ) -> List[Dict[str, Any]]:
        """Every result of an environment-blocked round is BLOCKED.

        The round measured itself against a service that was not
        serving.  Whatever the other verification points concluded, they
        concluded it against that environment — so none of it describes
        the product, and none of it may become a repair task.  The
        round is recorded as blocked and the upper layer re-runs it.

        The verdict each result really got is kept in the evidence
        (``original_status``): blocking a round must not erase what
        happened, it must say what happened *and* that it does not
        count.

        One status is left alone: ``SKIPPED``.  A ``manual_check`` VP
        was never going to be executed — a human has to look at it —
        and the environment is not why.  Rewriting it to BLOCKED would
        throw away the one thing the status says.
        """
        summary = self._environment_blocked_summary()
        marked: List[Dict[str, Any]] = []
        for result in results:
            if not isinstance(result, dict):
                continue
            evidence = result.get("evidence")
            if isinstance(evidence, str):
                try:
                    parsed = json.loads(evidence) if evidence.strip() else {}
                except (json.JSONDecodeError, TypeError, ValueError):
                    parsed = {"raw_evidence": evidence}
                if not isinstance(parsed, dict):
                    parsed = {"raw_evidence": evidence}
            elif isinstance(evidence, dict):
                parsed = dict(evidence)
            else:
                parsed = {}
            original_status = result.get("status")
            # 2026-10-25 (repair-r1-32): the rewrite below replaces the
            # per-point reason code with the round's own, and that code
            # is the **only** thing that tells "the environment stopped
            # this point" apart from "the product broke the contract".
            # It is therefore kept — under its own name, so the rewrite
            # cannot overwrite it a second time.
            if "original_reason_code" not in parsed:
                parsed["original_reason_code"] = parsed.get("reason_code")
            parsed["error_kind"] = ENVIRONMENT_ERROR_KIND
            parsed["reason_code"] = ENVIRONMENT_BLOCKED
            parsed["environment_blocked"] = True
            parsed["environment_blocked_reason"] = summary
            if original_status != "BLOCKED":
                parsed["original_status"] = original_status
            actual = (
                f"{ENVIRONMENT_BLOCKED}: {summary} — this result does not "
                f"describe the product; the round is re-run, not repaired."
            )
            original_result = str(result.get("actual_result") or "").strip()
            if original_result:
                actual = f"{actual}\n(original: {original_result})"
            marked_result = {
                "id": result.get("id"),
                "status": original_status,
                "actual_result": actual,
                "evidence": json.dumps(parsed, ensure_ascii=False),
            }
            reasons = result.get("reasons")
            if reasons:
                marked_result["reasons"] = list(reasons)
            if original_status == "SKIPPED":
                # It was never going to run — that stays true.
                marked_result["status"] = "SKIPPED"
                marked_result["actual_result"] = (
                    f"{original_result or '需要人工验证'} "
                    f"({ENVIRONMENT_BLOCKED}: {summary})"
                )
            else:
                marked_result["status"] = "BLOCKED"
            marked.append(marked_result)
        return marked

    # -----------------------------------------------------------------------
    # The verdict of an api_test point (2026-11-12, VP-014)
    # -----------------------------------------------------------------------
    #
    # An ``api_test`` verification point is graded by the framework,
    # deterministically: the request goes out, every declared assertion
    # is evaluated, and the verdict is the assertions' verdict.  The
    # Phase 3 judgment LLM never sees that — it sees a summary — and it
    # may write the point down as FAILED even though every assertion
    # passed.
    #
    # That is what happened to VP-014 of the plan this fix came from:
    # the executor
    # evaluated five assertions, all five passed, the round log's
    # ``api_test_executed`` event said PASSED — and the report said
    # FAILED, with an ``actual_result`` that described the successful
    # run.  The artifact contradicted its own evidence, and a report
    # that contradicts itself is not a verdict (PRD 验收④ asks for a
    # *trustworthy* judgment, not just a produced one).
    #
    # :meth:`_restore_executor_api_test_verdicts` gives the executor the
    # last word on those points — and only on those.

    @staticmethod
    def _restore_executor_api_test_verdicts(
        report_data: dict, execution_results: dict,
    ) -> Tuple[dict, List[str]]:
        """Give the executor the last word on ``api_test`` points.

        The rules, and why each one is what it is:

          * **only ``api_test`` points.**  The framework graded them,
            so the framework's verdict is the one about the
            assertions.  ``code_review`` keeps the judgment LLM's
            FAILED: that method reads the diff, which the executor
            never sees, so the LLM may know something the executor does
            not — and throwing that away would throw away exactly the
            finding the method exists to produce.
          * **the executor's verdict must be ``PASSED``.**  A point the
            executor failed is a broken contract; nothing here restores
            it.
          * **the evidence must show that assertions were evaluated and
            none of them failed** (``assertions_passed`` non-empty,
            ``assertions_failed`` empty).  Without that the executor's
            PASSED says nothing about the assertions, and restoring on
            it would be a guess.

        Returns the report and the ids of the entries it rewrote, so
        the caller can re-derive the round's verdict — and only then.
        """
        methods_by_id: Dict[str, str] = {}
        for vp in execution_results.get("verification_points", []) or []:
            if not isinstance(vp, dict):
                continue
            vp_id = str(vp.get("id") or "")
            if not vp_id:
                continue
            method = str(
                vp.get("verification_method") or vp.get("method") or ""
            )
            if method:
                methods_by_id[vp_id] = method

        executor_by_id: Dict[str, dict] = {}
        for entry in execution_results.get("execution_results", []) or []:
            if isinstance(entry, dict):
                executor_by_id[str(entry.get("id") or "")] = entry

        restored: List[str] = []
        for vr in report_data.get("verification_results", []) or []:
            if not isinstance(vr, dict):
                continue
            vp_id = str(vr.get("id") or "")
            if methods_by_id.get(vp_id) != "api_test":
                continue
            if str(vr.get("status") or "") != "FAILED":
                continue
            executor_entry = executor_by_id.get(vp_id)
            if not isinstance(executor_entry, dict):
                continue
            if str(executor_entry.get("status") or "") != "PASSED":
                continue
            evidence = _evidence_mapping(executor_entry.get("evidence"))
            if evidence is None:
                continue
            passed = evidence.get("assertions_passed")
            if not isinstance(passed, (list, tuple)) or not passed:
                # No assertion was evaluated — the executor's PASSED is
                # not a statement about the assertions.
                continue
            failed = evidence.get("assertions_failed")
            if failed is not None and (
                not isinstance(failed, (list, tuple)) or len(failed) > 0
            ):
                # The evidence names a failed assertion: the contract
                # broke, and that is the claim the reader has to see.
                continue
            vr["status"] = "PASSED"
            restored.append(vp_id)
        return report_data, restored

    # -----------------------------------------------------------------------
    # The failure class of a report entry (2026-11-03, infra-vs-defect)
    # -----------------------------------------------------------------------
    #
    # The judgment LLM writes the report from a schema that has no slot
    # for a failure class — ``id`` / ``status`` / ``actual_result`` /
    # ``evidence`` — so every report entry landed on disk unclassified.
    # The consumer downstream reads an unclassified failure as
    # ``deliverable_defect`` (see
    # :func:`verification.failure_history.failure_class_of`): the class
    # that counts, the class that buys a repair task.  So an
    # infrastructure failure — the environment was down, the product was
    # never asked — was filed as a broken deliverable.
    #
    # The executor already knows which one it was: its projection
    # (:meth:`_verdict_to_result`) carries ``failure_class`` and
    # ``failure_class_source``.  :meth:`_backfill_failure_classes` puts
    # that classification back into the report before the report is
    # persisted, so the artifact every downstream reader takes its
    # numbers from says what actually happened.

    @staticmethod
    def _backfill_failure_classes(
        report_data: dict, execution_results: dict,
    ) -> dict:
        """Put the executor's failure class back into the report entries.

        The rules, and why each one is what it is:

          * **the executor is the authority, per entry.**  It ran the
            command; the judgment LLM only ever saw a summary of the
            run.  So the executor's class wins in *both* directions — an
            ``infra`` the LLM called a defect is restored, and a real
            defect the LLM called ``infra`` stays a defect.  The second
            direction matters as much as the first: an ``infra`` class
            buys **no** repair task, so a defect filed as ``infra`` is
            retried forever while the product stays broken.
          * **the report states what the executor said, and nothing
            more.**  An executor entry that names no class leaves the
            report entry **unstated** — the class stays empty and the
            source is the default.  Writing the default
            (:data:`DEFAULT_FAILURE_CLASS`) into the record instead
            would be a quiet lie, and an expensive one: a record that
            *names* a class is taken at face value by
            :func:`verification.failure_history.classify_failure`,
            which never asks the rules in that case.  The rules are
            what say that an attempt cancelled in flight is ``infra``
            (nothing was judged, so the remedy is another attempt) and
            that a point with no usable definition is
            ``criterion_defect``.  Stating ``deliverable_defect`` for
            them silences both: the cancelled attempt becomes a broken
            deliverable, the repair gate reads
            ``retry_counted`` instead of ``retry_not_counted``, and a
            repair task is raised against a product nobody asked.
            The default is still what the consumer applies when no rule
            fires — it is just not the report's to claim.
          * **a passed point carries no class.**  The same semantics
            :meth:`Verdict.__post_init__` gives a passed verdict: a
            point that passed has no failure to classify, and reading
            the empty class as "default it" would report every green
            verification point as a broken deliverable.  A class the
            judgment LLM made up on a passed point is cleared, and the
            source falls back to the default — the pair the executor's
            own projection gives a passed verdict.
          * **a point the executor never judged is left alone.**  The
            backfill copies what the executor said; it does not invent
            a verdict for a point the executor has no verdict for.  Such
            an entry keeps every field it came with.
          * **an UNKNOWN entry is ``infra``, not a defect.**
            ``UNKNOWN`` is what the sub-agent writes when its answer was
            not a verdict at all — the point established **nothing**
            about the deliverable.  It is not a failure, and the
            default class would file it as one: ``deliverable_defect``
            is the class that buys a repair task, so a round that
            produced no verdict would send a repair after a product
            nobody had found anything wrong with (2026-11-18, VP-032).
            The class is ``infra`` and the source is ``deterministic``
            — the rule earned it, nobody said it.

        2026-11-04: the executor's ``failed_assertions`` is backfilled
        into the report entry **as well**.  The report is what the next
        round reads to build the failure fingerprint, and the
        fingerprint falls back to the judgment LLM's prose when it has
        no machine-written ids — prose that differs every round, so the
        same defect fingerprinted differently every round and the loop
        read it as "the root cause has evolved".  The ids are the
        executor's own record, so copying them changes nothing about
        what the report says about the run; it only gives the
        fingerprint something machine-written to hash.

        The report dict is updated **in place** and returned, so the
        caller may use the return value or ignore it.
        """
        if not isinstance(report_data, dict):
            return report_data
        report_results = report_data.get("verification_results")
        if not isinstance(report_results, list):
            return report_data

        executor_entries: Dict[str, Dict[str, Any]] = {}
        raw_results = (
            execution_results.get("execution_results")
            if isinstance(execution_results, dict)
            else None
        )
        for result in raw_results or []:
            if not isinstance(result, dict):
                continue
            entry_id = str(result.get("id") or "").strip()
            if not entry_id:
                continue
            executor_entries.setdefault(entry_id, result)

        for entry in report_results:
            if not isinstance(entry, dict):
                continue
            entry_id = str(entry.get("id") or "").strip()
            if not entry_id:
                continue
            if str(entry.get("status") or "").strip().upper() == VERDICT_UNKNOWN:
                # 「没验出结论」不是对交付物的判决 —— 它的类是 ``infra``，
                # 来源是这条规则本身（``deterministic``），不是执行器说的。
                #
                # 2026-11-18（VP-032）：这一条曾经以 FAILED + 默认的
                # ``deliverable_defect`` 落盘，于是凭空买下一条修复任务。
                # 执行器的类**不**覆盖它：执行器没判出结论时，它的投影
                # 落下来的类也是默认的缺陷类 —— 那正是这条要挡的东西。
                #
                # 这一段不看账本：账本为空时（LLM 判定的方法本来就没有
                # 执行器裁决）它同样要成立，所以它跑在下面那条
                # 「没有账本条目就跳过」之前。
                entry["failure_class"] = INFRA_FAILURE_CLASS
                entry["failure_class_source"] = DETERMINISTIC_FAILURE_CLASS_SOURCE
                continue
            source = executor_entries.get(entry_id)
            if source is None:
                # The executor never judged this point — there is
                # nothing to copy, and nothing to invent either.
                continue
            if str(entry.get("status") or "").strip().upper() == "PASSED":
                # A passed point has no failure to classify.  The empty
                # class is what the verdict record uses for that case
                # (see ``Verdict.__post_init__``), and the default
                # source is what the executor's projection gives it.
                entry["failure_class"] = ""
                entry["failure_class_source"] = DEFAULT_FAILURE_CLASS_SOURCE
                continue
            raw_class = source.get("failure_class")
            failure_class = str(raw_class).strip() if raw_class else ""
            raw_source = source.get("failure_class_source")
            failure_class_source = str(raw_source).strip() if raw_source else ""
            if not failure_class_source:
                failure_class_source = DEFAULT_FAILURE_CLASS_SOURCE
            entry["failure_class"] = failure_class
            entry["failure_class_source"] = failure_class_source
            # 2026-11-04: the failing ids travel with the class — see the
            # docstring.  Only the executor's own ids are copied, and
            # only when it named some: an entry without them keeps the
            # field it came with.
            # 2026-10-29 (VP-030, R0): the grader's own payload is
            # read out of the executor's evidence first — it is the
            # machine-written record of what failed.  The executor's
            # own field is the fallback for a gate that wrote the
            # failing-case ids instead.
            failed_assertions = _failed_assertions_of(source)
            if not failed_assertions:
                failed_assertions = source.get("failed_assertions")
            if isinstance(failed_assertions, str):
                failed_assertions = [failed_assertions]
            if isinstance(failed_assertions, (list, tuple)):
                ids = [
                    str(item).strip() for item in failed_assertions
                    if str(item).strip()
                ]
                if ids:
                    entry["failed_assertions"] = sorted(set(ids))
        return report_data

    def _attach_failed_assertions(
        self, report_data: Dict[str, Any], execution_results: Dict[str, Any],
    ) -> Dict[str, Any]:
        """Copy the grader's failed assertions onto the report entries.

        2026-10-29 (VP-030, R0): the report's prose is written by the
        judgment LLM, and that LLM rewords it from one round to the next.
        The payload is not the LLM's to write — it is the grader's, and it
        is already in the executor's result.  So the framework copies it
        across: after this call every entry that has a payload carries it
        **as a field**, and the failure's fingerprint is computed from it.

        An entry that already carries a payload keeps its own — the
        framework does not second-guess a payload that was recorded.

        This is the **fallback report's** half: the judgment path gets
        the same payload through :meth:`_backfill_failure_classes`, which
        also restores the executor's failure class (the executor is the
        authority there, and the class has to travel with the payload).
        The fallback report is written when the judgment LLM could not
        be reached at all, so there is no LLM entry to backfill — the
        executor's own entries are the report's entries, and this is what
        gives them their payload field.
        """
        results = execution_results.get("execution_results") or []
        if not isinstance(results, list):
            return report_data
        payloads: Dict[str, List[str]] = {}
        for result in results:
            if not isinstance(result, dict):
                continue
            vp_id = str(result.get("id") or "").strip()
            failed = _failed_assertions_of(result)
            if not vp_id or failed is None:
                continue
            payloads.setdefault(vp_id, failed)
        if not payloads:
            return report_data
        entries = report_data.get("verification_results")
        if not isinstance(entries, list):
            return report_data
        for entry in entries:
            if not isinstance(entry, dict):
                continue
            vp_id = str(entry.get("id") or "").strip()
            failed = payloads.get(vp_id)
            if failed is None:
                continue
            if entry.get("failed_assertions"):
                continue
            entry["failed_assertions"] = list(failed)
        return report_data

    def _backfill_reuse_markers(
        self, report_data: dict, execution_results: dict,
    ) -> dict:
        """把账本的复用标记回填到报告条目上。

        判断阶段的 LLM **看不到**「这条结论是复用来的」—— 它的输出 schema
        里没有这个槽位，而它读到的执行结果摘要里也没有。不回填的话，报告
        里「本轮真跑」与「复用上一轮的结论」长得一模一样：一份 27 条全绿的
        报告可能只有 7 个验证点真的跑过，读者无从分辨。

        规则只有一条：**账本说了算**。执行器知道哪条是复用来的（四条判据
        是它判的），LLM 不知道 —— 所以回填是**复制**，不是判断：

          * 账本里标了 ``reused_from_round`` 的 → 报告条目带上同一个轮次；
          * 账本里没标的 → 报告条目的标记是 ``None``（本轮真跑）。

        执行器**没有**结论的验证点不动：回填不替它编一条结论出来。

        报告 dict 是**就地**更新的（同时返回它），调用方用返回值或忽略
        都行。
        """
        if not isinstance(report_data, dict):
            return report_data

        raw_results = (
            execution_results.get("execution_results")
            if isinstance(execution_results, dict)
            else None
        )
        executor_entries: Dict[str, Dict[str, Any]] = {}
        for result in raw_results or []:
            if not isinstance(result, dict):
                continue
            entry_id = str(result.get("id") or "").strip()
            if not entry_id:
                continue
            executor_entries.setdefault(entry_id, result)
        if not executor_entries:
            return report_data

        for field in ("verification_results", "verification_points"):
            entries = report_data.get(field)
            if not isinstance(entries, list):
                continue
            for entry in entries:
                if not isinstance(entry, dict):
                    continue
                entry_id = str(
                    entry.get("id") or entry.get("vp_id") or ""
                ).strip()
                if not entry_id:
                    continue
                source = executor_entries.get(entry_id)
                if source is None:
                    # 执行器没判过这个点 —— 没有可复制的，也没什么可编的。
                    continue
                entry[REUSED_FROM_ROUND_FIELD] = self._reused_from_round(source)
        return report_data


    # -----------------------------------------------------------------------
    # The cross-round infra retry ledger (2026-11-03, arch decision point 2)
    # -----------------------------------------------------------------------
    #
    # ``verification.failure_triage`` gives an infra failure the
    # disposition ``retry_not_counted``: the environment failed, the
    # deliverable was never asked, so the attempt may be retried and the
    # deliverable's own failure count does not move.  What that rule
    # does not say is **how many** times "may be retried" holds — and
    # without a bound, a verification point that times out on every
    # provider is retried forever, each retry looking like it "did not
    # count".
    #
    # The bound is ``verification.infra_retry.InfraRetryLedger``: it
    # records, per verification point and per round, the provider that
    # served the attempt and the reason code, and it answers the two
    # questions the next round needs:
    #
    #   * how many attempts this point has already spent (the retry
    #     budget), and
    #   * which providers it has already been tried with (the exclusion
    #     set — so the next round lands on a *different* provider rather
    #     than dying in the same place again).
    #
    # This section is the wiring between that ledger and the round:
    # :meth:`_record_infra_attempts` books what happened this round, and
    # :meth:`_excluded_providers_for` hands the next round its exclusion
    # set.

    def _record_infra_attempts(self, report_data: dict) -> None:
        """Book this round's infrastructure failures in the retry ledger.

        The rules, and why each one is what it is:

          * **only ``infra`` entries are booked.**  The ledger is the
            *environment's* retry budget.  A deliverable defect does not
            consume it: a defect needs a **repair**, not another
            attempt, and booking it here would spend the environment's
            budget on the product's problem — the point would be
            declared "tried out" long before the environment misbehaved
            again.
          * **a passed entry is not booked.**  A green verification
            point has no failure to classify, so there is nothing to
            retry and nothing to book.
          * **the class is the one the executor stated.**  The filter
            reads ``failure_class``, which
            :meth:`_backfill_failure_classes` copied out of the
            executor's verdict — so this must run **after** the
            backfill.  Before it, an entry carries no class at all and
            cannot be told apart from a defect.
          * **the provider is the one that actually served the attempt**
            (recorded by :meth:`_delegate_to_sub_agent`).  A blank
            provider is booked as a blank one: "this attempt happened
            and we do not know who served it" is not "no provider was
            involved", and the retry budget is counted per attempt, not
            per provider.

        The ledger books ``(vp, round)`` idempotently, so a report that
        is generated twice in the same round is still one attempt.

        **A broken ledger must not take the report down with it.**  The
        book-keeping is an aid; the report is the deliverable.  A read
        or write that fails is logged and skipped.

        Args:
            report_data: The verification report.  Read only — this
                method writes the ledger, never the report.

        Returns:
            ``None``.
        """
        if not isinstance(report_data, dict):
            return
        entries = report_data.get("verification_results")
        if not isinstance(entries, list):
            return

        ledger = getattr(self, "_infra_retry_ledger", None)
        if ledger is None:
            return

        round_number = getattr(self, "_current_round", 0) or 0
        providers = getattr(self, "_last_attempt_provider", {}) or {}

        for entry in entries:
            if not isinstance(entry, dict):
                continue
            status = str(entry.get("status") or "").strip().upper()
            if status == "PASSED":
                continue
            failure_class = str(entry.get("failure_class") or "").strip()
            if failure_class != INFRA_FAILURE_CLASS:
                continue
            vp_id = str(entry.get("id") or "").strip()
            if not vp_id:
                continue
            provider = str(providers.get(vp_id, "") or "")
            reason_code = str(entry.get("reason_code") or "")
            try:
                ledger.record_attempt(
                    vp_id,
                    round_number,
                    provider=provider,
                    reason_code=reason_code,
                )
            except Exception as exc:  # noqa: BLE001 — a broken ledger is not a broken round
                logger.warning(
                    "[Verification] could not book the infra attempt of "
                    "%s (round %s) in the retry ledger: %s",
                    vp_id, round_number, exc,
                )
                continue

    def _exhausted_infra_vp_ids(self) -> List[str]:
        """The points whose infra retry budget is used up.

        The ledger (:class:`verification.infra_retry.InfraRetryLedger`)
        answers ``is_exhausted`` for one point at a time and exposes no
        way to list the points it knows, so the **id list** is read from
        the ledger's own file — the file the ledger writes, in the shape
        it writes it.  The **threshold** is still the ledger's call
        (:meth:`InfraRetryLedger.is_exhausted`): this method only finds
        the candidates, so the bound lives in exactly one place and
        cannot drift from the one the bookkeeping used.

        The list is read **after** :meth:`_record_infra_attempts`, so it
        answers the question that matters: *this* round is the one that
        used the budget up, and it is this round's report that has to say
        so.  Asked before the bookkeeping, the answer would always be one
        round late — the round that breaks the budget would still look
        retryable, and the report would ask for one more attempt that
        the ledger has already refused.

        **A ledger that cannot be read is an empty ledger.**  A missing
        file, a corrupt payload, a ledger object that does not even have
        a path — all of them read as "nothing is exhausted", and the
        round proceeds.  The opposite would be far worse: an unreadable
        ledger must not be allowed to stamp "the environment never let
        this be judged" onto a point the round *did* judge, and failed.

        Args:
            None — the answer comes from the ledger and the round.

        Returns:
            The ids of the points whose retry budget is used up.  Empty
            when there is no ledger, an unreadable one, or a ledger with
            nothing exhausted in it.
        """
        ledger = getattr(self, "_infra_retry_ledger", None)
        if ledger is None:
            return []
        try:
            path = getattr(ledger, "path", None)
        except Exception as exc:  # noqa: BLE001 — a broken ledger is an empty ledger
            logger.warning(
                "[Verification] could not reach the infra retry ledger: %s",
                exc,
            )
            return []
        if path is None:
            return []
        try:
            with open(path, "r", encoding="utf-8") as handle:
                payload = json.load(handle)
        except FileNotFoundError:
            # Nothing has been booked yet — the first round of a plan.
            return []
        except (OSError, ValueError) as exc:
            logger.warning(
                "[Verification] could not read the infra retry ledger at "
                "%s: %s", path, exc,
            )
            return []
        if not isinstance(payload, dict):
            return []
        attempts = payload.get("vp_attempts")
        if not isinstance(attempts, dict):
            return []

        is_exhausted = getattr(ledger, "is_exhausted", None)
        if not callable(is_exhausted):
            return []

        exhausted: List[str] = []
        for vp_id in attempts:
            vp_key = str(vp_id)
            try:
                used_up = bool(is_exhausted(vp_key))
            except Exception as exc:  # noqa: BLE001 — a broken ledger is an empty ledger
                logger.warning(
                    "[Verification] could not read the retry budget of "
                    "%s: %s", vp_key, exc,
                )
                continue
            if used_up:
                exhausted.append(vp_key)
        return exhausted

    def _excluded_providers_for(self, vp_id: str) -> List[str]:
        """The providers this verification point must not use.

        The answer comes from the ledger: the providers this point has
        already been tried with.  The next round's attempt skips them,
        so a retry lands on a different provider instead of dying in
        the same place again (arch decision point 2 — *provider
        re-selection*).

        When the exclusion set covers **every** provider in the chain,
        the situation is worth saying out loud: the next attempt has
        nowhere else to go, and without that line the reader only sees
        "it was retried, on the same provider, with the same error".

        A ledger that cannot be read is an **empty** ledger: the round
        proceeds without exclusions rather than dying.

        Args:
            vp_id: The verification point whose providers are excluded.

        Returns:
            The excluded provider names — empty when there is nothing to
            exclude.
        """
        ledger = getattr(self, "_infra_retry_ledger", None)
        excluded: List[str] = []
        if ledger is not None:
            try:
                excluded = [
                    str(provider)
                    for provider in (ledger.excluded_providers(vp_id) or [])
                    if provider
                ]
            except Exception as exc:  # noqa: BLE001 — a broken ledger is an empty ledger
                logger.warning(
                    "[Verification] could not read the retry ledger for "
                    "%s: %s",
                    vp_id, exc,
                )
                excluded = []

        # Only a real sequence counts as a priority list.  A tool object
        # that answers with an auto-generated attribute (a test double,
        # say) hands back something truthy but not iterable, and
        # iterating it would raise — inside a method the caller reads as
        # "the ledger had nothing to exclude".  Anything that is not a
        # list or a tuple is therefore **no** priority, the same way a
        # missing attribute is no priority.
        _priority_attr = getattr(
            getattr(self, "coding_tool", None), "provider_priority", None,
        )
        priority = (
            [str(provider) for provider in _priority_attr if provider]
            if isinstance(_priority_attr, (list, tuple))
            else []
        )
        if priority and excluded and set(priority) <= set(excluded):
            message = (
                f"[Verification] {vp_id}: no alternative provider left — "
                f"every provider in the chain ({', '.join(priority)}) has "
                "already failed for infra reasons"
            )
            logger.warning(message)
            print(message)
        return excluded

    # -----------------------------------------------------------------------
    # The report-side infra terminal (2026-11-03, "infra vs defect")
    # -----------------------------------------------------------------------
    #
    # A point whose environment never let it be judged has **no verdict
    # about the deliverable** — the product was never asked — so the
    # report must be able to say that in a word of its own, one that
    # cannot be mistaken for a code failure.
    #
    # The marking is a pure function of the report: it needs neither
    # the plan nor the project, and it writes no database row and no
    # schema.  So the implementation lives at module level
    # (:func:`_mark_infrastructure_unresolved`) and is exposed here as a
    # static method — the way the report path reaches its other report
    # helpers.
    _mark_infrastructure_unresolved = staticmethod(_mark_infrastructure_unresolved)

    @staticmethod
    def _failure_class_counts(
        report_data: Dict[str, Any],
        defined_vp_ids: Optional[Any] = None,
    ) -> Dict[str, int]:
        """How many failures of each class the report carries.

        The report says **what** happened to every point; this says **how
        many** of each kind, so a reader does not have to read the
        entries and split them into classes by hand.  The split that
        matters is ``infra`` against ``deliverable_defect``: one of them
        is the environment's fault and buys no repair task, the other is
        the product's fault and buys one.  A report that only says
        "3 failed" cannot tell a reader which of the three was which —
        and the whole point of the infra terminal is that the two are
        not the same thing.

        The rules:

          * **a passed entry is counted nowhere.**  A green point has no
            failure to classify (the executor's own projection clears
            the class of a passed verdict), and counting it would make
            every column lie;
          * **every other entry is counted once**, under the class it
            carries;
          * **an entry that names no class** is counted as
            :data:`DEFAULT_FAILURE_CLASS` — the default the consumer
            applies to an unclassified failure anyway.  Counting it as
            "no failure" would lose a failure;
          * **an entry that names a class this layer does not know** is
            counted as ``deliverable_defect``: a class nobody
            recognises is not a licence to lose the failure.

        The four keys are **always** there, zeros included, in a fixed
        order.  A reader that asks "how many infra failures were there?"
        must not have to distinguish "none" from "the report did not
        say" — and the key order is fixed so two reports' tables can be
        compared line by line.

        Args:
            report_data: The verification report.  Read only.
            defined_vp_ids: The ids the plan defines (``None`` = the plan
                is unknown, and an unknown plan has no say in the question
                "is this point defined?").

        Returns:
            The four counts, in the order ``infra`` /
            ``deliverable_defect`` / ``criterion_defect`` /
            ``out_of_scope``.
        """
        from verification.failure_triage import (
            CRITERION_DEFECT,
            DELIVERABLE_DEFECT,
            INFRA,
            OUT_OF_SCOPE,
        )

        # The key order is **pinned here**, not inherited from the triage
        # table: this table is read line by line and compared between
        # rounds, so its shape must not drift because somebody reordered
        # a table somewhere else.
        counts: Dict[str, int] = {
            INFRA: 0,
            DELIVERABLE_DEFECT: 0,
            CRITERION_DEFECT: 0,
            OUT_OF_SCOPE: 0,
        }
        if not isinstance(report_data, dict):
            return counts
        entries = report_data.get("verification_results")
        if not isinstance(entries, list):
            entries = []

        # 2026-12-13 (third review): a point whose own verdict is **not**
        # a failure (it passed, or it was never judged) and which carries
        # a requirement deviation **is** a failure — the deviation is
        # the point's failure.  The table used to read the entries only,
        # so a report whose failures were all deviations counted zero
        # defects of any class.
        counted_entry_ids: set = set()
        for entry in entries:
            if not isinstance(entry, dict):
                continue
            status = str(entry.get("status") or "").strip().upper()
            if status == "PASSED":
                continue
            vp_id = str(entry.get("id") or entry.get("vp_id") or "").strip()
            if vp_id:
                counted_entry_ids.add(vp_id)
            failure_class = str(entry.get("failure_class") or "").strip()
            if failure_class not in counts:
                # Unstated or unrecognised: the default is what the
                # consumer applies to an unclassified failure, and an
                # unrecognised class must not make the failure vanish.
                failure_class = (
                    DEFAULT_FAILURE_CLASS
                    if DEFAULT_FAILURE_CLASS in counts
                    else DELIVERABLE_DEFECT
                )
            counts[failure_class] += 1
        for deviation in report_data.get("requirement_deviations") or []:
            if not isinstance(deviation, dict):
                continue
            vp_id = str(deviation.get("verification_point_id") or "").strip()
            if not vp_id or vp_id in counted_entry_ids:
                # The point's own entry already speaks for it — one
                # failure, counted once.
                continue
            failure_class = _deviation_failure_class(
                deviation, defined_vp_ids,
            )
            if failure_class not in counts:
                failure_class = (
                    DEFAULT_FAILURE_CLASS
                    if DEFAULT_FAILURE_CLASS in counts
                    else DELIVERABLE_DEFECT
                )
            counts[failure_class] += 1
        return counts

    # -----------------------------------------------------------------------
    # The accounting of environment-blocked entries (2026-10-25, repair-r1-32)
    # -----------------------------------------------------------------------
    #
    # One refused connection is one event.  The production round pointed
    # twelve ``api_test`` VPs at ``127.0.0.1:51725`` — a port nothing
    # had ever listened on — and all twelve died inside twenty-two
    # seconds with the same ``URLError [Errno 61]``.  The report then
    # said the product broke twelve times over.
    #
    # The verdict table already says the truth (BLOCKED, not FAILED), but
    # the verdict table is not what the numbers are read from: the
    # FAILED count is derived from the **report's**
    # ``verification_results``, and the judgment LLM is free to write a
    # BLOCKED point down as FAILED.  So the exclusion has to happen
    # where the report is built — the artifact every downstream reader
    # takes its numbers from.
    #
    # The rule is deliberately narrow, because the failure mode it
    # guards against is the opposite one: a real defect must never be
    # re-read as "the environment got in the way".  An entry is excluded
    # only when BOTH halves agree — the status is BLOCKED *and* the
    # reason code names the environment.

    def _exclude_environment_blocked_from_failures(
        self, report_data: dict, execution_results: dict,
    ) -> dict:
        """Keep the entries the round could not judge out of the statistics.

        Two kinds of entry are in that class, and they are counted
        separately because they mean different things:

          * the **environment-blocked** ones — the service was not
            there, so the round never asked the product anything;
          * the **invalid_env** ones — the round's own evidence
            contradicted the failure, so the round does not know what
            happened and will not pretend it does.

        The entries are **kept** — a reader has to be able to see that
        the round could not judge them, and why — and they are
        **annotated** with the reason they were blocked.  What they are
        not is a failure: they leave the FAILED count, and they leave
        the repair path (which reads the report's FAILED entries to
        choose its targets).

        The executor's verdicts are the authority here, not the
        judgment LLM's report: the executor knows whether the request
        ever reached the service, and the LLM only saw a summary of it.

        The round's verdict is re-derived by the same derivation the
        report itself uses (:func:`_derive_overall_status`), so the
        two places cannot drift apart:

          * a genuine failure keeps the round red — this is the whole
            point of the exercise, and the negative control the tests
            pin;
          * a partial verdict stays partial;
          * an entry the environment took out of the round makes it
            ``SKIPPED`` rather than ``PASSED`` — claiming ``PASSED``
            for a round that could not judge everything it set out to
            judge would be a verdict about a product nobody asked.

        A point the round's own evidence refuted (``invalid_env``) is
        annotated the same way and kept out of the failure statistics,
        but it is not an environment block — it says nothing about the
        environment, and on its own it does not take the round's verdict
        down.
        """
        blocked: Dict[str, Dict[str, Any]] = {}
        invalid_env: Dict[str, Dict[str, Any]] = {}
        for result in execution_results.get("execution_results", []) or []:
            if _is_environment_blocked_result(result):
                blocked[str(result.get("id"))] = result
            elif _is_invalid_env_result(result):
                invalid_env[str(result.get("id"))] = result
        if not blocked and not invalid_env:
            return report_data

        report_results = report_data.get("verification_results")
        if not isinstance(report_results, list):
            return report_data

        for entry in report_results:
            if not isinstance(entry, dict):
                continue
            entry_id = str(entry.get("id") or "")
            source = blocked.get(entry_id)
            if source is not None:
                entry["status"] = "BLOCKED"
                entry["environment_blocked"] = True
                entry["reason_code"] = (
                    _environment_block_reason_code(source) or SERVICE_UNREACHABLE
                )
                entry["actual_result"] = self._blocked_entry_annotation(source)
                continue
            source = invalid_env.get(entry_id)
            if source is None:
                continue
            entry["status"] = INVALID_ENV
            entry["invalid_env"] = True
            entry["reason_code"] = INVALID_ENV
            entry["actual_result"] = self._invalid_env_entry_annotation(source)

        # The FAILED statistics: the entries the round could not judge
        # are not in them.  The round's verdict comes from the same
        # derivation the report itself uses (:func:`_derive_overall_status`)
        # — one derivation, one answer.
        #
        # 2026-12-13 (third review): the **deviations** of those points
        # leave the failure statistics with them.
        #
        # A deviation is a statement about the deliverable — but a point
        # the environment took out of the round was **never judged**, so
        # any deviation the report carries about it is about a point
        # nobody looked at.  The other two restore paths already took
        # their points' deviations out (:func:`_restore_inconclusive_verdicts`
        # and the UNKNOWN restore); this one did not, so an
        # environment-blocked point with a deviation upgraded the round
        # from ``SKIPPED`` to ``PARTIAL`` — the round claimed a partial
        # verdict about a point it never asked.
        excluded_ids = {
            str(vp_id).strip()
            for vp_id in list(blocked.keys()) + list(invalid_env.keys())
        }
        if excluded_ids:
            report_data["requirement_deviations"] = [
                d for d in (report_data.get("requirement_deviations") or [])
                if str(d.get("verification_point_id") or "").strip()
                not in excluded_ids
            ]
        report_data["overall_status"] = _derive_overall_status(
            report_results, report_data.get("requirement_deviations"),
        )

        if blocked:
            report_data["environment_blocked"] = True
            report_data["environment_blocked_reason"] = (
                self._environment_blocked_summary()
                if self._environment_blocked
                else self._environment_blocked_entries_summary(blocked)
            )
            report_data["environment_blocked_vps"] = sorted(blocked)
        if invalid_env:
            report_data["invalid_env"] = True
            report_data["invalid_env_reason"] = (
                self._invalid_env_entries_summary(invalid_env)
            )
            report_data["invalid_env_vps"] = sorted(invalid_env)
        return report_data

    @staticmethod
    def _invalid_env_entries_summary(
        invalid_env: Dict[str, Dict[str, Any]],
    ) -> str:
        """One sentence naming the points the round's own evidence refuted."""
        if not invalid_env:
            return "no verification point was refuted by the round's own evidence"
        parts = []
        for vp_id, result in sorted(invalid_env.items()):
            conflict = _result_evidence(result).get("evidence_conflict") or {}
            if str(conflict.get("kind") or "") == "instance_handover":
                before = conflict.get(SERVING_BEFORE_FIELD) or {}
                after = conflict.get(SERVING_AFTER_FIELD) or {}
                parts.append(
                    f"{vp_id}: the instance serving "
                    f"{conflict.get('url') or 'the address'} changed hands "
                    f"(boot {before.get('boot_id') or '?'} before, boot "
                    f"{after.get('boot_id') or '?'} after)"
                )
                continue
            served = conflict.get("succeeded_vp") or "another point"
            parts.append(f"{vp_id}: {conflict.get('url') or 'the address'} "
                         f"was served for {served}")
        return (
            "the round's own evidence contradicts "
            f"{len(invalid_env)} verification point(s) "
            f"({'; '.join(parts)})"
        )

    @staticmethod
    def _invalid_env_entry_annotation(source: Dict[str, Any]) -> str:
        """The text an invalid-env entry carries in the report."""
        conflict = _result_evidence(source).get("evidence_conflict") or {}
        url = conflict.get("url") or "the address"
        if str(conflict.get("kind") or "") == "instance_handover":
            before = conflict.get(SERVING_BEFORE_FIELD) or {}
            after = conflict.get(SERVING_AFTER_FIELD) or {}
            text = (
                f"{INVALID_ENV}: the instance serving {url} changed hands "
                f"while this verification point was being verified — boot "
                f"{before.get('boot_id') or '?'} before, boot "
                f"{after.get('boot_id') or '?'} after. The answer this point "
                f"got cannot be attributed to the instance the round "
                f"started, so it is kept in the report and annotated with "
                f"the reason, and it is not counted as a failure."
            )
        else:
            served = conflict.get("succeeded_vp") or "another point"
            text = (
                f"{INVALID_ENV}: the round's own evidence contradicts this "
                f"verification point — {url} was refused here but was served "
                f"for {served} in the same round. It is kept in the report and "
                f"annotated with the reason, and it is not counted as a "
                f"failure."
            )
        original = str(source.get("actual_result") or "").strip()
        if original:
            text = f"{text}\n(original: {original})"
        return text

    @staticmethod
    def _environment_blocked_entries_summary(
        blocked: Dict[str, Dict[str, Any]],
    ) -> str:
        """One sentence naming the points the environment stopped."""
        if not blocked:
            return "no verification point was blocked by the environment"
        parts = []
        for vp_id, result in sorted(blocked.items()):
            code = _environment_block_reason_code(result) or SERVICE_UNREACHABLE
            parts.append(f"{vp_id}: {code}")
        return (
            "the environment, not the product, stopped "
            f"{len(blocked)} verification point(s) ({'; '.join(parts)})"
        )

    @staticmethod
    def _blocked_entry_annotation(source: Dict[str, Any]) -> str:
        """The text an environment-blocked entry carries in the report."""
        code = _environment_block_reason_code(source) or SERVICE_UNREACHABLE
        text = (
            f"{code}: the environment, not the product, stopped this "
            f"verification point. It is kept in the report and annotated "
            f"with the reason, and it is not counted as a failure."
        )
        original = str(source.get("actual_result") or "").strip()
        if original:
            text = f"{text}\n(original: {original})"
        return text

    # -----------------------------------------------------------------------
    # The round's one automatic re-run (2026-10-25, repair-r1-32)
    # -----------------------------------------------------------------------
    #
    # A single environment hiccup used to end the round: the service was
    # not serving, every point that needed it was BLOCKED, and the round
    # was over.  The round now gets **one** more look:
    #
    #   1. bring the service back (``ensure``) and probe it — the same
    #      three gates a per-point recovery uses: the runtime says it is
    #      ready, the port accepts a connection, the health URL answers;
    #   2. only if it is healthy, re-run the points the environment
    #      blocked;
    #   3. at most once per round.
    #
    # If the second look says the same thing, the round is marked
    # ``environment_blocked`` and the **original evidence is kept** — the
    # first attempt's record of what happened is the record.

    def _rerun_environment_blocked_vps(
        self, plan_data: dict, execution_results: dict,
    ) -> dict:
        """Re-run, once, the points the environment blocked.

        Returns the execution results the report must be built from —
        the same dict when there was nothing to re-run.

        The verdicts this re-run records are stamped by the round's own
        executor, which the round publishes on ``self`` (see
        :meth:`_stamp_rerun_verdict`) — this method's signature is left
        alone on purpose: it is a seam existing rounds replace.
        """
        # ``getattr`` and not a plain attribute: an orchestrator that was
        # built without ``__init__`` (the round tests build one that way)
        # never ran the reset, and the flag's absence means "this round
        # has not spent its re-run yet" — which is what it means.
        if getattr(self, "_environment_rerun_attempted", False):
            # One attempt per round.  A second one would buy nothing
            # but cost: the service is either up by now or it is not.
            return execution_results

        results = execution_results.get("execution_results") or []
        blocked = [
            result for result in results if _is_environment_blocked_result(result)
        ]
        if not blocked:
            return execution_results

        self._environment_rerun_attempted = True
        blocked_ids = sorted({str(result.get("id")) for result in blocked})
        logger.warning(
            "[verification] %d verification point(s) were blocked by the "
            "environment (%s); looking at the service once more",
            len(blocked_ids), ", ".join(blocked_ids),
        )

        healthy = self._ensure_and_probe_blocked_services(plan_data, blocked_ids)
        if not healthy:
            # The second look says the same thing.  The round is blocked
            # as a whole and the original evidence stays where it is.
            self._mark_round_environment_blocked(
                ", ".join(blocked_ids),
                error=(
                    "the service was still unreachable after the round's "
                    "one re-ensure"
                ),
            )
            self._write_environment_blocked_event()
            self._save_execution_results(execution_results)
            return execution_results

        rerun = self._dispatch_vps_again(blocked_ids)
        if not rerun:
            return execution_results

        still_blocked = self._merge_rerun_results(
            execution_results, rerun, blocked_ids,
        )
        if still_blocked:
            self._mark_round_environment_blocked(
                ", ".join(still_blocked),
                error=(
                    "the service was reachable again, but the re-run still "
                    "could not reach it"
                ),
            )
            self._write_environment_blocked_event()
        self._save_execution_results(execution_results)
        return execution_results

    def _ensure_and_probe_blocked_services(
        self, plan_data: dict, blocked_ids: List[str],
    ) -> bool:
        """Bring the blocked points' services back and probe them.

        ``ensure`` first, probe second — a service that was not asked to
        come back is not a service the round may talk to, and a service
        that came back but does not answer is not a service either.

        Returns ``True`` when every service the blocked points need is
        healthy.  A round that declares no service has nothing to bring
        back, so it goes straight to the re-run.
        """
        if not self._service_declarations:
            return True

        vps_by_id = {
            str(vp.get("id")): vp
            for vp in (plan_data or {}).get("verification_points", []) or []
            if isinstance(vp, dict)
        }
        if not vps_by_id:
            vps_by_id = {
                str(vp.get("id")): vp
                for vp in (getattr(self, "_executor_vps_by_id", None) or {}).values()
            }

        targets: Dict[str, Any] = {}
        for vp_id in blocked_ids:
            vp = vps_by_id.get(vp_id)
            if vp is None:
                continue
            try:
                targets.update(self._vp_service_targets(vp))
            except Exception as exc:  # noqa: BLE001 — a probe never aborts
                logger.warning(
                    "[verification] could not read the services of %s: %s",
                    vp_id, exc,
                )
        if not targets:
            # Nothing declared that these points need — there is no
            # service to bring back, and the points may be blocked for
            # another reason entirely.
            return True

        runtime_map = None
        try:
            runtime_map = self._ensure_declared_services(targets)
        except Exception as exc:  # noqa: BLE001 — a failed start is a
            # failed start, not a reason to take the round down
            logger.warning(
                "[verification] the round's re-ensure errored: %s", exc,
            )

        verdicts = self._adopt_reensure_runtimes("__rerun__", runtime_map)
        for name, verdict in (verdicts or {}).items():
            if not verdict.get("accepted"):
                continue
            runtime = verdict.get("runtime")
            port = int(getattr(runtime, "port", 0) or 0)
            if port:
                # The service is alive again: it is not a blocked port
                # any more, and its one failed recovery is spent.
                self._unblock_service_port(name, port)
                self._service_reensure_failed.discard(name)
        self._refresh_resolved_service_placeholders()

        for name, decl in targets.items():
            port = int(getattr(decl, "port", 0) or 0)
            if port and not self._service_port_is_live(port):
                logger.warning(
                    "[verification] the service %r is still not listening on "
                    "port %s", name, port,
                )
                return False
            # The one check: the service is asked over the guarded road,
            # with the same client and the same headers the round's own
            # precondition uses.  A declaration that names no health URL
            # is asked nothing — the plan's convention is that such a
            # service is judged by TCP reachability alone.
            record = self._service_health_check(decl, port)
            if record.get("asked") and record.get("status_code") != 200:
                logger.warning(
                    "[verification] the health URL of service %r did not "
                    "answer 200: %s", name,
                    record.get("error") or record.get("status_code"),
                )
                return False
        return True

    def _dispatch_vps_again(self, vp_ids: List[str]) -> Dict[str, Dict[str, Any]]:
        """Re-dispatch the given points through the round's own dispatcher.

        The dispatcher is the very closure the executor used, so a
        re-run is graded by the same rules as the first attempt — the
        same gates, the same evidence, the same verdicts.

        **2026-11-20 — the re-dispatch asks the same stop gate.** The
        re-run is a dispatch with the same money: it starts the same
        sub-agents, on the same plan.  A plan that is stopping must not
        get a second round of work through the back door, so the gate is
        asked **here** — not only inside the runner, which the re-dispatch
        merely happens to reach.  A refusal leaves the re-run with **no**
        verdict for the refused point: a refused re-dispatch is not a
        failed re-dispatch, and writing one would put a refusal into the
        round's results table, where it reads as "this verification point
        failed".
        """
        self._assert_vp_dispatch_allowed(self._vp_dispatch_plan_id())
        runner = getattr(self, "_vp_dispatch_runner", None)
        if runner is None:
            return {}
        wanted = set(vp_ids)
        vps = [
            vp for vp in (getattr(self, "_executor_vps_by_id", None) or {}).values()
            if str(vp.get("id")) in wanted
        ]

        async def _dispatch() -> Dict[str, Dict[str, Any]]:
            verdicts: Dict[str, Dict[str, Any]] = {}
            for vp in vps:
                vp_id = str(vp.get("id"))
                try:
                    verdict = await runner(vp)
                except VerificationCancelled:
                    # 2026-11-20: the operator's stop is not a failed
                    # re-run.  It leaves this re-run with no verdict for
                    # the refused point, and it travels on as itself — the
                    # arm below would turn it into a FAILED verdict and
                    # put it into the round's results table.
                    raise
                except Exception as exc:  # noqa: BLE001 — one point's
                    # failure must not take the re-run down
                    # 2026-12-13 (review round 3, finding 1).  "One
                    # point's failure must not take the re-run down" is
                    # true of a point that FAILED — and a provider chain
                    # that ran out of budget is not a point that failed.
                    # The envelope below says "this verification point did
                    # not pass", and it travels into the round's results
                    # table (``_merge_rerun_results`` /
                    # ``_record_rerun_verdict``), so the round reads as
                    # CONCLUDED and the park arm never fires: a five-hour
                    # window became a FAILED verdict.
                    #
                    # So the typed signal goes UP, out of the re-run, and
                    # the round above parks on it.  The re-run produces no
                    # verdict for a point it never reached.
                    _quota_exhausted = self._quota_exhaustion_signal(exc)
                    if _quota_exhausted is not None:
                        raise _quota_exhausted from exc
                    logger.warning(
                        "[verification] the re-run of %s raised: %s",
                        vp_id, exc,
                    )
                    verdict = {
                        "status": "FAILED",
                        "reasons": [
                            f"the re-run raised {type(exc).__name__}: {exc}"
                        ],
                        "evidence": {
                            "exception_type": type(exc).__name__,
                            "exception_message": str(exc),
                        },
                    }
                if isinstance(verdict, dict):
                    verdicts[vp_id] = verdict
            return verdicts

        try:
            asyncio.get_running_loop()
        except RuntimeError:
            return asyncio.run(_dispatch())
        import nest_asyncio  # type: ignore
        nest_asyncio.apply()
        return asyncio.run(_dispatch())

    def _merge_rerun_results(
        self, execution_results: dict, rerun: Dict[str, Dict[str, Any]],
        blocked_ids: List[str], executor: Any = None,
    ) -> List[str]:
        """Fold the re-run's verdicts into the round's results.

        A point the re-run could not reach keeps its **original**
        entry — the first attempt's evidence is the record of what
        happened, and a second refusal does not make it more true.

        Returns the ids of the points that are still blocked.

        A point the re-run **did** reach is not finished by the envelope
        alone: the first attempt went through the executor's recording
        path, which writes the verdict into the verdict stream and
        refreshes the progress view.  A re-run that only rewrote the
        envelope would leave the point's last recorded verdict saying
        the opposite of the report — so the same two writes are made
        here, for the points whose entry was actually replaced.

        ``executor`` is the round's own executor: the recorded verdict is
        stamped by it (see :meth:`_stamp_rerun_verdict`), so the entry
        the next round reads back carries the same provenance a first
        attempt's entry carries.
        """
        results = execution_results.get("execution_results") or []
        positions = {
            str(result.get("id")): index
            for index, result in enumerate(results)
            if isinstance(result, dict)
        }
        vps_by_id = {
            str(vp.get("id")): vp
            for vp in (getattr(self, "_executor_vps_by_id", None) or {}).values()
        }
        still_blocked: List[str] = []
        for vp_id, verdict in rerun.items():
            new_result = self._project_verdict_to_result(
                vp_id, verdict, vps_by_id.get(vp_id),
            )
            if _is_environment_blocked_result(new_result):
                still_blocked.append(vp_id)
                continue
            index = positions.get(vp_id)
            if index is None:
                continue
            results[index] = new_result
            self._record_rerun_verdict(vp_id, verdict, new_result, executor)
        if still_blocked:
            logger.warning(
                "[verification] the re-run could still not reach the service "
                "for %s; the original evidence is kept",
                ", ".join(sorted(still_blocked)),
            )
        return sorted(still_blocked)

    def _record_rerun_verdict(
        self, vp_id: str, verdict: dict, new_result: Dict[str, Any],
        executor: Any = None,
    ) -> None:
        """Put a re-run's verdict where the first attempt's verdicts live.

        The re-run is graded by the same rules as the first attempt, so
        its verdict has to be recorded the same way: one more entry in
        the verdict stream (:meth:`append_verdict`) and a progress view
        that has moved the point out of the bucket the first attempt put
        it in (:meth:`update_progress_state`).  Without the first, the
        point's last recorded verdict keeps saying the environment
        blocked it while the report says it passed; without the second,
        the progress view keeps listing it as failed.

        "The same way" is also about **provenance**.  A recorded verdict
        is read back by the next round, and a verdict that cannot say
        which command / which definition / which scope earned it is
        dropped there as stale (``verification_verdict_provenance``:
        "no fingerprint = stale") — the point then goes back into
        ``pending`` and is run again.  So the stamps are applied by the
        executor that graded the point, through its own stamping entry
        points; the field names and their meanings have exactly one
        source and this method does not restate them.

        The writes are best effort, in the same sense the executor's own
        progress write is: a state store that refuses must not take the
        round down, and the round says so in the log.  When the verdict
        itself could not be appended the progress view is left alone —
        moving a point in a view that is derived from a verdict stream
        which does not carry the move would be two answers to one
        question.

        A point whose re-run stayed blocked never reaches here: nothing
        was replaced, so nothing is recorded.
        """
        repo = getattr(self, "verif_repo", None)
        plan_dir = getattr(self, "plan_dir", None)
        plan_id = str(getattr(plan_dir, "name", "") or "")
        if repo is None or not plan_id:
            return

        status = str(
            new_result.get("status") or verdict.get("status") or "FAILED"
        )
        evidence = verdict.get("evidence")
        if not isinstance(evidence, dict):
            evidence = {} if evidence in (None, "") else {"detail": str(evidence)}
        reasons = verdict.get("reasons") or []
        if not isinstance(reasons, (list, tuple)):
            reasons = [str(reasons)]
        stamped, seq = self._stamp_rerun_verdict(
            vp_id, verdict,
            executor if executor is not None
            else getattr(self, "_round_executor", None),
        )
        payload = {
            "vp_id": str(vp_id),
            "status": status,
            "worker_id": "executor",
            "reasons": [str(reason) for reason in reasons],
            "evidence": dict(evidence),
            # 出处 / 定义 / 范围 / 轮次 / 序号 —— 与首次尝试落库的是同一组
            # 键（见 ``VerificationExecutor.record_verdict``）。少任何一项，
            # 下一轮水合回来就认不出这条结论是哪条命令挣的。
            verdict_provenance.FINGERPRINT_FIELD: stamped.get(
                verdict_provenance.FINGERPRINT_FIELD, "",
            ),
            DEFINITION_FINGERPRINT_FIELD: stamped.get(
                DEFINITION_FINGERPRINT_FIELD, "",
            ),
            # The round the verdict belongs to travels with it, exactly
            # as it does on the first attempt's path — a verdict that
            # cannot say which round produced it reads as a previous
            # round's answer.
            VERDICT_ROUND_FIELD: stamped.get(VERDICT_ROUND_FIELD, 0),
            COVERS_PATHS_FIELD: list(stamped.get(COVERS_PATHS_FIELD) or []),
        }
        if seq is not None:
            payload["seq"] = seq
        try:
            repo.append_verdict(plan_id, payload)
        except Exception as exc:  # noqa: BLE001 — a refused write is logged
            logger.warning(
                "[verification] the re-run's verdict for %s could not be "
                "recorded: %s", vp_id, exc,
            )
            return
        self._move_vp_in_progress_view(repo, plan_id, str(vp_id), status)

    def _stamp_rerun_verdict(
        self, vp_id: str, verdict: dict, executor: Any,
    ) -> tuple:
        """The executor's own stamps, applied to the re-run's verdict.

        Returns ``(stamped_verdict, seq)``.  ``seq`` is ``None`` when
        there is no executor to take the next number from — an absent
        sequence is the honest answer, a made-up one is not.

        The order is the first attempt's order
        (:meth:`VerificationExecutor.record_verdict`): command, then
        definition, then round, then scope.  Every one of them is the
        executor's own entry point, so what "the fingerprint of this
        command" or "the scope of this point" means is decided in
        exactly one place — the executor that graded the point.

        With no executor there is nothing to stamp with, and the round
        says so rather than inventing a second implementation of the
        stamping: a verdict stamped by a copy of the rules is stamped by
        whatever the copy last understood.
        """
        stamped = dict(verdict) if isinstance(verdict, dict) else {}
        if executor is None:
            logger.warning(
                "[verification] the re-run's verdict for %s is recorded "
                "without provenance: no executor is available to stamp "
                "it, so the next round will not be able to tell which "
                "command earned it", vp_id,
            )
            return stamped, None
        stamped = verdict_provenance.stamp(
            stamped, executor._current_command_for(vp_id),
        )
        stamped = executor._stamp_definition_fingerprint(vp_id, stamped)
        stamped = executor._stamp_round(stamped)
        stamped = executor._stamp_covers_paths(vp_id, stamped)
        executor._verdict_seq += 1
        return stamped, executor._verdict_seq

    def _move_vp_in_progress_view(
        self, repo: Any, plan_id: str, vp_id: str, status: str,
    ) -> None:
        """Take ``vp_id`` out of its old bucket and put it in its new one.

        The stored view is read first and rewritten — the executor is
        the single writer of the three lists, and this is the one place
        the round amends them after the executor is done.  Which bucket
        the point belongs in is **not** decided here: it comes from
        :func:`verification_buckets.bucket_for_status`, the one rule the
        write side and the read side share.  A status that belongs in no
        terminal bucket (DEFERRED / UNKNOWN / an unreadable status) leaves
        the point out of all three lists, which is what the read side
        derives from the verdict table as well.

        A store that cannot be read is left alone rather than
        overwritten with an empty view.
        """
        stored: Optional[Dict[str, Any]] = None
        for reader in ("summary", "current"):
            method = getattr(repo, reader, None)
            if method is None:
                continue
            try:
                row = method(plan_id)
            except Exception as exc:  # noqa: BLE001 — a read never aborts
                logger.warning(
                    "[verification] the progress view could not be read "
                    "through %s: %s", reader, exc,
                )
                row = None
            if isinstance(row, dict) and isinstance(
                row.get("progress_state"), dict
            ):
                stored = row["progress_state"]
                break
        if stored is None:
            logger.warning(
                "[verification] the re-run of %s landed but there is no "
                "progress view to move it in; the view is left as it is",
                vp_id,
            )
            return

        buckets: Dict[str, List[str]] = {}
        for name in (BUCKET_COMPLETED, BUCKET_FAILED, BUCKET_SKIPPED):
            buckets[name] = [
                str(item) for item in (stored.get(name) or [])
                if str(item) != vp_id
            ]
        bucket = bucket_for_status(status, vp_id=vp_id)
        if bucket in buckets:
            buckets[bucket].append(vp_id)
        try:
            repo.update_progress_state(
                plan_id,
                stored.get("current_vp"),
                buckets[BUCKET_COMPLETED],
                buckets[BUCKET_FAILED],
                buckets[BUCKET_SKIPPED],
            )
        except Exception as exc:  # noqa: BLE001 — a refused write is logged
            logger.warning(
                "[verification] the re-run of %s could not be moved in the "
                "progress view: %s", vp_id, exc,
            )

    # -----------------------------------------------------------------------
    # The round's own evidence, checked against itself (2026-10-26)
    # -----------------------------------------------------------------------
    #
    # The rationale is at the top of the module: the 02:25 round refused
    # twelve requests on an address it was simultaneously being served
    # on, and the framework believed both halves.  The check below is
    # what the round owes itself before it writes anything down.
    #
    # The rule is deliberately narrow, because the failure mode it
    # guards against is the opposite one: a real defect must never be
    # re-read as "the environment got in the way".  A point qualifies
    # only when
    #
    #   * its own evidence says the transport never reached the service
    #     (a refused connection, a name that does not resolve, a socket
    #     that died — a timeout is excluded, as everywhere else), and
    #   * the round has evidence of that **same address** being served
    #     in the same round.
    #
    # A qualified point is not a failure and not a pass: it is
    # ``invalid_env``, and it gets one more look before the report is
    # built.  What the second look says is what lands.

    def _vps_by_id(self, plan_data: dict) -> Dict[str, dict]:
        """The round's verification points, by id.

        The plan's own points come first — they are what the round was
        asked to verify — and the executor's copy fills the gaps.
        """
        by_id: Dict[str, dict] = {}
        for vp in (plan_data or {}).get("verification_points", []) or []:
            if isinstance(vp, dict) and vp.get("id"):
                by_id[str(vp["id"])] = vp
        for vp_id, vp in (getattr(self, "_executor_vps_by_id", None) or {}).items():
            by_id.setdefault(str(vp_id), vp)
        return by_id

    def _collect_served_addresses(
        self, plan_data: dict, execution_results: dict,
    ) -> Dict[str, Dict[str, Any]]:
        """The addresses the round has evidence of being **served**.

        Three kinds of witness, in the order they are trusted:

          * a result carrying a ``status_code`` — a response came back,
            whatever it said (a 500 proves the service was up just as
            well as a 200 does);
          * a PASSED point whose own declaration names the address it
            drove — the ``ui_validation`` case, where the sub-agent
            drove a browser and the evidence it leaves behind carries
            no status code of its own.  The verdict is what counts here,
            not the round-level rewrite that may have replaced it (see
            :func:`_is_passed_result`);
          * the round's own probe records — the health URL the round
            asked, which answers on the very address that refused the
            verification point.

        Keyed by origin, because that is what a refusal and a success
        have to agree about.
        """
        served: Dict[str, Dict[str, Any]] = {}

        def _remember(url: str, witness: Dict[str, Any]) -> None:
            origin = _url_origin(url)
            if not origin:
                return
            served.setdefault(origin, dict(witness, url=url))

        results = execution_results.get("execution_results") or []

        for result in results:
            if not isinstance(result, dict):
                continue
            evidence = _result_evidence(result)
            if evidence.get("status_code") is None:
                continue
            url = _evidence_url(evidence)
            if not url:
                continue
            _remember(url, {
                "vp_id": str(result.get("id")),
                "kind": "response",
                "status_code": evidence.get("status_code"),
            })

        vps_by_id = self._vps_by_id(plan_data)
        for result in results:
            if not isinstance(result, dict):
                continue
            if not _is_passed_result(result):
                continue
            url = _vp_url(vps_by_id.get(str(result.get("id"))))
            if not url:
                continue
            _remember(url, {
                "vp_id": str(result.get("id")),
                "kind": "passed_point",
            })

        for key, record in (
            getattr(self, "_service_self_check_records", None) or {}
        ).items():
            if not isinstance(record, dict):
                continue
            if record.get("status_code") is None:
                continue
            url = str(record.get("url") or "")
            if not url:
                continue
            name = key[0] if isinstance(key, tuple) else str(key)
            _remember(url, {
                "vp_id": f"service:{name}",
                "kind": "probe",
                "status_code": record.get("status_code"),
            })
        return served

    def _collect_refused_addresses(
        self, execution_results: dict,
    ) -> Dict[str, Dict[str, Any]]:
        """The addresses the round has evidence of being **refused**.

        A result qualifies when it is a verdict about the point (not
        ``PASSED``) and when its own evidence says the transport never
        reached the service.

        A result that carries a ``status_code`` never qualifies: a
        response came back, which means the transport *did* reach the
        service and the assertions decided.  That is the same rule the
        classification layer uses, and for the same reason — the two
        halves have to agree.
        """
        refused: Dict[str, Dict[str, Any]] = {}
        for result in execution_results.get("execution_results") or []:
            if not isinstance(result, dict):
                continue
            if str(result.get("status") or "") not in ("FAILED", "BLOCKED"):
                continue
            if not _result_is_connection_failure(result):
                continue
            evidence = _result_evidence(result)
            url = _evidence_url(evidence)
            if not url:
                continue
            origin = _url_origin(url)
            if not origin:
                continue
            entry = refused.setdefault(origin, {"url": url, "vp_ids": []})
            vp_id = str(result.get("id"))
            if vp_id and vp_id not in entry["vp_ids"]:
                entry["vp_ids"].append(vp_id)
        return refused

    def _detect_round_evidence_conflicts(
        self, plan_data: dict, execution_results: dict,
    ) -> List[Dict[str, Any]]:
        """The places where the round's own evidence contradicts itself.

        Two kinds, and both are the round disagreeing with itself:

          * one conflict per address: the address that was refused, the
            points that were refused on it, and the point that was
            served on it; and
          * the handovers the dispatch saw — the instance serving an
            address changed hands while a point was being verified, so
            the answer that point got belongs to nobody the round can
            name.

        A third joins them (2026-10-26): the round's **instance epoch**
        moved — the instance behind the round's own address changed
        hands between two dispatches — so the points answered under the
        old epoch were answered by somebody the round cannot name.  It
        is the same contradiction, seen from the round's side instead of
        the point's.

        All of them are contradictions of the same kind, so all of them
        are handled by the same rule: the point is not a verdict about
        the product, and it gets the round's one second look.
        """
        served = self._collect_served_addresses(plan_data, execution_results)
        refused = self._collect_refused_addresses(execution_results)
        conflicts: List[Dict[str, Any]] = []
        for origin, entry in refused.items():
            witness = served.get(origin)
            if not witness:
                continue
            conflicts.append({
                "url": entry["url"],
                "origin": origin,
                "failed_vps": sorted(entry["vp_ids"]),
                "succeeded_vp": witness.get("vp_id"),
                "witness": witness,
            })
        conflicts.extend(self._handover_conflicts())
        conflicts.extend(self._epoch_conflicts())
        return conflicts

    def _reconcile_round_evidence_conflicts(
        self, plan_data: dict, execution_results: dict,
    ) -> dict:
        """Check the round's evidence against itself, and act on it.

        The contradicted points are marked ``invalid_env`` — a status
        that says one thing: this is not about the product — and they
        get **one** more look: the service is re-ensured, probed, and
        the point is run again by the round's own dispatcher, under the
        same criteria as the first attempt.  What the second look says
        is what lands; a failure that survives it may be written down as
        a failure, and a refusal that survives it is still a refusal —
        it stays ``invalid_env`` and the round says the environment
        blocked it.

        At most once per round: a second look at the same evidence buys
        nothing but cost.
        """
        if getattr(self, "_round_evidence_reconciled", False):
            return execution_results

        conflicts = self._detect_round_evidence_conflicts(
            plan_data, execution_results,
        )
        if not conflicts:
            return execution_results
        self._round_evidence_reconciled = True

        for conflict in conflicts:
            if str(conflict.get("kind") or "") == "instance_handover":
                before = conflict.get(SERVING_BEFORE_FIELD) or {}
                after = conflict.get(SERVING_AFTER_FIELD) or {}
                logger.warning(
                    "[verification] the instance serving %s changed hands "
                    "while %s was being verified (boot %s before, boot %s "
                    "after); the answer is not a verdict about the product",
                    conflict.get("origin") or conflict.get("url") or "the address",
                    ", ".join(conflict.get("failed_vps") or []),
                    before.get("boot_id") or "?",
                    after.get("boot_id") or "?",
                )
            elif str(conflict.get("kind") or "") == EPOCH_CHANGED_CONFLICT_KIND:
                before = conflict.get("epoch_before") or {}
                after = conflict.get("epoch_after") or {}
                logger.warning(
                    "[verification] the round's instance epoch moved "
                    "(boot %s before, boot %s after); the answers obtained "
                    "under the old epoch are not verdicts about the product",
                    before.get("boot_id") or "?",
                    after.get("boot_id") or "?",
                )
            else:
                logger.warning(
                    "[verification] the round's own evidence contradicts itself "
                    "on %s: %s was refused there while %s was served; the "
                    "refusal is not a verdict about the product",
                    conflict.get("origin"),
                    ", ".join(conflict.get("failed_vps") or []),
                    conflict.get("succeeded_vp"),
                )
            self._safe_log_freshness_event(
                "__round__",
                ROUND_EVIDENCE_CONFLICT_EVENT,
                {
                    "plan_id": self.plan_dir.name,
                    "round": self._current_round,
                    "kind": conflict.get("kind"),
                    "url": conflict.get("url"),
                    "origin": conflict.get("origin"),
                    "failed_vps": conflict.get("failed_vps"),
                    "succeeded_vp": conflict.get("succeeded_vp"),
                    "witness": conflict.get("witness"),
                    SERVING_BEFORE_FIELD: conflict.get(SERVING_BEFORE_FIELD),
                    SERVING_AFTER_FIELD: conflict.get(SERVING_AFTER_FIELD),
                },
            )

        conflicted_ids = self._mark_invalid_env_results(
            execution_results, conflicts,
        )
        if not conflicted_ids:
            return execution_results

        healthy = self._ensure_and_probe_blocked_services(
            plan_data, conflicted_ids,
        )
        if not healthy:
            self._mark_round_environment_blocked(
                ", ".join(conflicted_ids),
                error=(
                    "the service was still unreachable after the round's "
                    "one re-ensure; the contradicted points stay invalid_env"
                ),
            )
            self._write_environment_blocked_event()
            self._save_execution_results(execution_results)
            return execution_results

        rerun = self._dispatch_vps_again(conflicted_ids)
        if not rerun:
            # There was no dispatcher to give the points a second look
            # with.  The round therefore still does not know what
            # happened to them, and it says so.
            self._mark_round_environment_blocked(
                ", ".join(conflicted_ids),
                error=(
                    "the round had no dispatcher to give the contradicted "
                    "points a second look with"
                ),
            )
            self._write_environment_blocked_event()
            self._save_execution_results(execution_results)
            return execution_results

        still_invalid = self._merge_conflict_rerun_results(
            execution_results, rerun, conflicted_ids,
        )
        if still_invalid:
            self._mark_round_environment_blocked(
                ", ".join(still_invalid),
                error=(
                    "the service was reachable again, but the re-run still "
                    "could not produce an answer that belongs to the "
                    "instance this round started"
                ),
            )
            self._write_environment_blocked_event()
        self._save_execution_results(execution_results)
        return execution_results

    def _mark_invalid_env_results(
        self, execution_results: dict, conflicts: List[Dict[str, Any]],
    ) -> List[str]:
        """Mark the contradicted points ``invalid_env``.

        Returns the ids that were marked.
        """
        by_vp: Dict[str, Dict[str, Any]] = {}
        for conflict in conflicts:
            for vp_id in conflict.get("failed_vps") or []:
                by_vp[str(vp_id)] = conflict

        results = execution_results.get("execution_results") or []
        marked: List[str] = []
        for index, result in enumerate(results):
            if not isinstance(result, dict):
                continue
            vp_id = str(result.get("id"))
            conflict = by_vp.get(vp_id)
            if conflict is None:
                continue
            if str(result.get("status") or "") == INVALID_ENV:
                # Already marked — the round's own reconciliation wrote
                # the marker once.  It is not written twice, but the
                # point still counts as contradicted: it gets the
                # round's one second look like every other.
                marked.append(vp_id)
                continue
            results[index] = self._mark_invalid_env(result, conflict)
            marked.append(vp_id)
        return sorted(set(marked))

    @staticmethod
    def _mark_invalid_env(
        result: Dict[str, Any], conflict: Dict[str, Any],
    ) -> Dict[str, Any]:
        """One contradicted point → the entry that says so.

        The status is the point of the marker: ``invalid_env`` is not a
        failure and not a pass, it is "the round's own evidence
        contradicts this one".  Everything else about the entry is kept
        — the refusal, the address, the point that was served on it — so
        that a reader can check the claim instead of taking it.
        """
        evidence = _result_evidence(result)
        new_evidence = dict(evidence)
        original_code = (
            evidence.get("reason_code") or evidence.get("error_kind")
        )
        if original_code and "original_reason_code" not in new_evidence:
            # The per-point code is kept under its own name — a round
            # that was blocked as a whole already put one there, and it
            # says more than the round's own code does.
            new_evidence["original_reason_code"] = original_code
        new_evidence["reason_code"] = INVALID_ENV
        new_evidence["invalid_env"] = True
        new_evidence["evidence_conflict"] = conflict
        if not new_evidence.get("url"):
            new_evidence["url"] = conflict.get("url") or ""

        original_status = result.get("status")
        if original_status != INVALID_ENV:
            new_evidence["original_status"] = original_status

        actual = _invalid_env_message(conflict)
        original_result = str(result.get("actual_result") or "").strip()
        if original_result:
            actual = f"{actual}\n(original: {original_result})"

        marked = {
            "id": result.get("id"),
            "status": INVALID_ENV,
            "actual_result": actual,
            "evidence": json.dumps(new_evidence, ensure_ascii=False),
        }
        reasons = result.get("reasons")
        if reasons:
            marked["reasons"] = list(reasons)
        return marked

    def _merge_conflict_rerun_results(
        self, execution_results: dict, rerun: Dict[str, Dict[str, Any]],
        conflicted_ids: List[str],
    ) -> List[str]:
        """Fold the second look's verdicts into the round's results.

        A verdict that is about the **product** replaces the entry — the
        second look is the one that counts.  A verdict that is about the
        **plumbing** (the service was still not there) leaves the entry
        where it is: ``invalid_env``, because a second refusal does not
        make the first one a product defect.

        A second look that found the address in **another pair of hands**
        is the plumbing case too: the answer still cannot be attributed
        to the instance the round started, so the point stays
        ``invalid_env`` — it is not a verdict about the product, and it
        is not one about the product just because the look was repeated.

        Returns the ids that are still ``invalid_env``.
        """
        results = execution_results.get("execution_results") or []
        positions = {
            str(result.get("id")): index
            for index, result in enumerate(results)
            if isinstance(result, dict)
        }
        vps_by_id = {
            str(vp.get("id")): vp
            for vp in (getattr(self, "_executor_vps_by_id", None) or {}).values()
        }
        still_invalid: List[str] = []
        still_handover: List[str] = []
        for vp_id, verdict in rerun.items():
            new_result = self._project_verdict_to_result(
                vp_id, verdict, vps_by_id.get(vp_id),
            )
            if _result_serving_handover(new_result):
                # The second look found the address in another pair of
                # hands.  The answer still cannot be attributed, so the
                # point stays ``invalid_env``.
                still_handover.append(vp_id)
                still_invalid.append(vp_id)
                continue
            if (
                _is_environment_blocked_result(new_result)
                or _result_is_connection_failure(new_result)
            ):
                # The second look found the service still not there.  A
                # second refusal does not make the first one a product
                # defect, so the point stays ``invalid_env``.
                still_invalid.append(vp_id)
                continue
            index = positions.get(vp_id)
            if index is None:
                continue
            results[index] = new_result
        if still_handover:
            logger.warning(
                "[verification] the second look found the address in another "
                "pair of hands for %s; they stay %s",
                ", ".join(sorted(still_handover)), INVALID_ENV,
            )
        still_refused = sorted(set(still_invalid) - set(still_handover))
        if still_refused:
            logger.warning(
                "[verification] the second look could still not reach the "
                "service for %s; they stay %s",
                ", ".join(still_refused), INVALID_ENV,
            )
        return sorted(set(still_invalid))

    def _project_verdict_to_result(
        self, vp_id: str, verdict: dict, vp: Optional[dict] = None,
    ) -> Dict[str, Any]:
        """One executor verdict → the legacy ``execution_results`` entry."""
        status = verdict.get("status", "FAILED")
        actual_result = verdict.get("actual_result")
        if actual_result is None or actual_result == "":
            reasons = verdict.get("reasons", []) or []
            if isinstance(reasons, list):
                actual_result = "\n".join(str(reason) for reason in reasons)
            else:
                actual_result = str(reasons)
        evidence = verdict.get("evidence", "")
        if not isinstance(evidence, str):
            evidence = json.dumps(evidence, ensure_ascii=False)
        evidence = self._enrich_evidence_with_address(str(vp_id), evidence, vp)
        entry = {
            "id": vp_id,
            "status": status,
            "actual_result": actual_result,
            "evidence": evidence,
        }
        # 2026-11-02: the machine-written set of failing cases travels
        # with the entry, so the report and the artifact say the same
        # thing about which cases failed.
        #
        # 2026-10-29 (VP-030, R0): the **payload** travels as its own
        # field, so the failure's identity can be computed from it
        # instead of from the prose around it.  The prose is rewritten
        # every round; the payload is not.  The payload is the grader's
        # own list (``assertions_failed`` in the evidence); when the
        # grader named no assertions there is no payload, and the
        # machine-written failing-case ids the gate produced keep the
        # field — one field, one meaning: the machine-written identity
        # of what failed.
        failed = _failed_assertions_of(verdict)
        if failed:
            entry["failed_assertions"] = list(failed)
        else:
            failed_cases = verdict.get("failed_assertions")
            if isinstance(failed_cases, (list, tuple)) and failed_cases:
                entry["failed_assertions"] = [
                    str(item) for item in failed_cases if str(item).strip()
                ]
        return entry

    def _attach_machine_written_failed_cases(
        self, vp_id: str, result: Dict[str, Any],
    ) -> None:
        """Attach the machine-written failing set to a result dict.

        2026-11-06（VP-015 根因 · 层五配套）：框架在重建一个卡死判决时，
        把失败的 checkpoint id 写进了 ``vp_artifacts/<vp>/failure.json``
        —— 那是**机器写出的**集合，不是任何人转述的散文。这条路把它带回
        结果字典，于是它能一路走到报告条目，成为失败指纹的输入。

        只在没有别的来源时补：条目自己带的 ``failed_assertions`` 优先。
        """
        existing = result.get("failed_assertions")
        if isinstance(existing, (list, tuple)) and existing:
            return
        ids = self._machine_written_failed_cases(vp_id)
        if ids:
            result["failed_assertions"] = ids

    def _machine_written_failed_cases(self, vp_id: str) -> List[str]:
        """The failing set the framework wrote down for this VP.

        Read from ``vp_artifacts/<vp>/failure.json``.  A missing or
        unreadable file yields no ids — the caller then falls back to the
        legacy fingerprint, which is worse but never wrong.
        """
        plan_dir = getattr(self, "plan_dir", None)
        if plan_dir is None or not vp_id:
            return []
        path = Path(plan_dir) / "vp_artifacts" / str(vp_id) / "failure.json"
        try:
            payload = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return []
        if not isinstance(payload, dict):
            return []
        failed = payload.get("failed_cases")
        if not isinstance(failed, (list, tuple)):
            return []
        return sorted({
            str(item).strip() for item in failed if str(item).strip()
        })

    def _save_execution_results(self, execution_results: dict) -> None:
        """Write the round's results back to SQLite — best effort.

        The report is built from the dict in memory, so this is not on
        the critical path; it is here so a reader that comes along
        later (the next round's resume, the bridge UI) sees the same
        results the report was built from.
        """
        # ``getattr`` for the same reason as elsewhere in this module: an
        # orchestrator built without ``__init__`` has no repository, and
        # "no repository" means "nothing to write to".
        if getattr(self, "verif_repo", None) is None:
            return
        try:
            self.verif_repo.save_execution_results(
                self.plan_dir.name, execution_results,
            )
        except Exception:  # noqa: BLE001 — a write failure is not a
            # reason to fail the round
            pass

    # ------------------------------------------------------------------
    # api_test — the service guard
    # ------------------------------------------------------------------

    def _declared_services_for_vp(self, vp: dict) -> Dict[str, Any]:
        """The declared services this ``api_test`` VP depends on.

        Two independent ways a VP names a service, and both are read:
        the ``uses_services`` names the plan declares, and the port in
        the request URL.  The second one matters because the URL is
        where the port survives — a VP that names its service correctly
        carries the ``{{svc.<name>.url}}`` placeholder, which the
        dispatcher has already resolved by the time the VP gets here.
        """
        declarations = getattr(self, "_service_declarations", {}) or {}
        if not declarations:
            return {}

        wanted: Dict[str, Any] = {}
        uses = vp.get("uses_services")
        if isinstance(uses, list):
            for name in uses:
                key = str(name).strip()
                decl = declarations.get(key) or declarations.get(key.lower())
                if decl is not None:
                    wanted[str(decl.name)] = decl

        port = _port_from_url(str(((vp.get("request") or {}).get("url")) or ""))
        if port is not None:
            for decl in declarations.values():
                try:
                    declared_port = int(getattr(decl, "port", 0) or 0)
                except (TypeError, ValueError):
                    continue
                if declared_port == port:
                    wanted[str(decl.name)] = decl
        return wanted

    @staticmethod
    def _declared_port(decl: Any) -> int:
        """The port a declaration names, or 0 when it names none."""
        try:
            return int(getattr(decl, "port", 0) or 0)
        except (TypeError, ValueError):
            return 0

    @staticmethod
    def _declared_service_is_usable(decl: Any) -> bool:
        """Whether the declared service is there to be asked.

        Two questions, and both have to pass: is something listening on
        the port, and does the service answer the health endpoint the
        plan declared?  A process that holds the port while its data
        plane is dead is exactly the 2026-09-23 failure this area
        exists for — the port answers, the endpoint does not.
        """
        from service_freshness import probe_port

        port = Orchestrator._declared_port(decl)
        if port <= 0:
            return False
        try:
            probe = probe_port(port)
        except Exception:  # noqa: BLE001 - a probe never raises
            return False
        if not probe.listening:
            return False
        health_url = str(getattr(decl, "health_url", "") or "")
        if not health_url:
            return True
        return _health_endpoint_answers(health_url)

    def _ensure_api_test_services(self, vp: dict) -> Tuple[List[int], str]:
        """Make sure the services this VP declares are up before it asks.

        The round-start preflight starts the declared services **once**,
        at the beginning of the round.  A service that dies half-way
        through the round is then left to the VPs that need it: the
        first one to arrive finds a dead port and every api_test after
        it finds the same dead port.

        So the check happens here, immediately before the request: a
        service that is not answering is started with its own declared
        ``start_cmd`` (:func:`service_manager.ensure_services`), and
        only a service that is still not answering afterwards blocks
        the point.

        Returns ``(blocked_ports, detail)``.  ``blocked_ports`` is
        empty when every declared service is usable; ``detail`` says
        why the ones that are not could not be brought up.
        """
        declarations = self._declared_services_for_vp(vp)
        if not declarations:
            return [], ""

        unusable = [
            decl for decl in declarations.values()
            if not self._declared_service_is_usable(decl)
        ]
        if not unusable:
            return [], ""

        try:
            from service_manager import ensure_services

            runtime_map = ensure_services(
                self.project_dir,
                declarations,
                round_number=getattr(self, "_current_round", 0) or 0,
            )
        except Exception as exc:  # noqa: BLE001 - a guard never raises
            ports = sorted({
                self._declared_port(decl) for decl in unusable
            } - {0})
            return ports, (
                f"could not start the declared service(s): "
                f"{type(exc).__name__}: {exc}"
            )

        still: List[Any] = []
        details: List[str] = []
        for decl in declarations.values():
            runtime = (runtime_map.runtimes or {}).get(str(decl.name))
            if runtime is not None and getattr(runtime, "ready", False):
                # ``service_manager`` called it ready, and it only does
                # that after the declared health endpoint answered — so
                # it has already answered the question this guard is
                # asking.  Asking again would turn a slow service into a
                # false BLOCKED.
                continue
            if self._declared_service_is_usable(decl):
                continue
            still.append(decl)
            why = (getattr(runtime, "detail", "") or "") or "not ready"
            details.append(f"port {getattr(decl, 'port', '?')}: {why}")
        if not still:
            return [], ""

        return sorted({
            self._declared_port(decl) for decl in still
        } - {0}), "; ".join(details)

    def _build_api_test_blocked_verdict(
        self, vp_id: str, ports: List[int], detail: str,
    ) -> dict:
        """A BLOCKED verdict for an api_test whose service never came up.

        The envelope is the one the round-start preflight already uses
        (:meth:`_build_service_freshness_blocked_verdict`), so a reader
        sees the same shape whichever gate blocked the point.  Two
        things are added, and both of them are what makes this gate's
        verdict actionable instead of a dead end:

        * the machine-readable ``signal``, so the failure is classified
          by rule rather than by whoever reads the log;
        * the class, which is ``infra`` — the environment failed, so
          the attempt is worth another try and does **not** count
          against the same-cause threshold.

        2026-10-24 (repair-r3-16): the body now lives in
        :meth:`_build_service_gate_blocked_verdict`, which the
        round-start gate uses too — one shape for "the service was not
        reachable", whichever gate noticed.
        """
        verdict = self._build_service_gate_blocked_verdict(
            vp_id, ports, detail,
        )
        verdict["actual_result"] = (
            f"service not ready on port(s) {ports}: "
            f"{detail or 'no listener'}; the api_test request was not "
            f"sent — the environment was not reachable, so no assertion "
            f"ran and the deliverable is not implicated."
        )
        return verdict

    # ------------------------------------------------------------------
    # The service gate — recoverable, and diagnosable when it blocks
    # ------------------------------------------------------------------

    def _build_service_gate_blocked_verdict(
        self, vp_id: str, ports: List[int], detail: str,
    ) -> dict:
        """A BLOCKED verdict for a service that is still unreachable.

        Same envelope as the other gates, plus the two things that make
        it actionable rather than a dead end:

        * ``signal`` — the machine-readable marker the four-class triage
          reads (``service_not_ready`` → infra): the environment
          failed, so the attempt is worth retrying and does **not**
          count against the same-cause threshold;
        * ``service_detail`` — the diagnosis the service manager
          already produced (exit code, first error, log tail).  A
          verdict that carries only a port number leaves the next round
          with nothing to act on, which is exactly how this failed five
          rounds in a row.
        """
        from verification.failure_triage import INFRA, SOURCE_DETERMINISTIC

        verdict = self._build_service_freshness_blocked_verdict(vp_id, ports)
        evidence = verdict.get("evidence")
        if not isinstance(evidence, dict):
            evidence = {}
        evidence["signal"] = API_TEST_SERVICE_NOT_READY_SIGNAL
        evidence["blocked_ports"] = list(ports)
        if detail:
            evidence["service_detail"] = detail
        verdict["evidence"] = evidence
        verdict["actual_result"] = (
            f"service not ready on port(s) {ports} after a recovery "
            f"attempt: {detail or 'no listener'}; the environment was "
            f"not reachable, so no assertion ran and the deliverable is "
            f"not implicated."
        )
        verdict["failure_class"] = INFRA
        verdict["failure_class_source"] = SOURCE_DETERMINISTIC
        return verdict

    def _vp_service_ports(self, vp: dict) -> set:
        """The ports a VP touches.

        Two sources, and both are needed:

        * the ports in the VP's own text — the legacy path, where the
          preflight scraped the ports out of the command text;
        * the ports of the declared services the VP names.  A VP that
          uses the declaration carries a ``{{svc.<name>.url}}``
          placeholder instead of a literal port, so the declaration
          table is the only place its port survives.
        """
        from service_freshness import extract_service_ports

        ports = set(extract_service_ports(
            {"verification_points": [vp]}, self.project_dir,
        ))
        uses = vp.get("uses_services")
        if isinstance(uses, list):
            for name in uses:
                key = str(name).strip()
                decl = (
                    self._service_declarations.get(key)
                    or self._service_declarations.get(key.lower())
                )
                if decl is not None:
                    ports.add(self._declared_port(decl))
        return ports

    def _service_gate_verdict(self, vp: dict) -> Optional[dict]:
        """The round-start service gate, asked per VP — and asked again.

        2026-10-24 (repair-r3-16).  The gate used to be a **one-shot
        decision**: the round-start preflight tried to bring the plan's
        declared services up once, and whatever it concluded at that
        instant became the verdict of every VP that touched the port —
        for the whole round, with no second attempt.

        That is what made VP-001 fail five rounds in a row with
        ``blocked_ports`` and not one assertion executed: the service
        was slow to start, the preflight gave up on it, and the VPs
        inherited the give-up instead of trying themselves.

        So the gate tries **again** before it blocks:

          * the service may already be up — the preflight looked before
            the service finished starting;
          * otherwise the declared service is started once more, and
            the VPs that arrive together share that one attempt (see
            :meth:`_recover_service_port`).

        Only a service that is still unreachable after the recovery
        blocks the VP — and then the verdict says **why**: the
        machine-readable ``signal`` the four-class triage reads
        (``service_not_ready`` → infra → retry, do not count) and the
        diagnosis the service manager already produced.

        Returns the BLOCKED verdict, or ``None`` when the VP may run.
        """
        if not self._blocked_service_ports:
            return None

        vp_id = str(vp.get("id", "unknown"))
        blocked = sorted(
            self._vp_service_ports(vp) & self._blocked_service_ports
        )
        if not blocked:
            return None

        still_blocked, detail = self._recover_blocked_service_ports(
            vp, blocked,
        )
        if not still_blocked:
            # The service came up on the retry: the VP runs, and its own
            # request and assertions decide the verdict.
            self._safe_log_freshness_event(
                vp_id, "service_gate_recovered", {"ports": blocked},
            )
            return None

        self._safe_log_freshness_event(
            vp_id, "service_freshness_blocked",
            {"ports": still_blocked, "detail": detail},
        )
        return self._build_service_gate_blocked_verdict(
            vp_id, still_blocked, detail,
        )

    def _recover_blocked_service_ports(
        self, vp: dict, ports: List[int],
    ) -> Tuple[List[int], str]:
        """Try once more to bring the blocked ports up.

        One attempt per port per round, shared by every VP that needs
        it: a round has a dozen VPs pointing at the same declared
        service, and a dozen start attempts do not make a service come
        up — they make a dozen copies fight over the port, and the
        losers of that fight are the ones whose start command exits with
        EADDRINUSE.

        Returns ``(still_blocked, detail)``.
        """
        still: List[int] = []
        details: List[str] = []
        for port in sorted(ports):
            recovered, detail = self._recover_service_port(port)
            if recovered:
                continue
            still.append(port)
            if detail:
                details.append(f"port {port}: {detail}")
        return still, "; ".join(details)

    def _service_recovery_lock_for(self, port: int) -> threading.Lock:
        """The lock that serialises this round's recovery of one port."""
        with self._service_recovery_guard:
            lock = self._service_recovery_locks.get(port)
            if lock is None:
                lock = threading.Lock()
                self._service_recovery_locks[port] = lock
            return lock

    def _recover_service_port(self, port: int) -> Tuple[bool, str]:
        """Bring one port up — at most once per round.

        The lock is what makes "at most once" true: the first caller
        starts the service, every other caller waits for that attempt
        and then reads its outcome instead of starting a second copy.
        """
        with self._service_recovery_lock_for(port):
            outcome = self._service_recovery_outcomes.get(port)
            if outcome is not None:
                return outcome, self._blocked_service_details.get(port, "")

            declarations = {
                name: decl
                for name, decl in self._service_declarations.items()
                if self._declared_port(decl) == port
            }
            if not declarations:
                # A port this plan never declared (the legacy
                # scrape-the-command path): there is no start command to
                # retry with, so the preflight's verdict stands.
                self._service_recovery_outcomes[port] = False
                return False, self._blocked_service_details.get(port, "")

            # The service may have finished starting after the preflight
            # looked.  Ask it before starting anything: a service that
            # is already up must not be restarted by its own gate.
            for decl in declarations.values():
                if self._declared_service_is_usable(decl):
                    self._service_recovery_outcomes[port] = True
                    self._blocked_service_ports.discard(port)
                    self._blocked_service_details.pop(port, None)
                    return True, ""

            try:
                from service_manager import ensure_services

                runtime_map = ensure_services(
                    self.project_dir, declarations,
                    round_number=getattr(self, "_current_round", 0) or 0,
                )
            except Exception as exc:  # noqa: BLE001 - a guard never raises
                detail = (
                    f"could not start the declared service(s): "
                    f"{type(exc).__name__}: {exc}"
                )
                self._service_recovery_outcomes[port] = False
                self._blocked_service_details[port] = detail
                return False, detail

            detail = ""
            ready = False
            for decl in declarations.values():
                runtime = (runtime_map.runtimes or {}).get(str(decl.name))
                if runtime is not None and getattr(runtime, "ready", False):
                    ready = True
                    break
                if runtime is not None:
                    detail = getattr(runtime, "detail", "") or detail
            if not ready:
                # The manager only calls a service ready after its
                # health endpoint answered, but ask the service directly
                # before giving up — the port may have come up between
                # the manager's check and this one.
                for decl in declarations.values():
                    if self._declared_service_is_usable(decl):
                        ready = True
                        break

            if ready:
                self._service_recovery_outcomes[port] = True
                self._blocked_service_ports.discard(port)
                self._blocked_service_details.pop(port, None)
                return True, ""

            detail = detail or "not ready"
            self._service_recovery_outcomes[port] = False
            self._blocked_service_details[port] = detail
            return False, detail

    @staticmethod
    def _classify_api_test_verdict(verdict: dict, result: Any) -> None:
        """Classify a verdict the runner produced, in place.

        A verdict that carries a ``signal`` never reached the service,
        so the failure belongs to the environment.  The class comes
        from :func:`verification.failure_triage.classify_deterministic`
        — a rule, not a guess — and the source says the class was
        decided by that rule rather than assumed.
        """
        evidence = getattr(result, "evidence", None) or {}
        signal = evidence.get("signal")
        if not signal:
            return
        from verification.failure_triage import (
            SOURCE_DETERMINISTIC,
            classify_deterministic,
        )

        failure_class = classify_deterministic(
            signal, str(evidence.get("error") or ""),
        )
        if not failure_class:
            return
        verdict["failure_class"] = failure_class
        verdict["failure_class_source"] = SOURCE_DETERMINISTIC

    @staticmethod
    def _classify_full_ci_verdict(verdict: dict, result: Any) -> None:
        """Classify a whole-repo gate verdict, in place.

        The same shape as :meth:`_classify_api_test_verdict`, and for
        the same reason: the gate's exit code is a **machine-readable
        fact**, and the four-class triage decides it by rule.

        2026-10-31 (VP-020): the ``full_ci`` path used to hand the
        classifier nothing at all.  The runner's timeout reason is
        Chinese ("超时：3600s 内没有跑完") and the text fallback table
        carried only English markers, so a run that was killed by the
        framework's own budget was filed as ``deliverable_defect`` /
        ``defaulted`` — the class that counts against the same-cause
        threshold and that becomes a repair task.  The gate was killed
        before it had finished; the delivery was never judged.

        The class comes from :func:`verification.failure_triage.
        classify_deterministic`, so the source says the class was
        decided by that rule rather than assumed.
        """
        evidence = getattr(result, "evidence", None) or {}
        signal = evidence.get("signal")
        if not signal:
            return
        from verification.failure_triage import (
            SOURCE_DETERMINISTIC,
            classify_deterministic,
        )

        failure_class = classify_deterministic(
            signal, str(evidence.get("error") or ""),
        )
        if not failure_class:
            return
        verdict["failure_class"] = failure_class
        verdict["failure_class_source"] = SOURCE_DETERMINISTIC

    def _record_verifier_provenance(
        self, vp_id: str, source: Dict[str, Any],
    ) -> None:
        """Write "which copy judged this" where it cannot be lost.

        2026-11-06 (round 4): the ``full_ci_executed`` event carried no
        ``verifier_source`` and ``vp_artifacts/VP-015/`` did not exist, so
        the round left **no** disk evidence of which copy graded it — and
        the next round could not tell "which file judged me" from "what
        did it say".  That is the layer this accident was most expensive
        at: the framework could not answer whether it was running the code
        that had been fixed.

        Two places already carry the answer, and both can be missing: the
        round log is one file per round and may not be open when the event
        fires, and the artifact is only written once the runner has
        decided it has something to say.  The plan's durable audit trail
        (``logs/audit_events.jsonl``) depends on neither, so the answer
        goes there too.

        Never raises: an audit trail that cannot be written is a fact
        about the round, not a failure of the round.
        """
        try:
            from verification_persistence import write_audit_event

            write_audit_event(
                self.plan_dir,
                vp_id,
                "verifier_provenance_recorded",
                {"verifier_source": dict(source)},
            )
        except Exception:  # noqa: BLE001 - provenance never fails a round
            logger.debug(
                "[ci_runner] could not record the verifier provenance for %s",
                vp_id, exc_info=True,
            )

    def _run_full_ci_vp(self, vp: dict) -> dict:
        """Grade a ``full_ci`` VP without an LLM (2026-09-18, D2).

        The Phase-2 sibling of :meth:`_run_api_test_vp`: the framework
        runs the repo's CI entry and the exit code decides. Same reason
        for being LLM-free — the verdict must be a pure function of a
        declared input, so it is reproducible across rounds, and nothing
        about it rests on a sub-agent's self-report.

        Runs on the executor's thread pool. A whole-repo gate is the one
        command in the system allowed to take tens of minutes; it is
        bounded by the VP's own ``ci_timeout_seconds`` — read as a
        **floor**, because the declared number can be smaller than the
        gate's own cost (7200 s default, 2026-10-31) — and is killed at
        that ceiling rather than left to eat the round.

        Which copy of the runner grades the gate is **not** left to
        ``sys.path``: 2026-11-05 a round graded a gate with the
        harness' own (unfixed) copy of ``verification_ci_runner`` while
        the tree under test carried the fixed one, and the two rounds
        failed byte-for-byte the same way.  The loader picks the tree
        under test's copy and reloads it every round, and the verdict
        carries where it came from.

        Never raises — :func:`verification_ci_runner.run_ci_verification`
        turns every failure mode into a FAILED verdict carrying its reason.

        2026-11-04: the runner is loaded **from the project's tree**
        (:func:`verification_ci_runner_loader.load_ci_runner`), not
        imported by name.  A flat import resolved to whichever checkout
        the long-running server had been started in, so the round graded
        a tree it was not about.

        The round is handed to the runner **only when the runner can take
        it** (2026-11-10): the runner writes this round's copy of the
        artifact under its own name (``ci_output.round-<n>.json``), but
        the tree under test may still carry an **older** runner whose
        signature has no ``round_no`` — passing it anyway would raise
        ``TypeError`` and turn every ``full_ci`` VP into a FAILED verdict
        reading ``full_ci runner crashed``.  See
        :func:`_ci_runner_kwargs`.
        """
        # The contract file is named by the tree under test (2026-11-06):
        # a flat import of ``ci_contract`` resolved through ``sys.path``
        # and raised ``ModuleNotFoundError`` in a harness that carries
        # no such module — one import away from taking this whole
        # verification point down.
        vp_id = str(vp.get("id", "unknown"))
        provenance: Dict[str, Any] = {}
        runner_module: Any = None
        try:
            from verification_ci_runner_loader import load_ci_runner

            loaded = load_ci_runner(self.project_dir)
            run_ci_verification = loaded.run_ci_verification
            runner_module = loaded.module
            provenance = dict(loaded.provenance)
        except Exception as exc:  # noqa: BLE001 - a fallback, not a failure
            logger.exception(
                "[ci_runner] could not load the runner for %s", vp_id,
            )
            from verification_ci_runner import run_ci_verification

            runner_module = sys.modules.get("verification_ci_runner")
            provenance = {
                "resolution": "harness",
                "module_path": "",
                "sha256": "",
                "git_head": "",
                "fallback_reason": f"{type(exc).__name__}: {exc}",
            }

        contract_filename = _contract_filename(
            self.project_dir, runner_module=runner_module,
        )

        # 2026-11-09: 这一轮跑出来的取证必须能说清自己属于哪一轮 ——
        # 产物目录是跨轮复用的，后一轮会把前一轮的 ``ci_output.json`` 覆盖掉，
        # 于是同一束证据自相矛盾（2026-11-08）。轮次由**这一轮**说出来（agent
        # 知道自己是第几轮），runner 据此按轮次另存一份副本；判定的语义一个字
        # 不改（``ci_output.json`` 仍然是 full_ci 的唯一判据）。
        run_kwargs: Dict[str, Any] = _ci_runner_kwargs(
            runner=run_ci_verification,
            project_dir=self.project_dir,
            artifact_dir=self.plan_dir / "vp_artifacts",
            round_no=getattr(self, "_current_round", 0),
        )
        # The plan's own CI contract lives next to the plan: it declares
        # which exit codes mean "the gate could not decide" (2026-11-02).
        # The contract is optional, so the plan directory is handed over
        # when there is a contract in it — a plan without one gets the
        # framework's default, which is exactly what the runner reads out
        # of a directory that holds no contract.
        #
        # The runner that is called may be the tree under test's own copy
        # (see the loader above), and a copy from before the contract
        # existed does not take ``plan_dir`` — handing it the keyword
        # anyway would raise a ``TypeError`` and turn a gradeable round
        # into a crash.  So the keyword goes to a runner that can use it.
        if (
            (self.plan_dir / contract_filename).exists()
            and _runner_accepts_kwarg(run_ci_verification, "plan_dir")
        ):
            run_kwargs["plan_dir"] = self.plan_dir
        try:
            result = run_ci_verification(vp, **run_kwargs)

        except Exception as exc:  # noqa: BLE001 - runner never raises
            logger.exception(
                "[ci_runner] unexpected failure for %s", vp_id,
            )
            return {
                "status": "FAILED",
                "reasons": [
                    f"full_ci runner crashed: {type(exc).__name__}: {exc}"
                ],
                "evidence": {
                    "vp_id": vp_id,
                    "method": "full_ci",
                    "verifier_source": provenance,
                },
            }

        verdict = result.to_verdict_dict()
        # 2026-11-05: the verdict names the file that judged it.  The
        # runner reports the file it is (module path, hash, HEAD) and
        # the loader reports how it was chosen (``resolution`` and, when
        # it fell back, why) — together they answer "was this graded by
        # the code I fixed?".
        source = dict(
            (verdict.get("evidence") or {}).get("verifier_source") or {}
        )
        # 2026-11-06: the two sides answer the same question from two
        # directions, and **neither erases the other**.  The loader knows
        # *how* the copy was chosen (resolution, fallback reason); the
        # runner knows *which file it is* (module path, hash, HEAD).  A
        # loader that failed knows **less** than the runner — so its empty
        # values must not overwrite what the runner already answered.
        # Before this, a loader that could not be imported wiped
        # ``module_path`` / ``sha256`` / ``git_head`` to empty strings and
        # the verdict stopped being able to say who judged it — which is
        # the very question the whole provenance layer exists to answer
        # (the 2026-11-05 accident: the framework could not tell whether
        # it was running the code that was fixed).
        for key, value in provenance.items():
            if key in ("module_path", "sha256", "git_head") and not value:
                continue
            source[key] = value
        verdict.setdefault("evidence", {})["verifier_source"] = source
        # 2026-11-06: the provenance must land where it cannot be lost.
        # The round log is one file per round and may not even be open
        # when the event fires — round 4 (2026-11-06) left **no** disk
        # evidence of which copy judged it: the ``full_ci_executed`` event
        # carried no ``verifier_source`` and ``vp_artifacts/VP-015/`` did
        # not exist.  The plan's durable audit trail does not depend on a
        # round log being open.
        self._record_verifier_provenance(vp_id, source)
        # 2026-11-02: the gate's own record of WHICH cases failed. The
        # verdict's evidence carries the whole junit payload; the node
        # ids are lifted into their own field so the report entry, the
        # event log and the artifact all name the same set — and so the
        # failure fingerprint can be the identity of the failing set
        # instead of the hash of a run summary.
        verdict["failed_assertions"] = _failed_case_ids_from_evidence(
            result.evidence
        )
        # 2026-10-31: the budget evidence belongs in the event.  A gate
        # that ran out of budget is ``INCONCLUSIVE`` — it has no verdict
        # about the deliverable — and an operator reading the round log
        # can only see *why* if the event says which phase was
        # exhausted and how long the gate ran.
        self._classify_full_ci_verdict(verdict, result)
        self._safe_log_freshness_event(
            vp_id, "full_ci_executed",
            {
                "status": verdict["status"],
                "exit_code": result.evidence.get("exit_code"),
                "timed_out": result.evidence.get("timed_out"),
                "budget_exhausted_in": result.evidence.get(
                    "budget_exhausted_in",
                ),
                "duration_seconds": result.evidence.get("duration_seconds"),
                # 2026-11-05: the event says which file graded the gate,
                # so the round log answers "which code judged me?"
                # without anyone having to guess.
                "verifier_source": source,
            },
        )
        return verdict

    async def _run_single_vp_async(self, vp: dict) -> dict:
        """Run a single verification point by delegating to a sub-agent.

        The parent agent no longer shells out directly — every per-VP
        execution is delegated to :class:`VerificationSubAgent.run`,
        which builds a temp settings.json with the 8-hook security
        net and invokes the coding tool inside its own self-heal
        loop. The parent observes the outcome via the returned
        :class:`Verdict` and converts it back to a result dict with
        the same shape the legacy per-method executors produced.

        Boundary semantics pinned by the TDD spec:

        * ``manual_check`` VPs that survived Phase 1 filtering (e.g.
          a plan loaded from an older on-disk version) short-circuit
          to ``SKIPPED`` — the canonical Phase 1 behaviour. The
          sub-agent's :class:`MethodTemplateRegistry` retains a
          ``manual_check`` template for completeness, but the
          sub-agent itself does not run for ``manual_check`` because
          the spec delegates the "drop" decision to Phase 1.
        * No per-VP ``asyncio.wait_for`` wrapper. The cap is enforced
          one layer up by :class:`VerificationSubAgent._execute_attempt`
          (1-hour wall-clock via ``HARD_WALL_CLOCK_CAP_SECONDS=3600``).
          Adding a tighter inner cap (e.g. 60-300s) used to fire
          ``asyncio.TimeoutError`` long before the 1-hour outer cap,
          which routed to a recursive LLM-split pipeline that ran
          away 8 levels deep (VP-034, 2026-09-08). The 15-min inner
          idle detector (``coding_tool._total_timer``) catches hung
          subprocesses via :class:`HardTimeoutError` instead.
        * On :class:`HardTimeoutError` (inner idle 15-min SIGKILL)
          we attempt clause-level split, falling back to LLM-driven
          split for single-clause VPs. If both decline, we return
          ``status="timeout"`` (not ``"FAILED"``) so the repair-task
          generator can distinguish a hung VP from a genuinely-
          failing one.
        * On any other exception (sub-agent raised, coding tool
          transport error, etc.) we return ``status="FAILED"`` with
          the exception message as evidence.
        """
        method = vp.get("verification_method", "manual_check")
        vp_id = vp.get("id", "unknown")
        # 2026-09-13: per-VP timeout override deleted — resolve() is
        # method-level only and always returns the flat 1-hour cap value
        # (surface metadata for the vp_start event, not enforcement).
        timeout_seconds = self.timeout_policy.resolve(method)

        # Log verification point start
        self.persistence.write_verification_point_log(
            vp_id,
            "vp_start",
            {
                "title": vp.get("title", ""),
                "method": method,
                "priority": vp.get("priority", ""),
                "expected_result": vp.get("expected_result", ""),
                "timeout_seconds": timeout_seconds,
            }
        )

        # ``manual_check`` is the trivial case — no async work, no
        # timeout. Keep it as a plain return so the wrapped path
        # doesn't needlessly pay the asyncio.wait_for overhead. In
        # the canonical pipeline Phase 1 has already dropped these
        # from the plan, but the guard is kept for plans loaded
        # from older on-disk versions.
        if method == "manual_check":
            result = {
                "id": vp_id,
                "status": "SKIPPED",
                "actual_result": "需要人工验证",
                "reasons": ["需要人工验证"],
                "evidence": "验证方法为 manual_check，需要人工介入"
            }
        else:
            try:
                # Legacy backwards-compatible bridge: tests monkey-patch
                # ``_execute_{method}`` or ``_execute_{method}_async``
                # on the agent instance (plain functions taking only
                # ``(vp)``).  Class-defined stubs are bound methods
                # whose ``self`` is handled by Python automatically.
                # We detect the two shapes by checking
                # ``type(executor).__name__`` — ``method`` for class-
                # defined (the canonical path) and ``function`` for
                # monkey-patched test stubs.
                #
                # The ``_async`` variant is checked FIRST because tests
                # patch both spellings to drive the timeout/split path.
                executor_async = getattr(self, f"_execute_{method}_async", None)
                executor_sync = getattr(self, f"_execute_{method}", None)
                if callable(executor_async) and type(executor_async).__name__ == "function":
                    raw = await executor_async(vp)
                    if isinstance(raw, dict):
                        result = raw
                    else:
                        result = self._verdict_to_result(vp_id, raw)
                elif callable(executor_sync) and type(executor_sync).__name__ == "function":
                    raw = await executor_sync(vp)
                    if isinstance(raw, dict):
                        result = raw
                    else:
                        result = self._verdict_to_result(vp_id, raw)
                else:
                    # Canonical sub-agent path.
                    # NOTE: NO ``asyncio.wait_for`` here. Per-VP
                    # timeout is enforced one layer up by
                    # ``VerificationSubAgent._execute_attempt`` (1-hour
                    # wall-clock cap). The inner 15-min idle detector
                    # in ``coding_tool._total_timer`` catches hung
                    # subprocesses via ``HardTimeoutError``.
                    verdict = await self._delegate_to_sub_agent(vp, method, vp_id)
                    result = self._verdict_to_result(vp_id, verdict)
                    # 2026-11-06（VP-015 根因 · 层五配套）：机器写出的失败
                    # 集合有**自己的一条路**。以前只有 ``_failed_case_ids_from_
                    # evidence`` —— 那条路读的是**给 LLM 看的证据文本**里的
                    # id，不是机器写出的集合。框架重建判决时把失败集合写进
                    # 了 ``vp_artifacts/<vp>/failure.json``，这里把它读回来
                    # 挂到结果上，于是报告条目、事件日志、产物与失败指纹
                    # 说的是**同一组**失败。
                    self._attach_machine_written_failed_cases(vp_id, result)
            except HardTimeoutError as hte:
                # 2026-09-08: inner coding_tool SIGKILL fired
                # (subprocess silent for ``total_sec``) OR the outer
                # 1-hour cap fired. Either way, the task is too big to
                # complete in budget → route to auto-split.
                #
                # HardTimeoutError IS NOT asyncio.TimeoutError
                # (they are siblings under the builtin TimeoutError),
                # so this branch is distinct from the existing
                # ``except asyncio.TimeoutError`` below.
                error_msg = (
                    f"HARD TIMEOUT: {hte} (method={method}, vp_id={vp_id})"
                )
                self.persistence.write_verification_point_log(
                    vp_id,
                    "vp_hard_timeout",
                    {
                        "method": method,
                        "error": error_msg,
                        "hard_timeout_total_sec": getattr(hte, "total_sec", None),
                        "hard_timeout_elapsed": getattr(hte, "elapsed", None),
                    },
                )
                if self.logger:
                    self.logger.warning(
                        "vp_hard_timeout_routing_to_split",
                        f"[HARD TIMEOUT] vp_id={vp_id} — triggering auto-split "
                        f"(total_sec={getattr(hte, 'total_sec', '?')}, "
                        f"elapsed={getattr(hte, 'elapsed', '?'):.1f}s)",
                        task_id=vp_id,
                    )
                split_result = await self._split_vp_on_timeout(vp, {
                    "id": vp_id,
                    "status": "hard_timeout",
                    "actual_result": error_msg,
                    "reasons": [error_msg],
                    "evidence": "HardTimeoutError",
                })
                if split_result is not None:
                    # Mark plan as in repair so the operator / Feishu
                    # card sees a meaningful state instead of "stalled".
                    self._enter_repairing_state(vp_id)
                    return split_result
                # Single-clause VP and split declined — fall back to
                # LLM-driven split (asks LLM how to decompose this
                # single-clause VP into 2-4 sub-VPs).
                llm_split_result = await self._llm_split_vp_on_hard_timeout(vp, hte)
                if llm_split_result is not None:
                    self._enter_repairing_state(vp_id)
                    return llm_split_result
                # All split attempts declined — return timeout verdict.
                return {
                    "id": vp_id,
                    "status": "timeout",
                    "actual_result": error_msg,
                    "reasons": [error_msg],
                    "evidence": "HardTimeoutError",
                }
            # NOTE: No ``except asyncio.TimeoutError`` branch. The
            # per-VP ``asyncio.wait_for`` wrapper was removed
            # (2026-09-08: the outer 1-hour + 15-minute caps are enough).
            # Any ``asyncio.TimeoutError``
            # reaching this scope would mean the outer 1-hour cap in
            # ``VerificationSubAgent._execute_attempt`` fired — that
            # layer catches it and routes to the summarizer fallback,
            # not here.
            except ProviderSlotWaitExpired:
                # The verification point never reached a provider: its
                # scene's tier was saturated past the slot wait, so the
                # dispatch gave the wait back rather than sleep on it.
                # The arm below would record that as FAILED, which would be
                # a claim about the work that nothing observed. Re-raise to
                # the gate wrapper, which hands the capacity gates back and
                # puts the point on the queue again.
                raise
            except QuotaWaitExhausted:
                # 2026-12-12: the typed quota signal is NOT a result.
                # The arm below records a FAILED — a claim about the
                # verification point that nothing observed, made by a
                # provider that had no room to say anything.  The
                # round-level park cannot see a verdict it has to
                # recognise, so the round "failed" for a five-hour
                # window.
                #
                # So the signal travels up, out of the VP layer, and
                # the round above parks on it.
                raise
            except Exception as e:
                # Defensive catch — surface as FAILED so a buggy
                # method doesn't take the whole batch down.
                #
                # 2026-12-13 (review round 3, finding 2): this arm does
                # NOT ask the classifier, and that is deliberate.  The
                # scene gate's refusal is turned into the typed signal
                # ONE layer below, in the sub-agent's own arms
                # (:mod:`verification_subagent`) — the layer that
                # actually makes the call.  So by the time an exception
                # reaches here it is already the typed signal, and the
                # ``except QuotaWaitExhausted`` arm above re-raises it.
                # A classifier call here would be an arm no production
                # path reaches: a comment that lies about where the
                # safety is.
                self.persistence.write_verification_point_log(
                    vp_id,
                    "vp_exception",
                    {"method": method, "error": str(e)}
                )
                error_msg = str(e)
                result = {
                    "id": vp_id,
                    "status": "FAILED",
                    "actual_result": f"执行失败: {error_msg}",
                    "reasons": [f"执行失败: {error_msg}"],
                    "evidence": error_msg,
                }

        # Log verification point completion — the single vp_complete
        # emission for this VP. The payload is built by
        # ``_vp_complete_payload`` so its shape has one definition;
        # this call site supplies only what varies per run.
        self.persistence.write_verification_point_log(
            vp_id,
            "vp_complete",
            self._vp_complete_payload(
                vp_id,
                # ``getattr`` rather than ``self._current_round``: this
                # method is reached by tests that build an Orchestrator
                # without running ``__init__``, and a missing round
                # number must not cost them the whole completion event.
                getattr(self, "_current_round", 0) or 1,
                # ``result`` reaches this point from several branches
                # (the manual_check short-circuit, monkey-patched
                # executors, the timeout/split paths, the defensive
                # catch) and only the canonical sub-agent branch built
                # it from a Verdict. Re-expressing it as one here means
                # the payload builder has a single input type, and the
                # three classification fields ride along on the branch
                # that produced them while the others fall back to the
                # conservative defaults rather than inventing a class.
                Verdict(
                    verdict=str(result.get("status", "UNKNOWN")),
                    reasons=[str(result.get("actual_result", ""))],
                    failure_class=result.get("failure_class", DEFAULT_FAILURE_CLASS),
                    failure_class_source=result.get(
                        "failure_class_source", DEFAULT_FAILURE_CLASS_SOURCE
                    ),
                    evidence_quote=result.get("evidence_quote", ""),
                ),
            ),
        )

        return result

    # ------------------------------------------------------------------
    # Per-method legacy executor stubs (tests monkey-patch these).
    # ------------------------------------------------------------------

    async def _execute_ui_validation(self, vp: dict, vp_id: Optional[str] = None) -> Any:
        """Legacy stub for ui_validation — tests replace this."""
        return await self._delegate_to_sub_agent(vp, "ui_validation", vp_id or vp.get("id", "unknown"))

    async def _execute_code_review(self, vp: dict, vp_id: Optional[str] = None) -> Any:
        """Legacy stub for code_review — tests replace this."""
        return await self._delegate_to_sub_agent(vp, "code_review", vp_id or vp.get("id", "unknown"))

    async def _delegate_to_sub_agent(
        self, vp: dict, method: str, vp_id: str
    ) -> Verdict:
        """Construct a :class:`VerificationSubAgent` and call :meth:`run`.

        This is the single boundary between the parent
        :class:`VerificationAgent` and the per-method sub-agent. The
        parent does not call the non-JSON coding-tool surface or
        import the ``subprocess`` module — it constructs the
        sub-agent with the appropriate method hint and lets
        :meth:`VerificationSubAgent.run` drive the work, including
        the 8-hook security net, the self-heal loop, and the verdict
        parse.

        Args:
            vp: The verification-point dict (passed straight through
                as ``vp_node``).
            method: The verification method string, used to pick
                the sub-agent's method template and to hint the
                model-complexity tier.
            vp_id: Convenience copy of ``vp["id"]`` so log lines
                don't repeat the dict lookup.

        Returns:
            The :class:`Verdict` produced by the sub-agent. The
            verdict has already been coerced (``SKIPPED`` →
            ``FAILED``) and validated by :func:`parse_verdict` inside
            the sub-agent — the parent can trust the verdict
            contract without re-parsing.
        """
        # Model-complexity tier: simple for low-cognitive methods,
        # complex for puppeteer / API boundary / LLM-judged checks.
        # 2026-09-13 provider routing: the hint is now a REAL scene —
        # every VP routes via ``verification`` (medium tier, per user
        # directive there is no separate low tier for "simple" VPs).
        # The complexity value stays on the Verdict for observability.
        if method in ("automated_test", "code_review"):
            model_complexity = "simple"
        else:
            model_complexity = "complex"

        # 2026-08-25: pass plan_id + the global sub-agent watchdog
        # registry into ``VerificationSubAgent`` so that hung
        # ``scoped_tool.query_json(...)`` calls can be detected by the
        # HeartbeatMonitor. ``sub_agent_registry`` is None-safe — if
        # the importer is unavailable the legacy behaviour is preserved.
        from sub_agent_registry import sub_agent_registry

        # 2026-11-09（VP-049）：构造点用的是**本轮解析出来的那份** ——
        # 被测树里的子 agent，而不是这个长驻进程 import 到的副本。回落时
        # 晚绑定到模块全局，既有 ``monkeypatch.setattr`` 写法仍然有效。
        sub_agent_class = self._verification_subagent_class()
        sub_agent = sub_agent_class(
            method=method,
            # 2026-11-01: 1 retry + initial try = 2 total attempts,
            # hard cap (PRD §1: "判定解析失败时先重试一次（重新要一次
            # 判定）；仍失败才降级为『判定不可用』"). Beyond that the VP
            # goes to repair / split instead of re-running the suite
            # again.
            max_retries=1,
            model_complexity=model_complexity,
            scene="verification",
            plan_id=self.plan_dir.name,
            registry=sub_agent_registry,
        )

        log_dir = self.plan_dir / "logs"
        try:
            log_dir.mkdir(parents=True, exist_ok=True)
        except Exception:
            # If the log dir can't be created, let the sub-agent
            # fall back to its default ``Path("logs")``. Don't
            # propagate — this is best-effort.
            log_dir = None  # type: ignore[assignment]

        # 2026-11-02（写入范围落地）：把 plan 目录与本轮轮次交给子 agent ——
        # 它据此在 settings.json 里声明自己的可写范围（plan 目录 + 轮次）。
        # ``getattr`` 而不是 ``self._current_round``：轮次是**本轮**的
        # 状态，还没起轮次时它根本不存在（按 0 算，与 builder 的缺省一致）。
        verdict = await sub_agent.run(
            vp_node=vp,
            coding_tool=self.coding_tool,
            log_dir=log_dir,
            project_dir=self.project_dir,
            plan_id=self.plan_dir.name,
            plan_dir=self.plan_dir,
            round_no=getattr(self, "_current_round", 0),
            # 2026-11-03（arch 决策点 2 —— provider 重选）：这个 VP 已经
            # 用过的 provider 不许再用。子代理把它透传到 dispatch，dispatch
            # 挑 provider 时跳过它们 —— 不给排除集，重试还是落在同一家
            # 身上，永远死在同一个地方。
            excluded_providers=self._excluded_providers_for(vp_id),
        )

        # 2026-11-02（写入范围落地）：写护栏把这个 VP 越权写被验证仓库的
        # 尝试记在了案，而子 agent 自己不会读这份账本 —— 它照样交回一个
        # PASSED。那条 PASSED 是在一个**它自己动过手脚**的树上给出的，
        # 所以这里按拒绝证据把它改判掉（arch 决策点 3：VP 级失败原因
        # verifier_mutated_tree）。
        verdict = self._apply_refusal_evidence(verdict, vp_id)

        # 2026-11-05（mutation 账本接入判定）：上面那条管的是「被护栏**拒绝**
        # 的写」；这一条管的是「**已经发生**的改动」—— 树护栏在 post 阶段
        # 量到树被动过，存证、回滚、记了一笔账。
        #
        # 2026-11-07（用户裁定）：这一条原来也改判（理由是「那条 PASSED 是
        # 在一棵被自己动过手脚的树上给出的」）。裁定是：**回滚已经发生了，就
        # 没有必要再因为「改了树」去失败这个 VP、更不能因此停掉迭代**。所以
        # 它现在只记一条 warning（日志 + freshness 事件），把事实附到
        # evidence 里，**不改 status**。
        verdict = self._apply_mutation_evidence(verdict, vp_id)

        # 2026-11-03（arch 决策点 2）：记下这次尝试真正用的 provider。
        # 父进程里**只有这一处**拿得到它 —— verdict 是子代理交回来的，
        # provider 是它跑的时候挑的。账本要记它（下一轮据此换家），排除集
        # 从它算出来。拿不到就记空串：空串不是 provider，但"这一轮发生过
        # 这次尝试"这件事仍然要记下来。
        #
        # ``getattr`` 而不是 ``self._last_attempt_provider``：这条路径
        # 也被"只带必要字段"的精简 orchestrator 走着（``__init__`` 被跳过），
        # 属性不存在时现建一个，而不是把这条路炸掉。
        providers = getattr(self, "_last_attempt_provider", None)
        if providers is None:
            providers = {}
            self._last_attempt_provider = providers
        providers[vp_id] = getattr(verdict, "provider", "") or ""

        # Persist a sub-agent_completed event so the JSONL audit
        # log can correlate the sub-agent's verdict with the
        # parent's vp_start / vp_complete envelope.
        try:
            self.persistence.write_verification_point_log(
                vp_id,
                "sub_agent_completed",
                {
                    "method": method,
                    "verdict": verdict.verdict,
                    "reasons": list(verdict.reasons),
                    "evidence_count": len(verdict.evidence),
                    "provider": verdict.provider,
                    "chosen_model": verdict.chosen_model,
                    "model_complexity": verdict.model_complexity,
                },
            )
        except Exception:
            pass

        return verdict

    def _apply_refusal_evidence(self, verdict: Verdict, vp_id: str) -> Verdict:
        """A VP that tried to write the tree it verified gets no PASSED.

        2026-11-02（写入范围落地）：写护栏把越界的写机械拒绝，并把拒绝
        记在 ``<plan>/vp_write_scope/refusals/round-<n>/<vp>.jsonl`` 里。
        护栏读得见这份账本，子 agent 读不到 —— 它照样交回一个 PASSED。
        而那个 PASSED 是在一个**它自己动过手脚**的树上给出的：结论的依据
        已经不可信了。所以**写进了被验证树**的拒绝一律改判 FAILED，原因是
        ``verifier_mutated_tree``（arch 决策点 3）。

        2026-11-04（树外拒绝不再改判）：护栏拒绝的是「写出可写范围」的写，
        而那**不等于**「改了被验证的树」—— 写
        ``~/.claude/projects/<project>/memory/…`` 也被拒，但它动不了被验证
        仓库。只有落在 ``project_dir`` 之内的拒绝才改判；树外的拒绝改记
        ``verifier_refused_outside_scope`` 事件，**不改判** verdict。

        改判后的失败分类是 ``infra``：这次出问题的不是交付物，是这次
        尝试本身出了 malfunction（护栏拦下了它）。来源是
        ``deterministic``：这个分类是**按规则推出来的**，不是模型说的。

        只读**本 VP、本轮**的记录 —— 别的 VP 的越权写不该算在这个 VP
        头上，别的轮次的记录也不该算进这一轮。provider / chosen_model /
        model_complexity 沿用原 verdict：路由是这次尝试的事实，改判结论
        不改变它。

        没有 ``project_dir`` 时无法判断一条拒绝在不在树内 → fail-open：
        不改判。路径没记下来的拒绝仍按树内处理（「路径未记录」的语义不能
        丢：连写哪都不记得的 VP 更没有理由拿 PASSED）。

        读证据失败 → 原样返回 verdict。护栏的账本坏了，不等于这个 VP
        越权了；拿一个读不出来的账本去否证一个 VP，比放过它更坏。

        Args:
            verdict: The verdict the sub-agent handed back.
            vp_id: The VP the verdict belongs to.

        Returns:
            The rewritten verdict, or the original one when there is no
            refusal evidence for this VP in this round.
        """
        plan_dir = getattr(self, "plan_dir", None)
        if not plan_dir:
            return verdict

        round_no = getattr(self, "_current_round", 0) or 0

        try:
            refusals = read_refusals(
                plan_dir, round_no, vp_id,
                since=getattr(self, "_round_started_at", None),
            )
        except Exception:  # pragma: no cover - defensive
            logger.exception(
                "[verification_write_guard] could not read %s's refusals", vp_id,
            )
            return verdict

        if not refusals:
            # No refusal evidence → the sub-agent's verdict stands.
            return verdict

        records = [r for r in refusals if isinstance(r, dict)]

        # 2026-11-04（树外拒绝不再改判）：护栏拒绝的是「写出可写范围」的写，
        # 而「写出了可写范围」**不等于**「改了被验证的树」—— VP-024 有一条
        # 拒绝写的是 ``~/.claude/projects/<project>/memory/…``，那动不了被
        # 验证仓库一根毫毛，却照样把 PASSED 改判成 FAILED，把整轮拖垮。
        # 所以先把记录按「落在被验证树内还是外」分开：只有树内的才改判，
        # 树外的只记事件、不动 verdict。
        #
        # 树内 = 落在 ``project_dir`` 之下。没有 ``project_dir`` 时无从判断，
        # 于是 fail-open：一条都算树外，verdict 原样成立。
        tree = getattr(self, "project_dir", None)
        inside: List[Dict[str, Any]] = []
        outside: List[Dict[str, Any]] = []
        for record in records:
            path = str(record.get("path") or "").strip()
            if not path or (tree and is_inside_tree(path, tree)):
                # 路径没记下来 → 仍按树内处理（「路径未记录」的改判语义不能丢）。
                inside.append(record)
            else:
                outside.append(record)

        if outside:
            try:
                self._safe_log_freshness_event(
                    vp_id,
                    "verifier_refused_outside_scope",
                    {
                        "vp_id": vp_id,
                        "round": round_no,
                        "paths": [str(r.get("path") or "") for r in outside],
                        "count": len(outside),
                    },
                )
            except Exception:  # pragma: no cover - defensive
                # 树外的拒绝不改判，事件丢了只是少一条痕 —— 不能把这一轮炸掉。
                logger.exception(
                    "[verification_write_guard] could not record the "
                    "out-of-scope refusal event",
                )

        if not inside:
            # 只有树外的拒绝 → 子 agent 的 verdict 原样成立。
            return verdict

        paths: List[str] = []
        evidence: List[str] = []
        for record in inside:
            path = str(record.get("path") or "").strip()
            tool = str(record.get("tool") or "unknown")
            reason = str(record.get("reason") or "")
            if path and path not in paths:
                paths.append(path)
            evidence.append(f"{tool} → {path}（{reason}）")

        reasons = [f"verifier_mutated_tree: 尝试写 {path}" for path in paths]
        if not reasons:
            reasons.append(
                "verifier_mutated_tree: 有写被拒绝（路径未记录）",
            )

        event: Dict[str, Any] = {
            "vp_id": vp_id,
            "round": round_no,
            "paths": paths,
            # How many writes were refused — a path refused twice is one
            # path but two attempts, and the operator wants both numbers.
            "count": len(inside),
        }
        try:
            self._safe_log_freshness_event(vp_id, "verifier_mutated_tree", event)
        except Exception:  # pragma: no cover - defensive
            # The verdict is already rewritten; losing the event is bad,
            # losing the round over it is worse.
            logger.exception(
                "[verification_write_guard] could not record the mutation event",
            )

        return Verdict(
            verdict="FAILED",
            reasons=reasons,
            evidence=evidence,
            provider=verdict.provider,
            chosen_model=verdict.chosen_model,
            model_complexity=verdict.model_complexity,
            failure_class=INFRA_FAILURE_CLASS,
            failure_class_source=DETERMINISTIC_FAILURE_CLASS_SOURCE,
            # The quote has to appear verbatim in the reason text — it is
            # the anchor a human reads before acting on the claim.
            evidence_quote=reasons[0],
        )

    def _apply_mutation_evidence(self, verdict: Verdict, vp_id: str) -> Verdict:
        """A VP that mutated the tree it verified is recorded, not failed.

        2026-11-05（mutation 账本接入判定）：写护栏拒绝的写由
        :meth:`_apply_refusal_evidence` 改判；这一条管的是**没被拒绝、但
        被测量到**的改动 —— 树护栏（``backend/verification_tree_guard.py``）
        在 post 阶段比对了快照与现状，量到被验证的树被动过，于是

          1. **存证** —— 把 diff 写成 patch（回滚之后就重建不出来了）；
          2. **回滚** —— 把树复原；
          3. **记账** —— 把这一轮发生过什么写进
             ``<plan>/.pdt/vp_write_scope/mutations/round-<n>/<vp>.jsonl``。

        2026-11-07（用户裁定）：这一条原来把有 mutation 记录的 VP **一律改判
        FAILED**（arch 决策点 3，缺陷 A 第 3 条后半），理由是「那条 PASSED
        是在一棵被自己动过手脚的树上给出的」。裁定是：**回滚已经发生了，就
        没有必要再因为「改了树」去失败这个 VP、更不能因此停掉迭代**。实测
        的后果是 12 个 VP 被改判 FAILED（其中一条账本记录的命令**全是只读
        命令**），Phase 2 关卡据此把别的 VP 延后，整轮停在第 1 轮。

        所以这里降级成**一条 warning**：

          - 记一条 WARNING 日志（vp_id / round / created / modified /
            deleted / patch）；
          - 继续写 freshness 事件 ``verifier_mutated_tree``（运营靠它对账
            本），事件里加 ``"severity": "warning"`` —— 让读事件的人知道它
            **不再是否决**；
          - 把「本 VP 改过树」这条事实附到 verdict 的 **evidence** 里（保留
            可追溯性），**不改 status**、不改 reasons、不写失败分类。

        **不动的东西**：round-end 的 ``quarantine_and_restore``（存证 + 回滚）
        照旧；账本照旧写。

        与 :meth:`_apply_refusal_evidence` 是**两条路径**：护栏**当场拒绝**
        的写（``verifier_mutated_tree: 尝试写 …``）没有发生、树是干净的，
        那一条**仍然改判**，本方法不碰它。

        只读**本 VP、本轮**的记录 —— 别的 VP 改过树不该算在这个 VP 头上，
        别的轮次的记录也不该算进这一轮。provider / chosen_model /
        model_complexity 沿用原 verdict：路由是这次尝试的事实。

        账本读不出来 → 原样返回 verdict（只记一条 warning，措辞是「路径未
        记录」）。账本坏了，不等于这个 VP 越权了；拿一个读不出来的账本去
        否证一个 VP，比放过它更坏。

        事件 ``verifier_mutated_tree`` **一条账本记录一条**：事件里的字段
        就是账本那一行的原文，运营拿事件就能对上账本。

        Args:
            verdict: The verdict the sub-agent handed back.
            vp_id: The VP the verdict belongs to.

        Returns:
            The verdict with the mutation fact attached to its evidence, or
            the original one when there is no mutation evidence for this VP
            in this round.
        """
        plan_dir = getattr(self, "plan_dir", None)
        if not plan_dir:
            return verdict

        round_no = getattr(self, "_current_round", 0) or 0

        try:
            mutations = read_mutations(plan_dir, round_no, vp_id)
        except Exception:  # pragma: no cover - defensive
            logger.exception(
                "[verification_tree_guard] could not read %s's mutations", vp_id,
            )
            # 账本读不出来 → 仍然只是 warning（路径未记录），verdict 原样。
            # 账本坏了不等于这个 VP 越权了 —— 它更不能变成一次改判。
            logger.warning(
                "[verification_tree_guard] vp=%s round=%s — could not read the "
                "mutation ledger (路径未记录); recorded as a WARNING, the "
                "verdict is NOT rewritten",
                vp_id, round_no,
            )
            return verdict

        records = [m for m in mutations if isinstance(m, dict)]
        if not records:
            # No mutation evidence → the sub-agent's verdict stands.
            return verdict

        changed: List[str] = []
        for record in records:
            for bucket in ("created", "modified", "deleted"):
                for path in self._mutation_paths(record, bucket):
                    if path not in changed:
                        changed.append(path)

        # 「本 VP 改过树」这条事实进 evidence，不进 reasons —— reasons 是
        # 判定层对外说的「为什么这个 VP 没过」，而这条 warning 不否决任何
        # 东西。措辞里保留「路径未记录」的语义：账本记了有这么一笔，却没
        # 记下改了哪个文件 —— 运营看到的仍是同一件事。
        evidence: List[str] = list(verdict.evidence)
        for record in records:
            tool_use_id = str(record.get("tool_use_id") or "unknown")
            command = str(record.get("command") or "")
            for bucket in ("created", "modified", "deleted"):
                for path in self._mutation_paths(record, bucket):
                    evidence.append(f"{tool_use_id} → {path}（{command}）")
        if changed:
            evidence.append(
                "verifier_mutated_tree(warning): 本 VP 改过被验证树（已回滚，"
                f"不改判）：{'、'.join(changed)}",
            )
        else:
            evidence.append(
                "verifier_mutated_tree(warning): 本 VP 改过被验证树"
                "（已回滚，路径未记录，不改判）",
            )

        for record in records:
            created = self._mutation_paths(record, "created")
            modified = self._mutation_paths(record, "modified")
            deleted = self._mutation_paths(record, "deleted")
            patch = record.get("patch")

            # 2026-11-07（用户裁定）：改判降级成 warning —— 记一条日志，
            # 让运营在日志里就能看见「这个 VP 动过被验证的树」。
            logger.warning(
                "[verification_tree_guard] vp=%s round=%s mutated the tree "
                "under verification (created=%s modified=%s deleted=%s "
                "patch=%s) — the tree was restored; recorded as a WARNING, "
                "the verdict is NOT rewritten",
                vp_id, round_no, created, modified, deleted, patch,
            )

            event: Dict[str, Any] = {
                "vp_id": vp_id,
                "round": round_no,
                "created": created,
                "modified": modified,
                "deleted": deleted,
                "patch": patch,
                "command": str(record.get("command") or ""),
                "tool_use_id": str(record.get("tool_use_id") or ""),
                # How many mutations this VP made in this round — a path
                # touched twice is one path but two attempts, and the
                # operator wants both numbers.
                "count": len(records),
                # 2026-11-07：这条事件**不再是否决** —— 它只报告「这个 VP
                # 动过被验证的树」。读事件的人（运营）据此知道它不再改判。
                "severity": "warning",
            }
            try:
                self._safe_log_freshness_event(
                    vp_id, "verifier_mutated_tree", event,
                )
            except Exception:  # pragma: no cover - defensive
                # Losing the event is bad, losing the round over it is
                # worse.
                logger.exception(
                    "[verification_tree_guard] could not record the mutation event",
                )

        # 原样交回：status、reasons、失败分类都不动。provider /
        # chosen_model / model_complexity 沿用原 verdict —— 路由是这次尝试
        # 的事实，记一条 warning 不改变它。
        return Verdict(
            verdict=verdict.verdict,
            reasons=list(verdict.reasons),
            evidence=evidence,
            provider=verdict.provider,
            chosen_model=verdict.chosen_model,
            model_complexity=verdict.model_complexity,
            failure_class=verdict.failure_class,
            failure_class_source=verdict.failure_class_source,
            evidence_quote=verdict.evidence_quote,
        )

    @staticmethod
    def _mutation_paths(record: Dict[str, Any], bucket: str) -> List[str]:
        """The paths one bucket of a mutation record carries.

        The ledger is written by another module, so its shape is not this
        module's to assume: a bucket that is missing, ``None`` or not a
        list of strings contributes nothing rather than blowing up the
        round.
        """
        raw = record.get(bucket)
        if not isinstance(raw, (list, tuple)):
            return []
        paths: List[str] = []
        for item in raw:
            if not isinstance(item, str):
                continue
            text = item.strip()
            if text and text not in paths:
                paths.append(text)
        return paths

    @staticmethod
    def _verdict_to_result(vp_id: str, verdict: Verdict) -> dict:
        """Map a :class:`Verdict` to the legacy result-dict shape.

        The Phase 2 pipeline (and the report generator) consume a
        dict with at least ``id`` / ``status`` / ``actual_result`` /
        ``evidence``. The sub-agent returns a :class:`Verdict` with
        a richer shape (``verdict`` / ``reasons`` / ``evidence``
        list / provider metadata), so this helper collapses the
        two:

        * ``verdict.verdict`` → ``status`` (already coerced —
          SKIPPED never reaches here).
        * ``verdict.reasons`` (**all entries, newline-joined**) →
          ``actual_result``.
        * ``verdict.evidence`` (joined) → ``evidence``.
        * Provider metadata is dropped at this layer; it is
          surfaced in the persistence log via
          ``sub_agent_completed`` for auditability, not in the
          per-VP result dict.
        * ``failure_class`` / ``failure_class_source`` /
          ``evidence_quote`` are carried through unchanged so the
          result dict is self-sufficient for classification. See the
          fallback block below for what a verdict without them
          resolves to.

        2026-10-11: ``actual_result`` used to be ``reasons[0]``
        only. That is systematically wrong: the sub-agent emits
        one reason per acceptance criterion, **satisfied criteria
        first, the failing one last** (confirmed on VP-016 round
        4: ``reasons[0]`` was criterion ① passing at 246 chars,
        while the real failure — criterion ④'s second half — sat
        at ``reasons[4]``, 623 chars). Taking index 0 therefore
        throws away the failure reason and hands the report writer
        / repair-task generator a VP that "passed" every check
        while the verdict says FAILED. Across 34 FAILED verdicts
        ``reasons[0]`` carried only ~25% (median) of the reason
        text, and in 41% of cases mentioned the failure not at all.
        Joining all reasons — the same thing
        :meth:`_build_execution_results_from_executor` already did
        on the executor path — makes the failure reason survive to
        the downstream consumers.
        """
        status = str(verdict.verdict) if verdict.verdict else "FAILED"
        # Keep every reason, in order. The failing criterion is the
        # LAST one, so truncating to a prefix (or keeping only
        # reasons[0]) is exactly how the failure reason got lost.
        # The "satisfied criteria first" convention is what makes
        # this a prefix-vs-suffix problem rather than a "pick the
        # best line" one. If no reasons were provided at all, fall
        # back to a generic message so the downstream report always
        # has *something* to show.
        if verdict.reasons:
            actual_result = "\n".join(str(r) for r in verdict.reasons)
        else:
            actual_result = f"verdict={status}"
        evidence = " | ".join(str(e) for e in verdict.evidence) if verdict.evidence else ""

        # The three classification fields travel with the projection
        # because a caller holding only the result dict cannot recompute
        # them: ``failure_class`` is what the loop counts, the source
        # says whether that class was earned or assumed, and the quote
        # is the anchor a human needs before acting on the claim.
        #
        # The fallback keys on a **missing attribute**, not on an empty
        # one. That distinction is load-bearing in both directions: a
        # verdict that predates these fields has genuinely not been
        # classified, and absence must not read as ``out_of_scope`` /
        # ``infra`` / ``criterion_defect`` (each of which refuses to
        # count the attempt) — it reads as ``deliverable_defect``, the
        # class that does count, marked ``"defaulted"`` so a reader can
        # tell it was assumed. But a *passed* verdict carries an empty
        # class on purpose, and reading that empty string as "default
        # it" would report every green VP as a broken deliverable.
        raw_class = getattr(verdict, "failure_class", None)
        failure_class = DEFAULT_FAILURE_CLASS if raw_class is None else str(raw_class)

        raw_source = getattr(verdict, "failure_class_source", None)
        failure_class_source = (
            DEFAULT_FAILURE_CLASS_SOURCE if raw_source is None else str(raw_source)
        )

        raw_quote = getattr(verdict, "evidence_quote", None)
        evidence_quote = "" if raw_quote is None else str(raw_quote)
        return {
            "id": vp_id,
            "status": status,
            "reasons": list(verdict.reasons) if verdict.reasons else [],
            "evidence": {"details": evidence, "raw": list(verdict.evidence) if verdict.evidence else []},
            "actual_result": actual_result,
            "failure_class": failure_class,
            "failure_class_source": failure_class_source,
            "evidence_quote": evidence_quote,
        }

    @staticmethod
    def _vp_complete_payload(
        vp_id: str, round_number: int, verdict: Verdict
    ) -> dict:
        """Build the one ``vp_complete`` payload for a finished VP.

        The event log is what the loop, the progress endpoints and the
        notifier read to decide whether a point finished, so the payload
        has exactly one definition. Every field is derived from the
        :class:`Verdict` through :meth:`_verdict_to_result` rather than
        recomputed here, so the event log and the result dict can never
        disagree about what a verdict said.

        The key set is **closed**, not additive: ``vp_id`` (which point),
        ``round`` (which attempt — the log is per-round, but a reader
        holding events from several rounds cannot otherwise tell which
        round a stale completion belongs to), the status and the three
        classification fields the consumers cannot recompute, and
        ``actual_result``. The previous payload carried the joined
        evidence string here; it is not part of the contract and
        nothing read it off this event — the per-VP evidence lives on
        the result dict and in the ``verdict`` records.
        """
        result = Orchestrator._verdict_to_result(vp_id, verdict)
        return {
            "vp_id": vp_id,
            "round": round_number,
            "status": result["status"],
            "failure_class": result["failure_class"],
            "failure_class_source": result["failure_class_source"],
            "evidence_quote": result["evidence_quote"],
            # Bounded because this lands in a JSONL event log that is
            # read whole on every progress request; an unbounded
            # multi-reason join grows that read without bound.
            "actual_result": str(result["actual_result"])[:500],
        }

    async def _split_vp_on_timeout(self, vp: dict, partial_result: dict) -> Optional[dict]:
        """Decompose a timed-out VP into clause-level sub-VPs.

        Returns a synthesised "parent" result summarising the children
        when the splitter accepts, else ``None`` so the caller can
        fall back to the original timeout result. Side effects:

        * Emits a ``vp_subtask_split`` event with the child ids so the
          repair-task generator and downstream observers see that
          decomposition happened.
        * Runs each child through the async single-VP pipeline in
          parallel via :meth:`_run_split_children`.
        * Sets the *parent*'s status to ``"SPLIT"`` in the returned
          summary so consumers can distinguish "the original VP timed
          out and was chunked" from "the original VP timed out and
          nothing more was done".

        The boundary conditions pinned by the TDD spec are:

        * Single-clause ``expected_result`` → splitter returns
          ``None``, this method returns ``None``, the original
          timeout result is preserved.
        * Status other than ``timeout`` → splitter returns ``None``,
          this method returns ``None``.
        * All children time out → we still emit one
          ``vp_subtask_split`` event; the children are recorded with
          ``status="timeout"`` so the partial-progress trail is not
          lost.
        """
        children = SplitDecision.should_split(vp, partial_result)
        if not children:
            return None

        # Annotate every child with the trace-back metadata the
        # downstream pipeline (and the result consumers) rely on:
        # ``parent_vp_id`` and ``original_vp_id`` are redundant on
        # purpose — both names are part of the contract surfaced in
        # the TDD spec, and one of them is the historical field the
        # existing code path emitted, the other the new alias.
        # ``split_clause_index`` is the 1-based position of the
        # clause within the original ``expected_result``.
        for index, child in enumerate(children, start=1):
            child.setdefault("parent_vp_id", str(vp.get("id", "")))
            child.setdefault("original_vp_id", str(vp.get("id", "")))
            child.setdefault("split_clause_index", index)

        child_ids = [c["id"] for c in children]
        self.persistence.write_verification_point_log(
            str(vp.get("id", "")),
            "vp_subtask_split",
            {
                "vp_id": str(vp.get("id", "")),
                "parent_id": str(vp.get("id", "")),
                "N": len(children),
                "child_vp_ids": child_ids,
            },
        )

        child_results = await self._run_split_children(vp, children)

        return {
            "id": str(vp.get("id", "")),
            "status": "SPLIT",
            "actual_result": (
                f"parent timed out; decomposed into {len(children)} sub-VPs: "
                f"{', '.join(child_ids)}"
            ),
            "reasons": [
                f"parent timed out; decomposed into {len(children)} sub-VPs: "
                f"{', '.join(child_ids)}"
            ],
            "evidence": "asyncio.TimeoutError",
            "parent_vp_id": str(vp.get("id", "")),
            "original_vp_id": str(vp.get("id", "")),
            "child_results": child_results,
        }

    async def _run_split_children(
        self, parent_vp: dict, children: List[dict]
    ) -> List[dict]:
        """Execute a list of sub-VPs in parallel and tag each result.

        The children are dispatched through the same per-method
        timeout policy that the parent used, with the per-VP
        ``timeout_seconds`` from the splitter (which mirrors the
        parent's timeout via :class:`SplitDecision`). Running them
        via :func:`asyncio.gather` keeps the total wall-clock cost at
        roughly one child's duration rather than N, which is the
        whole point of splitting.

        Each returned result is augmented with
        ``parent_vp_id``/``original_vp_id``/``split_clause_index``
        pulled from the child definition so consumers can roll
        results back up to the original VP without re-parsing the
        plan.

        **2026-11-20 — the children ask the stop gate too.** A split
        is a second wave of dispatches: every child starts its own
        sub-agent, on the same plan, with the same money.  The parent's
        gate was asked *before* the split was decided, so a stop that
        lands while the split is being decided would still let the
        children go out — the children ask the gate themselves.  And
        each child that goes out is counted: a child is a verification
        point with its own id, and the ledger answers "was anything
        dispatched while the window was open".
        """
        if not children:
            return []

        plan_id = self._vp_dispatch_plan_id()
        self._assert_vp_dispatch_allowed(plan_id)

        async def _run_one(child: dict) -> dict:
            # ``_run_single_vp_async`` honours the per-VP
            # ``timeout_seconds`` set by SplitDecision and threads
            # the original ``verification_method`` through, so each
            # child runs under the same per-method cap as a fresh
            # top-level VP would.
            # 2026-11-20（派发台账）：子验证点也是一次派发 —— 它有自己
            # 的 id，是台账该记的一笔。记在**派出去之前**，与父验证点
            # 同一条规矩。
            self._note_vp_dispatch(plan_id)
            result = await self._run_single_vp_async(child)
            # Propagate the trace-back metadata onto the result so
            # downstream consumers can correlate child → parent
            # without re-reading the plan.
            result["parent_vp_id"] = child.get("parent_vp_id", parent_vp.get("id", ""))
            result["original_vp_id"] = child.get("original_vp_id", parent_vp.get("id", ""))
            result["split_clause_index"] = child.get("split_clause_index")
            return result

        return await asyncio.gather(*[_run_one(child) for child in children])

    @staticmethod
    def _aggregate_split_results(
        parent_vp: Dict[str, Any],
        child_results: List[Dict[str, Any]],
    ) -> Dict[str, Any]:
        """Roll sub-VP results back up into a single parent verdict.

        Triggered after :meth:`_split_vp_on_timeout` decomposes a
        timed-out parent VP into clause-level sub-VPs. The parent's
        ``status`` was ``"SPLIT"`` while children were running; once
        the children are done we need a single terminal status to
        surface in the report (the LLM judgment step doesn't know how
        to roll a SPLIT up to PASSED/FAILED on its own).

        Terminal-state matrix:

        * All children ``PASSED`` → parent ``PASSED`` (the split
          was a false alarm; the underlying expectation is met).
        * Any child ``FAILED`` → parent ``FAILED``. The
          ``requirement_deviations`` list is populated **only with
          the failed clauses** so already-passed clauses don't
          pollute the deviation list.
        * All children ``SKIPPED`` → parent stays ``SPLIT``
          (inconclusive; the original timeout wasn't resolved and
          no deviations are recorded). This is the new fourth
          terminal state, distinct from the
          single-VP-internal-partial-failure ``PARTIAL`` case.
        * Mixed (some ``PASSED`` + some ``SKIPPED``, no
          ``FAILED``) → parent ``SPLIT`` with full
          ``subtask_results``/``child_count`` so the report reader
          can see what did and didn't run.

        Boundary semantics:

        * Empty ``child_results`` → :class:`ValueError`. A SPLIT
          with zero children is an illegal state — the splitter
          always produces at least 2 — and silently returning
          ``"SPLIT"`` here would mask a logic bug in the
          splitter.
        * Children with status other than ``PASSED``/``FAILED``/
          ``SKIPPED`` (e.g. ``"timeout"``, ``"PARTIAL"``) are
          treated as not-yet-terminal; they are *not* aggregated
          into PASSED/FAILED/SPLIT, and their presence forces the
          parent to ``SPLIT`` so downstream retry paths know the
          split didn't fully resolve.
        """
        if not child_results:
            raise ValueError(
                "child_results is empty — cannot aggregate split results "
                "(a SPLIT VP must have at least one child result)"
            )

        parent_id = parent_vp.get("id", "unknown") if isinstance(parent_vp, dict) else "unknown"

        statuses = [c.get("status", "UNKNOWN") for c in child_results]
        non_terminal = {"timeout", "PARTIAL", "UNKNOWN"}
        has_non_terminal = any(s in non_terminal for s in statuses)

        failed_children = [c for c in child_results if c.get("status") == "FAILED"]
        passed_children = [c for c in child_results if c.get("status") == "PASSED"]
        skipped_children = [c for c in child_results if c.get("status") == "SKIPPED"]

        # --- All PASSED → parent PASSED ---
        if passed_children and not failed_children and not skipped_children and not has_non_terminal:
            return {
                "id": parent_id,
                "status": "PASSED",
                "actual_result": "All split children PASSED",
                "reasons": ["All split children PASSED"],
                "subtask_results": list(child_results),
                "child_count": len(child_results),
            }

        # --- Any FAILED → parent FAILED (deviations only from failed clauses) ---
        if failed_children:
            deviations: List[Dict[str, Any]] = []
            for child in failed_children:
                deviations.append(
                    {
                        "verification_point_id": child.get("id", ""),
                        "clause_index": child.get("split_clause_index"),
                        "type": "missing",
                        "description": child.get("actual_result", ""),
                        "severity": "high",
                        "evidence": child.get("evidence", ""),
                    }
                )
            return {
                "id": parent_id,
                "status": "FAILED",
                "actual_result": f"{len(failed_children)} split child(ren) FAILED",
                "reasons": [f"{len(failed_children)} split child(ren) FAILED"],
                "subtask_results": list(child_results),
                "child_count": len(child_results),
                "requirement_deviations": deviations,
            }

        # --- All SKIPPED → parent SPLIT (no deviations, no subtask_results) ---
        if skipped_children and not passed_children and not has_non_terminal:
            return {
                "id": parent_id,
                "status": "SPLIT",
                "actual_result": "All split children SKIPPED",
                "reasons": ["All split children SKIPPED"],
            }

        # --- Mixed (PASSED+SKIPPED, or any non-terminal status) → SPLIT ---
        return {
            "id": parent_id,
            "status": "SPLIT",
            "actual_result": "Mixed split children statuses",
            "reasons": ["Mixed split children statuses"],
            "subtask_results": list(child_results),
            "child_count": len(child_results),
        }

    def _enter_repairing_state(self, vp_id: str) -> None:
        """Transition the plan to ``verification_repairing`` after a
        hard-timeout-triggered auto-split so the operator / Feishu
        card sees a meaningful state instead of "stalled".

        Single-writer rule: this is the ONLY call site that routes
        hard-timeout-driven auto-split into the plan state machine.
        All other plan-state writes go through ``transition_to``.
        The transition is a no-op if the plan is not in
        ``verification_running`` (e.g. already past the round) —
        the auto-split children still run, the operator just won't
        see a phase change.

        Best-effort: never crashes the split over a transition failure.
        The verification results themselves are already persisted
        via :meth:`_split_vp_on_timeout` / ``_run_split_children``.
        """
        plan_state = getattr(self, "plan_state", None)
        if plan_state is None:
            return
        try:
            if plan_state.current_phase == "verification_running":
                plan_state.transition_to("verification_repairing")
                self.persistence.write_verification_point_log(
                    vp_id, "vp_hard_timeout_repair_started",
                    {"vp_id": vp_id},
                )
                if self.logger:
                    self.logger.info(
                        "vp_hard_timeout_repair_started",
                        f"plan transitioned to verification_repairing "
                        f"after hard-timeout split vp_id={vp_id}",
                        task_id=vp_id,
                    )
        except Exception as exc:
            if self.logger:
                self.logger.warning(
                    "vp_hard_timeout_repair_transition_failed",
                    f"could not transition to verification_repairing "
                    f"after vp={vp_id} hard timeout: {exc}",
                    task_id=vp_id,
                )

    async def _llm_split_vp_on_hard_timeout(
        self, vp: dict, hard_timeout_exc: HardTimeoutError,
    ) -> Optional[dict]:
        """Single-clause VP that hit hard timeout → ask LLM how to split.

        Mirrors the contract of :meth:`_split_vp_on_timeout`: returns a
        dict with ``status="SPLIT"`` and ``child_results``, or ``None``
        if the LLM also declines. The LLM is given the VP's
        ``test_command`` + ``expected_result`` and asked to produce N
        smaller test commands (e.g. ``pytest -k`` split, file-glob split,
        ``--timeout``-respecting sub-suites).

        On LLM failure or non-parseable JSON response, returns ``None``
        so the caller falls through to the legacy ``status="timeout"``
        result. The LLM call itself routes through the agent's
        ``coding_tool`` so it inherits the same provider / API key /
        logging as the original VP run.
        """
        from verification_split_llm import LLMVPSplitDecision
        try:
            children = await LLMVPSplitDecision.should_split(
                self, vp,
                {
                    "status": "hard_timeout",
                    "reasons": [str(hard_timeout_exc)],
                    "elapsed": getattr(hard_timeout_exc, "elapsed", None),
                    "total_sec": getattr(hard_timeout_exc, "total_sec", None),
                },
            )
        except HardTimeoutError:
            # LLM split itself hit a hard cap. Bail out — don't recurse
            # into another 1-hour cap.
            if self.logger:
                self.logger.warning(
                    "vp_hard_timeout_llm_split_bail",
                    f"LLMVPSplitDecision itself hit HardTimeoutError for "
                    f"vp_id={vp.get('id', '?')} — falling through to "
                    f"plain timeout verdict",
                    task_id=vp.get("id", "?"),
                )
            return None
        except Exception as exc:
            # 2026-12-13 (review round 3, finding 5).  "The LLM call
            # failed" and "the provider chain ran out of budget" are two
            # different facts, and this arm used to fold the second into
            # the first: returning ``None`` makes the caller record a
            # ``status="timeout"`` verdict — a statement about the
            # verification point, made by a provider that had no room to
            # say anything — and the round carries on.
            #
            # The typed signal goes up instead, and the round above parks
            # on it.  "Do not split" is only the right answer when the
            # model was reachable and declined.
            _quota_exhausted = self._quota_exhaustion_signal(exc)
            if _quota_exhausted is not None:
                raise _quota_exhausted from exc
            if self.logger:
                self.logger.warning(
                    "vp_hard_timeout_llm_split_failed",
                    f"LLMVPSplitDecision raised for "
                    f"vp_id={vp.get('id', '?')}: {exc}",
                    task_id=vp.get("id", "?"),
                )
            return None

        if not children:
            return None
        self.persistence.write_verification_point_log(
            str(vp.get("id", "")), "vp_subtask_llm_split",
            {
                "vp_id": str(vp.get("id", "")),
                "N": len(children),
                "child_vp_ids": [c.get("id") for c in children],
            },
        )
        child_results = await self._run_split_children(vp, children)
        return {
            "id": str(vp.get("id", "")),
            "status": "SPLIT",
            "method": str(vp.get("verification_method", "")),
            "child_results": child_results,
            "split_kind": "llm_hard_timeout",
        }

    async def _execute_verification_point_inner(
        self, vp: dict, method: str, vp_id: str
    ) -> dict:  # noqa: D401 — kept for backward-compat introspection
        """Backwards-compat shim; the canonical path is :meth:`_run_single_vp_async`.

        Per the PRD decision point on parent/sub-agent boundary, the
        per-method executors (``_execute_code_review``,
        ``_execute_ui_validation``, ``_execute_api_test``) have been
        removed and per-VP work is delegated to
        :class:`VerificationSubAgent`. This shim is retained so legacy
        call-sites (and any introspection) that import the attribute
        do not blow up with :class:`AttributeError`. It is not part of
        the runtime path.
        """
        return {
            "id": vp_id,
            "status": "FAILED",
            "actual_result": (
                "per-method executors retired; use VerificationSubAgent.run()"
            ),
            "reasons": [
                "per-method executors retired; use VerificationSubAgent.run()"
            ],
            "evidence": (
                "verification_agent._execute_verification_point_inner is a "
                "backward-compat shim; the canonical path is "
                "_run_single_vp_async → _delegate_to_sub_agent"
            ),
        }

    def _detect_venv_activate(self) -> Optional[str]:  # noqa: D401 — kept for backward compat
        """Backward-compat shim. Per-VP execution is delegated to
        :class:`VerificationSubAgent` which builds its own shell
        environment. This shim is retained only so legacy call-sites
        that introspect the attribute don't blow up with
        :class:`AttributeError`; it always returns ``None``.
        """
        return None

    def _wrap_command_with_env(self, test_command: str) -> str:  # noqa: D401 — kept for backward compat
        """Backward-compat shim. Per-VP execution is delegated to
        :class:`VerificationSubAgent` which builds its own shell
        environment. This shim is a no-op that returns
        ``test_command`` unchanged.
        """
        return test_command

    # -----------------------------------------------------------------------
    # Phase 3: Judgment
    # -----------------------------------------------------------------------

    def generate_verification_report(self, execution_results: Optional[dict] = None,
                                      retry_llm: int = 3) -> dict:
        """
        Phase 3: Generate verification report with pass/fail judgment.

        Args:
            execution_results: Optional execution results (loads from file if not provided)
            retry_llm: Number of retries for LLM calls

        Returns:
            Verification report dict
        """
        print("[Verification] Phase 3: Generating verification report...")

        # Load execution results if not provided
        if execution_results is None:
            # Preferred path: read from SQLite
            # (``plan_verification.execution_results``). Falls back to
            # the legacy on-disk cache only when SQLite is unavailable
            # (e.g. fresh install before migrate() has run).
            execution_results = self._load_execution_results()
            if execution_results is None:
                raise FileNotFoundError(
                    "Execution results not found. Run execute_verification_plan first."
                )

        # Aggregate any SPLIT VPs into terminal statuses (PASSED / FAILED /
        # SPLIT) so the LLM judgment step and downstream consumers see a
        # single, settled status per VP instead of an unfolded
        # ``status="SPLIT" + child_results=[...]`` envelope.
        execution_results = self._aggregate_split_vps(execution_results)

        # Generate report using LLM
        prompt = self._build_judgment_prompt(execution_results)

        for attempt in range(retry_llm):
            # 2026-09-14: keep the round log fresh while the judgment LLM
            # call runs (provider retries can take minutes) — otherwise
            # the watchdog's staleness check sees a silent plan dir and
            # kills a healthy round.
            #
            # 2026-09-15: no explicit ``timeout`` — the
            # call inherits the unified 900s silence / 1800s idle / 1h
            # ceiling rules rather than replacing the 900s window with a
            # smaller number.
            self._judgment_heartbeat("report_judgment")
            try:
                report_data = self._query_with_heartbeat(
                    prompt=prompt,
                    system_instruction=VERIFICATION_JUDGMENT_SYSTEM_PROMPT,
                    phase="judgment",
                )

                # Validate structure
                required_fields = ["overall_status", "verification_results"]
                for field in required_fields:
                    if field not in report_data:
                        raise ValueError(f"Missing required field: {field}")

                # 2026-12-15 (the void-VP false failure): the judgment
                # layer may judge this round's results; it may not **add**
                # criteria.  It has the tool access to read the plan file
                # and the previous round's report off disk, and on
                # 2026-12-15 it did exactly that: it wrote entries for
                # three criteria the plan had retired (VP-019 / VP-026 /
                # VP-027), and the stale verdict of one of them decided the
                # whole round — ``overall_status: FAILED`` for a round in
                # which all 56 points the plan asks for passed.
                #
                # So the entries the round never asked about are taken out
                # here, at the layer that lets them in, and the round's
                # verdict is re-derived from what is left (the derivation
                # reads the entries — the entries are the evidence).
                report_data, invented_vp_ids = _drop_unasked_verdicts(
                    report_data, execution_results,
                )
                if invented_vp_ids:
                    print(
                        "[Verification] the judgment layer wrote entries for "
                        "criteria this round never asked about — dropped: "
                        + ", ".join(invented_vp_ids)
                    )
                    report_data["overall_status"] = _derive_overall_status(
                        report_data.get("verification_results", []),
                        report_data.get("requirement_deviations"),
                    )

                # Trust the executor's PASSED verdicts. The Phase 3 LLM
                # is instructed to act as a "senior QA engineer" and may
                # downgrade PASSED VPs to PARTIAL based on subjective
                # concerns (test_command design choices, grep-marker
                # patterns, coverage interpretation). When the executor
                # has no FAILED verdicts, those LLM-emitted PARTIAL
                # downgrades are noise — restore the executor's verdict
                # so overall_status reflects reality (the spec's
                # zero-tolerance-for-skipping contract still leaves room
                # for actual failures, but speculation about test
                # methodology is not a failure).
                #
                # 2026-09-11: the previous code
                # used ``if not any(s == "FAILED" for s in execution_verdicts)``
                # which suppressed LLM FAILED verdicts whenever the
                # executor passed every VP. That was wrong — a VP can have
                # an executor verdict PASSED (cargo test exit 0) and an
                # LLM verdict FAILED (the diff violates a frozen-behaviour
                # constraint). The auto-loop
                # overwrote FAILED→PASSED, skipped the
                # repair-task-generation path, and the plan never got
                # repair tasks added to state.db.plan_tasks. Tighten
                # the gate: only restore PARTIAL downgrades, never
                # FAILED. An executor PASS + LLM FAILED must surface
                # as FAILED so the orchestrator routes to repair.
                execution_verdicts = {
                    er.get("id"): er.get("status")
                    for er in execution_results.get("execution_results", [])
                }

                # 2026-09-16 两阶段：被门禁延后的 Phase 2 全量关卡，
                # 判定权在执行器，不在 Phase 3 LLM。这些关卡**根本没执行**，
                # LLM 只能对着"没有结果"猜一个 FAILED/SKIPPED —— 猜成 FAILED
                # 会污染失败统计并把修复任务引到错误靶子（去"修"一个没跑过的
                # 全量门禁）。这里强制还原为 DEFERRED，并从需求偏离里摘掉。
                # 2026-11-06（VP-016 根因）：计划里的 Phase 2 关卡若本轮
                # **没有裁决**，它是「本轮没问过」，不是「跑挂了」——
                # 无论判定 LLM 写的是 FAILED 还是 SKIPPED，一律还原成
                # DEFERRED，并把它的需求偏离摘掉。
                #
                # 这一层是记账层的兜底（执行器侧 L1、投影侧 L2）：即使账本里
                # 查无此关卡，报告层也不会把「没跑过的门禁」报成失败 ——
                # 那条「失败」会按 ``deliverable_defect`` 买下一条去修一个
                # 没跑过的门禁的任务，并在 legacy-v2 规则下把判定层的散文
                # 哈希成指纹（措辞一变指纹就变 → 循环永远说「根因已演进」）。
                #
                # 2026-11-09（判定/记账层）：判据从「账本里已经标了 DEFERRED
                # 的**残余**」改成「**本轮有没有裁决**」—— 全集是计划自己的
                # Phase 2 列表（``verification_phases.is_final_gate`` over
                # ``execution_results['verification_points']``），与投影层共用
                # 同一份判据（见 :func:`_deferred_gate_ids`）。
                deferred_ids = _deferred_gate_ids(
                    execution_results, execution_verdicts,
                )
                if deferred_ids:
                    for vr in report_data.get("verification_results", []):
                        if str(vr.get("id")) in deferred_ids:
                            vr["status"] = "DEFERRED"
                            if not (vr.get("actual_result") or "").strip():
                                vr["actual_result"] = (
                                    "本轮没被问过：Phase 2 全量关卡本轮延后"
                                    "（前置关卡未通过，它没有被派发）"
                                )
                    report_data["requirement_deviations"] = [
                        d for d in (report_data.get("requirement_deviations") or [])
                        if str(d.get("verification_point_id")) not in deferred_ids
                    ]
                    # The round's verdict comes from the one derivation
                    # (:func:`_derive_overall_status`, R4).  A deferred
                    # gate was never asked, so the round did not judge
                    # it — and a round that did not judge it cannot say
                    # it passed.  (The verdict is derived from the
                    # entries, never from the judgment LLM's own
                    # summary: the entries are the evidence.)
                    report_data["overall_status"] = _derive_overall_status(
                        report_data.get("verification_results", []),
                        report_data.get("requirement_deviations"),
                    )

                # 2026-11-09（负控）：判定层把一个**真跑了并红了的**关卡写成
                # DEFERRED 时，按账本还原成 FAILED ——「本轮没被问过」只对没被
                # 问过的关卡成立。真失败被洗成延后，修复环就不收敛。
                #
                # 2026-12-07（VP-049 事故）：不再传 ``deferred_ids`` —— 那份名单
                # 是这份还原唯一需要它的场景的**入口**，拿它当跳过条件等于让负控
                # 对唯一需要它的情况空转。判据换成「本轮到底有没有真跑」。
                if _restore_ran_gate_failures(
                    report_data, execution_results,
                ):
                    report_data["overall_status"] = _derive_overall_status(
                        report_data.get("verification_results", []),
                        report_data.get("requirement_deviations"),
                    )

                # 2026-11-10（VP-013）：门禁预算用尽时写下的是
                # ``INCONCLUSIVE``（``verification_ci_runner.
                # STATUS_INCONCLUSIVE``）——「**没能下结论**」，不是「交付物
                # 坏了」。判定层的词表里没有这个词（只有 PASSED / FAILED /
                # SKIPPED / PARTIAL），所以它对一条 INCONCLUSIVE 只能猜一个
                # SKIPPED：这一轮看上去「没人判过」，操作员的问题没人问，
                # 计划一路转到 max_rounds。
                #
                # 账本是权威（门禁自己写下的结论），报告层按账本还原它的身份
                # —— 与上面 DEFERRED 的还原同形。还原跑在**环境阻塞排除之前**：
                # 那一层只管 BLOCKED / invalid_env，两条链路互不干涉。
                #
                # 还原函数自己重推 overall_status（同一份派生：条目才是证据）。
                _restore_inconclusive_verdicts(report_data, execution_results)

                # 2026-11-18（VP-032）：一轮**什么都没验出来**的时候，
                # 判定层只能猜一个 FAILED —— 它的词表里没有 UNKNOWN。
                # FAILED 带着默认的 ``deliverable_defect`` 落进报告，
                # 于是凭空买下一条去修一个没人验过的东西的任务。
                #
                # 这一层按条目自己的话（「未产生任何结论 / no
                # conclusion」）把它还原成 ``UNKNOWN`` —— 框架早就有
                # 这个词，它不进任何桶，也不触发 Phase 2 的 DEFERRED
                # 连锁。执行器真判过失败的条目不在此列（负控见
                # :func:`_restore_no_conclusion_verdicts`）。
                _restore_no_conclusion_verdicts(report_data, execution_results)

                if not any(s == "FAILED" for s in execution_verdicts.values()):
                    for vr in report_data.get("verification_results", []):
                        vid = vr.get("id")
                        if vid and execution_verdicts.get(vid) == "PASSED" and vr.get("status") == "PARTIAL":
                            # LLM-emitted subjective PARTIAL on a VP
                            # the executor marked PASSED → restore.
                            vr["status"] = "PASSED"
                    # Re-derive overall_status from the corrected list,
                    # by the same derivation the accounting layer uses.
                    report_data["overall_status"] = _derive_overall_status(
                        report_data.get("verification_results", []),
                        report_data.get("requirement_deviations"),
                    )

                # 2026-11-12 (VP-014): an api_test point is graded by the
                # framework — the request goes out, every declared
                # assertion is evaluated, and the verdict is the
                # assertions' verdict.  The judgment LLM only sees a
                # summary of that, and it wrote VP-014 down as FAILED
                # even though the executor had evaluated five assertions
                # and every one of them had passed (``assertions_failed``
                # empty, ``assertions_passed`` non-empty) — the report
                # then contradicted its own evidence.
                #
                # The executor gets the last word on those points, and
                # only on those: a ``code_review`` point keeps the
                # judgment LLM's FAILED, because that method reads the
                # diff the executor never sees.
                #
                # This runs **independently** of the PARTIAL gate above:
                # that gate only fires when the executor had no FAILED at
                # all, and the round that produced VP-014 had one — so
                # waiting for that gate would leave the bug in place.
                report_data, restored_api_vps = (
                    self._restore_executor_api_test_verdicts(
                        report_data, execution_results,
                    )
                )
                if restored_api_vps:
                    # The round's verdict comes from the entries (R4), so
                    # it is re-derived from the corrected list — by the
                    # same derivation the accounting layer uses.
                    report_data["overall_status"] = _derive_overall_status(
                        report_data.get("verification_results", []),
                        report_data.get("requirement_deviations"),
                    )
                    for restored_id in restored_api_vps:
                        # The audit line is best-effort: a report that
                        # cannot be written because the round log is
                        # closed would lose its verdict entirely.
                        try:
                            self._safe_log_freshness_event(
                                restored_id,
                                "api_test_verdict_restored",
                                {
                                    "vp_id": restored_id,
                                    "reason": "executor_assertions_all_passed",
                                },
                            )
                        except Exception:  # noqa: BLE001
                            pass

                # 2026-11-03 (infra-vs-defect): the failure class of
                # every entry.  The judgment LLM's output schema has no
                # slot for it, so without this the report lands on disk
                # unclassified and every downstream reader reads an
                # infrastructure failure as ``deliverable_defect`` — the
                # class that buys a repair task.  The executor knows
                # which one it was, so the executor's classification is
                # what the report says.
                #
                # It runs **before** the exclusion below, because the
                # exclusion rewrites the entries it touches (a blocked
                # or an invalid-env entry keeps its classification), and
                # a classification written after it would miss them.
                report_data = self._backfill_failure_classes(
                    report_data, execution_results,
                )

                # 2026-11-05（arch 决策点 5）：把账本的复用标记回填到报告
                # 条目上。判断阶段的 LLM 看不到「这条结论是复用来的」——
                # 不回填，报告里「本轮真跑」与「复用」就长得一模一样。
                report_data = self._backfill_reuse_markers(
                    report_data, execution_results,
                )

                # 2026-11-03 (arch decision point 2 — infra 的跨轮有界
                # 重试): 把这一轮 infra 的失败记进跨轮重试账本。
                #
                # 它必须跑在上面的回填**之后**：过滤依据就是回填出来的
                # ``failure_class`` —— 回填之前条目根本没有分类，一条
                # infra 也认不出来。而认不出来就意味着这条要么漏记，
                # 要么被当成缺陷记进去（后者更糟：把交付物的缺陷记成环境
                # 失败，等于用产品的错误花掉环境的重试预算）。
                #
                # 账本坏了不打断报告生成 —— 记账是辅助，报告才是交付物。
                self._record_infra_attempts(report_data)

                # 2026-11-03（arch 决策点 3 —— 基础设施未解决就停，不进迭代）：
                # 把这一轮用完 infra 重试预算的点落成"基础设施未解决"终态，
                # 并把这一轮的失败按类分开数。
                #
                # 顺序：**先记账，再问谁超限**。用完预算的正是**这一轮**，所以
                # 这个问题必须在记账之后问 —— 早问一轮，账本就永远慢一轮：花掉
                # 预算的那一轮看上去还"可以重试"，报告会再要一次账本已经不肯
                # 给的尝试。
                #
                # 标记把条目从 FAILED 改成 BLOCKED：FAILED 是关于交付物的判决，
                # 而这个点**根本没被判过** —— 问都没问到产品。
                #
                # 它跑在下面的排除**之前**：排除会重写它碰到的条目，而在排除
                # 之后写的分类会漏掉它们。
                report_data = self._mark_infrastructure_unresolved(
                    report_data, self._exhausted_infra_vp_ids(),
                )
                report_data["failure_class_counts"] = self._failure_class_counts(
                    report_data, self._defined_vp_ids(),
                )

                # 2026-10-25 (repair-r1-32): the accounting of the
                # environment-blocked entries.  It runs **after** every
                # verdict correction above, so it has the last word on
                # the round's verdict: a point the environment stopped
                # is kept in the report and annotated, but it is not a
                # failure and it does not make the round red.  A genuine
                # failure is not touched.
                report_data = self._exclude_environment_blocked_from_failures(
                    report_data, execution_results,
                )

                # 2026-12-12 (second review): the round's verdict is
                # **derived**, and the derivation knows about requirement
                # deviations.
                #
                # The judgment LLM writes ``overall_status`` itself, and
                # it says PASSED whenever every point's own check
                # passed — which is exactly what happens in a round that
                # deviates from the requirement.  The report then
                # claimed the round was fine while the very same report
                # listed the deviations, and the repair path (which
                # reads that report) never ran: the plan was published
                # as passed with the deviations in it.
                #
                # So the verdict is re-derived here — after every
                # restoration above has run, so the deviations that
                # remain are the ones that survived — and it is
                # written back only when the two disagree about
                # "passed".  Everything else the judgment layer said is
                # left alone: this is not a second verdict, it is the
                # one verdict that refuses to call a deviating round
                # passed.
                if (
                    str(report_data.get("overall_status") or "").upper()
                    == "PASSED"
                    and _has_requirement_deviations(
                        report_data.get("requirement_deviations"),
                    )
                ):
                    report_data["overall_status"] = _derive_overall_status(
                        report_data.get("verification_results", []),
                        report_data.get("requirement_deviations"),
                    )

                # Add metadata
                report_data["generated_at"] = datetime.now().isoformat()
                report_data["plan_id"] = self.plan_dir.name
                report_data["project_dir"] = str(self.project_dir)
                # 2026-10-25 (repair-r1-26): the report says out loud
                # when the round was about the environment rather than
                # about the product.  The upper layer reads this to
                # decide between re-running the round and repairing the
                # product — and the answer must not depend on reading
                # twelve identical reasons.
                if self._environment_blocked:
                    report_data["environment_blocked"] = True
                    report_data["environment_blocked_reason"] = (
                        self._environment_blocked_summary()
                    )

                # Compute execution_profile (static budget projection
                # consumed by the bridge UI). The profile mirrors
                # ExecutionProfileGenerator's contract and is derived
                # from the aggregated execution_results so the LLM-
                # emitted report and the profile agree on the same
                # set of verification points.
                report_data["execution_profile"] = ExecutionProfileGenerator(
                    execution_results,
                    vp_capacity=self._report_vp_capacity(),
                ).build()

                # 2026-12-07：写边界**读** ``confirmed_defects``（见
                # :func:`_confirmed_defects`），而判定层从来不写它 —— 补上，
                # 让那份名单和条目说同一件事。跑在所有还原之后。
                report_data["confirmed_defects"] = _confirmed_defects(
                    report_data, self._defined_vp_ids(),
                )

                # Save report using persistence manager
                self.persistence.update_report(report_data)

                print(f"[Verification] Generated report: {report_data['overall_status']}")
                return report_data

            except ApiError as e:
                # 2026-12-12 — the same rule as the plan generation above:
                # a provider chain that ran out of budget is not a reason
                # to spend the retry budget on a prompt nobody can serve.
                # The typed signal goes up so the caller PARKS the round
                # and comes back to it, instead of recording a report
                # that says "we looked and there was nothing to look
                # at".
                _quota_exhausted = self._quota_exhaustion_signal(e)
                if _quota_exhausted is not None:
                    raise _quota_exhausted from e
                print(f"[Verification] LLM API error (attempt {attempt + 1}/{retry_llm}): {e}")
                if attempt == retry_llm - 1:
                    raise
            except Exception as e:
                # The typed quota signal is not "the report could not be
                # written".  It is the chain running dry, and it has to
                # reach the caller as itself so the round is parked.
                #
                # 2026-12-13 (review round 3, finding 2): the classifier
                # is asked about EVERY exception here, not only about the
                # ``ApiError`` the arm above handles.  The scene gate's
                # ``SceneProviderUnavailable`` is not an ``ApiError`` —
                # no HTTP request ever answered it — so its two capacity
                # reasons used to reach this arm and fall through to the
                # fallback report: "we looked and there was nothing to
                # look at", said by a provider that had no room to say
                # anything.
                if isinstance(e, QuotaWaitExhausted):
                    raise
                _quota_exhausted = self._quota_exhaustion_signal(e)
                if _quota_exhausted is not None:
                    raise _quota_exhausted from e
                print(f"[Verification] Error generating report (attempt {attempt + 1}/{retry_llm}): {e}")
                # 2026-10-23 (incident A, second retry chain): a
                # DETERMINISTIC local error — the dispatch's working
                # directory is gone, is not a directory, or cannot be
                # entered — cannot be healed by another attempt. The
                # generic handler used to spend the whole retry budget
                # on it (three dispatches, no backoff) and then produce
                # the same fallback report, so the only thing the extra
                # attempts bought was cost and a "retrying" log line
                # that buried the real cause. Short-circuit to the
                # fallback report instead.
                #
                # Only THIS class of failure is short-circuited.
                # ``ApiError`` keeps its own branch above (provider-side,
                # with its own retry semantics), and everything else
                # — timeouts, provider outages, programming mistakes —
                # still runs the full ``retry_llm`` budget below.
                if is_deterministic_local_error(e):
                    print(
                        "[Verification] Deterministic local error "
                        "(not retrying): "
                        f"{e}"
                    )
                    return self._persist_fallback_report(execution_results)
                if attempt == retry_llm - 1:
                    # Generate minimal report on total failure
                    return self._persist_fallback_report(execution_results)

        return self._persist_fallback_report(execution_results)

    def _build_judgment_prompt(self, execution_results: dict) -> str:
        """Build prompt for verification report generation."""
        verification_points = execution_results.get("verification_points", [])
        execution_results_list = execution_results.get("execution_results", [])

        # Format results for LLM
        parts = ["## 验证计划\n\n"]

        for vp in verification_points:
            parts.append(f"### {vp.get('id')}: {vp.get('title', '')}")
            parts.append(f"- PRD 验收标准: {vp.get('related_prd_criteria', '')}")
            parts.append(f"- 验证方法: {vp.get('verification_method', '')}")
            parts.append(f"- 优先级: {vp.get('priority', '')}")
            parts.append(f"- 预期结果: {vp.get('expected_result', '')}")
            parts.append("")

        parts.append("## 执行结果\n\n")

        for result in execution_results_list:
            vp_id = result.get("id", "unknown")
            status = result.get("status", "UNKNOWN")
            actual = result.get("actual_result", "")
            evidence = result.get("evidence", "")

            parts.append(f"### {vp_id}: {status}")
            parts.append(f"- 实际结果: {actual}")
            parts.append(
                f"- 判定依据: {_render_evidence_for_prompt(evidence)}"
            )
            parts.append("")

        return "\n".join(parts)

    # ------------------------------------------------------------------
    # 2026-11-02 — one heartbeat for both long LLM phases
    # ------------------------------------------------------------------
    #
    # §4 实测：一次 ``coding_query_json`` 跑了 9993 秒，期间**零写入**。
    # planning 阶段（``generate_verification_plan`` 里那次调用）一行进度
    # 都没有；judgment 阶段只有 ``_judgment_heartbeat`` 写的那一行，不是
    # 周期的。于是"在等 provider"和"卡死了"从外面看是同一件事 —— 看门狗
    # 只能按陈旧阈值把一个健康的 round 判死。
    #
    # 修法不是再造一套心跳，而是复用 ``coding_tool._QueryProgressReporter``
    # （任务 9 建的）。两处不同：
    #
    #   * 阶段名 —— reporter 默认写 ``elapsed``；这里按调用点写成
    #     ``planning`` / ``judgment``，看的人一眼知道卡在哪一段。
    #   * 主人 —— coding_tool 内部那一份只在它自己有 logger 时才存在
    #     （``ClaudeCodingTool()`` 默认 ``logger=None``，于是一个线程都
    #     不长，这正是那 9993 秒零写入的原因）。这一份由 agent 持有，
    #     写进 agent 自己的 ``ExecutionLogger``（``execution.log``）——
    #     看门狗读的三个文件之一就是它。
    #
    # ``finally`` 里停 reporter：异常路径也必须停 —— 活过自己那次调用的
    # 心跳会把下一段等待的日志写脏。

    def _query_with_heartbeat(
        self,
        prompt: str,
        system_instruction: Optional[str] = None,
        phase: str = "elapsed",
        **kwargs,
    ) -> dict:
        """调用 ``coding_tool.query_json``，期间周期性地写一行进度。

        参数与返回值和 ``coding_tool.query_json`` 完全一致：``phase``
        之外的都原样透传，返回值原样返回，异常也原样抛出。多出来的只有
        一件事 —— 调用期间日志里会周期性地出现::

            [CODING_QUERY_PROGRESS] {"elapsed_sec": 120.0, "phase": "planning"}
        """
        reporter = self._make_query_progress_reporter(phase)
        reporter.start()
        try:
            return self.coding_tool.query_json(
                prompt=prompt,
                system_instruction=system_instruction,
                **kwargs,
            )
        finally:
            reporter.stop()

    def _make_query_progress_reporter(
        self, phase: str,
    ) -> _QueryProgressReporter:
        """造一个属于这个 agent 的进度 reporter。

        日志落在 agent 自己的 logger（``execution.log``）—— 看门狗读的
        就是那个文件，所以写在那里才真的能证明"这一段还在动"。
        """
        logger = getattr(self, "logger", None)
        if logger is None:
            return _QueryProgressReporter(None, phase=phase)
        return _QueryProgressReporter(_EventLoggerShim(logger), phase=phase)

    def _judgment_heartbeat(self, stage: str, vp_id: str = "") -> None:
        """Append a liveness line to the round log during Phase 3.

        2026-09-14 (observed live on a production plan): after the last VP
        reports, the round enters the judgment phase — one LLM call for
        the report plus a per-VP supplementary spec/code review — and
        NOTHING in that phase wrote to the plan directory. With a 3600s
        ``VERIFICATION_WATCHDOG_STALENESS_SECONDS`` the watchdog declared
        a healthy, actively-working round ``verification_log_stale`` and
        terminalised it. The watchdog's staleness signal is only as good
        as the log it reads, so the judgment phase now keeps that log
        fresh.

        Best-effort: a missing log file (persistence not started) must
        never break the judgment phase.
        """
        try:
            self.persistence.write_verification_point_log(
                vp_id or "-",
                "judgment_heartbeat",
                {"stage": stage, "vp_id": vp_id},
            )
        except Exception:
            pass

    def _generate_minimal_report(self, execution_results: dict) -> dict:
        """Generate minimal verification report when LLM fails."""
        execution_results_list = execution_results.get("execution_results", [])

        # Count statuses
        status_counts = {"PASSED": 0, "FAILED": 0, "SKIPPED": 0, "PARTIAL": 0}
        for result in execution_results_list:
            status = result.get("status", "SKIPPED")
            if status in status_counts:
                status_counts[status] += 1

        # The verdict is the round's one derivation, not a second one
        # written here.  A fallback report that decides for itself is how
        # a round carrying DEFERRED points used to be published as
        # PASSED: ``status_counts`` has no tier for DEFERRED, so the
        # points the round could not judge simply vanished from the
        # arithmetic.  ``_derive_overall_status`` reads a DEFERRED entry —
        # or an environment-blocked one — as "unjudged", which is
        # SKIPPED, never PASSED.
        overall_status = _derive_overall_status(execution_results_list)

        report = {
            "overall_status": overall_status,
            "summary": f"自动生成报告: {status_counts['PASSED']} 通过, {status_counts['FAILED']} 失败, {status_counts['SKIPPED']} 跳过, {status_counts['PARTIAL']} 部分",
            "verification_results": execution_results_list,
            "requirement_deviations": [],
            "execution_profile": ExecutionProfileGenerator(
                execution_results, vp_capacity=self._report_vp_capacity()
            ).build(),
            "generated_at": datetime.now().isoformat(),
            "plan_id": self.plan_dir.name,
            "project_dir": str(self.project_dir)
        }
        # 2026-10-29 (VP-030, R0): the fallback report's entries are the
        # executor's own entries — there is no judgment LLM to copy a
        # payload from — so the payload is attached here, as a field of
        # its own.  Without it the fallback report's failure has nothing
        # but prose to fingerprint, and the prose is reworded every
        # round.
        return self._attach_failed_assertions(report, execution_results)

    def _persist_fallback_report(self, execution_results: dict) -> dict:
        """Build the minimal report AND write it to disk.

        2026-09-14 (Bug B) — ``_generate_minimal_report`` returns its
        dict to the caller only; nothing ever wrote it.  When all
        Phase-3 judgment attempts fail (bogus ``HardTimeoutError``,
        unparseable JSON, provider outage, …) that left
        ``plans/{id}/verification_report.json`` holding the PREVIOUS
        round's snapshot: ``snapshot_round_results`` +
        ``clear_round_results`` run at round start, so the on-disk
        top-level ``verification_results`` is already empty by then.

        Downstream, ``extract_failed_vps_with_paths`` reads that stale
        file to decide which VPs the repair generator must address.  For
        an earlier plan's round 1 actually failed VP-021 /
        VP-034 / VP-036, but the file still described the 2026-09-08
        round (VP-034 only) — two real failures would have been silently
        dropped even if repair generation had succeeded.

        The fallback report carries the authoritative
        ``execution_results`` for the round that just ran, so persisting
        it is what keeps the repair path grounded in reality.  Writing
        is best-effort: a disk error must not turn a degraded report
        into a crashed verification run.
        """
        report = self._generate_minimal_report(execution_results)

        # 2026-12-07：同一条写边界契约（见 :func:`_confirmed_defects`）——
        # 降级报告走的也是 ``update_report``，读者读的是同一份名单。
        report["confirmed_defects"] = _confirmed_defects(
            report, self._defined_vp_ids(),
        )

        # ``rounds`` is owned by ``snapshot_round_results``; a bare
        # overwrite would drop every earlier round's audit trail.
        try:
            existing = self.persistence.load_report() or {}
            if isinstance(existing.get("rounds"), list):
                report["rounds"] = existing["rounds"]
        except Exception as read_exc:  # noqa: BLE001 — best-effort
            logging.getLogger(__name__).warning(
                "fallback_report_read_error: %s", read_exc,
            )

        try:
            self.persistence.update_report(report)
        except Exception as persist_exc:  # noqa: BLE001 — best-effort
            logging.getLogger(__name__).error(
                "fallback_report_persist_error: verification_report.json "
                "still holds the previous round's results — repair "
                "generation will read stale failed-VP evidence: %s",
                persist_exc,
            )
        else:
            logging.getLogger(__name__).warning(
                "fallback_report_persisted: Phase 3 judgment failed for "
                "all attempts; wrote the deterministic minimal report "
                "(%s) from execution_results so downstream repair "
                "generation sees this round's verdicts",
                report.get("overall_status"),
            )
        return report

    def _aggregate_split_vps(self, execution_results: dict) -> dict:
        """Roll up SPLIT VPs in ``execution_results`` to terminal statuses.

        Iterates over every entry in ``execution_results["execution_results"]``
        and, for any entry whose ``status == "SPLIT"`` and that carries a
        non-empty ``child_results`` list, calls
        :meth:`_aggregate_split_results` and replaces the entry's
        status/payload with the aggregated verdict.

        The dict is mutated in place and also returned, mirroring the
        convention used elsewhere in this module (e.g.
        :meth:`_build_judgment_prompt`).

        VPs that are not SPLIT — or SPLIT VPs without child results
        (e.g. a split was rejected by the splitter and the parent was
        left in SPLIT by a future refactor) — pass through untouched,
        so the call is safe to make unconditionally.
        """
        if not isinstance(execution_results, dict):
            return execution_results

        for result in execution_results.get("execution_results", []) or []:
            if not isinstance(result, dict):
                continue
            if result.get("status") != "SPLIT":
                continue
            child_results = result.get("child_results")
            if not child_results:
                continue
            try:
                aggregated = self._aggregate_split_results(
                    parent_vp={
                        "id": result.get("id", "unknown"),
                        "parent_vp_id": result.get("parent_vp_id"),
                        "status": "SPLIT",
                    },
                    child_results=child_results,
                )
            except ValueError:
                # Empty child list is an illegal state but must not
                # take the whole report down — leave the entry alone
                # and let the LLM surface it.
                continue
            # Replace the SPLIT envelope with the terminal verdict.
            # Keep id/parent_vp_id from the original; everything else
            # comes from the aggregation.
            original_id = result.get("id", aggregated.get("id", "unknown"))
            result.clear()
            result.update(aggregated)
            result["id"] = original_id
        return execution_results

    # -----------------------------------------------------------------------
    # Full Workflow
    # -----------------------------------------------------------------------

    def run_full_verification(self, round_number: int = 1, resume: bool = False) -> dict:
        """3-step skeleton: plan → executor → report.

        The parent :class:`VerificationAgent` is a pure orchestrator
        after this refactor. Phase 1 (plan) and Phase 3 (report) LLM
        calls live on the parent; Phase 2 (per-VP execution) is
        delegated to :class:`VerificationExecutor` so the parent
        itself never invokes ``coding_tool.query`` for per-VP work.

        Pipeline:

          1. Open a new verification round (creates the JSONL log).
          2. Phase 1: ask the LLM for a verification plan; the
             existing Phase 1 ``manual_check`` filter is invoked
             inside :meth:`generate_verification_plan` so the plan
             reaching Phase 2 is already clean of
             ``manual_check`` VPs.
          3. Build a :class:`VerificationExecutor` whose
             ``sub_agent_runner`` routes per-VP work to
             :meth:`_run_single_vp_async` (which already delegates
             to :class:`VerificationSubAgent`). Drive the executor
             to completion via :meth:`VerificationExecutor.run` —
             the executor owns the layer-by-layer traversal and
             the L1→L2 short-circuit.
          4. Project the executor's collected verdicts back to the
             legacy ``execution_results`` envelope so Phase 3 sees
             the same shape it has always seen. On any exception
             inside the executor, build a minimal FAILED envelope
             so the orchestrator still receives a report with
             ``overall_status``.
          5. Phase 3: produce the verification report.

        Args:
            round_number: 1-indexed verification round number.
            resume: When ``True``, skip the ``_clear_verification_state_files``
                call so the on-disk verdict cache (loaded into
                ``_completed_items``) lets :meth:`BaseExecutor.run`
                skip already-PASSED VPs via its
                ``completed_set = self._completed_items | ...`` filter
                (line 344). The default ``False`` keeps the historic
                "always start from a clean slate" behaviour: clearing
                the cache ensures that a VP whose ``test_command``
                changed since the last run gets re-executed rather
                than silently suppressed by a stale verdict. The
                resume path is opt-in because the safety guarantee
                is more important than the LLM-token savings in
                most cases.

        Returns:
            The final :func:`generate_verification_report` dict with
            ``overall_status`` / ``verification_results`` /
            ``requirement_deviations`` / ``execution_profile`` etc.
        """
        print(
            f"[Verification] Starting 3-step workflow (Round {round_number}, "
            f"resume={resume})..."
        )

        # The "clean slate" guard at the start of run_full_verification
        # is what makes a stale cache (verdicts from a previous run
        # with a different verification_plan.json) safe. Skipping it
        # on resume is the entire point of the resume=True path —
        # without that, the executor would re-run every VP from
        # scratch even when the verdict cache has stable results.
        if not resume:
            self._clear_verification_state_files()

        self.start_verification_round(round_number)

        # 2026-10-14：每一轮开头重置两个「本轮」状态。
        #
        # ``_freshness_cache`` 的 docstring 一直声称自己由 orchestrator
        # 在轮次之间清空，但全仓没有任何一处调用 ``clear()`` —— 它从
        # ``__init__`` 活到 orchestrator 析构，上一轮的 stale 判决会被带进
        # 下一轮。现在这里真的清，文档与代码才对得上。
        #
        # ``_rebuild_coordinator`` 是本轮「同一二进制只重建一次」的依据。
        #
        # 顺序是承重的：这两行必须在下面的 round-start preflight **之前**。
        # preflight 会通过 ``_maybe_rebuild_before_service_start`` 登记本轮的
        # 那次重建；如果先清再 preflight 就对了，但如果把 clear 放到
        # preflight 之后，preflight 的重建会被当成上一轮的残留抹掉，本轮的
        # VP 就会拿到第二次重建。
        self._freshness_cache.clear()
        self._rebuild_coordinator.clear()

        # 2026-10-29（base drift 预检）：生成计划**之前**先确认分支没有落后
        # base。落后的分支验的是自己的陈旧 —— 测试挂掉是因为 base 改了契约，
        # 不是因为被测功能坏了。
        #
        # 冲突是唯一的阻断结果：脏树、git 失败、跳过、关闭都只是这次检查自己
        # 的家务，不该花掉本轮的验证点。
        #
        # 每轮只跑一次，而且不进 VP 循环 —— 跑进循环里会在本轮脚下再合一次
        # base，本轮的报告也会取决于它碰巧有几个验证点。
        blocked = self._run_base_drift_preflight()
        if blocked is not None:
            try:
                self.persistence.update_report(blocked)
            except Exception as exc:  # noqa: BLE001 - a report is a nicety
                logger.warning(
                    "[base_drift] could not write the blocked report: %s", exc,
                )
            print(
                f"[Verification] Round blocked by base drift: "
                f"{blocked.get('summary', '')}"
            )
            return blocked

        # 2026-11-01（二进制新鲜度轮级预检）：生成计划**之前**再确认一次工作树
        # 的构建产物是新的。
        #
        # 预检自己会「看 → 需要就重建 → 再看一遍」：重建能修好就放行，修不好
        # 才给出 BLOCKED。阻断的是**环境**而不是被测功能，所以报告里
        # ``verification_results`` 是空的 —— 本轮一个验证点都没派发过。
        #
        # 放在这里是为了不浪费本轮的 Phase-1 LLM 调用：一个注定 BLOCKED 的
        # 二进制，不该先花一次调用把计划生成出来。
        #
        # 变量名不叫 ``blocked``：上面那个是 base drift 的报告，两个都用
        # ``blocked`` 会让这两段读起来像同一件事。
        binary_blocked = self._run_binary_freshness_round_preflight()
        if binary_blocked is not None:
            try:
                self.persistence.update_report(binary_blocked)
            except Exception as exc:  # noqa: BLE001 - a report is a nicety
                logger.warning(
                    "[binary_freshness] could not write the blocked report: %s",
                    exc,
                )
            print(
                f"[Verification] Round blocked by binary freshness: "
                f"{binary_blocked.get('summary', '')}"
            )
            return binary_blocked

        plan_data = self.generate_verification_plan()

        # 2026-09-16 service-freshness preflight ("VP0"): before the
        # executor dispatches the FIRST VP, make sure every service
        # port referenced by the plan is live and running current
        # code. Without this, api_test / ui_validation VPs race a
        # dead or stale server process and fail with
        # connection-refused noise (2026earlier production plan: VP-001/002
        # failed on port 8080 while the disk artefact was fresh and a
        # later VP that restarted the server itself PASSED). Runs
        # once per round — repair rounds re-run it against the new
        # code. Never blocks the round: failures degrade to
        # BLOCKED verdicts on the affected VPs.
        self._preflight_service_freshness(plan_data)

        # 2026-10-25 (repair-r1-33): the services are up — now ask
        # whether they may be **used** at all.  The round's service
        # preflight is asked here, before the executor dispatches
        # anything, so a round whose services are not there spends no
        # verification point on a connection refusal.  A round that is
        # refused produces **no** verdict about the product: it is
        # BLOCKED, and it says so.
        preflight_failure = self._run_round_service_preflight()
        if preflight_failure is not None:
            report = self._build_preflight_blocked_report(preflight_failure)
            try:
                self.persistence.update_report(report)
            except Exception as exc:  # noqa: BLE001 - a report is a nicety
                logger.warning(
                    "[verification_preflight] could not write the blocked "
                    "report: %s", exc,
                )
            print(
                f"[Verification] Round blocked before dispatch: "
                f"{report['summary']}"
            )
            return report

        # 2026-09-18 C2：服务已经由 preflight 起好并登记，这里把 VP 命令里的
        # ``{{svc.<name>.<field>}}`` 展开成真实地址再交给执行器。替换只在
        # 内存里做——磁盘上的计划保留占位符，每轮重新解析，避免换端口后
        # 留下一份写死端口的旧计划。
        plan_data = self._resolve_service_placeholders(plan_data)

        # 2026-10-23（工作树指纹基线）：本轮的树基线在这里取，而且必须取在
        # preflight **之后** —— preflight 可能重建二进制（那会改动工作树），
        # 把重建本身算成"并发变异"就等于一开始就误判。
        #
        # 挂起表在这里清空：它装的是"这一轮里因树动过而没跑成的核对"，
        # 跨轮留着就是上一轮的旧账。
        self._round_tree_fingerprint = self._current_tree_fingerprint()
        self._deferred_evidence_checks = []

        # Step 2: delegate Phase 2 to VerificationExecutor. The
        # parent only sequences the call — per-VP work, layer
        # ordering, and short-circuit all live on the executor.
        #
        # ``executor`` 在 try 之前先落成 ``None``：轮次尾巴上的晚收口要
        # 用它，而执行器**没建成**时那一段必须安静地跳过（不能让一个
        # 未绑定的名字把轮次自己的失败原因盖掉）。
        #
        # 2026-12-07（重跑判定落库）：同一个执行器也发布在 ``self`` 上 ——
        # 环境受阻重跑记下的那条裁决要由**它**盖章（出处 / 定义 / 范围 /
        # 轮次 / 序号），否则下一轮水合回来会把它当「出处失效」摘掉重跑。
        # 发布在 ``self`` 而不是加一个形参：``_rerun_environment_blocked_vps``
        # 是既有轮次会替换的接缝，签名不能动。
        executor = None
        self._round_executor = None
        try:
            executor = self._build_verification_executor(plan_data)
            self._round_executor = executor
            # No width, and no gate. How many verification points run at
            # once is decided per dispatch by the provider slot pool —
            # ``acquire_provider_with_dynamic_capacity`` hands out a slot
            # or does not, from the fleet as it stands that second, and it
            # does so *before* the ``claude`` subprocess is spawned
            # (``coding_tool._run_claude_interactive``), so the pool bounds
            # the LLM calls and the subprocesses together.
            #
            # ``max_parallel=0`` is explicit and is NOT the same as
            # omitting it. ``BaseExecutor.run`` defaults to ``1``, and
            # ``1`` is on the bounded side of ``if max_parallel > 0``:
            # a round that dropped the argument would run one
            # verification point at a time and look perfectly healthy.
            # "0" is the docstring's unbounded sentinel.
            try:
                try:
                    asyncio.get_running_loop()
                except RuntimeError:
                    asyncio.run(executor.run(max_parallel=0))
                else:
                    # Loop is running (e.g. pytest-asyncio test).
                    import nest_asyncio  # type: ignore
                    nest_asyncio.apply()
                    asyncio.run(executor.run(max_parallel=0))
            finally:
                # 2026-11-02（轮次结束隔离越权改动）：护栏拦下的越界写在 plan
                # 目录里留下了拒绝证据；轮次收尾据此把工作树里可能漏网的越权
                # 改动存成 patch，并把树还原到基线。
                #
                # 位置承重：必须在 deferred 核对重跑**之前** —— 核对是对着
                # **活的**树做的，树还原了它才能对一棵干净的树重跑。
                #
                # 这里再兜一层：finally 里的异常会**替换**正在飞的那一个，
                # 所以隔离自己抛异常的话，轮次真正的失败原因就被它盖住了。
                # 隔离内部已经吞掉异常并记进事件，这里防的是它自己崩掉。
                try:
                    self._quarantine_round_tree_mutation(executor)
                except Exception:
                    logger.exception(
                        "[verification_quarantine] round-end quarantine failed",
                    )
                # 2026-10-23（轮次结束重跑挂起的核对）：挂起的核对是"这一轮
                # 欠下的账"——轮次崩了也不能赖掉，所以这一步放在 finally 里。
                #
                # 位置承重：必须在 ``executor.run`` **之后**（树该还原了）、
                # 在 ``_build_execution_results_from_executor`` **之前**
                # （报告要看到改判后的裁决）。
                #
                # 这里再兜一层：finally 里的异常会**替换**正在飞的那一个，
                # 所以 flush 自己抛异常的话，轮次真正的失败原因就被它盖住了。
                # flush 内部已经逐条吞掉异常，这里防的是它自己崩掉。
                try:
                    self._flush_deferred_evidence_checks(executor)
                except Exception:
                    logger.exception(
                        "[verification_evidence] round-end flush failed",
                    )
                # 2026-11-25（缺陷：门禁按过期结论延后）：轮次**收口**在这里，
                # 不在 ``executor.run`` 里面。
                #
                # 执行器自己的收口（``_run_round`` 末尾）跑在挂起核对重跑
                # **之前**：那一刻之后，这一轮的结论还可能被改写（改判、
                # 挂起核对的结果）。于是「阻塞者在本轮后续翻绿」这件事，
                # 执行器收口时还看不见 —— 被延后的那一层就此带着**当时那一瞬**
                # 的理由留在账本里（「Phase 1 的 VP-001 结论为 BLOCKED」，
                # 而 VP-001 早已 PASSED），整轮被算成 SKIPPED。
                #
                # 门禁只按 Phase 1 的**最终结论**放行：所以轮次收口时要把
                # 被延后的关卡层按最终结论再判一次 —— 阻塞者已经终态成功的，
                # 那一层必须在本轮真正跑起来（派发语义见
                # ``VerificationExecutor.rerun_deferred_gate_layers``）。
                #
                # 位置承重：必须在 ``_flush_deferred_evidence_checks`` **之后**
                # （那是本轮最后一件能改写结论的事）、在
                # ``_build_execution_results_from_executor`` **之前**（报告要
                # 看到真结论）。
                #
                # 2026-11-28（缺陷：门禁按过期结论延后）：先把**本轮**的执行
                # 信封交给门禁判定 —— 收口重算要看到本轮最终结论。裁决表是
                # **跨轮**表：它里面那条旧 ``BLOCKED`` 不代表本轮，而信封是
                # 本轮的账（报告读的就是它）。两份账本撕裂时，以本轮最终结论
                # 为准，否则被延后的全量门禁层永远不被派发（VP-017 / VP-018
                # 从未被派发，整轮 SKIPPED）。
                try:
                    self._give_round_execution_results_to_executor(executor)
                except Exception:
                    logger.exception(
                        "[verification_executor] handing the round's "
                        "execution envelope to the gate failed",
                    )
                try:
                    self._close_round_gate_layers(executor)
                except Exception:
                    logger.exception(
                        "[verification_executor] round-close gate dispatch "
                        "failed",
                    )
            # What the round actually reached, measured inside the
            # runner. This is the observable that replaces the width:
            # nothing here is a declared number, so it cannot disagree
            # with the run it describes.
            self._note_vp_capacity(executor.peak_in_flight)
            execution_results = self._build_execution_results_from_executor(
                plan_data, executor
            )
        except QuotaWaitExhausted:
            # 2026-12-12 (review round 2, finding 2 — BLOCKING).  The typed
            # quota signal is NOT a verdict, and the arm below turns it into
            # one: every verification point is written FAILED and the
            # envelope is persisted as ``FACT_EXECUTION_RESULTS``.  Then the
            # round carries on into Phase 3 and reports ``overall_status =
            # FAILED`` — a statement about the product that the providers
            # never had room to make.
            #
            # The consequence was worse than a wrong report: the round
            # looked CONCLUDED, so the orchestrator's park arm
            # (``verification/orchestrator.py``) never fired, and a plan
            # that was only waiting for a five-hour window was reported as
            # broken.  If the window happened to reopen before the report
            # was read, the FAILED verdict was accepted as the round's
            # result — a failure the product never had.
            #
            # So the signal leaves this method as itself.  The arm above
            # it (:meth:`_run_single_vp_async`) already re-raises it, and
            # ``BaseExecutor.run``'s gather already re-raises it; the only
            # place that turned it into a verdict was here.  The caller
            # (:meth:`VerificationOrchestrator.start_verification_cycle`)
            # parks the round on it.
            raise
        except Exception as exc:
            execution_results = self._build_failure_execution_results(
                plan_data, exc
            )

        # 2026-10-26: the round checks its **own** evidence before it
        # writes anything down.  A connection-class failure whose
        # address was served in the same round is not a verdict about
        # the product: it is marked ``invalid_env`` and given one more
        # look — the service is re-ensured, probed, and the point is run
        # again by the round's own dispatcher.  What the second look
        # says is what lands.
        #
        # This runs **before** the environment-blocked re-run below, and
        # that order is load-bearing: a contradicted point is taken out
        # of the environment-blocked set by being marked ``invalid_env``,
        # so it gets exactly one second look — this one — instead of two.
        execution_results = self._reconcile_round_evidence_conflicts(
            plan_data, execution_results,
        )

        # 2026-10-25 (repair-r1-32): the round's one automatic re-run.
        # The points the environment blocked get one more look — the
        # service is brought back and probed, and only if it is healthy
        # are they run again.  At most once per round.
        execution_results = self._rerun_environment_blocked_vps(
            plan_data, execution_results,
        )

        # 2026-11-28（缺陷：门禁按过期结论延后 —— 顺序上的缝）：**晚收口**。
        #
        # 位置承重：必须在 ``_rerun_environment_blocked_vps`` **之后** ——
        # 环境受阻重跑会把被环境 BLOCKED 的 Phase 1 验证点翻成 PASSED，
        # 而收口重算（早先那次，跑在 ``executor.run`` 的 finally 里）看到
        # 的是**旧的** BLOCKED，于是被延后的全量门禁层仍然不被派发
        # （2026-11-28 生产实测：VP-017 / VP-018 一次都没跑，整轮
        # SKIPPED，DEFERRED 还带着过期的理由）。
        #
        # 也必须在 ``generate_verification_report`` **之前** —— 报告读的
        # 就是这份最终字典；晚收口派发出去的层必须体现在报告里。
        #
        # 幂等：``rerun_deferred_gate_layers`` 不会重复派发已经派发过 /
        # 已经知道的层，所以晚收口在常见路径上什么也不做。
        execution_results = self._close_round_gate_layers_late(
            executor, plan_data, execution_results,
        )

        # Step 3: Phase 3 LLM.
        report = self.generate_verification_report(execution_results)

        print(
            f"[Verification] Workflow completed: {report['overall_status']}"
        )
        return report

    def _plan_vp_definitions(self) -> Optional[Dict[str, Dict[str, Any]]]:
        """The verification points as ``verification_plan.json`` defines them.

        The plan file is the **authority** on what a verification point is:
        the id has to be one the plan declares, and the plan's own entry is
        what says whether the criterion is complete.  The in-memory plan
        cannot answer that — the plan-to-executor conversion defaults a
        missing method to ``code_review``, so a definition-less entry
        arrives at the dispatcher wearing a method it never declared.

        ``None`` means "there is no plan on disk" (missing or unreadable).
        The dispatch guard stands down in that case: with nothing to
        compare against, every verification point would look undefined,
        and blocking the whole round would be worse than the defect it
        guards against.
        """
        try:
            raw = json.loads(self.verification_plan_file.read_bytes())
        except FileNotFoundError:
            return None
        except (OSError, json.JSONDecodeError):
            logger.warning(
                "[Verification] %s is unreadable; the VP definition guard "
                "stands down for this round",
                self.verification_plan_file,
            )
            return None
        if not isinstance(raw, dict):
            return None
        points = raw.get("verification_points")
        if not isinstance(points, list):
            return None
        return {
            str(vp.get("id")): vp
            for vp in points
            if isinstance(vp, dict)
        }

    def _defined_vp_ids(self) -> Optional[Set[str]]:
        """The ids the plan defines — ``None`` when the plan says nothing.

        2026-12-13 (third review).  A plan that cannot be read, or that
        declares no point, has **no say** in the question "is this point
        defined?" — the same rule the reader applies.  ``None`` says
        exactly that; a set says what the plan defines.
        """
        definitions = self._plan_vp_definitions()
        if not definitions:
            return None
        return set(definitions)

    def _build_vp_definition_blocked_verdict(
        self, vp_id: str, gaps: List[str],
    ) -> Dict[str, Any]:
        """The verdict for a verification point that has no criterion to judge.

        BLOCKED, not FAILED: nothing ran, so there is no evidence to grade
        and no deliverable to blame.  The class is ``criterion_defect`` —
        the criterion is what is missing — and it is decided **by rule**
        (the signal names it in ``verification.failure_triage``), so it
        counts against the same-cause threshold and escalates to a human
        instead of becoming a repair task.  That is the contract of
        this plan's acceptance item (f).

        The verdict also says what to do about it: the operator voids or
        re-expresses the verification point.  The executor never invents a
        criterion on its own — an assertion nobody wrote down cannot be
        verified by anybody.
        """
        from verification.failure_triage import (
            CRITERION_DEFECT,
            SOURCE_DETERMINISTIC,
            classify_deterministic,
        )

        detail = "; ".join(gaps)
        failure_class = (
            classify_deterministic(VP_DEFINITION_MISSING_SIGNAL, detail)
            or CRITERION_DEFECT
        )
        return {
            "status": "BLOCKED",
            "reasons": [
                f"verification point {vp_id} has no usable definition: {detail}"
            ],
            "actual_result": (
                f"验证点 {vp_id} 没有可判定的判据（{detail}）。"
                "执行器不会替它发明判据：请由计划属主作废或重新表达这条"
                "验证点（判据写错或缺失属于 criterion_defect，不生成修复"
                "任务）。"
            ),
            "evidence": {
                "signal": VP_DEFINITION_MISSING_SIGNAL,
                "vp_id": vp_id,
                "gaps": list(gaps),
            },
            "failure_class": failure_class,
            "failure_class_source": SOURCE_DETERMINISTIC,
            "framework_checks": [],
        }

    async def _semantic_audit_gaps(
        self,
        vp: dict,
        plan_definitions: Optional[Dict[str, Dict[str, Any]]],
    ) -> List[str]:
        """``full_ci`` 判据的**语义**审计 → gap 列表（空列表 = 不拦）。

        2026-12-14：这条审计接替了 ``verification_plan_delta`` 里那条
        「``expected_result`` 点名的脚本必须出现在 ``ci_entry`` 里」的
        **名字匹配**规则 —— 那条规则是代理指标：入口经 ``exec`` 转交到
        另一个脚本时，转交是真的而名字不在入口里，于是判据被误报并拦下
        （VP-013 就是这么被拦的）；反过来同名空脚本、验收文本压根不写
        脚本名，它一个字都拦不住。

        现在读的是**脚本正文**：入口脚本连同它的委托链，到底有没有在执行
        ``expected_result`` 声称的那件事。

        **fail-open**：provider 不可用、超时、返回缺字段、判 ``null``、
        判 ``false`` 但给不出 ``file:line`` 引用 —— 一律**不拦**，只记一条
        日志。唯一会拦的是「明确判 ``consistent: false`` 且带引用」，那条
        走与 :func:`vp_dispatch_gaps` **完全相同**的 BLOCKED 路径。

        权威是**计划文件里的那一条**（与 :func:`vp_dispatch_gaps` 同一个
        权威），不是执行器 schema 的投影 —— 后者把 ``verification_method``
        换成了 ``method``。

        审计走 ``asyncio.to_thread``：``query_json`` 是**阻塞**的网络调用，
        直接调会把这一轮的事件循环冻住（同 :func:`check_binary_freshness`
        那条路的理由）。
        """
        from vp_definition_audit import audit_full_ci_definition, audit_gap

        vp_id = str(vp.get("id") or "")
        entry = None
        if isinstance(plan_definitions, dict):
            entry = plan_definitions.get(vp_id)
        if isinstance(entry, dict):
            subject = dict(entry)
            method = subject.get("verification_method")
        else:
            # 没有计划文件（或计划里没这一条）—— 用执行器 schema 的投影，
            # 它把 ``verification_method`` 换成了 ``method``。
            subject = dict(vp)
            method = subject.get("method")
        subject["verification_method"] = method
        if str(method or "").strip() != "full_ci":
            # 只有 ``full_ci`` 的判据有「入口脚本」可言；别的 method 的
            # 判据载荷在别处查，这里**不调用** provider。
            return []

        try:
            result = await asyncio.to_thread(
                audit_full_ci_definition,
                subject,
                self.project_dir,
                self.coding_tool,
            )
        except Exception as exc:  # noqa: BLE001 — 审计失败绝不阻断派发
            logger.warning(
                "vp=%s semantic audit failed (%s: %s); dispatch continues",
                vp_id, type(exc).__name__, exc,
            )
            self._safe_log_freshness_event(
                vp_id,
                "vp_definition_semantic_audit_inconclusive",
                {"reason": "audit_failed", "error": f"{type(exc).__name__}: {exc}"},
            )
            return []

        gap = audit_gap(result)
        if gap:
            logger.warning(
                "vp=%s semantic audit found the entry does not verify what it "
                "claims: %s", vp_id, gap,
            )
            return [gap]

        consistent = None
        if isinstance(result, dict):
            consistent = result.get("consistent")
        if consistent is True:
            self._safe_log_freshness_event(
                vp_id,
                "vp_definition_semantic_audit_passed",
                {"consistent": True},
            )
        else:
            # 判不出来（null / false 但没引用 / 没有判定）：不拦，只留痕。
            self._safe_log_freshness_event(
                vp_id,
                "vp_definition_semantic_audit_inconclusive",
                {"consistent": consistent},
            )
        return []

    def _stage_plan_artifacts(self) -> str:
        """Stage the plan directory's forensic artifacts into the project dir.

        2026-11-01: a ``code_review`` citation is resolved against
        ``project_dir`` (``target = (project_dir / rel)``), but the plan
        directory -- where the forensic products live -- is usually
        another checkout.  A citation naming a file that does not exist
        under ``project_dir`` is not evidence: 26 of VP-017's 39
        citations were rejected that way in round 1.

        The staged copy is byte-for-byte, so the plan's own line anchors
        keep resolving, and it lives inside ``project_dir`` but outside
        the plans tree the api service serves -- a plan directory there
        that the state db does not know makes ``GET /api/plans`` answer
        503.

        A staging failure is logged, not raised: the evidence check
        reports every citation it cannot resolve, which is exactly what
        it is for.
        """
        try:
            root = stage_plan_artifacts(
                self.plan_dir, self.project_dir, self.plan_dir.name,
                plans_dir=resolve_plans_dir(),
            )
        except Exception as exc:  # noqa: BLE001 - staging must not abort a round
            if self.logger:
                self.logger.warning(
                    "evidence staging failed for %s: %s", self.plan_dir.name, exc,
                )
            return ""
        return str(root)

    # -----------------------------------------------------------------------
    # The dispatch gate and the dispatch ledger (2026-11-20)
    # -----------------------------------------------------------------------
    #
    # A verification-point dispatch is the most expensive thing this round
    # does: it starts a sub-agent, it takes a provider slot, it spends the
    # operator's tokens.  Two facts have to be true before one goes out:
    #
    #   * the plan is **not stopping** — a stop was requested, and a
    #     dispatch that goes out after it is work nobody is going
    #     to read;
    #   * the dispatch is **counted** — the quiet window's verdict is
    #     "nothing new was dispatched", and that is only answerable
    #     against a number.
    #
    # Both facts live in the modules the stop path and the quiet-window
    # judgement already read (``stop_state`` and ``verification_cancel``),
    # so there is one answer per question rather than one per layer.

    def _vp_dispatch_plan_id(self) -> str:
        """The plan a verification-point dispatch belongs to.

        The plan id is the plan directory's name — the same id the stop
        record and the dispatch ledger are keyed by, so a dispatch and
        the stop that watches it are about the same plan.
        """
        return str(self.plan_dir.name)

    def _assert_vp_dispatch_allowed(self, plan_id: str) -> None:
        """Refuse a verification-point dispatch while the plan is stopping.

        The refusal is **raised**, not returned: the caller of a dispatch
        is the round, and the type it raises (:class:`VerificationCancelled`)
        is the one every layer above already treats as "the operator
        stopped this" rather than "this broke".  A stopped round must not
        be written down as a failed one — the operator paused the plan,
        and a failure record would ask them to triage work they
        deliberately stopped.

        The gate sits **before** every observable effect of the dispatch:
        before the sub-agent is spawned, before the dispatch is counted,
        before a verdict exists.  A refused dispatch therefore leaves no
        trace at all — no process, no ledger entry, no result row.

        An empty ``plan_id`` is never gated: a dispatch that belongs to
        nobody in particular must not be refused by some other plan's
        stop.
        """
        if not plan_id:
            return
        if stop_state.is_stopping(plan_id):
            logger.warning(
                "[vp_dispatch_gate] rejected plan=%s — the plan is stopping",
                plan_id,
            )
            raise VerificationCancelled(
                plan_id,
                f"verification cancelled for plan {plan_id!r}: "
                "the plan is stopping",
            )

    def _note_vp_dispatch(self, plan_id: str) -> None:
        """Count one verification-point dispatch in the plan's ledger.

        The ledger is what the quiet window compares against the baseline
        the stop took: "nothing new was dispatched" is only meaningful
        against a count.  It is monotonic and process-local
        (``verification_cancel`` owns it).

        An empty ``plan_id`` records nothing: a dispatch that belongs to
        no plan cannot be compared with any plan's baseline, so writing
        it would only make some plan's count a lie.
        """
        if not plan_id:
            return
        verification_cancel.note_dispatch(plan_id)

    def _build_verification_executor(self, plan_data: dict) -> "VerificationExecutor":
        """Build a :class:`VerificationExecutor` wired to this agent.

        The plan dict is converted from the LLM schema
        (``verification_points`` / ``id`` / ``verification_method``)
        to the executor schema (``vps`` / ``id`` / ``method``) so the
        executor can drive the VPs layer-by-layer.

        The ``sub_agent_runner`` bridges the executor's call shape
        (``runner(vp_node)`` with executor-schema keys) to the
        canonical :meth:`_run_single_vp_async` (which expects
        LLM-schema keys like ``verification_method``). The
        translation is local to the runner closure — the parent
        agent's other entry points are not affected.
        """
        executor_plan = self._convert_plan_to_executor_schema(plan_data)
        # 2026-10-24: the executor's VPs are where a service's new
        # address is written when a per-VP recovery had to move it
        # (see ``_refresh_resolved_service_placeholders``).  These are
        # the very dicts the executor dispatches, so writing into them
        # is what the next VP reads.
        self._executor_vps_by_id = {
            str(vp.get("id")): vp for vp in executor_plan.get("vps", [])
        }

        #: The plan file's own definitions — the authority on what a
        #: verification point is.  Read once per round: Phase 1 has already
        #: written the file by the time the executor is built, and the
        #: round's plan does not change under it.
        plan_definitions = self._plan_vp_definitions()

        async def _dispatch_vp(vp_node: dict) -> dict:
            # 2026-11-20（派发闸门）：**最先**问一次「这个 plan 还在停吗」。
            # 停下来的 plan 不再派发 —— 派出去的那一条没人会读，而它烧的是
            # 操作员刚要求省下来的 token。被拒的派发以
            # ``VerificationCancelled`` 的形态离开：不 spawn、不记台账、
            # 不写进结果表。
            #
            # 位置承重：这道门在**任何**可观察的副作用之前 —— 在子 agent
            # 起来之前、在二进制重建那条路上的子 agent 之前、在任何一次
            # coding tool 调用之前。
            plan_id = self._vp_dispatch_plan_id()
            self._assert_vp_dispatch_allowed(plan_id)
            # 2026-10-25 (repair-r1-32): the round keeps its own
            # dispatcher, so the one automatic re-run of the points the
            # environment blocked is graded by exactly the rules the
            # first attempt used — the same gates, the same evidence.
            vp = dict(vp_node)
            vp_id = str(vp.get("id", "unknown"))
            # 2026-10-24（VP-031）：**分派前**先问"这条验证点有判据吗"。
            #
            # 有 id、没有定义的条目不是验证点，是占位。派给它等于让框架
            # 发明判据：计划转执行器 schema 时会给缺 method 的条目套上缺省
            # 方法 ``code_review``，于是这条空壳被派给了 coding tool ——
            # 整轮随后在分派飞行中被取消，那一次尝试被记成 FAILED：一条
            # 从没写下来过的判据，被算成了"交付物坏了"。
            #
            # 门禁在最前面：它必须先于任何一次 coding tool 调用（连
            # 二进制重建那条路上的子 agent 也不能碰到）。
            _gaps = vp_dispatch_gaps(vp, plan_definitions)
            if _gaps:
                self._safe_log_freshness_event(
                    vp_id, VP_DEFINITION_MISSING_SIGNAL, {"gaps": _gaps},
                )
                return self._build_vp_definition_blocked_verdict(vp_id, _gaps)

            # 2026-12-14：``full_ci`` 判据的**语义**审计。
            #
            # 位置承重：它在**分派台账之前** —— 被审计拦下的那条不算
            # dispatch（它没有真的派出去过），台账里多一笔就等于告诉
            # "停之后还有新派发"，那是假的。
            #
            # 它跑在 ``_gaps`` 之后：**形式**判据先过（缺入口 / 写死绝对
            # 路径），语义审计再过。形式不过的没必要花钱审计。
            _audit_gaps = await self._semantic_audit_gaps(vp, plan_definitions)
            if _audit_gaps:
                # 与 :func:`vp_dispatch_gaps` 的缺口**完全同一条路**：同一个
                # signal、同一个 BLOCKED 判据、同一个 failure_class。
                self._safe_log_freshness_event(
                    vp_id, VP_DEFINITION_MISSING_SIGNAL, {"gaps": _audit_gaps},
                )
                return self._build_vp_definition_blocked_verdict(
                    vp_id, _audit_gaps,
                )

            # 2026-11-20（派发台账）：从这一行往后，任何一条路都可能 spawn
            # （子 agent、二进制重建、整仓 CI），所以台账在**第一次可能
            # spawn 之前**记这一笔 —— 静默判定问的「停之后还有没有新派发」
            # 才不会被一条漏记的派发骗过去。
            #
            # 定义缺失而没派出去的那一条不记：它没有 dispatch 可言。
            self._note_vp_dispatch(plan_id)

            # 2026-10-25 (repair-r1-31): the address this VP is about
            # to use is recorded **before** anything can block it — a
            # VP that never got a request out still has to say which
            # address it would have used, and which instance the round
            # had bound for it.
            self._record_vp_address(vp_id, vp)
            # Binary freshness pre-check (runs before every VP).
            # Audit-logged via ``write_verification_point_log`` so the
            # operator can audit stale-binary detection per VP from
            # ``plans/<id>/logs/verification_*_*.log``. The check is
            # wrapped in try/except so an unexpected error in the
            # freshness path never blocks VP execution; the operator
            # sees the warning in stderr instead.
            #
            # 2026-10-14（事件循环不再被重建冻死）：the two blocking calls
            # here — ``check_binary_freshness`` (stat/git over the whole
            # project) and ``attempt_intelligent_rebuild`` (fast-path
            # ``cargo build`` + an LLM rebuild sub-agent that can run for
            # minutes) — are dispatched through ``asyncio.to_thread``.
            # This closure runs on the round's single event loop
            # (``run_full_verification`` → ``asyncio.run(executor.run())``
            # → ``BaseExecutor._execute_one_item``), so a synchronous call
            # here freezes EVERY sibling VP: one VP waiting on a rebuild
            # stalls the whole round for as long as the build takes, and
            # the round then emits no log line at all until the watchdog
            # fails it. The audit logging stays on the loop so the event
            # ordering is unchanged.
            try:
                freshness = await asyncio.to_thread(
                    check_binary_freshness,
                    self.project_dir, cache=self._freshness_cache,
                )
                if freshness.is_stale:
                    logger.warning(
                        "vp=%s binary stale: %s; attempting rebuild",
                        vp_id, freshness.detail,
                    )
                    self._safe_log_freshness_event(
                        vp_id, "binary_stale_detected",
                        {
                            "kind": freshness.kind,
                            "detail": freshness.detail,
                            "evidence": freshness.evidence,
                        },
                    )
                    # 2026-09-07 BinaryRebuildAgent plan: replace the bare
                    # hardcoded ``rebuild_binary`` call with the intelligent
                    # orchestrator. It tries the cheap deterministic fast
                    # path first, then (on failure) spawns a tool-restricted
                    # LLM sub-agent that discovers the project's build
                    # system / venv / toolchain and rebuilds generically.
                    # The orchestrator independently re-checks freshness, so
                    # ``rebuild_result.success`` is trustworthy.
                    #
                    # 2026-10-14 (single-flight): this call goes through
                    # ``_BinaryRebuildCoordinator``, so the FIRST VP to
                    # reach this key builds and every other VP that
                    # reaches it in the same round awaits that one attempt
                    # and receives the SAME RebuildResult. Without it, N
                    # VPs judging one stale binary start N rebuilds
                    # against the same target/debug and cargo's artifact
                    # file lock serialises them into a queue that starves
                    # the round: N builds, a long silence, and a watchdog
                    # CAS to failed.
                    #
                    # Only the REBUILD is single-flighted. The freshness
                    # check above stays per-VP — it is cheap, and it is
                    # each VP's own evidence for deciding BLOCKED. The
                    # coordinator still runs its work in a thread.
                    from binary_rebuild_agent import attempt_intelligent_rebuild
                    from sub_agent_registry import sub_agent_registry

                    def _rebuild_this_vp() -> Any:
                        return attempt_intelligent_rebuild(
                            self.project_dir,
                            freshness,
                            coding_tool=self.coding_tool,
                            plan_id=self.plan_dir.name,
                            vp_id=vp_id,
                            registry=sub_agent_registry,
                        )

                    rebuild_result = await self._rebuild_coordinator.run_once(
                        self._rebuild_coordinator.key_for(
                            self.project_dir, freshness.kind,
                        ),
                        _rebuild_this_vp,
                    )
                    if rebuild_result.success:
                        freshness = await asyncio.to_thread(
                            check_binary_freshness,
                            self.project_dir, cache=self._freshness_cache,
                        )
                    if freshness.is_stale:
                        self._safe_log_freshness_event(
                            vp_id,
                            "binary_stale_blocked",
                            {
                                "command": freshness.rebuild_command,
                                "final_evidence": freshness.evidence,
                                "rebuild_agent_used": rebuild_result.agent_used,
                                "rebuild_diagnostics": rebuild_result.diagnostics,
                                "rebuild_commands_run": rebuild_result.commands_run,
                            },
                        )
                        return self._build_binary_freshness_blocked_verdict(
                            vp_id, freshness, rebuild_result,
                        )
                self._safe_log_freshness_event(
                    vp_id,
                    "binary_freshness_pass",
                    {"kind": freshness.kind, "status": freshness.status},
                )
            except Exception as exc:
                logger.warning(
                    "vp=%s binary freshness check errored: %s; proceeding",
                    vp_id, exc,
                )
            # Service-freshness gate (2026-09-16; **recoverable** since
            # 2026-10-24).  The round-start preflight could not bring a
            # service port back to life → the gate tries ONCE more
            # before it blocks, and blocks with a verdict that says why
            # (the machine-readable ``signal`` the four-class triage
            # reads, plus the start attempt's diagnosis).
            #
            # The gate is asked through ``asyncio.to_thread`` for the
            # same reason the binary check above is: the recovery may
            # start a service, and that takes seconds the event loop
            # must not spend.
            gate_verdict = await asyncio.to_thread(
                self._service_gate_verdict, vp,
            )
            if gate_verdict is not None:
                return gate_verdict

            # Service liveness (2026-10-24): the round-start preflight
            # starts the declared services **once**.  A service that
            # dies after that stays dead for the rest of the round,
            # and every VP that talks to it is graded on the
            # connection refusal — ``api_test`` calls that FAILED,
            # which reads as "the project is broken" when the truth is
            # "the plumbing died".  Probe the ports this VP is about
            # to use and bring a dead one back before the VP runs; if
            # it cannot be brought back, its port joins
            # ``_blocked_service_ports`` and the gate below says
            # BLOCKED.
            verified_services = await self._recover_declared_services(
                vp_id, vp_node,
            )
            # The recovery may have moved a service to a new address,
            # and the plan's placeholders were re-resolved into the
            # executor's VP — so the copy is taken *after* it.
            vp = dict(vp_node)
            vp_id = str(vp.get("id", "unknown"))
            # Service-freshness gate (2026-09-16): the round-start
            # preflight could not bring a service port back to life →
            # any VP referencing that port is BLOCKED up front rather
            # than spending a sub-agent on a guaranteed
            # connection-refused. Ports are matched with the same
            # extractor the preflight used, so the semantics agree.
            if self._blocked_service_ports:
                from service_freshness import extract_service_ports
                vp_ports = set(extract_service_ports(
                    {"verification_points": [vp]}, self.project_dir,
                ))
                # 2026-09-18 C1: a VP that references a declared service
                # by name carries no literal port (the placeholder is
                # resolved at dispatch time), so match on the
                # declaration table as well — otherwise the one VP that
                # uses the declaration *correctly* is the one VP the
                # blocked-port gate cannot see.
                uses = vp.get("uses_services")
                if isinstance(uses, list):
                    for name in uses:
                        decl = self._service_declarations.get(str(name).lower())
                        if decl is not None:
                            vp_ports.add(decl.port)
                blocked = sorted(vp_ports & self._blocked_service_ports)
                if blocked:
                    self._safe_log_freshness_event(
                        vp_id, "service_freshness_blocked",
                        {"ports": blocked},
                    )
                    return self._build_service_freshness_blocked_verdict(
                        vp_id, blocked,
                    )
            # 2026-10-25 (repair-r1-29): a service the round could not
            # place has **no address** at all — the port it declares
            # belongs to somebody else.  The VPs that need such a
            # service are blocked by **name**: the placeholder naming
            # it never resolved, so there is no port left to match on
            # and the blocked-port gate cannot see them.
            unusable = self._unusable_services()
            if unusable:
                hit = sorted(set(unusable) & _vp_service_names(vp))
                if hit:
                    ports = sorted(
                        unusable[name]["port"] for name in hit
                        if unusable[name]["port"]
                    )
                    self._safe_log_freshness_event(
                        vp_id, "service_unusable_blocked",
                        {"services": hit, "ports": ports},
                    )
                    return self._build_unusable_service_blocked_verdict(
                        vp_id, hit, ports,
                    )
            # 2026-10-26: the ONE service precondition.  It runs here —
            # after the gates above (which answer "is this port
            # blocked?" and "could the service be placed at all?") and
            # before the method branch, so the ``api_test`` path and the
            # ``ui_validation`` path are gated by the **same** check.
            #
            # The recovery above only asked whether the port accepted a
            # connection; this asks the service itself, over HTTP, with
            # the request a verification point would send.  The
            # 2026-10-26 round dispatched twelve api_test points at a
            # port that was refusing connections while its
            # ui_validation point was talking to the very same URL
            # minutes later — two paths, two checks, two answers.
            blocked = await self.ensure_vp_services_ready(
                vp_id, vp, verified=verified_services,
            )
            if blocked is not None:
                return blocked
            if "method" in vp and "verification_method" not in vp:
                vp["verification_method"] = vp["method"]
            # 2026-09-18（VP 判定重构）：api_test 由框架确定性地执行，
            # 不再拉子 agent。它要回答的是"这个服务是否真的按契约应答"，
            # 而这个问题有一个不需要 LLM 的答案：发请求、核断言。
            #
            # 之前这条路走子 agent，判定却依赖子 agent 自报的
            # pytest_exit_code / tests_run —— 同一个工件在两轮里判出相反
            # 结果的直接原因（one run's VP-001）。现在 (请求, 响应, 断言) 决定
            # 判定，跨轮可复现。
            if str(vp.get("verification_method") or "") == "api_test":
                # 2026-10-24（数据面身份）：端口有人在听、HTTP 回 200，并不
                # 说明回答的就是本轮起的那个实例 —— 生产那一轮就是这样把
                # VP 打到了一个空库上。api_test 下发前再取一次 /health/data，
                # 与预检记录的指纹比对；取不到或对不上就是实例丢失，最多
                # 重新 ensure 一次，还不行就 BLOCKED（绝不下发请求、绝不记
                # 成 api_test FAILED）。
                blocked = await self._guard_api_test_data_plane(vp_id, vp)
                if blocked is not None:
                    return blocked
                # 门禁可能重新起了一个搬了地址的服务，占位符已按新端口
                # 重新解析进执行器的 VP —— 所以副本在门禁**之后**取。
                vp = dict(vp_node)
                if "method" in vp and "verification_method" not in vp:
                    vp["verification_method"] = vp["method"]
                return self._run_api_test_vp(vp)
            # 2026-09-18（D2）：Phase 2 的整仓 CI 门禁同理由框架确定性地
            # 执行 —— 判定依据就是仓库 CI 总入口的退出码，没有任何需要
            # LLM 判断的成分，也没有自报环节。
            if str(vp.get("verification_method") or "") == "full_ci":
                return self._run_full_ci_vp(vp)
            # 2026-09-18（method 收敛）：退役/未知 method 的 VP 本应在计划
            # 归一化时就被标 obsolete，这里再兜一层 —— `MethodTemplateRegistry`
            # 找不到模板会抛 ValueError，那会让一条本该"干净地不跑"的 VP
            # 变成一条带 traceback 的崩溃。
            # 2026-11-09（VP-049）：按**本轮判定用的那一份**方法表核 ——
            # 与子 agent、执行器同一份模块。
            supported_methods, _ = self._method_tables()
            if str(vp.get("verification_method") or "") not in supported_methods:
                retired_method = str(vp.get("verification_method") or "(missing)")
                self._safe_log_freshness_event(
                    vp_id, "unsupported_method_blocked",
                    {"method": retired_method},
                )
                return self._build_retired_method_blocked_verdict(
                    vp_id, retired_method,
                )
            # 2026-09-18（依据核对）：把本 VP 的证据产物目录告诉子 agent。
            # 它必须把结论的出处写到这里，框架随后逐条核对
            # （``verification_evidence``）。目录随 VP 走，不新增函数签名。
            vp["evidence_artifact_dir"] = str(
                self.plan_dir / "vp_artifacts" / vp_id
            )
            # 2026-10-29（引用必须落在计划的 project_dir 上）：code_review 的
            # 结论靠行号落地，而"项目根"指代不明 —— 计划目录（citations.json
            # 的所在地）通常在另一个 checkout 里，那里同名文件的行号不是本
            # VP 的证据（VP-010 第 1 轮的 30 条引用就是这么全被判 unverifiable
            # 的）。把**这一棵树**的绝对路径告诉子 agent：框架就是拿它来解析
            # 引用的，子 agent 也必须从它读行号（见 verification_subagent 的
            # EVIDENCE CONTRACT）。
            vp["project_root"] = str(self.project_dir)
            # 2026-11-01（取证产物必须暂存）：计划目录里的取证产物在
            # ``project_dir`` 下没有对应文件 —— 引用它们只会被逐条判成
            # ``missing_file``（VP-017 第 1 轮：39 条引用里 26 条如此）。
            # 把它们逐字节暂存到 ``project_dir`` 内、但不在被服务的 plans
            # 树里的位置，引用才有一棵能解析的树；契约再点名这棵树。
            # 暂存失败不打断这一轮：核对会把解不开的引用一条条报出来。
            vp["evidence_staging_root"] = self._stage_plan_artifacts()
            # 2026-09-18（端口让路）：把服务实际地址告诉 VP。
            service_env = self._service_env_for_vps()
            if service_env:
                vp["service_env"] = service_env
            # 2026-09-18（依据核对）：code_review / ui_validation 的结论必须
            # 带着可核对的产物回来。产物缺失或站不住 → PASSED 改判 FAILED
            # （见 ``verification_evidence``）。api_test 不走这条路，它的
            # 依据在 ``verification_api_runner`` 里内联产生。
            return self._apply_evidence_check(
                vp, self._attach_evidence_command(
                    vp, await self._run_single_vp_async(vp),
                ),
            )

        async def _sub_agent_runner(vp_node: dict) -> dict:
            """One dispatch — with the instance on **both** sides of it.

            2026-10-26: the address a request goes to can change hands
            while the request is in flight, and the round has to be able
            to say so.  So the instance serving the address is looked at
            **before** the dispatch and **after** it, and the two
            snapshots go into the point's evidence under their contract
            names.

            A handover is not a verdict about the product: the answer
            came from an instance the round cannot place.  The verdict's
            own status is left alone — the executor only accepts the
            statuses it accepts — but the handover is recorded as one of
            the round's own contradictions, and the round's reconciliation
            marks the point ``invalid_env`` and gives it the **one**
            second look every other contradicted point gets.  What the
            second look says is what lands.
            """
            self._vp_dispatch_runner = _sub_agent_runner
            vp_id = str(vp_node.get("id", "unknown"))
            before = self._capture_serving_snapshot(vp_node, vp_id)
            # 2026-10-26: the round's **instance epoch** is compared
            # before the request goes out.  A request sent to the wrong
            # instance measures the wrong data plane, and the verdict it
            # produces is worse than no verdict at all — it is a
            # confident statement about somebody else's data.  So the
            # epoch is checked first: when it moved, the service is
            # re-ensured and the epoch updated before the dispatch, and
            # the points answered under the old epoch are recorded as
            # contradicted (they get the round's one second look).
            await self.ensure_instance_epoch(
                vp_id, self._epoch_observation(vp_node, vp_id, before),
            )
            token = str(getattr(self, "_instance_epoch_token", "") or "")
            if token:
                self._vp_epoch_tokens[vp_id] = token
            verdict = await _dispatch_vp(vp_node)
            after = self._capture_serving_snapshot(vp_node, vp_id)
            return self._apply_serving_handover(vp_id, before, after, verdict)

        # 2026-11-09（VP-049）：执行器与子 agent、方法表必须来自**同一份**
        # 解析结果 —— 三者不是三份副本，是这一轮判定用的那一份。
        executor_class = self._verification_executor_class()
        return executor_class(
            verification_plan=executor_plan,
            plan_id=self.plan_dir.name,
            plan_dir=self.plan_dir,
            sub_agent_runner=_sub_agent_runner,
            verif_repo=getattr(self, "verif_repo", None),
            # 2026-11-02（轮次隔离）：把本轮号告诉执行器 —— 关卡只认**本轮**
            # 产生的结论。上一轮的结论（2026-11-02 实测：round 3 的 VP-015
            # 因上一轮的 VP-009 FAILED 被判 DEFERRED，而本轮 VP-009 实际
            # PASSED）不带轮次戳就分不出来。
            round_no=self._agent_round_no(),
        )

    def _agent_round_no(self) -> Optional[int]:
        """本轮轮次号（``None`` = 不知道）。

        ``_current_round`` 是本 agent 正在跑的那一轮（``start_verification_round``
        写的）。0 / 非法值一律当成"不知道"：那是"轮次未知"，不是"第 0 轮"。

        只认真 int：``bool`` 与别的类型（测试里常见的 mock）一律当"不知道" ——
        猜出来的轮次会让门禁把本轮的结论当成旧轮结论丢弃。
        """
        raw = getattr(self, "_current_round", 0)
        if isinstance(raw, bool) or not isinstance(raw, int):
            return None
        return raw if raw > 0 else None

    # ------------------------------------------------------------------
    # BLOCKED verdicts — retired / unknown verification_method
    # ------------------------------------------------------------------

    def _build_retired_method_blocked_verdict(
        self, vp_id: str, retired_method: str,
    ) -> dict:
        """Synthesize a BLOCKED verdict for a retired / unknown method.

        2026-09-18（method 收敛）：``verification_method`` 已退役（例如
        ``automated_test``）或根本不存在时，这条 VP **验不下去** —— 它不是
        「验了没过」，而是「根本没验」。这两种语义都落在失败桶里（桶规则
        见 :func:`verification_buckets.bucket_for_status`），所以 reason
        必须带 ``BLOCKED — `` 前缀，读报告的人才分得清。

        与 :meth:`_build_binary_freshness_blocked_verdict` /
        :meth:`_build_service_freshness_blocked_verdict` 同形：``status`` /
        ``reasons`` / ``actual_result`` / ``evidence`` / ``framework_checks``。
        """
        # 2026-11-09（VP-049）：被退役的方法名按**本轮判定用的那一份**
        # 方法表列出。
        supported_methods, _ = self._method_tables()
        return {
            "status": "BLOCKED",
            "reasons": [
                blocked_reason(
                    f"verification_method {retired_method!r} is not one "
                    f"of {list(supported_methods)}"
                )
            ],
            "actual_result": (
                f"该 VP 的 verification_method（{retired_method}）已退役"
                f"或不存在，无法执行；请把它重新表达为 api_test / "
                f"ui_validation / code_review。"
            ),
            "evidence": {"method": retired_method},
            "framework_checks": [],
        }

    # ------------------------------------------------------------------
    # Binary freshness — pre-flight check (per-VP) + report mutation
    # ------------------------------------------------------------------
    #
    # Two related entry points on this class:
    #
    # 1. ``_binary_freshness_pre_check`` — runs in ``_sub_agent_runner``
    #    (above) BEFORE every VP, with its blocking calls dispatched via
    #    ``asyncio.to_thread`` so the round's event loop keeps serving
    #    the sibling VPs. Returns the ``FreshnessReport`` so the caller
    #    can decide to BLOCK on a stale result.
    #
    # 2. ``_append_binary_freshness_result`` — the TDD-contract
    #    surface that mutates an existing ``verification_report.json``
    #    dict in place. Used by the original Phase-3 post-check path
    #    that the TDD test pins; the pre-flight check above is the
    #    primary defense, but this method stays so the audit
    #    framework_checks entry still lands in the saved report.

    def _build_binary_freshness_blocked_verdict(
        self, vp_id: str, freshness: FreshnessReport,
        rebuild_result: Optional[Any] = None,
    ) -> dict:
        """Synthesize a BLOCKED verdict for a stale-binary VP.

        Shape matches the executor's verdict contract
        (``status`` ∈ {PASSED, FAILED, BLOCKED}, ``reasons``,
        ``evidence``). The ``framework_checks`` payload mirrors
        :meth:`FreshnessReport.to_framework_check_entry` so the
        downstream report-mutation path can carry the same data
        forward.

        2026-09-07: include ``actual_result`` so the report
        carries the freshness detail forward verbatim instead of
        collapsing into a generic ``verdict schema rejected`` message
        when downstream consumers filter ``status in {FAILED, SKIPPED}``
        (see ``server.py:_build_verification_progress`` and
        ``repair_generator.collect_failure_evidence``). The rebuild
        command is included so a repair-task generator can emit a
        concrete ``cargo build --release`` / ``maturin develop`` step
        without re-deriving from disk.

        2026-09-07 BinaryRebuildAgent plan: when the intelligent rebuild
        orchestrator ran, its ``diagnostics`` and ``commands_run`` are
        folded into ``evidence['rebuild_attempt']`` so the Feishu card
        shows *why* the rebuild failed (e.g. "maturin not on PATH, agent
        tried 3 approaches") instead of a bare "binary stale".
        """
        rebuild = freshness.rebuild_command or "(no rebuild command registered)"
        evidence: Dict[str, Any] = {
            "binary_freshness": freshness.to_dict(),
        }
        if rebuild_result is not None:
            evidence["rebuild_attempt"] = {
                "agent_used": getattr(rebuild_result, "agent_used", False),
                "diagnostics": getattr(rebuild_result, "diagnostics", ""),
                "commands_run": list(getattr(rebuild_result, "commands_run", []) or []),
                "post_check_passed": getattr(rebuild_result, "post_check_passed", False),
            }
        return {
            "status": "BLOCKED",
            "reasons": [blocked_reason(f"binary stale: {freshness.detail}")],
            "actual_result": (
                f"binary stale ({freshness.kind}): {freshness.detail}\n"
                f"rebuild: {rebuild}"
            ),
            "evidence": evidence,
            "framework_checks": [freshness.to_framework_check_entry()],
        }

    def _append_binary_freshness_result(
        self, report: dict, plan_data: dict,
    ) -> dict:
        """TDD-contract surface: append a ``VP-binary-freshness``
        entry to ``report['framework_checks']`` and downgrade
        ``overall_status`` to ``FAILED`` when the binary is stale.

        The actual check delegates to
        :func:`binary_freshness.check_binary_freshness` so the
        pre-flight hook (above) and this report-mutation method
        share the same FreshnessReport.

        2026-11-04: the runner this round is going to run is named to
        the check, so the gate can see that the code about to execute
        comes from the tree under test.  The mtime check cannot see
        that on its own — it only looks inside the tree it was handed.
        """
        freshness = check_binary_freshness(
            self.project_dir,
            expected_module_paths=_ci_runner_module_paths(self.project_dir),
        )
        entry = freshness.to_framework_check_entry()
        report.setdefault("framework_checks", []).append(entry)
        if freshness.is_stale:
            report["overall_status"] = "FAILED"
        return report

    def _safe_log_freshness_event(
        self, vp_id: str, event_type: str, data: dict,
    ) -> None:
        """Persist a binary-freshness audit entry; swallow the
        ``RuntimeError`` raised when ``start_round()`` hasn't run yet
        (e.g. the pre-check fires before the round is fully
        initialised).

        The freshness check must NEVER abort VP execution because
        the audit log isn't open — the operator catches the
        warning via stderr instead.
        """
        try:
            self.persistence.write_verification_point_log(
                vp_id, event_type, data,
            )
        except RuntimeError as exc:
            logger.debug(
                "vp=%s freshness event %s not logged: %s",
                vp_id, event_type, exc,
            )

    # ------------------------------------------------------------------
    # Service freshness — round-start preflight ("VP0", 2026-09-16)
    # ------------------------------------------------------------------

    def _preflight_service_freshness(self, plan_data: dict) -> Any:
        """Bring the plan's services up BEFORE any VP runs.

        Two paths, chosen by whether the plan carries a ``services``
        declaration (C1, 2026-09-18):

        * **Declared** (``self._service_declarations`` non-empty) —
          :meth:`_preflight_declared_services` starts each declared
          service **once** with its declared ``start_cmd``, records who
          it spawned for exit-time reaping, and blocks only the ports
          it could not bring up. This is the "start it once and point
          every VP at it" model; no VP starts anything itself.

        * **Legacy** (no ``services`` key) — the original
          scrape-ports-out-of-the-command-text path via
          :func:`service_freshness.assess_service_freshness` +
          :func:`service_restart_agent.attempt_service_restart`.
          Unchanged, so a plan written before the declaration schema
          behaves exactly as it did.

        Both paths fill ``self._blocked_service_ports`` on failure; the
        per-VP runner converts any VP touching a blocked port into a
        BLOCKED verdict so the round produces diagnostic signal instead
        of N connection-refused failures polluting repair-task
        generation.

        Never raises — a broken preflight must not take the round down.
        """
        self._blocked_service_ports = set()
        self._blocked_service_details = {}
        self._service_recovery_locks = {}
        self._service_recovery_outcomes = {}
        self._service_runtime_map = None
        # 2026-10-25 (repair-r1-22): 本轮的绑定也清 —— 上一轮绑的实例是上一轮
        # 的事，这一轮的 ensure 会重新绑定。留着不放，这一轮的 VP 就会去上一轮
        # 的实例。
        self._service_bindings = {}
        # 2026-10-24: 本轮「服务起不回来」的账也要清 —— 上一轮起不回来的
        # 服务，这一轮要重新试一次（服务可能已经被人修好了）。留着不放，
        # 这一轮的 VP 就直接进 BLOCKED 门禁，连试都不会试。
        self._service_reensure_failed = set()
        # 2026-10-26: 同一个道理，服务「自检过」的记录也要清 —— 上一轮
        # 问过的答案不能替这一轮作答。
        self._service_self_check_records = {}
        # 2026-10-25 (repair-r1-24): the round's "could not reach the
        # service" record starts empty too — a service that was
        # unreachable last round may be reachable now.
        self._service_unreachable = {}
        try:
            if self._service_declarations:
                return self._preflight_declared_services(plan_data)
            return self._preflight_legacy_service_freshness(plan_data)
        except Exception as exc:  # noqa: BLE001 — preflight never aborts
            logger.warning(
                "[service_freshness] preflight errored: %s; proceeding",
                exc,
            )
            self._safe_log_freshness_event(
                "__preflight__", "service_freshness_error",
                {"error": f"{type(exc).__name__}: {exc}"},
            )
            # An empty report (never None) so callers can always read
            # ``.action`` / ``.detail`` for the audit trail — the
            # historical contract this replaced.
            from service_freshness import ServiceFreshnessReport
            empty = ServiceFreshnessReport()
            empty.action = "error"
            empty.detail = f"{type(exc).__name__}: {exc}"
            self._last_service_freshness_report = empty
            return empty

    def _preflight_declared_services(self, plan_data: dict) -> Any:
        """Start the plan's declared services once and record ownership.

        Unlike the legacy path this does **not** guess a start command:
        the declaration's ``start_cmd`` is authoritative, and a port
        held by a process that does not match that command is refused
        rather than killed (see :mod:`service_manager` for the three-way
        ownership rule).

        The spawn itself comes from the **project's** ``service_manager``
        (see :func:`_load_service_manager`): the service that the
        declaration starts is the project's own code, so the code that
        starts it has to be the project's too.  Otherwise a project that
        fixed its spawn shape would still be verified through the
        backend's old one.

        A stale build artefact is rebuilt first — relaunching a service
        against yesterday's binary would just serve old code again,
        which is the ordering the legacy path already had.
        """
        service_manager = _load_service_manager(self.project_dir)
        ensure_services = service_manager.ensure_services
        record_runtimes = service_manager.record_runtimes

        self._maybe_rebuild_before_service_start()
        runtime_map = ensure_services(
            self.project_dir,
            self._service_declarations,
            round_number=self._current_round,
            # 2026-11-20: the round's **own** plan directory.  It is what
            # lets the manager read this plan's ledger — the only record
            # that says "this process, on this port, is ours" — instead
            # of guessing from a scan of the whole plans tree, which
            # does not even hold this plan's ledger.  Without it the
            # round's own leftover was taken for a stranger's, the
            # reclaim was attempted without an identity anchor, and the
            # stop was refused: the declared port stayed held.
            **_plan_scope_kwargs(ensure_services, self.plan_dir),
        )
        self._service_runtime_map = runtime_map
        # 2026-10-25 (repair-r1-22): 本轮 ensure 产出的实例就是本轮的绑定 ——
        # VP 的请求地址由它决定，而不是由 runtime map 每次重新推导。map 仍然
        # 照记（它是"发生过什么"的记录），但它不再决定请求往哪儿发。
        for name, runtime in (runtime_map.runtimes or {}).items():
            if self._bind_service_runtime(name, runtime) is None:
                self._release_service_binding(name)

        # 2026-10-24 (repair-r3-16): the reason a service is not up
        # belongs in the event, not only in a log line that dies with the
        # process.  ``to_dict`` buries it under
        # ``services.<name>.detail``; ``unready_details`` says it
        # outright, keyed by the port the gate will block.
        unready_details = {
            str(runtime.port): runtime.detail
            for runtime in runtime_map.runtimes.values()
            if not runtime.ready
        }
        self._safe_log_freshness_event(
            "__preflight__", "services_ensured",
            {
                **runtime_map.to_dict(),
                "unready_details": unready_details,
            },
        )
        self._safe_log_freshness_event(
            "__preflight__",
            "service_bindings",
            {
                name: binding.to_dict()
                for name, binding in sorted(self._service_bindings.items())
            },
        )
        print(
            "[Verification] Declared services: "
            f"ready={runtime_map.ready_names} "
            f"unready_ports={runtime_map.unready_ports}"
        )
        if runtime_map.unready_ports:
            self._blocked_service_ports = set(runtime_map.unready_ports)
            for name, runtime in sorted(runtime_map.runtimes.items()):
                if not runtime.ready:
                    self._blocked_service_details[runtime.port] = (
                        runtime.detail
                    )
                    logger.warning(
                        "[service_manager] service %s on port %s is not "
                        "ready: %s", name, runtime.port, runtime.detail,
                    )
        # Record *after* the readiness verdict: a service that failed to
        # come up may still have left a half-started process behind, and
        # that process is exactly the orphan C3 has to reap.
        record_runtimes(
            self.plan_dir,
            self.plan_dir.name,
            runtime_map,
            project_dir=self.project_dir,
            round_number=self._current_round,
        )
        # 2026-10-24: the services are up — now record **which data
        # plane** each of them is serving.  The preflight is the only
        # moment the round knows the instance it started; every later
        # api_test compares against this fingerprint.
        self._capture_data_plane_fingerprints()
        # 2026-10-26: the round's **own** instance — the one its
        # ``ensure`` just bound.  The round-level handover record is
        # built from this snapshot and a fresh read at the round's end,
        # so a reader can tell that the address the round used belonged
        # to somebody else by the end.
        self._capture_round_serving_snapshot()
        # 2026-10-26: the round names the instance it is asking, before
        # it dispatches anything.  From here on every dispatch is
        # compared against this name, and a name that changed hands is
        # a contradiction of the round's own evidence.
        self.round_instance_epoch()
        return runtime_map

    def _capture_round_serving_snapshot(self) -> None:
        """Record the instance serving the round's own address.

        The round's ``ensure`` has just bound its services, and the
        preflight has just asked each of them who it is.  The answer
        the round already holds is the one this record is built from —
        the service is not asked a second time.

        A service that does not identify itself yields no snapshot —
        "nobody said" is an answer, and it is not the same as "somebody
        else said".
        """
        observed = getattr(self, "_observed_instances", None) or {}
        for name in sorted(self._service_bindings):
            binding = self._service_bindings.get(name)
            port = getattr(binding, "port", None)
            if not port:
                continue
            instance = observed.get(int(port))
            if instance is None:
                continue
            self._round_serving_port = int(port)
            self._round_serving_snapshot = _serving_snapshot(instance)
            return

    # ------------------------------------------------------------------
    # The round's instance epoch (2026-10-26)
    # ------------------------------------------------------------------
    #
    # "Which instance is this round asking?" is a question the round has
    # to answer **before** it dispatches anything, and to keep answering
    # while it dispatches.
    #
    # On 2026-10-26 the round asked it too late: a verification point was
    # refused a connection on port 64469 at 02:25:01, and the round could
    # not say whether the refusal was about the product or about a
    # service that had been replaced behind its back.  The criterion the
    # round was verifying — *the waiting event must be readable* — was
    # never looked at, because the round never learned who was answering
    # it.
    #
    # So the round names the instance it is asking, once, and compares
    # that name before every dispatch after it.  A name that changed is
    # a contradiction of the round's own evidence: the points answered
    # under the old name are not verdicts about the product, and they
    # get the round's one second look under the new one.

    def instance_epoch(self) -> Dict[str, Any]:
        """The round's epoch — the instance whose answers this round accepts.

        Empty when the round has not named an instance yet: either it has
        no service to ask, or the service does not identify itself.  The
        empty answer is what the loop's gate reads — a round that cannot
        say which instance it is asking must not dispatch anything.
        """
        epoch = getattr(self, "_instance_epoch", None)
        return dict(epoch) if isinstance(epoch, dict) else {}

    def round_instance_epoch(self) -> Dict[str, Any]:
        """The instance the round is asking — named now, or named already.

        The **first** successful read of ``/health/data`` names the
        epoch; from then on the round keeps the name it has and compares
        every dispatch against it.  A later read never silently replaces
        the name: replacing it would throw away the very fact the round
        needs — that the instance behind its address changed hands.

        So this method names the instance only when the round has not
        named it yet.  :meth:`establish_instance_epoch` is the operation
        that (re)names it, and it is called on purpose: at the round's
        start, and after a re-ensure that brought the service back.
        """
        epoch = self.instance_epoch()
        if epoch:
            return epoch
        return self.establish_instance_epoch()

    def _epoch_port(self) -> Optional[int]:
        """The port the round's epoch is about.

        The round's own address — the one it recorded when it first talked
        to its own service — is the port the epoch belongs to.  A round
        that never reached a service falls back to the address it is bound
        to, because that is the address its verification points will go
        to.
        """
        port = getattr(self, "_round_serving_port", None)
        if port:
            return int(port)
        for name in sorted(getattr(self, "_service_bindings", None) or {}):
            binding = self._service_bindings.get(name)
            bound = getattr(binding, "port", None)
            if bound:
                return int(bound)
        for name in sorted(getattr(self, "_service_declarations", None) or {}):
            decl = self._service_declarations.get(name)
            declared = getattr(decl, "port", None)
            if declared:
                return int(declared)
        return None

    def _epoch_service_name(self, port: Optional[int]) -> str:
        """The name of the service the epoch's port belongs to.

        The round may talk to several services; the epoch belongs to the
        one whose address it was read from.  The name is what the
        round's re-ensure needs to say which service to bring back.
        """
        if not port:
            return ""
        for name in sorted(getattr(self, "_service_bindings", None) or {}):
            binding = self._service_bindings.get(name)
            if int(getattr(binding, "port", 0) or 0) == int(port):
                return str(name)
        for name in sorted(getattr(self, "_service_declarations", None) or {}):
            decl = self._service_declarations.get(name)
            try:
                declared = int(getattr(decl, "port", 0) or 0)
            except (TypeError, ValueError):
                declared = 0
            if declared == int(port):
                return str(name)
        return ""

    def _epoch_serving_instance(self) -> Optional[Dict[str, Any]]:
        """The instance block the round's own address is served by.

        Read over ``/health/data`` — the same road a verification point's
        request travels — so the round's idea of who is answering is the
        service's own statement about itself.
        """
        port = self._epoch_port()
        if not port:
            return None
        return _health_data_instance(int(port))

    def _epoch_ensured_token(self) -> str:
        """The instance the round's **own** ensure produced.

        The round's record of the process it started (or adopted): the
        binding it holds, or the runtime the service manager reported.
        It names the instance the round **asked** for — which is not
        the same as naming the instance that **answered**, and the
        round never pretends the two are the same.

        It is the second road to a name.  A service that does not speak
        ``/health/data`` (an application of the project's own, a static
        preview, a third-party server) cannot say who it is — and the
        round does not gate it for that, because "not comparable" is
        not "wrong".  But the round still knows **which** instance it
        asked for, and that is enough to know that it is not reading an
        address nobody can account for.
        """
        for name in sorted(getattr(self, "_service_bindings", None) or {}):
            binding = self._service_bindings.get(name)
            token = str(getattr(binding, "boot_id", "") or "")
            if token:
                return token
        runtimes = getattr(
            getattr(self, "_service_runtime_map", None), "runtimes", None,
        ) or {}
        for name in sorted(runtimes):
            token = self._runtime_boot_id(runtimes.get(name))
            if token:
                return token
        return ""

    def establish_instance_epoch(self) -> Dict[str, Any]:
        """Name the instance the round is asking, right now.

        The epoch is read from ``/health/data`` and carries the pid and
        the boot id — the two facts that tell two runs of the same port
        apart.  That is the **comparable** part of the epoch: the
        instance's own statement about itself, which the round can
        compare with the next statement it gets.

        A service that does not identify itself cannot be compared —
        "nobody said" is not "somebody else said" — so the comparable
        part stays empty.  The round still names the instance it asked
        for, through its own record of the process it started, and that
        name is what keeps the epoch from being empty: a round that
        cannot name the instance it is asking would be reading an
        address whose owner nobody can say.
        """
        instance = self._epoch_serving_instance()
        token = _instance_epoch_token(instance)
        ensured_token = self._epoch_ensured_token()
        if not token and not ensured_token:
            self._instance_epoch = None
            self._instance_epoch_token = ""
            self._safe_log_freshness_event(
                "__preflight__", INSTANCE_EPOCH_EVENT,
                {
                    "plan_id": self.plan_dir.name,
                    "round": self._current_round,
                    "epoch": None,
                    "detail": (
                        "the service did not identify itself and the round "
                        "has no record of an instance; the round has nobody "
                        "to ask"
                    ),
                },
            )
            return {}
        port = self._epoch_port()
        epoch = {
            "service": self._epoch_service_name(port),
            "port": port,
            "pid": (
                instance.get("pid")
                if isinstance(instance, dict) and instance.get("pid")
                else None
            ),
            "boot_id": str((instance or {}).get("boot_id") or ""),
            "plans_dir": str((instance or {}).get("plans_dir") or ""),
            #: The comparable identity — the service's own statement.
            #: Empty when the service does not identify itself: there is
            #: nothing to compare, so the round compares nothing.
            "token": token,
            #: The instance the round's own ensure produced.  It says
            #: which instance the round asked for; it does not say that
            #: this instance answered, and it is never used for that.
            "ensured_token": ensured_token,
        }
        self._instance_epoch = epoch
        self._instance_epoch_token = token
        self._safe_log_freshness_event(
            "__preflight__", INSTANCE_EPOCH_EVENT,
            {
                "plan_id": self.plan_dir.name,
                "round": self._current_round,
                "epoch": dict(epoch),
            },
        )
        return dict(epoch)

    def _epoch_conflicts(self) -> List[Dict[str, Any]]:
        """The epoch changes the round has seen.

        ``getattr`` for the same reason as :meth:`_serving_snapshots`: an
        orchestrator built without ``__init__`` has seen none.
        """
        conflicts = getattr(self, "_instance_epoch_conflicts", None)
        if conflicts is None:
            conflicts = []
            self._instance_epoch_conflicts = conflicts
        return conflicts

    def _stale_epoch_vps(self, token: str) -> List[str]:
        """The points that were dispatched under *token*.

        They are the points whose answers belong to an instance the round
        cannot place any more.
        """
        tokens = getattr(self, "_vp_epoch_tokens", None) or {}
        return sorted(
            str(vp_id)
            for vp_id, seen in tokens.items()
            if str(seen or "") == str(token or "")
        )

    async def ensure_instance_epoch(
        self, vp_id: str, observed: Optional[Dict[str, Any]] = None,
    ) -> Dict[str, Any]:
        """Is the instance still the round's?  And what if it is not?

        Called **before** every dispatch.  When the instance behind the
        round's address changed hands, the round is asking somebody
        else: the answers obtained so far belong to a process the round
        cannot place, and the request about to go out would be measured
        against the wrong data plane.

        So the round re-ensures the service, adopts the new instance and
        updates its epoch **before** the dispatch goes out — and it
        records the contradiction, so the points answered under the old
        epoch are marked ``invalid_env`` and get the round's one second
        look under the new one.

        Args:
            vp_id: the point about to be dispatched — it names the
                contradiction in the round's own log.
            observed: the instance block the caller has already read
                (the "before" side of the dispatch).  ``None`` means the
                caller has no observation, and the round reads one.

        Returns:
            ``{"changed": bool, "epoch": dict, ...}`` — ``changed`` says
            whether the instance behind the round's address changed hands.
        """
        epoch = self.instance_epoch()
        token = str(epoch.get("token") or "")
        if not token and epoch:
            # The round named the instance it is asking, but the service
            # does not say who is answering: there is nothing to
            # compare, so there is nothing to decide.  "Nobody said" is
            # not "somebody else said".
            return {"changed": False, "epoch": epoch}
        if not token:
            # The round has not named an instance yet: this is the first
            # successful read of ``/health/data``, and it establishes
            # the epoch the rest of the round is measured against.
            epoch = self.establish_instance_epoch()
            token = str(epoch.get("token") or "")
            if not token:
                return {"changed": False, "epoch": dict(epoch)}

        instance = observed
        if instance is None:
            instance = self._epoch_serving_instance()
        current = _instance_epoch_token(instance)
        if not current or current == token:
            # "Nobody said" is not "somebody else said": an instance
            # that does not identify itself is never treated as a
            # different one.
            return {"changed": False, "epoch": epoch}

        # The instance changed hands.
        before = dict(epoch)
        affected = self._stale_epoch_vps(token)
        logger.warning(
            "[verification] the instance serving the round's address "
            "changed hands before %s was dispatched (boot %s before, boot "
            "%s after); the answers obtained under the old epoch are not "
            "verdicts about the product",
            vp_id, before.get("boot_id") or "?", current,
        )
        restored = await self._reensure_epoch_service(before)
        after = self.establish_instance_epoch() if restored else {}
        conflict = {
            "kind": EPOCH_CHANGED_CONFLICT_KIND,
            "url": self._epoch_url(before),
            "origin": _url_origin(self._epoch_url(before)),
            "failed_vps": affected,
            "succeeded_vp": None,
            "epoch_before": before,
            "epoch_after": dict(after),
            SERVING_BEFORE_FIELD: self._epoch_snapshot(before),
            SERVING_AFTER_FIELD: self._epoch_snapshot(after),
        }
        self._epoch_conflicts().append(conflict)
        self._safe_log_freshness_event(
            vp_id, INSTANCE_EPOCH_EVENT,
            {
                "plan_id": self.plan_dir.name,
                "round": self._current_round,
                "epoch_before": before,
                "epoch_after": dict(after),
                "restored": bool(restored),
                "stale_vps": affected,
            },
        )
        return {
            "changed": True,
            "epoch": dict(after),
            "before": before,
            "conflict": conflict,
        }

    def _epoch_observation(
        self, vp: dict, vp_id: str, snapshot: Optional[Dict[str, Any]],
    ) -> Optional[Dict[str, Any]]:
        """The observation the epoch check may use, if it is the right one.

        The snapshot the dispatch took is about **the point's** address.
        The epoch is about the round's own address — and in a round that
        talks to several services those are not the same question.  So
        the snapshot is only handed over when it was read from the
        epoch's port; otherwise the epoch check reads its own.
        """
        if snapshot is None:
            return None
        epoch_port = self._epoch_port()
        if not epoch_port:
            return None
        vp_port = self._serving_port_for_vp(vp, vp_id)
        if not vp_port or int(vp_port) != int(epoch_port):
            return None
        return snapshot

    def _epoch_url(self, epoch: Dict[str, Any]) -> str:
        """The address the epoch belongs to."""
        port = epoch.get("port") if isinstance(epoch, dict) else None
        if not port:
            return ""
        return f"http://127.0.0.1:{int(port)}"

    @staticmethod
    def _epoch_snapshot(epoch: Dict[str, Any]) -> Optional[Dict[str, Any]]:
        """The snapshot shape the round's handover records use."""
        if not isinstance(epoch, dict) or not epoch:
            return None
        return {
            "pid": epoch.get("pid"),
            "boot_id": str(epoch.get("boot_id") or ""),
            "plans_dir": str(epoch.get("plans_dir") or ""),
            "state_db_inode": None,
        }

    async def _reensure_epoch_service(self, epoch: Dict[str, Any]) -> bool:
        """Ask the round's own precondition for the service behind the epoch.

        The round re-ensures through the **one** precondition every
        verification path shares (:meth:`ensure_service_ready`): the
        same port probe, the same start attempt, the same HTTP
        self-check.  That is deliberate, and it is what keeps the two
        questions apart:

          * a service the round itself **restarted** is adopted — the
            expectation follows it, exactly as it follows a service the
            round brought back in any other way; and
          * a service that is merely **alive** under a stranger's boot
            id is not: the round did not start it, so it may not
            claim it, and the identity gate still refuses to ask it.

        So a port taken over by a stranger leaves the round's
        expectation where it was — the request is not sent to the
        stranger — while a service that died is brought back by the
        round's own start path, and the round's address follows it.

        Returns ``True`` when the service is serving again, so the
        epoch may be re-read.
        """
        name = str(epoch.get("service") or "")
        declaration = self._service_declarations.get(name)
        if declaration is None:
            # The bindings are keyed in lower case, the declarations keep
            # the name the plan wrote — so the round asks for the
            # declaration by the name it knows, whatever its case.
            for key, decl in sorted(self._service_declarations.items()):
                if str(key).lower() == name.lower():
                    declaration = decl
                    name = str(key)
                    break
        if declaration is None:
            return False
        try:
            outcome = await asyncio.to_thread(
                self.ensure_service_ready, declaration,
            )
        except Exception as exc:  # noqa: BLE001 - a failed start is a fact
            logger.warning(
                "[verification] the epoch's re-ensure of service %r "
                "errored: %s", name, exc,
            )
            return False
        if not outcome.get("ready"):
            logger.warning(
                "[verification] the epoch's re-ensure of service %r did "
                "not bring it back: %s", name,
                outcome.get("detail") or "no detail",
            )
            return False
        # The service may have come back **somewhere else**: the round's
        # own address follows it, and the epoch is read there.
        binding = self._service_bindings.get(name.lower())
        new_port = int(getattr(binding, "port", 0) or 0)
        if new_port and new_port != int(epoch.get("port") or 0):
            self._round_serving_port = new_port
        return True

    # ------------------------------------------------------------------
    # Data-plane identity (2026-10-24)
    # ------------------------------------------------------------------
    #
    # "Something is listening on the port" and "the thing listening is
    # the instance this round started, reading the fixture this round
    # seeded" are two different questions.  The 2026-10-24 production
    # round was graded on the first one: the port was busy, the HTTP
    # answer was 200 with ``status: ok``, and the data behind it was
    # another database — ``/health/data`` reported 0 routing rows and
    # every later assertion ran against an empty one.
    #
    # The round therefore identifies an instance by its **data plane**:
    # the port it listens on, the pid behind it, and the number of
    # ``plan_routing`` rows its ``/health/data`` reports — read over
    # the very same HTTP path an ``api_test`` VP uses, because a probe
    # that took a different road could answer a different question than
    # the VP's request does.
    #
    # 2026-10-26 (R2): the fingerprint also has to be **honest**.  The
    # 2026-10-26 production round recorded a fingerprint that said two
    # contradictory things at once — ``routing_rows=11`` (what the
    # instance answered) next to ``expected_rows=49`` (how many rows the
    # *agent's own* database held).  The two numbers come from two
    # different databases, so they can never be equal, and the record
    # phase stored the contradiction silently: every ``api_test`` VP of
    # the round then rediscovered it on its own, as an opaque
    # ``data_plane_mismatch`` block.  So the record phase now *says so*,
    # once, where it is the only place that still knows both numbers.

    def _capture_data_plane_fingerprints(self) -> Dict[str, Any]:
        """Record which data plane each declared service is serving.

        Called once, at the end of the round-start preflight — the
        moment the round knows which instance it started.  A service
        that does not answer ``/health/data`` (a project with no data
        plane of its own) is **not** recorded and is therefore never
        gated: not knowing the data plane is not the same as knowing
        it is wrong.

        The record phase is also the only place that knows **both**
        numbers at once: the count the instance answered with, and the
        count of the database **that instance declares** it reads (the
        backend's own database is only the fallback for a service that
        declares none).  When they disagree, the instance is not
        serving the database it names — so the phase says so, once, in
        a ``data_plane_fixture_mismatch`` event, instead of storing the
        contradiction silently and letting every ``api_test`` VP of the
        round rediscover it on its own.

        Never raises — a probe that fails is a service that is not
        recorded, not a broken preflight.
        """
        from service_freshness import expected_routing_rows, probe_data_plane

        # The fixture is the state database the round's own service
        # reads; its row count is what "the right data plane" means.
        # The path is resolved **here** so that the count and the
        # database it was read from travel together: "49 rows" means
        # nothing without "in *this* file", and the mismatch event has
        # to name the file it read.
        # 2026-11-19 (identity fix): the backend's own database is the
        # **fallback** baseline only.  The database a service really
        # serves is the one **it** names in its ``instance`` block
        # (``PDT_STATE_DB_PATH`` of the round's own service), and the
        # expected count has to be read from *that* file -- otherwise
        # the round compares a fixture service against the production
        # database and declares a mismatch that is not one.
        fallback_db_path: Optional[Path] = None
        try:
            from config_paths import resolve_state_db_path

            fallback_db_path = resolve_state_db_path()
        except Exception as exc:  # noqa: BLE001 - defensive
            logger.warning(
                "[data_plane] could not resolve the fixture's database: %s",
                exc,
            )
        fallback_expected: Optional[int] = None
        try:
            fallback_expected = expected_routing_rows(fallback_db_path)
        except Exception as exc:  # noqa: BLE001 - defensive
            logger.warning(
                "[data_plane] could not read the fixture's row count: %s", exc,
            )
        try:
            effective = self._effective_declarations()
        except Exception as exc:  # noqa: BLE001 - defensive
            logger.warning(
                "[data_plane] could not read the effective declarations: %s",
                exc,
            )
            effective = self._service_declarations

        fingerprints: Dict[str, Any] = {}
        for name, decl in sorted(effective.items()):
            try:
                port = int(decl.port)
            except (TypeError, ValueError):
                continue
            # 2026-11-19 (identity fix): the instance block has to be
            # read **before** the probe, because it names the database
            # this service really serves -- and the expected row count
            # belongs to *that* database.  Read once per service.
            self._record_service_instance_identity(name, port)
            identity = (
                getattr(self, "_service_instance_identity", None) or {}
            )
            recorded_instance = (
                identity.get(str(name).lower()) or {}
            )
            service_db_text = str(
                recorded_instance.get("state_db_path") or ""
            )
            db_path: Optional[Path] = fallback_db_path
            expected: Optional[int] = fallback_expected
            if service_db_text:
                # The service published the database it reads: the
                # expected count is read from **that** file.  When the
                # file cannot be read the expected count stays unknown
                # -- it must NOT fall back to the backend's own
                # database, because "no count" and "another database's
                # count" are different answers.
                db_path = Path(service_db_text)
                try:
                    expected = expected_routing_rows(db_path)
                except Exception as exc:  # noqa: BLE001 - defensive
                    logger.warning(
                        "[data_plane] could not read the row count of the "
                        "database service %s serves (%s): %s",
                        name, db_path, exc,
                    )
                    expected = None
            try:
                fingerprint = probe_data_plane(port, expected_rows=expected)
            except Exception as exc:  # noqa: BLE001 - a probe never raises
                logger.warning(
                    "[data_plane] could not probe service %s on port %s: %s",
                    name, port, exc,
                )
                continue
            if not fingerprint.answered:
                # Not an error: a service that does not speak
                # ``/health/data`` has no data plane to compare, so it
                # is never gated.
                logger.info(
                    "[data_plane] service %s on port %s did not answer "
                    "/health/data (%s); it is not data-plane gated",
                    name, port,
                    fingerprint.error or fingerprint.status or "no answer",
                )
                continue
            if (
                expected is not None
                and fingerprint.routing_rows is not None
                and fingerprint.routing_rows != expected
            ):
                # 2026-10-26 (R2): the instance answered with a count
                # that is not the fixture's — it is serving another
                # database.  Say so **once**, here: the record phase is
                # the only moment that still holds both numbers, and
                # the round must not make every VP rediscover the same
                # contradiction on its own.  One event per service, so
                # the event stays actionable.
                #
                # 2026-11-19 (identity fix): the count the instance
                # answered with is compared with the count **in the
                # database the instance itself declared**.  A
                # disagreement now means a real contradiction — the
                # service serves a different database than the one it
                # names — and not merely "the backend's own database
                # holds something else".
                try:
                    self._safe_log_freshness_event(
                        "__preflight__", "data_plane_fixture_mismatch",
                        {
                            "service": name,
                            "db_path": (
                                str(db_path) if db_path is not None else ""
                            ),
                            "expected_rows": expected,
                            "reported_rows": fingerprint.routing_rows,
                        },
                    )
                except Exception as exc:  # noqa: BLE001 - a report never raises
                    logger.warning(
                        "[data_plane] could not report the fixture mismatch "
                        "of service %s: %s", name, exc,
                    )
                # The fingerprint stops carrying the foreign count: a
                # count read from another database can never answer "is
                # this still the data plane I recorded", so every later
                # comparison falls back to the recorded count — the one
                # the instance itself reported.
                fingerprint.expected_rows = None
            fingerprints[name] = fingerprint
            # 2026-10-25: the round now also records **which instance**
            # that is — the ``instance`` block the service publishes
            # about itself.  The fingerprint says "which data plane";
            # the block says "which process".  A service that does not
            # publish one is left alone: nothing to compare, nothing to
            # gate.
            #
            # 2026-11-19 (identity fix): the block is read **before**
            # the probe now (it names the database the service serves),
            # so it is not read a second time here.
        self._data_plane_fingerprints = fingerprints
        if fingerprints:
            self._safe_log_freshness_event(
                "__preflight__", "data_plane_fingerprints",
                {
                    name: fingerprint.to_dict()
                    for name, fingerprint in fingerprints.items()
                },
            )
        return fingerprints

    # ------------------------------------------------------------------
    # The identity of the instance a request is about to reach
    # ------------------------------------------------------------------

    def _record_service_instance_identity(self, name: str, port: int) -> None:
        """Remember which instance answered for *name* on *port*.

        The block is fetched over the very road a VP's request travels.
        A service that publishes none is **forgotten** rather than
        remembered as empty: a stale expectation is worse than none,
        because it would block a VP against an instance the round
        itself has just started.
        """
        key = str(name).lower()
        instance = _health_data_instance(port)
        if instance is None:
            self._service_instance_identity.pop(key, None)
            self._observed_instances.pop(int(port), None)
            return
        self._service_instance_identity[key] = instance
        # 2026-10-25 (repair-r1-31): the block is also the round's
        # **observation** of that address — "who is listening here".
        # The evidence of every VP that talks to the port quotes it,
        # instead of making the service answer a second question.
        self._observed_instances[int(port)] = instance

    def _expected_plans_dirs(self, name: str) -> List[str]:
        """The plans tree the round **recorded** for *name* — and only that.

        The declaration is the tree the service published about itself
        when the round recorded it: a service started against a
        **fixture data plane** — the plan's ``start_cmd`` pointing
        ``PDT_PLANS_DIR`` at e.g. ``.pdt/vp_quota/plans`` — is a legal
        deployment, it serves the plans the round gave it, honestly, and
        it says so.

        2026-10-28: the round's own directories are **not** appended any
        more.  The comparison is a question about the *instance*, not
        about the round: the tree the instance declared when the round
        recorded it is the tree it must still be serving, and a tree
        nobody recorded is a tree nobody may be compared against.  The
        workspace (``project_dir``) is the primary comparison now; this
        list is the **fallback** for an instance that publishes no
        workspace at all, and it is a fallback to the recorded value,
        never to the round's own directories.

        The list is empty when the round recorded no declaration: there
        is no baseline, and "not comparable" is not "wrong".
        """
        recorded = self._service_instance_identity.get(str(name).lower()) or {}
        declared = str(recorded.get("plans_dir") or "")
        if not declared:
            return []
        try:
            return [str(Path(declared).resolve())]
        except OSError:  # pragma: no cover - defensive
            return [declared]

    def _recorded_project_dir(self, name: str) -> str:
        """The workspace the round **recorded** for *name*.

        The repository root the instance named about itself — the field
        that answers "is this still the instance of the same
        workspace?".  It is anchored on the project root, so it does not
        move when the plans tree is relocated.

        Empty when the round recorded no instance, or when the recorded
        instance was an old process that published no workspace at all.
        """
        recorded = self._service_instance_identity.get(str(name).lower()) or {}
        return str(recorded.get("project_dir") or "")

    def _expected_state_db_inode(self) -> Optional[int]:
        """The inode of the state database **this process** has open.

        The round runs inside the backend, and the backend reads the
        state database through
        :func:`config_paths.resolve_state_db_path`.  A service reading
        a *different* file — the same path with another inode — is a
        different data plane, and no amount of ``200 OK`` makes the two
        the same.
        """
        try:
            from config_paths import resolve_state_db_path

            return int(resolve_state_db_path().stat().st_ino)
        except Exception:  # noqa: BLE001 - no database, no verdict
            return None

    def _expected_state_db_inodes(self, name: str) -> List[int]:
        """The state databases this round's service may be reading.

        The **first** entry is the database the round's own service
        declared about itself when it was started — the same source the
        plans tree uses, and for the same reason: a plan whose
        ``start_cmd`` points ``PDT_STATE_DB_PATH`` at a fixture data
        plane is a legal deployment, and judging it by which database
        *this backend* happens to have open blocked the whole
        2026-10-28 round of 20261024-429-plan at ``state_db_inode``.

        The backend's own database follows as a tolerated alternative,
        so a service that serves the round's own data plane keeps
        working.  A service the round recorded no declaration for has
        no first entry; the backend's own inode is then the whole
        expectation, exactly as before.
        """
        inodes: List[int] = []
        recorded = self._service_instance_identity.get(str(name).lower()) or {}
        declared = _instance_state_db_inode(recorded)
        if declared is not None:
            inodes.append(int(declared))
        try:
            from config_paths import resolve_state_db_path

            own = int(resolve_state_db_path().stat().st_ino)
        except Exception:  # noqa: BLE001 - no database, no expectation
            own = None
        if own is not None and own not in inodes:
            inodes.append(own)
        return inodes

    @staticmethod
    def _observed_state_db_inode(instance: Dict[str, Any]) -> Optional[int]:
        """The inode of the database the answering instance reads.

        The instance publishes the inode of **its own** database, and
        that is the authoritative number: the path it names may live
        somewhere this process cannot stat (another container, another
        mount).  The published inode is preferred; the path is only
        stat'ed when the instance did not publish one.

        The body is the module-level helper, so the round's own
        comparison and the serving snapshot cannot drift apart.
        """
        return _instance_state_db_inode(instance)

    def _service_instance_mismatch(
        self, name: str, decl: Any,
    ) -> Optional[Dict[str, Any]]:
        """Is the instance answering for *name* still the round's own?

        ``None`` when it is — or when there is nothing to compare.  A
        service that publishes no ``instance`` block is not gated, and
        neither is a field the service did not answer: "not comparable"
        is not "wrong".

        The three comparisons catch three different ways of being on
        the wrong instance — each of them against the instance the
        round **recorded**, not against the round's own tree:

          * **boot id** — the round's ``ensure`` recorded the instance
            it started; a different boot id is a different process
            (something restarted the service behind the round's back,
            or a stranger took the port);
          * **workspace** — the instance belongs to another checkout,
            so what it answers about is not what it answered about
            before.  An instance that publishes no workspace falls
            back to the **plans tree** it served when the round
            recorded it;
          * **state database inode** — the same path with another
            inode is another file, i.e. another data plane.
        """
        try:
            port = int(getattr(decl, "port", 0) or 0)
        except (TypeError, ValueError):
            return None
        if not port:
            return None
        actual = _health_data_instance(port)
        if actual is None:
            return None
        return self._compare_service_instance(name, actual, port)

    def _same_instance_same_db(self, name: str, decl: Any) -> bool:
        """Is the service still the same instance, reading the same file?

        2026-11-19 (identity fix): the **row count** of the data plane
        is a *mutable* state signal -- a service that legitimately adds
        a row answers with a different count, without being a different
        data plane.  The **identity** of the data plane is the boot id
        of the process plus the inode of the database file it reads, and
        those two are what say "same instance, same database".

        ``True`` only when all of that holds:

          * the round **recorded** an instance block for this service
            and the service publishes one **now**;
          * both blocks name the same, non-empty ``boot_id``;
          * both blocks name the same database file -- their
            ``state_db_inode`` is known and equal.

        Anything else answers ``False``: "not comparable" is not
        "comparable and fine", and the round keeps its old blocking
        behaviour whenever the answer cannot be backed by evidence.
        """
        recorded = (
            getattr(self, "_service_instance_identity", None) or {}
        ).get(str(name).lower()) or {}
        if not recorded:
            return False
        try:
            port = int(getattr(decl, "port", 0) or 0)
        except (TypeError, ValueError):
            return False
        if not port:
            return False
        actual = _health_data_instance(port)
        if not isinstance(actual, dict):
            return False
        recorded_boot_id = str(recorded.get("boot_id") or "")
        actual_boot_id = str(actual.get("boot_id") or "")
        if not recorded_boot_id or not actual_boot_id:
            return False
        if recorded_boot_id != actual_boot_id:
            return False
        recorded_inode = _instance_state_db_inode(recorded)
        actual_inode = _instance_state_db_inode(actual)
        if recorded_inode is None or actual_inode is None:
            return False
        return int(recorded_inode) == int(actual_inode)

    def _compare_service_instance(
        self, name: str, actual: Dict[str, Any], port: int,
    ) -> Optional[Dict[str, Any]]:
        """Compare the instance that answered with the one the round recorded.

        The body of the comparison, split out of
        :meth:`_service_instance_mismatch` so the round's service
        preflight asks **exactly** the question the dispatch asks and
        gets exactly the same answer — one comparison, one meaning.

        The baseline is the **recorded** instance — the block the round
        fetched over the very road a verification point's request
        travels, when it recorded who was answering.  The service under
        test is usually **not** this round's own process: it serves the
        product's own plans tree and reads the product's own database.
        Asking "does the answer match *this round's* tree / *this
        process's* database" is a question about the round, not about
        the service, and it blocks every service that is somebody else
        for being somebody else.

        So all three comparisons are **recorded value against observed
        value**:

          * the **boot id** the round recorded;
          * the **workspace** the recorded instance named — its
            ``project_dir``, the repository root it belongs to.  The
            plans tree is not an identity: it says "which tree is this
            process pointed at right now", it is relocatable through
            ``PDT_PLANS_DIR``, and the per-test fixture redirects it on
            every test.  The workspace is what the instance *is*, and
            two processes of the same checkout serving two different
            trees are the same instance;
          * the **inode of the database** the recorded instance reads
            (its published inode, or the inode of the path it named).

        An instance that publishes no workspace at all — an old
        process, or one rolled back to an old build — falls back to the
        **plans tree**, still compared against the recorded tree and
        against nothing else.

        A service the round **never recorded** is not gated at all:
        not knowing who it is is not knowing that it is not ours, and a
        verdict the round cannot back is worse than no verdict.
        """
        # 2026-10-25 (repair-r1-31): this block was read **right before
        # the request** — it is the freshest statement about who is
        # listening on that port, and the evidence of the VP quotes it
        # as the answering instance.
        self._observed_instances[int(port)] = actual

        recorded = self._service_instance_identity.get(str(name).lower()) or {}
        if not recorded:
            # R2: the round has no baseline for this service, so it has
            # no verdict to hand out.  The observation above is still
            # kept — "who is listening here" is a fact worth having
            # even when it cannot be compared.
            return None

        # The workspace: what the instance is identified by.  Both sides
        # are read from the block each of them published, and the
        # baseline is the value the round **recorded**.
        expected_project_dir = self._recorded_project_dir(name)
        actual_project_dir = str(actual.get("project_dir") or "")
        # The plans tree: the fallback for an instance that publishes no
        # workspace, and the **only** expectation — the recorded tree,
        # never the round's own directories.
        expected_dirs = self._expected_plans_dirs(name)
        expected_plans_dir = expected_dirs[0] if expected_dirs else ""
        actual_plans_dir = str(actual.get("plans_dir") or "")
        expected_boot_id = str(recorded.get("boot_id") or "")
        actual_boot_id = str(actual.get("boot_id") or "")
        # The recorded block names the database the instance really
        # reads: its published inode, or — when it published none — the
        # inode of the path it named.  The backend's own database is
        # tolerated as an alternative, so a deployment that serves the
        # round's own data plane keeps working.
        expected_inodes = self._expected_state_db_inodes(name)
        expected_inode = expected_inodes[0] if expected_inodes else None
        observed_inode = self._observed_state_db_inode(actual)

        mismatched: List[str] = []
        reasons: List[str] = []

        if expected_boot_id and actual_boot_id and expected_boot_id != actual_boot_id:
            mismatched.append("boot_id")
            reasons.append(
                f"boot id {actual_boot_id!r} instead of {expected_boot_id!r}"
            )

        if expected_project_dir and actual_project_dir:
            # Both sides name a workspace: that is the comparison, and
            # it is the **only** one.  A service of the same workspace
            # serving another tree is still the same instance — which is
            # exactly what the workspace is for.
            if not self._same_path(actual_project_dir, expected_project_dir):
                mismatched.append("project_dir")
                reasons.append(
                    f"workspace {actual_project_dir!r} instead of "
                    f"{expected_project_dir!r}"
                )
        elif expected_dirs and actual_plans_dir:
            # One of the two sides names no workspace: the recorded
            # instance is an old process, or the answering one is a
            # rolled-back old process.  The comparison falls back to the
            # plans tree — against the **recorded** tree, and against
            # nothing else.  A round that recorded no tree at all has no
            # baseline here either, and judges nothing.
            if not any(
                self._same_path(actual_plans_dir, d) for d in expected_dirs
            ):
                mismatched.append("plans_dir")
                reasons.append(
                    f"plans tree {actual_plans_dir!r} instead of "
                    f"{expected_plans_dir!r}"
                )

        if (
            expected_inodes
            and observed_inode is not None
            and observed_inode not in expected_inodes
        ):
            mismatched.append("state_db_inode")
            reasons.append(
                f"state database inode {observed_inode} instead of "
                f"{expected_inode}"
            )

        if not mismatched:
            return None
        # The round's own tree and database are **evidence**, not the
        # baseline: they say what this round was about, so a reader can
        # tell "the service serves another tree" from "the round ran
        # somewhere else entirely".
        round_plans_dir = ""
        try:
            round_plans_dir = str(Path(self.plan_dir.parent).resolve())
        except OSError:  # pragma: no cover - defensive
            round_plans_dir = str(self.plan_dir.parent)
        return {
            "service": str(name).lower(),
            "port": port,
            "mismatched_fields": mismatched,
            "reasons": reasons,
            "expected_boot_id": expected_boot_id,
            "actual_boot_id": actual_boot_id,
            "expected_plans_dir": expected_plans_dir,
            "actual_plans_dir": actual_plans_dir,
            "expected_project_dir": expected_project_dir,
            "actual_project_dir": actual_project_dir,
            "expected_state_db_inode": expected_inode,
            "actual_state_db_inode": observed_inode,
            "round_plans_dir": round_plans_dir,
            "round_state_db_inode": self._expected_state_db_inode(),
        }

    # ------------------------------------------------------------------
    # The round's service preflight (2026-10-25, repair-r1-33)
    # ------------------------------------------------------------------
    #
    # The question "may this round dispatch its verification points at
    # all?" belongs to the verification loop.  The facts the answer
    # needs — the round's services, the address each one is at, and the
    # identity each one is expected to answer with — belong to the
    # agent.  The two meet through a hook: the loop installs it, the
    # agent calls it right after the round-start preflight has brought
    # the services up, and before the first verification point is
    # dispatched.
    #
    # The order is load-bearing.  The services are only there — and
    # only identified — **after** the round's own preflight has
    # ensured them, so a preflight placed before it would compare the
    # round against an instance it has not started yet.

    def set_round_service_preflight(
        self, hook: Optional[Callable[[], Optional[Dict[str, Any]]]],
    ) -> None:
        """Install the round's service preflight.

        *hook* is called once per round, after the round-start
        preflight has brought the services up and before the first
        verification point is dispatched.  It returns ``None`` when the
        round may run, or a failure record (``service``, ``port``,
        ``pid``, ``error_kind``, ``detail``) when it may not.
        """
        self._round_service_preflight = hook

    def _run_round_service_preflight(self) -> Optional[Dict[str, Any]]:
        """Ask the round's preflight whether this round may run.

        ``None`` when no preflight is installed, or when the preflight
        says the round may run.

        A preflight that **could not answer** is not a round that may
        run: the round could not establish that its services are
        usable, and the honest answer to "may this round dispatch its
        verification points" is no.  Failing closed here is what keeps
        a broken gate from turning into a round full of connection
        refusals — which is the very thing this gate exists to stop.
        """
        # ``getattr`` and not a plain attribute: an orchestrator that was
        # built without ``__init__`` (the round tests build one that way)
        # never installed a preflight, and "no preflight" means "this
        # round runs as it always did" — which is what it means.  The
        # same reading this module gives ``_executor_vps_by_id``,
        # ``_vp_dispatch_runner`` and ``verif_repo``.
        hook = getattr(self, "_round_service_preflight", None)
        if hook is None:
            return None
        try:
            failure = hook()
        except Exception as exc:  # noqa: BLE001 - a broken gate blocks
            logger.warning(
                "[verification_preflight] the round's service preflight "
                "raised (%s: %s); the round is blocked",
                type(exc).__name__, exc,
            )
            return {
                "service": "",
                "port": 0,
                "pid": None,
                "error_kind": "preflight_error",
                "detail": (
                    f"the round's service preflight raised: "
                    f"{type(exc).__name__}: {exc}"
                ),
            }
        if failure is None:
            return None
        if not isinstance(failure, dict):
            logger.warning(
                "[verification_preflight] the round's service preflight "
                "returned %s instead of a failure record; the round is blocked",
                type(failure).__name__,
            )
            return {
                "service": "",
                "port": 0,
                "pid": None,
                "error_kind": "preflight_error",
                "detail": (
                    "the round's service preflight returned no usable "
                    "failure record"
                ),
            }
        return failure

    # ------------------------------------------------------------------
    # The base-drift preflight (2026-10-29)
    # ------------------------------------------------------------------
    #
    # A verification round answers "does the code on this branch still
    # work?" — but only with respect to the branch it stands on.  A
    # branch that has drifted away from its base measures its own
    # staleness: the test that fails is failing because *the base*
    # changed the contract it depends on, and the round reports "the
    # feature is broken" about a feature nobody touched.
    #
    # The check is a **gate**, not a step: it runs once per round,
    # before the plan exists, and only a *conflict* stops the round.
    # The other outcomes are the check's own housekeeping — a dirty
    # working tree, a failed git call, a directory that is not a work
    # tree, a check that is switched off — and none of them is a
    # statement about the product.

    def _run_base_drift_preflight(self) -> Optional[Dict[str, Any]]:
        """Check the branch against its base; return a BLOCKED report or
        ``None``.

        ``None`` means "the round may go on" — the branch was in sync,
        the base was merged in, the working tree was dirty, a git call
        failed, the directory is not a work tree, or the check is
        switched off.  Only a **conflict** stops the round: it is the
        one outcome that says the tree the round is about to verify is
        not the tree anybody meant to verify.

        Every call writes an event, including the ones that let the
        round go on.  A log that only records the problems cannot answer
        "did the check run?", and "the check silently did not run" and
        "the branch was in sync" have to be told apart.

        Never raises.  A check that breaks the round it runs in is worse
        than no check at all — a broken check is reported and the round
        continues.
        """
        project_dir = getattr(self, "project_dir", None)
        try:
            report = base_drift.check_and_merge_base(
                project_dir,
                config=base_drift.BaseDriftConfig.from_plan_dir(
                    getattr(self, "plan_dir", None)
                ),
            )
        except Exception as exc:  # noqa: BLE001 — a broken check never blocks
            logger.warning(
                "[base_drift] the base-drift check raised (%s: %s); "
                "the round continues",
                type(exc).__name__, exc,
            )
            try:
                self._safe_log_freshness_event(
                    "__preflight__", "base_drift_failed",
                    {"error": f"{type(exc).__name__}: {exc}"},
                )
            except Exception as log_exc:  # noqa: BLE001 — the log never blocks
                logger.warning(
                    "[base_drift] could not write the base_drift_failed "
                    "event: %s", log_exc,
                )
            return None

        # The report is kept before anything else looks at it: it is the
        # round's drift record, whether or not the round goes on.
        self._last_base_drift_report = report

        payload = self._base_drift_report_payload(report)
        status = str(payload.get("status") or "")
        event = str(
            self._base_drift_field(report, "event", "") or "base_drift_failed"
        )
        try:
            self._safe_log_freshness_event("__preflight__", event, payload)
        except Exception as exc:  # noqa: BLE001 — the log never blocks
            logger.warning(
                "[base_drift] could not write the %s event: %s", event, exc,
            )

        if status != base_drift.STATUS_CONFLICTS:
            return None

        blocked = self._build_base_drift_blocked_report(report)
        repair_task_id = self._persist_base_drift_repair_task(report)
        if repair_task_id:
            blocked["base_drift_repair_task_id"] = repair_task_id
            blocked["base_drift_conflicts"]["base_drift_repair_task_id"] = (
                repair_task_id
            )
        return blocked

    def _build_base_drift_blocked_report(self, report: Any) -> Dict[str, Any]:
        """The report of a round that never started.

        A round that dispatched nothing has measured nothing about the
        product, so it has no verdict to give: the report says
        ``BLOCKED`` and carries **no** verification results — not an
        empty ``FAILED``, not a skipped one.  A FAILED verdict would
        send the repair chain after a product nobody ever looked at.

        The conflict's own evidence travels with the report: which base
        was merged, at which commit, and which files are in conflict.
        """
        if report is None:
            report = getattr(self, "_last_base_drift_report", None)
        payload = self._base_drift_report_payload(report)
        base_ref = str(payload.get("base_ref") or "")
        base_sha = str(payload.get("base_sha") or "")
        names = []
        for entry in payload.get("conflict_files") or []:
            name = (
                str(entry.get("path") or "")
                if isinstance(entry, Mapping)
                else str(entry or "")
            )
            if name:
                names.append(name)
        summary = (
            f"The round dispatched no verification point: merging "
            f"{base_ref or 'the base'} into the branch left conflicts in "
            f"{len(names)} file(s) ({', '.join(names[:3])}). The branch has "
            f"to be reconciled with {base_ref or 'the base'} "
            f"({base_sha or 'unknown commit'}) before the round can verify "
            f"anything."
        )
        return {
            "overall_status": "BLOCKED",
            "verification_results": [],
            "requirement_deviations": [],
            "summary": summary,
            "stop_reason": "base_drift_conflicts",
            "base_drift_conflicts": payload,
            "execution_profile": {"mode": "base_drift_blocked"},
        }

    def _persist_base_drift_repair_task(self, report: Any) -> Optional[str]:
        """Turn a conflicting report into a repair task and store it.

        In **every** mode.  The mode says what the *check* may do to the
        working tree — only ``repair`` merges or reverts anything — not
        what the round may write down.  A conflict that is merely
        reported is a conflict nobody ever resolves: the round blocks,
        no task exists, and the plan sits there until it goes
        ``failed / loop_stopped``.  Writing the task is not the check
        acting on the tree; it is the round handing the conflict to
        whoever can resolve it.

        The task is **built** by :func:`base_drift.build_conflict_repair_task`
        and **stored** by :func:`persist_conflict_repair_task` — the
        repair channel that already exists.  This method does not touch
        the database itself: one writer per row, and the writer that
        already exists is the one that enforces the field allow-list.

        Before anything is written, :func:`find_open_base_drift_merge_task`
        asks whether this plan already carries an **unfinished**
        base-drift merge task — and what state that task is in.  The
        answer decides what happens next, and the three states want
        three different things:

        * the open task is ``pending`` or ``in_progress``: it is **alive**
          — queued or running, and it *will* be dispatched.  Its id is
          handed back, no row is written, and the loop dispatches the
          task that already exists.  Stopping the plan here would be
          the worst of both worlds: the plan sits in
          ``base_drift_conflicts`` forever while the conflict it is
          already working on is never allowed to finish;
        * the open task is ``failed``: it is **dead** — the executor is
          done with it — but the conflict is still there.  A new task is
          written for it, under a new id, unless the plan has already
          had :data:`MAX_BASE_DRIFT_MERGE_ATTEMPTS` merge tasks.  That
          bound is what keeps a conflict nobody can resolve from
          producing a new task every round forever;
        * the plan has no open task: a new task is written, as before.

        The task's **id** is allocated, not written out: the plan's own
        task ids are read first and handed to
        :func:`base_drift.build_conflict_repair_task`, which asks
        :func:`repair_generator.next_repair_seq_base` for the next free
        number in this round.  A hard-coded ``repair-r<round>-01``
        collides with the row a previous cycle wrote for the same round
        number — the upsert keeps that row's runtime state, so the new
        task is born ``completed`` and the executor skips it as
        ``superseded`` without a word.  That is how a plan whose round
        counter resets every cycle burned four rounds doing nothing at
        all.

        Returns the task id — the existing one when the plan already has
        a merge task that can still run — or ``None`` when there was
        nothing to repair (the report names no conflicting file), the
        task could not be built, or the plan exhausted its merge
        attempts.

        **A task that cannot be stored, or cannot be read back, returns
        ``None``** — not a task id.  The id is what the loop dispatches
        the executor with, and an executor that is handed an id it
        cannot find runs an empty queue, reports "all tasks
        completed", and exits successfully: a round that looks like it
        repaired something and repaired nothing, and the next round
        does it again.  A lost row is reported and the round goes on;
        what it may not do is **look like a task**.  (2026-12-12: the
        write used to succeed and the id used to be handed back even
        when the write had not happened at all — ``persist`` returned
        ``False`` and the id was returned anyway.)
        """
        plan_id = str(
            getattr(getattr(self, "plan_dir", None), "name", "") or ""
        )
        # The convergence guard.  What it finds decides what this round
        # does with the conflict — it is not a yes/no that stops the
        # plan.
        existing = find_open_base_drift_merge_task(plan_id)
        if existing is not None:
            existing_task_id, existing_status = existing
            if existing_status in ("pending", "in_progress"):
                # The task can still run: hand it back to the executor
                # instead of stopping the plan.  Writing a second task
                # would put two merges on one conflict, and stopping the
                # plan would freeze a conflict that somebody is already
                # working on.
                logger.info(
                    "[base_drift] the plan %r already has an unfinished "
                    "base-drift merge task %s (%s); handing it back to "
                    "the executor",
                    plan_id,
                    existing_task_id,
                    existing_status,
                )
                return existing_task_id
            # The task is dead (``failed``) but the conflict is not.
            # Give it another chance, a bounded number of times: an
            # unbounded retry is the loop this guard exists to stop, and
            # no retry at all lets one crashed merge wedge the plan for
            # good.
            attempts = count_base_drift_merge_tasks(plan_id)
            if attempts >= MAX_BASE_DRIFT_MERGE_ATTEMPTS:
                logger.warning(
                    "[base_drift] the plan %r has had %d base-drift merge "
                    "attempts without resolving the conflict; stopping",
                    plan_id,
                    attempts,
                )
                return None
            logger.info(
                "[base_drift] the plan %r's last merge task %s failed; "
                "writing attempt %d of at most %d",
                plan_id,
                existing_task_id,
                attempts + 1,
                MAX_BASE_DRIFT_MERGE_ATTEMPTS,
            )
            # Fall through to the ordinary "write a new task" path.
        try:
            round_number = int(getattr(self, "_current_round", 0) or 0)
        except (TypeError, ValueError):
            round_number = 0
        # The ids this plan already owns.  A read that fails yields an
        # empty list, and the allocator then falls back to the first
        # number of the round — the pre-existing behaviour.  A read
        # failure must not block the round: the conflict still needs
        # somebody to resolve it.
        existing_task_ids = load_plan_task_ids(plan_id)
        try:
            task = base_drift.build_conflict_repair_task(
                report,
                plan_id=plan_id,
                project_dir=getattr(self, "project_dir", None),
                round_number=round_number,
                existing_task_ids=existing_task_ids,
            )
        except Exception as exc:  # noqa: BLE001 — a lost task never blocks
            logger.warning(
                "[base_drift] could not build the conflict repair task: %s",
                exc,
            )
            return None

        if not task:
            # The report names no conflicting file: there is nothing to
            # repair, and a task without a change scope sends the
            # executor off to "fix" files that were never in conflict.
            return None

        task_id = str(self._base_drift_field(task, "id", "") or "")
        try:
            persisted = persist_conflict_repair_task(plan_id, task)
        except Exception as exc:  # noqa: BLE001 — a lost row never blocks
            logger.warning(
                "[base_drift] the conflict repair task %r could not be "
                "stored: %s", task_id, exc,
            )
            persisted = False
        if not persisted:
            # 写不进去 = 没有任务。交出一个 id 只会让执行器去跑一个空的
            # 队列，然后报一句「All tasks completed!」退出 0 —— 那一轮看起来
            # 修过东西，其实什么都没修，而下一轮会再来一次。
            logger.warning(
                "[base_drift] the conflict repair task %r was not stored — "
                "no task id is handed back", task_id,
            )
            return None
        return task_id or None

    @staticmethod
    def _base_drift_field(report: Any, name: str, default: Any = None) -> Any:
        """Read one field of a base-drift report — an object or a mapping.

        The report is normally a :class:`base_drift.BaseDriftReport`, but
        the preflight must not care: a stubbed check may hand back a
        plain dict, and reading the one field it needs is enough.
        """
        if isinstance(report, Mapping):
            return report.get(name, default)
        return getattr(report, name, default)

    @classmethod
    def _base_drift_report_payload(cls, report: Any) -> Dict[str, Any]:
        """The report as a JSON-safe dict.

        ``to_dict`` is the report's own contract; a report without one
        (a stub, a mapping) is normalised field by field so the event
        log and the blocked report always carry the same keys.
        """
        to_dict = getattr(report, "to_dict", None)
        if callable(to_dict):
            try:
                data = to_dict()
            except Exception:  # noqa: BLE001 — a broken report is not fatal
                data = None
            if isinstance(data, dict):
                return dict(data)
        if isinstance(report, Mapping):
            return dict(report)
        return {
            "status": str(cls._base_drift_field(report, "status", "") or ""),
        }

    def service_preflight_targets(self) -> List[Dict[str, Any]]:
        """The services this round is about to use, and who they must be.

        One record per service the round is going to talk to:

          * ``service`` — the name;
          * ``port`` — the address the round is bound to;
          * ``pid`` — the process behind that address, when the round
            knows it;
          * ``health_url`` — where to ask whether it is alive;
          * ``expected_identity`` — the ``instance`` block the round
            recorded when it started the service.

        The identity is the *expectation*.  A service that publishes no
        block is never gated: there is nothing to compare, and "not
        comparable" is not "wrong".
        """
        targets: List[Dict[str, Any]] = []
        try:
            effective = self._effective_declarations()
        except Exception:  # pragma: no cover - defensive
            effective = self._service_declarations
        for name, decl in sorted(effective.items()):
            key = str(name).lower()
            try:
                port = int(getattr(decl, "port", 0) or 0)
            except (TypeError, ValueError):
                continue
            if not port:
                continue
            binding = self._service_bindings.get(key)
            pid = (
                getattr(binding, "pid", None)
                if binding is not None
                else None
            )
            if pid is None:
                runtimes = (
                    getattr(self._service_runtime_map, "runtimes", None) or {}
                )
                runtime = runtimes.get(key)
                if runtime is not None:
                    pid = getattr(runtime, "pid", None)
            health_url = str(getattr(decl, "health_url", "") or "")
            if not health_url:
                health_url = f"http://127.0.0.1:{port}/health"
            targets.append({
                "service": key,
                "port": port,
                "pid": pid,
                "health_url": health_url,
                "expected_identity": dict(
                    self._service_instance_identity.get(key) or {},
                ),
            })
        return targets

    def service_declaration(self, name: str) -> Optional[Any]:
        """The declaration of the service *name*, as this round runs it.

        The **effective** declaration: the plan's, with the port the
        round's own instance really listens on.  The round-level gate
        in the verification loop asks about a service by name, and this
        is where the name is turned into the declaration the shared
        precondition needs — so the loop and the per-verification-point
        gate look at the same address.
        """
        key = str(name or "").lower()
        try:
            effective = self._effective_declarations()
        except Exception:  # pragma: no cover - defensive
            effective = self._service_declarations
        return effective.get(key) or self._service_declarations.get(key)

    def reensure_preflight_service(
        self, name: str, port: int,
    ) -> Dict[str, Any]:
        """Bring one service back, and say whether it came.

        The round's **one** attempt at a service that is not there: the
        project is asked to start it once more, and the result goes
        through the same adoption gates a per-VP recovery uses — a
        runtime that says the service is ready is not enough, the port
        has to accept a connection and the health URL has to answer.

        Returns ``{"restored": bool, "port": int, "pid": int | None,
        "detail": str}``.
        """
        key = str(name).lower()
        try:
            effective = self._effective_declarations()
        except Exception:  # pragma: no cover - defensive
            effective = self._service_declarations
        decl = effective.get(key) or self._service_declarations.get(key)
        if decl is None:
            return {
                "restored": False,
                "port": int(port),
                "pid": None,
                "detail": f"the round has no declaration for service {key!r}",
            }
        try:
            runtime_map = self._ensure_declared_services({key: decl})
        except Exception as exc:  # noqa: BLE001 - a failed re-ensure blocks
            return {
                "restored": False,
                "port": int(port),
                "pid": None,
                "detail": (
                    f"the re-ensure of {key!r} raised: "
                    f"{type(exc).__name__}: {exc}"
                ),
            }
        verdicts = self._adopt_reensure_runtimes("__preflight__", runtime_map)
        verdict = verdicts.get(key) or {}
        runtime = verdict.get("runtime")
        if not verdict.get("accepted"):
            return {
                "restored": False,
                "port": int(port),
                "pid": None,
                "detail": str(
                    verdict.get("detail") or "the service did not come back",
                ),
            }
        return {
            "restored": True,
            "port": int(getattr(runtime, "port", port) or port),
            "pid": getattr(runtime, "pid", None),
            "detail": "",
        }

    def probe_service_liveness(self, port: int) -> bool:
        """Does a TCP connection to *port* succeed?"""
        return _tcp_reachable(int(port))

    def probe_service_health(self, health_url: str) -> bool:
        """Does *health_url* answer 200 when asked with the request header?

        The header is the one a verification point's own request carries,
        so the probe travels the same road the request will travel: a
        service that would refuse that request is refused here too.
        """
        if not health_url:
            return True
        return _health_url_answers(health_url)

    def probe_service_instance(
        self, port: int,
    ) -> Optional[Dict[str, Any]]:
        """The ``instance`` block the service on *port* publishes.

        ``None`` when the service does not answer, does not answer with
        JSON, or answers without an ``instance`` block.
        """
        return _health_data_instance(int(port))

    def service_identity_mismatch(
        self, name: str, port: int,
        observed: Optional[Dict[str, Any]] = None,
    ) -> Optional[Dict[str, Any]]:
        """Is the instance answering on *port* still the round's own?

        ``None`` when it is — or when there is nothing to compare.

        *observed* is the block the caller already read; when it is
        ``None`` the block is read here.
        """
        try:
            port = int(port)
        except (TypeError, ValueError):
            return None
        if not port:
            return None
        if observed is None:
            observed = _health_data_instance(port)
        if observed is None:
            return None
        return self._compare_service_instance(name, observed, port)

    # ------------------------------------------------------------------
    # The round's service precondition (2026-10-26)
    # ------------------------------------------------------------------
    #
    # The round has **one** precondition, and both the ``api_test`` path
    # and the ``ui_validation`` path go through it (see
    # :meth:`ensure_vp_services_ready`).  The round-level gate the
    # verification loop installs asks the same question through the
    # same function (see ``verification_loop._run_service_preflight``).
    #
    # The 2026-10-26 round had three answers to "is the service there?"
    # — the ensure said yes, the freshness check said yes (about the
    # binary, not the port), and the connection said no.  Twelve
    # verification points were graded on the connection.

    def _round_service_token(self) -> str:
        """The token this round's services are recorded under.

        The round's service-owner token: the same token the lease
        carries, the same one the ledger stamps the services with.
        ``""`` when the plan has no live owner — the ledger then
        records the service without one, which is what let the reap
        sweep stop a service the round was still using.
        """
        try:
            service_manager = _load_service_manager(self.project_dir)
            return str(
                service_manager.current_service_owner(Path(self.plan_dir)) or ""
            )
        except Exception:  # noqa: BLE001 - a token is not worth a failure
            return ""

    def _start_service_for_round(self, decl: Any) -> Dict[str, Any]:
        """Bring the service up through the round's own start path.

        The same machinery the round-start preflight uses (the
        **project's** ``service_manager``), narrowed to this one
        service, and the same adoption gates a per-VP recovery uses: a
        runtime that says "ready" is not adopted until the port accepts
        a connection and the health URL answers.

        The adoption is what moves the round's **binding** — the
        address the verification points are dispatched to — so a
        service that came back on another port is reached on that port
        and not on the one that died.
        """
        key = str(getattr(decl, "name", "") or "").lower()
        try:
            runtime_map = self._ensure_declared_services({key: decl})
        except Exception as exc:  # noqa: BLE001 - a failed start is a fact
            return {
                "ok": False,
                "port": int(getattr(decl, "port", 0) or 0),
                "pid": None,
                "detail": f"{type(exc).__name__}: {exc}",
            }
        verdicts = self._adopt_reensure_runtimes("__preflight__", runtime_map)
        self._refresh_resolved_service_placeholders()
        verdict = verdicts.get(key) or {}
        runtime = verdict.get("runtime")
        if not verdict.get("accepted"):
            return {
                "ok": False,
                "port": int(getattr(decl, "port", 0) or 0),
                "pid": None,
                "detail": str(
                    verdict.get("detail") or "the service did not come back"
                ),
            }
        port = int(getattr(runtime, "port", 0) or 0)
        return {
            "ok": True,
            "port": port,
            "pid": getattr(runtime, "pid", None),
            "detail": "",
            # The adoption gates already asked the service itself; the
            # precondition reuses that answer instead of asking again.
            "health_record": self._service_self_check_records.get(
                (key, port), {},
            ),
        }

    def _service_health_check(self, decl: Any, port: int) -> Dict[str, Any]:
        """Ask the service whether it is alive, over the guarded road.

        The declaration's own health URL — moved to the port the service
        really answers on — asked with the request guard's header.  A
        declaration that names no health URL is asked nothing: the
        plan's convention is that such a service is judged by TCP
        reachability alone.
        """
        name = str(getattr(decl, "name", "") or "").lower()
        url = _service_health_url(decl, int(port))
        if not url:
            url = self._runtime_health_url(name, int(port))
        if not url:
            return _service_self_check("")
        record = _service_self_check(url)
        self._service_self_check_records[(name, int(port))] = record
        return record

    def ensure_service_ready(
        self, decl: Any, plan_dir: Optional[Path] = None,
        round_token: str = "",
    ) -> Dict[str, Any]:
        """The round's own service precondition.

        The round-flavoured wrapper around
        :func:`ensure_service_ready`: it supplies the project, the
        round number, the plan and the **project's** service manager,
        so the service is started by the same code the project ships —
        and the start goes through the round's adoption gates, so the
        round's binding follows the service when it comes back
        somewhere else.

        See :func:`ensure_service_ready` for the three steps and for
        the shape of the returned record.
        """
        token = round_token or self._round_service_token()
        if round_token:
            # The round's own token owns the services it starts — and
            # owns them in the ledger, so the reap sweep leaves them
            # alone.  Claimed only when nobody else holds the plan.
            _claim_round_token(
                _load_service_manager(self.project_dir),
                Path(self.plan_dir), round_token,
            )
        return ensure_service_ready(
            decl,
            Path(plan_dir) if plan_dir is not None else Path(self.plan_dir),
            token,
            project_dir=Path(self.project_dir),
            round_number=self._current_round,
            plan_id=self.plan_dir.name,
            service_manager=_load_service_manager(self.project_dir),
            starter=self._start_service_for_round,
            liveness=self._service_port_is_live,
            health=self._service_health_check,
        )

    async def ensure_vp_services_ready(
        self, vp_id: str, vp: dict,
        verified: Optional[Dict[str, Dict[str, Any]]] = None,
    ) -> Optional[Dict[str, Any]]:
        """The one precondition every verification point shares.

        Both the ``api_test`` path and the ``ui_validation`` path come
        through here, before the point is dispatched.  A path that had
        a check of its own is a path that can disagree with the other
        one — and that disagreement is what cost the 2026-10-26 round
        its twelve verification points.

        *verified* carries what the round's own recovery has already
        established for this dispatch — the services it brought back
        and asked over the guarded road.  Those answers are reused:
        asking the same service a second time would be a second check,
        and one check is the point.

        Returns a BLOCKED verdict when the service the point is about
        to talk to is not serving, or ``None`` when the point may be
        dispatched.  The verdict is BLOCKED and never FAILED: a refused
        connection is a statement about the plumbing, not about the
        product.
        """
        targets = self._vp_service_targets(vp)
        if not targets:
            return None
        already = verified or {}
        blocked: List[Tuple[str, Any, Dict[str, Any]]] = []
        for key, decl in sorted(targets.items()):
            reused = already.get(key)
            if isinstance(reused, dict) and reused.get("ready"):
                self._safe_log_freshness_event(
                    vp_id, "service_ready",
                    {
                        "service": key,
                        "port": reused.get("port"),
                        "status_code": reused.get("status_code"),
                        "content_type": reused.get("content_type"),
                        "body_status": reused.get("body_status"),
                        "reused": True,
                    },
                )
                continue
            outcome = await asyncio.to_thread(self.ensure_service_ready, decl)
            if outcome.get("ready"):
                self._safe_log_freshness_event(
                    vp_id, "service_ready",
                    {
                        "service": key,
                        "port": outcome.get("port"),
                        "status_code": outcome.get("status_code"),
                        "content_type": outcome.get("content_type"),
                        "body_status": outcome.get("body_status"),
                    },
                )
                continue
            blocked.append((key, decl, outcome))
        if not blocked:
            return None

        ports: List[int] = []
        for key, decl, outcome in blocked:
            port = int(outcome.get("port") or getattr(decl, "port", 0) or 0)
            detail = str(outcome.get("detail") or "")
            if port:
                self._block_service_port(key, port, vp_id, None, detail=detail)
                ports.append(port)
            self._safe_log_freshness_event(
                vp_id, "service_not_ready",
                {
                    "service": key,
                    "port": port,
                    "error_kind": outcome.get("error_kind"),
                    "detail": detail,
                },
            )
        return self._build_service_freshness_blocked_verdict(
            vp_id, sorted(set(ports)),
        )

    def _build_preflight_blocked_report(
        self, failure: Dict[str, Any],
    ) -> Dict[str, Any]:
        """The report of a round that could not start.

        A round that dispatched nothing has measured nothing about the
        product, so it has no verdict to give: the report says
        ``BLOCKED`` and carries **no** verification results — not an
        empty ``FAILED``, not a skipped one.  A FAILED verdict would
        send the repair chain after a product nobody ever looked at.
        """
        failure = failure or {}
        service = str(failure.get("service") or "")
        port = failure.get("port")
        error_kind = str(failure.get("error_kind") or "")
        detail = str(failure.get("detail") or "")
        where = f"the service {service!r}" if service else "the round's services"
        if port:
            where = f"{where} on port {port}"
        summary = (
            f"The round dispatched no verification point: {where} was not "
            f"usable ({error_kind or 'unknown reason'}). {detail}"
        ).strip()
        return {
            "overall_status": "BLOCKED",
            "verification_results": [],
            "requirement_deviations": [],
            "summary": summary,
            "stop_reason": "service_preflight_failed",
            "service_preflight_failed": {
                "service": service,
                "port": int(port) if port else 0,
                "pid": failure.get("pid"),
                "error_kind": error_kind,
                "detail": detail,
            },
            "execution_profile": {"mode": "service_preflight_blocked"},
        }

    @staticmethod
    def _same_path(left: str, right: str) -> bool:
        """Do two paths name the same place?

        Resolved on both sides, because one of them may reach the same
        directory through a symlink (``/tmp`` → ``/private/tmp`` on
        macOS) — and the round's plan directory and the service's
        plans root have to be recognised as the same tree.
        """
        if not left or not right:
            return False
        try:
            return Path(left).resolve() == Path(right).resolve()
        except OSError:  # pragma: no cover - defensive
            return str(left) == str(right)

    def _build_service_instance_mismatch_verdict(
        self, vp_id: str, mismatch: Dict[str, Any],
    ) -> dict:
        """The verdict for a VP whose service answered as another instance.

        The request is **not** sent: a response from somebody else's
        instance is a confident verdict about somebody else's data.
        And the verdict is BLOCKED, never FAILED — FAILED would say
        "the project answered wrong", and the project was never asked.

        The evidence carries both sides of every comparison — the
        identity the round expected and the identity that answered —
        so a reader can tell "the service was restarted behind the
        round's back" from "the service serves another tree".
        """
        service = str(mismatch.get("service") or "")
        reasons = "; ".join(mismatch.get("reasons") or [])
        evidence: Dict[str, Any] = {
            "error_kind": SERVICE_INSTANCE_MISMATCH,
            "reason_code": SERVICE_INSTANCE_MISMATCH,
            "service": service,
            "expected_boot_id": mismatch.get("expected_boot_id"),
            "actual_boot_id": mismatch.get("actual_boot_id"),
            "expected_plans_dir": mismatch.get("expected_plans_dir"),
            "actual_plans_dir": mismatch.get("actual_plans_dir"),
            "expected_project_dir": mismatch.get("expected_project_dir"),
            "actual_project_dir": mismatch.get("actual_project_dir"),
            "mismatched_fields": list(mismatch.get("mismatched_fields") or []),
        }
        return {
            "status": "BLOCKED",
            "reasons": [blocked_reason(
                f"{SERVICE_INSTANCE_MISMATCH} — the instance answering for "
                f"service {service!r} on port {mismatch.get('port')} is not "
                f"the instance this round started ({reasons})"
            )],
            "actual_result": (
                f"{SERVICE_INSTANCE_MISMATCH}: the service {service!r} on "
                f"port {mismatch.get('port')} answered as another instance "
                f"(boot id {mismatch.get('actual_boot_id') or 'unknown'} "
                f"instead of {mismatch.get('expected_boot_id') or 'unknown'}; "
                f"plans tree {mismatch.get('actual_plans_dir') or 'unknown'} "
                f"instead of {mismatch.get('expected_plans_dir') or 'unknown'}) "
                f"— so the request was not sent. This verification point is "
                f"BLOCKED: the project was never asked."
            ),
            "evidence": evidence,
            "framework_checks": [],
        }

    async def _probe_data_plane(self, decl: Any, recorded: Any) -> Any:
        """Ask the service on *decl*'s port which data plane it serves.

        ``None`` when the service cannot be asked at all — the same
        thing the fingerprint records as "no answer", and equally a
        reason to treat the instance as lost.
        """
        from service_freshness import probe_data_plane

        try:
            port = int(decl.port)
        except (TypeError, ValueError):
            return None
        try:
            return await asyncio.to_thread(
                probe_data_plane, port,
                expected_rows=getattr(recorded, "expected_rows", None),
            )
        except Exception as exc:  # noqa: BLE001 - a probe never raises
            logger.warning(
                "[data_plane] probe on port %s errored: %s", port, exc,
            )
            return None

    async def _guard_api_test_data_plane(
        self, vp_id: str, vp: dict,
    ) -> Optional[dict]:
        """Is the instance this VP is about to talk to still the round's?

        Returns a BLOCKED verdict when the answer is no, ``None`` when
        the VP may go out.  The check happens **before** the request: a
        request sent to the wrong instance measures the wrong database,
        and the verdict it produces is worse than no verdict at all —
        it is a confident statement about somebody else's data.

        The rule the check enforces:

          * the instance must answer ``/health/data`` at all (a service
            that stopped answering is lost, whatever its port says);
          * the answer must be the fixture's — the same number of
            ``plan_routing`` rows the round recorded;
          * a service that does not speak ``/health/data`` is not
            gated at all (there is no data plane to compare).
        """
        if not self._data_plane_fingerprints:
            return None
        try:
            targets = self._vp_service_targets(vp)
        except Exception as exc:  # noqa: BLE001 - defensive
            logger.warning(
                "[data_plane] vp=%s could not resolve the VP's services: %s; "
                "proceeding", vp_id, exc,
            )
            return None

        for name, decl in sorted(targets.items()):
            recorded = self._data_plane_fingerprints.get(name)
            if recorded is None:
                continue
            observed = await self._probe_data_plane(decl, recorded)
            if recorded.matches(observed):
                if observed is not None and observed.port != recorded.port:
                    # The service moved (a liveness recovery relocated
                    # it): the fingerprint follows it to its new address,
                    # so the pid check keeps working for the rest of
                    # the round.
                    self._data_plane_fingerprints[name] = observed
                # 2026-10-25: the data plane is the round's — but is the
                # **instance**?  The data plane says "which data"; the
                # instance block says "which process".  A service that
                # serves the right fixture from another process (a
                # stranger that took the port, or a restart behind the
                # round's back) would pass the fingerprint check and
                # still be the wrong instance to ask.
                mismatch = self._service_instance_mismatch(name, decl)
                if mismatch is not None:
                    self._safe_log_freshness_event(
                        vp_id, "service_instance_mismatch",
                        {
                            "service": name,
                            "expected_boot_id": mismatch.get(
                                "expected_boot_id",
                            ),
                            "actual_boot_id": mismatch.get("actual_boot_id"),
                            "expected_plans_dir": mismatch.get(
                                "expected_plans_dir",
                            ),
                            "actual_plans_dir": mismatch.get(
                                "actual_plans_dir",
                            ),
                            "expected_project_dir": mismatch.get(
                                "expected_project_dir",
                            ),
                            "actual_project_dir": mismatch.get(
                                "actual_project_dir",
                            ),
                            "mismatched_fields": list(
                                mismatch.get("mismatched_fields") or [],
                            ),
                        },
                    )
                    logger.warning(
                        "[service_freshness] vp=%s: service %r answered as "
                        "another instance (%s)", vp_id, name,
                        "; ".join(mismatch.get("reasons") or []),
                    )
                    return self._build_service_instance_mismatch_verdict(
                        vp_id, mismatch,
                    )
                continue
            # 2026-11-19 (identity fix): the row count is a **mutable**
            # state signal, the identity is the boot id plus the inode
            # of the database file -- so a row count that grew on the
            # **same instance reading the same file** is a legal state
            # change, not another data plane.  The check happens before
            # the mismatch event and before the re-ensure: neither may
            # run for a service that never changed its identity.
            if (
                observed is not None
                and observed.answered
                and self._same_instance_same_db(name, decl)
            ):
                self._data_plane_fingerprints[name] = observed
                self._safe_log_freshness_event(
                    vp_id, "data_plane_state_growth",
                    {
                        "service": name,
                        "recorded": recorded.to_dict(),
                        "observed": observed.to_dict(),
                    },
                )
                logger.info(
                    "[data_plane] vp=%s: service %r grew its data plane "
                    "(%s -> %s) on the same instance and the same "
                    "database; the round follows the new count",
                    vp_id, name, recorded.routing_rows,
                    observed.routing_rows,
                )
                continue
            self._safe_log_freshness_event(
                vp_id, "data_plane_mismatch",
                {
                    "service": name,
                    "recorded": recorded.to_dict(),
                    "observed": observed.to_dict() if observed else None,
                },
            )
            logger.warning(
                "[data_plane] vp=%s: service %r no longer serves the "
                "round's fixture (recorded %s, observed %s)",
                vp_id, name, recorded.to_dict(),
                observed.to_dict() if observed else None,
            )
            recovered, restored = await self._recover_data_plane_instance(
                vp_id, name, decl, recorded,
            )
            if restored and recovered is not None:
                # The instance is back and serving the fixture: the
                # round's fingerprint follows it to its new address.
                self._data_plane_fingerprints[name] = recovered
                self._safe_log_freshness_event(
                    vp_id, "data_plane_reensure_ready",
                    {"service": name, "fingerprint": recovered.to_dict()},
                )
                continue
            return self._build_data_plane_blocked_verdict(
                vp_id, name, recorded, observed, recovered,
            )
        return None

    async def _recover_data_plane_instance(
        self, vp_id: str, name: str, decl: Any, recorded: Any,
    ) -> Tuple[Any, bool]:
        """Bring the lost instance back — once — and re-probe it.

        Returns ``(fingerprint, restored)``.  ``fingerprint`` is the
        observation of the service after the re-ensure (``None`` when
        it could not be asked); ``restored`` says whether that
        observation is the round's data plane again.

        The re-ensure goes through the same machinery the preflight
        uses (the **project's** ``service_manager``), so the service
        may end up on a **new port** — the declarations and the plan's
        resolved placeholders are refreshed to follow it, and the
        fingerprint is taken at the address the service really serves.
        """
        if name in self._data_plane_reensure_spent:
            # The round already spent its one re-ensure on this
            # service: the VPs after this one go straight to BLOCKED
            # rather than each starting a copy of it.
            return None, False
        self._data_plane_reensure_spent.add(name)

        try:
            runtime_map = await asyncio.to_thread(
                self._ensure_declared_services, {name: decl},
            )
        except Exception as exc:  # noqa: BLE001 — a failed start is a
            # failed start, not a reason to let the VP fail
            logger.warning(
                "[data_plane] vp=%s: re-ensuring service %r errored: %s",
                vp_id, name, exc,
            )
            runtime_map = None
        # 2026-10-25 (repair-r1-24): the re-ensure's result is
        # **verified** before it is adopted.  A result that names a port
        # nobody serves is not an instance, and the round must not move
        # its address there.
        verdicts = self._adopt_reensure_runtimes(vp_id, runtime_map)
        verdict = verdicts.get(name)
        if verdict is not None and not verdict.get("accepted"):
            detail = str(verdict.get("detail") or "")
            runtime = verdict.get("runtime")
            self._block_service_port(
                name,
                self._reensure_failed_port(name, runtime, decl),
                vp_id, runtime, detail=detail,
            )
            self._safe_log_freshness_event(
                vp_id, "data_plane_reensure_failed",
                {
                    "service": name,
                    "reason_code": SERVICE_UNREACHABLE,
                    "detail": detail,
                },
            )
            return None, False
        # The service may have moved: the declarations and the plan's
        # resolved placeholders have to follow it.
        self._refresh_resolved_service_placeholders()
        effective = self._effective_declarations().get(name, decl)
        fingerprint = await self._probe_data_plane(effective, recorded)
        if fingerprint is None or not fingerprint.answered:
            self._safe_log_freshness_event(
                vp_id, "data_plane_reensure_failed",
                {
                    "service": name,
                    "detail": "the service did not answer /health/data "
                              "after the re-ensure",
                },
            )
            return fingerprint, False

        expected = getattr(recorded, "expected_rows", None)
        if expected is not None:
            restored = fingerprint.routing_rows == expected
            if not restored:
                # 2026-11-19 (identity fix): the row count is mutable
                # state, the identity is the boot id plus the inode of
                # the database file.  A service that came back reading
                # **the same file** with **more rows** is the same data
                # plane as before -- the count only grew.  When no inode
                # can be read, nothing is relaxed.
                restored = False
                try:
                    fresh_port = int(getattr(effective, "port", 0) or 0)
                except (TypeError, ValueError):
                    fresh_port = 0
                fresh = (
                    _health_data_instance(fresh_port) if fresh_port else None
                )
                fresh_inode = (
                    _instance_state_db_inode(fresh)
                    if isinstance(fresh, dict) else None
                )
                if (
                    fresh_inode is not None
                    and fresh_inode in self._expected_state_db_inodes(name)
                ):
                    restored = True
        else:
            # No row count to compare: the instance the round just
            # started is the one that answers, and it is up.
            restored = self._service_runtime_ready(name)
        if not restored:
            self._safe_log_freshness_event(
                vp_id, "data_plane_reensure_failed",
                {
                    "service": name,
                    "fingerprint": fingerprint.to_dict(),
                    "detail": "the instance came back with another data plane",
                },
            )
        return fingerprint, restored

    def _service_runtime_ready(self, name: str) -> bool:
        """Is the service *name* up, as the round's runtime map says?"""
        runtime_map = self._service_runtime_map
        if runtime_map is None:
            return False
        runtime = (getattr(runtime_map, "runtimes", None) or {}).get(name)
        return bool(getattr(runtime, "ready", False))

    def _build_data_plane_blocked_verdict(
        self, vp_id: str, service: str, recorded: Any,
        observed: Any, recovered: Any,
    ) -> dict:
        """The verdict for a VP whose service stopped serving the fixture.

        The request is **not** sent: a response from the wrong instance
        would be a confident verdict about somebody else's data.  And
        the verdict is BLOCKED, never FAILED — FAILED would say "the
        project answered wrong", and the project was never asked.

        The observed fingerprint travels with the verdict: without it
        nobody can tell "the instance was replaced" from "the instance
        serves another database".

        The verdict also carries a **reason code** — the code the
        environment accounting matches on, so that the block is counted
        as an environment block and the round can be re-run rather than
        read as a contract violation.  Which code depends on why the
        block happened: ``service_unreachable`` when the round could not
        reach the service at all, ``service_data_plane_mismatch`` when
        the service answered with another data plane.
        """
        recorded_dict = recorded.to_dict() if recorded is not None else None
        observed_dict = observed.to_dict() if observed is not None else None
        recovered_dict = recovered.to_dict() if recovered is not None else None
        evidence: Dict[str, Any] = {
            "data_plane_service": service,
            "recorded_data_plane": recorded_dict,
            "observed_data_plane": observed_dict,
        }
        if recovered_dict is not None:
            evidence["recovered_data_plane"] = recovered_dict
        recorded_rows = (
            recorded_dict.get("routing_rows") if recorded_dict else None
        )
        observed_rows = (
            observed_dict.get("routing_rows") if observed_dict else None
        )
        # 2026-10-25 (repair-r1-24): the re-ensure may have failed for a
        # sharper reason than "the data plane did not come back" — the
        # round could not **reach** the service at all.  The verdict has
        # to say which one it is.
        unreachable = {
            port: text
            for port, text in (
                getattr(self, "_service_unreachable", None) or {}
            ).items()
            if recorded is not None and port == int(recorded.port)
        }
        if unreachable:
            detail = "; ".join(
                f"port {port}: {text}"
                for port, text in sorted(unreachable.items())
            )
            evidence["reason_code"] = SERVICE_UNREACHABLE
            return {
                "status": "BLOCKED",
                "reasons": [
                    blocked_reason(
                        f"{SERVICE_UNREACHABLE} — the round could not reach "
                        f"service {service!r} after the re-ensure ({detail})"
                    )
                ],
                "actual_result": (
                    f"{SERVICE_UNREACHABLE}: the re-ensure of service "
                    f"{service!r} did not produce an instance the round could "
                    f"reach, so the api_test request was not sent. detail: "
                    f"{detail}"
                ),
                "evidence": evidence,
                "framework_checks": [],
            }
        # 2026-10-27 (R3): the block has to say **why** in a code the
        # accounting layer matches on.  The unreachable branch above
        # already writes ``service_unreachable``; this branch was the
        # one that forgot, so its BLOCKED entry was invisible to the
        # environment accounting: the round was not marked
        # environment-blocked and the block was not counted as one.
        evidence["reason_code"] = SERVICE_DATA_PLANE_MISMATCH
        return {
            "status": "BLOCKED",
            "reasons": [
                blocked_reason(
                    f"service {service!r} no longer serves the round's "
                    f"fixture (recorded {recorded_rows} routing rows, "
                    f"observed {observed_rows})"
                )
            ],
            "actual_result": (
                f"data-plane identity check BLOCKED this VP: the instance "
                f"behind service {service!r} answered with a different data "
                f"plane than the one this round recorded, and one re-ensure "
                f"did not restore it. The api_test request was not sent."
            ),
            "evidence": evidence,
            "framework_checks": [],
        }

    # ------------------------------------------------------------------
    # Service liveness — per-VP recovery (2026-10-24)
    # ------------------------------------------------------------------
    #
    # The round-start preflight brings the declared services up **once**.
    # A service that dies after that stays dead for the rest of the
    # round: every VP that talks to it is graded on the connection
    # refusal, and ``api_test`` reports that refusal as FAILED — which
    # reads as "the project is broken" when the truth is "the plumbing
    # died".  One dead service cost a production round twelve VPs.
    #
    # So the per-VP runner probes the ports it is about to use and
    # brings a dead one back before the VP runs.  What it must not do
    # is restart a service that is alive: a restart re-seeds the
    # fixture and clears the execution state, so a round that
    # restarts its service per VP destroys the very state its VPs are
    # verifying.

    def _service_reensure_lock_for_round(self) -> "asyncio.Lock":
        """The lock that keeps N concurrent VPs from starting N copies
        of the same service.

        One lock per **loop**: a round runs its VPs on one event loop
        and a lock belongs to the loop it was first awaited on, so a
        new round (new loop) gets a new lock rather than an error.
        """
        loop = asyncio.get_running_loop()
        if (
            self._service_reensure_lock is None
            or self._service_reensure_lock_loop is not loop
        ):
            self._service_reensure_lock = asyncio.Lock()
            self._service_reensure_lock_loop = loop
        return self._service_reensure_lock

    def _vp_service_targets(self, vp: dict) -> Dict[str, Any]:
        """The declared services this VP depends on, keyed by name.

        Two ways a VP names a service, and both are honoured:

          * ``uses_services`` — the plan's explicit list of service
            names;
          * a **port literal** in the VP's text that belongs to a
            declared service — the ``{{svc.*}}`` placeholder was
            already expanded, so the address the VP will actually hit
            is in the text.

        A VP that names no declared service is not this method's
        business: it must not drag an unrelated service back to life.
        """
        if not self._service_declarations:
            return {}
        effective = self._effective_declarations()
        targets: Dict[str, Any] = {}

        uses = vp.get("uses_services")
        if isinstance(uses, list):
            for name in uses:
                key = str(name).lower()
                decl = effective.get(key)
                if decl is not None:
                    targets[key] = decl

        try:
            from service_freshness import (
                PROTECTED_PORTS,
                extract_service_ports,
            )
            ports = set(extract_service_ports(
                {"verification_points": [vp]}, self.project_dir,
            ))
        except Exception as exc:  # noqa: BLE001 — best effort
            logger.debug(
                "[service_freshness] could not read the VP's ports: %s", exc,
            )
            return targets
        for key, decl in effective.items():
            try:
                port = int(decl.port)
            except (TypeError, ValueError):
                continue
            # A backend-runtime port is never a service of the
            # project's — it is the orchestrator itself.
            if port in PROTECTED_PORTS:
                continue
            if port in ports:
                targets[key] = decl
        # 2026-10-25 (repair-r1-29): a service the round could not place
        # is still worth **probing**: the process that held the declared
        # port may be gone, and then the service can be placed there.
        # This is a probe, not an address — the declaration becomes the
        # effective one only if the re-ensure really produced an
        # instance.
        named = _vp_service_names(vp)
        for key, info in self._unusable_services().items():
            if key in targets:
                continue
            decl = self._service_declarations.get(key)
            if decl is None:
                continue
            if key not in named and info["port"] not in ports:
                continue
            targets[key] = decl
        return targets

    async def _recover_declared_services(
        self, vp_id: str, vp: dict,
    ) -> Dict[str, Dict[str, Any]]:
        """Make the services this VP depends on alive before it runs.

        The round-start preflight starts the declared services once
        (see :meth:`_preflight_declared_services`); this is the
        recovery for a service that dies *after* that.  A dead port is
        brought back through ``service_manager.ensure_services`` — the
        same machinery the preflight uses, and the **project's** copy
        of it (see :func:`_load_service_manager`) — and the plan's
        ``{{svc.*}}`` placeholders are re-resolved against the
        service's new address.

        Three properties this has to keep:

          * **Only the dead ones are re-ensured.**  ``ensure_services``
            is called with the dead services alone, never with the
            whole declaration set: a healthy service must not be
            restarted, and ``ensure_services`` is free to restart a
            service it considers stale.
          * **One attempt per service per round.**  A service that
            could not be brought back is remembered, so the VPs after
            it go straight to the BLOCKED gate instead of each paying
            for another failed start.
          * **One start at a time.**  The VPs of a round run
            concurrently; without the lock, every VP that sees the
            dead port would start its own copy of the service.

        Returns what the recovery **established**: the services it
        brought back, with the answer the adoption gates got from the
        service itself.  The one precondition reuses those answers
        instead of asking the same service a second time.

        Never raises: a recovery that fails must not take the round
        down — the blocked-port gate is what turns an unusable service
        into a BLOCKED verdict.
        """
        if not self._service_declarations:
            return {}
        try:
            return await self._recover_declared_services_inner(vp_id, vp)
        except Exception as exc:  # noqa: BLE001 — recovery never aborts a VP
            logger.warning(
                "[service_freshness] vp=%s service recovery errored: %s; "
                "proceeding", vp_id, exc,
            )
            return {}

    async def _recover_declared_services_inner(
        self, vp_id: str, vp: dict,
    ) -> Dict[str, Dict[str, Any]]:
        """The body of :meth:`_recover_declared_services`."""
        from service_freshness import probe_port

        verified: Dict[str, Dict[str, Any]] = {}
        targets = self._vp_service_targets(vp)
        if not targets:
            return verified

        dead: Dict[str, Any] = {}
        for key, decl in targets.items():
            if key in self._service_reensure_failed:
                continue
            probe = await asyncio.to_thread(probe_port, int(decl.port))
            if not getattr(probe, "listening", False):
                dead[key] = decl
        if not dead:
            return verified

        async with self._service_reensure_lock_for_round():
            # Re-probe under the lock: another VP may have brought the
            # service back while this one was waiting for the lock.
            still_dead: Dict[str, Any] = {}
            for key, decl in dead.items():
                if key in self._service_reensure_failed:
                    continue
                probe = await asyncio.to_thread(probe_port, int(decl.port))
                if not getattr(probe, "listening", False):
                    still_dead[key] = decl
            if not still_dead:
                return verified

            logger.warning(
                "[service_freshness] vp=%s: declared service(s) %s are not "
                "listening; bringing them back up",
                vp_id, sorted(still_dead),
            )
            try:
                runtime_map = await asyncio.to_thread(
                    self._ensure_declared_services, still_dead,
                )
            except Exception as exc:  # noqa: BLE001 — a failed start is
                # a failed start, not a reason to let the VP fail
                logger.warning(
                    "[service_freshness] vp=%s: bringing service(s) %s back "
                    "up errored: %s", vp_id, sorted(still_dead), exc,
                )
                runtime_map = None
            # 2026-10-25 (repair-r1-24): the re-ensure's result is
            # **verified** before it is adopted.  A runtime that says
            # "ready" on a port nobody listens on is not a service, and
            # adopting it would point the round's VPs at a dead address
            # — which is exactly what the production round did.
            verdicts = self._adopt_reensure_runtimes(vp_id, runtime_map)
            self._refresh_resolved_service_placeholders()

            for key, decl in still_dead.items():
                verdict = verdicts.get(key, {})
                runtime = verdict.get("runtime")
                if verdict.get("accepted"):
                    port = int(getattr(runtime, "port"))
                    # It is back — and if the preflight had blocked the
                    # port, it is not blocked any more.
                    self._unblock_service_port(key, port)
                    # The adoption gates asked the service itself; the
                    # answer is the one the precondition reuses.
                    asked = self._service_self_check_records.get(
                        (key, port), {},
                    )
                    verified[key] = {
                        "ready": True,
                        "service": key,
                        "port": port,
                        "pid": getattr(runtime, "pid", None),
                        "status_code": asked.get("status_code"),
                        "content_type": str(asked.get("content_type") or ""),
                        "body_status": str(asked.get("body_status") or ""),
                    }
                    self._safe_log_freshness_event(
                        vp_id, "service_reensure_ready",
                        {"service": key, "port": port},
                    )
                    continue
                self._service_reensure_failed.add(key)
                port = self._reensure_failed_port(key, runtime, decl)
                self._block_service_port(
                    key, port, vp_id, runtime,
                    detail=str(verdict.get("detail") or ""),
                )
                self._safe_log_freshness_event(
                    vp_id, "service_reensure_failed",
                    {
                        "service": key,
                        "port": port,
                        "reason_code": SERVICE_UNREACHABLE,
                        "detail": str(
                            verdict.get("detail")
                            or getattr(runtime, "detail", "") or ""
                        ),
                    },
                )
        return verified

    def _ensure_declared_services(self, declarations: Dict[str, Any]) -> Any:
        """Bring *declarations* back up through the project's own
        ``service_manager``.

        The same call the round-start preflight makes (same module, same
        arguments, same ownership recording), narrowed to the services
        that are actually down — a healthy service must not be touched.
        """
        service_manager = _load_service_manager(self.project_dir)
        runtime_map = service_manager.ensure_services(
            self.project_dir,
            declarations,
            round_number=self._current_round,
            # 2026-11-20: the round's **own** plan directory, so the
            # manager reads this plan's ledger when it asks whether the
            # holder of a declared port is our leftover.  A scan of the
            # whole plans tree cannot answer it: that tree does not
            # hold this plan's ledger.
            **_plan_scope_kwargs(
                service_manager.ensure_services, self.plan_dir,
            ),
        )
        record_runtimes = getattr(service_manager, "record_runtimes", None)
        if record_runtimes is not None:
            record_runtimes(
                self.plan_dir,
                self.plan_dir.name,
                runtime_map,
                project_dir=self.project_dir,
                round_number=self._current_round,
            )
        return runtime_map

    # ------------------------------------------------------------------
    # The adoption gates of a re-ensure's result (2026-10-25, repair-r1-24)
    # ------------------------------------------------------------------
    #
    # A re-ensure reports what it *thinks* it produced.  The production
    # round's re-ensure reported a service that was **ready**, on a port
    # (51725) nothing had ever listened on, and the round adopted the
    # address without asking.  The VPs then pointed at it and were graded
    # on the connection refusal.
    #
    # So the result has to be **verified** before it is adopted:
    #
    #   1. the runtime says the service is ready and carries a port;
    #   2. that port accepts a TCP connection;
    #   3. the service's health URL answers 200.
    #
    # A result that fails any of them leaves the old map alone, does not
    # move the address, and blocks the VPs that need the service with the
    # ``service_unreachable`` code.

    def _service_reensure_gates(
        self, name: str, runtime: Any,
    ) -> Tuple[bool, str]:
        """The three gates a re-ensure's result has to pass.

        Returns ``(passed, detail)``; *detail* says which gate refused
        and why — it is the text the blocked verdict carries.
        """
        if runtime is None:
            return False, "the re-ensure reported no runtime for the service"
        if _runtime_is_unusable(runtime):
            # 2026-10-25 (repair-r1-29): the re-ensure could not place
            # the service, and says so.  The port it names is the
            # declared one — somebody else's — so it is not an address
            # and the round does not move there.
            reason = str(
                getattr(runtime, "failure_reason", "")
                or getattr(runtime, "detail", "")
                or "no detail"
            )
            return False, (
                "the re-ensure reported an unusable runtime: the service "
                f"was not placed, so it names no address ({reason})"
            )
        port = getattr(runtime, "port", None)
        if not getattr(runtime, "ready", False):
            return False, (
                "the re-ensure did not report the service as ready"
                + (f": {getattr(runtime, 'detail', '') or 'no detail'}")
            )
        if not port:
            return False, "the re-ensure reported no port for the service"
        if str(getattr(runtime, "origin", "") or "") == "failed":
            # ``_relocate_service`` returns exactly this when it could
            # not place the service anywhere: the port it names is the
            # declared one, and there is no instance behind it.
            return False, (
                "the re-ensure reported a failed runtime (origin=failed); "
                "the service was not placed"
            )

        port = int(port)
        if not self._service_port_is_live(port):
            return False, (
                f"nothing accepted a TCP connection on port {port}"
            )

        health_url = self._runtime_health_url(name, port)
        if health_url:
            # The service is asked **itself**, over the guarded road —
            # the same request a verification point would send.  The
            # record is kept so the one precondition does not ask a
            # second time: one service, one question, one answer.
            record = _service_self_check(health_url)
            self._service_self_check_records[(str(name).lower(), port)] = record
            if record.get("status_code") != 200:
                return False, (
                    f"the health URL {health_url} did not answer 200"
                )
        return True, ""

    def _service_port_is_live(self, port: int) -> bool:
        """Gate 2 — is a connection accepted on *port*?

        Two oracles, and either one saying "yes" is enough: the direct
        TCP connect (1 s — the fast answer) and the round's own liveness
        probe, which names the process behind the port.
        """
        return _service_port_is_live(int(port))

    def _runtime_health_url(self, name: str, port: int) -> str:
        """The health URL of *name*'s instance at *port*.

        The declaration's own health URL, moved to the port the runtime
        reports — a service that was relocated answers on its new
        address.  Empty when the declaration declares none: there is
        then no health URL to ask, and the service is judged by the
        other two gates.
        """
        decl = self._service_declarations.get(str(name).lower())
        if decl is None:
            return ""
        try:
            from service_manager import render_declaration

            return render_declaration(decl, int(port)).health_url
        except Exception:  # pragma: no cover - defensive
            return ""

    def _adopt_reensure_runtimes(
        self, vp_id: str, runtime_map: Any,
    ) -> Dict[str, Dict[str, Any]]:
        """Verify every runtime a re-ensure produced, and adopt the ones
        that pass.

        The **accepted** runtimes are the only ones folded into
        ``_service_runtime_map``: a rejected one leaves the old entry
        standing, so the round's address does not move to a port nobody
        serves.  The address the VPs are pointed at follows the
        binding, and only an accepted runtime rebinds it.

        Returns ``{name: {"accepted": bool, "detail": str, "runtime": ...}}``
        — the caller turns a refusal into a BLOCKED verdict.
        """
        verdicts: Dict[str, Dict[str, Any]] = {}
        accepted: Dict[str, Any] = {}
        runtimes = getattr(runtime_map, "runtimes", None) or {}
        for name, runtime in runtimes.items():
            passed, detail = self._service_reensure_gates(name, runtime)
            verdicts[name] = {
                "accepted": passed,
                "detail": detail,
                "runtime": runtime,
            }
            if not passed:
                logger.warning(
                    "[service_freshness] vp=%s: the re-ensure of service %r "
                    "was not adopted: %s", vp_id, name, detail,
                )
                continue
            accepted[name] = runtime
            # 2026-10-25: the round's own re-ensure started a **new**
            # instance — a new process, a new boot id.  The expectation
            # follows it, or the next VP would compare the new instance
            # against the old one's boot id and block a service the
            # round itself has just brought back.  Only a service the
            # round had recorded an identity for is re-read: there is
            # nothing to move otherwise, and a service the round never
            # identified is not gated in the first place.
            if str(name).lower() in self._service_instance_identity:
                self._record_service_instance_identity(
                    name, int(getattr(runtime, "port")),
                )
            self._safe_log_freshness_event(
                vp_id, "service_reensure_verified",
                {
                    "service": name,
                    "port": int(getattr(runtime, "port")),
                    "pid": getattr(runtime, "pid", None),
                    "boot_id": self._runtime_boot_id(runtime),
                },
            )
        if accepted:
            self._merge_service_runtime_map(
                self._runtime_map_subset(runtime_map, accepted),
            )
        return verdicts

    @staticmethod
    def _runtime_map_subset(runtime_map: Any, runtimes: Dict[str, Any]) -> Any:
        """A runtime map carrying only *runtimes*."""
        from service_manager import ServiceRuntimeMap

        subset = ServiceRuntimeMap(runtimes=dict(runtimes))
        try:
            subset.duration_seconds = float(
                getattr(runtime_map, "duration_seconds", 0.0) or 0.0,
            )
        except Exception:  # pragma: no cover - defensive
            pass
        return subset

    def _merge_service_runtime_map(self, runtime_map: Any) -> None:
        """Fold a re-ensure's runtime map into the round's.

        The re-ensure only knows about the services it was asked to
        bring back; the healthy ones stay in the map the preflight
        built.  The merged map is the **record** of what the re-ensure
        found.

        The address the VPs are pointed at follows the **binding**,
        not the map: a re-ensure that really produced a live instance
        rebinds the round (the address is allowed to move exactly once,
        explicitly), and a re-ensure that failed releases the binding
        (there is no instance to talk to, and the blocked-port gate
        turns that into a BLOCKED verdict instead of a request to a
        dead port).

        Only **verified** runtimes reach this method — the adoption
        gates live in :meth:`_adopt_reensure_runtimes`, so a runtime
        that never came up is not merged into the map at all.
        """
        if runtime_map is None:
            return
        new_runtimes = getattr(runtime_map, "runtimes", None) or {}
        current = self._service_runtime_map
        if current is None:
            self._service_runtime_map = runtime_map
        else:
            try:
                current.runtimes.update(new_runtimes)
            except Exception as exc:  # noqa: BLE001 — defensive
                logger.warning(
                    "[service_freshness] could not merge the runtime map: %s",
                    exc,
                )
        # The binding is what the VPs are dispatched to.  A re-ensure
        # that produced a live instance rebinds the round; one that
        # did not releases it — an address nobody listens on is not
        # an address a request may be sent to.
        for name, runtime in new_runtimes.items():
            if self._bind_service_runtime(name, runtime) is None:
                self._release_service_binding(name)

    def _refresh_resolved_service_placeholders(self) -> None:
        """Re-resolve the plan's ``{{svc.*}}`` placeholders.

        A service that had to move (its port was taken by a foreign
        process) must not leave the VPs pointing at the address it used
        to have.  The plan on disk keeps its placeholders, so the
        re-resolution starts from the **unresolved** plan — a resolved
        copy cannot be resolved again.
        """
        source = self._unresolved_plan_data
        if source is None or not self._executor_vps_by_id:
            return
        try:
            resolved = self._resolve_service_placeholders(source)
            fresh = self._convert_plan_to_executor_schema(resolved)
        except Exception as exc:  # noqa: BLE001 — defensive
            logger.warning(
                "[service_freshness] placeholder refresh failed: %s", exc,
            )
            return
        by_id = {str(vp.get("id")): vp for vp in fresh.get("vps", [])}
        for vp_id, vp in self._executor_vps_by_id.items():
            new_vp = by_id.get(vp_id)
            if new_vp is None:
                continue
            vp.update(new_vp)

    def _reensure_failed_port(
        self, key: str, runtime: Any, decl: Any,
    ) -> int:
        """The port to block when a re-ensure of *key* did not deliver.

        The port the runtime named (the address the round was about to
        point its VPs at) — and, when the runtime named none, the
        declared port.  The address the VPs are *currently* pointed at
        is blocked as well: it is the one the request would have gone
        to.
        """
        port = getattr(runtime, "port", None)
        if port:
            return int(port)
        declared_port = getattr(decl, "port", None)
        if declared_port:
            return int(declared_port)
        bound = self._bound_service_port(key)
        return int(bound) if bound else 0

    def _block_service_port(
        self, key: str, port: int, vp_id: str, runtime: Any,
        detail: str = "",
    ) -> None:
        """Record that *key*'s port is unusable, and say why.

        The blocked-port gate turns this into a BLOCKED verdict; the
        report it carries has to name the failure, not just the port.

        Every address this service could be reached at is blocked — the
        one the re-ensure named, the declared one, and the one the
        round is currently bound to.  A request must not escape to any
        of them.
        """
        detail = str(detail or getattr(runtime, "detail", "") or "")
        ports = {int(port)}
        declared = self._service_declarations.get(key)
        declared_port = getattr(declared, "port", None)
        if declared_port is not None:
            ports.add(int(declared_port))
        bound = self._bound_service_port(key)
        if bound:
            ports.add(int(bound))
        self._blocked_service_ports.update(ports)
        # 2026-10-25 (repair-r1-24): the round could not **reach** the
        # service.  That is a different failure from "the service is
        # not ready", and the verdict has to say which one it is.
        for blocked_port in ports:
            self._service_unreachable[blocked_port] = detail
        try:
            from service_freshness import ServiceFreshnessReport
            report = ServiceFreshnessReport()
        except Exception:  # pragma: no cover - defensive
            return
        report.action = "blocked"
        report.detail = (
            f"service {key!r} on port {port} could not be brought back up "
            f"before VP {vp_id}"
            + (f": {detail}" if detail else "")
        )
        self._last_service_freshness_report = report
        logger.warning(
            "[service_freshness] service %s on port %s could not be "
            "revived: %s", key, port, detail or "no detail",
        )

    def _unblock_service_port(self, key: str, port: int) -> None:
        """A service that is alive again is not blocked."""
        self._blocked_service_ports.discard(port)
        declared = self._service_declarations.get(key)
        declared_port = getattr(declared, "port", None)
        if declared_port is not None:
            self._blocked_service_ports.discard(int(declared_port))


    def _maybe_rebuild_before_service_start(self) -> Optional[RebuildResult]:
        """Rebuild a stale build artefact before (re)starting services.

        Shared by both preflight paths. Never raises — a rebuild failure
        is logged and the caller proceeds; the per-VP freshness check
        will retry it with the full rebuild agent.

        2026-10-14 (single-flight): the rebuild is registered in the
        round's ``_BinaryRebuildCoordinator`` like any VP arm would be,
        so the VPs dispatched after this point can SEE it. That
        visibility is the semantics the round is built on: preflight
        rebuilds once, and the VPs after it do not rebuild again — they
        just re-check freshness and block if it is still stale.

        The call stays synchronous. ``run_full_verification`` reaches
        this before the round's event loop exists, so there is no loop
        to starve and nothing to await yet; that fact is pinned by
        ``test_preflight_rebuild_really_runs_with_no_event_loop`` in
        ``tests/unit/test_verification_rebuild_offloop.py``. (The old
        "the per-VP freshness check will retry it" promise above no
        longer holds after a FAILED preflight rebuild: that is the
        single-flight contract, and it is what stops the 20-VP retry
        storm.)

        2026-11-01: the method now **returns** what it did — the
        ``RebuildResult`` of the rebuild it ran, or ``None`` when
        nothing had to be rebuilt.  That is an addition, not a change:
        the two existing call sites ignore the return value, and the
        many ``monkeypatch.setattr(agent, "_maybe_rebuild_before_service_start",
        lambda: None)`` stubs stay legal because ``None`` is exactly
        what the fresh path returns.  The round-level preflight
        (:meth:`_run_binary_freshness_round_preflight`) is the caller
        that reads it — it has to put the rebuild's own verdict into the
        report it hands back.
        """
        freshness = check_binary_freshness(
            self.project_dir,
            cache=self._freshness_cache,
            expected_module_paths=_ci_runner_module_paths(self.project_dir),
        )
        if not freshness.is_stale:
            return None
        if getattr(freshness, "provenance_violations", ()):
            # 2026-11-04: a provenance failure is not a stale build — the
            # bytes on disk are fine, they are just not the bytes this
            # round is about.  There is nothing to rebuild; the fix is to
            # load the right file.
            #
            # ``getattr`` on purpose: the freshness report is duck-typed
            # by the callers' stubs, and a stand-in that predates the
            # provenance dimension must not blow up the preflight.
            #
            # 2026-11-05 (merge): ``return None`` rather than a bare
            # ``return`` — the method's contract is
            # ``Optional[RebuildResult]`` and ``None`` is what "nothing
            # was rebuilt" means to the round preflight that reads it.
            logger.warning(
                "[service_freshness] the code about to run does not come "
                "from the tree under test: %s", freshness.detail,
            )
            return None
        logger.warning(
            "[service_freshness] binary stale before service restart: "
            "%s; rebuilding first", freshness.detail,
        )
        self._safe_log_freshness_event(
            "__preflight__", "binary_stale_detected",
            {
                "kind": freshness.kind,
                "detail": freshness.detail,
                "evidence": freshness.evidence,
            },
        )
        from binary_rebuild_agent import attempt_intelligent_rebuild
        from sub_agent_registry import sub_agent_registry

        def _rebuild_for_services() -> Any:
            return attempt_intelligent_rebuild(
                self.project_dir,
                freshness,
                coding_tool=self.coding_tool,
                plan_id=self.plan_dir.name,
                vp_id="__preflight__",
                registry=sub_agent_registry,
            )

        rebuild_result = self._rebuild_coordinator.run_once_sync(
            self._rebuild_coordinator.key_for(
                self.project_dir, freshness.kind,
            ),
            _rebuild_for_services,
        )
        self._safe_log_freshness_event(
            "__preflight__", "binary_rebuild_attempted",
            rebuild_result.to_dict(),
        )
        return rebuild_result

    def _run_binary_freshness_round_preflight(self) -> Optional[Dict[str, Any]]:
        """Round-level gate: may this round verify anything at all?

        Returns ``None`` when the round may go on, and the BLOCKED
        report when it may not.

        The shape of the check is: look, rebuild if needed, look again.

          * Not stale on the first look → ``None``.  Nothing is rebuilt;
            a healthy tree must not cost a build.
          * Stale, and the rebuild made it fresh → ``None``.  The round
            goes on against the fresh tree.
          * Stale, and it is still stale after the rebuild → the
            environment BLOCKED report.  The rebuild either failed or
            could not fix the tree, and the round has to say which.

        The second look is a **real** second look: ``_freshness_cache``
        is write-only (it records every check and is never read back),
        so the re-check re-runs the mtime sweep and sees the tree as it
        is *now*.  There is no cache to invalidate.

        This is a verdict, not a second rebuild path: the rebuild still
        goes through ``_maybe_rebuild_before_service_start`` and hence
        through the round's ``_BinaryRebuildCoordinator`` single-flight,
        exactly like the two preflight arms that already call it.
        """
        freshness = check_binary_freshness(
            self.project_dir, cache=self._freshness_cache,
        )
        if not freshness.is_stale:
            return None

        rebuild_result = self._maybe_rebuild_before_service_start()

        freshness = check_binary_freshness(
            self.project_dir, cache=self._freshness_cache,
        )
        if not freshness.is_stale:
            return None

        return self._build_binary_freshness_round_blocked_report(
            freshness, rebuild_result,
        )

    def _build_binary_freshness_round_blocked_report(
        self,
        freshness: FreshnessReport,
        rebuild_result: Optional[RebuildResult] = None,
    ) -> Dict[str, Any]:
        """The report of a round the environment blocked before it began.

        A round that dispatched nothing has measured nothing about the
        product, so it has no verdict to give: ``verification_results``
        is **empty** — not a FAILED row, not a skipped one.  A FAILED
        verdict would send the repair chain after a deliverable nobody
        ever looked at.

        The payload carries the evidence a reader needs to act on it:
        what kind of artefact it was, which files were stale (and which
        were merely missing bytecode — that is not the same problem),
        which surface was scanned, the command that was supposed to fix
        it, and what the rebuild attempt actually returned.
        """
        detail = str(getattr(freshness, "detail", "") or "")
        evidence = str(getattr(freshness, "evidence", "") or "")
        summary = "binary freshness preflight failed"
        if detail:
            summary = f"{summary}: {detail}"
        # The rebuild's own verdict.  ``RebuildResult.to_dict()`` is the
        # contract; a result that does not carry it must not turn an
        # environment problem into an AttributeError inside the gate.
        rebuild_attempt: Optional[Dict[str, Any]] = None
        if rebuild_result is not None:
            to_dict = getattr(rebuild_result, "to_dict", None)
            if callable(to_dict):
                rebuild_attempt = to_dict()
            elif isinstance(rebuild_result, Mapping):
                rebuild_attempt = dict(rebuild_result)
        return {
            "overall_status": "BLOCKED",
            "verification_results": [],
            "requirement_deviations": [],
            "summary": summary,
            "stop_reason": BINARY_FRESHNESS_PREFLIGHT_ERROR_KIND,
            "binary_freshness_preflight_failed": {
                "kind": str(getattr(freshness, "kind", "") or ""),
                "detail": detail,
                "evidence": [evidence] if evidence else [],
                "rebuild_command": getattr(
                    freshness, "rebuild_command", None,
                ),
                "scan_scope": str(getattr(freshness, "scan_scope", "") or ""),
                "scan_note": str(getattr(freshness, "scan_note", "") or ""),
                "missing_pyc_files": list(
                    getattr(freshness, "missing_pyc_files", ()) or ()
                ),
                "stale_pyc_files": list(
                    getattr(freshness, "stale_pyc_files", ()) or ()
                ),
                "rebuild_attempt": rebuild_attempt,
            },
            "execution_profile": {"mode": "binary_freshness_preflight_blocked"},
        }

    def _resolve_service_placeholders(self, plan_data: dict) -> dict:
        """Expand ``{{svc.<name>.<field>}}`` in the in-memory plan.

        Deliberately **in-memory only**: the on-disk plan keeps its
        placeholders so every round re-resolves them against the
        current declaration, and a persisted resolved copy can never go
        stale against a changed port. Only the plan handed to the
        executor is resolved.
        """
        if not self._service_declarations:
            return plan_data
        try:
            from service_declaration import apply_resolution
        except Exception as exc:  # pragma: no cover - defensive
            logger.warning(
                "[service_declaration] cannot resolve placeholders (%s); "
                "VPs will see the raw {{svc.*}} text", exc,
            )
            return plan_data
        # 2026-10-24: keep the **unresolved** plan.  A service that
        # moves has to be re-resolved, and a resolved copy cannot be
        # resolved again — the placeholders are gone by then.
        self._unresolved_plan_data = plan_data
        # 2026-09-18（端口让路）：解析必须按**实际**端口，不是声明端口 ——
        # 端口被外人占着时 preflight 会另起一个（``_relocate_service``），
        # 此时 {{svc.<name>.url}} 必须指向新端口，否则 VP 会去打那个别人的
        # 进程。
        resolved = apply_resolution(plan_data, self._effective_declarations())
        self._safe_log_freshness_event(
            "__preflight__", "service_placeholders_resolved",
            {"services": sorted(self._service_declarations)},
        )
        return resolved

    def _preflight_legacy_service_freshness(self, plan_data: dict) -> Any:
        """The pre-2026-09-18 preflight, for plans with no ``services``
        declaration: scrape ports out of the VP command text, then
        restart whatever is dead or stale."""
        from service_freshness import (
            ServiceFreshnessReport,
            assess_service_freshness,
        )

        report = ServiceFreshnessReport()
        self._last_service_freshness_report = report
        report = assess_service_freshness(self.project_dir, plan_data)
        self._last_service_freshness_report = report
        self._safe_log_freshness_event(
            "__preflight__", "service_freshness_assessed",
            report.to_dict(),
        )
        if not report.needs_restart:
            return report

        # Build first, restart second.
        self._maybe_rebuild_before_service_start()

        from service_restart_agent import attempt_service_restart
        from sub_agent_registry import sub_agent_registry
        restart_result = attempt_service_restart(
            self.project_dir,
            report.needs_restart,
            report.probes,
            coding_tool=self.coding_tool,
            plan_id=self.plan_dir.name,
            vp_id="__preflight__",
            registry=sub_agent_registry,
        )
        self._safe_log_freshness_event(
            "__preflight__", "service_freshness_restart",
            restart_result.to_dict(),
        )
        if restart_result.success:
            report.action = "restarted"
            report.detail = (
                f"restarted port(s) {restart_result.ports_restarted}; "
                f"post-check passed"
            )
            print(
                "[Verification] Service freshness preflight: "
                f"restarted {restart_result.ports_restarted}"
            )
        else:
            report.action = "blocked"
            report.detail = restart_result.diagnostics
            self._blocked_service_ports = set(report.needs_restart)
            logger.warning(
                "[service_freshness] preflight blocked: %s",
                restart_result.diagnostics,
            )
        return report

    def _build_unusable_service_blocked_verdict(
        self, vp_id: str, services: List[str], ports: List[int],
    ) -> dict:
        """Synthesize a BLOCKED verdict for a VP whose service could not
        be placed.

        The service is **missing**, not broken: the round found the
        declared port held by a process that is not the service, could
        not place it anywhere else, and therefore has no address to
        send this VP to.  The verdict names the service — a blocked
        port on its own does not say which service was missing.
        """
        detail = "; ".join(
            f"{name}: {self._unusable_services().get(name, {}).get('reason', '')}"
            for name in services
        )
        return {
            "status": "BLOCKED",
            "reasons": [
                blocked_reason(
                    f"{SERVICE_UNUSABLE} — the round could not place the "
                    f"service(s) {list(services)}, so it has no address to "
                    f"send this VP to ({detail})"
                )
            ],
            "actual_result": (
                f"service(s) {', '.join(services)} could not be placed, so "
                f"the round has no address for this VP: {detail}"
            ),
            "evidence": {
                "reason_code": SERVICE_UNUSABLE,
                "unusable_services": list(services),
                "blocked_ports": list(ports),
            },
            "framework_checks": [],
        }

    def _build_service_freshness_blocked_verdict(
        self, vp_id: str, ports: List[int],
    ) -> dict:
        """Synthesize a BLOCKED verdict for a VP whose service port the
        round-start preflight could not revive.

        Mirrors :meth:`_build_binary_freshness_blocked_verdict` —
        ``actual_result`` carries the preflight detail so downstream
        consumers (report, bridge UI, repair generator) show *why*
        instead of a generic schema-rejection message.
        """
        report = self._last_service_freshness_report
        detail = (
            (getattr(report, "detail", "") or "")
            or "service restart failed at round-start preflight"
        )
        evidence: Dict[str, Any] = {"blocked_ports": list(ports)}
        if report is not None:
            evidence["service_freshness"] = report.to_dict()
        # 2026-10-25 (repair-r1-24): the round could not **reach** the
        # service — the re-ensure produced no instance to talk to.  That
        # is a different failure from "the service is not ready", and a
        # report reader has to be able to tell them apart.
        unreachable = {
            port: self._service_unreachable[port]
            for port in ports
            if port in (getattr(self, "_service_unreachable", None) or {})
        }
        if unreachable:
            detail = "; ".join(
                f"port {port}: {text}" for port, text in sorted(unreachable.items())
            )
            evidence["reason_code"] = SERVICE_UNREACHABLE
            evidence["unreachable_ports"] = sorted(unreachable)
            return {
                "status": "BLOCKED",
                "reasons": [
                    blocked_reason(
                        f"{SERVICE_UNREACHABLE} — the round could not reach "
                        f"the service on port(s) {ports} after the re-ensure "
                        f"({detail})"
                    )
                ],
                "actual_result": (
                    f"{SERVICE_UNREACHABLE}: the re-ensure of the service on "
                    f"port(s) {ports} did not produce an instance the round "
                    f"could reach, so the request was not sent. detail: "
                    f"{detail}"
                ),
                "evidence": evidence,
                "framework_checks": [],
            }
        return {
            "status": "BLOCKED",
            "reasons": [blocked_reason(f"service not ready on port(s) {ports}")],
            "actual_result": (
                f"service freshness preflight BLOCKED this VP: port(s) "
                f"{ports} could not be restarted before the round. "
                f"detail: {detail}"
            ),
            "evidence": evidence,
            "framework_checks": [],
        }

    @staticmethod
    def _convert_plan_to_executor_schema(plan_data: dict) -> dict:
        """Convert the LLM plan to the executor's expected schema.

        LLM emits ``verification_points`` with ``id`` /
        ``verification_method``; the executor expects ``vps`` with
        ``id`` / ``method``. ``depends_on`` passes through unchanged
        (used by the executor's intra-batch ordering). The
        ``layer`` field was removed in 2026-06-13 — the executor no
        longer partitions VPs into L1/L2/L3 tiers.
        """
        verification_points = plan_data.get("verification_points", [])
        vps: List[Dict[str, Any]] = []
        for vp in verification_points:
            # Copy all relevant VP fields for the sub-agent runner.
            # 2026-09-13: per-VP timeout interface
            # DELETED. The plan's ``timeout_seconds`` value (which let a
            # legacy plan shrink VP-023 to 120s and stall round 4) is
            # NO LONGER forwarded — the field is fixed at 3600 for
            # event-observability purposes only. Enforcement is the
            # flat ``HARD_WALL_CLOCK_CAP_SECONDS=3600`` outer cap in
            # VerificationSubAgent plus the 15-min idle detector in
            # coding_tool.
            vps.append(
                {
                    "id": vp.get("id", "unknown"),
                    "method": vp.get("verification_method", "code_review"),
                    "depends_on": list(vp.get("depends_on", []) or []),
                    "title": vp.get("title", ""),
                    "expected_result": vp.get("expected_result", ""),
                    # 2026-09-18：`target_url` 之前**根本没有被带过来** ——
                    # 计划提示词把它写成 ui_validation 的必填字段，但转换器
                    # 和 VP prompt 都不带它，子 agent 从来不知道要打开哪个
                    # URL（只能从 expected_result 的散文里猜）。同时它也是
                    # 被阻断端口门禁的一条判定依据。
                    "target_url": vp.get("target_url", ""),
                    # 2026-09-18：VP 不再有 test_command。它的判定依据是
                    # method 自己的产物（api_test 的 request+assertions、
                    # code_review 的 citations、ui_validation 的
                    # checkpoints），见 verification_api_runner /
                    # verification_evidence。可选的 ``evidence_command``
                    # 由框架直跑、只作佐证，不参与判定。
                    "evidence_command": vp.get("evidence_command", ""),
                    # 2026-09-18（VP 判定重构）：api_test 的判定输入。
                    # 不带过去的话 `_run_api_test_vp` 会看到一份没有
                    # request/assertions 的 VP，只能判 schema 失败。
                    "request": vp.get("request"),
                    "assertions": vp.get("assertions"),
                    # 2026-09-18（D2）：full_ci 的判定输入。不带过去的话
                    # `_run_full_ci_vp` 会看到一份没有 ci_entry 的 VP，
                    # 只能判 schema 失败 —— 和上面 request/assertions 同
                    # 一个坑。
                    "ci_entry": vp.get("ci_entry", ""),
                    "ci_timeout_seconds": vp.get("ci_timeout_seconds"),
                    # 2026-11-06：e2e 的子类必须**活着**到分派表手里 ——
                    # `e2e_kind` 说这条 e2e 是命令类（框架判得了，退出码就是
                    # 判据）还是浏览器类（框架判不了，只能升级回 LLM 子会话），
                    # `entry_command` 是那条命令。字段清单漏了这两个 ⇒ 每一条
                    # e2e 到分派表手里都成了浏览器类 ⇒ 升级回 LLM（2026-11-05
                    # 实测：确定性计划流里那条命令类 e2e 被送进 scripted LLM
                    # 会话，必 FAILED）。
                    E2E_KIND_FIELD: vp.get(E2E_KIND_FIELD, ""),
                    ENTRY_COMMAND_FIELD: vp.get(ENTRY_COMMAND_FIELD, ""),
                    # 成本闸的输入：同一个字段清单漏掉它 ⇒ 成本闸在这条路上
                    # 是空转的（读不到 `cost` ⇒ 「照常跑」）。
                    COST_FIELD: vp.get(COST_FIELD),
                    # 2026-09-18：依赖服务名要带过去。被阻断端口的判定允许
                    # 按名字匹配（占位符在派发前已展开，但 name 匹配是更直接
                    # 的一条路），丢了它这条门禁就只能靠正则去刮 URL。
                    "uses_services": list(vp.get("uses_services") or []),
                    "priority": vp.get("priority", "medium"),
                    "timeout_seconds": 3600,
                    # 2026-09-16 两阶段：阶段字段必须带进执行器 schema，
                    # 否则执行器看到的所有 VP 都是 Phase 1，门禁永不生效
                    # （全量关卡会在 Phase 1 里跟着一起跑）。
                    "verification_phase": vp.get("verification_phase", 1),
                    "phase_order": vp.get("phase_order"),
                    # 2026-09-16 计划增量：被本轮评估废弃的 VP 要带进去，
                    # 否则执行器会照跑一条已经不需要的验证点。
                    "obsolete": bool(vp.get("obsolete")),
                }
            )
        return {"vps": vps}

    @staticmethod
    def _executor_round_no(executor: Any) -> int:
        """执行器这一轮是第几轮（``0`` = 轮次未知）。

        问的是执行器自己的那一份（它盖戳时用的就是它），所以两边的轮次
        不可能对不上。问不出来（替身执行器没这个方法、轮次没绑定）→ 0，
        调用方据此**不清空**账本。

        :param executor: 执行器（任何有 ``_verdict_round_no`` 的对象）。
        :return: 轮次号（``0`` = 轮次未知）。
        """
        getter = getattr(executor, "_verdict_round_no", None)
        if getter is None:
            return 0
        try:
            round_no = int(getter())
        except (TypeError, ValueError):
            return 0
        return round_no if round_no > 0 else 0

    @staticmethod
    def _reused_from_round(verdict: Mapping[str, Any]) -> Optional[int]:
        """一条裁决是从**第几轮**复用来的（``None`` = 本轮真跑）。

        缺这个字段就是本轮真跑 —— 复用是例外，而例外必须说得出凭什么；
        答不上来就当没有例外。

        :param verdict: 执行器的一条裁决。
        :return: 来源轮次（``None`` = 本轮真跑）。
        """
        raw = verdict.get(REUSED_FROM_ROUND_FIELD)
        if raw is None or isinstance(raw, bool):
            return None
        try:
            round_no = int(raw)
        except (TypeError, ValueError):
            return None
        return round_no if round_no > 0 else None

    def _build_execution_results_from_executor(
        self, plan_data: dict, executor: "VerificationExecutor"
    ) -> dict:
        """Project executor verdicts back to the legacy ``execution_results`` shape.

        The legacy shape consumed by :meth:`generate_verification_report` is::

            {
              "verification_points": [...],   # LLM-schema VP list
              "execution_results": [
                {"id": ..., "status": ..., "actual_result": ..., "evidence": ...},
                ...
              ],
              "executed_at": "...",
            }

        The executor's verdicts are::

            [
              {"vp_id": ..., "status": "PASSED|FAILED|SKIPPED",
               "reasons": [...], "evidence": {...}, ...},
              ...
            ]

        Mapping: ``vp_id`` → ``id``, ``reasons`` (list[str]) →
        ``actual_result`` (newline-joined string), ``evidence``
        (dict) → ``evidence`` (stringified for the legacy Phase 3
        judgment prompt which does string slicing).

        2026-09-07: prefer a verdict-level ``actual_result``
        field over a reasons-join when present, so BLOCKED
        (binary-stale) verdicts keep their original detail
        (``binary stale (rust): ... rebuild: cargo build``)
        instead of collapsing into ``"\n".join(reasons)`` which loses
        the rebuild command. See
        ``_build_binary_freshness_blocked_verdict``.
        """
        # 2026-10-14：交给 Phase 3 的 ``verification_points`` 只包含本轮
        # **真的会跑**的 VP —— 计划自己标记了 ``obsolete`` / ``superseded_by``
        # 的那些被排除在外（``verification_executor._plan_retired_vps`` 是
        # 同一个判据）。
        #
        # 为什么必须在信封这一层也摘掉，而不只是让
        # ``executor.collect_verdicts()`` 不返回它们的裁决：Phase 3 的判定
        # 提示词（``_build_judgment_prompt``）会把 ``verification_points``
        # 原样列成「## 验证计划」。一个只有计划条目、没有任何执行结果的
        # 作废 VP 对判定 LLM 来说是一张空白支票——它会替它编一个状态出来
        # （同一个计划的第 4 轮里，判定 LLM 给被门禁延后的 VP-028 编了
        # "记为 FAILED" 的散文，框架随后才把它强制还原成 DEFERRED）。
        #
        # 计划文件本身保留作废标记（打标记、不删除），审计痕迹不受影响。
        retired = executor._plan_retired_vps()
        verification_points = [
            vp for vp in plan_data.get("verification_points", []) or []
            if not (isinstance(vp, dict) and str(vp.get("id")) in retired)
        ]

        executor_verdicts = executor.collect_verdicts()

        # 2026-11-05（arch 决策点 5）：账本只留**本轮**的结论。
        #
        # 执行器的 ``collect_verdicts()`` 交出的是「每个验证点最新的一条
        # 裁决」，而那份表是**跨轮**的：从状态库水合回来的上一轮结论与本轮
        # 真跑出来的长得一模一样（都没有「我来自哪一轮」）。于是账本里混着
        # 历史轮的结论，报告分不清「这一轮跑过」与「上一轮跑过」。
        #
        # 轮次已知就按轮次筛（同一个验证点多轮记录 → 只取本轮那条）；轮次
        # 未知（执行器没绑定轮次、状态库也没记）→ **不清空**：不知道轮次
        # 不等于没有结论，把一份能用的账本清空比多留一条历史结论贵得多。
        current_round = self._executor_round_no(executor)
        if current_round > 0:
            executor_verdicts = [
                verdict
                for verdict in executor_verdicts
                if VerificationExecutor._verdict_round_of(verdict) == current_round
            ]

        # 2026-11-09（判定/记账层）：判据从「执行器的**跨轮**裁决表」改成
        # 「**本轮有没有裁决**」。
        #
        # 全集 = 计划自己的 Phase 2 列表（``is_final_gate`` over
        # ``plan_data['verification_points']``，减去已退役的 —— 见上面
        # ``verification_points`` 的过滤）。一个关卡「本轮被问过」= 它本轮
        # 有一条**非 DEFERRED** 的裁决，且它的前置（Phase 1 + 更早的关卡）
        # 本轮都是终态成功 —— 这就是计划自己的相位契约。
        #
        # 为什么不能只看裁决表有没有它：那张表是**跨轮**的（每个验证点只留
        # 最新一条），上一轮残留的裁决会让一个本轮根本没被派发的关卡看起来
        # 「被问过」→ 它以 FAILED 的身份留在账本里 → 判定层照抄 → 报告层
        # 再判一次 FAILED。「没跑过的门禁」于是被当成「跑挂了的门禁」。
        deferred_gate_ids = _phase2_gates_never_asked(
            verification_points,
            {
                str(v.get("vp_id")): str(v.get("status"))
                for v in executor_verdicts
            },
            not_dispatched=_not_dispatched_vp_ids(executor, plan_data),
            # 轮次已知 ⇒ 账本已经是**本轮**的：一条非 DEFERRED 的本轮裁决
            # 就是「它被问过」的证据（它真跑过、真红了）。
            # 轮次未知（账本是跨轮的）⇒ 这条证据只对**真失败**成立（见下）。
            asked_this_round=(
                {
                    str(v.get("vp_id")) for v in executor_verdicts
                    if str(v.get("status")) != "DEFERRED"
                }
                if current_round > 0 else {
                    # 轮次未知（账本是**跨轮**的）：判据故意**不对称**——
                    #
                    # * FAILED 仍然算「被问过」：真失败绝不进延后（把它洗成
                    #   延后，修复环就永远不收敛 —— 真失败没人修）。
                    # * PASSED **不算**：跨轮的那条 PASSED 可能是上一轮的，
                    #   拿它证明「本轮被问过」等于让上一轮的成功替这一轮
                    #   说话 —— 那正是本层要治的病。
                    str(v.get("vp_id")) for v in executor_verdicts
                    if str(v.get("status")) == "FAILED"
                }
            ),
        )
        # 账本里已经标成 DEFERRED 的关卡保留执行器写的那条理由（更具体：
        # 它知道是哪一条前置挡住了）；只有「残留的旧裁决」要换成 DEFERRED。
        already_deferred = {
            str(v.get("vp_id")) for v in executor_verdicts
            if str(v.get("status")) == "DEFERRED"
        }

        # 2026-10-25 (repair-r1-31): the plan's own VPs are the
        # fallback for a VP that never dispatched — the address it was
        # *going to* use is still worth recording.
        plan_vps_by_id = {
            str(vp.get("id")): vp for vp in verification_points
            if isinstance(vp, dict)
        }

        results: List[Dict[str, Any]] = []
        for v in executor_verdicts:
            vp_id = v.get("vp_id", "unknown")
            # 2026-11-09：本轮没被问过的关卡，上一轮残留的裁决**不算数**
            # —— 它的身份是 DEFERRED，不是上一轮那条结论。账本里已经标成
            # DEFERRED 的保留执行器写的那条（更具体）。
            if (
                str(vp_id) in deferred_gate_ids
                and str(vp_id) not in already_deferred
            ):
                continue
            status = v.get("status", "FAILED")
            # Preserve explicit actual_result if the verdict carries one;
            # otherwise fall back to the legacy reasons-join behavior.
            actual_result = v.get("actual_result")
            if actual_result is None or actual_result == "":
                reasons = v.get("reasons", []) or []
                if isinstance(reasons, list):
                    actual_result = "\n".join(str(r) for r in reasons)
                else:
                    actual_result = str(reasons)
            evidence = v.get("evidence", "")
            if not isinstance(evidence, str):
                evidence = json.dumps(evidence, ensure_ascii=False)
            # 2026-10-25 (repair-r1-31): every VP's recorded evidence
            # carries **where it was sent** — the URL, the port it
            # names, the port the round's ``ensure`` bound, the pid and
            # boot id behind that binding, the attempt count, the
            # classification code, the errno, and the round's request
            # id.  The production round's evidence said only
            # ``Errno 61``, which cannot tell a product defect from a
            # broken environment.
            evidence = self._enrich_evidence_with_address(
                str(vp_id), evidence, plan_vps_by_id.get(str(vp_id)),
            )
            result = {
                "id": vp_id,
                "status": status,
                "actual_result": actual_result,
                "evidence": evidence,
                # 2026-11-05（arch 决策点 5）：这条结论是**本轮真跑**还是
                # **复用**来的。复用是例外，例外必须说得出凭什么 ——
                # 凭什么就是这一条（来源轮次）。没有它，报告里「本轮真跑」
                # 与「复用上一轮的结论」长得一模一样。
                #
                # 缺标记 = 本轮真跑（``None``）：本轮真跑出来的结论**没有**
                # 来源轮次，报告不该替它猜一个。
                REUSED_FROM_ROUND_FIELD: self._reused_from_round(v),
            }
            # 2026-10-24（api_test 的分类不能在这里丢掉）：裁决里带的
            # failure_class / failure_class_source 是四分类判定的结果 ——
            # "环境不可达"（infra）与"交付物坏了"（deliverable_defect）
            # 在同因阈值上的待遇完全相反。不带过去的话，历史里每一条失败
            # 都记成 deliverable_defect，也就是那条会计数、会生成修复任务
            # 的类（见 verification/orchestrator.py 的 _extract_failure_records）。
            #
            # 2026-10-26 (merge): 本分支的地址富化与 main 的分类**都要** ——
            # 地址回答"发到哪儿了"，分类回答"这是谁的错"，两个都是裁决
            # 的一部分，少一个都会把一半的证据丢掉。
            for key in ("failure_class", "failure_class_source"):
                value = v.get(key)
                if value:
                    result[key] = str(value)
            # 2026-11-02: the set of cases that failed, machine-written
            # by the gate.  It travels with the entry so the report
            # entry, the event log and the artifact name the SAME
            # failure — and so the failure fingerprint can be the
            # identity of that set instead of the hash of a run summary.
            failed_cases = v.get("failed_assertions")
            if isinstance(failed_cases, (list, tuple)) and failed_cases:
                result["failed_assertions"] = [
                    str(item) for item in failed_cases if str(item).strip()
                ]
            results.append(result)

        # 2026-11-06（VP-016 根因）：计划里有、本轮**没有裁决**的 Phase 2
        # 关卡，必须以 ``DEFERRED`` 的身份留在账本里 —— 不是从账本里消失。
        #
        # 修复前它整个消失：执行器侧的延后记账是跨轮的（第二轮起不写本轮
        # 裁决），轮次作用域过滤又把上一轮那条没有轮次戳的 DEFERRED 一并
        # 筛掉，于是账本里查无此关卡。判定层（Phase 3 LLM）看到的是
        # 「计划里有 VP-016、没有执行结果」——一张空白支票——它只能替它编
        # 一个状态（「未执行即未通过」→ FAILED / type=missing / high），
        # 报告层现成的 DEFERRED 还原因为输入是空集而**空转**。
        #
        # 「没跑过」不是「跑挂了」：被门禁延后的关卡本轮**根本没被问过**，
        # 它的正确身份是 DEFERRED（本轮延后，下轮重跑）。这一层同时让
        # ``deferred_ids`` 不再是空集，报告层现成的还原逻辑（见
        # :meth:`generate_verification_report`）就能生效。
        #
        # 2026-11-09：判据换成「本轮有没有裁决」（见上面
        # ``deferred_gate_ids`` 的推导），这一层只负责把**判定**落到账本里。
        for vp in verification_points:
            if not isinstance(vp, dict) or not _is_final_gate(vp):
                continue
            vp_id = str(vp.get("id") or "")
            if not vp_id or vp_id not in deferred_gate_ids:
                continue
            if vp_id in already_deferred:
                # 账本里已经是 DEFERRED（执行器写的那条更具体）—— 不重复。
                continue
            results.append({
                "id": vp_id,
                "status": "DEFERRED",
                "actual_result": (
                    "本轮没被问过：Phase 2 全量关卡本轮延后（"
                    f"{deferred_gate_ids[vp_id]}），它没有被派发"
                ),
                "evidence": json.dumps(
                    {
                        "gate": "verification_phase_2",
                        "deferred": True,
                        "reason": deferred_gate_ids[vp_id],
                    },
                    ensure_ascii=False,
                ),
            })

        # 2026-10-25 (repair-r1-26): the environment verdict is a round
        # verdict.  If the round could not reach the service, none of
        # its results describes the product — they are all recorded
        # BLOCKED, and the round says so in its log.
        #
        # ``getattr`` for the same reason as elsewhere in this module:
        # an orchestrator built without ``__init__`` has judged no
        # environment, and "not blocked" is the fact that says so.
        if getattr(self, "_environment_blocked", False):
            self._write_environment_blocked_event()
            results = self._mark_results_environment_blocked(results)

        # Stable, plan-order output: re-sort by the plan's original
        # index so downstream consumers (the report, the bridge UI)
        # see a predictable sequence.
        original_index = {
            vp.get("id", ""): index
            for index, vp in enumerate(verification_points)
        }
        results.sort(
            key=lambda r: original_index.get(
                r.get("id", ""), len(original_index)
            )
        )

        execution_results = {
            "verification_points": verification_points,
            "execution_results": results,
            "executed_at": datetime.now().isoformat(),
            # 2026-11-09：本轮没被问过的 Phase 2 关卡 id —— 报告层的
            # 还原判据与投影层共用同一份答案，不必从账本的残余里反推。
            "deferred_vp_ids": sorted(deferred_gate_ids),
        }

        # Persist to SQLite (``plan_verification.execution_results``)
        # so Phase 3 can reload from there. The legacy on-disk cache at
        # ``plans/{id}/verification_execution_results.json`` is no
        # longer written — see task #3.5.
        if self.verif_repo is not None:
            try:
                self.verif_repo.save_execution_results(self.plan_dir.name, execution_results)
            except Exception:  # noqa: BLE001
                pass

        return execution_results

    def _build_failure_execution_results(
        self, plan_data: dict, exc: Exception
    ) -> dict:
        """Build a minimal FAILED execution_results envelope on Phase 2 crash.

        The orchestrator needs a report dict with ``overall_status``
        even when Phase 2 raises — this builds the same shape as
        the success path so :meth:`generate_verification_report` can
        still produce a minimal FAILED report. Without this, an
        executor crash would propagate out of
        :meth:`run_full_verification` and leave the orchestrator
        state machine with no report to inspect.
        """
        verification_points = plan_data.get("verification_points", [])
        results = [
            {
                "id": vp.get("id", "unknown"),
                "status": "FAILED",
                "actual_result": (
                    f"executor.run() raised "
                    f"{type(exc).__name__}: {exc}"
                ),
                "reasons": [
                    f"executor.run() raised {type(exc).__name__}: {exc}"
                ],
                # 2026-10-25 (repair-r1-31): a crashed round's evidence
                # carries the address too — "the round crashed" is not
                # an answer to "which port was it talking to".
                "evidence": self._enrich_evidence_with_address(
                    str(vp.get("id", "unknown")),
                    {
                        "exception_type": type(exc).__name__,
                        "exception_message": str(exc),
                    },
                    vp,
                ),
            }
            for vp in verification_points
        ]
        # 2026-10-25 (repair-r1-26): a round whose environment was
        # broken is blocked, whatever the crash was.  A crash caused by
        # the environment must not be filed as a product failure — it is
        # the same event the blocked verdict describes.
        if self._environment_blocked:
            self._write_environment_blocked_event()
            results = self._mark_results_environment_blocked(results)
        execution_results = {
            "verification_points": verification_points,
            "execution_results": results,
            "executed_at": datetime.now().isoformat(),
        }

        # Persist to SQLite (``plan_verification.execution_results``)
        # so Phase 3 can reload from there. The legacy on-disk cache at
        # ``plans/{id}/verification_execution_results.json`` is no
        # longer written — see task #3.5.
        if self.verif_repo is not None:
            try:
                self.verif_repo.save_execution_results(self.plan_dir.name, execution_results)
            except Exception:  # noqa: BLE001
                pass

        return execution_results

    def _clear_verification_state_files(self) -> None:
        """Delete the executor's on-disk state so the next cycle starts fresh.

        Without this, a stale ``verification-executor sidecar`` left
        over from an earlier run causes the executor to skip VPs whose
        verdicts were already cached — even when ``verification_plan.json``
        has been edited since. Deleting both the verdict map and the
        progress view forces the next ``VerificationExecutor`` to seed
        ``pending_vps`` from the *current* plan.

        Best-effort: missing files are silently ignored; permission
        errors are logged via ``logging`` but do not raise, since this
        runs at the start of every verification cycle.
        """
        from verification_executor import DEFAULT_STATE_FILENAME, PROGRESS_STATE_FILENAME
        for filename in (DEFAULT_STATE_FILENAME, PROGRESS_STATE_FILENAME):
            path = self.plan_dir / filename
            try:
                path.unlink()
                logging.getLogger(__name__).debug(
                    "Cleared stale verification state file: %s", path
                )
            except FileNotFoundError:
                pass
            except OSError as exc:
                logging.getLogger(__name__).warning(
                    "Failed to clear %s on verification start: %s",
                    path, exc,
                )

    def _load_execution_results(self) -> Optional[Dict[str, Any]]:
        """Read the Phase 1 execution envelope (verification_points +
        execution_results + executed_at) from SQLite.

        Returns ``None`` when SQLite is unavailable or no row exists for
        ``self.plan_id`` (e.g. fresh install before the first verification
        round). Callers should fall back to the legacy on-disk cache
        (or raise if neither source has the data).
        """
        if self.verif_repo is None:
            return None
        try:
            row = self.verif_repo.current(self.plan_dir.name)
        except Exception:  # noqa: BLE001
            return None
        if row is None:
            return None
        envelope = row.get("execution_results")
        return envelope if isinstance(envelope, dict) else None


# 2026-11-06（本轮起点）：把"这一轮结束了"接在轮次方法上。
#
# **为什么在类定义之后包，而不是用 ``@`` 语法写在 def 上面。** 仓库里有好几
# 处测试**直接读这个方法的源码**来钉住"顺序承重"的事实：``inspect.getsource``
# + ``ast.parse``，以及 AST 层面的调用点检查（比如"重建协调器的清理必须在预检
# 之前"、"轮次收尾必须先隔离再重跑"、"预检必须在第一次 ``asyncio.run`` 之前"）。
#
# 用 ``@`` 语法时，``inspect.getsource`` 返回的源码会**从装饰器那一行开始**
# （``co_firstlineno`` 指向装饰器），那些检查于是要么解析失败，要么改成检查
# 一个空壳。在类定义之后包，``__wrapped__`` 指回原函数，而原函数的
# ``co_firstlineno`` 仍然指向 ``def`` 那一行 —— 读到的源码与这次改动之前
# **逐字一致**，检查的对象没有变。
#
# ``functools.wraps`` 保留 ``__wrapped__``、``__name__``、``__doc__``、
# ``__qualname__``：``inspect.getsource`` 会顺着 ``__wrapped__`` 回到真身。
Orchestrator.run_full_verification = _closes_round_start_marker(
    Orchestrator.run_full_verification,
)


# ---------------------------------------------------------------------------
# Per-VP Timeout Wrapper
# ---------------------------------------------------------------------------

#: Module-level logger for per-VP timeout events (soft_warn,
#: completion). Imported lazily inside the wrapper so the module
#: remains importable in environments where ``logging`` is not yet
#: configured (e.g. some test harnesses that patch the root
#: logger).
_VP_TIMEOUT_LOGGER: "logging.Logger" = logging.getLogger("verification.vp")


async def _execute_single_vp_with_timeout(
    vp: dict,
    config: Optional[dict] = None,
) -> dict:
    """Run a single verification point under a per-method timeout.

    The wrapper is the per-VP boundary that applies yaml-driven
    per-method timeouts to a single verification point. It is
    deliberately small and dependency-free (no LLM, no persistence,
    no :class:`VerificationAgent` instance) so it can be
    unit-tested in isolation and reused from any per-VP call site.

    Args:
        vp: Dict with at least ``id``, ``verification_method`` and
            ``execute_fn`` (a callable that returns either a value
            or a coroutine). Missing ``execute_fn`` short-circuits
            to a benign ``PASSED`` no-op so callers that build a
            "no-op" VP (e.g. ``manual_check``) still get a
            well-formed result.
        config: Optional dict shaped like::

            {
                "timeouts": {
                    "<verification_method>": <seconds>,
                    "default": <seconds>,
                },
                "soft_warn_seconds": <int>,
            }

            ``config`` may be ``None``, in which case the wrapper
            falls back to a hard-coded 1800s global default and no
            soft-warn.

    Returns:
        A dict with at least ``id`` and ``status``. On timeout,
        the result is::

            {
                "id": <vp_id>,
                "status": "FAILED",
                "failure_reason": "timeout (Xs)",
                "deviation": "timeout_exceeded",
            }

        On normal completion, the result is whatever ``execute_fn``
        returned (assumed to be a dict-like with ``status``).

    Boundary semantics (TDD-pinned):

    * **Timeout → ``status='FAILED'``, NEVER ``'SKIPPED'``.** The
      zero-tolerance-for-skipping contract is preserved so the
      repair-task generator can pick up hung VPs. A misclassified
      ``SKIPPED`` would silently drop a hung VP from the
      deviation list and let the next verification round run
      against the same hung code.
    * **soft_warn → WARNING log at the threshold; process keeps
      running.** The wrapper does NOT short-circuit at
      ``soft_warn_seconds``; it only emits a single WARNING record
      and continues waiting up to the full timeout. The flag is
      advisory so a long-running VP can be observed in real time
      without aborting the work prematurely.
    * **sync ``execute_fn`` → wrapped in
      :func:`asyncio.to_thread`** so the event loop is not
      blocked by a blocking call.
    * **async ``execute_fn`` → awaited directly** (the result of
      calling an async function is a coroutine).
    * **Unknown / missing ``verification_method`` → falls through
      to the ``"default"`` key, then to a hard-coded 1800s.**
      Mirrors :meth:`verification_config.TimeoutPolicy.resolve`'s
      graceful-degradation contract.
    """
    if not isinstance(vp, dict):
        vp = {}
    if not isinstance(config, dict):
        config = {}

    vp_id = str(vp.get("id", "unknown"))
    method_raw = vp.get("verification_method", "")
    method = str(method_raw).strip() if method_raw is not None else ""
    if not method:
        method = "manual_check"

    timeouts_cfg = config.get("timeouts", {})
    if not isinstance(timeouts_cfg, dict):
        timeouts_cfg = {}

    try:
        soft_warn = int(config.get("soft_warn_seconds", 0) or 0)
    except (TypeError, ValueError):
        soft_warn = 0
    if soft_warn < 0:
        soft_warn = 0

    # Resolve timeout: method-specific key > "default" key > 1800s
    if method in timeouts_cfg:
        try:
            timeout = int(timeouts_cfg[method])
        except (TypeError, ValueError):
            timeout = 1800
    elif "default" in timeouts_cfg:
        try:
            timeout = int(timeouts_cfg["default"])
        except (TypeError, ValueError):
            timeout = 1800
    else:
        timeout = 1800
    if timeout <= 0:
        timeout = 1800

    execute_fn = vp.get("execute_fn")

    # No execute_fn → benign PASSED no-op
    if execute_fn is None:
        return {
            "id": vp_id,
            "status": "PASSED",
            "actual_result": "No execute_fn provided; treating as benign PASSED no-op",
            "reasons": ["No execute_fn provided; treating as benign PASSED no-op"],
            "failure_reason": None,
            "deviation": None,
        }

    async def _runner() -> Any:
        """Invoke ``execute_fn`` and await its result if it's a coroutine.

        Sync callables are dispatched to the default thread pool via
        :func:`asyncio.to_thread` so a blocking ``time.sleep(200)``
        does not stall the event loop. Async callables (the result
        of calling an ``async def`` function) are awaited directly
       — there is no thread-pool hop in that case.
        """
        result = execute_fn()
        if asyncio.iscoroutine(result):
            return await result
        return await asyncio.to_thread(result)

    # soft_warn: schedule a parallel coroutine that emits a single
    # WARNING log at the threshold and returns. It is cancelled
    # when the main task finishes before the threshold (success
    # or timeout) so the soft_warn task does not outlive the VP.
    soft_warn_task: Optional[asyncio.Task] = None
    if soft_warn and soft_warn > 0:

        async def _soft_warn_timer() -> None:
            try:
                await asyncio.sleep(soft_warn)
                _VP_TIMEOUT_LOGGER.warning(
                    "VP %s (%s) exceeded soft_warn threshold (%ss); "
                    "still waiting up to %ss timeout",
                    vp_id,
                    method,
                    soft_warn,
                    timeout,
                )
            except asyncio.CancelledError:
                # Cancellation is the normal exit path when the
                # main runner finishes before the threshold; swallow
                # it so the task does not log a noisy traceback.
                pass

        soft_warn_task = asyncio.create_task(_soft_warn_timer())

    async def _cancel_soft_warn() -> None:
        if soft_warn_task is None:
            return
        if not soft_warn_task.done():
            soft_warn_task.cancel()
        try:
            await soft_warn_task
        except (asyncio.CancelledError, Exception):
            # CancelledError is the normal exit; any other
            # exception inside the timer is already logged and
            # must not propagate up to the caller.
            pass

    try:
        result = await asyncio.wait_for(_runner(), timeout=timeout)
        await _cancel_soft_warn()
        return result
    except asyncio.TimeoutError:
        await _cancel_soft_warn()
        timeout_reason = f"timeout ({timeout}s)"
        return {
            "id": vp_id,
            "status": "FAILED",
            "actual_result": timeout_reason,
            "reasons": [timeout_reason],
            "failure_reason": timeout_reason,
            "deviation": "timeout_exceeded",
        }


# ---------------------------------------------------------------------------
# UI Validation — Three-Gate Fast-Fail Wrapper
# ---------------------------------------------------------------------------

#: Module-level logger for UI validation gate events (navigate
#: retry, screenshot soft-fail, selector hard-fail). Separate from
#: the per-VP ``verification.vp`` logger so gate-specific issues
#: can be filtered independently of general VP timeout noise.
_UI_VALIDATION_LOGGER: "logging.Logger" = logging.getLogger("verification.ui")


#: Default per-stage timeouts (seconds) used when the YAML config
#: omits the relevant ``puppeteer.*`` key. Values mirror the
#: production spec (navigate 15s, screenshot 10s, selector 8s) and
#: are intentionally short so a single hung VP is bounded at
#: roughly 30s worst case (15s navigate + 10s screenshot + 8s
#: selector) instead of the legacy 300s full-window budget.
_UI_DEFAULT_NAVIGATE_TIMEOUT = 15
_UI_DEFAULT_SCREENSHOT_TIMEOUT = 10
_UI_DEFAULT_SELECTOR_TIMEOUT = 8
_UI_DEFAULT_NAVIGATE_RETRY_MAX = 1


def _resolve_puppeteer_config(config: Optional[dict]) -> dict:
    """Normalise the ``config['puppeteer']`` block with safe defaults.

    Returns a dict with four integer keys
    (``navigate_timeout``, ``screenshot_timeout``,
    ``selector_timeout``, ``navigate_retry_max``). Bad / missing
    values fall back to the module-level defaults so the wrapper
    never crashes the verification round on a malformed YAML
    override.
    """
    if not isinstance(config, dict):
        config = {}
    pup = config.get("puppeteer", {})
    if not isinstance(pup, dict):
        pup = {}

    def _as_float(value, default):
        try:
            out = float(value)
        except (TypeError, ValueError):
            return default
        return out

    def _as_int(value, default):
        try:
            out = int(value)
        except (TypeError, ValueError):
            return default
        return out

    # Timeouts must be ``float`` so sub-second values from the
    # config (e.g. ``0.2s`` in tests, or ``1.5s`` in production)
    # survive the round-trip. ``asyncio.wait_for`` accepts floats
    # natively, so the downstream call site needs no change.
    navigate_timeout = _as_float(
        pup.get("navigate_timeout"), float(_UI_DEFAULT_NAVIGATE_TIMEOUT)
    )
    screenshot_timeout = _as_float(
        pup.get("screenshot_timeout"), float(_UI_DEFAULT_SCREENSHOT_TIMEOUT)
    )
    selector_timeout = _as_float(
        pup.get("selector_timeout"), float(_UI_DEFAULT_SELECTOR_TIMEOUT)
    )
    navigate_retry_max = _as_int(
        pup.get("navigate_retry_max"), _UI_DEFAULT_NAVIGATE_RETRY_MAX
    )

    # Force sane bounds: a zero / negative timeout is meaningless for
    # ``asyncio.wait_for`` (it fires immediately) and would mask the
    # real failure mode, so we reset to the default. Retry is bounded
    # at zero — negative retries are not meaningful.
    if navigate_timeout <= 0:
        navigate_timeout = _UI_DEFAULT_NAVIGATE_TIMEOUT
    if screenshot_timeout <= 0:
        screenshot_timeout = _UI_DEFAULT_SCREENSHOT_TIMEOUT
    if selector_timeout <= 0:
        selector_timeout = _UI_DEFAULT_SELECTOR_TIMEOUT
    if navigate_retry_max < 0:
        navigate_retry_max = 0

    return {
        "navigate_timeout": navigate_timeout,
        "screenshot_timeout": screenshot_timeout,
        "selector_timeout": selector_timeout,
        "navigate_retry_max": navigate_retry_max,
    }


async def _run_ui_validation_with_fastfail(
    vp: dict,
    config: Optional[dict] = None,
    mcp: Optional[Any] = None,
) -> dict:
    """Run a single UI validation VP through three hard/soft timeout gates.

    The wrapper compresses the legacy 300s single-VP budget down to
    roughly 30s worst case by applying three explicit per-stage
    timeouts around the puppeteer MCP calls:

    1. **Gate 1 (navigate) — hard-fail, retried.** The puppeteer
       ``navigate`` call is wrapped in
       :func:`asyncio.wait_for` with
       ``puppeteer.navigate_timeout`` (default 15s). On timeout the
       call is retried up to ``puppeteer.navigate_retry_max`` times
       (default 1, i.e. one initial + one retry). If every attempt
       fails the wrapper returns ``FAILED`` with
       ``stage_failed='navigate'`` and a failure reason that names
       the resolved timeout — it does NOT enter the screenshot or
       selector stages.

    2. **Gate 2 (screenshot) — soft-fail.** The puppeteer
       ``screenshot`` call is wrapped with
       ``puppeteer.screenshot_timeout`` (default 10s). On
       timeout or any exception the wrapper logs a WARNING and
       continues to the selector stage, marking the result with
       ``screenshot_unavailable=True`` so downstream consumers
       (e.g. the report renderer) know the screenshot was skipped.

    3. **Gate 3 (selectors) — hard-fail on first miss.** Each
       selector in ``vp['selectors']`` is awaited via
       :func:`asyncio.wait_for` with
       ``puppeteer.selector_timeout`` (default 8s). On the first
       timeout the wrapper returns ``FAILED`` with
       ``stage_failed='selector'`` and a deviation string of the
       form ``selector_not_found:<selector>`` so the repair-task
       generator can attribute the failure to a specific UI
       element.

    The function is intentionally dependency-injectable: the
    ``mcp`` parameter accepts any object exposing the three async
    methods ``navigate(url)``, ``screenshot()`` and
    ``wait_for_selector(selector)``. Production callers wire a
    real MCP client; unit tests wire a stub (see
    ``tests/test_verification.py::_MCPStub``).

    Args:
        vp: Dict with at least ``id``. ``url`` and ``selectors``
            are read; missing ``url`` is treated as an empty
            string (the navigate call still happens and may
            fail), missing or non-list ``selectors`` is treated
            as empty (the gate is a no-op).
        config: Optional dict shaped like::

            {
                "puppeteer": {
                    "navigate_timeout": <int seconds>,
                    "screenshot_timeout": <int seconds>,
                    "selector_timeout": <int seconds>,
                    "navigate_retry_max": <int retries>,
                }
            }

            Missing / malformed keys fall back to the
            module-level defaults.
        mcp: Optional object exposing async ``navigate``,
            ``screenshot`` and ``wait_for_selector`` methods. If
            ``None``, the wrapper returns a FAILED result with
            ``stage_failed='navigate'`` and a clear
            ``failure_reason`` rather than crashing the
            verification round.

    Returns:
        A dict with at least ``id`` and ``status``. On a
        navigate exhaustion::

            {
                "id": <vp_id>,
                "status": "FAILED",
                "stage_failed": "navigate",
                "failure_reason": "navigate timeout (15s) after 2 attempts",
            }

        On a selector miss::

            {
                "id": <vp_id>,
                "status": "FAILED",
                "stage_failed": "selector",
                "failure_reason": "selector '#main-button' timeout (8s)",
                "deviation": "selector_not_found:#main-button",
                "screenshot_unavailable": <bool>,
            }

        On full success::

            {
                "id": <vp_id>,
                "status": "PASSED",
                "screenshot_unavailable": <bool>,  # only if true
            }

    Boundary semantics (TDD-pinned):

    * **Gate 1 is a hard-fail.** A hung navigate MUST yield
      ``status='FAILED'`` with ``stage_failed='navigate'``. The
      retry is bounded — a misconfigured
      ``navigate_retry_max=999`` cannot deadlock the round.
    * **Gate 2 is a soft-fail.** A timeout / exception at the
      screenshot stage MUST NOT terminate the VP. The wrapper
      records ``screenshot_unavailable=True`` and proceeds to
      Gate 3.
    * **Gate 3 is a hard-fail on the first miss.** The wrapper
      stops iterating selectors at the first timeout / exception
     — it does NOT collect "passed N out of M" partial
      results, because a missing selector is a contract
      violation that the repair-task generator needs to act on
      as a unit.
    * **The wrapper is single-VP-scoped.** It does NOT call
      ``puppeteer`` tools outside the three stages above (no
      page.evaluate, no cookies reset, no extra navigations),
      so the 15s/10s/8s timeouts compose to a worst-case
      budget of roughly 33s + retry overhead, not the legacy
      300s full-window timeout.
    """
    if not isinstance(vp, dict):
        vp = {}
    if not isinstance(config, dict):
        config = {}

    vp_id = str(vp.get("id", "unknown"))
    url = vp.get("url", "")
    if url is None:
        url = ""
    url = str(url)

    raw_selectors = vp.get("selectors", [])
    if isinstance(raw_selectors, list):
        selectors = [str(s) for s in raw_selectors if s is not None]
    elif raw_selectors is None:
        selectors = []
    else:
        # Non-list, non-None value: best-effort coerce so the gate
        # still has something to iterate (a single-selector string
        # is a common typo). Anything else is treated as empty.
        selectors = [str(raw_selectors)]

    pup = _resolve_puppeteer_config(config)
    navigate_timeout = pup["navigate_timeout"]
    screenshot_timeout = pup["screenshot_timeout"]
    selector_timeout = pup["selector_timeout"]
    navigate_retry_max = pup["navigate_retry_max"]

    if mcp is None:
        # No MCP client wired in. We do NOT raise — the verification
        # round must stay alive so the other VPs can still report.
        # The repair-task generator reads stage_failed='navigate' and
        # can produce a "wire the MCP client" follow-up task.
        _UI_VALIDATION_LOGGER.warning(
            "VP %s skipped: no mcp client provided", vp_id
        )
        return {
            "id": vp_id,
            "status": "FAILED",
            "stage_failed": "navigate",
            "failure_reason": "no mcp client provided",
        }

    # ---- Gate 1: navigate (hard-fail, retried) ----
    total_attempts = 1 + navigate_retry_max
    navigate_ok = False
    last_was_timeout = False
    last_exception: Optional[BaseException] = None
    for attempt in range(1, total_attempts + 1):
        try:
            await asyncio.wait_for(
                mcp.navigate(url), timeout=navigate_timeout
            )
            navigate_ok = True
            break
        except asyncio.TimeoutError:
            last_was_timeout = True
            last_exception = asyncio.TimeoutError(
                f"navigate timeout ({navigate_timeout}s)"
            )
            _UI_VALIDATION_LOGGER.warning(
                "VP %s navigate attempt %d/%d timed out after %ss",
                vp_id,
                attempt,
                total_attempts,
                navigate_timeout,
            )
        except Exception as exc:  # noqa: BLE001 — surface, don't crash
            last_was_timeout = False
            last_exception = exc
            _UI_VALIDATION_LOGGER.warning(
                "VP %s navigate attempt %d/%d raised %s: %s",
                vp_id,
                attempt,
                total_attempts,
                type(exc).__name__,
                exc,
            )

    if not navigate_ok:
        if last_was_timeout:
            reason = (
                f"navigate timeout ({navigate_timeout}s) "
                f"after {total_attempts} attempts"
            )
        elif last_exception is not None:
            reason = (
                f"navigate error after {total_attempts} attempts: "
                f"{type(last_exception).__name__}: {last_exception}"
            )
        else:
            reason = (
                f"navigate failed after {total_attempts} attempts"
            )
        return {
            "id": vp_id,
            "status": "FAILED",
            "stage_failed": "navigate",
            "failure_reason": reason,
        }

    # ---- Gate 2: screenshot (soft-fail) ----
    screenshot_unavailable = False
    try:
        await asyncio.wait_for(
            mcp.screenshot(), timeout=screenshot_timeout
        )
    except asyncio.TimeoutError:
        screenshot_unavailable = True
        _UI_VALIDATION_LOGGER.warning(
            "VP %s screenshot timed out after %ss; continuing",
            vp_id,
            screenshot_timeout,
        )
    except Exception as exc:  # noqa: BLE001 — surface, don't crash
        screenshot_unavailable = True
        _UI_VALIDATION_LOGGER.warning(
            "VP %s screenshot failed (%s: %s); continuing",
            vp_id,
            type(exc).__name__,
            exc,
        )

    # ---- Gate 3: selectors (hard-fail on first miss) ----
    for selector in selectors:
        try:
            await asyncio.wait_for(
                mcp.wait_for_selector(selector),
                timeout=selector_timeout,
            )
        except asyncio.TimeoutError:
            return {
                "id": vp_id,
                "status": "FAILED",
                "stage_failed": "selector",
                "failure_reason": (
                    f"selector {selector!r} timeout ({selector_timeout}s)"
                ),
                "deviation": f"selector_not_found:{selector}",
                "screenshot_unavailable": screenshot_unavailable,
            }
        except Exception as exc:  # noqa: BLE001 — surface, don't crash
            return {
                "id": vp_id,
                "status": "FAILED",
                "stage_failed": "selector",
                "failure_reason": (
                    f"selector {selector!r} error: "
                    f"{type(exc).__name__}: {exc}"
                ),
                "deviation": f"selector_error:{selector}",
                "screenshot_unavailable": screenshot_unavailable,
            }

    # All gates passed.
    result: dict = {
        "id": vp_id,
        "status": "PASSED",
    }
    if screenshot_unavailable:
        result["screenshot_unavailable"] = True
    return result


# ---------------------------------------------------------------------------
# Convenience Functions
# ---------------------------------------------------------------------------

def verify_plan(plan_id: str, project_dir: str,
                plan_base_dir: Optional[str] = None) -> dict:
    """
    Convenience function to verify a plan.

    Args:
        plan_id: Plan identifier
        project_dir: Project directory to verify
        plan_base_dir: Base directory for plans (defaults to ../plans)

    Returns:
        Verification report dict
    """
    if plan_base_dir is None:
        # 2026-09-13: ``PDT_PLANS_DIR``-aware (see
        # ``config_paths.resolve_plans_dir``) so a test that verifies a
        # fixture plan_id does not create directories in the operator's
        # live plans tree.
        plan_base_dir = resolve_plans_dir()
    else:
        plan_base_dir = Path(plan_base_dir)

    plan_dir = plan_base_dir / plan_id
    agent = VerificationAgent(plan_dir, Path(project_dir))
    return agent.run_full_verification()


# ---------------------------------------------------------------------------
# Dry-run backend (FakeVerifierBackend) and _select_backend() factory
# ---------------------------------------------------------------------------

#: Environment variable that flips the verification agent into dry-run
#: mode. When set to ``"dry_run"``, :func:`_select_backend` returns a
#: :class:`FakeVerifierBackend` that replaces the expensive per-method
#: executors with a pure-asyncio ``asyncio.sleep``. The rest of the
#: pipeline (orchestrator, real events, real group partition, real
#: split decision) is unchanged, so end-to-end exercises of the
#: verification loop are possible without LLM, puppeteer, or
#: filesystem costs.
VERIFICATION_PROFILE_ENV: str = "VERIFICATION_PROFILE"
VERIFICATION_PROFILE_DRY_RUN: str = "dry_run"


class FakeVerifierBackend:
    """In-process dry-run replacement for the per-method executors.

    Replaces :meth:`VerificationAgent._execute_automated_test_async`,
    :meth:`VerificationAgent._execute_code_review`,
    :meth:`VerificationAgent._execute_ui_validation`, and
    :meth:`VerificationAgent._execute_api_test` with a single
    ``asyncio.sleep(fake_sleep_seconds)`` so the full verification
    pipeline can be exercised without spinning up subprocesses.

    The class is deliberately a small, standalone unit — no
    filesystem, no LLM, no :class:`VerificationAgent` reference — so
    it can be unit-tested in isolation (see
    ``tests/test_verification_fake_backend.py``) and reused outside
    the agent if needed.

    Boundary semantics pinned by the TDD spec:

    * ``fake_sleep_seconds < timeout_seconds`` → returns
      ``{"status": "PASSED", ...}`` after sleeping.
    * ``fake_sleep_seconds >= timeout_seconds`` → raises
      :class:`asyncio.TimeoutError` (the same exception the real
      ``asyncio.wait_for`` path raises), so the agent's
      split-on-timeout branch is exercised.
    * ``should_fail=True`` short-circuits the sleep and returns
      ``{"status": "FAILED", ...}`` regardless of the timeout.
    """

    DEFAULT_FAKE_SLEEP_SECONDS: float = 1.0

    def __init__(
        self,
        fake_sleep_seconds: float = DEFAULT_FAKE_SLEEP_SECONDS,
        should_fail: bool = False,
    ):
        self.fake_sleep_seconds = float(fake_sleep_seconds)
        self.should_fail = bool(should_fail)

    async def execute(self, vp: dict, timeout_seconds: float) -> dict:
        """Run a fake per-method execution under a real ``asyncio.wait_for``.

        Two short-circuit rules are applied before sleeping so a test
        with ``fake_sleep_seconds > timeout_seconds`` does not have to
        wait the full timeout in real time:

        1. If ``fake_sleep_seconds >= timeout_seconds``, raise
           :class:`asyncio.TimeoutError` immediately. This matches
           what :func:`asyncio.wait_for` would do after the timeout
           fires, but without paying the wall-clock cost — critical
           for tests where ``fake_sleep`` is e.g. 1900 and
           ``timeout`` is 1800.
        2. If ``fake_sleep_seconds == 0`` (or negative), skip the
           sleep entirely and return PASSED — useful for unit tests
           that just want to assert the result shape, not measure
           real time.

        Otherwise, the sleep is wrapped in
        :func:`asyncio.wait_for` so the per-VP timeout boundary is
        observed at the same point as the real backend's. On
        timeout, :class:`asyncio.TimeoutError` propagates to the
        caller; on success, a result dict with ``status="PASSED"``
        (or ``"FAILED"`` when ``should_fail`` is set) is returned.
        """
        vp_id = str(vp.get("id", "unknown"))

        if self.should_fail:
            return {
                "id": vp_id,
                "status": "FAILED",
                "actual_result": (
                    f"dry-run backend forced FAILED (fake_sleep="
                    f"{self.fake_sleep_seconds}s, should_fail=True)"
                ),
                "evidence": "FakeVerifierBackend.should_fail=True",
            }

        # Short-circuit: if the fake sleep would obviously exceed the
        # timeout, raise TimeoutError immediately. This keeps tests
        # like ``fake_sleep=1900, timeout=1800`` from waiting 30
        # minutes in real time.
        if self.fake_sleep_seconds >= float(timeout_seconds):
            raise asyncio.TimeoutError(
                f"FakeVerifierBackend: fake_sleep_seconds="
                f"{self.fake_sleep_seconds} >= timeout_seconds="
                f"{timeout_seconds}"
            )

        if self.fake_sleep_seconds > 0:
            await asyncio.wait_for(
                asyncio.sleep(self.fake_sleep_seconds),
                timeout=timeout_seconds,
            )

        return {
            "id": vp_id,
            "status": "PASSED",
            "actual_result": (
                f"dry-run backend slept {self.fake_sleep_seconds}s "
                f"(timeout={timeout_seconds}s)"
            ),
            "evidence": "FakeVerifierBackend",
        }


def _select_backend(
    default_sleep_seconds: float = FakeVerifierBackend.DEFAULT_FAKE_SLEEP_SECONDS,
    default_should_fail: bool = False,
) -> "FakeVerifierBackend | None":
    """Return a backend instance based on the ``VERIFICATION_PROFILE`` env var.

    Returns :class:`FakeVerifierBackend` only when
    ``os.environ[VERIFICATION_PROFILE] == "dry_run"``; otherwise
    returns ``None`` (caller falls through to the real per-method
    executors on the :class:`VerificationAgent`).

    The two ``default_*`` parameters are exposed so tests can size
    the fake-sleep budget deterministically without having to mutate
    module globals. They are not read from environment — the env
    var controls the *choice* of backend, not the *configuration* of
    the fake one (configuration is per-VP via the splitter / plan).
    """
    if os.environ.get(VERIFICATION_PROFILE_ENV) == VERIFICATION_PROFILE_DRY_RUN:
        return FakeVerifierBackend(
            fake_sleep_seconds=default_sleep_seconds,
            should_fail=default_should_fail,
        )
    return None


# ---------------------------------------------------------------------------
# write_verification_report — module-level report writer with optional
# execution_profile observability field.
#
# Older report files (V1, and any in-flight plans that pre-date
# the observability field) do NOT contain ``execution_profile``. Readers
# MUST use ``dict.get("execution_profile")`` which returns ``None`` for
# missing keys — never a KeyError. The shape is intentionally small
# (3 keys: mode / per_group_concurrency / total_wall_seconds) so it can
# be added without breaking JSON consumers that only care about
# ``results`` or other top-level fields.
# ---------------------------------------------------------------------------


def write_verification_report(
    report_path,
    results,
    execution_profile=None,
):
    """Write a verification report JSON to ``report_path``.

    The report has the shape::

        {
            "results": [...],                  # required
            "execution_profile": {...} | null  # optional, observability
        }

    ``execution_profile`` is always present in the written JSON. When
    the caller passes ``None`` (e.g. legacy serial mode), the field is
    serialised as JSON ``null`` rather than omitted — this keeps the
    field position stable for downstream readers.

    Old reports on disk that pre-date this field can still be loaded
    with ``json.load`` + ``dict.get("execution_profile")`` (returns
    ``None`` when the key is absent — never raises).

    Args:
        report_path: Destination path for the JSON report. Parent
            directories are created if they do not exist.
        results: Iterable of verification-result dicts. Stored under
            the top-level ``results`` key. ``None`` is normalised to
            an empty list.
        execution_profile: Optional observability dict with keys
            ``mode``, ``per_group_concurrency``, ``total_wall_seconds``
            (or ``None`` to emit JSON ``null``).

    Returns:
        The dict that was serialised to disk (useful for callers that
        want to inspect the in-memory shape, e.g. tests).
    """
    report_path = Path(report_path)
    report_path.parent.mkdir(parents=True, exist_ok=True)

    report_data = {
        "results": list(results) if results is not None else [],
        "execution_profile": execution_profile,
    }

    with open(report_path, "w", encoding="utf-8") as f:
        json.dump(report_data, f, indent=2, ensure_ascii=False)

    return report_data


# ---------------------------------------------------------------------------
# Backward-compatibility alias
# ---------------------------------------------------------------------------
#
# Phase C7 renamed ``VerificationAgent`` to ``Orchestrator`` to reflect
# that this class is now a thin wiring layer over the 6 phase classes
# in ``backend/verification/``.  A large surface of code (the
# ``VerificationOrchestrator`` in ``backend/verification/orchestrator.py``,
# ``backend/server.py``, ~12 test files) still imports the historical
# name; the alias keeps that surface working unchanged so the rename
# is a non-breaking refactor.

VerificationAgent = Orchestrator
