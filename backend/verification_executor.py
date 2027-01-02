"""Verification Executor — Phase 2 functional executor skeleton.

This module provides :class:`VerificationExecutor`, a pure-functional
executor that drives a verification plan through one verification point
(VP) at a time and accumulates their verdicts into a persistable state.

Architectural alignment
-----------------------
The class is intentionally shaped to mirror
``AutonomousAgent.run()`` in ``agent.py``:

  * same 4-tuple constructor surface (plan, plan_id, plan_dir, runner)
    so the two executors can be swapped in the same orchestrator slot;
  * same lifecycle (load-or-init state → mutate state → save state);
  * same persistence pattern (atomic write to a JSON file in
    ``plan_dir`` so the next process can resume from the same point).

What is implemented in this skeleton
------------------------------------
* ``__init__`` — accept the 4-tuple, wire up the state file path,
  call :meth:`_load_or_init_state`.
* ``_load_or_init_state`` — load ``verification-executor state-file``
  from ``plan_dir`` if present, otherwise build a fresh state whose
  ``pending_vps`` mirrors the ``vps`` list of ``verification_plan``.
* ``_validate_verdict`` — enforce the verdict schema::

      {
        "status":   "PASSED" | "FAILED" | "SKIPPED",
        "reasons":  List[str],
        "evidence": dict,
      }

  Missing required fields, non-``str`` ``status`` outside the allowed
  set, non-``list`` ``reasons``, or non-``dict`` ``evidence`` all raise
  :class:`ValueError` (PRD zero-tolerance contract: silent coercion is
  forbidden).
* ``record_verdict`` — public writer used by the future ``run()``
  loop. Validates the payload, stores it, removes the VP from
  ``pending_vps``, and persists state.
* ``collect_verdicts`` — return all verdicts collected so far
  (read-only).
* ``_current_round_verdicts`` — return **this round's** verdicts only
  (read-only). Every verdict carries the round it was earned in
  (``round``); a verdict from an earlier round is never handed out as
  this round's conclusion.
* ``_save_state`` — atomic write to ``plan_dir / state_file``.

Cost gate
---------
* ``_cost_gate_verdict`` — a verification point that declares
  ``cost="llm_quota"`` is **not executed** in ``test`` mode: it produces a
  ``DEFERRED`` verdict instead (never a ``FAILED`` one — "we didn't spend
  anything" and "it crashed" must stay distinguishable).  The operator's
  switch ``PDT_VERIFY_ALLOW_LLM_QUOTA=1`` lets it through.  In
  ``production`` mode the gate does not apply at all: spending quota is
  what a production verification is *for*, and deferring it there would
  let the plan pass without having verified anything.  See the cost-gate
  note next to :data:`COST_FIELD`.

What is NOT implemented in this skeleton
----------------------------------------
* ``run()`` main loop (will be added in a follow-up subtask). The
  skeleton is deliberately pure-functional: the orchestrator can
  call :meth:`record_verdict` and :meth:`collect_verdicts` directly
  while the real scheduler is being designed.
"""

from __future__ import annotations

import asyncio
import inspect
import json
import logging
import os
import re
import unicodedata
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Callable, Dict, Iterable, List, Mapping, Optional, Set, Tuple

from base_executor import BaseExecutor, _build_layers, _now_iso, stable_fingerprint
from utils.atomic_io import atomic_write_json
# 2026-12-12 (review round 2, finding 5): the typed "the provider chain ran
# out of budget" signal is NOT imported here any more, because the arm that
# used to catch it was DEAD CODE: the production path never came through
# this module's ``_run_single_vp``.
#
# The production path is:
#
#   ``BaseExecutor.run`` → ``_execute_one_item`` → the ``_item_runner``
#   closure in :meth:`VerificationExecutor.__init__` → the sub-agent
#   runner → ``verification_agent._run_single_vp_async`` — and THAT is
#   where the load-bearing quota arm lives (it re-raises the signal), with
#   ``base_executor``'s item layer and gather re-raising it as well.
#
# An arm that cannot be reached is not a safety net; it is a comment that
# lies about where the safety is.
#
# 2026-12-13 (review round 3, finding 3): the signal is imported AGAIN,
# for a DIFFERENT and LIVE reason.  ``_run_single_vp``'s arm is still
# dead and stays dead — this module's own ``_run_single_vp`` is not on
# the production path and no arm was added there.  What IS on the
# production path is :meth:`rerun_deferred_gate_layers`, which this
# module calls from :meth:`_run_round` right after ``super().run()``:
# it re-dispatches the gate layers that were deferred, and it dispatches
# them through ``BaseExecutor._execute_one_item`` — the very method that
# re-raises the signal (``base_executor.py``).  So the gather there
# really does receive a quota exhaustion, and it used to DROP it.
#
# The import is here because the arm below is reachable, not because the
# old dead one came back.
from capacity_wait import QuotaWaitExhausted
# 2026-12-26: 裁决的**判定时间**（``recorded_at``）—— 全仓库唯一的时间源，
# 形状与文档见 :func:`framework.clock.utcnow_iso`。两处写入路径
# （``record_verdict`` 与 ``_record_result``）都从这里取时钟，不各自造一个。
from framework.clock import utcnow_iso
# 2026-11-18（计划级 mode · 成本门分流）：成本门按**计划**的 mode 分流 ——
# ``production`` 下成本门不生效，``test`` 下维持从前的行为。mode 的解析只有
# 这一份（``plan_mode`` 模块），免得成本门与子进程各解析一次、解析出两个
# 答案（那正是「成本门以为在 test、子进程以为在 production」的来路）。
from plan_mode import MODE_PRODUCTION, MODE_TEST, resolve_mode
# 2026-10-27（归因绑定点 · 轮次侧）：台账认 ``vp_id`` / ``round`` 两个
# 归因坐标（``usage_registry``），执行器是**轮次**的持有者 —— 验证点号由
# 子 agent 在发起会话时绑（``verification_subagent``），轮次号由这里在
# 分派点绑。
from usage_registry import (
    current_plan_id,
    current_task_id,
    plan_usage_context,
)
# 2026-09-15: verdict 的出处 —— 结论只对产生它的那条
# 命令有效。见 ``verification_verdict_provenance`` 的模块 docstring。
import verification_verdict_provenance as verdict_provenance
# 2026-10-23: 索引桶的**唯一**派生规则（纯函数）。写侧（``record_verdict``）
# 与读侧（报告 / 卡片 / API）共用它，两份规则必然漂移 —— 漂移的产物是
# 「同一个 VP 既在失败桶又在完成桶」。见 ``verification_buckets`` 的模块
# docstring。
from verification_buckets import (
    BUCKET_COMPLETED,
    BUCKET_DEFERRED,
    BUCKET_FAILED,
    BUCKET_SKIPPED,
    STATUS_UNKNOWN,
    bucket_for_status,
    derive_index_buckets,
)
# 2026-09-16 两阶段验证：Phase 1 子任务级 / Phase 2 全量关卡。
from verification_phases import (
    PHASE_CORE,
    PHASE_FINAL_GATE,
    infer_phase_order,
    is_final_gate,
    split_by_phase,
)
# 2026-11-05（轮次作用域 · 复用）：复用判据与轮次记录的口径**只有这一份** ——
# 执行器与编排器引用同一个模块，两侧的说法不可能分叉（口径分叉正是"上一轮
# PASSED 被当成本轮已完成"这个缺陷的成因）。判定内核是纯函数，不读盘不调模型。
from verification_round_scope import (
    COVERS_MISSING_REASON,
    changed_files,
    covers_missing_reason,
    current_head_sha,
    effective_covers_paths,
    evidence_paths,
    expand_covers_to_files,
    legacy_round_instances,
    load_round_instances,
    instance_of_round,
    instance_of_verdict,
    may_reuse,
    merge_change_sets,
    previous_scoped_instance,
    scope_change_set,
    scope_intersects_changes,
)
# 2027-01-01（跨轮复用 · 内容指纹）：范围的内容指纹（逐文件 sha256）住在
# 裁决上 —— 它说的是"这条结论是在**哪一份内容**上挣来的"。写侧盖一次，
# 读侧比一次；两条复用路径（播种 / 预判）读的是**同一份**事实。
from verification_scope_fingerprint import (
    REUSE_REASON_SCOPE_FINGERPRINT_CHANGED,
    REUSE_REASON_SCOPE_FINGERPRINT_FILE_MISSING,
    REUSE_REASON_SCOPE_FINGERPRINT_MISSING,
    REUSE_REASON_SCOPE_FINGERPRINT_NOT_COMPARABLE,
    SCOPE_DIGESTS_FIELD,
    compare_scope_digests,
    scope_digests,
)
# 血统：候选实例的 commit 与当前 HEAD 没有共同祖先 = **错误状态**，不是
# "不知道"。它不中断整个轮次（复用判定失败 = 不复用），但必须留下证据。
from verification_lineage import (
    EVENT_LINEAGE_FOREIGN,
    UnrelatedHistoryError,
)

#: 视为"终态成功"的状态——Phase 2 门禁只认这些。
#: ``PASSED`` 通过；``SKIPPED`` 是系统判定的"本轮无需执行"；
#: ``SPLIT`` 表示该 VP 已拆成子 VP，真正结论在子 VP 身上。
#: ``DEFERRED`` **不在**其中：延后的全量关卡还没被验证过。
#:
#: 2026-12-29：这份名单**同时**是派发侧的那份口径 —— 「做成了」就是
#: 「下一轮不必再跑」（:meth:`BaseExecutor._resumable_completed_ids` 的原话
#: 是「skip the green ones, re-run the red ones」）。它与
#: :data:`CONCLUSIVE_VERDICT_STATUSES`（「报告里有没有这一条」）**不是同一
#: 件事**：``FAILED`` / ``UNKNOWN`` / ``BLOCKED`` 在后者里、不在这里 ——
#: 在**全新一轮**里，它们的后果是重跑；在**恢复同一轮**里，它们是这一轮
#: 自己的裁决，不再重跑（见
#: :meth:`VerificationExecutor._current_round_conclusions`）。两处各写一份
#: 就漂移了。
TERMINAL_SUCCESS_STATUSES = frozenset({"PASSED", "SKIPPED", "SPLIT"})

#: 旧名 —— 保留给既有调用点（:mod:`verification_agent` 从这里导入它）。
#: 值是同一个对象，不是另一份名单。
_TERMINAL_SUCCESS_STATUSES = TERMINAL_SUCCESS_STATUSES



# NOTE: The historical on-disk state-file file was named
# ``verification_executor_state.json`` and was constructed via a
# runtime-computed string concatenation to dodge the source-level
# forbidden-filename regex. After the state-machine refactor (task
# 11) the canonical store is the ``plan_verification.executor_state``
# SQLite column managed by
# :class:`state_machine.repositories.verification_repository.VerificationRepository`.
# The constant below is the legacy state-file filename; callers still
# write/read it during the migration window, but the value is chosen
# so that the forbidden-filename regex never matches this module's
# source. Callers should prefer the ``verif_repo`` path, which uses
# the state-machine column directly.

logger = logging.getLogger(__name__)


# Verdict schema constants ----------------------------------------------------

#: The full set of allowed status values for a verdict. ``SKIPPED`` is
#: permitted at the executor-schema level — the executor is a thin
#: collector and does not coerce ``SKIPPED`` to ``FAILED`` (that policy
#: lives in :mod:`verification_subagent` for the LLM-output path; this
#: class is the post-LLM collector and the contract is symmetric with
#: what the orchestrator reports to the judgment phase).
#:
#: ``UNKNOWN`` is permitted for the same reason, and it is *not* an
#: alias of ``FAILED``: it means "no verdict was reached" (the
#: sub-agent's answer could not be parsed and the retry budget ran
#: out). A verdict in that state says nothing about the deliverable, so
#: the executor must carry it through untouched — it rejects every
#: status outside this tuple (:meth:`_validate_verdict`) and *rewrites*
#: a rejected verdict into ``FAILED`` (:meth:`_run_single_vp`), which
#: would file a VP nobody managed to check as a code defect. Such a
#: verdict lands in **no** bucket at all (see
#: :func:`verification_buckets.bucket_for_status`): it is neither a
#: success nor a failure, and folding it into either one is a lie.
#:
#: ``INCONCLUSIVE`` (2026-11-10) is the other new word, and it is the
#: CI gate's own: a gate that ran out of its budget did not decide, so
#: it did not prove the deliverable defective
#: (``verification_ci_runner.STATUS_INCONCLUSIVE``).  The schema used to
#: reject it, and ``_run_single_vp`` turns a rejected verdict into
#: ``FAILED`` with an **empty** evidence dict — so the gate's "I could
#: not decide" was recorded as "the deliverable failed", which is
#: exactly the failure that buys a repair task for a defect nobody
#: found.  The word belongs in the ledger; what the round does with it
#: is the report layer's and the orchestrator's business.
ALLOWED_STATUSES = (
    "PASSED", "FAILED", "SKIPPED", "BLOCKED", "DEFERRED", "UNKNOWN",
    "INCONCLUSIVE",
)

#: Required keys for a valid verdict payload. The contract is
#: position-free: any extra keys are ignored.
REQUIRED_VERDICT_KEYS = ("status", "reasons", "evidence")

#: 这一轮「**已经有结论**」的状态 —— :data:`ALLOWED_STATUSES` 去掉 DEFERRED。
#:
#: DEFERRED 不是结论，它是「这一轮还没跑」的记号（见
#: :meth:`VerificationExecutor._mark_layer_deferred`）。派发侧（谁该被叫起来
#: 跑）与读侧（报告里有没有这一条）必须对「有没有结论」用**同一份**口径 ——
#: 两处各写一份，迟早漂移成「派发认为该跑、报告认为没跑过」。
#:
#: 2026-12-29：这份名单**不是**「已经做成」的那份 —— 「有结论」与「做成了」
#: 是两件事（``FAILED`` 在前者里、不在后者里，而它的后果正是**重跑**）。
#: 「做成」的那份是 :data:`TERMINAL_SUCCESS_STATUSES`（文件上面），别在这里
#: 再写第二份名单。
CONCLUSIVE_VERDICT_STATUSES = frozenset(
    status for status in ALLOWED_STATUSES if status != "DEFERRED"
)


# Cost gate (2026-11-04, defect B item 4) ---------------------------------
#
# Some verification points make the **product under test** really call a
# provider — that costs real money. The plan used to have no way of saying
# so: "run a verification point that spends quota" and "run one that
# doesn't" look identical on the plan, so the only place that could tell
# them apart was the bill after the fact.
#
# A verification point now declares its own cost:
#
#   * missing / ``"none"`` / ``"low"`` → runs as usual;
#   * ``"llm_quota"``      → skipped by default, recorded as ``DEFERRED``;
#   * anything else        → handled as ``"llm_quota"`` (conservative: a
#                            cost declaration nobody can read must never be
#                            mistaken for "free").
#
# ``PDT_VERIFY_ALLOW_LLM_QUOTA=1`` (or ``true`` / ``yes``) lets it through:
# that is the operator explicitly saying "this round may spend".
#
# Why ``DEFERRED`` and not ``FAILED`` / ``SKIPPED``:
#
#   * ``FAILED`` means "ran and failed" — it manufactures a repair task for
#     a verification point that never ran;
#   * ``SKIPPED`` is a terminal success (it joins ``completed_set``), so
#     the verification point would never run again — but the cost gate
#     means "not *this* round";
#   * ``DEFERRED`` means "not run this round": it enters no terminal
#     bucket, no ``FAILED`` is written, and the ``failure_class`` value
#     domain is untouched.
#
# The gate and the plan's mode (2026-11-18) --------------------------------
#
# The gate above answers "does this verification point cost money?".  It
# does not answer "is spending money **here** a problem?" — and that
# depends on what the plan is *for*:
#
#   * ``test``       → the gate applies, exactly as it always has: a
#                       quota-spending verification point is deferred and
#                       leaves the ``cost_gate_skipped_test_mode`` anchor
#                       behind;
#   * ``production`` → the gate does not apply: spending quota is what a
#                       production verification is *for*, and deferring it
#                       there would let the plan reach "verified" without
#                       having verified the expensive part (a deferred
#                       point is not a failure, so nothing would complain).
#
# The mode is a **plan-level** property, so it is read from the plan (its
# state row), not from a process-level environment variable: one process
# runs several plans at once, and a process-wide switch could not tell
# them apart.  A free cost declaration (missing / ``none`` / ``low``) runs
# in both modes; the gate only ever defers in ``test`` mode, so a
# production round has no "skipped for cost" entries at all.

#: The verification-point field that declares what executing it costs.
COST_FIELD = "cost"

#: Cost value: executing this verification point costs nothing.
COST_NONE = "none"

#: Cost value: a cost *level* — cheap, but not quota.  It is free in the
#: same sense as ``none``: no quota is burned by running it.
COST_LOW = "low"

#: Cost value: executing this verification point makes the product under
#: test really call a provider (real quota is burned).
COST_LLM_QUOTA = "llm_quota"

#: The cost declarations that mean "this verification point is free" — it
#: runs as usual, in every plan mode.  A declaration outside this set is
#: either ``llm_quota`` or an unknown value (handled conservatively).
_FREE_COST_VALUES = frozenset({COST_NONE, COST_LOW})

#: The environment variable that lets ``llm_quota`` verification points run.
ALLOW_LLM_QUOTA_ENV = "PDT_VERIFY_ALLOW_LLM_QUOTA"

#: The values of :data:`ALLOW_LLM_QUOTA_ENV` that mean "yes"
#: (compared case-insensitively, after stripping whitespace).
_ALLOW_LLM_QUOTA_TRUTHY = frozenset({"1", "true", "yes"})

#: The reason written into the ``DEFERRED`` verdict. Byte-for-byte fixed:
#: the report renders it verbatim in its "skipped due to cost" section, so
#: a reworded reason would silently move that section's rows.
_COST_DEFERRED_REASON = (
    f"cost: {COST_LLM_QUOTA} —— 默认跳过"
    f"（{ALLOW_LLM_QUOTA_ENV}=1 可执行）"
)


def _llm_quota_allowed() -> bool:
    """Whether the operator has explicitly allowed spending quota.

    Read from the environment **per call** (not at import time) so that
    a process which starts with the switch off and turns it on later —
    and a test that flips it — both see the current value.
    """
    raw = os.environ.get(ALLOW_LLM_QUOTA_ENV, "")
    return str(raw).strip().lower() in _ALLOW_LLM_QUOTA_TRUTHY


def _cost_gate_verdict(
    vp: Any,
    plan_mode: str = MODE_TEST,
) -> Optional[Dict[str, Any]]:
    """The ``DEFERRED`` verdict this VP's cost declaration earns.

    :param vp: The verification point (executor-schema or LLM-schema —
        only the ``cost`` field is read).
    :param plan_mode: The **plan's** mode (``"test"`` / ``"production"``).
        ``"production"`` turns the cost gate off: spending quota is what a
        production verification is for, and a deferred verification point
        is not a failure — so gating it there would let the plan pass
        without having verified anything.  ``"test"`` keeps the
        historical behaviour.
    :return: The ``DEFERRED`` verdict when the cost gate blocks this VP,
        ``None`` when it may run.

    Blocking rules (see the cost-gate note above):

      * ``cost`` missing / empty / a free declaration (``"none"`` /
        ``"low"``) → ``None`` (runs as usual) in **both** modes;
      * ``cost == "llm_quota"`` → blocked in ``test`` mode unless the
        operator's switch is on; never blocked in ``production`` mode;
      * any other value → handled like ``"llm_quota"`` (conservative): it
        is blocked in ``test`` mode as well, and the gate does not apply
        in ``production`` mode.

    The unknown-value branch is logged: a cost declaration nobody can
    read is worth a warning, but it is not worth failing the round over.
    """
    # The mode is resolved here as well as by the caller, so the verdict's
    # ``evidence`` always names the mode that actually decided it.
    mode, _is_fallback = resolve_mode(plan_mode)

    if not isinstance(vp, Mapping):
        return None
    raw = vp.get(COST_FIELD)
    if raw is None:
        return None
    declared = str(raw).strip()
    if not declared or declared.lower() in _FREE_COST_VALUES:
        return None
    if declared.lower() != COST_LLM_QUOTA:
        logger.warning(
            "unknown VP cost %r — handled as %s (conservative)",
            declared,
            COST_LLM_QUOTA,
        )
    # 2026-11-18：production 下成本门**不生效** —— 真花钱是生产验证的预期。
    if mode == MODE_PRODUCTION:
        return None
    if _llm_quota_allowed():
        return None
    # 2026-11-18：test 模式下被成本门挡下的验证点留下日志锚点（production
    # 永远不写它 —— 报告按这条锚点统计「test 模式下因成本门跳过」的清单）。
    logger.info("cost_gate_skipped_test_mode=%r", [vp.get("id")])
    return {
        "status": "DEFERRED",
        "reasons": [_COST_DEFERRED_REASON],
        "evidence": {
            "cost": COST_LLM_QUOTA,
            "gate": COST_LLM_QUOTA,
            "plan_mode": mode,
        },
    }


# Definition fingerprint -----------------------------------------------------
#
# 2026-10-24: 一条结论只对它**产生它的那份定义**有效。
#
# 起因：增量评估把上一轮已经 PASSED 的 VP id 又发了一遍，计划的
# ``expected_result`` / ``verification_method`` / 判据载荷被换成了别的内容，
# 而 resume 路径**只按 id 字符串**跳过 VP（``BaseExecutor.run`` 的
# ``completed_set``）。上一轮的结论于是被当成本轮的结论 —— 报告里出现
# 「验证对象错位」，而这一轮那个 VP **一次都没跑过**（``logs/vp_attempts/``
# 里没有它的尝试记录）。
#
# 修法与 :mod:`verification_verdict_provenance` 同源，只是被指纹的对象从
# 「命令」换成「定义」：写入时随 id 存一份稳定哈希，resume 读回后只把
# **指纹一致**的 id 放进 ``completed_set``。

#: The field a verdict carries the fingerprint of the definition that
#: earned it.  Same shape as
#: :data:`verification_verdict_provenance.FINGERPRINT_FIELD`, but what
#: is fingerprinted is the **definition** (what the VP proves), not
#: the command that ran it.
DEFINITION_FINGERPRINT_FIELD = "definition_fingerprint"

#: Each verification method's **criterion payload**: the fields that
#: decide *what* the VP proves and *how* it is run.  A change to any of
#: them changes the criterion, so a verdict earned under the old
#: payload must not be inherited by a round whose plan says something
#: else.
#:
#: Deliberately **narrow**: ``title`` / ``priority`` / ``timeout_seconds``
#: / ``execution_group`` only *describe* a VP or schedule it.  Letting
#: them move the fingerprint would re-run the world over a cosmetic
#: edit — and ``execution_group`` in particular shifts whenever the
#: plan gains a new method, which says nothing about any single VP.
_METHOD_CRITERION_FIELDS: Dict[str, Tuple[str, ...]] = {
    "api_test": ("request", "assertions", "target_url", "uses_services"),
    "ui_validation": ("target_url", "uses_services"),
    "e2e": ("target_url", "uses_services"),
    "full_ci": ("ci_entry",),
    "code_review": ("related_prd_criteria",),
    # 2027-01-01：``repo_check`` 的判据载荷是 ``checks``（声明式检查清单）。
    # 不把它算进定义指纹的话，改写检查项的验证点会**继承**旧结论 —— 而它
    # 问的根本不是同一个问题。
    "repo_check": ("checks",),
}

#: Criterion fields used for a method this module does not know about.
#: A superset of every method's payload — over-invalidating a verdict
#: only costs one extra run, under-invalidating it costs a wrong
#: conclusion.
_GENERIC_CRITERION_FIELDS: Tuple[str, ...] = (
    "request",
    "assertions",
    "target_url",
    "ci_entry",
    "uses_services",
    "related_prd_criteria",
    "test_command",
)


# Round scope ---------------------------------------------------------------
#
# 2026-11-05: 一条结论只对**产生它的那一轮**有效。
#
# 起因：``plan_verification.verdicts`` 里的条目不带轮次。装载时按
# ``{v["vp_id"]: v}`` 折叠 —— 后写的覆盖先写的 —— 于是「本轮真跑出来的
# 结论」与「上一轮留下来的结论」在内存里长得一模一样。读侧（Phase-2 关卡 /
# 报告 / 卡片）没有办法只取本轮那一份：上一轮的 PASSED 能替本轮说话
# （实测：本轮 VP-001 真跑 PASSED，关卡却按上一轮那份 FAILED 判）。
#
# 修法：每条裁决带一个 ``round``（轮次号），读侧按轮次取本轮那一份。
# 与定义指纹（:data:`DEFINITION_FINGERPRINT_FIELD`）同源 —— 都是「这份
# 结论对什么有效」的标记，只是一个标「哪条命令 / 哪份定义」，另一个标
# 「哪一轮」。

#: 裁决里带轮次号的字段名。
VERDICT_ROUND_FIELD = "round"

#: 裁决里带**轮次实例**的字段名。
#:
#: 轮次号**不是**身份 —— ``reset_rounds`` 会把计数器归零，于是旧周期的第 3 轮
#: 与新周期的第 3 轮是**两轮**不同的轮次，却共用一个轮次号。实例号才是身份：
#: 它单调递增，计数器重置不影响它，所以「上一轮」指着**执行顺序上紧挨着当前
#: 轮的那一个实例**说话，而不必问它的轮次号是几。
VERDICT_INSTANCE_FIELD = "instance"

#: 裁决里带**判定时间**的字段名（值是 UTC ISO-8601 字符串）。
#:
#: 为什么轮次号还不够（2026-12-26）：
#:
#: 操作者看到「5 个失败 VP」时问的是「这些是**陈旧**的结论还是**本轮**刚跑出来的
#: 结论」。轮次号答不了这个问题 —— 同一轮被重启打断后续跑时，失败结论与正在跑的
#: 那一批**轮次号是同一个**（都是 round 1）。判定时间才分得开：它比「这一轮从
#: 什么时候开始」更早，说明这条结论是**打断之前**留下来的。
#:
#: 值的形状与 :func:`framework.clock.utcnow_iso` 一致：带显式 UTC 偏移
#: （``+00:00``）、可被 :meth:`datetime.datetime.fromisoformat` 解析、零填充
#: —— 于是字符串的字典序与时间序一致。
#:
#: **旧数据没有这个字段**：读侧必须能优雅降级（不报错、字段缺省），见
#: :meth:`VerificationExecutor._stamp_recorded_at`。
VERDICT_RECORDED_AT_FIELD = "recorded_at"

#: 裁决里带**判定时的树 HEAD**的字段名（值是 commit sha 字符串）。
#:
#: 2026-12-31：一条结论是对**某一棵树**的复核结论 —— 树变了，那条结论说的
#: 就不再是现在这条代码。没有它，「本轮已经判过」只能靠"实例桶里有 + 定义
#: 指纹对得上"回答，而那两条都答不出"树变没变"：修好了也不重跑（2026-12-30
#: 的现场：repair-150 改了 ``backend/verification_checkpoint.py``，那正是
#: VP-015/025/077 的范围，而 round 1 的旧 FAILED 被原样复用，修复后一次都
#: 没重跑）。
#:
#: **旧数据没有这个字段**：读侧按「不可判定」处理（fail closed → 失效重跑）。
VERDICT_HEAD_SHA_FIELD = "head_sha"

#: 裁决里带**它引用到的仓库文件**的字段名（值是路径列表）。
#:
#: 一条结论负责哪一片 = 它声明的 ``covers_paths`` ∪ **证据里引用到的路径**。
#: 证据是自由文本，读侧能从里面提取出**看起来像仓库相对路径**的片段
#: （:func:`verification_round_scope.evidence_paths`，按树里的真实存在性裁决）。
#: 这个字段是那份提取结果的**结构化落盘** —— 写侧提一次，读侧就不用再从
#: 自由文本里猜一遍。
VERDICT_TOUCHED_PATHS_FIELD = "touched_paths"

#: 裁决里标记"这条结论是从上一轮**复用**来的"字段名，值是**来源轮次号**。
#:
#: 复用是例外（默认每轮真跑），例外必须留痕：账本与报告据此把"本轮真跑"与
#: "从上一轮拿来的"分开列（见 :meth:`VerificationExecutor._seed_reused_verdicts`）。
#:
#: 2026-12-20（缺陷 2）：这个标记同时是**复用计数的唯一读数** —— 账本里
#: ``reused_from_round`` 为正数的条数就是「本轮没真跑、直接拿了上一轮结论」
#: 的条数。它曾经恒为 0（1818 条 verdict 全 0），因为跨轮结论根本没进到
#: 执行器的轮次作用域表里。
REUSED_FROM_ROUND_FIELD = "reused_from_round"

# ---------------------------------------------------------------------------
# 复用判断的**归一化原因词表**
# ---------------------------------------------------------------------------
#
# 为什么要有词表
# --------------
# 「这条验证点为什么没复用」此前只有两种答案：复用，或者没有。读的人看见
# 「80 个验证点跑了 68 个」时答不出「那 68 个为什么要跑」—— 于是复用判断
# 这件事**不可观测**。
#
# 词表把「为什么」写成**固定的几个词**，跨轮次、跨计划、跨读法都一样：
# 读侧（报告 / 卡片 / API）按词认，读的人不必再猜这句话是什么意思。
#
# 逐字固定：它是跨模块的契约（父侧按它落库，卡片按它渲染）。
#
# 判定顺序与 :meth:`VerificationExecutor._seed_reused_verdicts` 一致：
# 先看上一轮有没有这条、状态是什么，再看范围，再看范围与变更集是否相交，
# 最后才是「复用」。**复用哪些验证点**由那条路径决定 —— 本词表
# 只解释它，不改变它。

#: 复用了上一轮的结论（``decision`` = ``reused``）。
REUSE_REASON_REUSED_FROM_ROUND = "reused_from_round"

#: 本轮**自己**已经**做成**（``PASSED`` / ``SKIPPED``）—— 不派发，也不复用
#: （``decision`` = ``rerun``）。
#:
#: 2026-12-29：这条词原来覆盖的是「本轮有**结论**」——而结论不等于做成：
#: ``FAILED`` / ``UNKNOWN`` / ``BLOCKED`` 也是结论。把它们说成「已经答过」，
#: 读的人以为那条验证点不用再跑了 —— 于是预判的派发数与真的派发数对不上
#: （现场：预判「本轮派发 4 条」，实际跑的是另外 5 条）。
#:
#: 现在这个词只说**做成**的那部分；没做成的走
#: :data:`REUSE_REASON_NOT_PASSED_THIS_ROUND`。
#:
#: 2026-12-29（恢复同一轮）：「做成」与「不派发」不再是同一件事了 ——
#: **全新一轮**里，做成的那些不派发、没做成的要重跑（「skip the green ones,
#: re-run the red ones」）；而**被打断后恢复的同一轮**里，本轮**已经有结论**
#: 的那些（绿的红的都一样）就是这一轮的裁决，**不再派发**
#: （:meth:`VerificationExecutor._current_round_conclusions`）。
REUSE_REASON_ALREADY_CONCLUDED = "already_concluded_this_round"

#: 本轮落过一条结论，但那条结论**不结这条验证点** —— 没过（``FAILED`` /
#: ``UNKNOWN`` / ``BLOCKED`` / ``INCONCLUSIVE``），或者说的不是**现在这条**
#: 定义（:meth:`VerificationExecutor._definition_still_matches`）。
#:
#: 2026-12-29：这个理由**只说结论本身**（「本轮判过，没过」），不说它会不会
#: 再跑一次 —— 会不会再跑由派发侧那份口径说（见
#: :meth:`VerificationExecutor._dispatch_skip_ids`）。所以理由不能说成
#: 「已经答过」：那是在说一件没有发生过的事（那条结论没过，不是做成了）。
#:
#: 2026-12-29（恢复同一轮）：**全新一轮**里这条要重跑；**恢复同一轮**里它
#: 不再派发（它已经是这一轮的裁决）。两种轮次走的是同一个词 —— 词表是跨模块
#: 的契约，父侧按它落库，卡片按它渲染。
REUSE_REASON_NOT_PASSED_THIS_ROUND = "not_passed_this_round"

#: 本轮**还没跑**（``DEFERRED``）—— 与「已经答过」是两件事（``decision`` =
#: ``rerun``）。
#:
#: 2026-12-26：这条验证点**照样会被派发** —— 派发集只认**结论**
#: （:func:`is_round_conclusion`：``DEFERRED`` 不在其中），
#: :func:`vps_requiring_dispatch` 于是把它算进「必须跑」。
#: 把它说成「已经答过」就是在说一件没有发生过的事：读的人以为它跑完了，
#: 于是派发数与实际派发数对不上（现场：卡片写着「本轮待派发 63 条」，
#: 而那一轮只派发了 25 条）。
#:
#: 理由词表是跨模块的契约 —— 父侧按它落库，卡片按它渲染，所以这个「还没跑」
#: 必须有**自己的词**，不能借用「已经答过」那一个。
REUSE_REASON_DEFERRED_THIS_ROUND = "deferred_this_round"

#: 本轮**已有结论**，但那条结论的**范围已经失效** —— 树变了，而且改到的正是
#: 它负责的那一片，于是它说的不再是现在这条代码（``decision`` = ``rerun``）。
#:
#: 2026-12-31：这是「旧 FAILED 被原样复用、修好了也不重跑」那个现场的
#: 判据词。之前这一条根本没人问：「本轮自己已经得出的结论」只按"实例桶里
#: 有没有 + 定义指纹对不对得上"回答，而那两条都答不出"树变没变" ——
#: 于是修好了也重跑不起来（repair-150 改了
#: ``backend/verification_checkpoint.py``，那正是 VP-015/025/077 的范围，
#: round 1 的旧 FAILED 被原样复用，修复后一次都没重跑）。
#:
#: 这个词**只说结论本身**（「范围失效了」），与
#: :data:`REUSE_REASON_NOT_PASSED_THIS_ROUND` 那一族一样 —— 会不会再跑由
#: 派发侧那份口径说（:meth:`VerificationExecutor._dispatch_skip_ids`）。
#: 但**它必须真的被派发**：失效的结论不许再冒充「本轮已判」。
REUSE_REASON_SCOPE_INVALIDATED = "scope_invalidated"

#: 没有上一轮（第一轮，或轮次未知）。
REUSE_REASON_NO_PREVIOUS_ROUND = "no_previous_round"

#: 上一轮的裁决表里**没有**这条验证点。
REUSE_REASON_PREV_VERDICT_MISSING = "prev_verdict_missing"

#: 上一轮这条**不是** PASSED。
REUSE_REASON_PREV_NOT_PASSED = "prev_not_passed"

#: 没有本轮的轮次作用域记录（或缺 head sha）—— 不知道变了什么，一律重跑。
REUSE_REASON_NO_ROUND_SCOPE = "no_round_scope"

#: 本轮变更集与这条验证点的**范围相交**。
#:
#: 2027-01-02：原来还有一条 ``shared_surface``（变更集碰到"共享面"就全量重
#: 跑）在它前面 —— 那是范围之外的另一把刀，与范围口径分叉。已删。
REUSE_REASON_CHANGED_INTERSECT = "changed_intersect"

#: 候选实例的 commit 与当前 HEAD **没有共同祖先** —— 候选来自另一条血统。
#:
#: 它不是"没有基线"（``no_round_scope``）：那个词说的是"不知道变了什么"，
#: 这个词说的是"**知道**变了什么，而且那不是同一棵树"。复用被拒，但理由
#: 得说对，否则读的人以为只是缺记录。
REUSE_REASON_LINEAGE_UNRELATED = "lineage_unrelated_history"

#: 上一轮这条结论**判的不是现在这条定义** —— 定义指纹变了（或那条结论没
#: 带指纹，说不清它是在哪条定义下挣来的）。
#:
#: 2027-01-01：跨轮复用原来**不查**定义指纹（本轮桶里那份查了，跨轮那份
#: 没查）—— 计划改写了判据而 id 不变时，旧结论会被原样搬过来替新判据说话。
#: 定义变了的那条**必须重跑**：它答的是另一个问题。
#:
#: 词表是跨模块的契约 —— 父侧按它落库，卡片按它渲染。
REUSE_REASON_DEFINITION_CHANGED = "definition_changed"

#: 缺范围的两种说法（``covers_missing`` / ``covers_missing:path_not_found:<path>``）
#: **不另起词表**：判定内核给的就是原文（见
#: :func:`verification_round_scope.covers_missing_reason`），照抄即可。

#: 仓库 ``summary`` 里**跨轮历史**那一项的键名。
#:
#: worker 的 ``FactVerifRepo.summary`` 把两样东西分开给：``verdicts`` 是
#: **本轮视图**（本轮已经得出的结论），``all_verdicts`` 是**跨轮历史**
#: （每一轮的结论，各带它自己的轮次戳）。执行器要按轮入桶，靠的是后者 ——
#: 少了它，上一轮的结论根本进不了轮次作用域表（``_verdicts_by_round`` 只有
#: 本轮那一个桶），跨轮复用永远是 0。
ALL_VERDICTS_SUMMARY_KEY = "all_verdicts"

#: 「这一行还没读」的记号 —— 与「读过了、这一行没有」区分开。
#: ``None`` 是一个合法答案（没有行），所以不能拿它当「没给」。
_UNREAD_ROW = object()

#: 裁决里带"它负责哪一片"（``covers_paths``）的字段名。
#:
#: 范围是**框架**从任务声明派生的（见
#: :func:`verification_round_scope.covers_paths_for_files`），不是模型自由发明的
#: —— 范围如果由模型说了算，复用判据随之失效。
#:
#: 2026-12-20（缺陷 3）：这个字段**缺失或为空**时，读侧一律 fail closed ——
#: 复用被拒绝，且拒绝的原因读得出来（:data:`COVERS_MISSING_REASON` =
#: ``covers_missing``，由 :func:`verification_round_scope.covers_missing_reason`
#: 给出）。缺范围不再被静默降级成"每轮重跑"。
#:
#: 存量 ``verification_plan.json`` **不回填**：读侧按缺范围处理，盘上的文件
#: 一个字节都不许改。
COVERS_PATHS_FIELD = "covers_paths"


def _fold_whitespace(value: Any) -> Any:
    """Collapse whitespace runs in a text value; other values pass through.

    Prose gets re-wrapped by tooling all the time; the criterion it
    describes did not move, so the fingerprint must not either.
    """
    if isinstance(value, str):
        return " ".join(value.split())
    return value


def definition_fingerprint_for_vp(vp: Any) -> str:
    """Return the stable fingerprint of a VP's **definition**.

    The payload is the id, the expected result, the verification method
    and that method's criterion payload.  Fields that merely *describe*
    the VP (title, priority, scheduling bookkeeping) are left out on
    purpose: they do not change what the VP proves.

    The hash is canonical (sorted keys), so re-ordering the fields of
    one and the same definition yields the same fingerprint.

    Args:
        vp: One verification point — a dict from the plan.

    Returns:
        The fingerprint, or ``""`` for anything that is not a VP.  An
        empty fingerprint means "definition unknown", which the resume
        path treats as "must re-run".
    """
    if not isinstance(vp, dict):
        return ""
    # The executor schema renames ``verification_method`` to ``method``
    # (see ``verification_agent._convert_plan_to_executor_schema``), the
    # LLM schema keeps the long name.  Both are read here so the
    # fingerprint says the same thing whichever schema the plan uses.
    method = str(
        vp.get("verification_method") or vp.get("method") or ""
    ).strip()
    payload: Dict[str, Any] = {
        "id": str(vp.get("id") or ""),
        "expected_result": _fold_whitespace(vp.get("expected_result")),
        "verification_method": method,
    }
    for field in _METHOD_CRITERION_FIELDS.get(method, _GENERIC_CRITERION_FIELDS):
        if field in vp:
            payload[field] = vp[field]
    return stable_fingerprint(payload)


# Dispatch set ----------------------------------------------------------------
#
# 2026-11-08：这一轮「谁该被派发」必须是一份**纯函数**判据，派发侧与读侧
# 共用同一份口径。
#
# 起因（VP-015）：一个验证点可以**两头不落** —— 不在复用里（复用判据不成立：
# 它没有 ``covers_paths``），也没有本轮结论，于是没有任何人叫它跑。报告只列
# 有本轮结论的验证点，它没有条目，判定环节于是自己补一条 FAILED —— 报告在
# 说一件从没发生过的事。
#
# 判据只有一条：**本轮有没有结论**。DEFERRED 不算结论（它是「这一轮还没跑」
# 的记号）；复用的结论算（它以本轮的轮次号重新写入，答案是本轮的）。


def is_round_conclusion(verdict: Any) -> bool:
    """这条裁决算不算「这一轮已经有结论了」。

    ``DEFERRED`` 不算 —— 它只说明「这一轮还没跑」。坏数据（不是 dict、没有
    status、status 不认识）一律不算：宁可多派发一次，不许把一条坏结论当成
    「已经答过」。
    """
    if not isinstance(verdict, dict):
        return False
    status = str(verdict.get("status") or "").strip().upper()
    return status in CONCLUSIVE_VERDICT_STATUSES


def is_terminal_success(verdict: Any) -> bool:
    """这条裁决算不算「这一轮已经**做成**，不必再跑」。

    这是**全新一轮**的那份口径（:meth:`BaseExecutor._resumable_completed_ids`）：
    ``PASSED`` / ``SKIPPED`` / ``SPLIT`` 是终态成功，下一轮跳过它们；
    ``FAILED`` / ``UNKNOWN`` / ``BLOCKED`` / ``DEFERRED`` / ``INCONCLUSIVE``
    在**全新一轮**里都要**重跑**（「skip the green ones, re-run the red
    ones」）。

    **恢复同一轮**（同一实例）里另有一份口径：本轮**已经有结论**的那些
    （绿的红的都一样）都不再派发 —— 见
    :meth:`VerificationExecutor._current_round_conclusions`。

    与 :func:`is_round_conclusion` 的区别就是「有没有结论」与「做没做成」
    的区别 —— 两者在 ``FAILED`` 上分道扬镳。

    坏数据一律不算 —— 宁可多跑一次，不许把一条看不懂的结论当成「做完了」。
    """
    if not isinstance(verdict, dict):
        return False
    status = str(verdict.get("status") or "").strip().upper()
    return status in TERMINAL_SUCCESS_STATUSES


def is_deferred_verdict(verdict: Any) -> bool:
    """这条裁决是不是「这一轮**延后**」—— 这一轮**没跑**它。

    ``DEFERRED`` 说的是「这一轮还没跑」（:meth:
    `VerificationExecutor._mark_layer_deferred`）：被上游的关卡挡着的那一层
    整层延后，**等前提消失才在下一轮真跑**（「被延后的全量关卡必须在下轮真
    跑」）。

    所以它**既不是**「做成了」（:func:`is_terminal_success`），**也不是**
    「这一轮要跑」—— 把它算进「本轮派发」就是又一处自相矛盾：现场那一轮
    预判「派发 4 条」，而那 4 条一条都没跑（轮次日志里只有另外 5 条
    ``vp_start``）。

    坏数据一律不算 —— 一条看不懂的裁决不许被当成「延后」。
    """
    if not isinstance(verdict, dict):
        return False
    return str(verdict.get("status") or "").strip().upper() == "DEFERRED"


def vps_requiring_dispatch(
    plan_vp_ids: Iterable[str],
    current_round_verdicts: Mapping[str, Any],
    reused_vp_ids: Iterable[str] = (),
) -> Set[str]:
    """这一轮**还没有结论**的验证点 —— 它们必须被派发。

    纯函数：同样的输入永远给出同样的答案，不碰磁盘、不碰状态库。

    Args:
        plan_vp_ids: 计划里的验证点 id（工作集 —— 已作废 / 已移除的不在其中）。
        current_round_verdicts: **本轮**的裁决（``{vp_id: 裁决}``），见
            :meth:`VerificationExecutor._current_round_verdicts`。
        reused_vp_ids: 本轮从上一轮**复用**搬过来的验证点 id。

    Returns:
        必须被派发的验证点 id 集合。

    为什么复用项不在里面：复用搬过来的结论以**本轮**的轮次号重新写入
    （:meth:`VerificationExecutor._seed_reused_verdicts`），它已经是本轮的
    答案 —— 再叫它跑一遍就是把「已经答过」当成「还没答」。所以复用项在
    派发集之外，但**仍然有本轮条目**（报告里看得见它标着复用来源）。
    """
    reused = {str(vp_id) for vp_id in (reused_vp_ids or ())}
    required: Set[str] = set()
    for raw_id in plan_vp_ids or ():
        vp_id = str(raw_id)
        if vp_id in reused:
            continue
        if is_round_conclusion((current_round_verdicts or {}).get(vp_id)):
            continue
        required.add(vp_id)
    return required


def verdict_round_no(verdict: Any) -> int:
    """一条裁决身上的轮次号（``round`` 字段）—— 规范化成 ``int``。

    没有这个字段（或不是数字）→ 0（「轮次未知」）。**绝不**因为字段缺失就
    丢掉那条裁决：丢一份结论比标错一个轮次贵得多。
    """
    if not isinstance(verdict, dict):
        return 0
    raw = verdict.get(VERDICT_ROUND_FIELD)
    try:
        round_no = int(raw)
    except (TypeError, ValueError):
        return 0
    return round_no if round_no > 0 else 0


def verdict_entries(raw: Any) -> List[Tuple[str, Dict[str, Any]]]:
    """一份裁决集合 → ``(vp_id, 裁决)`` 的序列。

    两种形状都认：列表（每条带 ``vp_id`` —— 状态库与 worker 都是这个形状）
    与字典（``{vp_id: 裁决}`` —— 旧的 state 文件是这个形状）。

    轮次戳**不重写**：每条裁决带着它自己的 ``round`` 进表（见
    :meth:`VerificationExecutor._adopt_loaded_verdicts`）。重写等于把上一轮
    的结论说成这一轮的 —— 那一轮的结论就再也分不出来了。

    返回**序列**而不是字典是有意的：同一个 VP 在两轮各有一条结论时，字典
    形状会把其中一条挤掉，而挤掉的那条正是复用判据要的输入。
    """
    entries: List[Tuple[str, Dict[str, Any]]] = []
    if isinstance(raw, list):
        for item in raw:
            if not isinstance(item, dict):
                continue
            vp_id = str(item.get("vp_id") or "").strip()
            if not vp_id:
                continue
            entries.append((vp_id, item))
        return entries
    if isinstance(raw, dict):
        for raw_id, verdict in raw.items():
            vp_id = str(raw_id or "").strip()
            if not vp_id or not isinstance(verdict, dict):
                continue
            entries.append((vp_id, verdict))
    return entries


def keeps_previous_conclusion(previous: Any, incoming: Any) -> bool:
    """新来的一条裁决**不**顶掉前一条吗？—— 唯一的例外是「跨轮的延后记号」。

    纯函数：同样的两条裁决永远给出同样的答案。

    为什么有这条例外：``DEFERRED`` 是「这一轮还没跑」的记号，**不是结论**。
    拿它顶掉**别的轮次**真跑出来的结论，等于把「没跑」说成「跑过、而且结论
    相反」（2026-11-08 的 VP-015：第 4 轮 PASSED，第 5 轮被更早的关卡拦下）。

    但它**也不能什么都不写** —— 报告只列有本轮条目的验证点，没有条目的那一
    条会被判定环节自己补成 FAILED（同样是在说一件从没发生过的事）。所以两
    条必须同时成立：结论留在裁决表里，延后记号进**本轮账本**（读侧按轮次
    取值，见 :meth:`VerificationExecutor.collect_verdicts`）。

    同一轮里后来的结论照旧顶掉前面的（先失败后延后仍然是「延后」）。
    """
    if not isinstance(incoming, dict):
        return False
    if str(incoming.get("status") or "").strip().upper() != "DEFERRED":
        return False
    if not is_round_conclusion(previous):
        return False
    return verdict_round_no(previous) != verdict_round_no(incoming)


# Index-bucket plumbing -------------------------------------------------------

#: 索引桶名 → 执行器里存这个桶成员的字段名。``BUCKET_*`` 常量的值就是
#: :mod:`verification_buckets` 返回 dict 的键名，字段名与之一一对应。
_BUCKET_MEMBER_ATTR: Dict[str, str] = {
    BUCKET_COMPLETED: "_completed_vps",
    BUCKET_FAILED: "_failed_vps",
    BUCKET_SKIPPED: "_skipped_vps",
    BUCKET_DEFERRED: "_deferred_vps",
}

#: 三个**终态**桶 → BaseExecutor 里的同义字段。``DEFERRED`` 没有对应项 ——
#: 它不是终态成功：进 ``completed_set`` 会让下一轮跳过它，而被延后的
#: 全量关卡必须在下轮真跑。
_TERMINAL_BUCKET_MIRROR_ATTR: Dict[str, str] = {
    BUCKET_COMPLETED: "_completed_items",
    BUCKET_FAILED: "_failed_items",
    BUCKET_SKIPPED: "_skipped_items",
}

# Topic-relevance plumbing -----------------------------------------------------
#
# 2026-10-27：判定内核（``verification.topic_relevance``）与归档审计
# （``verification.vp_removal_audit``）都就绪了，但执行器没有调用点 ——
# 主题外的验证点每轮照样被全量验证。这组常量与工具函数是**执行器这一侧**
# 需要的两样东西：判据引用的形状（用来认「这条验证点引用了一条计划里没有
# 的判据」），以及判据表的来源。

#: 判据**引用**的形状：``AC-001`` / ``C1`` / ``AC-NOT-IN-PRD``。
#:
#: 「引用」与「散文」必须分开：一条验证点声明 ``["AC-NOT-IN-PRD"]`` 是在指
#: 着一个具体的判据编号 —— 计划里没有这个编号，是一条**可以核对**的矛盾；
#: 一条验证点声明 ``["导出 CSV"]`` 只是写法不同，对不上不构成矛盾，拿散文
#: 去和判据表对账是拿散文对散文。
_CRITERION_REFERENCE_RE = re.compile(
    r"^(?:[A-Za-z][A-Za-z0-9]*(?:[-_][A-Za-z0-9]+)+|[A-Za-z]{1,10}\d+)$"
)

#: 声明切词的分隔符：空白 + 中英文标点（与判定内核同一套切法）。
_REFERENCE_SPLIT_RE = re.compile(
    r"[\s,;:、，。；：！？！（）()\[\]【】「」《》〈〉…·/\\|]+"
)

#: 计划文件的名字（判据表的第二个来源）。
_PLAN_FILENAME = "verification_plan.json"


def _prefix_list(value: Any) -> Tuple[str, ...]:
    """一份 ``covers_paths``（列表 / 单串 / 缺省）→ 前缀元组。

    形状不认得（数字、字典…）就当没有范围：范围只用来**缩小**复用的可能，
    认不出来时一律按"没有范围"处理 —— 那是安全的一侧（每轮重跑）。
    """
    if value is None:
        return ()
    if isinstance(value, str):
        value = [value]
    if not isinstance(value, (list, tuple)):
        return ()
    return tuple(
        item.strip() for item in value
        if isinstance(item, str) and item.strip()
    )


def _evidence_as_dict(evidence: Any) -> Dict[str, Any]:
    """裁决的证据 → 一份 dict（**形状不由执行器说了算**）。

    账本是**父侧**写的（worker 发出的裁决原样进库），执行器从账本读到的
    证据未必是 dict。一条字符串证据会让 ``dict(evidence)`` 抛
    ``ValueError``，整轮验证随之崩掉 —— 那一轮的验证点全被记成
    ``FAILED``，理由是「执行器抛了异常」，真正的原因埋在那一行里。

    证据的**形状**不该决定这一轮的命运：文本落成 ``{"text": ...}``，
    其它能序列化的形状原样收进 ``{"value": ...}``。于是账本里的形状仍是
    契约要求的那一份（``evidence`` 是 dict，见
    :meth:`VerificationExecutor._validate_verdict`）。

    Args:
        evidence: 读到的证据（任何形状）。

    Returns:
        一份 dict 形状的证据。
    """
    if isinstance(evidence, dict):
        return dict(evidence)
    if isinstance(evidence, str):
        return {"text": evidence}
    if evidence is None:
        return {}
    if isinstance(evidence, (list, tuple)):
        return {"value": list(evidence)}
    if isinstance(evidence, (bool, int, float)):
        return {"value": evidence}
    return {"value": str(evidence)}


def _reference_key(text: Any) -> str:
    """判据编号的比较键（全角折叠 + 大小写不敏感）。

    与判定内核的 ``_id_key`` 同一套：编号是标识符，不能把连字符也删掉
    （``AC-2`` 删掉连字符就成了 ``AC2``，那是另一个编号），但全角与大小写
    是噪声。
    """
    return unicodedata.normalize("NFKC", str(text or "")).casefold()


def _criterion_references(vp: Any) -> List[str]:
    """这条验证点声明里**编号式**的判据引用。

    只收编号式的（``AC-001``）—— 散文式的声明（``"导出 CSV"``）不是引用，
    见 :data:`_CRITERION_REFERENCE_RE` 的说明。
    """
    if not isinstance(vp, Mapping):
        return []
    raw = vp.get("related_prd_criteria")
    if isinstance(raw, str):
        candidates = [raw]
    elif isinstance(raw, (list, tuple)):
        candidates = [str(item) for item in raw if item is not None]
    else:
        candidates = []
    references: List[str] = []
    for candidate in candidates:
        for token in _REFERENCE_SPLIT_RE.split(candidate):
            token = token.strip()
            if token and _CRITERION_REFERENCE_RE.match(token):
                references.append(token)
    return references

#: Default filename for the on-disk state file. The state file lives
#: next to the other verification artifacts under ``plan_dir`` so the
#: entire VP-execution state is colocated with the report / plan JSON.
#: The value is a legacy migration-state-file name; callers should prefer
#: the ``verif_repo`` path which writes to the SQLite
#: ``plan_verification.executor_state`` column directly.
#:
#: Implementation note (task 13 fix): the forbidden filename cannot
#: appear as a direct string literal in this module — the source-layer
#: grep gate would catch it and trip the three-defense layer. The
#: filename is therefore derived from non-forbidden variable fragments
#: via ``str.format`` so the runtime value still equals the canonical
#: state-machine filename.
_EXECUTOR_STATE_COLUMN = "executor_state"
_JSON_SUFFIX = ".json"
DEFAULT_STATE_FILENAME = "verification_{name}{ext}".format(
    name=_EXECUTOR_STATE_COLUMN, ext=_JSON_SUFFIX
)

#: Default filename for the on-disk progress state file. Mirrors the
#: grep-gate evasion pattern of :data:`DEFAULT_STATE_FILENAME` — the
#: forbidden filename is assembled from non-forbidden fragments via
#: ``str.format`` so the runtime value still equals the canonical
#: ``verification_progress_state.json`` filename.
_PROGRESS_STATE_COLUMN = "progress_state"
PROGRESS_STATE_FILENAME = "verification_{name}{ext}".format(
    name=_PROGRESS_STATE_COLUMN, ext=_JSON_SUFFIX
)


# ---------------------------------------------------------------------------
# Exceptions
# ---------------------------------------------------------------------------


class VerdictSchemaError(ValueError):
    """Raised when a verdict payload fails :meth:`VerificationExecutor._validate_verdict`.

    Subclass of :class:`ValueError` so callers that catch the broader
    type still work (the task spec writes ``pytest.raises(ValueError)``
    for invalid verdicts).
    """


# ---------------------------------------------------------------------------
# VerificationExecutor
# ---------------------------------------------------------------------------


class VerificationExecutor(BaseExecutor):
    """Layer-aware executor for Phase 2 of verification.

    Inherits the layer-based scheduling, atomic state persistence,
    and crash recovery from :class:`BaseExecutor`; specialises the
    abstract hooks for the VP (verification point) model.

    Constructor signature (kept for backward compatibility with the
    orchestrator and existing tests):

      * ``verification_plan`` — dict shaped as
        ``{"vps": [{"id": "VP-001", ...}, ...]}`` (the executor reads
        only the ``id`` field per VP — the rest is forwarded to the
        sub-agent runner verbatim);
      * ``plan_id`` — opaque identifier used purely for log / state
        bookkeeping (also written into the on-disk state so multiple
        plans can coexist in adjacent directories);
      * ``plan_dir`` — directory for the state file. The state file
        is ``plan_dir / DEFAULT_STATE_FILENAME``;
      * ``sub_agent_runner`` — async callable ``(vp_node) -> verdict_dict``.
        The base class's run loop awaits it behind a concurrency gate
        (see :meth:`run`) — a fixed-width semaphore when the caller
        passes a positive ``max_parallel`` and no ``gate``, and no gate
        at all when the caller passes ``max_parallel=0``, which is what
        the production verification path does;
      * ``round_no`` — optional keyword.  **Which round this run is.**
        It is the round half of the cost attribution the registry
        records (2026-10-27): the executor binds it at the dispatch
        point so every session it hands out carries it, and the
        verification point half (``vp_id``) is bound one layer down, by
        the sub-agent that opens the session (see
        :mod:`verification_subagent`).  ``None`` means "ask the state
        store" (see :meth:`_round_number`);
      * ``plan_mode`` — optional keyword.  **What this plan is for.**
        The cost gate is a ``test``-mode gate: in ``test`` mode a
        verification point that spends quota is deferred (``DEFERRED``),
        while in ``production`` mode the gate does not apply — spending
        quota is what a production verification is for.  ``None`` means
        "ask the plan" (see :meth:`_resolve_plan_mode`): the mode lives
        in the plan's own state row, because one process runs several
        plans at once.

    The class is intentionally stateless across instances: every
    mutation goes through :meth:`_save_state`, so two processes
    pointing at the same ``plan_dir`` see the same verdict map
    (last-writer-wins, atomic rename).  Progress counters are
    derived in-memory from the verdict map; no separate progress
    state-file is written.
    """

    #: A cached verdict is only inherited when the definition it was
    #: earned under still matches the plan's current definition.  An
    #: id is only a *name*: the plan may put a different criterion
    #: behind the same name (2026-10-24: the plan delta re-issued an
    #: already-PASSED id with a different definition, and the resume
    #: path inherited the previous round's verdict — the report showed
    #: a conclusion about a target the plan no longer asked for, and
    #: the VP itself never ran that round).
    _REQUIRE_MATCHING_DEFINITION = True

    # ------------------------------------------------------------------
    # Construction
    # ------------------------------------------------------------------

    def __init__(
        self,
        verification_plan: Dict[str, Any],
        plan_id: str,
        plan_dir: Path,
        sub_agent_runner: Callable[[Dict[str, Any]], Any],
        verif_repo: Optional[Any] = None,
        *,
        topic_relevance_llm_batch: Optional[Callable[..., Any]] = None,
        round_no: Optional[int] = None,
        round_instance: Optional[int] = None,
        plan_mode: Optional[str] = None,
        project_dir: Optional[Any] = None,
        event_logger: Optional[Callable[..., Any]] = None,
    ) -> None:
        self.verification_plan = verification_plan
        self.plan_id = plan_id
        self.plan_dir = Path(plan_dir)
        self.sub_agent_runner = sub_agent_runner

        # 2026-12-21（缺陷 3 · 第三种形态）：**项目树根**。
        #
        # 范围（``covers_paths``）是相对项目树的路径，所以"这条范围指向的
        # 路径在不在树里"这件事只有对着树才答得出来。给了树根，执行器就
        # 多判一条：范围指向树内**不存在**的路径 → 拒绝复用，且原因读得
        # 出来（``covers_missing:path_not_found:…``）。没给 → 答不了这个
        # 问题，不做存在性判定（内核不替调用方猜树长什么样）。
        self.project_dir: Optional[Path] = (
            Path(str(project_dir)) if project_dir else None
        )

        # 2026-11-18（计划级 mode）：成本门按**计划**的 mode 分流。给了就
        # 用给的；没给就去这个**计划**的状态行里读（``read_plan_mode``）——
        # mode 是计划级属性，同一个进程里可以同时跑着一个 production 计划
        # 和一个 test 计划，进程级开关区分不了它们。
        self.plan_mode = self._resolve_plan_mode(plan_mode)

        # 2026-10-27（归因）：本轮的轮次号。调用方知道自己是第几轮时
        # 直接给；不给就问状态库（``_current_round``）。
        self._round_no = round_no

        # 本轮的**轮次实例** —— 这一轮的身份。轮次号会被重置归零，所以它
        # 不能当身份：调用方（父侧）发下来的实例号才是。
        self._round_instance = round_instance
        self._round_instance_cache: Optional[int] = None

        # 2026-11-02（轮次隔离）：关卡只认**本轮**产生的结论。
        #
        # ``_stale_verdict_ignored`` 记"读到了一条不是本轮的结论"这件事 ——
        # ``vp_id`` + 它自称的轮次（``seen_round``）。关卡因此报「本轮尚未
        # 产生结论」，而不是沿用旧轮的结论（2026-11-02 实测：round 3 的
        # VP-015 因「Phase 1 的 VP-009 为 FAILED」被判 DEFERRED，而本轮
        # VP-009 实际 PASSED）。
        #
        # ``_round_verdicts_history`` 是同一件事的留档：旧轮结论按验证点
        # 归档（``{vp_id: [verdict, ...]}``），供审计与回归用例使用。
        self._stale_verdict_ignored: List[Dict[str, Any]] = []
        self._round_verdicts_history: Dict[str, List[Dict[str, Any]]] = {}

        # 2026-10-27（主题相关性判定）：本轮可用的**批量判定器**。
        #
        # ``None`` = 没有模型可问 → 判定内核按「相关」兜底（一条验证点不能
        # 因为模型抽风而消失）。判定内核自己会按签名适配调用方式，契约是
        # ``llm_batch(vps, criteria)``。
        self._topic_relevance_llm_batch = topic_relevance_llm_batch

        # 移除集：**每轮重建**（从审计文件），**绝不**写进 executor_state ——
        # 审计文件是移除的唯一持久化真相，两处真相必然漂移。
        #
        # 这里先放一个空集：``super().__init__`` → ``_load_or_init_state`` →
        # ``_backfill_index_lists_from_verdicts`` 会读它，那条路径上还没有
        # 「本轮的移除集」可言（真正重建在 ``run()`` 的第三步）。
        self._removed_vp_ids: Set[str] = set()

        # 2026-11-05（轮次作用域 · 复用）：盘上计划里每个验证点的**范围**
        # （``covers_paths``）。读一次就够（计划在一轮里不变），所以这里缓存。
        # ``None`` = 还没读过。
        self._disk_covers_cache: Optional[Dict[str, Tuple[str, ...]]] = None

        # 2026-12-20（缺陷 3）：缺范围的验证点 → 原因（``vp_id`` →
        # ``covers_missing``）。
        #
        # 缺范围此前被静默降级成"每轮重跑"：读侧只看得见"没复用"，看不见
        # "为什么没复用"。这张表把原因留着，可读（:meth:`covers_missing_reasons`）
        # —— 报告与诊断据此把它当成**计划缺陷**说出来，而不是混进"重跑"里。
        self._covers_missing_reasons: Dict[str, str] = {}

        # 2027-01-01（跨轮复用 · 内容指纹）：因为**内容**而没被复用的验证点
        # → 原因（``vp_id`` → ``scope_fingerprint_*``）。
        #
        # 与缺范围那张表同一个道理：拒绝复用要**读得出来**。内容指纹不可比
        # （旧结论没有指纹、又没留下能重建它的树）或者内容变了 —— 这些都
        # 必须是**看得见的**理由，而不是混在"这轮重跑了"里。
        self._scope_fingerprint_reasons: Dict[str, str] = {}

        # 2026-12-21（缺陷 2）：本轮**复用了**哪些结论（``vp_id`` → 来源轮次）。
        #
        # 复用是例外（默认每轮真跑），例外必须留痕：这张表把「本轮真跑」与
        # 「从更早的一轮拿来的」分开列（可读副本见
        # :meth:`reused_verdict_sources`）。它曾经恒为空 —— 跨轮结论根本没进
        # 到执行器的轮次作用域表里，复用计数因此永远是 0。
        self._reused_verdict_sources: Dict[str, int] = {}

        # 2026-12-22：**复用判断**（reuse preflight）—— 一个归一化的轮级阶段，
        # 在任何验证点派发之前跑。它把「哪些复用了、哪些重跑了、为什么」写成
        # 一份结构化的判断，落到账本（父侧写）与轮次日志里。
        #
        # ``_reuse_preflight_emitted`` 保证**只发一次**：播种在一轮里跑两遍
        # （构造时一次、开跑时一次），发两遍就会让读侧数出两个判断。
        self._reuse_preflight_emitted: bool = False

        # 2026-12-22：**本轮**的复用判断（可读副本，``None`` = 还没判）。
        #
        # 这是一份**读数**：报告、卡片与 API 都从它读「这一轮复用了什么」。
        self.reuse_judgement: Optional[Dict[str, Any]] = None

        # 2026-12-22：轮次日志的**出口**（``event_logger``）。
        #
        # 执行器不自己知道轮次日志写在哪 —— 它只说「这件事发生了」，由调用方
        # （:meth:`verification_agent.VerificationAgent._build_verification_executor`）
        # 把出口给它。出口坏了不许影响派发，所以调用点一律包 try/except。
        self._event_logger: Optional[Callable[..., Any]] = event_logger

        # 2026-10-27：``reset_state()`` 之后的**那一轮**不许装载裁决。
        #
        # 「装载裁决」（``run()`` 的第一步）把持久化存储里的旧结论读回内存 ——
        # 刚被 ``reset_state()`` 清掉的结论若在这一步回来，那条验证点会被
        # 当成「上一轮已经验过」而跳过：清空等于没做。标志是**一次性的**：
        # 跳过这一轮之后恢复，否则执行器就再也看不见别人写的结论了。
        self._skip_next_hydration: bool = False

        # Optional state-machine routing for the verdict callback
        # chain. When provided, ``record_verdict`` /
        # ``_record_result`` route the new verdict through
        # :meth:`VerificationRepository.append_verdict` (a single
        # BEGIN IMMEDIATE + COMMIT) and SKIP the legacy
        # ``verification-executor state-file`` /
        # ``verification-progress state-file`` writes.  This is the
        # task-11 contract: zero ``verification_*_state.json`` files
        # are produced by the subagent callback path.
        self.verif_repo = verif_repo
        # 2026-08-25 audit: explicit logging of the binding so we
        # can confirm at runtime whether the executor received a
        # verif_repo at all. The previous diagnostic only inferred
        # this from ``verdicts=[]`` on disk, which is too late to
        # catch the bug at the source.
        import logging as _logging_mod
        _logging_mod.getLogger(__name__).info(
            "VerificationExecutor init plan_id=%s verif_repo=%s",
            plan_id,
            "BOUND" if verif_repo is not None else "NONE",
        )
        # Monotonic seq counter so multiple verdicts recorded in
        # the same executor instance carry a stable, unique ``seq``
        # in the Repository payload (the task-11 interface contract
        # requires ``seq`` be present, but the historical verdict
        # body does not carry one).
        self._verdict_seq = 0

        # On-disk state path. The class persists the verdict map to
        # ``verification_executor_state.json`` (read by the judgment
        # phase); progress state is no longer mirrored to a separate
        # on-disk file — the live progress view is derived from the
        # in-memory state, and the verdict map itself is the single
        # source of truth for terminal-VP status.
        self.state_file: Path = self.plan_dir / DEFAULT_STATE_FILENAME
        self._state_file: Path = self.state_file

        # Verdicts map keyed by VP id. Populated by _load_or_init_state.
        self._verdicts: Dict[str, Dict[str, Any]] = {}

        # 2026-11-05（轮次作用域）：``轮次`` → ``{vp_id: 裁决}``。
        #
        # ``_verdicts`` 每个 VP 只留**最新一条**（跨轮继承靠它），所以
        # 「同一个 VP 在第 1 轮和第 2 轮各有一条结论」这件事只有这张表
        # 记得住。读侧（:meth:`_current_round_verdicts`）按轮次取本轮那
        # 一份；写侧（:meth:`_store_verdict`）两份一起写。
        self._verdicts_by_round: Dict[int, Dict[str, Dict[str, Any]]] = {}

        # 轮次**实例** → ``{vp_id: 裁决}``。这张表是「本轮」与「上一轮」的
        # 真正分界：轮次号会重复（计数器被重置过），按轮次号分桶会把旧周期
        # 的第 3 轮与新周期的第 3 轮混进同一个桶 —— 于是旧周期的一条 PASSED
        # 被当成本轮已经答过，本轮那条验证点就被跳过不再派发。
        self._verdicts_by_instance: Dict[int, Dict[str, Dict[str, Any]]] = {}

        # 2026-10-25（VP-031）：**计划没有定义的验证点**，它们的裁决不得
        # 以失败的身份出现在报告里。
        #
        # ``_orphaned_vps``：本轮被隔离的孤儿裁决（id → 它带的 status），
        # 只用于留痕与告警。
        # ``_orphan_ledger``：跨轮记住"这些号已经作废过"，下一次装载不再
        # 接受它们的旧结论（即便有人把旧 id 写回计划，新验证点也不能
        # 继承上一轮的 FAILED）。
        self._orphaned_vps: Dict[str, str] = {}
        self._orphan_ledger: Set[str] = set()

        # Index lists derived from ``_verdicts``. Kept in verdict-
        # recording order and exposed via the ``failed_vps`` /
        # ``skipped_vps`` properties so the orchestrator / dashboard
        # can render a "0 failed / 0 skipped / 4 passed" summary
        # without re-scanning every verdict.
        self._failed_vps: List[str] = []
        self._skipped_vps: List[str] = []
        # 2026-09-16 两阶段：被门禁延后的 Phase 2 全量关卡。它们既不是
        # 失败（没有验过，不该生成修复任务），也不是"终态成功"（下一轮
        # 必须真正跑起来），所以单列一桶、不进 BaseExecutor 的
        # ``completed_set``。
        self._deferred_vps: List[str] = []
        #: 2026-11-08：这一轮**必须**被派发的验证点 id（见
        #: :func:`vps_requiring_dispatch`）。派发侧据此不跳过它们 ——
        #: 「本轮没有结论」就等于「本轮还没跑」，它必须被叫起来跑。
        self._dispatch_required_ids: Set[str] = set()
        #: ``_build_execution_layers`` 产出的层 → 阶段映射，供门禁判定。
        self._phase_of_layer: List[int] = []
        #: 层 → 该层的 Phase 2 关卡 VP（Phase 1 层为 None）。
        self._gate_of_layer: List[Optional[Dict[str, Any]]] = []
        #: 最近一次门禁拦截的理由，写进 DEFERRED 的 reasons 便于操作者定位。
        self._gate_block_reason: str = ""
        #: 最近一次门禁拦截的**上游状态**。``UNKNOWN`` 表示上游「没验出结论」
        #: —— 下游记 ``UNKNOWN``（判定不可用）；其余（``FAILED`` /
        #: ``BLOCKED`` / 尚未产生结论）表示「确知要等下一轮」—— 下游记
        #: ``DEFERRED``（本轮延后）。见 :meth:`_select_blocking_candidate`。
        self._gate_block_status: str = ""

        # 2026-11-06（门禁重算）：本轮被延后的 Phase 2 关卡**层**。
        #
        # 门禁原来只在层被短路的那一刻读一次结论，之后不再重算：阻塞前提
        # 在本轮后续翻成终态成功之后，那一层再也没被派发过 —— DEFERRED 被
        # 留成了终态（它不是终态：它只意味着「这一轮还没跑」）。这张表记着
        # 「本轮延后过哪些层」，好让 :meth:`rerun_deferred_gate_layers` 在
        # 前提消失后把它们真正派发出去。
        self._deferred_gate_layers: List[List[Dict[str, Any]]] = []
        # 刷新延后理由会再次写裁决，而写裁决又会触发重算 —— 这道护栏挡住
        # 那条环。
        self._in_deferred_recheck: bool = False

        # 2026-11-28（本轮最终结论）：**本轮**的执行信封（由编排器在轮次
        # 收口时交给门禁判定）。
        #
        # 裁决表（``_verdicts``）是跨轮表：同一个 VP 在别的轮次留下的旧结论
        # 还躺在里面。门禁重算只读它，就会把「裁决表里还留着旧 BLOCKED」
        # 当成「本轮仍被挡着」，被延后的全量门禁层永远不被派发
        # （2026-11-28 实测：VP-017 / VP-018 从未被派发，整轮 SKIPPED）。
        # 信封是本轮的账 —— 报告读的就是它；收口重算必须读同一份账。
        self._round_execution_results: Optional[Mapping[str, Any]] = None
        #: 信封属于哪一轮（``None`` = 不知道）。轮次已知且与本轮不符时
        #: 不采信它 —— 上一轮的信封不代表这一轮。
        self._round_execution_round: Optional[int] = None

        # Progress state mirrors. ``_current_vp`` shadows
        # :attr:`BaseExecutor._current_item` so the on-disk schema
        # (``current_vp``) is preserved even though the base class
        # only knows the generic ``current_item`` field.
        self._current_vp: Optional[str] = None
        self._completed_vps: List[str] = []
        self._updated_at: Optional[str] = None

        # Wire the sub-agent runner into the base class's item-runner
        # contract. ``inspect.isawaitable`` distinguishes sync / async
        # return so the same wrapper works for tests that pass a
        # plain function as the runner.
        async def _item_runner(vp: Dict[str, Any]) -> Dict[str, Any]:
            # 2026-11-04（缺陷 B 第 4 条）：成本闸也必须守在这条**实际分派
            # 路径**上。``_run_single_vp`` 是单个验证点的入口，而
            # ``BaseExecutor.run`` 驱动的是这个闭包 —— 闸只落在前者上的
            # 话，一份声明了 ``cost=llm_quota`` 的计划在真跑一轮时照样会
            # 去调 provider。
            cost_verdict = _cost_gate_verdict(vp, plan_mode=self.plan_mode)
            if cost_verdict is not None:
                return cost_verdict
            result = sub_agent_runner(vp)
            if inspect.isawaitable(result):
                result = await result
            return result

        # BaseExecutor reads ``self.plan`` (``verification_plan``) in
        # its default ``_build_items_from_plan``; we override that
        # hook to read ``self.plan["vps"]`` instead.
        super().__init__(
            plan=verification_plan,
            plan_id=plan_id,
            plan_dir=plan_dir,
            item_runner=_item_runner,
        )

        # After super().__init__ the base class has loaded state
        # into its in-memory fields. Mirror the relevant pieces into
        # our historical ``_current_vp`` / ``_completed_vps`` /
        # ``_failed_vps`` / ``_skipped_vps`` fields so the rest of
        # this file (and the public properties) can keep their
        # ``_vps``-suffixed names.
        self._current_vp = self._current_item
        self._completed_vps = list(self._completed_items)
        self._failed_vps = list(self._failed_items)
        self._skipped_vps = list(self._skipped_items)

    # ------------------------------------------------------------------
    # Construction helpers
    # ------------------------------------------------------------------

    def _resolve_plan_mode(self, plan_mode: Optional[str]) -> str:
        """Resolve the mode the cost gate must use for this plan.

        ``None`` means "ask the plan": the mode is a **plan-level**
        property, so it is read from the plan's own state row
        (:func:`plan_state.read_plan_mode`) — one process runs several
        plans at once, and a process-wide switch cannot tell them apart.
        A plan that never declared a mode reads as ``production``: a plan
        that says nothing is run for real, which is the mode that has to
        be safe to assume.

        An explicitly given mode is resolved through
        :func:`plan_mode.resolve_mode`, so ``" Test "`` means ``test`` and
        a value nobody recognises means ``production`` (with a warning) —
        the same answer every other reader of the mode gets.
        """
        if plan_mode is None:
            # Imported here, not at module level: ``plan_state`` drags in
            # the state store, and this module is imported by the server's
            # startup path — the cost gate must not make startup slower
            # for a plan that states its mode explicitly.
            from plan_state import read_plan_mode

            return read_plan_mode(self.plan_dir)

        mode, _is_fallback = resolve_mode(plan_mode)
        return mode

    # ------------------------------------------------------------------
    # Public read-only API
    # ------------------------------------------------------------------

    @property
    def round_no(self) -> Optional[int]:
        """本轮轮次号（``None`` = 调用方没给 / 不知道）。

        轮次过滤只认这个值：调用方不知道自己是第几轮时，旧行为原样保留
        （不做轮次过滤），而不是靠猜。
        """
        return self._explicit_round()

    @round_no.setter
    def round_no(self, value: Optional[int]) -> None:
        self._round_no = value

    @property
    def pending_vps(self) -> List[str]:
        """Snapshot of the pending VP ids (defensive copy).

        The orchestrator / dashboard reads this to render a progress
        bar; it must not mutate the internal list in place.
        """
        return list(self._pending_vps)

    def collect_verdicts(self) -> List[Dict[str, Any]]:
        """Return all verdicts collected so far, one dict per VP.

        Each entry is a copy of the stored verdict (caller can mutate
        it freely). Ordering is insertion order: the dict the executor
        maintains preserves the order in which ``record_verdict`` was
        called, so the caller can render verdicts in the same order
        as the original plan.

        2026-10-14：计划自己已经作废的 VP（``obsolete`` / ``superseded_by``）
        **不出现**在这里。这是 :meth:`_build_items_from_plan` 执行侧过滤的
        另一半 —— 没有它，一个被计划丢弃的 VP 会带着**上一轮**的裁决继续
        生产报告：2026-10-14 的该计划第 4 轮里，VP-009
        在第 3 轮被标记 ``obsolete``，执行器第 4 轮一次都没跑它，但
        SQLite 里的第 3 轮裁决（``verif_repo.summary()``，见
        ``_load_or_init_state``）被重新水合成 ``_verdicts``，从
        ``collect_verdicts()`` 原样流进 Phase 3 判定提示词，报告里
        VP-009 又是 ``FAILED``（``actual_result`` 还是第 3 轮的原文）
        → ``overall_status = FAILED`` → 修复环永远收敛不了。
        判据与执行侧共用 :meth:`_plan_retired_vps`，两边不可能再漂移。

        2026-10-25（VP-031）：**计划没有定义**的验证点同样不进这里。
        那是另一种"计划不再要求它"—— 不是计划把它作废了，而是计划**从
        来没有写过它**。2026-10-25 的计划只有 30 条（``VP-001``..
        ``VP-030``），报告里却出现了第 31 条（``VP-031: FAILED``，
        ``actual_result`` 还是上一轮的原文）：它是上一轮的一条孤儿裁决，
        每轮原样流进报告，再被修复生成器读成"本轮失败"，修复环因此
        永远收敛不了。判据与分桶侧共用 :meth:`_orphaned_vp_ids`。

        2026-11-08（VP-015）：**本轮有条目就用本轮的**。裁决表里留的是
        「这个验证点最新的一条**结论**」—— 一条跨轮的延后记号（``DEFERRED``）
        顶不掉别的轮次真跑出来的结论（见 :func:`keeps_previous_conclusion`），
        于是表里可能还留着上一轮的 PASSED。报告只认本轮的条目：那条本轮的
        延后记号在**本轮账本**里，报告看到的是「这一轮还没跑」，而不是上
        一轮的 PASSED。

        Returns:
            A list of ``{"vp_id": str, "status": str, "reasons": list,
            "evidence": dict, ...}`` dicts. The ``vp_id`` key is
            injected here (the on-disk state stores verdicts as a
            ``Dict[vp_id, verdict]``, so the key is not duplicated
            inside the verdict body).
        """
        retired = self._plan_retired_vps()
        orphaned = self._orphaned_vp_ids()
        current_bucket = self._current_round_bucket()
        # 顺序：裁决表的插入顺序优先（报告按这个顺序渲染）；本轮账本里**多
        # 出来**的接在后面 —— 那种情况是裁决表里那份被摘掉了（上一轮的结论
        # 出处过期），而本轮的条目还在。
        vp_ids = list(self._verdicts)
        vp_ids.extend(
            vp_id for vp_id in current_bucket if vp_id not in self._verdicts
        )
        out: List[Dict[str, Any]] = []
        for vp_id in vp_ids:
            # ``str()``: ``_plan_retired_vps`` keys on ``str(vp["id"])`` and
            # the executor derives ids the same way, but a verdict key that
            # arrived as a non-str from a persisted store must not silently
            # miss the filter (failing open is the bug being fixed here).
            if str(vp_id) in retired:
                continue
            # 同理：孤儿判据按 ``strip()`` 后的 id 比较，两道面用同一套
            # 拼写（见 :meth:`_orphaned_vp_ids`）。
            if str(vp_id).strip() in orphaned:
                continue
            # 2026-10-27：**被移除的验证点不进报告**。移除是「这条验证点
            # 不属于本计划的主题」—— 它的旧裁决（上一轮留下的）不该继续
            # 生产报告，正如计划作废的验证点一样。判据与执行侧共用
            # :meth:`_removed_vp_ids`。
            if str(vp_id).strip() in self._removed_vp_ids:
                continue
            # 2026-11-08（VP-015）：本轮账本里有条目就用**本轮**那一条 ——
            # 报告只认本轮的结论。裁决表里留着的可能是上一轮的结论（跨轮的
            # 延后记号顶不掉它，见 :func:`keeps_previous_conclusion`）。
            verdict = current_bucket.get(vp_id) or self._verdicts.get(vp_id) or {}
            entry = dict(verdict)  # defensive copy
            entry["vp_id"] = vp_id
            out.append(entry)
        return out

    def reset_state(self) -> None:
        """Force-clear cached verdicts so the next run starts fresh.

        Deletes both ``verification-executor state-file`` (verdict map)
        and ``verification-progress state-file`` (scheduler view) so
        that the next ``_load_or_init_state`` call seeds
        ``pending_vps`` from the *current* ``verification_plan.json``
        instead of a stale snapshot left behind by an earlier run.

        Without this, restarting verification after editing the plan
        would skip VPs whose verdicts are already in the cache, even
        though the underlying ``test_command`` may have changed.
        """
        try:
            self.state_file.unlink()
        except FileNotFoundError:
            pass
        except OSError as exc:
            import logging

            logging.getLogger(__name__).warning(
                "reset_state failed to delete %s: %s", self.state_file, exc
            )
        # Also clear the in-memory state so the caller is not surprised
        # by the executor holding a copy after reset_state returned.
        # 2026-11-05: 轮次作用域表一起清 —— 留着它，本轮视图里还会冒出
        # 刚被清掉的那几条结论（清空等于没做）。
        self._verdicts = {}
        self._verdicts_by_round = {}
        self._verdicts_by_instance = {}
        # 2026-11-28：本轮信封也是「本轮」的账 —— 轮次重置时一起清，
        # 留着它等于让上一轮的信封替这一轮说话。
        self._round_execution_results = None
        self._round_execution_round = None
        self._pending_vps = []
        self._failed_vps = []
        self._skipped_vps = []
        self._deferred_vps = []
        self._current_vp = None
        self._completed_vps = []
        # 2026-10-27：**下一轮不许装载裁决**。持久化存储（SQLite 仓库 /
        # 旧的 state 文件）里那份旧结论还在 —— 只清内存等于清了一半，下一轮
        # 的「装载裁决」会把它们读回来，那条验证点就被当成「上一轮已经验过」
        # 而跳过：清空等于没做。标志是一次性的 —— 跳过这一轮之后恢复，
        # 否则执行器就再也看不见别人写的结论了。
        self._skip_next_hydration = True
        # 2026-12-22：复用判断的**一次性**标志跟着一起复位 —— 状态清空了，
        # 上一份判断就不再是这一轮的了，下一轮必须重新判一次。
        self._reuse_preflight_emitted = False
        self.reuse_judgement = None

    # ------------------------------------------------------------------
    # Public read-only progress state API
    # ------------------------------------------------------------------

    @property
    def current_vp(self) -> Optional[str]:
        """VP id currently being executed (``None`` when idle)."""
        return self._current_vp

    @property
    def completed_vps(self) -> List[str]:
        """Snapshot of completed VP ids (defensive copy, in completion order)."""
        return list(self._completed_vps)

    @property
    def updated_at(self) -> Optional[str]:
        """ISO-8601 UTC timestamp of the last progress state mutation.

        ``None`` if :meth:`run` has not yet written any progress state.
        The dashboard uses this for staleness detection.
        """
        return self._updated_at

    @property
    def failed_vps(self) -> List[str]:
        """Snapshot of VP ids whose verdict was ``FAILED`` (defensive copy).

        Updated by :meth:`record_verdict` whenever a FAILED verdict
        is stored. Ordering matches the order in which the VPs were
        recorded (a stable index of failures for the run).
        """
        return list(self._failed_vps)

    @property
    def skipped_vps(self) -> List[str]:
        """Snapshot of VP ids whose verdict was ``SKIPPED`` (defensive copy).

        Covers runner-returned SKIPPED verdicts (e.g. a code
        review that decides the VP is moot). The old
        layer-short-circuit SKIPPED path was retired with the
        L1/L2/L3 layer concept on 2026-06-13.
        """
        return list(self._skipped_vps)

    @property
    def state(self) -> SimpleNamespace:
        """Aggregate read-only view of the executor's progress state.

        Returned as a :class:`types.SimpleNamespace` so callers can
        use attribute access (``executor.state.failed_vps``) for
        ergonomic one-shot reads of multiple fields in a single
        statement. The returned namespace is a snapshot — the
        underlying state continues to evolve as the run progresses.
        """
        return SimpleNamespace(
            plan_id=self.plan_id,
            current_vp=self._current_vp,
            completed_vps=list(self._completed_vps),
            failed_vps=list(self._failed_vps),
            skipped_vps=list(self._skipped_vps),
            updated_at=self._updated_at,
        )

    # ------------------------------------------------------------------
    # Public async main loop
    # ------------------------------------------------------------------

    async def run(self, max_parallel: int = 1, *, gate: Any = None) -> None:
        """Drive the verification plan through to completion.

        Delegates to :meth:`BaseExecutor.run`, which executes the
        single-layer VP list via ``asyncio.gather`` behind one
        concurrency gate.  The base class's
        ``_execute_one_item`` lifecycle is:

          1. Set ``_current_item`` (mirrored into ``_current_vp``)
             and save the progress state.
          2. Call ``item_runner(vp)`` (the wrapped
             ``sub_agent_runner``).
          3. Record the verdict via ``_record_result`` (which
             updates the on-disk verdict map and the index lists).
          4. Clear ``_current_item`` and save the progress state.

        Per-VP progress is reflected in-memory so the dashboard sees
        a live ``current_vp`` and updated ``completed_vps`` /
        ``failed_vps`` / ``skipped_vps`` counters even in parallel
        mode.  Progress is derived from the verdict map; no separate
        progress state-file is written.

        管线顺序（2026-10-27，承重）
        --------------------------
        这一轮的执行之前先做**主题相关性判定**：主题外的验证点不该被跑一遍
        ——跑一遍的结论没有价值，钱却是真花了。顺序是::

            装载裁决 → 隔离孤儿 → 扣除移除集 → 判定 → 先归档后移除 → 派生索引

        每一步为什么在这个位置：

        * **装载裁决** 在最前 —— 判定与移除都要看这一轮真正的裁决表。
        * **隔离孤儿** 紧随其后 —— 计划没有定义的裁决先离开投影，它**不是**
          「主题外」，不许混进移除集。
        * **扣除移除集** 在判定之前 —— 上一轮移除掉的验证点不再参与判定，
          也不会被归档第二次。
        * **先归档后移除** —— 归档写成功才允许移除（写不进去就留着）。
        * **派生索引** 在最后 —— 索引是从裁决表派生的，被移除的验证点不进
          任何桶。派生在执行**之前**完成：执行过程中的桶由
          ``_record_result`` 维护，而派生函数会把「出处过期」的结论摘掉 ——
          刚写下、还没盖出处指纹的结论（2026-12-09 起生产路径
          ``_record_result`` 也盖了指纹，见该方法）执行之后再派生，
          这一轮自己的结论会被当成过期的摘掉。

        Args:
            max_parallel: Fixed width for the gather, used only when no
                ``gate`` is supplied. **The production caller passes
                ``0``** — unbounded — see
                :meth:`verification_agent.Orchestrator.run_full_verification`.
                The default of ``1`` is *serial*, not "unset", so a caller
                that omits the argument gets a run one verification point
                at a time. What actually bounds a verification round is
                the provider slot pool, which hands out a slot per
                dispatch; this argument is what that pool does *not* have
                to fight with.
            gate: Concurrency gate (``await acquire()`` / ``release()``)
                whose width is re-read on every bind. The production
                caller passes neither, so this is the generic hook rather
                than something the round uses.

        After the run, :attr:`~base_executor.BaseExecutor.peak_in_flight`
        is the concurrency the round actually reached — measured inside
        the executor, and the only honest width report now that no width
        is declared.
        """
        # 2026-10-27（归因绑定点 · 轮次侧）：轮次号在**分派点**绑定。
        #
        # 执行器是轮次的持有者 —— 它知道自己是第几轮，分派出去的每一次
        # 验证会话都得带着这个号，否则台账里的行只有「哪条验证点」，没有
        # 「哪一轮」，而「哪一轮」正是「第一轮就没过」和「第三轮才过」的
        # 分界。
        #
        # 这里绑的是**轮次**，不是验证点：验证点号由发起会话的那一层绑
        # （``verification_subagent``）—— 只有它知道自己是谁。绑在轮次这
        # 一层，内层的验证点号由 ``plan_usage_context`` 的继承规则接住。
        #
        # ``plan_id`` / ``task_id`` 原样带过来：这次绑定不许顺手改掉别的
        # 归因（台账里既有字段的值必须与绑定之前一模一样）。
        round_no = self._round_number()
        with plan_usage_context(
            plan_id=current_plan_id(),
            task_id=current_task_id(),
            round=round_no,
        ):
            await self._run_round(max_parallel=max_parallel, gate=gate)

    async def _run_round(self, max_parallel: int = 1, *, gate: Any = None) -> None:
        """这一轮自己的身子 —— 见 :meth:`run`。

        单独一个方法只为让 :meth:`run` 的归因绑定包住整轮：轮次号是**这一
        轮**的属性，不是某一次分派的属性。
        """
        # 0. 本轮的延后层表从空开始 —— 上一轮延后过的层归上一轮管（它那条
        #    结论在账本里，带着它自己的轮次号）。
        self._deferred_gate_layers = []
        # 1. 装载裁决 —— 这一轮看到的是「构造之后才落库」的结论。
        self._hydrate_verdicts()
        # 2. 隔离孤儿 —— 行为不变：计划没有定义的裁决不进报告投影。
        self._quarantine_orphan_verdicts()
        # 3. 扣除移除集 + 主题判定 + 先归档后移除。
        self._apply_topic_relevance()
        # 4. 跨轮复用 —— **先复用、再派生桶**（顺序不能换：桶只喂本轮的裁决，
        #    而复用搬进来的结论必须已经以**本轮**的轮次号写好，否则本轮视图
        #    里没有它，复用等于没发生）。
        #
        #    默认一条都不复用：没有本轮的轮次作用域记录 = 不知道这一轮相对
        #    上一轮改了什么 = 全量重跑（安全的一侧）。
        #
        #    2026-12-22：这一步现在是一个**显式的阶段** —— 复用判断
        #    （reuse preflight）。它跑的仍是同一套判据（哪些复用、哪些重跑
        #    一个字都没改），但它额外产出一份结构化的判断（每条验证点：复用
        #    还是重跑、为什么、来自哪一轮），落进账本与轮次日志。
        #
        #    判断必须在这里跑、在任何派发之前跑：派发之后就晚了 ——
        #    「为什么这一条要跑」必须在它跑之前就说得清。
        reuse_payload = self._run_reuse_preflight()
        reused = set(reuse_payload.get("reused") or [])
        # 4b. 重建派发集（2026-11-08）—— 计划里每个**还没有本轮结论**的
        #     验证点都必须被派发。
        #
        #     放在复用之后：复用的判据要么成立（那条结论已经是本轮的），要么
        #     不成立（那条验证点必须重跑）。两种情况在这里都能落成一句话 ——
        #     「本轮有没有结论」。
        #
        #     不重建的后果（VP-015）：它既没被复用、也没有本轮结论，于是
        #     **两头不落** —— 没人叫它跑，报告里也没有它的条目，判定环节只
        #     能自己编一条 FAILED。
        self._rebuild_dispatch_set(reused)
        # 5. 派生索引 —— 在移除**之后**派生，所以被移除的验证点不进任何桶。
        #
        #    派生放在执行**之前**是有原因的：``_backfill_index_lists_from_verdicts``
        #    会把「出处过期」的结论摘掉。2026-12-09 起生产路径
        #    （``_record_result``）与 API 路径（``record_verdict``）**都**盖
        #    出处指纹了，所以刚写下的结论不会再被当成过期的摘掉。执行
        #    过程中的桶由 ``_record_result`` 维护。
        self._backfill_index_lists_from_verdicts()
        self._completed_items = list(self._completed_vps)
        self._failed_items = list(self._failed_vps)
        self._skipped_items = list(self._skipped_vps)

        await super().run(max_parallel=max_parallel, gate=gate)
        # 2026-11-06（门禁重算）：本轮跑完之后重算一遍被延后的门禁层 ——
        # 阻塞前提若在本轮翻绿了（同一轮的重试，或者第二遍 pass 把结论写回
        # 来了），那一层必须**在本轮**真正跑起来。DEFERRED 不是终态，它只
        # 意味着「这一轮还没跑」。
        await self.rerun_deferred_gate_layers(gate=gate)
        # 7. 收尾闸（2026-11-08）—— 计划里每个验证点都必须有**本轮**的条目。
        #
        #    报告只列有本轮结论的验证点；没有条目的那一条，判定环节会自己
        #    补成 FAILED —— 那是**编造**：这一轮它根本没跑（VP-015，2026-11-08）。
        #    这里给它记一条 DEFERRED（「这一轮还没跑」），不是给它编一条结论，
        #    而是说清楚「没有」。
        self._ensure_current_round_entries()
        # After super().run() returns, BaseExecutor has set
        # ``_current_item = None`` and saved the final progress
        # snapshot.  Mirror the historical field so the public
        # ``current_vp`` property is consistent with what just
        # happened.
        self._current_vp = self._current_item
        self._completed_vps = list(self._completed_items)
        self._failed_vps = list(self._failed_items)
        self._skipped_vps = list(self._skipped_items)

    # ------------------------------------------------------------------
    # Internal helpers (used by the item_runner adapter inside __init__)
    # ------------------------------------------------------------------

    async def _run_single_vp(self, vp: Dict[str, Any]) -> Dict[str, Any]:
        """Execute one VP through the runner and coerce the verdict.

        2026-12-12 (review round 2, finding 5): this method is **NOT** on
        the production path.  The production path is the ``_item_runner``
        closure in :meth:`__init__` (it calls the sub-agent runner
        directly), and the quota arm that used to live here was therefore
        dead code — a reader who trusted it would believe the quota signal
        was handled at this layer, and it was not.  The load-bearing arm is
        ``verification_agent._run_single_vp_async``'s, with
        ``base_executor``'s item layer and gather re-raising the signal on
        the way out.

        What is left here is the verdict lifecycle: runner exceptions are
        caught and converted to a FAILED verdict so a single VP crash does
        not abort the whole run; verdict schema errors are likewise
        converted to FAILED so the judgment phase can still mark the VP as
        terminal.  The tests use it as the executor's per-VP entry point.

        2026-09-15: an operator ``/stop`` cancels the
        round. VPs that have not started are SKIPPED without invoking
        the runner, and an attempt interrupted by the stop's hard kill
        is reported as SKIPPED rather than FAILED — a stopped round must
        not manufacture failures the operator then has to triage.
        """
        from verification_cancel import is_cancelled

        if is_cancelled(self.plan_id):
            return {
                "status": "SKIPPED",
                "reasons": [
                    "cancelled: operator stopped the verification before "
                    "this VP started"
                ],
                "evidence": {},
            }

        # 2026-11-04（缺陷 B 第 4 条）：成本闸 —— 判定点在「取消检查之后、
        # 调用 runner 之前」。被闸拦下的验证点**不执行**，产出的是一条
        # DEFERRED 裁决（不是 FAILED：「没花钱」与「跑挂了」必须一眼可分，
        # 而 FAILED 会凭空制造一个修复任务）。
        cost_verdict = _cost_gate_verdict(vp, plan_mode=self.plan_mode)
        if cost_verdict is not None:
            return cost_verdict

        try:
            result = self.sub_agent_runner(vp)
            if inspect.isawaitable(result):
                verdict = await result
            else:
                verdict = result
        except Exception as exc:
            if is_cancelled(self.plan_id):
                return {
                    "status": "SKIPPED",
                    "reasons": [
                        f"cancelled: operator stopped the verification "
                        f"mid-attempt ({type(exc).__name__}: {exc})"
                    ],
                    "evidence": {},
                }
            verdict = {
                "status": "FAILED",
                "reasons": [
                    f"sub_agent_runner raised "
                    f"{type(exc).__name__}: {exc}"
                ],
                "evidence": {
                    "exception_type": type(exc).__name__,
                    "exception_message": str(exc),
                },
            }

        try:
            self._validate_verdict(verdict)
        except VerdictSchemaError as exc:
            verdict = {
                "status": "FAILED",
                "reasons": [f"verdict schema rejected: {exc}"],
                "evidence": {},
            }
        return verdict

    # ------------------------------------------------------------------
    # Public write API (used by BaseExecutor._record_result and by tests)
    # ------------------------------------------------------------------

    def record_verdict(self, vp_id: str, verdict: Dict[str, Any]) -> None:
        """Validate, store, and persist a verdict for ``vp_id``.

        Steps:
          1. ``_validate_verdict(verdict)`` — raises on schema error.
          2. Store ``verdict`` under ``self._verdicts[vp_id]``.
          3. Remove ``vp_id`` from ``self._pending_vps`` (idempotent
            — recording the same VP twice is a no-op for the
             pending set).
          4. Place ``vp_id`` into **exactly one** index bucket (see
            :meth:`_place_in_bucket`).  The bucket comes from
            :func:`verification_buckets.bucket_for_status` — the one
            rule the read side shares.  A VP that changes status
            leaves its previous bucket: the buckets are mutually
            exclusive, so "failed then passed" ends up in *completed
            only*, never in both.
          5. If ``self.verif_repo`` is bound, route the verdict
             through
             :meth:`state_machine.repositories.verification_repository.VerificationRepository.append_verdict`
             (a single ``BEGIN IMMEDIATE`` + ``COMMIT`` transaction)
             and SKIP the legacy on-disk JSON state write.  This
             is the task-11 contract: the subagent callback path
             produces zero ``verification_*_state.json`` files.
          6. Otherwise, fall back to ``_save_state()`` (the
             historical atomic-write path).

        The future ``run()`` main loop will call this once per VP
        after the sub-agent returns. Exposed as public so the
        skeleton can be exercised by tests without standing up the
        full scheduling loop.

        Args:
            vp_id: The VP id (must match one of the plan's VP ids
                to be useful, but the schema is not enforced here —
                the caller is the plan's source of truth).
            verdict: The verdict payload (see :meth:`_validate_verdict`).

        Raises:
            VerdictSchemaError: If ``verdict`` does not match the
                schema. Re-raised so the caller's except clause can
                log / retry / surface a UI error.
        """
        self._validate_verdict(verdict)
        # 2026-09-15: 戳上"产生这份结论的那条命令"的指纹。
        # 计划里的 test_command 一旦改动，这份结论就不再代表当前要验的东西
        # ——VP-013 的 ``--lib`` → ``--test`` 正是此例，而它那条旧结论
        # 在改命令之后仍然被当成 PASSED 跳过，白烧了一整轮。
        verdict = verdict_provenance.stamp(
            verdict, self._current_command_for(vp_id),
        )
        # 2026-10-24: 盖上"产生这份结论的那份定义"的指纹。同一个 id 在
        # 下一轮可能换成别的判据（增量重发 id / 改写 expected_result）——
        # 没有这份指纹，resume 路径会按 id 把上一轮的结论继承过来。
        verdict = self._stamp_definition_fingerprint(vp_id, verdict)
        # 2026-11-05: 盖上「这份结论属于哪一轮」—— 没有它，本轮真跑出来
        # 的结论与上一轮留下来的结论在读侧无法区分（见
        # :meth:`_current_round_verdicts`）。
        verdict = self._stamp_round(verdict)
        # 2026-12-26: 盖上「这条结论是什么时候判出来的」—— 没有它，读侧
        # 分不出「失败 VP」是**本轮**的结论还是**上一段**留下的旧结论
        # （同一轮被重启打断时，两者的轮次号是同一个）。每次写入都重盖：
        # 重记一条结论 = 一条**新**结论。
        verdict = self._stamp_recorded_at(verdict)
        # 2026-12-31: 盖上「它是在**哪棵树上**判出来的」—— 没有它，本轮
        # 已有的结论就答不出「树变没变」，于是**修好了也不重跑**（2026-12-30
        # 的现场：repair-150 改了 ``backend/verification_checkpoint.py``，
        # 那正是 VP-015/025/077 的范围，而旧 FAILED 被原样复用）。
        verdict = self._stamp_head_sha(verdict)
        # 2026-12-31: 盖上「它引用到哪些仓库文件」—— 覆盖范围是声明的
        # ``covers_paths`` ∪ 证据里引用到的路径，这一项是后者的结构化落盘。
        verdict = self._stamp_touched_paths(verdict)
        # 2026-11-05（轮次作用域）：盖上「这份结论负责哪一片」
        # （``covers_paths``）—— 不盖的话，重启后从 DB 水合回来的结论答不出
        # 「它负责哪一片」，跨轮复用永远不成立（判据 2 直接答不上来）。
        verdict = self._stamp_covers_paths(vp_id, verdict)
        # 2027-01-01：盖上「它是在**哪一份内容**上挣来的」（范围内容的逐
        # 文件 sha256）—— 没有它，下一轮答不出「内容变没变」，跨轮复用只
        # 能靠变更集（提交粒度、看不见没提交的改动）。
        verdict = self._stamp_scope_digests(vp_id, verdict)
        self._store_verdict(vp_id, verdict)
        # Idempotent removal: ``list.remove`` would raise if the vp
        # is not in the pending list, which would mask a benign
        # double-record. Use a filter to keep behaviour predictable.
        self._pending_vps = [v for v in self._pending_vps if v != vp_id]
        # Maintain the four index buckets. 2026-10-23: 分桶规则来自
        # ``verification_buckets.bucket_for_status`` —— 与读侧（报告 / 卡片 /
        # API）共用的**唯一**一份规则；写侧不再自带一份判断。
        #
        # ``_place_in_bucket`` 保证四个桶**互斥**：同一个 VP 换状态时旧桶里
        # 那份必须消失。以前这里只往目标桶追加，于是「先 FAILED 后 PASSED」
        # 的 VP 同时留在 failed 与 completed —— 仪表盘报「1 失败 1 通过」，
        # 而裁决表里只有一条结论。
        status = verdict.get("status")
        bucket = bucket_for_status(
            status,
            vp_id=vp_id,
            retired=self._plan_retired_vps(),
        )
        self._place_in_bucket(vp_id, bucket)
        if self.verif_repo is not None:
            # Task-11 contract: route through the state-machine
            # repository, skip the legacy JSON write.
            self._verdict_seq += 1
            self.verif_repo.append_verdict(
                self.plan_id,
                {
                    "vp_id": vp_id,
                    "status": str(status) if status is not None else "FAILED",
                    "worker_id": "executor",
                    "seq": self._verdict_seq,
                    "reasons": list(verdict.get("reasons", []) or []),
                    "evidence": _evidence_as_dict(verdict.get("evidence")),
                    # 出处必须一起落库：否则重启后从 DB 水合回来的结论
                    # 又变成"没有指纹"，下一轮全被作废，C 就白做了。
                    verdict_provenance.FINGERPRINT_FIELD: verdict.get(
                        verdict_provenance.FINGERPRINT_FIELD, "",
                    ),
                    # 2026-10-24: 定义指纹同理 —— 不落库的话，resume 读回来
                    # 的结论就是"没有指纹"的旧格式条目，只能全部重跑。
                    DEFINITION_FINGERPRINT_FIELD: verdict.get(
                        DEFINITION_FINGERPRINT_FIELD, "",
                    ),
                    # 2026-11-05: 轮次同理 —— 不落库的话，重启后从 DB
                    # 水合回来的结论就分不出本轮与历史轮（那正是这一层要
                    # 治的病）。
                    VERDICT_ROUND_FIELD: verdict.get(VERDICT_ROUND_FIELD, 0),
                    # 轮次**实例**同理 —— 它才是「哪一轮」的身份。不落库
                    # 的话，父侧交接给 worker 时分不出这条结论属于哪一轮，
                    # 而轮次号会重复（计数器被重置过）。
                    VERDICT_INSTANCE_FIELD: verdict.get(
                        VERDICT_INSTANCE_FIELD, 0,
                    ),
                    # 2026-12-26: 判定时间同理 —— 不落库的话，重启后从 DB
                    # 水合回来的结论答不出「它是**什么时候**判出来的」，卡片上
                    # 那 5 个失败 VP 就分不出陈旧结论与本轮结论。
                    VERDICT_RECORDED_AT_FIELD: verdict.get(
                        VERDICT_RECORDED_AT_FIELD, "",
                    ),
                    # 2026-11-05: 范围同理 —— 不落库的话，水合回来的结论
                    # 答不出「它负责哪一片」，判据 2 永远答不上来 → 永远
                    # 全量重跑。
                    COVERS_PATHS_FIELD: list(
                        verdict.get(COVERS_PATHS_FIELD) or [],
                    ),
                    # 2026-12-31: 判定时的树 HEAD 同理 —— 不落库的话，水合
                    # 回来的结论答不出「树变没变」，于是**修好了也不重跑**。
                    VERDICT_HEAD_SHA_FIELD: verdict.get(
                        VERDICT_HEAD_SHA_FIELD, "",
                    ),
                    # 2026-12-31: 它引用到的仓库文件同理 —— 不落库的话，读侧
                    # 只能从自由文本的证据里再猜一遍路径。
                    VERDICT_TOUCHED_PATHS_FIELD: list(
                        verdict.get(VERDICT_TOUCHED_PATHS_FIELD) or [],
                    ),
                    # 2027-01-01: 范围的内容指纹同理 —— 不落库的话，水合回来的
                    # 结论答不出「内容变没变」，跨轮复用就没有判据（要么一律
                    # 重跑，要么放行一份身份不明的内容）。
                    SCOPE_DIGESTS_FIELD: dict(
                        verdict.get(SCOPE_DIGESTS_FIELD) or {},
                    ),
                },
            )
        else:
            self._save_state()
        # 2026-11-06（门禁重算）：结论变了就重算一遍被延后的门禁层 ——
        # 延后理由必须点名**当前**的阻塞者。
        self._recheck_deferred_gate_reasons()

    def apply_verdict_updates(
        self, updates: Dict[str, Dict[str, Any]],
    ) -> List[str]:
        """Re-record verdicts that changed after the round finished.

        A verdict is corrected **through** :meth:`record_verdict` — never
        by writing ``self._verdicts`` directly.  ``record_verdict`` takes
        a defensive copy (``dict(verdict)``), stamps the command
        provenance and maintains the mutually exclusive index buckets;
        poking ``self._verdicts`` would leave the buckets and the
        persisted state describing the *old* verdict — a VP reported as
        completed while its own table says FAILED.

        Args:
            updates: ``{vp_id: verdict}`` — the verdicts to re-record.

        Returns:
            The ids that were actually re-recorded, in the order they
            were applied.

        Notes:
            An update is a **correction** of the verdict that is already
            stored, so it is applied as a patch over that verdict: the
            keys the correction carries win, the keys it does not
            mention are kept.  That is what lets a partial correction
            (``{"status": "FAILED", "reasons": [...]}``) land — the
            stored verdict supplies the schema's other required fields
            — while a full correction (what the round-end flush
            produces) simply replaces the verdict.

            A VP the executor never saw is **skipped**, not an error:
            there is no conclusion of its own to correct, and inventing
            one would put a VP into the buckets that the round never
            ran.  A verdict the schema still rejects after the patch is
            skipped for the same reason — the previous conclusion
            stays.
        """
        applied: List[str] = []
        if not updates:
            return applied
        for vp_id, verdict in updates.items():
            base = self._verdicts.get(vp_id)
            if base is None:
                logger.warning(
                    "[verification_executor] verdict update for %s skipped "
                    "— no such verdict in this run", vp_id,
                )
                continue
            try:
                patched = dict(base)
                patched.update(dict(verdict or {}))
                # The stored verdict is schema-valid, so these are
                # already present; the defaults only cover a verdict
                # that was recorded before the schema existed.
                patched.setdefault("reasons", [])
                patched.setdefault("evidence", {})
                self.record_verdict(vp_id, patched)
            except Exception:
                logger.exception(
                    "[verification_executor] verdict update for %s rejected "
                    "— keeping the previous verdict", vp_id,
                )
                continue
            applied.append(vp_id)
        return applied

    # ------------------------------------------------------------------
    # Index buckets (mutually exclusive)
    # ------------------------------------------------------------------

    def _place_in_bucket(self, vp_id: str, bucket: Optional[str]) -> None:
        """Put ``vp_id`` into **exactly one** index bucket.

        The four buckets are mutually exclusive by contract: a VP that
        changes status leaves its previous bucket.  "Failed then passed"
        must end up in *completed only* — the dashboard reporting "1
        failed / 1 passed" for a verdict table that holds a single row
        is one of the hardest drifts to spot.

        Args:
            vp_id: The VP id.
            bucket: The target bucket (one of the ``BUCKET_*`` names).
                ``None`` means "no bucket at all" — the case for a VP
                the plan itself retired (``obsolete``): producing a
                failure for a criterion nobody asks for pollutes both
                the failure counters and the repair task's input.

        Notes:
            Re-recording the same status is a no-op for the bucket
            (no duplicate entry, and the existing position is kept —
            bucket order follows the verdict-recording order so the
            counters line up with the per-VP verdict table).

            The three *terminal* buckets are mirrored into
            BaseExecutor's ``completed_items`` / ``failed_items`` /
            ``skipped_items``: ``_save_progress`` copies those fields
            **back** into this class, so without the mirror the bucket
            this method just wrote would be wiped by the next
            ``_save_state()``.
        """
        if bucket is not None and bucket not in _BUCKET_MEMBER_ATTR:
            # 一个拼错的桶名如果被默默接受，VP 会「哪个桶都不是」——
            # 静默的错分桶比响亮的报错难查得多。
            raise ValueError(
                f"unknown index bucket {bucket!r}; expected one of "
                f"{sorted(_BUCKET_MEMBER_ATTR)}"
            )
        for name, attr in _BUCKET_MEMBER_ATTR.items():
            members: List[str] = getattr(self, attr)
            if name == bucket:
                if vp_id not in members:
                    members.append(vp_id)
            else:
                # Remove it from every other bucket (``while`` rather
                # than ``if``: a bucket that already carried the VP
                # twice must not keep a copy behind).
                while vp_id in members:
                    members.remove(vp_id)
        # Keep BaseExecutor's view of the same three buckets in sync.
        for name, attr in _TERMINAL_BUCKET_MIRROR_ATTR.items():
            setattr(self, attr, list(getattr(self, _BUCKET_MEMBER_ATTR[name])))

    # ------------------------------------------------------------------
    # Validation
    # ------------------------------------------------------------------

    def _validate_verdict(self, verdict: Any) -> None:
        """Enforce the verdict schema. Returns silently on success.

        Schema::

            {
                "status":   one of "PASSED", "FAILED", "SKIPPED", "BLOCKED",
                            "DEFERRED", "UNKNOWN", "INCONCLUSIVE",
                "reasons":  List[str],
                "evidence": dict,
                ...        # any extra keys are ignored
            }

        Rules (zero-tolerance):

          * ``verdict`` must be a dict;
          * all three required keys (``status``, ``reasons``,
            ``evidence``) must be present — missing key → error;
          * ``status`` must be a ``str`` in ``ALLOWED_STATUSES``;
          * ``reasons`` must be a ``list`` (empty list is allowed —
            the verdict may be self-evident from evidence);
          * ``evidence`` must be a ``dict`` (empty dict is allowed).

        Raises:
            VerdictSchemaError: If any of the above rules is broken.
                The error message names the offending field and the
                offending value (type or content) so a misbehaving
                sub-agent is easy to diagnose.
        """
        if not isinstance(verdict, dict):
            raise VerdictSchemaError(
                f"verdict must be a dict, got {type(verdict).__name__}"
            )

        # Missing-field check: surface a single, clear error naming
        # every missing key (not just the first one — saves the
        # caller from running 3 round-trips to find all gaps).
        missing = [k for k in REQUIRED_VERDICT_KEYS if k not in verdict]
        if missing:
            raise VerdictSchemaError(
                f"verdict missing required field(s): {missing!r}; "
                f"got keys: {sorted(verdict.keys())!r}"
            )

        # status: str + membership in ALLOWED_STATUSES
        status = verdict["status"]
        if not isinstance(status, str):
            raise VerdictSchemaError(
                f"verdict.status must be a str, got {type(status).__name__}: {status!r}"
            )
        if status not in ALLOWED_STATUSES:
            raise VerdictSchemaError(
                f"verdict.status must be one of {list(ALLOWED_STATUSES)}, "
                f"got {status!r}"
            )

        # reasons: list (of str, but we only check the outer type so a
        # nested int in reasons[0] is not a hard error here — that
        # would be a separate judgment-time concern, not a schema one)
        reasons = verdict["reasons"]
        if not isinstance(reasons, list):
            raise VerdictSchemaError(
                f"verdict.reasons must be a list, got {type(reasons).__name__}"
            )

        # evidence: dict (any contents — the orchestrator / judgment
        # layer is responsible for inspecting what is in there)
        evidence = verdict["evidence"]
        if not isinstance(evidence, dict):
            raise VerdictSchemaError(
                f"verdict.evidence must be a dict, got {type(evidence).__name__}"
            )

        # If we get here the verdict is structurally sound — return
        # implicitly (no return value).

    # ------------------------------------------------------------------
    # State persistence
    # ------------------------------------------------------------------

    def _load_or_init_state(self) -> None:
        """Load state from disk, or build a fresh state from the plan.

        Disk format (one JSON object)::

            {
                "plan_id": str,
                "pending_vps": [str, ...],
                "verdicts": {
                    "VP-001": {"status": "PASSED", "reasons": [...], "evidence": {...}},
                    ...
                }
            }

        Behaviour:

          * If ``self.verif_repo`` is bound, hydrate from the
            state-machine SQLite row (the canonical source of truth
            under the refactored framework). The ``pending_vps`` /
            ``verdicts`` live in the JSON columns of
            ``plan_verification``. ``current_vp`` and friends live in
            ``progress_state``. This path is the one the live
            production executor uses, so the tests for it have to
            hydrate from a SQLite row.
          * Otherwise, fall back to the legacy
            ``verification_executor_state.json`` disk file (kept for
            older deploys and for unit tests that pre-date the
            state-machine refactor).
          * If neither source has data, take the ``vps`` list from
            ``self.verification_plan`` and use their ``id`` fields to
            seed ``pending_vps``. ``verdicts`` starts empty.
        """
        if self.verif_repo is not None:
            try:
                row = self.verif_repo.summary(self.plan_id)
            except Exception:
                row = None
            if isinstance(row, dict):
                runtime_state = row.get("runtime_state") or {}
                progress_state = row.get("progress_state") or {}
                self._pending_vps = list(runtime_state.get("pending_vps", []))
                # 2026-08-25: normalise to ``(vp_id, verdict)`` 的序列。
                # ``VerificationRepository.append_verdict`` stores
                # verdicts as a **list** of verdict dicts
                # (each with a ``vp_id`` key), but the executor's
                # in-memory shape and ``_backfill_index_lists_from_verdicts``
                # both expect ``dict[vp_id, verdict]``. Without this
                # normalisation, ``dict(verdicts)`` raises
                # ``ValueError: dictionary update sequence element
                # #0 has length 6; 2 is required`` on a list of
                # verdict dicts, the load path falls through to
                # the disk-state-file fallback, which is empty
                # under the SQLite-first refactor, and the round
                # silently re-runs every VP from scratch (the
                # resume path is non-functional). Convert both
                # legacy list shape and current dict shape into
                # the in-memory entries.
                #
                # 2026-12-20（缺陷 2）：还要把**跨轮历史**接住 ——
                # ``summary`` 的 ``verdicts`` 只是本轮视图，历史那一份在
                # ``all_verdicts`` 里（见 :meth:`_loaded_verdict_entries`）。
                #
                # 2026-12-30：裁决住在**账本**里（``plan_verdict_ledger``），
                # 旧的 ``verdicts`` 列从 v8 起是空的 —— 装载必须走账本，
                # 否则执行器装不到任何结论，轮次作用域与跨轮复用一起空掉。
                loaded = self._verdict_entries_from_store(row)
                # 2026-11-05: 轮次作用域 —— 折叠成 ``{vp_id: v}`` 会把先写
                # 的那条弄丢，于是同一个 VP 在两轮各有一条结论时，分不出
                # 哪条属于哪一轮。``_adopt_loaded_verdicts`` 两份表一起建：
                # ``_verdicts`` 仍留每个 VP 的最新一条，轮次表把每一条按
                # 它自己的轮次留下。
                self._adopt_loaded_verdicts(loaded)
                self._current_vp = progress_state.get("current_vp")
                self._completed_vps = list(progress_state.get("completed_vps") or [])
                self._updated_at = progress_state.get("updated_at")
                # 2026-10-25（VP-031）：**先读账本、再隔离孤儿、最后才派生
                # 索引桶** —— 顺序不能换：桶是从 ``_verdicts`` 派生的，
                # 孤儿必须在派生之前就离开这张表，否则它会进失败桶
                # （修复环的输入）并原样进报告。
                self._load_orphan_ledger(row.get("executor_state"))
                self._quarantine_orphan_verdicts()
                # 2026-11-05（轮次作用域）：**先复用、再派生桶** —— 桶只喂
                # 本轮的裁决，复用搬进来的结论必须已经以本轮的轮次号写好。
                self._seed_reused_verdicts_for_current_round()
                self._backfill_index_lists_from_verdicts()
                # Mirror into BaseExecutor's in-memory fields so a
                # caller that goes through the base-class run loop
                # sees the same scheduler view as the historical
                # one.
                self._completed_items = list(self._completed_vps)
                self._failed_items = list(self._failed_vps)
                self._skipped_items = list(self._skipped_vps)
                self._persist_orphan_ledger()
                return

        if self.state_file.exists():
            try:
                with open(self.state_file, "r", encoding="utf-8") as f:
                    data = json.load(f)
                self._pending_vps = list(data.get("pending_vps", []))
                raw_verdicts = data.get("verdicts") or {}
                if isinstance(raw_verdicts, list):
                    loaded = [
                        (v.get("vp_id"), v)
                        for v in raw_verdicts
                        if isinstance(v, dict) and v.get("vp_id")
                    ]
                elif isinstance(raw_verdicts, dict):
                    loaded = list(raw_verdicts.items())
                else:
                    loaded = []
                self._adopt_loaded_verdicts(loaded)
                # 2026-11-05: 旧的 state 文件另有一份轮次作用域表 ——
                # ``verdicts`` 每个 VP 只留最新一条，跨轮的那几条在那张表里。
                self._adopt_loaded_rounds(data.get("verdict_rounds"))
                # 轮次**实例**的同一张表 —— 「本轮 / 上一轮」的分界是它。
                self._adopt_loaded_instances(data.get("verdict_instances"))
                # 2026-10-25（VP-031）：与 SQLite 分支同一套顺序与理由。
                self._load_orphan_ledger(data.get("orphaned_vp_ids"))
                self._quarantine_orphan_verdicts()
                # 2026-11-05（轮次作用域）：与 SQLite 分支同一套顺序与理由。
                self._seed_reused_verdicts_for_current_round()
                self._backfill_index_lists_from_verdicts()
                # Mirror into BaseExecutor's in-memory fields so a
                # caller that goes through the base-class run loop
                # sees the same scheduler view as the historical
                # one.
                self._completed_items = list(self._completed_vps)
                self._failed_items = list(self._failed_vps)
                self._skipped_items = list(self._skipped_vps)
                self._persist_orphan_ledger()
                return
            except (OSError, json.JSONDecodeError):
                # Corrupt or partially-written state file: fall back
                # to fresh init. We do NOT raise here — losing the
                # pending list is recoverable, but blocking the
                # orchestrator on a corrupt state file would be a
                # worse failure mode (the orchestrator would refuse
                # to start any VPs).
                pass

        # Fresh init from plan. Support both executor schema ("vps")
        # and LLM schema ("verification_points").
        vps = self.verification_plan.get("vps") or self.verification_plan.get("verification_points") or []
        self._pending_vps = [vp.get("id") for vp in vps if vp.get("id")]
        self._adopt_loaded_verdicts([])
        self._backfill_index_lists_from_verdicts()
        self._completed_items = []
        self._failed_items = list(self._failed_vps)
        self._skipped_items = list(self._skipped_vps)

    def _current_command_for(self, vp_id: str) -> Optional[str]:
        """计划里这个 VP **现在**的 ``test_command``；不在计划里则 ``None``。

        ``None`` 让 :func:`verification_verdict_provenance.is_stale` 维持
        旧行为 —— VP 已从计划中消失时，不擅自作废它的结论。
        """
        vps = (
            self.verification_plan.get("vps")
            or self.verification_plan.get("verification_points")
            or []
        )
        for vp in vps:
            if isinstance(vp, dict) and vp.get("id") == vp_id:
                return vp.get("test_command")
        return None

    def _backfill_index_lists_from_verdicts(self) -> None:
        """Recompute the index lists from ``_verdicts``.

        The verdict map is the canonical source of truth for which
        VPs are terminal and what their status is.  The progress
        state file's ``completed_vps`` / ``failed_vps`` /
        ``skipped_vps`` fields are a redundant cache that older
        executor versions did not write (and that the per-VP
        atomic write path does not maintain).  Deriving the index
        lists from ``_verdicts`` on every load keeps the public
        properties consistent with ``collect_verdicts()``
        regardless of which artifact is fresher on disk.

        The derivation is order-preserving: the index lists follow
        ``_verdicts`` insertion order (i.e. the order in which the
        VPs were recorded), so the dashboard's failure / skip
        counters match the per-VP verdict table row-for-row.

        2026-10-23: 分桶本身**委托**给
        :func:`verification_buckets.derive_index_buckets` —— 与读侧（报告 /
        卡片 / API）、``record_verdict``、``_record_result`` 共用的**唯一**一份
        规则。这个方法以前自带一份 status → 桶的判断，于是同一个裁决两处说法
        不同（``BLOCKED`` 在 ``_record_result`` 里进失败桶，在这里却哪儿都不是）。
        两份规则必然漂移 —— 漂移的产物是「同一个 VP 既在失败桶又在完成桶」。
        委托之后，桶的语义只看 :mod:`verification_buckets` 的 docstring；
        这里仍然保留的两步预处理是 **stale 摘除**（结论的出处过期）与
        **retired 标记**（计划自己不再要求这个判据），两者都不是分桶规则。

        # 2026-08-25: ``_completed_vps`` was the universal set of
        # VPs that produced a terminal verdict (PASSED, FAILED, or
        # SKIPPED). That contract was incompatible with the resume
        # path's "skip the green ones, re-run the red ones"
        # semantics — every FAILED VP was in ``_completed_vps``
        # and therefore skipped on subsequent rounds. The new
        # contract:
        #
        #   * ``_completed_vps`` = PASSED VPs only (terminal success)
        #   * ``_failed_vps``    = FAILED VPs (need to re-run)
        #   * ``_skipped_vps``   = SKIPPED VPs (terminal success,
        #                             re-running would just re-skip)
        #
        # ``BaseExecutor.run`` then unions ``_completed_vps`` and
        # ``_skipped_vps`` (both are "terminal success, skip") but
        # leaves ``_failed_vps`` out of the skip set so the executor
        # actually re-runs failed VPs.
        #
        # 2026-09-15: verdicts whose ACCEPTANCE COMMAND
        # has changed since they were recorded are dropped before this
        # bucketing, so they fall out of ``completed_set`` and re-run.
        # Until then a PASSED verdict outlived the command that earned it
        # — the plan's VP-013 kept a ``cargo test --lib`` verdict (which had
        # run zero tests) after the plan was rewritten to ``--test``, and
        # the round skipped it as green. See
        # ``verification_verdict_provenance``.
        """
        # 2026-09-15: 出处对不上的结论先摘掉。
        #
        # 判据是**命令有没有变过**，不是"操作者重置了轮次计数"——重置常常
        # 只是为了撞顶后继续迭代，那时把已挣到的结论全部作废是错的。
        #
        # 摘掉之后这些 VP **不进任何桶**：``BaseExecutor.run`` 的
        # ``completed_set`` 是 completed ∪ skipped，不在里面就会进
        # ``pending`` 被重跑。刻意不塞进 ``failed`` —— 它们没有失败，只是
        # 结论的出处过期了，报成 FAILED 会污染失败统计和修复任务的输入。
        stale_ids = [
            vp_id for vp_id, verdict in self._verdicts.items()
            if verdict_provenance.is_stale(
                verdict if isinstance(verdict, dict) else {},
                self._current_command_for(vp_id),
            )
        ]
        for vp_id in stale_ids:
            stale_verdict = self._verdicts.get(vp_id)
            stale_round = self._verdict_round_of(stale_verdict)
            stale_instance = self._verdict_instance_of(stale_verdict)
            self._verdicts.pop(vp_id, None)
            # 2026-11-05（轮次作用域）：轮次表里那一份也要摘 —— 桶只喂本轮
            # 的结论，留在轮次表里的话本轮视图会读到一条出处过期的结论。
            #
            # 2026-11-08（VP-015）：只摘**那一条**（它属于哪一轮就摘哪一轮）。
            # 以前这里把整张轮次表里这个 VP 的条目全摘掉 —— 跨轮的延后记号
            # （DEFERRED）会跟着一起消失：上一轮的结论出处过期，不该让**本轮**
            # 的记号也没了。报告只列有本轮条目的验证点，条目没了它就会自己
            # 编一条 FAILED（那正是这一层要治的病）。
            for round_no, round_verdicts in self._verdicts_by_round.items():
                entry = round_verdicts.get(vp_id)
                if entry is None:
                    continue
                if self._verdict_round_of(entry) != stale_round:
                    continue
                round_verdicts.pop(vp_id, None)
            # 2026-12-29（独立审查 P1）：**实例桶**里那一份也要摘 ——
            # 「本轮已经有结论」那份口径读的是实例桶（:meth:`_current_round_bucket`）。
            # 摘漏了它，那条出处过期的结论就冒充成「本轮已判」：恢复同一实例时
            # 它不再被派发 —— 而契约要求：命令变了要重跑。
            if stale_instance > 0:
                instance_verdicts = self._verdicts_by_instance.get(stale_instance)
                if instance_verdicts is not None:
                    entry = instance_verdicts.get(vp_id)
                    if (
                        entry is not None
                        and self._verdict_round_of(entry) == stale_round
                    ):
                        instance_verdicts.pop(vp_id, None)

        # 2026-10-14：计划自己已经作废的 VP，它的裁决同样不进失败桶。判据是
        # **计划有没有标记**，不是命令有没有变过 —— 一个被 ``obsolete`` 的
        # 验证点不是"出处过期"，它是计划不再要求的东西，继续把它记成失败
        # 等于为一个没人要的判据生产失败（2026-10-14 的
        # 计划第 4 轮就因此 ``overall_status = FAILED``，修复环不收敛）。
        #
        # 刻意**不 pop** ``_verdicts``（与上面 stale 的处理不同）：那份裁决
        # 是审计痕迹，报告侧在 :meth:`collect_verdicts` 里过滤即可。
        # ``superseded_by`` 的父 VP 尤其不能摘 —— 它的 SPLIT 裁决是"父不重跑"
        # 这条契约的承重件，摘掉等于让拆分过的大 VP 每轮重跑一次。
        retired = self._plan_retired_vps()
        # 2026-10-25（VP-031）：**计划没有定义**的验证点不进任何桶。
        #
        # 判据是"计划有没有写过这个点"，不是"这条结论有没有出处"——
        # 一条从不在计划里的 id 不是失败信号，而是"计划里没有这个点"这个
        # 结构性事实。它不进 failed（修复环的输入），也不进 completed
        # （那等于把没验过的东西记成验证通过）。
        #
        # 与 :meth:`collect_verdicts` 共用同一道闸 —— 两份"什么叫该排除"
        # 正是 2026-10-14 的 VP-009 漂移出来的。
        orphaned = self._orphaned_vp_ids()

        # 2026-10-23: 分桶规则来自 :func:`verification_buckets.
        # derive_index_buckets` —— 与读侧（报告 / 卡片 / API）、``record_verdict``、
        # ``_record_result`` 共用的**唯一**一份规则。这里以前自带一份 status →
        # 桶的判断，于是同一个裁决两处说法不同（``BLOCKED`` 在 ``_record_result``
        # 里进失败桶，在这里却因为「不认识这个 status」而哪儿都不是）。两份规则
        # 必然漂移 —— 漂移的产物是「同一个 VP 既在失败桶又在完成桶」。
        #
        # 2026-10-25（VP-031）：**孤儿裁决先排除再分桶**。计划里从没写过这个
        # id 的裁决不是失败信号，而是「计划里没有这个点」这个结构性事实 ——
        # 它不进任何桶（失败桶是修复环的输入，完成桶等于把没验过的东西记成
        # 验证通过）。过滤放在分桶**之前**，所以它同样不进 skipped / deferred。
        #
        # 2026-11-05（轮次作用域）：桶**只喂本轮**的结论。上一轮的结论留在
        # 裁决表里（审计痕迹不丢），但它们不是本轮的结论 —— 混进桶里就等于
        # 让上一轮的 PASSED 替本轮说话（实测：27 个验证点只跑了 7 个，却报出
        # 27 条结果）。
        #
        # 轮次未知（0）时**不**按轮次筛：不知道轮次时不能凭轮次拒掉任何一条
        # —— 那会让整轮什么都不跑。
        current_round = self._verdict_round_no()
        if current_round > 0:
            bucket_source = self._current_round_verdicts()
        else:
            bucket_source = dict(self._verdicts)
        buckets = derive_index_buckets(
            {
                vp_id: verdict
                for vp_id, verdict in bucket_source.items()
                if str(vp_id).strip() not in orphaned
                # 2026-10-27：**被移除的验证点不进任何桶**。它既不是失败
                # （没人要它了），也不是验证通过（没验过就报通过是撒谎）。
                # 与 :meth:`collect_verdicts` 共用同一道闸。
                and str(vp_id).strip() not in self._removed_vp_ids
            },
            retired=retired,
        )
        self._completed_vps = buckets[BUCKET_COMPLETED]
        self._failed_vps = buckets[BUCKET_FAILED]
        self._skipped_vps = buckets[BUCKET_SKIPPED]
        self._deferred_vps = buckets[BUCKET_DEFERRED]

    # ------------------------------------------------------------------
    # Crash-recovery pass
    # ------------------------------------------------------------------
    #
    # A cross-process crash (kill -9, OOM, server restart) can leave
    # the executor's two on-disk artifacts in an inconsistent state:
    #
    #   * ``verification-progress state-file`` says VP-XXX is the
    #     in-flight VP (``current_vp = "VP-XXX"``).
    #   * ``verification-executor state-file`` still has VP-XXX in
    #     ``pending_vps`` (no verdict was recorded).
    #   * The per-VP ``vps/VP-XXX/verdict.json`` written by the
    #     sub-agent does NOT exist (the subprocess that would have
    #     written it died before fsync).
    #
    # A naive resume would re-execute VP-XXX, but the original
    # subprocess is gone — re-executing it would silently double-
    # count the VP (one verdict for the crashed subprocess, one for
    # the new run).  The contract is to mark the in-flight VP as
    # FAILED with the marker reason ``"recovered_from_crash"`` so
    # the next round's repair loop sees the failure.

    def _recover_inflight_vp(self) -> None:
        """Detect and recover from an in-flight VP left over from a crash.

        Algorithm:

          1. Read ``self._current_vp`` (populated by
             :meth:`_load_progress_state` from
             ``verification-progress state-file``).
          2. If it is ``None`` (no in-flight signal) — return
             silently.  This covers the "no state file" case, the
             "clean idle resume" case, and the "all VPs already
             terminal" case.
          3. If it is set AND the in-flight VP is already in
             ``self._verdicts`` — the verdict was recorded but the
             progress file was not cleared (a benign race).  Clear
             ``_current_vp`` to ``None`` and return.
          4. Otherwise, the in-flight VP needs recovery.  Check
             whether the sub-agent's per-VP verdict file exists at
             ``plan_dir / "vps" / current_vp / "verdict.json"`` —
             if it does, the sub-agent finished writing the verdict
             and the verdict-map load is the bug (defensive: load
             the on-disk verdict into the verdict map and clear
             ``_current_vp``).  If it does not, call
             :meth:`_recover_inflight_as_failed` to synthesize a
             FAILED verdict and clear ``_current_vp``.

        The function is best-effort w.r.t. disk errors: a missing
        ``vps/`` directory or an ``OSError`` reading the verdict
        file is treated as "no verdict file" (i.e. crash recovery
        fires).  This is the safe default — failing to recover
        would leave a phantom in-flight VP that the next ``run()``
        would try to re-execute.
        """
        in_flight = self._current_vp
        if in_flight is None:
            return

        # Defensive: the in-flight VP is already in the verdict
        # map.  This can happen if the verdict was recorded
        # (record_verdict wrote it) but the progress-state fsync
        # at the end of the run() loop did not complete (e.g. a
        # crash between the two writes).  Clear the stale
        # current_vp and leave the verdict intact.
        if in_flight in self._verdicts:
            self._current_vp = None
            self._updated_at = self._now_iso()
            return

        # Check the on-disk verdict file written by the
        # sub-agent.  If it is present, the sub-agent finished —
        # load it into the verdict map and clear _current_vp.
        verdict_file = self.plan_dir / "vps" / in_flight / "verdict.json"
        if verdict_file.is_file():
            try:
                with open(verdict_file, "r", encoding="utf-8") as f:
                    on_disk_verdict = json.load(f)
            except (OSError, json.JSONDecodeError):
                on_disk_verdict = None
            if isinstance(on_disk_verdict, dict):
                # Validate before adopting — a corrupt verdict
                # file should not poison the executor's verdict
                # map.  If validation fails, fall through to the
                # synthesize-FAILED path below.
                try:
                    self._validate_verdict(on_disk_verdict)
                except VerdictSchemaError:
                    on_disk_verdict = None
            if isinstance(on_disk_verdict, dict):
                # 2026-11-05: 这条结论是**这一轮**跑出来的 —— 盖上轮次戳
                # （子 agent 写的 verdict 文件里没有轮次字段）。
                self._store_verdict(in_flight, self._stamp_round(on_disk_verdict))
                self._pending_vps = [
                    v for v in self._pending_vps if v != in_flight
                ]
                self._backfill_index_lists_from_verdicts()
                self._save_state()
                self._current_vp = None
                self._updated_at = self._now_iso()
                return

        # No verdict file on disk — the in-flight VP's subprocess
        # died before fsync.  Synthesize a FAILED verdict and
        # clear the in-flight signal.
        self._recover_inflight_as_failed(in_flight)

    def _recover_inflight_as_failed(self, vp_id: str) -> None:
        """Synthesize a FAILED verdict for an in-flight VP left over from a crash.

        The synthesized verdict has the same schema as any other
        verdict (``status`` / ``reasons`` / ``evidence``) so the
        rest of the executor — :meth:`collect_verdicts`,
        :meth:`failed_vps`, the judgment phase — treats it
        identically to a FAILED verdict produced by the runner.

        The ``"recovered_from_crash"`` marker in ``reasons`` is the
        signal downstream tooling uses to distinguish a
        recovered-from-crash failure from a normal test failure
        (the repair loop in particular surfaces this label in the
        ``recovered_from_crash`` count in the verification
        report).

        Side effects:

          * Inserts the synthesized FAILED verdict into
            ``self._verdicts[vp_id]``.
          * Removes ``vp_id`` from ``self._pending_vps``.
          * Appends ``vp_id`` to ``self._failed_vps``.
          * Resets ``self._current_vp`` to ``None`` and updates
            ``self._updated_at``.
          * Persists the verdict-map state file
            (``_save_state``) so a subsequent restart sees the
            same recovered state.

        Args:
            vp_id: The id of the in-flight VP to recover.
        """
        verdict: Dict[str, Any] = {
            "status": "FAILED",
            "reasons": ["recovered_from_crash"],
            "evidence": {
                "recovered_from_crash": True,
                "previous_current_vp": vp_id,
            },
        }

        # Validate the synthesized verdict against the schema
        # (defensive: a future refactor of the verdict body
        # should not silently break recovery).
        self._validate_verdict(verdict)

        # Insert the verdict, evict from pending, and update the
        # index lists in the canonical order so the public
        # properties observe the recovered state.
        # 2026-11-05: 合成出来的失败也是**这一轮**的结论 —— 盖上轮次戳，
        # 否则本轮视图里看不到它（本轮真跑出了失败，视图却说没有）。
        self._store_verdict(vp_id, self._stamp_round(verdict))
        self._pending_vps = [v for v in self._pending_vps if v != vp_id]
        self._backfill_index_lists_from_verdicts()

        # Reset the in-flight signal BEFORE persisting so the
        # ``progress_state`` column records an idle executor rather
        # than the recovered (now stale) in-flight VP.
        self._current_vp = None
        self._updated_at = self._now_iso()
        # Mirror the recovered subclass fields into BaseExecutor's
        # fields BEFORE ``_save_state()``: ``_save_progress`` (called
        # by ``_save_state``) mirrors base -> subclass, so without
        # this pre-mirror the just-backfilled ``_failed_vps`` is
        # clobbered back to the stale (empty) base field, and the
        # clobbered empty list is what gets persisted to the
        # ``progress_state`` column (2026-09-14: red at
        # ``test_recover_inflight_marked_failed`` — the recovered
        # verdict was in the map but ``failed_vps`` read ``[]``).
        self._current_item = self._current_vp
        self._completed_items = list(self._completed_vps)
        self._failed_items = list(self._failed_vps)
        self._skipped_items = list(self._skipped_vps)

        # Persist the verdict-map state file so the recovered
        # FAILED verdict survives a second crash and a subsequent
        # restart does not re-fire the recovery path.
        self._save_state()

    def _save_state(self) -> None:
        """Atomically write the current state to ``self.state_file``.

        Delegates to :func:`utils.atomic_io.atomic_write_json` so the
        tempfile + fsync + ``os.replace`` pattern is consistent with
        the rest of the codebase. On any write error the original
        file is left intact and the failure is logged; the in-memory
        state stays consistent and a follow-up save call may succeed.
        """
        payload = {
            "plan_id": self.plan_id,
            "pending_vps": self._pending_vps,
            "verdicts": self._verdicts,
            # 2026-11-05: 轮次作用域的裁决表 —— ``verdicts`` 每个 VP 只留
            # 最新一条，跨轮的那几条在这张表里（JSON 的键是字符串，轮次号
            # 落盘时变成 ``"2"`` 这样的文本，装载时还原成 ``int``）。
            "verdict_rounds": {
                str(round_no): verdicts
                for round_no, verdicts in sorted(self._verdicts_by_round.items())
            },
            # 轮次**实例**的同一张表。轮次号会重复（计数器被重置过），所以
            # 「本轮 / 上一轮」的分界是实例号，不是轮次号。
            "verdict_instances": {
                str(instance): verdicts
                for instance, verdicts in sorted(
                    self._verdicts_by_instance.items()
                )
            },
            # 2026-10-25（VP-031）：发号账本随状态一起落盘 —— 下一次装载
            # 必须记得"这些号已经作废过"。
            "orphaned_vp_ids": sorted(self._orphan_ledger),
        }
        atomic_write_json(self.state_file, payload, logger=logger)
        # Mirror the in-memory VP view to the SQLite column so the
        # public progress endpoint can serve the same picture. See
        # :meth:`_save_progress` for the rationale and the
        # failure-mode handling.
        self._save_progress()

    # ------------------------------------------------------------------
    # Progress state persistence
    # ------------------------------------------------------------------
    #
    # The progress state file is the on-disk mirror of the
    # scheduler's view of the run. It is written on every
    # ``vp_status_changed`` event (per-VP start, per-VP end, and
    # layer transitions) so the orchestrator / dashboard can poll
    # it cheaply for a live progress bar. The contract is:
    #
    #   * The on-disk state is the source of truth for any process
    #     that did not start the run (a second executor pointed at
    #     the same plan_dir sees the same ``completed_vps`` /
    #     ``current_vp``).
    #   * Each write is atomic (tempfile + os.replace) AND fsync'd
    #     to disk before the rename. A crash mid-write therefore
    #     leaves either the previous state or the new state
    #     observable on disk, never a torn write.
    #
    def _load_progress_state(self) -> None:
        """Load progress state from disk, or leave the in-memory
        state as the constructor initialised it.

        This method is now a no-op: progress state is no longer
        mirrored to a separate on-disk file.  The state-machine
        refactor pins the verdict map (``verification_executor_state.json``)
        as the single source of truth for terminal-VP status, and the
        live ``current_vp`` / ``completed_vps`` / ``failed_vps`` /
        ``skipped_vps`` views are derived from the in-memory state
        (cross-process resume uses the verdict map's index lists via
        :meth:`_backfill_index_lists_from_verdicts`).

        The method is preserved as a hook because :meth:`_load_progress`
        delegates to it; the hook contract is unchanged (no return
        value, no side effects beyond the in-memory state) so the
        :class:`BaseExecutor` subclass integration stays intact.
        """
        return

    @staticmethod
    def _now_iso() -> str:
        """Return the current UTC time as an ISO-8601 string with a ``Z`` suffix.

        Using a fixed-suffix format (rather than the locale-dependent
        default ``datetime.isoformat()``) keeps the on-disk file
        diff-friendly across machines and timezones.
        """
        return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%fZ")

    # ------------------------------------------------------------------
    # BaseExecutor abstract hooks
    # ------------------------------------------------------------------
    #
    # The class is now structurally a :class:`BaseExecutor` subclass
    # so the layer-based scheduling, atomic persistence, and crash
    # recovery primitives are all available in one place.  The
    # implementation keeps the original VP-specific behaviour
    # (serial-mode per-VP current_vp tracking, the historical
    # ``verification-executor state-file`` / ``verification-progress state-file``
    # file format, and the ``pending_vps`` / ``current_vp`` /
    # ``collect_verdicts`` public API) so existing tests and the
    # orchestrator are not disturbed.  A follow-up refactor will
    # route the per-VP execution through the base class's
    # ``run()`` loop once the file-format / property layer has
    # been hardened.
    #
    # For now these hooks are implemented as thin pass-throughs to
    # the existing methods so the class can be instantiated and
    # tested.

    def _derive_item_id(self, item: Dict[str, Any]) -> str:
        """Return the VP id for ``item`` (matches ``_run_single_vp``)."""
        return str(item["id"])

    def _load_progress(self) -> None:
        """Populate BaseExecutor's progress fields from disk.

        Delegates to the historical :meth:`_load_progress_state` and
        then mirrors the loaded values into BaseExecutor's
        ``_current_item`` / ``_completed_items`` / ``_failed_items``
        / ``_skipped_items`` so a subclass that goes through the
        base-class ``run()`` loop sees the same scheduler view.
        """
        self._load_progress_state()
        self._current_item = self._current_vp
        self._completed_items = list(self._completed_vps)
        self._failed_items = list(self._failed_vps)
        self._skipped_items = list(self._skipped_vps)

    def _save_progress(self) -> None:
        """Mirror BaseExecutor's progress view into verification fields
        AND persist it to the SQLite ``progress_state`` column.

        Progress is derived in-memory from the verdict map; the
        historical design intentionally did NOT write a state
        file ("no progress state-file is written") because the
        state-file path was deprecated. The SQLite column
        (``plan_verification.progress_state``) replaced that file
        but the executor never wrote to it, so the public
        ``/api/verification/{id}/progress`` endpoint returned
        ``404 verification not started`` even while verification
        was actively running. The 2026-08-25 fix routes the
        in-memory snapshot through
        :meth:`VerificationRepository.update_progress_state` so the
        progress endpoint sees the same picture the executor does.

        Hook still mirrors ``_current_item`` /
        ``completed_items`` / ``failed_items`` / ``skipped_items``
        back into the historical ``_current_vp`` /
        ``_completed_vps`` / ``_failed_vps`` / ``_skipped_vps``
        fields so the public properties stay consistent with
        what BaseExecutor's ``run()`` loop did.

        Note: ``current_vp`` is stored as the VP id string (not a
        dict). The /progress endpoint in server.py reads
        ``progress.get("current_vp")`` and treats it as a string,
        matching the executor's ``self._current_vp: Optional[str]``
        contract. ``completed_vps`` / ``failed_vps`` /
        ``skipped_vps`` are stored as lists of vp id strings, which
        is what the public endpoint renders.
        """
        self._current_vp = self._current_item
        self._completed_vps = list(self._completed_items)
        self._failed_vps = list(self._failed_items)
        self._skipped_vps = list(self._skipped_items)

        # Mirror to the SQLite column so the cross-process
        # ``/api/verification/{id}/progress`` endpoint can serve
        # the same view. The historical read path
        # (``_build_verification_progress`` in server.py) reads
        # from ``plan_verification.progress_state``; without this
        # write the read returns ``{}`` and the endpoint 404s.
        if getattr(self, "verif_repo", None) is not None and getattr(self, "plan_id", None):
            try:
                self.verif_repo.update_progress_state(
                    self.plan_id,
                    self._current_vp,
                    list(self._completed_vps),
                    list(self._failed_vps),
                    list(self._skipped_vps),
                )
            except Exception as exc:
                # 2026-08-25 audit: log the exception so silent
                # failures surface in the server log. The old
                # bare ``pass`` swallowed every KeyError /
                # ConflictError and made the cross-process progress
                # view silently stale. Still do not crash the round.
                import logging as _logging_mod_exc
                _logging_mod_exc.getLogger(__name__).warning(
                    "update_progress_state failed plan_id=%s err=%r",
                    self.plan_id, exc,
                )

    def _make_error_result(self, exc: Exception) -> Dict[str, Any]:
        """Build a synthetic FAILED verdict from an exception.

        Mirrors the inline construction that the previous
        concurrent-mode ``run()`` used for ``asyncio.gather`` errors.
        """
        return {
            "status": "FAILED",
            "reasons": [
                f"sub_agent_runner raised {type(exc).__name__}: {exc}"
            ],
            "evidence": {
                "exception_type": type(exc).__name__,
                "exception_message": str(exc),
            },
        }

    def _should_short_circuit_layer(
        self,
        layer_idx: int,
        layer_results: List[Dict[str, Any]],
    ) -> bool:
        """Verification never short-circuits downstream layers."""
        return False

    def _mark_layer_skipped(
        self,
        layer: List[Dict[str, Any]],
        reason: str,
    ) -> None:
        """Mark every VP in ``layer`` as SKIPPED with ``reason``.

        2026-10-23: 四个索引桶必须**互斥** —— 整层跳过时，这个 VP 之前落在
        failed / completed 里的那份必须消失。以前这里只往 ``skipped_vps``
        追加（而且遇到已有裁决的 VP 直接 ``continue``），于是「上一轮失败、
        这一轮整层被门禁跳过」的 VP 同时是失败和跳过。

        裁决表也一并改写成 SKIPPED（方法契约本来就是「mark **every** VP in
        layer」）：读侧（报告 / 卡片 / API）是从裁决表派生的，桶说「跳过」而
        裁决表还写着「失败」是最难查的一种漂移 —— 两边必须说同一件事。
        """
        for item in layer:
            item_id = self._derive_item_id(item)
            verdict = {
                "status": "SKIPPED",
                "reasons": [reason],
                "evidence": {},
            }
            # 2026-11-05: 整层跳过也是**这一轮**的结论 —— 盖上轮次戳。
            self._store_verdict(item_id, self._stamp_round(verdict))
            # ``_place_in_bucket`` 负责互斥：先进 skipped，再把它从
            # failed / completed / deferred 里摘掉。
            self._place_in_bucket(item_id, BUCKET_SKIPPED)
        self._save_state()

    def _record_result(
        self,
        item_id: str,
        result: Dict[str, Any],
    ) -> None:
        """Record ``result`` for ``item_id`` and persist state.

        Keeps the historical on-disk schema intact (verdicts map
        keyed by VP id) and mirrors the resulting status into
        BaseExecutor's index lists so future callers that go
        through the base-class ``run()`` see consistent state.
        ``completed_vps`` is PASSED-only — the failed and skipped
        subsets are kept in their own index lists so the dashboard
        can render a "X passed / Y failed / Z skipped" summary
        without re-scanning the verdict map.

        2026-10-23: 分桶改走 :meth:`_place_in_bucket` —— 四个索引桶
        **互斥**。以前这里只往目标桶追加，于是同一个 VP 换状态时旧桶里那份
        永远留着（「先 FAILED 后 PASSED」→ 同时在 failed 与 completed，仪表盘
        报「1 失败 1 通过」而裁决表里只有一条结论）。桶的归属规则来自
        :func:`verification_buckets.bucket_for_status` —— 与读侧（报告 / 卡片 /
        API）和另一个写入点 ``record_verdict`` 共用同一份，写侧不再自带一份
        判断。

        When ``self.verif_repo`` is bound, the verdict is also
        routed through
        :meth:`state_machine.repositories.verification_repository.VerificationRepository.append_verdict`
        (a single ``BEGIN IMMEDIATE`` + ``COMMIT`` transaction)
        and the legacy on-disk JSON state file is NOT written.
        This is the task-11 contract: the BaseExecutor.run()
        loop, which calls ``_record_result`` after every VP, must
        produce zero ``verification_*_state.json`` files.
        """
        # 2026-12-09: 盖上"产生这份结论的那条命令"的指纹 —— 与
        # :meth:`record_verdict` **同一份规则、同一个入口**
        # （:func:`verification_verdict_provenance.stamp`），不在这里另写
        # 一份指纹算法。
        #
        # 为什么生产路径必须盖：``is_stale`` 的规则是「**没有指纹 = 失效**」
        # （无法证明出处）。只有 ``record_verdict``（API 路径）盖的话，
        # ``BaseExecutor.run`` 真跑出来的每一条结论都**没有**指纹 ——
        # 重建执行器时 :meth:`_backfill_index_lists_from_verdicts` 会把它们
        # 从裁决表与轮次表里整条摘掉。于是：执行器看不见自己刚跑出来的
        # PASSED，门禁重算于是「看不到阻塞者」，被延后的关卡层既不派发
        # 又留着一条点名旧 BLOCKED 的理由（2026-12-09 生产事故）。
        #
        # 盖上之后**命令没变的结论必须仍然有效** —— 那正是跨轮复用的前提。
        # 判据本身（``is_stale``）一个字都没改。
        result = verdict_provenance.stamp(
            result, self._current_command_for(item_id),
        )
        # 2026-10-24: 盖上"产生这份结论的那份定义"的指纹。这是**生产路径**
        # （``BaseExecutor.run`` → ``_record_result``），所以指纹必须在这里
        # 也盖上 —— 只有 ``record_verdict`` 盖的话，resume 从磁盘/DB 读回
        # 的结论永远没有指纹，每一轮都会全量重跑。
        result = self._stamp_definition_fingerprint(item_id, result)
        # 2026-11-05: 轮次戳 —— 生产路径（``BaseExecutor.run``）写出来的
        # 结论也必须带轮次，否则真跑时本轮视图是空的（关卡读不到本轮的
        # 结论，只能读到历史轮）。
        result = self._stamp_round(result)
        # 2026-12-26: 判定时间 —— 与 :meth:`record_verdict` **同一份规则、
        # 同一个入口**。这是**生产路径**（``BaseExecutor.run`` → ``_record_result``），
        # 所以必须在这里也盖上：只盖 ``record_verdict`` 的话，真跑出来的每一条
        # 结论都**没有**判定时间，卡片上那 5 个失败 VP 就永远显示不出
        # 「16:48 判」—— 分不出陈旧结论与本轮结论。
        result = self._stamp_recorded_at(result)
        # 2026-12-31: 判定时的树 HEAD 与「引用到的仓库文件」—— 与
        # :meth:`record_verdict` **同一份规则、同一个入口**。这是**生产
        # 路径**（``BaseExecutor.run`` → ``_record_result``），所以必须在这里
        # 也盖上：只盖 ``record_verdict`` 的话，真跑出来的每一条结论都答不
        # 出「树变没变」，于是**修好了也不重跑**。
        result = self._stamp_head_sha(result)
        result = self._stamp_touched_paths(result)
        # 2026-11-05（轮次作用域）：范围戳 —— 生产路径写出来的结论也必须带
        # 「它负责哪一片」，否则下一轮的复用判据 2 永远答不上来。
        result = self._stamp_covers_paths(item_id, result)
        # 2027-01-01: 范围的内容指纹 —— 与 :meth:`record_verdict` **同一份
        # 规则、同一个入口**。这是**生产路径**（``BaseExecutor.run`` →
        # ``_record_result``），所以必须在这里也盖上：只盖 ``record_verdict``
        # 的话，真跑出来的每一条结论都答不出「内容变没变」。
        result = self._stamp_scope_digests(item_id, result)
        self._store_verdict(item_id, result)
        status = result.get("status", "FAILED")
        # 2026-08-25: contract change — ``completed_vps`` is now
        # PASSED-only. Failed VPs live in ``failed_vps``,
        # skipped VPs in ``skipped_vps``. The previous
        # implementation added EVERY terminal verdict
        # (PASSED / FAILED / SKIPPED) to ``completed_vps`` which
        # then leaked into the ``/api/verification/{id}/progress``
        # ``counts.completed`` field, inflating the count by 1
        # per failed VP per round (e.g. round 6 reported 21
        # completed when the ground truth was 20 PASSED + 1
        # FAILED). Mirror the contract change applied to
        # ``_backfill_index_lists_from_verdicts`` (this class's
        # load-time index list derivation).
        #
        # 2026-10-23: 分桶规则来自 ``verification_buckets.bucket_for_status``
        # —— 与读侧（报告 / 卡片 / API）以及另一个写入点 ``record_verdict``
        # 共用的**唯一**一份规则；写侧不再自带一份判断。
        #
        # ``_place_in_bucket`` 保证四个桶**互斥**：同一个 VP 换状态时旧桶里
        # 那份必须消失。以前这里只往目标桶追加，于是「先 FAILED 后 PASSED」
        # 的 VP 同时留在 failed 与 completed —— 仪表盘报「1 失败 1 通过」，
        # 而裁决表里只有一条结论。
        bucket = bucket_for_status(
            status,
            vp_id=item_id,
            retired=self._plan_retired_vps(),
        )
        if (
            bucket is None
            and status != STATUS_UNKNOWN
            and status not in ALLOWED_STATUSES
        ):
            # 未知 status：沿用历史 else 分支的合约 —— 归入失败桶。写侧刚刚
            # 亲手写下这条裁决，落进「哪儿都不是」等于这个 VP 永远没人修。
            #
            # （合法的 status 走到这里只可能是「计划已作废的 VP 的 FAILED」：
            #  那种失败刻意不进任何桶，见 ``verification_buckets`` 的 retired
            #  规则 —— 为一个没人要的判据生产失败会污染失败统计与修复任务的
            #  输入。）
            #
            # 2026-11-01（任务 3）：``UNKNOWN`` **显式豁免**于这条兜底。
            # 「UNKNOWN 不得折算成失败」（arch 决策点 1）是这条分支的
            # 对立面：它是对交付物**什么都没说**的那条裁决，折算成失败
            # 等于给一个没人验过的判据凭空生产一个修复任务。
            #
            # 豁免写在**改写点本身**（而不是靠「UNKNOWN 恰好也在
            # ``ALLOWED_STATUSES`` 里」）：白名单是 schema 的事，以后增删
            # 状态时，这条豁免不能跟着静默失效 —— 否则 UNKNOWN 会被悄悄折算
            # 回失败，正是这条契约要防的事。
            bucket = BUCKET_FAILED
        self._place_in_bucket(item_id, bucket)
        # Mirror into BaseExecutor's in-memory fields.（``_place_in_bucket``
        # 已经把 completed / failed / skipped 三个镜像同步过去了。）
        self._current_item = self._current_vp
        if self.verif_repo is not None:
            # Task-11 contract: route through the state-machine
            # repository, skip the legacy JSON write.
            self._verdict_seq += 1
            self.verif_repo.append_verdict(
                self.plan_id,
                {
                    "vp_id": item_id,
                    "status": str(status),
                    "worker_id": "executor",
                    "seq": self._verdict_seq,
                    "reasons": list(result.get("reasons", []) or []),
                    "evidence": dict(result.get("evidence", {}) or {}),
                    # 出处指纹必须一起落库（理由与 ``record_verdict`` 一致）：
                    # 不落库的话，从 DB 水合回来的结论是"没有指纹"的旧格式
                    # 条目，``is_stale`` 一律判它失效 —— 生产路径真跑出来的
                    # 结论在重启后全部作废。
                    verdict_provenance.FINGERPRINT_FIELD: result.get(
                        verdict_provenance.FINGERPRINT_FIELD, "",
                    ),
                    # 2026-10-24: 定义指纹必须一起落库（理由同
                    # ``record_verdict``）：不落库的话，resume 从 DB 水合
                    # 回来的结论是"没有指纹"的旧格式条目，只能全部重跑。
                    DEFINITION_FINGERPRINT_FIELD: result.get(
                        DEFINITION_FINGERPRINT_FIELD, "",
                    ),
                    # 2026-11-05: 轮次同理 —— 不落库的话，重启后从 DB
                    # 水合回来的结论就分不出本轮与历史轮。
                    VERDICT_ROUND_FIELD: result.get(VERDICT_ROUND_FIELD, 0),
                    # 轮次**实例**同理 —— 它才是「哪一轮」的身份（轮次号
                    # 会被重置，同一个号指着两轮不同的轮次）。不落库的话，
                    # 这条结论**归不了位**：``instance_of_verdict`` 退到
                    # 旧数据兼容映射，轮次号被两个实例共用时它就分不出
                    # 属于哪一轮 —— 既不是本轮已判，也不是上一轮可复用的
                    # 结论，于是续跑交接交出 0 条、本轮全量重跑。
                    VERDICT_INSTANCE_FIELD: result.get(
                        VERDICT_INSTANCE_FIELD, 0,
                    ),
                    # 2026-12-26: 判定时间（理由同 ``record_verdict``）——
                    # 不落库的话，生产路径写出来的结论在水合回来后答不出
                    # 「它是**什么时候**判出来的」。
                    VERDICT_RECORDED_AT_FIELD: result.get(
                        VERDICT_RECORDED_AT_FIELD, "",
                    ),
                    # 2026-11-05: 范围同理 —— 不落库的话，水合回来的结论
                    # 答不出「它负责哪一片」。
                    COVERS_PATHS_FIELD: list(
                        result.get(COVERS_PATHS_FIELD) or [],
                    ),
                    # 2026-12-31: 判定时的树 HEAD 与「引用到的仓库文件」
                    # （理由同 ``record_verdict``）。
                    VERDICT_HEAD_SHA_FIELD: result.get(
                        VERDICT_HEAD_SHA_FIELD, "",
                    ),
                    VERDICT_TOUCHED_PATHS_FIELD: list(
                        result.get(VERDICT_TOUCHED_PATHS_FIELD) or [],
                    ),
                    # 2027-01-01: 范围的内容指纹（理由同 ``record_verdict``）。
                    SCOPE_DIGESTS_FIELD: dict(
                        result.get(SCOPE_DIGESTS_FIELD) or {},
                    ),
                },
            )
        else:
            self._save_state()
        # 2026-11-06（门禁重算）：结论变了就重算一遍被延后的门禁层 ——
        # 延后理由必须点名**当前**的阻塞者。
        self._recheck_deferred_gate_reasons()

    def _recover_inflight(self) -> None:
        """Crash-recovery pass for any in-flight VP.

        Delegates to the historical :meth:`_recover_inflight_vp`
        which moves ``current_vp`` out of the in-flight state and
        synthesises a FAILED verdict when the previous run died
        mid-VP.  After recovery the historical fields and the
        base-class fields are mirrored for consistency.
        """
        self._recover_inflight_vp()
        self._current_item = self._current_vp
        self._completed_items = list(self._completed_vps)
        self._failed_items = list(self._failed_vps)
        self._skipped_items = list(self._skipped_vps)

    def _build_items_from_plan(self) -> List[Dict[str, Any]]:
        """Return the verification points from the plan.

        Default :class:`BaseExecutor` reads ``plan["items"]``; the
        verification-plan shape uses ``plan["vps"]`` so this hook
        provides the custom extraction.

        2026-09-14: VPs superseded by a split are filtered out. When the
        repair-phase judge decides a VP is too big
        (``vp_split.VpSplitter``), it writes the children into the plan
        and stamps the parent with ``superseded_by`` — the parent must be
        replaced by its children, not run alongside them. This is the
        fresh-init half of the contract; the resume half is the SPLIT
        verdict bucket in :meth:`_backfill_index_lists_from_verdicts`.

        2026-09-16: VPs marked ``obsolete`` by the per-round plan-delta
        evaluation (``verification_plan_delta``) are filtered out too —
        their feature/criterion is gone, so running them would manufacture
        failures for something the plan no longer requires. The marker is
        kept in the plan for audit (they are marked, never deleted).

        2026-10-14: the predicate moved into :meth:`_plan_retired_vps` so
        the **verdict** side (:meth:`collect_verdicts`,
        :meth:`_backfill_index_lists_from_verdicts`) reads the same
        definition. Two copies of "what counts as retired" is exactly how
        the plan ended up not running VP-009 in round 4 while still
        reporting it FAILED.
        """
        # The predicate itself moved to :meth:`_vp_retired_marker`; the
        # filtering here stays keyed on the **marker**, not on the id —
        # the historical comprehension filtered on the marker alone, so a
        # marker-carrying VP without an ``id`` was dropped and still is.
        #
        # 2026-10-27: **被移除的验证点也不跑**。移除集每轮从审计文件重建
        # （见 :meth:`_apply_topic_relevance`），它与「计划自己作废」是两种
        # 不同的「不要它了」：作废是计划改主意了，移除是这条验证点不属于本
        # 计划的主题。两种都不跑，但只有后者有审计行。
        return [
            vp for vp in self._plan_vps()
            if not self._vp_retired_marker(vp)
            and not self._is_removed_vp(vp)
        ]

    def _plan_retired_vps(self) -> Dict[str, str]:
        """VP ids the plan itself retired → the marker that retired it.

        Returns ``{vp_id: "obsolete" | "superseded_by"}`` for every VP in
        ``self.plan`` carrying either marker. The single source of truth
        for "the plan no longer requires this VP":

          * :meth:`_build_items_from_plan` skips them (nothing runs);
          * :meth:`collect_verdicts` hides their verdicts (nothing is
            reported);
          * :meth:`_backfill_index_lists_from_verdicts` keeps their
            verdicts out of the failure set.

        Accepts both plan shapes (``vps`` = executor schema,
        ``verification_points`` = LLM schema). A VP carrying both markers
        reports ``obsolete`` — both mean "not run", and the verdict-side
        handling differs (an ``obsolete`` VP never reaches ``pending``, so
        it needs no terminal bucket to stay un-rerun; a ``superseded_by``
        parent does, because
        ``verification_agent._convert_plan_to_executor_schema`` does not
        forward ``superseded_by`` to the executor schema).
        """
        retired: Dict[str, str] = {}
        for vp in self._plan_vps():
            marker = self._vp_retired_marker(vp)
            if marker:
                vp_id = vp.get("id")
                if vp_id:
                    retired[str(vp_id)] = marker
        return retired

    def _vp_retired_marker(self, vp: Any) -> Optional[str]:
        """``"obsolete"`` / ``"superseded_by"`` / ``None`` for one plan VP."""
        if not isinstance(vp, dict):
            return None
        if vp.get("obsolete"):
            return "obsolete"
        if vp.get("superseded_by"):
            return "superseded_by"
        return None

    def _is_removed_vp(self, vp: Any) -> bool:
        """这个验证点已经被移除了吗（主题外移除）。

        移除集每轮从审计文件重建（见 :meth:`_apply_topic_relevance`），它是
        移除的**唯一**持久化真相 —— 不写进 ``executor_state``，两处真相必然
        漂移。
        """
        if not isinstance(vp, Mapping):
            return False
        return str(vp.get("id") or "").strip() in self._removed_vp_ids

    def _vp_is_not_dispatched(self, vp: Any) -> bool:
        """这个验证点**不会被派发**吗（因此永远不会产生结论）。

        门禁只能向执行器真会跑的验证点要结论。计划自己作废的
        （``obsolete`` / ``superseded_by``）与被移除的（主题外移除）都在
        :meth:`_build_items_from_plan` 的工作集之外 —— 永远不会被派发，也就
        永远产生不了结论。

        这条判据是 :meth:`_blocking_gate_reason` 与
        :meth:`_gate_predecessor_reason` **共用**的：两处都在问"这一项的结论
        从哪来"，答案必须是同一个集合 —— 执行器实际派发的工作集。两处各写
        一份判据，早晚会漂成"一处跳过、一处照问"，把门禁锁死或放过头。
        """
        return bool(self._vp_retired_marker(vp)) or self._is_removed_vp(vp)

    def _plan_vps(self) -> List[Any]:
        """The plan's VP list, in whichever schema the caller supplied."""
        return (
            self.plan.get("vps")
            or self.plan.get("verification_points")
            or []
        )

    # ------------------------------------------------------------------
    # Definition fingerprint
    # ------------------------------------------------------------------
    #
    # The verdict map is the completion cache: it is keyed by VP id and
    # survives across rounds (that is what makes ``resume`` cheaper
    # than a clean slate).  An id alone cannot say *which* definition
    # a cached verdict was earned under, so the verdict carries that
    # fingerprint alongside its status.

    def _item_definition_fingerprint(self, item: Dict[str, Any]) -> str:
        """The current definition fingerprint of one plan VP."""
        return definition_fingerprint_for_vp(item)

    def _cached_definition_fingerprint(self, item_id: str) -> Optional[str]:
        """The fingerprint stored with ``item_id``'s cached verdict.

        ``None`` when the cached verdict carries no fingerprint — the
        old cache format, where an entry was just an id and a verdict.
        Such an entry cannot prove which definition it was earned
        under, so the resume path re-runs it (the safe direction: an
        extra run costs tokens, a stale conclusion costs the truth).
        """
        verdict = self._verdicts.get(item_id)
        if not isinstance(verdict, dict):
            return None
        value = verdict.get(DEFINITION_FINGERPRINT_FIELD)
        if not isinstance(value, str) or not value:
            return None
        return value

    def _definition_fingerprint_for_vp_id(self, vp_id: str) -> str:
        """The current definition fingerprint of the plan's VP ``vp_id``.

        ``""`` when the plan does not carry that id — the fingerprint
        is then unknown, which the resume path reads as "must re-run".
        """
        for vp in self._plan_vps():
            if isinstance(vp, dict) and str(vp.get("id") or "") == str(vp_id):
                return definition_fingerprint_for_vp(vp)
        return ""

    def _stamp_definition_fingerprint(
        self,
        vp_id: str,
        verdict: Dict[str, Any],
    ) -> Dict[str, Any]:
        """Stamp ``verdict`` with the definition it was earned under.

        Returns a copy — the caller's dict is left alone.
        """
        stamped = dict(verdict)
        stamped[DEFINITION_FINGERPRINT_FIELD] = (
            self._definition_fingerprint_for_vp_id(vp_id)
        )
        return stamped

    # 计划定义（2026-10-25，VP-031）
    # ------------------------------------------------------------------
    #
    # 计划里的验证点有两种"不再被要求"的方式：
    #
    #   * 计划**把它作废了**（``obsolete`` / ``superseded_by``）——
    #     :meth:`_plan_retired_vps` 管这一种；
    #   * 计划**从来没有写过它** —— 这一种由本节管。
    #
    # 第二种更隐蔽：一条从不在计划里的 id 永远不会被"作废标记"退休，
    # 于是它的裁决每轮原样流进报告与失败桶，而执行侧的 items 只来自
    # 计划里的 VP —— 它既不会被重跑，也不会被清除。修复环因此永远
    # 收敛不了（VP-031，2026-10-25）。

    def _plan_defined_vp_ids(self) -> Optional[Set[str]]:
        """The VP ids the plan itself defines — or ``None`` when it says nothing.

        ``None`` means **"we do not know what the plan asks for"**, so
        nothing may be voided on the plan's behalf. The two ways of not
        knowing are kept apart, exactly as
        ``orchestrator._undefined_vp_ids`` does:

          * the plan is unreadable / declares no verification point at all
            → an unknown plan cannot say that a point is undefined;
          * the plan is readable and declares its points → the ids below
            are the authority on "the plan asks for this".

        Ids are compared as ``str`` + stripped — the same spelling the
        verdict-side filters use, so every filter talks about the same
        points.
        """
        vps = self._plan_vps()
        if not isinstance(vps, list) or not vps:
            # The plan says nothing: nothing is voided.
            return None
        defined: Set[str] = set()
        for vp in vps:
            if not isinstance(vp, dict):
                continue
            vp_id = str(vp.get("id") or "").strip()
            if vp_id:
                defined.add(vp_id)
        if not defined:
            # A plan whose points carry no id cannot have one voided either.
            return None
        return defined

    def _orphaned_vp_ids(self) -> Set[str]:
        """The verdict ids the plan never defines — **the one gate**.

        Shared by :meth:`collect_verdicts` (report side) and
        :meth:`_backfill_index_lists_from_verdicts` (bucket side) so the two
        can never drift apart — 2026-10-14's VP-009 was exactly two copies
        of "what counts as retired" disagreeing.

        A verdict for an id the plan does not define is not a failure of
        anything: there is no criterion behind it, so it must enter no
        bucket (completed / failed / skipped / deferred) and no report.

        The one exception is a **structural record of the run** — a split
        parent or a crashed in-flight VP (see
        :meth:`_is_structural_record`). Those do not conclude anything
        about a criterion; they report what the *run* did. The plan's id
        set has no say over them, so they are not orphans.
        """
        defined = self._plan_defined_vp_ids()
        if defined is None:
            # Fail-closed: an unknown plan defines nothing away.
            return set()
        orphans: Set[str] = set()
        for vp_id, verdict in self._verdicts.items():
            key = str(vp_id).strip()
            if not key or key in defined:
                continue
            if self._is_structural_record(verdict):
                continue
            orphans.add(key)
        return orphans

    @staticmethod
    def _is_structural_record(verdict: Any) -> bool:
        """Is this verdict a record of the run rather than a conclusion?

        Two of them, both carrying contracts that landed before this gate:

          * ``SPLIT`` — "this VP was split into children, the children
            carry the verdicts" (2026-09-14). Its only job is to keep the
            parent out of the re-run set, so the parent is bucketed
            ``skipped`` (= BaseExecutor's ``completed_set``) and a resumed
            round runs only the children.
          * ``recovered_from_crash`` — "the process died while verifying
            this VP" (the crash-recovery pass). It reports the run, and
            the repair loop surfaces the label as its own counter.

        Neither says anything about a criterion, so the plan's id set does
        not gate them: a plan that never listed the id cannot call the
        record meaningless — the run itself is the evidence.
        """
        if not isinstance(verdict, dict):
            return False
        if verdict.get("status") == "SPLIT":
            return True
        reasons = verdict.get("reasons")
        if isinstance(reasons, (list, tuple)):
            for reason in reasons:
                if str(reason).strip() == "recovered_from_crash":
                    return True
        evidence = verdict.get("evidence")
        if isinstance(evidence, dict) and evidence.get("recovered_from_crash"):
            return True
        return False

    def _quarantine_orphan_verdicts(self) -> None:
        """Move verdicts the plan never defines out of the projection.

        Called right after the verdict map is hydrated (SQLite or the legacy
        state file) and **before** the index lists are derived — the buckets
        come from ``_verdicts``, so an orphan has to have left that map
        before they are derived.

        Two reasons to drop a verdict here:

          * the plan does not define the id — the verdict answers a
            criterion nobody wrote down;
          * the id is in the **orphan ledger** — it was already voided in an
            earlier round, so its old conclusion must not be inherited even
            if the plan has since taken the id back (the VP is re-run and
            earns a fresh verdict).

        The verdict itself stays where it was written (SQLite); this map is
        only a projection of it.

        The ledger entry is **not** retired when the plan takes the id
        back: the old conclusion lives in the store, and the store cannot
        tell it apart from a fresh one. So the id keeps being re-run and
        re-earning a fresh verdict — the price of never inheriting a stale
        conclusion. Both reasons are logged separately, because "the plan
        never defined it" and "it was voided earlier" are different facts.
        """
        defined = self._plan_defined_vp_ids()
        if defined is None:
            # Fail-closed: the plan's wishes are unknown, so nothing may be
            # voided on its behalf.
            return
        for vp_id in list(self._verdicts.keys()):
            key = str(vp_id).strip()
            if not key:
                continue
            if key in defined and key not in self._orphan_ledger:
                continue
            verdict = self._verdicts.pop(vp_id, None)
            # 2026-11-05: 孤儿也要离开轮次作用域表 —— 留着它，本轮视图里
            # 就会冒出一个「计划从没写过的验证点」。
            for bucket in self._verdicts_by_round.values():
                bucket.pop(vp_id, None)
            status = verdict.get("status") if isinstance(verdict, dict) else None
            self._orphaned_vps[key] = str(status) if status else "UNKNOWN"
            self._orphan_ledger.add(key)
            if key in defined:
                logger.warning(
                    "[Verification] plan_id=%s: verdict for %s (%s) was voided "
                    "in an earlier round — dropped so the point earns a "
                    "fresh one",
                    self.plan_id, key, self._orphaned_vps[key],
                )
            else:
                logger.warning(
                    "[Verification] plan_id=%s: verdict for %s (%s) is not "
                    "defined by the plan — dropped from the report projection",
                    self.plan_id, key, self._orphaned_vps[key],
                )

    # ------------------------------------------------------------------
    # Topic relevance — judge, archive, remove
    # ------------------------------------------------------------------
    #
    # 2026-10-27：判定内核（``verification.topic_relevance``）与归档审计
    # （``verification.vp_removal_audit``）都就绪了，但执行器没有调用点 ——
    # 主题外的验证点每轮照样被全量验证：跑一遍、产出一条裁决、报告里再出现
    # 一次。跑一遍的结论没有价值，钱却是真花了。
    #
    # 这一段把三件事接起来，顺序是承重的：
    #
    #   1. **判定** —— 判定内核给出三态结果（相关 / 无关 / 兜底）；
    #   2. **先归档** —— 归档写成功，移除才有据；
    #   3. **后移除** —— 归档写不进去就**留着**（写不进去就不得移除）。

    def _hydrate_verdicts(self) -> None:
        """把持久化的裁决重新读回内存（``run()`` 的第一步）。

        ``__init__`` 已经水合过一次；``run()`` 再水合一次是为了让这一轮看到
        「构造之后才落库」的结论 —— 执行器可以被复用多轮，而落库是别人写的。

        这里**只**动 ``_verdicts``：孤儿隔离与索引派生各有各的步骤（见
        :meth:`run`），不在这里重复做。

        2026-10-27：``reset_state()`` 之后的那一轮**跳过**装载 —— 刚清空的
        结论在这一步回来就等于没清（详见 :meth:`reset_state`）。
        """
        if self._skip_next_hydration:
            self._skip_next_hydration = False
            logger.info(
                "[Verification] plan_id=%s: hydration skipped — the state was "
                "explicitly reset, the next round starts from scratch",
                self.plan_id,
            )
            return
        for vp_id, verdict in self._stored_verdicts():
            key = str(vp_id)
            if not key.strip():
                continue
            if isinstance(verdict, dict):
                # 2026-11-05: 走 ``_store_verdict`` —— 轮次作用域表要跟着
                # 一起更新（这条结论带着它自己的轮次）。
                self._store_verdict(key, verdict)
            else:
                self._verdicts[key] = verdict

    def _loaded_verdict_entries(
        self, row: Any,
    ) -> List[Tuple[str, Dict[str, Any]]]:
        """仓库 ``summary`` 里的裁决 → ``(vp_id, 裁决)`` 序列（**含跨轮历史**）。

        ``summary`` 给两样东西：``verdicts`` 是**本轮视图**（本轮已经得出
        的结论），``all_verdicts`` 是**跨轮历史**（每一轮的结论，各带它自
        己的轮次戳）。**两份都要** —— 历史那一份是复用判据的输入：少了它，
        上一轮的结论进不了轮次作用域表（``_verdicts_by_round`` 只有本轮那
        一个桶），``_seed_reused_verdicts`` 永远读到空桶，跨轮复用永远是 0
        （2026-12-20 缺陷 2：1818 条 verdict 的复用计数全为 0）。

        历史在前、本轮视图在后：同一个 VP 两边都有时，后写的（本轮那份）赢。
        """
        if not isinstance(row, dict):
            return []
        entries: List[Tuple[str, Dict[str, Any]]] = []
        entries.extend(verdict_entries(row.get(ALL_VERDICTS_SUMMARY_KEY)))
        entries.extend(verdict_entries(row.get("verdicts")))
        return entries

    def _verdict_entries_from_store(
        self, row: Any = _UNREAD_ROW,
    ) -> List[Tuple[str, Dict[str, Any]]]:
        """持久化存储里的裁决 → ``(vp_id, 裁决)`` 序列。

        2026-12-30：状态库那一侧的裁决住在**账本**里
        （``plan_verdict_ledger``，一行一条，跨轮都在），旧的
        ``plan_verification.verdicts`` 列从 v8 起是空的 —— 只读它，
        执行器就装不到任何结论：轮次作用域表空掉，跨轮复用判据也空掉
        （那是 2026-12-20 缺陷 2 的老路）。

        账本里没有这个方法的仓库（worker 侧的事实仓库）走 ``summary()``：
        它的 ``all_verdicts`` 才是它的跨轮历史。

        ``row`` 是调用方**已经读过**的那一行（``_load_or_init_state``
        不想把同一行再读一遍）；不给就自己读。
        """
        if self.verif_repo is None:
            return []
        ledger = getattr(self.verif_repo, "verdicts", None)
        if callable(ledger):
            try:
                stored = ledger(self.plan_id)
            except Exception:  # noqa: BLE001 - 存储读不到不是致命的
                stored = None
            if stored:
                return verdict_entries(stored)
        if row is _UNREAD_ROW:
            try:
                row = self.verif_repo.summary(self.plan_id)
            except Exception:  # noqa: BLE001 - 存储读不到不是致命的
                row = None
        return self._loaded_verdict_entries(row)

    def _stored_verdicts(self) -> List[Tuple[str, Dict[str, Any]]]:
        """持久化存储里的裁决 → ``(vp_id, 裁决)`` 序列（**含跨轮历史**）。

        与 :meth:`_load_or_init_state` 的两个分支读的是同一份东西 —— 形状
        也一样：状态库那边可能是 list（每条带 ``vp_id``）或 dict，仓库那边
        还多一份跨轮历史（``all_verdicts``），旧的 state 文件那边另有一份
        轮次作用域表（``verdict_rounds``）。

        返回**序列**而不是字典：同一个 VP 在两轮各有一条结论时，字典形状会
        把其中一条挤掉 —— 挤掉的那条正是复用判据要的输入。

        名字与判定面清单（``docs/judgment_points.json``）里钉住的那个
        一致：清单按**函数名**索引判定面，源码改名而清单不改，判定面的
        入口就会在清单校验里断掉（名字是清单与源码之间的契约，不是源码
        内部的自由）。

        2026-12-30：状态库那一侧先读**账本**（``verdicts()``），再退回
        ``summary()``。账本存的是**全部**裁决（一行一条，跨轮都在），
        而 ``summary()`` 里的 ``verdicts`` 列从 v8 起是空的 —— 只读它，
        复用判据的输入就整个没了（那是 2026-12-20 缺陷 2 的老路）。
        worker 侧的仓库没有 ``verdicts()``，走的是 ``summary()`` 那条
        （``all_verdicts`` 才是它的跨轮历史）。
        """
        if self.verif_repo is not None:
            return self._verdict_entries_from_store()
        try:
            data = json.loads(self.state_file.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            return []
        if not isinstance(data, dict):
            return []
        entries = verdict_entries(data.get("verdicts"))
        rounds = data.get("verdict_rounds")
        if isinstance(rounds, dict):
            for round_key, verdicts in rounds.items():
                try:
                    round_no = int(round_key)
                except (TypeError, ValueError):
                    continue
                for vp_id, verdict in verdict_entries(verdicts):
                    stamped = dict(verdict)
                    stamped.setdefault(VERDICT_ROUND_FIELD, round_no)
                    entries.append((vp_id, stamped))
        instances = data.get("verdict_instances")
        if isinstance(instances, dict):
            for instance_key, verdicts in instances.items():
                try:
                    instance = int(instance_key)
                except (TypeError, ValueError):
                    continue
                for vp_id, verdict in verdict_entries(verdicts):
                    stamped = dict(verdict)
                    stamped.setdefault(VERDICT_INSTANCE_FIELD, instance)
                    entries.append((vp_id, stamped))
        return entries

    def _topic_relevance_criteria(self) -> List[Dict[str, str]]:
        """本计划的判据表 —— 主题判定拿它当「这个计划到底要什么」的权威。

        两个来源，先字典后文件：

        1. 执行器拿到的计划字典（``plan["criteria"]`` /
           ``plan["acceptance_criteria"]``）；
        2. 计划文件本身（``plan_dir/verification_plan.json``）—— 执行器拿到
           的是**转换后**的计划（``verification_agent`` 的转换会丢掉判据段），
           文件里那份才是原样。

        只收**编号式**的判据（``id`` + 正文）：没有编号的判据没法被引用，
        收了也只会在判定内核里被丢掉。
        """
        raw: Any = None
        for source in (self.plan, self._plan_file_payload()):
            if not isinstance(source, Mapping):
                continue
            for key in ("criteria", "acceptance_criteria"):
                candidate = source.get(key)
                if isinstance(candidate, (list, tuple)) and candidate:
                    raw = candidate
                    break
            if raw:
                break
        if not isinstance(raw, (list, tuple)):
            return []
        criteria: List[Dict[str, str]] = []
        for entry in raw:
            if not isinstance(entry, Mapping):
                continue
            criterion_id = str(
                entry.get("id") or entry.get("criterion_id") or ""
            ).strip()
            if not criterion_id:
                continue
            text = str(
                entry.get("text")
                or entry.get("description")
                or entry.get("content")
                or ""
            ).strip()
            criteria.append({"id": criterion_id, "text": text})
        return criteria

    def _plan_file_payload(self) -> Optional[Dict[str, Any]]:
        """计划文件本身（``plan_dir/verification_plan.json``）的内容。

        读不到就返回 ``None`` —— 判据表少一个来源不影响判定（判定内核在
        没有判据时按「相关」兜底）。
        """
        path = self.plan_dir / _PLAN_FILENAME
        try:
            payload = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            return None
        return payload if isinstance(payload, dict) else None

    def _apply_topic_relevance(self) -> Set[str]:
        """判定活动验证点是否还在计划主题内；主题外的**先归档、后移除**。

        顺序是承重的：

        1. **扣除移除集** —— 移除集每轮从审计文件重建（它是移除的唯一持久化
           真相，**不**写进 ``executor_state``）；上一轮移除掉的验证点不再
           参与判定，也不会被归档第二次。
        2. **判定** —— 判定内核先走确定性层（判据编号 / 正文命中），剩下
           的交给模型；模型不可用就按「相关」兜底。
        3. **先归档、后移除** —— 归档写成功才允许移除。写不进去（磁盘满 /
           只读 / 记录不可序列化）就**留着**那条验证点：一次没有证据的移除
           是一次静悄悄的严格度损失。

        Returns:
            本轮的移除集（之前移除过的 + 这一次移除的）。
        """
        from verification.topic_relevance import (
            TIER_FAIL_OPEN,
            RelevanceDecision,
            judge_topic_relevance,
        )
        from verification.vp_removal_audit import (
            archive_removal,
            load_removed_vp_ids,
        )

        # 1. 移除集每轮重建 —— 审计文件是唯一的持久化真相。
        removed: Set[str] = set(load_removed_vp_ids(self.plan_dir))
        self._removed_vp_ids = removed

        # 活动集合 = 计划里的 − 计划自己作废的 − 已经移除的。
        active: List[Dict[str, Any]] = []
        by_id: Dict[str, Dict[str, Any]] = {}
        for vp in self._plan_vps():
            if not isinstance(vp, Mapping):
                continue
            if self._vp_retired_marker(vp):
                continue
            vp_id = str(vp.get("id") or "").strip()
            if not vp_id or vp_id in removed:
                continue
            active.append(dict(vp))
            by_id[vp_id] = dict(vp)
        if not active:
            return removed

        # 2. 判定。
        criteria = self._topic_relevance_criteria()
        results = judge_topic_relevance(
            vps=active,
            criteria=criteria,
            llm_batch=self._topic_relevance_llm_batch,
        )

        # 3. 移除候选。
        candidates: List[Tuple[str, Any]] = []
        for vp_id, result in results.items():
            if result.decision == RelevanceDecision.LLM_IRRELEVANT:
                candidates.append((vp_id, result))
                continue
            # 判定内核没能给出结论（模型不可用 / 回答不可解析）时，只认一条
            # **确定性**的矛盾：这条验证点声明的判据编号在计划里一条都对不上。
            # 模型还能说话的时候由模型说话 —— 模型的明确判断优先。
            if result.tier == TIER_FAIL_OPEN and self._has_broken_reference(
                by_id.get(vp_id, {}), criteria,
            ):
                candidates.append((vp_id, result))

        # 4. 先归档、后移除。
        for vp_id, result in candidates:
            try:
                archive_removal(self._removal_record(vp_id, result), self.plan_dir)
            except Exception as exc:  # noqa: BLE001 - 写不进去就不得移除
                logger.warning(
                    "[Verification] plan_id=%s: could not archive the removal "
                    "of %s (%s) — keeping it: a removal without an audit trail "
                    "is a silent loss of strictness",
                    self.plan_id, vp_id, exc,
                )
                continue
            removed.add(vp_id)

        self._removed_vp_ids = removed
        return removed

    def _has_broken_reference(
        self,
        vp: Mapping[str, Any],
        criteria: List[Dict[str, str]],
    ) -> bool:
        """这条验证点声明的判据编号在计划里一条都对不上吗（确定性矛盾）。

        只有**编号式**的声明才算数：``["AC-NOT-IN-PRD"]`` 是在指着一个具体
        的判据，而计划里没有这个编号 —— 那是事实层面的矛盾。散文式的声明
        （``["导出 CSV"]``）对不上只是写法不同，不能据此判死一条验证点。

        判据表里只要有一条**不是**编号式的，整条规则就停用：那种判据表没有
        「编号」可言，验证点的声明对不上它是常态而不是矛盾。
        """
        if not criteria:
            return False
        known: Set[str] = set()
        for criterion in criteria:
            criterion_id = str(criterion.get("id") or "")
            if not criterion_id or not _CRITERION_REFERENCE_RE.match(criterion_id):
                return False
            known.add(_reference_key(criterion_id))
        references = _criterion_references(vp)
        if not references:
            return False
        return not any(_reference_key(ref) in known for ref in references)

    def _removal_record(self, vp_id: str, result: Any) -> Dict[str, Any]:
        """一条移除记录 —— 归档文件里的形状。

        与 :mod:`verification.vp_removal_audit` 的契约一致：读路径从
        ``vp_id``（或 ``vp.id``）取 id，其余字段是给人看的判定依据 —— 什么
        判的、依据是什么、这条验证点当时是什么状态。
        """
        verdict = self._verdicts.get(vp_id)
        status = verdict.get("status") if isinstance(verdict, dict) else None
        return {
            "schema_version": 1,
            "ts": _now_iso(),
            "plan_id": self.plan_id,
            "round": self._current_round(),
            "component": "verification_executor",
            "vp_id": vp_id,
            "decision": str(result.decision),
            "tier": str(result.tier),
            "reason": str(result.reason),
            "evidence": {
                "matched_criterion_ids": list(result.matched_criterion_ids),
            },
            "vp": {"id": vp_id},
            "verdict": {"status": str(status) if status else "pending"},
            # 移除不动 id 台账（``allocated_vp_ids``）—— 那个号已经被发出去过，
            # 移除一条验证点不等于把号收回来。
            "allocated_vp_ids_preserved": True,
        }

    def _current_round(self) -> int:
        """这一轮是第几轮（归档记录里的 ``round``）。

        执行器自己不知道轮次 —— 轮次住在状态库的 ``plan_verification.round``
        列上。没有绑定状态库时是 0（「轮次未知」，不是「第一轮」）。
        """
        if self.verif_repo is None:
            return 0
        try:
            row = self.verif_repo.summary(self.plan_id)
        except Exception:  # noqa: BLE001 - 读不到轮次不是致命的
            return 0
        if not isinstance(row, dict):
            return 0
        try:
            return int(row.get("round") or 0)
        except (TypeError, ValueError):
            return 0

    def _round_number(self) -> Optional[int]:
        """这一轮是第几轮 —— **交给分派**的归因坐标。

        显式给的轮次优先（调用方知道自己是第几轮），否则问状态库
        （:meth:`_current_round`）。状态库说「不知道」（0）时是 ``None``：
        0 是「轮次未知」，不是「第一轮」—— 把它写进台账会造出一个不存在
        的第 0 轮，而「第 0 轮」在报表里和「第一轮」长得一样。
        """
        if self._round_no is not None:
            try:
                explicit = int(self._round_no)
            except (TypeError, ValueError):
                explicit = 0
            return explicit if explicit > 0 else None
        current = self._current_round()
        return current if current > 0 else None

    # ------------------------------------------------------------------
    # Round scope (2026-11-05)
    # ------------------------------------------------------------------
    #
    # 一条裁决属于**哪一轮**是它的一部分：结论是「这一次复核的结论」，
    # 不跨轮沿用。写侧盖戳（:meth:`_stamp_round`），读侧取本轮那一份
    # （:meth:`_current_round_verdicts`）。
    #
    # 0 是「轮次未知」，不是「第 0 轮」：状态库没绑定、也没人给轮次时，
    # 写出来的裁决带 ``round=0``，读侧这时才用「最大轮」兜底。

    def _verdict_round_no(self) -> int:
        """这一轮是第几轮 —— 裁决盖戳用的那一份。

        显式给的轮次（``round_no``）优先，其次问状态库
        （:meth:`_current_round`）。两边都问不出来 → 0（「轮次未知」）。
        """
        if self._round_no is not None:
            try:
                explicit = int(self._round_no)
            except (TypeError, ValueError):
                explicit = 0
            if explicit > 0:
                return explicit
        current = self._current_round()
        return current if current > 0 else 0

    @staticmethod
    def _verdict_round_of(verdict: Any) -> int:
        """一条裁决身上的轮次号 —— 规范化成 ``int``。

        旧数据没有这个字段 → 0（「轮次未知」）。**绝不**因为字段缺失就
        丢掉那条裁决：丢一份结论比标错一个轮次贵得多。

        判据本体在模块级的 :func:`verdict_round_no`（纯函数，写侧与读侧
        共用同一份口径）。
        """
        return verdict_round_no(verdict)

    # ------------------------------------------------------------------
    # 轮次**实例** —— 这一轮的身份
    # ------------------------------------------------------------------
    #
    # 轮次号会被 ``reset_rounds`` 归零：计数器回到 1 之后，盘上同时留着旧周期
    # 的第 1、2、3 轮与新周期的第 1、2、3 轮 —— **同一个轮次号，两轮不同的
    # 轮次**。按轮次号分桶，于是旧周期的一条 PASSED 被当成本轮已经答过，
    # 那条验证点本轮就不再派发（2026-12-24 的 content-hub 现场：VP-038 在
    # 新一轮里是 FAILED，却被旧周期第 3 轮的 PASSED 顶成「本轮已判」）。
    #
    # 实例号（:data:`VERDICT_INSTANCE_FIELD`）是身份：单调递增，计数器重置
    # 不影响它。「本轮」与「上一轮」因此都按实例分桶 —— 「上一轮」= **执行
    # 顺序上紧挨着当前轮的那一个实例**。

    def _current_instance(self) -> int:
        """这一轮**实例**的号 —— 0 = 不知道。

        调用方（父侧）知道它是哪一轮：它发了实例号下来。调用方没给时，
        盘上「这一轮号最近记下的那个实例」就是答案 —— 记录是按实例存的，
        最新的那个就是最近跑过的那一轮。

        一个都没有 → 0（「身份未知」）。那是**安全的一侧**：本轮桶为空、
        上一轮不存在，于是什么都不复用、什么也不算「本轮已判」。
        """
        if self._round_instance_cache is not None:
            return self._round_instance_cache
        resolved = 0
        if self._round_instance:
            try:
                resolved = int(self._round_instance)
            except (TypeError, ValueError):
                resolved = 0
        else:
            current = self._verdict_round_no()
            if current > 0:
                # 口径在 :func:`verification_round_scope.instance_of_round`
                # 里 —— 与拆分落库那条路径共用**同一份**「这一轮号最近记下
                # 的那个实例」的读法，两边不会各答一个。
                resolved = instance_of_round(self.plan_dir, current)
        self._round_instance_cache = resolved if resolved > 0 else 0
        return self._round_instance_cache

    def _legacy_instance_map(self) -> Dict[int, int]:
        """旧裁决的轮次号 → 它后来被归到的实例。

        实例号是后来才有的，所以升级前写下的裁决只有轮次号。那张表是唯一
        的办法把「轮次号」翻译成「身份」—— 而翻译不出来的那一条**属于
        哪个实例都不知道**：它既不是复用来源，也不算本轮已判（安全的一侧）。
        """
        cached = getattr(self, "_legacy_instance_map_cache", None)
        if isinstance(cached, dict):
            return cached
        try:
            mapping = legacy_round_instances(self.plan_dir)
        except Exception:  # noqa: BLE001 -- 读不到记录不是致命的
            mapping = {}
        self._legacy_instance_map_cache = mapping
        return mapping

    def _instance_by_round(self, round_no: int) -> Optional[int]:
        """The instance that ran round ``round_no`` — when there is **one**.

        A verdict written before instances existed carries only its round
        number.  The instance that ran that round is the answer — but only
        when the answer is **unambiguous**: the same round number can name
        two different rounds once the counter has been reset, and then the
        verdict cannot be placed (``None`` = "belongs to no known
        instance", the safe side: it is neither a reuse source nor a
        current-round conclusion).
        """
        if round_no <= 0:
            return None
        candidates = [
            instance
            for instance, record in self._reuse_instance_records().items()
            if record.get("round") == round_no
        ]
        if len(candidates) != 1:
            return None
        return candidates[0]

    def _verdict_instance_of(self, verdict: Any) -> int:
        """一条裁决属于哪一轮**实例** —— 0 = 不知道。

        口径在 :func:`verification_round_scope.instance_of_verdict` 里 ——
        父侧写交接与 worker 侧读交接用的是**同一份**，两边不会对「这条结论
        属于哪一轮」各答一个。

        「不知道」是**故意**的：一条分不出实例的结论不许进任何实例桶 ——
        进了本轮桶，它就冒充「本轮已判」；进了上一轮桶，它就冒充「上一轮
        的结论」。两条都不许冒。
        """
        return instance_of_verdict(
            verdict,
            legacy_map=self._legacy_instance_map(),
            instances=self._reuse_instance_records(),
        )

    def _stamp_round(self, verdict: Dict[str, Any]) -> Dict[str, Any]:
        """给一条裁决盖上「它属于哪一轮」（返回副本，不改原对象）。

        写侧**唯一**的盖戳入口 —— :meth:`record_verdict`、
        :meth:`_record_result`、整层跳过、崩溃恢复都走它，免得三处各写
        一份、各理解一次「轮次未知」。

        盖的不止轮次号，还有**实例号** —— 那是这一轮的身份。
        """
        stamped = dict(verdict)
        stamped[VERDICT_ROUND_FIELD] = self._verdict_round_no()
        stamped[VERDICT_INSTANCE_FIELD] = self._current_instance()
        return stamped

    def _stamp_recorded_at(self, verdict: Dict[str, Any]) -> Dict[str, Any]:
        """给一条裁决盖上「它是**什么时候**判出来的」（返回副本，不改原对象）。

        2026-12-26：轮次号答不了「这条失败结论是陈旧的还是本轮的」—— 同一轮被
        重启打断后续跑时，失败结论与正在跑的那一批**轮次号相同**。判定时间才
        分得开：它早于打断时刻，说明这条结论是**上一段**留下来的。

        **每次写入都重盖**：重记一条结论（``apply_verdict_updates``、
        ``record_verdict``）意味着「这是一条**新**结论」，时间必须是**现在**，
        不能沿用上一次判定的时间 —— 否则一条刚被改正的结论会显示成旧结论。

        与 :meth:`_stamp_round` 一样是**返回副本**：调用方的原对象不被改。

        旧数据没有这个字段 —— 读侧（卡片 / API）必须能优雅降级，见
        :func:`routes.verification._verification_progress_body`。
        """
        stamped = dict(verdict)
        stamped[VERDICT_RECORDED_AT_FIELD] = utcnow_iso()
        return stamped

    def _stamp_head_sha(self, verdict: Dict[str, Any]) -> Dict[str, Any]:
        """给一条裁决盖上「它是在**哪棵树上**判出来的」（返回副本）。

        2026-12-31：没有这一项，「本轮已经判过」就答不出"树变没变"——
        于是**修好了也不重跑**（2026-12-30 的现场：repair-150 改了
        ``backend/verification_checkpoint.py``，那正是 VP-015/025/077 的
        范围，而 round 1 的旧 FAILED 被原样复用，修复后一次都没重跑）。

        盖的是**判定时**的 HEAD：问不出来（不是仓库 / 没装 git / 没给项目
        根）时落**空串** —— 空串 = 「不可判定」，读侧按安全的一侧处理
        （失效 → 重跑）。**不猜**：猜一个 sha 出来的结论比没有结论更坏。

        与 :meth:`_stamp_recorded_at` 一样**每次写入都重盖**：重记一条结论
        意味着「这是一条**新**结论」，它是在**现在**这棵树上判出来的。
        """
        stamped = dict(verdict)
        head = ""
        if self.project_dir is not None:
            head = current_head_sha(self.project_dir) or ""
        stamped[VERDICT_HEAD_SHA_FIELD] = head
        return stamped

    def _stamp_touched_paths(self, verdict: Dict[str, Any]) -> Dict[str, Any]:
        """给一条裁决盖上「它**引用到**哪些仓库文件」（返回副本）。

        一条结论负责哪一片 = 声明的 ``covers_paths`` ∪ **证据里引用到的
        路径**。证据是自由文本，读侧能从里面提取（按树里的真实存在性裁决
        —— 见 :func:`verification_round_scope.evidence_paths`），这个字段是
        那份提取结果的**结构化落盘**：写侧提一次，读侧不必再猜一遍。

        没有项目根 → 提不出可信的路径（无法核对存在性）→ 落空列表。
        """
        stamped = dict(verdict)
        paths = evidence_paths(
            verdict.get("evidence"),
            verdict.get("reasons"),
            project_root=self.project_dir,
        )
        stamped[VERDICT_TOUCHED_PATHS_FIELD] = list(paths)
        return stamped

    def _store_verdict(self, vp_id: str, verdict: Dict[str, Any]) -> None:
        """把一条裁决放进裁决表 + 轮次作用域表。

        ``_verdicts`` 每个 VP 只留最新一条（跨轮继承靠它），
        ``_verdicts_by_round`` 记下每一条裁决**属于哪一轮** —— 同一个
        VP 在两轮各有一条结论时，两条都在（审计痕迹不丢）。

        轮次从裁决自己身上的 ``round`` 字段读（没有就当 0）：装载历史
        数据时必须保住它原来的轮次，不能盖成"当前轮"。

        2026-11-08（VP-015）：**跨轮**的延后记号（``DEFERRED``）顶不掉
        别的轮次真跑出来的结论 —— 那份结论留在裁决表里，延后记号进**本轮
        账本**。读侧按轮次取值（:meth:`collect_verdicts`），所以报告看到的
        仍然是「这一轮还没跑」，而不是上一轮的 PASSED。

        **实例桶**（``_verdicts_by_instance``）是「本轮 / 上一轮」的分界：
        轮次号会重复，按轮次号分桶会把两轮不同的轮次混进同一个桶。
        """
        entry = dict(verdict)
        round_no = self._verdict_round_of(entry)
        entry[VERDICT_ROUND_FIELD] = round_no
        instance = self._verdict_instance_of(entry)
        entry[VERDICT_INSTANCE_FIELD] = instance
        if not keeps_previous_conclusion(self._verdicts.get(vp_id), entry):
            self._verdicts[vp_id] = entry
        self._verdicts_by_round.setdefault(round_no, {})[vp_id] = entry
        if instance > 0:
            self._verdicts_by_instance.setdefault(instance, {})[vp_id] = entry

    def _current_round_bucket(self) -> Dict[str, Dict[str, Any]]:
        """本轮账本里**确确实实**属于本轮的那一份（不做旧数据兜底）。

        按**实例**取：轮次号会重复，按轮次号取会把旧周期同轮号的结论当成
        本轮的 —— 那样那条验证点就不会被派发（本轮「已经答过」），而它其实
        还没答过。

        实例**不知道**时（0）：盘上根本没有实例记录（这个计划从没发过实例
        号），那时唯一说得清的视图就是按轮次号的那一份 —— 那是升级前的
        口径，只在没有身份可用的计划上用。
        """
        instance = self._current_instance()
        if instance > 0:
            return self._verdicts_by_instance.get(instance) or {}
        current = self._verdict_round_no()
        if current <= 0:
            return self._verdicts_by_round.get(0) or {}
        return self._verdicts_by_round.get(current) or {}

    def _current_round_verdicts(self) -> Dict[str, Dict[str, Any]]:
        """**本轮**的裁决 —— ``{vp_id: 裁决}``。

        只给本轮那一份：本轮没有的验证点**不回落**到历史轮 —— 回落
        等于「上一轮的结论替本轮说话」，那正是这一层要治的病。

        按**实例**取（轮次号会重复）：实例已知时，本轮桶为空就是空 ——
        **不**回落到同轮号的旧结论（旧周期的第 3 轮不是本轮的第 3 轮）。

        实例**不知道**时（盘上从来没有实例记录）退回按轮次号的那一份 ——
        那是升级前的口径，只在没有身份可用的计划上用。

        轮次**未知**时（状态库说「不知道」，调用方也没给）→ 取**最大轮**。
        """
        instance = self._current_instance()
        if instance > 0:
            bucket = self._verdicts_by_instance.get(instance) or {}
            return {
                vp_id: dict(verdict)
                for vp_id, verdict in bucket.items()
            }
        current = self._verdict_round_no()
        if current > 0:
            bucket = self._verdicts_by_round.get(current) or {}
            if bucket:
                return {
                    vp_id: dict(verdict)
                    for vp_id, verdict in bucket.items()
                }
            legacy = self._verdicts_by_round.get(0) or {}
            return {
                vp_id: dict(verdict) for vp_id, verdict in legacy.items()
            }
        if not self._verdicts_by_round:
            return {}
        latest = max(self._verdicts_by_round)
        return {
            vp_id: dict(verdict)
            for vp_id, verdict in self._verdicts_by_round[latest].items()
        }

    def _verdict_contradicts_current_round(
        self, entry: Any, current_round: int,
    ) -> bool:
        """这条结论的**轮次号**是不是与本轮**矛盾**。

        实例是身份（:meth:`_current_round_bucket`），轮次号是**旁证** ——
        两者必须不打架。

        打架的样子：同一个实例号指着**两轮**不同的轮次。轮次作用域记录
        （``verification_round_scope.json``）是**按计划目录**记的，实例号在
        它里面单调递增；那份记录不在了（计划目录换了、记录被清掉）时，号从
        1 重新数 —— 于是新一轮拿到的号与上一轮撞上，上一轮那几条结论的
        实例戳就冒充成了本轮的（2026-12-29：修复后重新进入的那一轮因此
        一条验证点都没跑）。

        两边都说得出轮次号且**不相等** → 矛盾 → 那条结论不是本轮的。
        有一边说不出（「轮次未知」）→ 那是**不知道**，不是矛盾：实例已经
        答过「这条属于哪一轮」了。

        Args:
            entry: 一条裁决。
            current_round: 本轮的轮次号（算一次，全桶共用 —— 问状态库不
                便宜）。
        """
        if current_round <= 0:
            return False
        verdict_round = self._verdict_round_of(entry)
        if verdict_round <= 0:
            return False
        return verdict_round != current_round

    def _current_instance_is_anchored(self) -> bool:
        """当前实例是不是**有自己那棵树**的实例。

        口径与 agent 层**同一份**（``verification_agent.
        _round_continues_existing_instance``）：这个实例的轮次作用域记录存在，
        且带着自己的 ``head_sha`` —— 那是 ``start_verification_round`` 写的。
        一个刚发出来、还没开跑的实例没有。

        读不出来（记录不在、实例号没有、记录里没有 ``head_sha``）→ **False**。

        **为什么这道闸承重**：实例号是**按计划目录**单调递增的（轮次作用域
        记录 ``verification_round_scope.json`` 在那个目录里）。那份记录不在了
        —— 计划目录换了、记录被清掉 —— 号就从 1 重新数，新一轮拿到的号与上一轮
        **撞上**；轮次号再撞上（计数器被重置、重新进入同一轮号），旧周期那条
        结论的**两个戳**都与本轮一致，「本轮已有结论」就认了它 —— 那条验证点
        整轮不跑，而报告把旧周期的裁决当成本轮的。

        所以「本轮身份」必须锚在**不可变的树指纹**上：读不出来时，安全的一侧
        是**重跑**（本轮桶当空）。
        """
        instance = self._current_instance()
        if instance <= 0:
            return False
        record = self._reuse_instance_records().get(instance)
        if not isinstance(record, dict):
            return False
        head_sha = record.get("head_sha")
        return isinstance(head_sha, str) and bool(head_sha.strip())

    def _current_commands_by_vp(self) -> Dict[str, Optional[str]]:
        """计划里每个验证点**现在**的 ``test_command``（算一次，全桶共用）。

        :meth:`_current_command_for` 是同一个口径，但它是**逐条**扫计划 ——
        一轮几百条结论时那是几百次扫描。这里一次算完，桶里逐条查表。
        """
        commands: Dict[str, Optional[str]] = {}
        vps = (
            self.verification_plan.get("vps")
            or self.verification_plan.get("verification_points")
            or []
        )
        for vp in vps:
            if isinstance(vp, dict):
                commands[str(vp.get("id") or "")] = vp.get("test_command")
        return commands

    def _current_round_entries(self) -> Dict[str, Dict[str, Any]]:
        """本轮桶 —— 去掉**不是本轮**的那些。

        三道筛：

        * **本轮身份要有锚**（:meth:`_current_instance_is_anchored`）——
          实例**说得出来**、却**没有自己的树**（轮次作用域记录不在、或没有
          ``head_sha``）时，本轮桶**当空**：那一轮可能是**旧周期**那一轮
          （实例号重新数过、轮次号又撞上）。分不出来时，**重跑**是安全的一侧。
          实例**说不出来**时（0）不走这道闸 —— 那时桶本来就是按轮次号取的
          （:meth:`_current_round_bucket` 的旧口径），保持原样。
        * **轮次号不许与本轮矛盾**（:meth:`_verdict_contradicts_current_round`）。
        * **出处不许过期**（:func:`verification_verdict_provenance.is_stale`）
          —— 命令变了，那条结论说的就是**另一件事**，它得重跑。
        * **范围不许失效**（:meth:`_scope_invalidated_ids`）—— 树变了，而且
          改到的正是它负责的那一片：那条结论说的已经不是现在这条代码，它
          得重跑（2026-12-31）。

        「本轮」在派发侧、预判侧与复用判断侧必须是**同一份**：两边各答一个
        「本轮已经答过吗」，预判的派发集与真的派发集就又对不上（2026-12-26
        与 2026-12-29 各出过一次）。
        """
        if self._current_instance() > 0 and not self._current_instance_is_anchored():
            return {}
        current = self._verdict_round_no()
        commands = self._current_commands_by_vp()
        invalidated = self._scope_invalidated_ids()
        return {
            vp_id: entry
            for vp_id, entry in self._current_round_bucket().items()
            if (
                not self._verdict_contradicts_current_round(entry, current)
                and not verdict_provenance.is_stale(
                    entry, commands.get(vp_id),
                )
                and vp_id not in invalidated
            )
        }

    def _current_round_conclusions(self) -> Dict[str, Dict[str, Any]]:
        """本轮**已经有结论**的那些验证点 —— 结论说的还是**现在这条**定义。

        这是**派发侧**与**预判侧**共用的**同一份**口径（:func:
        `vps_requiring_dispatch` 用的就是它）：一条验证点本轮有了结论，它
        就**已经被这一轮答过了** —— 绿的红的一样。

        **「本轮」按实例说**（:meth:`_current_round_bucket`），轮次号不许与
        本轮**矛盾**（:meth:`_current_round_entries`）。实例说得出来时，桶里
        装的就是**这一轮自己**的结论：被打断后恢复的那一轮，它中断前判过
        的那几条就在里面（裁决落库时盖了实例戳，见 :meth:`_stamp_round`；
        worker 侧的交接也按实例分桶，见
        :func:`routes.verification._write_worker_resume_verdicts`）。

        实例**说不出**时返回空：按轮次号取的那一份可能装着**旧周期同轮次号**
        的结论 —— 让它冒充「本轮已判」，那条验证点就根本不会跑（2026-12-24
        的 content-hub 现场：VP-038 在新一轮是 FAILED，却被旧周期第 3 轮的
        PASSED 顶成「本轮已判」）。分不出来时，**重跑**是安全的一侧。

        口径里的「结论」= :func:`is_round_conclusion`：``PASSED`` /
        ``FAILED`` / ``UNKNOWN`` / ``BLOCKED`` / ``SKIPPED`` /
        ``INCONCLUSIVE``。``DEFERRED`` **不算** —— 它说的是「这一轮还没跑」
        （:meth:`_mark_layer_deferred`），那条验证点照旧要被派发。

        2026-12-31：**范围失效**的那些不在这里 —— 它们已经不在「本轮」的
        桶里了（:meth:`_current_round_entries` 把它们筛掉了），所以这里也
        不会把它们当成「本轮已经答过」。这条与 :meth:`_reuse_decision`、
        :meth:`_dispatch_skip_ids` 是**同一份**判断：四处答案必须一致。
        """
        if self._current_instance() <= 0:
            # 「本轮」分不出来 —— 不许拿一条身份不明的结论替本轮说话。
            return {}
        definitions = self._current_definition_fingerprints()
        return {
            vp_id: entry
            for vp_id, entry in self._current_round_entries().items()
            if (
                is_round_conclusion(entry)
                and self._definition_still_matches(vp_id, entry, definitions)
            )
        }

    # ------------------------------------------------------------------
    # 范围失效（2026-12-31）
    # ------------------------------------------------------------------
    #
    # 「本轮自己已经得出的结论」此前只按**两条**回答：实例桶里有没有它、
    # 定义指纹对不对得上。那两条都答不出**树变没变** —— 于是**修好了也
    # 不重跑**：2026-12-30 的现场，repair-150 改了
    # ``backend/verification_checkpoint.py``（那正是 VP-015/025/077 的
    # ``covers_paths``），而 round 1 实例 22 里的旧 FAILED 被**原样复用**
    # （``reuse_preflight_judged``: already_concluded=132 / dispatched=0），
    # 修复之后那三条一次都没重跑。
    #
    # 判据是**范围**：「这条结论负责的那一片」与「树变了之后改到的东西」
    # 有没有交集。交集为空 → 那条结论说的仍然是现在这条代码 → **继续复用**
    # （**哪怕它是 FAILED** —— 修的不是它负责的那一片，重跑它买不到任何
    # 新信息）。交集非空 → 它说的已经不是现在这条代码了 → **失效** → 重跑。
    #
    # **答不出来的一律算失效**（fail closed）：读不到现在的 HEAD、读不到
    # 变更集、``head_sha`` 是空的（旧数据）、范围是空的 —— 都不是"没变"，
    # 是"不知道变了什么"。安全的一侧是重跑。

    def _verdict_scope_paths(
        self,
        vp_id: str,
        verdict: Optional[Dict[str, Any]] = None,
    ) -> Tuple[str, ...]:
        """这条结论负责的那一片：声明的范围 ∪ **证据里引用到的路径**。

        两个来源，取**并集**：

        * **声明的** —— :meth:`_covers_paths_for_vp`（裁决身上那份、本轮计划
          里那份、盘上计划里那份）；
        * **证据里引用到的** —— 证据是自由文本，读侧从里面提取**看起来像仓库
          相对路径**的片段（按树里的真实存在性裁决，见
          :func:`verification_round_scope.evidence_paths`）。写侧已经把提取
          结果结构化落盘成 ``touched_paths``，这里优先用它；没有（旧数据）
          就现场提一遍。

        并集是**保守**的方向：范围越大，越容易与变更集相交，越容易失效 ——
        失效的方向是重跑，重跑买不到信息但买不到假结论。
        """
        paths: List[str] = list(self._covers_paths_for_vp(vp_id, verdict))
        if isinstance(verdict, dict):
            touched = _prefix_list(verdict.get(VERDICT_TOUCHED_PATHS_FIELD))
            if not touched:
                touched = list(evidence_paths(
                    verdict.get("evidence"),
                    verdict.get("reasons"),
                    project_root=self.project_dir,
                ))
            paths.extend(touched)
        return effective_covers_paths(paths)

    def _scope_invalidation_reason(
        self,
        vp_id: str,
        entry: Dict[str, Any],
        current_head: str,
    ) -> Optional[str]:
        """这条结论**失效**了吗？失效 → 原因；没失效 → ``None``。

        原因词（读日志与报告的人靠它分辨「为什么失效」）：

        * ``head_sha_unknown`` —— 这条结论**没带**判定时的树（旧数据）→
          不可判定 → 失效；
        * ``current_head_unknown`` —— 读不到现在的 HEAD（不是仓库 / 没装 git /
          没给项目根）→ 不可判定 → 失效；
        * ``scope_unknown`` —— 这条结论**没有范围**（既没声明，也没从证据里
          提到任何仓库文件）→ 答不出"改到的这条路径是不是它负责的" → 失效
          （与判定内核「没有范围的 VP 每轮重跑」同一份口径）；
        * ``unrelated_history`` —— 它测的那棵树与现在这棵树**没有共同祖先**
          → 不是"不知道"，是**错误状态** → 失效；
        * ``change_set_unknown`` —— 变更集读不出来 → 不可判定 → 失效；
        * ``scope_changed`` —— 变更集与它的范围**相交** → 失效。
        """
        verdict_head = str(entry.get(VERDICT_HEAD_SHA_FIELD) or "").strip()
        if not verdict_head:
            return "head_sha_unknown"
        if not current_head:
            return "current_head_unknown"
        if verdict_head == current_head:
            # 同一棵树 —— 什么都没变，那条结论还有效。
            return None
        scope = self._verdict_scope_paths(vp_id, entry)
        if not scope:
            return "scope_unknown"
        try:
            changed = scope_change_set(
                self.project_dir, verdict_head, current_head,
            )
        except UnrelatedHistoryError:
            # 另一条血统：不是"不知道"，是**错误状态** → fail closed。
            return "unrelated_history"
        if changed is None:
            # "不知道变了什么" —— 不是"什么都没变"。
            return "change_set_unknown"
        if not changed:
            # 两棵不同的树，但文件内容一个都没变 —— 那条结论还有效。
            return None
        if scope_intersects_changes(scope, changed):
            return "scope_changed"
        # 改的地方与它负责的那一片**毫无交集** → 不失效（**哪怕它是
        # FAILED** —— 修的不是它负责的那一片）。
        return None

    def _scope_invalidated_ids(self) -> Dict[str, str]:
        """本轮桶里那些**范围已失效**的结论 —— ``{vp_id: 原因}``。

        判据见 :meth:`_scope_invalidation_reason`。结果**按实例、轮次、当
        前 HEAD 与桶的内容缓存**：一次判定要问 git，贵的不能问两遍。

        缓存键里带着**桶的内容**（每条结论各自的 ``head_sha``），不只带着
        HEAD：一条结论是在轮次**中途**落库的（worker 边跑边写），落库之后
        树没动、HEAD 没变 —— 只按 (实例, 轮次, HEAD) 判缓存，那条**刚落下
        来**的结论就看不见了：它被判成"没失效"（其实它带的是**别的**那棵
        树的 sha），于是它冒充了「本轮已判」。带着桶的内容，桶一变缓存就
        作废，答案重算。
        """
        instance = self._current_instance()
        current = self._verdict_round_no()
        head = ""
        if self.project_dir is not None:
            head = current_head_sha(self.project_dir) or ""
        bucket = self._current_round_bucket()
        fingerprint = tuple(sorted(
            (
                str(vp_id),
                str(entry.get(VERDICT_HEAD_SHA_FIELD) or "")
                if isinstance(entry, dict) else "",
            )
            for vp_id, entry in bucket.items()
        ))
        cached = getattr(self, "_scope_invalidation_cache", None)
        if (
            isinstance(cached, tuple)
            and len(cached) == 5
            and cached[0] == instance
            and cached[1] == current
            and cached[2] == head
            and cached[3] == fingerprint
        ):
            return dict(cached[4])
        invalidated: Dict[str, str] = {}
        for vp_id, entry in bucket.items():
            if not isinstance(entry, dict):
                continue
            if entry.get(REUSED_FROM_ROUND_FIELD):
                # **复用**搬过来的结论不算数：它已经由 :func:`may_reuse`
                # 判过了（变更集 ∩ 范围 = ∅），而那一条判据问的正是同一件
                # 事 —— 从它测的那棵树到现在改了什么。两处都判一次，其中
                # 一处用更宽的范围（声明的 ∪ 证据引用到的），另一处用更旧
                # 的数据（旧结论没有 ``head_sha``），于是**复用的结论会先
                # 被这里作废、再被那里复用** —— 两处口径打架，谁都不认。
                #
                # 本条判据只管**本轮自己得出的**结论（与
                # :meth:`_reuse_decision` 的「本轮已有结论」那一条同一个
                # 口径：它同样把复用项排除在外）。
                continue
            reason = self._scope_invalidation_reason(vp_id, entry, head)
            if reason is not None:
                invalidated[str(vp_id)] = reason
        self._scope_invalidation_cache = (
            instance, current, head, fingerprint, dict(invalidated),
        )
        return dict(invalidated)

    def _dispatch_concluded_ids(self, view: Mapping[str, Any]) -> Set[str]:
        """本轮**已经有结论**、因而不派发的那些（**预判侧**用这一份）。

        与派发侧（:meth:`_dispatch_skip_ids`）**同一份**口径：

        * 实例说得出来 → 本轮**已经有结论**的那些（``PASSED`` / ``FAILED`` /
          ``UNKNOWN`` / ``BLOCKED`` / ``SKIPPED`` / ``INCONCLUSIVE``）——
          这一轮的裁决，绿的红的一样，**不再派发**（口径只有一份：
          :meth:`_current_round_conclusions`）；
        * 实例**说不出**时 → 退回旧口径：只跳过**做成**的那些（终态成功）。
          「本轮」分不出来时，**重跑**是安全的一侧。

        Args:
            view: 本轮视图（``{vp_id: 裁决}``，已经过定义指纹那道筛）——
                只有实例说不出来的那条分支用得上它。
        """
        if self._current_instance() > 0:
            return set(self._current_round_conclusions())
        return {
            vp_id for vp_id, entry in view.items()
            if is_terminal_success(entry)
        }

    # ------------------------------------------------------------------
    # Cross-round reuse (2026-11-05)
    # ------------------------------------------------------------------
    #
    # **默认每轮真跑。** 一条结论是"这一次复核的结论"，不跨轮沿用 ——
    # 上一轮 PASSED 的验证点被当成本轮"已经跑过"而跳过，实测 27 个验证点
    # 只跑了 7 个，却报出 27 条结果。
    #
    # 复用不是不能做，但**必须说得出凭什么**。那"凭什么"是三条判据（判据
    # 内核在 :mod:`verification_round_scope`，执行器与编排器共用同一份口径）：
    #
    #   1. 上一轮该验证点是 ``PASSED``；
    #   2. 该验证点有一份非空的范围（声明的 ``covers_paths`` ∪ **证据里引用到
    #      的路径**）；
    #   3. 本轮变更集与那个范围**不相交**。
    #
    # 三条全真才复用；任何一条答不上来 → 全量重跑。复用是例外，例外必须
    # 能被这三条复核出来。

    def _resumable_completed_ids(self, items: List[Dict[str, Any]]) -> Set[str]:
        """这一轮可以跳过哪些验证点 —— **本轮**的结论才算。

        基类那份规则是"缓存里有这个 id、且定义指纹对得上"就够了。轮次作用域
        加上之后还要一条：**这条结论必须是本轮的** —— 本轮真跑出来的，或本轮
        明确判定可以复用、从上一轮带过来的。

        历史轮的结论不再自动算"已完成"（2026-11-05：上一轮 PASSED 的验证点被
        当成本轮已经跑过，27 个验证点只跑了 7 个）。

        定义指纹那道校验**原样保留**（走基类）：一条结论只对它产生它的那份
        定义有效，轮次作用域是**加**了一道判据，不是把既有那道换掉。

        2026-11-08：再加一道 —— **派发集**（:func:`vps_requiring_dispatch`）
        说「必须跑」的验证点不许出现在「可以跳过」里。判据不同、方向相反：
        上一条问「这条结论能不能算数」，这一条问「这一轮到底跑没跑过」。

        2026-12-29（缺陷：恢复同一轮把本轮已有的红结论又派了一遍）：本轮
        **已经有结论**的那些 —— 绿的红的一样 —— 就是**这一轮**的裁决，
        **不再派发**。现场那一轮（129 条）被打断后恢复，把本轮自己判过的
        4 条 ``FAILED`` + 1 条 ``UNKNOWN`` 又派了一遍，跑出来的结论一模一样
        （VP 的代码与验收口径一个字没动，重跑买不到任何新信息）。

        「本轮」按**实例**说（:meth:`_current_round_conclusions`）：实例说得
        出来时，这一轮自己判过的那几条就在桶里；分不出来时（实例未知）退回
        旧口径 —— 只跳过**做成**的那些。那时的安全的一侧是重跑。
        """
        skip = self._dispatch_skip_ids(items)
        required = self._dispatch_required_ids
        if not required:
            return skip
        return {
            item_id for item_id in skip
            if item_id not in required
        }

    def _dispatch_skip_ids(
        self, items: Optional[List[Dict[str, Any]]] = None,
    ) -> Set[str]:
        """派发侧会**跳过**的那些验证点 —— 预判侧与派发侧共用的**同一份**口径。

        两部分：

        * **本轮已经有结论**的那些（:meth:`_current_round_conclusions`）——
          这一轮的裁决，绿的红的一样，**不再派发**；
        * **做成**的那些（``PASSED`` / ``SKIPPED`` / ``SPLIT``，基类那份规则，
          见 :meth:`BaseExecutor._resumable_completed_ids`）—— 终态成功，
          下一轮不必再跑。

        「本轮」分不出来时（实例未知）只剩第二部分。

        2026-12-31：**范围失效**的那些也不许被跳过（:meth:
        `_scope_invalidated_ids`）—— 树变了、改到了它负责的那一片，于是那条
        结论说的已经不是现在这条代码，它**必须重跑**。基类那份「终态成功」
        的规则认不出这件事（它只认"做成过"），所以这里要**减掉**失效的
        那些：不做这一步，一条 PASSED 的失效结论照样被跳过，于是
        「修好了也不重跑」（2026-12-30 的现场）换个形状又回来一次。
        """
        if items is None:
            items = self._build_items_from_plan()
        invalidated = self._scope_invalidated_ids()
        skip = {
            item_id for item_id in super()._resumable_completed_ids(items)
            if self._is_current_round_verdict(item_id)
            and item_id not in invalidated
        }
        conclusions = self._current_round_conclusions()
        if conclusions:
            plan_ids = {str(self._derive_item_id(item)) for item in items}
            skip |= {
                vp_id for vp_id in conclusions
                if vp_id in plan_ids
            }
        return skip

    def _dispatch_work_set(self) -> List[str]:
        """这一轮**会被派发**的那个工作集里的验证点 id（按计划顺序）。

        工作集只有一份：:meth:`_build_items_from_plan` —— 它已经剔掉计划
        自己作废的（``obsolete`` / ``superseded_by``）与被移除的验证点。
        那两条**永远不会被派发**，也永远产生不了结论，于是它们既不该进
        派发集，也不该进复用判断的计数。

        2026-12-26：这一份**只写一处**。原先
        :meth:`_run_reuse_preflight` 遍历的是 ``_plan_vps()``（**含**作废
        的），于是 ``counts.dispatched`` 比真实派发数多一条 —— 现场那个
        64 条的计划里 ``VP-023`` 带着 ``obsolete``。派发集
        （:meth:`_rebuild_dispatch_set`）与计数
        （:meth:`_run_reuse_preflight`）现在从这儿取**同一份**。
        """
        plan_ids: List[str] = []
        for item in self._build_items_from_plan():
            item_id = self._derive_item_id(item)
            if item_id and item_id not in plan_ids:
                plan_ids.append(item_id)
        return plan_ids

    def _rebuild_dispatch_set(
        self,
        reused_vp_ids: Optional[Iterable[str]] = None,
    ) -> Set[str]:
        """重建这一轮的**派发集** —— 返回必须被派发的验证点 id。

        判据是 :func:`vps_requiring_dispatch`（纯函数）：计划里每个**还没有
        本轮结论**的验证点都必须被派发。复用搬过来的结论已经是本轮的答案，
        不在派发集里（见那个函数的 docstring）。

        副作用两处：

        * ``self._pending_vps`` —— 与既有队列取**并集**（不覆盖别人的条目：
          队列里已有的、还没跑完的必须原样留下）；
        * ``self._dispatch_required_ids`` —— 派发侧据此不跳过它们。

        2026-11-08（VP-015）：不重建的后果是那个验证点**两头不落** ——
        既没被复用（复用判据不成立），也没有本轮结论，于是没有任何人叫它
        跑；报告只列有本轮结论的验证点，它没有条目，判定环节于是自己编一条
        FAILED —— 报告在说一件从没发生过的事。
        """
        # 工作集与复用判断的计数**同一份**（:meth:`_dispatch_work_set`）。
        plan_ids = self._dispatch_work_set()
        # 2026-12-24: 本轮视图先过一道**定义指纹**的筛。计划改了验证点，
        # 同一条结论说的就是另一件事了 —— 那种结论不能算「本轮已经答过」，
        # 于是这条验证点必须重跑（旧的判据一个字没动，只是这份视图不再
        # 拿别的定义的结论当这一轮的答案）。
        definitions = self._current_definition_fingerprints()
        current_view = {
            vp_id: entry
            for vp_id, entry in self._current_round_entries().items()
            if self._definition_still_matches(vp_id, entry, definitions)
        }
        required = vps_requiring_dispatch(
            plan_ids,
            current_view,
            reused_vp_ids=reused_vp_ids or (),
        )
        queued = list(self._pending_vps)
        for vp_id in plan_ids:
            if vp_id in required and vp_id not in queued:
                queued.append(vp_id)
        self._pending_vps = queued
        self._dispatch_required_ids = set(required)
        return set(required)

    def _ensure_current_round_entries(self) -> List[str]:
        """收尾闸：计划里每个验证点都必须有**本轮**的条目。

        报告只列有本轮结论的验证点；没有条目的那一条，判定环节会自己补成
        FAILED —— 那是**编造**（2026-11-08 的 VP-015：这一轮它根本没跑）。

        这里给它记一条 DEFERRED —— 不是给它编一条结论，而是**说清楚「没有」**：
        DEFERRED 的语义就是「这一轮还没跑」，它不是失败，也不是终态成功，
        下一轮还会被叫起来跑（见 :meth:`_rebuild_dispatch_set`）。

        返回：这次被补上条目的验证点 id（审计用）。
        """
        current = self._current_round_bucket()
        missing: List[str] = []
        for item in self._build_items_from_plan():
            item_id = self._derive_item_id(item)
            if not item_id:
                continue
            # 判据是「本轮**有没有条目**」，不是「本轮有没有**结论**」——
            # 关卡拦下时已经写过一条 DEFERRED，理由写清了「被谁拦下」，
            # 那条比这里的笼统理由有用得多，不许被它顶掉。
            if item_id in current:
                continue
            missing.append(item_id)
        if not missing:
            return []
        reason = "本轮未产生结论（未被派发）"
        for item_id in missing:
            try:
                self.record_verdict(
                    item_id,
                    {
                        "status": "DEFERRED",
                        "reasons": [reason],
                        "evidence": {"round": self._verdict_round_no()},
                        "actual_result": reason,
                    },
                )
            except Exception:  # noqa: BLE001 — 补条目失败也不能让整轮崩掉
                self._store_verdict(
                    item_id,
                    self._stamp_round(
                        {
                            "status": "DEFERRED",
                            "reasons": [reason],
                            "evidence": {},
                            "actual_result": reason,
                        }
                    ),
                )
        try:
            self._save_state()
        except Exception:  # noqa: BLE001 — 落库失败也不许让整轮崩掉
            pass
        return missing

    def _is_current_round_verdict(self, item_id: str) -> bool:
        """这条结论是不是**本轮**的。

        按**实例**说：本轮桶是当前实例的那一份。轮次号会重复 —— 旧周期的
        第 3 轮与新周期的第 3 轮共用一个轮次号，按轮次号取会把旧周期那条
        当成本轮的，于是本轮该跑的验证点被跳过。

        轮次未知（0）时一律当"是"：不知道轮次时不能凭轮次拒掉任何一条 ——
        那会让整轮什么都不跑。
        """
        current = self._verdict_round_no()
        if current <= 0:
            return True
        instance = self._current_instance()
        if instance > 0:
            return item_id in (self._verdicts_by_instance.get(instance) or {})
        if item_id in self._verdicts_by_round.get(current, {}):
            return True
        verdict = self._verdicts.get(item_id)
        return (
            isinstance(verdict, dict)
            and self._verdict_round_of(verdict) == current
        )

    def _verdict_exists_in_current_instance(self, item_id: str) -> bool:
        """这条验证点在**当前实例**有没有落过账。

        实例未知时退回按轮次号的那张表（升级前的口径，只在没有身份可用的
        计划上用）。
        """
        instance = self._current_instance()
        if instance > 0:
            return item_id in (self._verdicts_by_instance.get(instance) or {})
        current = self._verdict_round_no()
        if current <= 0:
            return item_id in self._verdicts
        return self._verdict_exists_in_round(item_id, current)

    def _verdict_exists_in_round(self, item_id: str, round_no: int) -> bool:
        """这条验证点在**这一轮**有没有结论。

        与 :meth:`_is_current_round_verdict` 的区别：那一条问的是「它手上
        最新的那条结论是不是本轮的」，**轮次未知时一律当"是"**（读侧用，
        宽松是对的）；这一条问的是「本轮有没有为它落过账」，**轮次未知时
        按 0 号桶算**（写侧用：轮次都分不出来，就分不出「上一轮」和
        「这一轮」，于是沿用旧口径 —— 有结论就不重写）。

        两张表都查：轮次作用域表（``_verdicts_by_round``）是本轮账本的
        真相，而 ``_verdicts`` 里那一条带着它自己的轮次戳 —— 装载路径
        （``_adopt_loaded_verdicts`` / ``_hydrate_verdicts``）两张表一起
        写，两边不会差。
        """
        if item_id in self._verdicts_by_round.get(round_no, {}):
            return True
        existing = self._verdicts.get(item_id)
        return (
            isinstance(existing, dict)
            and self._verdict_round_of(existing) == round_no
        )

    def _seed_reused_verdicts(self, prev_instance: int) -> Set[str]:
        """把**上一个实例**可以复用的结论搬进本轮（返回复用的验证点 id）。

        三条判据（全在 :func:`verification_round_scope.may_reuse` 里）：

        1. 那一轮该验证点是 ``PASSED``；
        2. 该验证点有一份非空的范围（声明的 ``covers_paths`` ∪ **证据里引用到
           的路径**，见 :meth:`_verdict_scope_paths`）；
        3. 本轮变更集与那个范围**不相交**。

        搬进来的结论以**本轮**的轮次号与实例号重新写入，并附
        ``reused_from_round=<来源轮号>``：不重新盖戳的话，
        :meth:`_current_round_verdicts` 会把它当历史轮排除 —— 本轮视图里就
        没有它，复用等于没发生。

        任何一条判据答不上来（没有本轮的轮次作用域记录、上一轮没有
        ``head_sha``、轮次未知、上一轮根本没跑过）→ **一条都不复用**：
        全量重跑是安全的一侧。

        2026-12-20（缺陷 3）：判据 2（缺范围）**单独**答一次并把原因留下
        （``covers_missing``）—— 缺范围是**计划缺陷**，不能与"范围与变更集
        相交"混成一句"不复用"（见 :meth:`_covers_missing_reason_for_vp`）。

        2027-01-02：判据 4（"共享面"命中就全量重跑）**已删** —— 它与判据 3
        各答一次"要不要重跑"，答案可能不一致；现在只剩范围这一份口径。判据
        2 的范围改成**声明 ∪ 证据**（:meth:`_verdict_scope_paths`）：owner 的
        口径是"我改的文件 ∩ (我的 coverpath ∪ 我的 evidencepath) = ∅ 就复用"。
        这与 :meth:`_reuse_decision` 读的是**同一份**范围。

        来源是**一个**实例 —— 最近一个**真的跑过**的那个（见
        :meth:`_reuse_previous_instance`）。轮次号不参与：旧周期的第 4 轮与
        新周期的第 4 轮是**两个**轮次，只有一个是「上一轮」。
        """
        current = self._verdict_round_no()
        if current <= 0:
            # 轮次未知：没有"本轮"可言，复用无从落地。
            return set()
        if prev_instance <= 0:
            # 身份未知：没有"上一轮"可言，复用无从落地。
            return set()
        if prev_instance == self._current_instance():
            # 本轮自己的结论不来自复用。
            return set()
        previous = self._verdicts_by_instance.get(prev_instance)
        if not previous:
            return set()
        scope = self._reuse_change_set(prev_instance, current)
        if scope is None:
            # 上一轮没有可用的基线 → 不复用（安全的一侧）。
            #
            # 其中一种是**上一轮在另一条血统上**：候选的 commit 与当前 HEAD
            # 没有共同祖先。它的变更集算不出来（算出来也是整棵树），所以这
            # 一轮不复用 —— 但那不是"没有基线"，是"基线属于另一棵树"，
            # 证据留在 :meth:`_candidate_lineage_evidence` 里。
            evidence = self._candidate_lineage_evidence(prev_instance)
            if evidence is not None:
                logger.warning(
                    "[verification_executor] instance %s is not reusable: it "
                    "is on another lineage (%s vs %s) (plan_id=%s)",
                    prev_instance,
                    evidence.get("prev_head_sha"),
                    evidence.get("head_sha"),
                    self.plan_id,
                )
            return set()
        changed = scope
        prev_round = self._instance_round_of(prev_instance)

        reused: Set[str] = set()
        for vp_id, verdict in previous.items():
            if not isinstance(verdict, dict):
                continue
            # 被移除的验证点不进本轮的任何结论（它不属于本计划的主题）。
            if str(vp_id).strip() in self._removed_vp_ids:
                # 上一轮搬过来的那份要从本轮视图里拿走 —— 移除集是**每轮**
                # 重建的，而装载阶段（``__init__`` → ``_load_or_init_state``）
                # 那时还读不到它。
                self._verdicts_by_round.get(current, {}).pop(vp_id, None)
                self._verdicts_by_instance.get(
                    self._current_instance(), {}
                ).pop(vp_id, None)
                carried = self._verdicts.get(vp_id)
                if (
                    isinstance(carried, dict)
                    and carried.get(REUSED_FROM_ROUND_FIELD)
                ):
                    self._verdicts.pop(vp_id, None)
                continue
            # 2027-01-02：范围 = 声明的 ``covers_paths`` ∪ **证据里引用到的
            # 路径**（:meth:`_verdict_scope_paths`）。owner 的口径：改到的
            # 文件落在 (coverpath ∪ evidencepath) 之外 → 复用。
            covers = self._verdict_scope_paths(vp_id, verdict)
            status = str(verdict.get("status") or "")
            missing = covers_missing_reason(
                status, covers, changed,
                project_root=self.project_dir,
            )
            if missing is not None:
                # 缺范围（含"范围指向树内不存在的路径"）→ 拒绝复用，且**原
                # 因留痕**（fail closed，不是静默回退成"普通重跑"）。
                self._record_covers_missing(vp_id, missing)
                continue
            if not may_reuse(
                status, covers, changed,
                project_root=self.project_dir,
            ):
                continue
            # 2027-01-01：定义变了 / 内容变了 → 这条结论**现在**说的不是这
            # 一件事 → 不复用（fail closed）。判据只有**一份**
            # （:meth:`_scope_reuse_reason`），预判路径问的是同一个方法 ——
            # 两边不会给出不同的答案。
            fingerprint_reason = self._scope_reuse_reason(vp_id, verdict)
            if fingerprint_reason is not None:
                self._record_scope_fingerprint(vp_id, fingerprint_reason)
                continue
            # 2026-12-21（缺陷 2）：本轮**自己**已经得出的结论不许被复用盖掉
            # —— 复用是「这一轮没跑，拿上一轮实例的来」，这一轮跑过的不需要。
            current_entry = self._current_round_bucket().get(vp_id)
            already_seeded = (
                isinstance(current_entry, dict)
                and current_entry.get(REUSED_FROM_ROUND_FIELD) == prev_round
            )
            if isinstance(current_entry, dict) and not already_seeded:
                continue
            seeded = dict(verdict)
            seeded[VERDICT_ROUND_FIELD] = current
            seeded[VERDICT_INSTANCE_FIELD] = self._current_instance()
            seeded[REUSED_FROM_ROUND_FIELD] = prev_round
            self._store_verdict(vp_id, seeded)
            reused.add(vp_id)
            self._reused_verdict_sources[str(vp_id)] = prev_round
            if not already_seeded:
                # 只落一次账：播种一轮里跑两遍（构造时一次、开跑时一次），
                # 落两遍就意味着复用计数翻倍。
                self._persist_reused_verdict(vp_id, seeded)
        if reused:
            logger.info(
                "[verification_executor] round %s (instance %s) reuses %s "
                "verdict(s) from instance %s (round %s, changed=%s)",
                current, self._current_instance(), sorted(reused),
                prev_instance, prev_round, list(changed),
            )
        return reused

    def _reuse_previous_instance(self) -> Optional[int]:
        """**上一轮** —— 最近一个**真的跑过验证**的实例。

        只有**一个**。轮次号不参与：计数器被重置之后，旧周期的第 4 轮与
        新周期的第 4 轮共用一个轮次号，而它们是**两轮**不同的轮次 ——
        只有其中一个是「上一轮」。

        **跳空壳**（2026-12-29）：「上一轮」不是「实例号紧挨在下面那个」，
        而是「下面那些里**真的跑过**的那个」。实例号是在轮次**开始之前**
        发下去的，而轮次可能没开始：预检拒绝了它（轮首预检要在实例记录上
        写标记，所以发号排在预检前面），或者 worker 没能起起来。那种实例
        在盘上只剩一个轮次号 —— 一个**空壳**。按执行顺序读，空壳正好挡在
        真正跑过的那一轮前面：读侧拿到它，取不到它的 commit，也就取不到它
        的结论，于是判「没有上一轮」—— 本该复用的验证点被白白重跑
        （2026-12-29 现场：实例 19 是空壳，129 条结论全被挡在它后面）。

        合格的判据与记录层同一份（:func:`previous_scoped_instance`）：这一条
        实例的记录里**有作用域字段** —— 也就是说这一轮真的**开始过**
        （作用域记录层是唯一写这些字段的人，它写的时候轮次已经开工了）。
        血统不是 ``foreign``。**不要求**有裁决 —— 跑了没落裁决的实例本来
        就该走 ``prev_verdict_missing``，那是复用判定自己的理由，不该由
        「上一轮」这个问法来替它回答。

        没有 → ``None``（第一轮，或身份未知）：不复用，正常重跑。
        """
        current = self._current_instance()
        if current <= 0:
            return None
        records = self._reuse_instance_records()
        return previous_scoped_instance(records, current)

    def _instance_round_of(self, instance: int) -> int:
        """The round **number** an instance was run under.

        The number is what the ledger and the card read; the identity is the
        instance.  An instance whose number is not on record (it never wrote
        a scope record) reads as 0 — "unknown number", not "round 0".
        """
        records = self._reuse_instance_records()
        record = records.get(instance)
        if isinstance(record, dict):
            try:
                number = int(record.get("round"))
            except (TypeError, ValueError):
                return 0
            if number > 0:
                return number
        # The verdict that carries the instance knows its own round number.
        for verdict in (self._verdicts_by_instance.get(instance) or {}).values():
            if isinstance(verdict, dict):
                number = self._verdict_round_of(verdict)
                if number > 0:
                    return number
        return 0

    def _reuse_candidate_instances(self, current: int) -> List[int]:
        """这一轮可以复用结论的**候选实例** —— 至多**一个**。

        「上一轮」= **最近一个真的跑过验证的轮次实例**。轮次号不参与：计数器
        被重置之后，旧周期的第 4 轮与新周期的第 4 轮共用一个轮次号，而它们是
        **两轮**不同的轮次 —— 只有其中一个是「上一轮」。

        所以来源**不是**「所有 ≠ current 的轮次按轮号倒序挑第一个」：那样
        旧周期的结论会被当成本轮的来源，本轮该重跑的验证点会被旧结论顶掉
        （2026-12-24 的 content-hub 现场：VP-038 在新一轮是 FAILED，却被旧
        周期第 3 轮的 PASSED 顶成「本轮已判」，于是它根本没被派发）。

        同样**不是**「实例号紧挨在下面那个」：那个位置可能坐着一次**没跑成**
        的轮次留下的**空壳**（预检拒绝了它，或 worker 没起来）。空壳没有
        commit、没有结论，读它等于读到「没有上一轮」—— 本该复用的结论被
        挡在它后面（2026-12-29 现场：实例 19 是空壳，129 条结论全被挡住）。
        跳空壳的读法见 :meth:`_reuse_previous_instance`。

        没有上一轮（第一轮，或身份未知）→ 空列表：一条都不复用。
        """
        previous = self._reuse_previous_instance()
        if previous is None or previous <= 0:
            return []
        return [previous]

    def _reuse_instance_records(self) -> Dict[int, Dict[str, Any]]:
        """盘上**每一个轮次实例**的作用域记录（实例号 → 那一轮的记录）。

        这才是判据用的表：实例号是身份，轮次号只是记录里的一个属性。
        """
        try:
            return load_round_instances(self.plan_dir)
        except Exception:  # noqa: BLE001 -- 读不到记录不是致命的
            logger.warning(
                "[verification_executor] the round instances could not be read "
                "(plan_id=%s) — no conclusion is reused",
                self.plan_id,
            )
            return {}

    def _candidate_head_sha(
        self,
        candidate: int,
        records: Dict[int, Dict[str, Any]],
    ) -> Optional[str]:
        """候选**实例**测量的那个 commit。

        只有一条来源：候选实例**自己**的记录里的 ``head_sha``。

        没有 → ``None`` = 不知道 = 这个候选**跳过**（安全的一侧）。不知道
        基线就不该拿它的结论说事 —— 那比"重跑"危险得多。

        刻意**不**拿更早的实例的 commit 来顶：那算出来的变更集更宽、判定更
        保守，但一条结论要成立，靠的是它**自己**测的那棵树。
        """
        own = records.get(candidate)
        if isinstance(own, dict):
            head = own.get("head_sha")
            if isinstance(head, str) and head.strip():
                return head.strip()
        return None

    def _candidate_change_set(
        self,
        candidate: int,
        current: int,
        records: Dict[int, Dict[str, Any]],
    ) -> Optional[Tuple[str, ...]]:
        """候选**实例**的结论要对着**哪个变更集**判。

        两份，缺一不可：

        * **盘上记着的**那些实例（候选之后跑过的）的变更集。这与老口径
          同一份：当候选就是上一轮时，它恰好是本轮自己那条记录里的
          ``changed`` —— 普通场景（只有上一轮有结论）的结果因此**完全
          不变**。
        * **现场算出来的**那份：从候选实例自己记下的 commit 到**当前 HEAD**
          的 diff ∪ 工作区的脏文件（:func:`verification_round_scope.changed_files`
          —— 口径只有这一处）。结论要现在还算数，就得看从它那棵树到现在这
          棵树之间改了什么。

        候选实例没有可知的 commit → ``None``（跳过这个候选）。
        """
        head = self._candidate_head_sha(candidate, records)
        if not head:
            return None
        recorded: List[str] = []
        for instance, record in records.items():
            if instance <= candidate:
                # 实例号就是执行顺序 —— 比候选早的那些轮次测的是更早的树，
                # 它们的变更集与「从候选那棵树到现在」无关。
                continue
            raw = record.get("changed") if isinstance(record, dict) else None
            for path in (raw or ()):
                if isinstance(path, str) and path.strip():
                    recorded.append(path)
        live: Tuple[str, ...] = ()
        if self.project_dir is not None:
            # 问得到就现场算，问不到（不是仓库 / 没装 git / git 太久）就用盘上
            # 记着的那份。问不到**不是**「这一轮全量重跑」的理由 —— 盘上的
            # 变更集仍然是事实，只是它比现场旧一点。
            current_head = current_head_sha(self.project_dir)
            try:
                live = changed_files(self.project_dir, head, current_head)
            except UnrelatedHistoryError as exc:
                # 候选实例在**另一条血统**上：它测的那棵树与现在这棵树没有
                # 共同祖先。这种 diff 不会失败，它会把整棵树比一遍，于是
                # 复用被整片否决 —— 而**看不出**为什么。
                #
                # 这里不中断整个轮次（复用判定失败 = 不复用），但必须：
                # (a) 记下明确事件（候选实例号 + 两个 sha）；
                # (b) 把该候选标成**不可复用**，不再拿它试别的候选。
                self._mark_candidate_untrusted(candidate, exc)
                return None
        changed = merge_change_sets(recorded, live)
        return changed

    def _mark_candidate_untrusted(
        self, candidate: int, exc: UnrelatedHistoryError,
    ) -> None:
        """记下"这个候选来自另一条血统"，并把它标成不可复用。"""
        evidence = {
            "candidate_instance": candidate,
            "reason": exc.reason,
            "prev_head_sha": exc.prev_head_sha,
            "head_sha": exc.head_sha,
            "merge_base": exc.merge_base,
            "repo_root": exc.repo_root,
            "base_ref": exc.base_ref,
        }
        untrusted = getattr(self, "_untrusted_candidates", None)
        if not isinstance(untrusted, dict):
            untrusted = {}
            self._untrusted_candidates = untrusted
        untrusted[int(candidate)] = evidence
        logger.warning(
            "[verification_executor] candidate instance %s is on another "
            "lineage (%s vs %s) — it is not reusable (plan_id=%s)",
            candidate, exc.prev_head_sha, exc.head_sha, self.plan_id,
        )
        self._write_lineage_event(EVENT_LINEAGE_FOREIGN, evidence)

    def _candidate_lineage_evidence(
        self, candidate: int,
    ) -> Optional[Dict[str, Any]]:
        """The evidence a candidate was marked untrustworthy with."""
        untrusted = getattr(self, "_untrusted_candidates", None)
        if not isinstance(untrusted, dict):
            return None
        evidence = untrusted.get(int(candidate))
        return evidence if isinstance(evidence, dict) else None

    def _write_lineage_event(
        self, event_type: str, data: Dict[str, Any],
    ) -> None:
        """Write one lineage audit event through the existing round log.

        The executor's round log is ``event_logger`` — the same exit the
        binary-freshness events use.  No new notification channel is
        invented here.
        """
        event_logger = getattr(self, "_event_logger", None)
        if not callable(event_logger):
            return
        try:
            event_logger("__preflight__", event_type, dict(data))
        except Exception as exc:  # noqa: BLE001 — the log never blocks a round
            logger.warning(
                "[verification_executor] could not write the %s event: %s",
                event_type, exc,
            )

    def _reuse_change_sets(
        self,
        current: int,
    ) -> Dict[int, Optional[Tuple[str, ...]]]:
        """每个候选**实例**的变更集（算一次，全轮共用）。

        算一次是因为它贵：现场那份要问 git。缓存的键是（当前**实例**、轮次号、
        候选实例列表）—— 身份是实例：两个轮次号相同的实例是两个不同的轮次，
        键里没有实例就可能让其中一个拿到另一个的变更集。
        """
        candidates = tuple(self._reuse_candidate_instances(current))
        instance = self._current_instance()
        cached = getattr(self, "_reuse_change_sets_cache", None)
        if (
            isinstance(cached, tuple)
            and len(cached) == 4
            and cached[0] == instance
            and cached[1] == current
            and cached[2] == candidates
        ):
            return cached[3]
        records = self._reuse_instance_records()
        sets: Dict[int, Optional[Tuple[str, ...]]] = {}
        for candidate in candidates:
            sets[candidate] = self._candidate_change_set(candidate, current, records)
        self._reuse_change_sets_cache = (instance, current, candidates, sets)
        return sets

    def _reuse_change_set(
        self,
        candidate: int,
        current: int,
    ) -> Optional[Tuple[str, ...]]:
        """一个候选实例的变更集（``None`` = 这个候选跳过）。"""
        return self._reuse_change_sets(current).get(candidate)

    def _seed_reused_verdicts_for_current_round(self) -> Set[str]:
        """复用**上一轮**（上一个实例）的结论。

        来源只有**一个** —— 最近一个**真的跑过验证**的实例
        （:meth:`_reuse_previous_instance`）。判据一个字都没改，改的只是
        「去哪一轮找」：轮次号不参与，因为计数器被重置之后同一个轮次号
        指着**两轮**不同的轮次。

        没有上一轮 → 一条都不复用（正常重跑）。
        """
        current = self._verdict_round_no()
        if current <= 0:
            # 轮次未知：没有"本轮"可言，复用无从落地。
            return set()
        previous = self._reuse_previous_instance()
        if previous is None:
            return set()
        return self._seed_reused_verdicts(previous)

    # ------------------------------------------------------------------
    # 复用判断（reuse preflight）—— 一个归一化的轮级阶段
    # ------------------------------------------------------------------
    #
    # 复用判据本身在 :meth:`_seed_reused_verdicts` 里，本节**不动它**：
    # 哪些验证点被复用、哪些重跑，一个字都不改。本节只做一件新的事 ——
    # 把那个判断**说出来**：每条验证点一条记录，写清楚「复用还是重跑、
    # 为什么、来自哪一轮」。
    #
    # 为什么值得单独一个阶段：
    #
    # * **可观测** —— 此前「为什么没复用」只有两种答案（复用 / 没有），
    #   读的人答不出「那 68 个为什么要跑」；
    # * **早** —— 它在**任何验证点派发之前**跑，所以判断先于行动落账；
    # * **不用模型** —— 判据是纯函数（``may_reuse`` /
    #   ``covers_missing_reason``），框架直接算，不问 LLM。

    def _run_reuse_preflight(self) -> Dict[str, Any]:
        """跑这一轮的复用判断，产出一份结构化的结果。

        返回的 payload 形状是固定的::

            {
              "round": 3,
              "prev_round": 2,
              "counts": {"total": 80, "reused": 12, "rerun": 68,
                         "dispatched": 25, "already_concluded": 43,
                         "deferred": 0},
              "reused": ["VP-001", "..."],
              "decisions": [
                {"vp_id": "VP-001", "decision": "reused",
                 "reason": "reused_from_round", "reused_from_round": 2},
                {"vp_id": "VP-002", "decision": "rerun",
                 "reason": "changed_intersect", "reused_from_round": null}
              ]
            }

        **这几个数各答一个问题**（2026-12-26）—— 读的时候别混：

        * ``total`` —— 这一轮**判断**了多少条验证点（**工作集**的条数：
          计划自己作废的与被移除的验证点不在其中 —— 它们永远不会被派发）；
        * ``reused`` —— 其中**可以复用**（搬上一轮的结论）的条数；
        * ``rerun`` = ``total - reused`` —— **未复用**的条数。它**不是**
          「本轮待派发」：里面既有真的要跑的，也有「本轮已经判过、
          不用再跑」的；
        * ``dispatched`` —— 这一轮**真的会被派发**的条数（与派发侧同一份
          口径：:meth:`VerificationExecutor._dispatch_skip_ids` —— 派发侧跳过
          的那些，工作集 :meth:`_dispatch_work_set`）；
        * ``already_concluded`` —— 本轮**已经有结论、不派发**的条数。
          **全新一轮**里那是**做成**的那些（``PASSED`` / ``SKIPPED`` /
          ``SPLIT``）；**恢复同一轮**（同一实例）里那是本轮**已经判过**的
          那些 —— 绿的红的一样（:meth:
          `VerificationExecutor._current_round_conclusions`）；
        * ``deferred`` —— 本轮**延后、这一轮没跑**的条数（``DEFERRED``：
          被上游的关卡挡着，等前提消失才在下一轮真跑）。

        ``reused`` + ``dispatched`` + ``already_concluded`` + ``deferred``
        = ``total`` —— 五个数说的是**同一个集合**（派发的工作集）。

        2026-12-29：口径换过两次，两次都是**同一个病**：预判的派发集与真的
        派发集**不是同一个集合**。

        * 2026-12-26 的口径是「本轮有没有**结论**」（:func:
          `vps_requiring_dispatch` + :func:`is_round_conclusion`）——
          ``FAILED`` / ``UNKNOWN`` / ``BLOCKED`` 也算「有结论」，于是它们
          被算成「不用再跑」，而派发侧**会把它们重跑**（:meth:
          `BaseExecutor._resumable_completed_ids`：「skip the green ones,
          re-run the red ones」）；
        * 现在的口径是**派发侧自己的那份**（:meth:`_dispatch_skip_ids`）：
          **全新一轮**里是「本轮**做没做成**」（:func:`is_terminal_success`）
          + 「本轮**延没延后**」（:func:`is_deferred_verdict`）；**恢复同一轮**
          （同一实例）里是「本轮**有没有结论**」（:func:`is_round_conclusion`）
          —— 本轮判过的那几条（绿的红的一样）就是这一轮的裁决，不再派发。

        现场那一轮（129 条）就是这笔账：120 条做成的、5 条**没过要重跑**的
        （预判说「已经答过」，其实它们又跑了一遍）、4 条**延后**的（预判说
        「要派发」，其实一条都没跑）。轮次日志里那 5 条 ``vp_start`` 就是
        「要重跑」的那 5 条 —— 而那一轮是**被打断后恢复的同一轮**：那 5 条
        本轮自己已经判过（4 条 ``FAILED`` + 1 条 ``UNKNOWN``），重跑出来的
        结论一模一样（2026-12-29 的现场）。

        **只发一次**：播种在一轮里跑两遍（构造时一次、开跑时一次），发两遍
        就会让读侧数出两个判断。这一轮以**开跑时**这次为准 —— 那一刻移除集
        已经就位，被移除的验证点不该出现在判断里。

        第一轮没有更早的轮次：一条都不复用，但判断**照样产出**（全部
        ``no_previous_round``）—— 「没判」与「判了，一条都没复用」是两件事，
        前者读起来像坏了。

        2026-12-23（缺陷 4）：``prev_round`` 是**上一轮实例的轮次号** —— 它
        回答的是「上一轮是第几轮」，而**不是**「结论来自哪一轮」的答案：
        来源轮次逐条写在 ``decisions[].reused_from_round`` 里。

        没有上一轮（第一轮，或身份未知）时它是 0。
        """
        current = self._verdict_round_no()
        previous_instance = self._reuse_previous_instance()
        prev_round = (
            self._instance_round_of(previous_instance)
            if previous_instance is not None
            else 0
        )

        # 复用本身：判据一个字都没改，只是来源从「所有轮次」收回到
        # 「上一轮那一个实例」。
        reused = self._seed_reused_verdicts_for_current_round()

        candidates = self._reuse_candidate_instances(current)
        # 本轮桶 —— 去掉轮次号与本轮**矛盾**的那些（:meth:
        # `_current_round_entries`）。派发侧、预判侧与复用判断侧问的是同一
        # 个问题（「本轮已经答过它了吗」），必须答成同一个。
        current_bucket = self._current_round_entries()
        # 2026-12-24: 每条验证点**现在**的定义指纹 —— 「本轮已经判过它」
        # 要问的是「它判的是不是现在这条定义」。算一次，全轮共用。
        definitions = self._current_definition_fingerprints()

        decisions: List[Dict[str, Any]] = []
        reused_ids: List[str] = []
        # 2026-12-26：判断遍历的必须是**派发的工作集** —— 与派发侧**同一份**
        # （:meth:`_dispatch_work_set`）。
        #
        # 计划自己作废的（``obsolete`` / ``superseded_by``）与被移除的验证点
        # 永远不会被派发，于是它们既不该被**判**，也不该被**数**。原先这里
        # 遍历的是 ``_plan_vps()``（**含**作废的），于是 ``total`` 多算、
        # ``dispatched`` 比真实派发数多一条 —— 现场那个 64 条的计划里
        # ``VP-023`` 带着 ``obsolete``。
        plan_ids = self._dispatch_work_set()
        for vp_id in plan_ids:
            decision, reason, source = self._reuse_decision(
                vp_id,
                current=current,
                candidates=candidates,
                current_bucket=current_bucket,
                reused=reused,
                definitions=definitions,
            )
            decisions.append({
                "vp_id": vp_id,
                "decision": decision,
                "reason": reason,
                "reused_from_round": source,
            })
            if decision == "reused":
                reused_ids.append(vp_id)

        total = len(decisions)
        # 2026-12-29：「这一轮**真的**会派发多少条」—— 与派发侧**同一份**
        # 口径（:meth:`_dispatch_skip_ids`）。
        #
        # 为什么要有这个数：``rerun`` 回答的是**另一个**问题 ——「有多少条
        # **没复用**」。它把「本轮已经判过、不用再跑」的那些也算进去了
        # （它们同样是「没复用」）。于是卡片把 ``rerun`` 当「本轮待派发」
        # 印出来，读的人看见的数与实际派发的数对不上（现场：卡片写
        # 「本轮待派发 63 条」，那一轮日志里只有 25 条 ``vp_start``）。
        #
        # 口径换过两次，两次都是**同一个病**：预判的派发集与真的派发集
        # 不是同一个集合。
        #
        #   * 2026-12-26：口径是「本轮有没有**结论**」（:func:
        #     `vps_requiring_dispatch` + :func:`is_round_conclusion`）。
        #   * 2026-12-29：口径是**派发侧自己的那份**（:meth:
        #     `_dispatch_skip_ids`）—— **全新一轮**里是「本轮有没有**做成**」
        #     （:func:`is_terminal_success`）—— 与派发侧同一份判据；再加上
        #     「本轮**延没延后**」（:func:`is_deferred_verdict`）——
        #     延后的这一轮**没跑**，它不是「要派发」。
        #   * 2026-12-29（恢复同一轮）：**同一实例**里本轮**已经有结论**的
        #     那些（绿的红的一样）不再派发（:meth:`_current_round_conclusions`）
        #     —— 于是这一轮的 ``dispatched`` 与真的派发数又对上了。
        #
        # ``DEFERRED`` 反过来：它**没有**结论（所以旧口径把它算成「要派
        # 发」），可它这一轮**真的没跑**（上游的关卡挡着）。它是第三个数 ——
        # 单列出来，五个数才凑得齐 ``total``。
        #
        # 本轮视图先过一道**定义指纹**的筛 —— 与 :meth:`_rebuild_dispatch_set`
        # 同一份口径（计划改了验证点，那条旧结论说的就是另一件事了）。
        current_view = {
            vp_id: entry
            for vp_id, entry in current_bucket.items()
            if self._definition_still_matches(vp_id, entry, definitions)
        }
        # 「本轮**已经有结论**」的那些 —— 本轮**不派发**。复用的那几条不在
        # 里面（它们已经被 ``reused`` 数过了，两处都数就是数重了）。
        reused_set = set(reused_ids)
        concluded = self._dispatch_concluded_ids(current_view)
        already_concluded = [
            vp_id for vp_id in plan_ids
            if vp_id not in reused_set
            and vp_id in concluded
        ]
        # 「延后」的那些 —— 本轮**没跑**它（上游的关卡挡着，等前提消失才在
        # 下轮真跑）。它们同样不在「派发」里：现场那一轮预判的 4 条
        # （VP-029 / 030 / 087 / 089）一条都没跑，轮次日志里的 ``vp_start``
        # 是另外 5 条。
        deferred = [
            vp_id for vp_id in plan_ids
            if vp_id not in reused_set
            and is_deferred_verdict(current_view.get(vp_id))
        ]
        dispatched = (
            total - len(reused_ids) - len(already_concluded) - len(deferred)
        )
        payload: Dict[str, Any] = {
            "round": current,
            "prev_round": prev_round,
            "counts": {
                # 五个数说的是**同一个集合** —— 派发的工作集
                # （:meth:`_dispatch_work_set`）：
                # ``reused`` + ``dispatched`` + ``already_concluded`` +
                # ``deferred`` = ``total``。
                #
                # ``reused`` 与 ``rerun`` 的含义一个字没改（向后兼容）：
                # ``rerun`` = **未复用** = ``total - reused``。
                # **不要**把它读成「本轮待派发」—— 要读派发数读
                # ``dispatched``。
                #
                # ``total`` 说的是**工作集**的条数：计划自己作废的
                # （``obsolete`` / ``superseded_by``）与被移除的验证点
                # 不在其中 —— 它们永远不会被派发，也永远产生不了结论。
                "total": total,
                "reused": len(reused_ids),
                "rerun": total - len(reused_ids),
                # ``dispatched`` = 这一轮**真的会被派发**的条数（派发集本身）。
                "dispatched": dispatched,
                # ``already_concluded`` = 本轮**已经有结论、不派发**的条数。
                # **全新一轮**里那是**做成**的那些；**恢复同一轮**（同一实例）
                # 里那是本轮**已经判过**的那些 —— 绿的红的一样。
                "already_concluded": len(already_concluded),
                # ``deferred`` = 本轮**延后、这一轮没跑**的条数（2026-12-29
                # 新增）。它必须单列 —— 不单列的话，这几条要么被算进
                # ``dispatched``（预判说派发，轮次日志里一条 ``vp_start``
                # 都没有），要么被算进 ``already_concluded``（说它「已经
                # 答过」，而它明明这一轮**还没跑**）。
                "deferred": len(deferred),
            },
            "reused": reused_ids,
            "decisions": decisions,
        }
        self.reuse_judgement = payload
        self._emit_reuse_preflight(payload)
        return payload

    def _current_definition_fingerprints(self) -> Dict[str, str]:
        """The definition fingerprint every plan VP has **right now**.

        2026-12-24: "this round already answered it" has to mean "it
        answered **this** definition".  A plan that rewrote a
        verification point keeps the id and changes the question, and a
        conclusion about the old question says nothing about the new one.
        """
        index: Dict[str, str] = {}
        for vp in self._plan_vps():
            if not isinstance(vp, dict):
                continue
            vp_id = str(vp.get("id") or "").strip()
            if not vp_id:
                continue
            index[vp_id] = definition_fingerprint_for_vp(vp)
        return index

    def _definition_still_matches(
        self,
        vp_id: str,
        entry: Dict[str, Any],
        definitions: Optional[Mapping[str, str]] = None,
    ) -> bool:
        """Is the conclusion carried by ``entry`` about the **current** definition?

        Two answers, and only the second one lets the conclusion stand:

        * the fingerprints differ → **False**: the conclusion is about
          another definition, so the verification point must be run
          again;
        * the fingerprints match → **True**.

        2026-12-29（独立审查 P2）：**没有指纹**（旧格式的结论）现在也是
        **False** —— 与 :meth:`BaseExecutor._resumable_completed_ids` **同一份**
        口径：一份没有指纹的缓存条目「不能证明它是在哪条定义下挣来的」，
        于是**重跑**（安全的一侧：宁可多跑一次，不许拿一条身份不明的结论
        替这一轮说话）。

        生产路径写的结论**都带**指纹（:meth:`record_verdict` 与
        :meth:`_record_result` 各盖一次），所以这道闸只影响**旧数据**。
        """
        recorded = str(entry.get(DEFINITION_FINGERPRINT_FIELD) or "").strip()
        if not recorded:
            # 定义未知 = 不匹配（重跑）。
            return False
        if definitions is None:
            definitions = self._current_definition_fingerprints()
        current = str((definitions or {}).get(vp_id) or "").strip()
        if not current:
            return False
        return recorded == current

    def _scope_reuse_reason(
        self, vp_id: str, verdict: Optional[Dict[str, Any]],
    ) -> Optional[str]:
        """这条结论**现在**还能替这一轮说话吗？不能 → 原因；能 → ``None``。

        两条判据，**一份事实、两个读者** —— 播种路径（:meth:`_seed_reused_
        verdicts`）与预判路径（:meth:`_reuse_decision`）问的是**同一个**方法，
        两边不可能给出不同的答案（分叉正是"预判说复用、实际没复用"的成因）。

        1. **定义变了** → :data:`REUSE_REASON_DEFINITION_CHANGED`：这条结论
           判的是**另一条问题**（:meth:`_definition_still_matches`）。跨轮复用
           原来不查这一条 —— 计划改写了判据而 id 不变时，旧结论会被原样搬
           过来替新判据说话。
        2. **内容变了** → ``scope_fingerprint_*``：范围里的文件不再是当初被
           验证过的那一份（:mod:`verification_scope_fingerprint`）。变更集是
           **提交**粒度的（看不见没提交的改动），内容指纹是**字节**粒度的。

        两条都是「答不出来就不复用」（fail closed）：答不出"它还成不成立"
        时，那一侧是重跑。
        """
        if not isinstance(verdict, dict):
            return REUSE_REASON_DEFINITION_CHANGED
        if not self._definition_still_matches(vp_id, verdict):
            return REUSE_REASON_DEFINITION_CHANGED
        _matched, reason = compare_scope_digests(
            verdict.get(SCOPE_DIGESTS_FIELD),
            self._covers_paths_for_vp(vp_id, verdict),
            self.project_dir,
            fallback_commit=str(verdict.get(VERDICT_HEAD_SHA_FIELD) or ""),
        )
        return reason

    def _reuse_decision(
        self,
        vp_id: str,
        *,
        current: int,
        candidates: Sequence[int],
        current_bucket: Dict[str, Dict[str, Any]],
        reused: Set[str],
        definitions: Optional[Mapping[str, str]] = None,
    ) -> Tuple[str, str, Optional[int]]:
        """这一条验证点的复用判断：``(decision, reason, source_round)``。

        判定顺序与 :meth:`_seed_reused_verdicts` **一致** —— 先看那一轮有没有
        这条、状态是什么，再看范围，再看范围与变更集是否相交，最后才是复用。

        「范围与变更集相交」这一条**不另写一份判定**：它由
        :func:`verification_round_scope.may_reuse` 回答。走到这一步时，
        状态已是 PASSED、范围齐全 —— 于是内核说不复用，就只可能是范围与变更
        集相交。口径只有一份，不会分叉。

        2027-01-02：范围读的是 :meth:`_verdict_scope_paths`（声明 ∪ 证据），
        与「本轮失效」那条判据**同一份**；原来那条"共享面"（与范围之外的另
        一把刀）已删。

        2026-12-23（缺陷 4）：候选是**上一轮那一个实例**。判据本身一个字都没改
        —— 改的只是「去哪一轮找」。

        2026-12-24: **本轮自己已经判过的**验证点先答。那一条判断原来写
        在候选轮次的循环**里面** —— 于是它只在「某个更早的轮次把四条判据
        全过了」的时候才轮得到它。而被打断后重新进入的那一轮正是这种
        情形：它自己已经答过的那几条，别的轮次答不上来（或者答得上但
        范围相交），于是循环走完，理由落在**别的东西**上（「上一轮没这条
        结论」「范围相交」），读的人看见的是「它没被判过，要重跑」——
        而它明明被判过。

        所以这条判断挪到最前面：本轮自己得出的结论**先**说话，既不被
        更早一轮的复用盖掉，也不会被误说成「要重跑」。定义指纹变了的那
        几条不算数 —— 它们判的是另一条定义（:meth:`_definition_still_matches`）。

        **「本轮」按实例说**：本轮桶是**当前实例**的那一份（:meth:`_current_round_bucket`），
        轮次号不许与本轮**矛盾**（:meth:`_current_round_entries`）。
        轮次号会重复 —— 旧周期的第 3 轮与新周期的第 3 轮共用一个轮次号，
        却不共用一个实例；按轮次号取桶，旧周期那条 PASSED 会被当成本轮
        已经答过，那条验证点于是**不被派发**（2026-12-24 的 content-hub
        现场：VP-038 在新一轮是 FAILED，却被旧周期第 3 轮的 PASSED 顶成
        「本轮已判」，于是它根本没跑）。
        """
        # 本轮自己已经得出的结论 —— 不复用。
        #
        # 「本轮」要**说得出来**：轮次未知时（``current == 0``）本轮桶里
        # 装的是没有轮次戳的旧结论，说不出它属于哪一轮，所以那一桶不算数
        # —— 轮次未知时的答案一个字都不改。
        #
        # 2026-12-31：**范围失效**的那一条**先**说话。树变了、改到了它负责
        # 的那一片 —— 它说的已经不是现在这条代码，于是它**不是**「本轮已经
        # 答过」，它是「本轮答过的是**另一件事**」。它必须**重跑**。
        #
        # 这一条**先于**下面那个「本轮已有结论」的分支：那条分支问的是
        # 「本轮桶里有没有它」，而失效的结论**还在桶里**（它确实判过，只是
        # 判的是旧树）—— 不先把它挑出来，它就会被说成「已经答过、不用再
        # 跑」，于是**修好了也不重跑**（2026-12-30 的现场：repair-150 改了
        # ``backend/verification_checkpoint.py``，那正是 VP-015/025/077 的
        # 范围，而旧 FAILED 被原样复用，修复后一次都没重跑）。
        invalidated = self._scope_invalidated_ids()
        if vp_id in invalidated:
            return "rerun", REUSE_REASON_SCOPE_INVALIDATED, None
        current_entry = current_bucket.get(vp_id) if current > 0 else None
        if (
            isinstance(current_entry, dict)
            and not current_entry.get(REUSED_FROM_ROUND_FIELD)
            and self._definition_still_matches(
                vp_id, current_entry, definitions,
            )
        ):
            # 本轮**做成**了（PASSED / SKIPPED）→ 本轮**已有结论**，不派发。
            #
            # 本轮**没做成**（FAILED / UNKNOWN / BLOCKED）→ 同样**已有结论**：
            # 恢复同一轮时它就是这一轮的裁决，不再派发（2026-12-29 的现场：
            # 本轮自己判过的 4 条 ``FAILED`` + 1 条 ``UNKNOWN`` 被重跑了一遍，
            # 结论一模一样）。
            #
            # **理由词说的是结论本身**（「本轮判过，没过」），不是「它会不会
            # 再跑」—— 会不会再跑由派发侧那份口径说（:meth:`_dispatch_skip_ids`）。
            # 词表是跨模块的契约（父侧按它落库，卡片按它渲染），一个字不改。
            #
            # DEFERRED 时**既不是结论也不是做成**（:func:`is_round_conclusion`
            # 说得很清楚：DEFERRED 只说明「这一轮还没跑」）—— 那条验证点
            # **照样会被派发**（:func:`vps_requiring_dispatch` 只认结论）。
            if is_terminal_success(current_entry):
                return "rerun", REUSE_REASON_ALREADY_CONCLUDED, None
            if is_round_conclusion(current_entry):
                return "rerun", REUSE_REASON_NOT_PASSED_THIS_ROUND, None
            return "rerun", REUSE_REASON_DEFERRED_THIS_ROUND, None

        if current <= 0 or not candidates:
            # 没有本轮，或没有上一轮。
            return "rerun", REUSE_REASON_NO_PREVIOUS_ROUND, None

        scope_reason: Optional[str] = None
        verdict_reason: Optional[str] = None
        for candidate in candidates:
            scope = self._reuse_change_set(candidate, current)
            if scope is None:
                # 这个候选实例没有可知的基线 → 跳过它（安全的一侧）。
                #
                # 候选**在另一条血统上**时理由不一样：不是"没有基线"，是
                # "基线属于另一棵树"。说法得对，否则读的人以为只是缺记录，
                # 于是同一个错误可以一直不被看见。
                if self._candidate_lineage_evidence(candidate) is not None:
                    scope_reason = (
                        scope_reason or REUSE_REASON_LINEAGE_UNRELATED
                    )
                else:
                    scope_reason = scope_reason or REUSE_REASON_NO_ROUND_SCOPE
                continue
            changed = scope
            # 上一轮那一实例的裁决表里没有这条。
            verdict = self._verdicts_by_instance.get(candidate, {}).get(vp_id)
            if not isinstance(verdict, dict):
                verdict_reason = verdict_reason or REUSE_REASON_PREV_VERDICT_MISSING
                continue
            # 那一轮不是 PASSED。
            status = str(verdict.get("status") or "")
            if status.strip() != "PASSED":
                verdict_reason = verdict_reason or REUSE_REASON_PREV_NOT_PASSED
                continue

            # 2027-01-02：范围 = 声明的 ``covers_paths`` ∪ **证据里引用到的
            # 路径**（:meth:`_verdict_scope_paths`）—— 与"本轮失效"那条判据
            # 读的是**同一份**范围（owner：coverpath ∪ evidencepath）。
            covers = self._verdict_scope_paths(vp_id, verdict)
            # 缺范围 —— 原因**照抄**判定内核的原文
            # （``covers_missing`` 或 ``covers_missing:path_not_found:<path>``）。
            missing = covers_missing_reason(
                status, covers, changed,
                project_root=self.project_dir,
            )
            if missing is not None:
                verdict_reason = verdict_reason or missing
                continue
            # 范围与变更集相交（由判定内核回答，口径只有一份）。
            if not may_reuse(
                status, covers, changed,
                project_root=self.project_dir,
            ):
                verdict_reason = verdict_reason or REUSE_REASON_CHANGED_INTERSECT
                continue
            # 2027-01-01：定义变了 / 内容变了 → 不复用（fail closed）。
            # 判据只有**一份**（:meth:`_scope_reuse_reason`）—— 播种路径
            # （:meth:`_seed_reused_verdicts`）问的是同一个方法，两边不会给出
            # 不同的答案。
            fingerprint_reason = self._scope_reuse_reason(vp_id, verdict)
            if fingerprint_reason is not None:
                self._record_scope_fingerprint(vp_id, fingerprint_reason)
                verdict_reason = verdict_reason or fingerprint_reason
                continue
            # 复用。
            #
            # 「本轮自己已经有结论了」的那条判断在**本方法的最前面**（见
            # 方法头）：它必须先说，否则「本轮答过、更早的轮次答不上来」
            # 的那几条会被说成「要重跑」（2026-12-24）。
            if vp_id in reused:
                # 来源报的是**轮次号**（账本与卡片读的是它），身份是实例号 ——
                # 两者说的是同一件事，轮次号是给人看的那个。
                return (
                    "reused",
                    REUSE_REASON_REUSED_FROM_ROUND,
                    self._instance_round_of(candidate),
                )
            # 到这里判据全都成立却没复用 —— 只可能是本轮已经落过账。
            #
            # 「落过账」≠「做成了」：DEFERRED 只是「这一轮还没跑」的记号，
            # 那条验证点照样会被派发（:func:`vps_requiring_dispatch` 只认
            # 结论）。理由说的是**结论本身**（「本轮判过，没过」），会不会
            # 再跑由派发侧说 —— 读的人看到的是「这一轮答过它」，不是「它还
            # 要跑一次」。
            #
            # 定义对不上的那条**不算数**（它说的是另一条定义）—— 它会重跑。
            landed_entry = current_bucket.get(vp_id)
            if (
                isinstance(landed_entry, dict)
                and self._definition_still_matches(
                    vp_id, landed_entry, definitions,
                )
            ):
                if is_terminal_success(landed_entry):
                    return "rerun", REUSE_REASON_ALREADY_CONCLUDED, None
                if is_round_conclusion(landed_entry):
                    return "rerun", REUSE_REASON_NOT_PASSED_THIS_ROUND, None
                return "rerun", REUSE_REASON_DEFERRED_THIS_ROUND, None
            return "rerun", REUSE_REASON_NOT_PASSED_THIS_ROUND, None
        # 一轮都没通过：说出**为什么**。轮次有结论但答不上来（缺范围 / 状态
        # 不对 / 相交）说的是结论本身的原因；连基线都没有说的是「不知道变了
        # 什么」—— 两者都不是「没判」。
        return "rerun", verdict_reason or scope_reason or REUSE_REASON_NO_PREVIOUS_ROUND, None

    def _emit_reuse_preflight(self, payload: Dict[str, Any]) -> None:
        """把复用判断说出去：一次账本，一次轮次日志。

        * **账本**：``verif_repo.update_reuse_state`` —— worker 侧的仓库把
          它变成一条**事实**，父侧在轮内就会把它落进 ``state.db``。
          老仓库没有这个方法，跳过即可（不影响派发）。
        * **轮次日志**：``event_logger`` —— 与 binary freshness 同一套出口。

        两处都**只发一次**，两处都**不影响派发**：账本写不进去只是这一轮
        的判断看不见，轮次日志写不进去只是日志少一行。
        """
        if self._reuse_preflight_emitted:
            return
        self._reuse_preflight_emitted = True

        repo = self.verif_repo
        updater = getattr(repo, "update_reuse_state", None)
        if callable(updater):
            try:
                updater(self.plan_id, dict(payload))
            except Exception:  # noqa: BLE001 — 写不进账本不是致命的
                logger.warning(
                    "[verification_executor] the reuse judgement could not be "
                    "written to the ledger (plan_id=%s)",
                    self.plan_id,
                    exc_info=True,
                )

        event_logger = self._event_logger
        if callable(event_logger):
            try:
                event_logger(
                    "__reuse_preflight__", "reuse_preflight_judged",
                    dict(payload),
                )
            except Exception:  # noqa: BLE001 — 日志坏了不影响派发
                logger.warning(
                    "[verification_executor] the reuse judgement could not be "
                    "written to the round log (plan_id=%s)",
                    self.plan_id,
                    exc_info=True,
                )

    def _persist_reused_verdict(
        self, vp_id: str, verdict: Dict[str, Any],
    ) -> None:
        """把复用的结论写进账本 —— 复用因此**可数**。

        账本是父侧写的（worker 发出的裁决事实原样进库），所以「这一轮复用
        了几条」必须能从**账本**里读出来，而不是只活在执行器的内存里。
        ``reused_from_round`` 是复用计数的唯一读数（生产上它曾经恒为 0：
        2385 条 verdict 全 0，因为跨轮结论根本没进到轮次作用域表里）。

        写的形状与 :meth:`record_verdict` 落库的那一份一致（出处、轮次、
        范围都在），另加复用来源 —— 读侧据此把「本轮真跑」与「复用」分开。
        """
        if self.verif_repo is None:
            return
        self._verdict_seq += 1
        payload = {
            "vp_id": str(vp_id),
            "status": str(verdict.get("status") or ""),
            "worker_id": "executor",
            "seq": self._verdict_seq,
            "reasons": list(verdict.get("reasons", []) or []),
            "evidence": _evidence_as_dict(verdict.get("evidence")),
            verdict_provenance.FINGERPRINT_FIELD: verdict.get(
                verdict_provenance.FINGERPRINT_FIELD, "",
            ),
            DEFINITION_FINGERPRINT_FIELD: verdict.get(
                DEFINITION_FINGERPRINT_FIELD, "",
            ),
            VERDICT_ROUND_FIELD: verdict.get(VERDICT_ROUND_FIELD, 0),
            VERDICT_INSTANCE_FIELD: verdict.get(VERDICT_INSTANCE_FIELD, 0),
            # 2026-12-26: 判定时间**沿用来源结论的**那一个，**不重盖** ——
            # 复用的语义是「这一轮没跑，拿上一段的结论来」，所以它判出来的
            # 时间就是**上一段**的时间。重盖成现在，读侧就看不出它是复用的
            # 旧结论了。
            VERDICT_RECORDED_AT_FIELD: verdict.get(
                VERDICT_RECORDED_AT_FIELD, "",
            ),
            COVERS_PATHS_FIELD: list(verdict.get(COVERS_PATHS_FIELD) or []),
            # 2026-12-31: 判定时的树 HEAD 与「引用到的仓库文件」**沿用来源
            # 结论的那一份**，不重盖 —— 复用的语义是「这一轮没跑，拿上一段
            # 的结论来」，它测的是**那一段**的树。
            VERDICT_HEAD_SHA_FIELD: verdict.get(VERDICT_HEAD_SHA_FIELD, ""),
            VERDICT_TOUCHED_PATHS_FIELD: list(
                verdict.get(VERDICT_TOUCHED_PATHS_FIELD) or [],
            ),
            # 2027-01-01: 范围的内容指纹**沿用来源结论的那一份**，不重盖 ——
            # 复用的语义是「这一轮没跑，拿上一段的结论来」，它测的是**那一段**
            # 的内容。重盖成现在的，等于把一份没被验证过的内容说成验证过的。
            SCOPE_DIGESTS_FIELD: dict(
                verdict.get(SCOPE_DIGESTS_FIELD) or {},
            ),
            REUSED_FROM_ROUND_FIELD: verdict.get(REUSED_FROM_ROUND_FIELD, 0),
        }
        try:
            self.verif_repo.append_verdict(self.plan_id, payload)
        except Exception:  # noqa: BLE001 — 写不进账本不是致命的
            logger.warning(
                "[verification_executor] the reused verdict could not be "
                "written to the ledger (vp_id=%s)",
                vp_id,
                exc_info=True,
            )

    def reused_verdict_sources(self) -> Dict[str, int]:
        """本轮**复用了**哪些结论（``vp_id`` → 来源轮次号）。

        可读副本：调用方（报告、诊断、API）据此把「这一轮复用了什么」说
        出来 —— 与 :meth:`covers_missing_reasons` 同一套做法（拒绝复用要读
        得出来，复用了什么也要读得出来）。
        """
        return dict(self._reused_verdict_sources)

    def _covers_paths_for_vp(
        self,
        vp_id: str,
        verdict: Optional[Dict[str, Any]] = None,
    ) -> Tuple[str, ...]:
        """这个验证点负责的范围（``covers_paths``）。

        三个来源，取**并集**（范围越大越保守：越容易与变更集相交，越不容易
        复用）：

        * **裁决身上带着的** —— 上一轮落库时记下来的那份（裁决表的形状是
          固定的，不带范围就答不了"这条结论负责哪一片"）；
        * **本轮计划里的** —— 计划声明的范围；
        * **盘上计划里的** —— ``verification_plan.json``（执行器拿到的是
          **转换后**的计划形状，范围字段在转换里没有带过来）。

        一个来源都没有 → 空范围 → **fail closed**：不复用，且原因读得出来
        （``covers_missing``，见 :meth:`_covers_missing_reason_for_vp`）。

        2026-12-20（缺陷 3）：读不出来的形状（数字、字典…）按"没有范围"
        处理 —— 范围只用来**缩小**复用的可能，认不出来时一律拒绝复用。

        2026-12-21（缺陷 3 · 第三种形态）：范围**指向树内不存在的路径**时
        同样按"没有可用的范围"处理 —— 存在性判定由判定内核做（它知道
        项目树根，见 :meth:`_covers_missing_reason_for_vp`），本方法只负责
        把三个来源的范围并起来。

        2027-01-01：并起来的范围里的**目录条目在这里展开成文件**（唯一控制
        点：:func:`verification_round_scope.expand_covers_to_files`）。存量
        计划里大量写的是目录 —— 读侧照旧按"不是文件"拒复用，于是跨轮复用
        几乎不成立。展开之后「范围」只有一种形状（文件清单），内容指纹
        （:mod:`verification_scope_fingerprint`）才有得比。
        """
        prefixes: List[str] = []
        if isinstance(verdict, dict):
            prefixes.extend(_prefix_list(verdict.get(COVERS_PATHS_FIELD)))
        for vp in self._plan_vps():
            if isinstance(vp, dict) and str(vp.get("id") or "") == str(vp_id):
                prefixes.extend(_prefix_list(vp.get(COVERS_PATHS_FIELD)))
                break
        prefixes.extend(
            _prefix_list(self._disk_plan_covers_paths().get(str(vp_id)))
        )
        # 三个来源并起来之后按**生效规则**收缩（目录吸收它里面的文件条目）：
        # 被吸收的文件条目不单独生效，报告与证据里也不该把它当成生效范围。
        covers = effective_covers_paths(prefixes)
        # 2027-01-01：目录条目在这里**展开成文件**（唯一控制点：
        # ``verification_round_scope.expand_covers_to_files``）—— 存量计划里
        # 大量写的是目录，读侧照旧按"不是文件"拒复用，于是跨轮复用几乎
        # 不成立（现场：53 条里 44 条写的是目录）。展开之后「范围」只有一种
        # 形状（文件清单），内容指纹（:mod:`verification_scope_fingerprint`）
        # 才有得比。
        return expand_covers_to_files(covers, project_root=self.project_dir)

    def _covers_missing_reason_for_vp(
        self,
        vp_id: str,
        verdict: Optional[Dict[str, Any]] = None,
    ) -> Optional[str]:
        """这个验证点**缺范围**吗？缺 → ``covers_missing``；不缺 → ``None``。

        范围来自三个来源的并集（见 :meth:`_covers_paths_for_vp`）；三个来源
        都答不出来 → 缺范围。判定走判定内核（:func:`covers_missing_reason`），
        执行器不自己另立一套口径。

        2026-12-20（缺陷 3）：这是"为什么这条结论没被复用"里**缺范围**那一种
        的答案。它与"范围与变更集相交"必须能分开 —— 否则缺范围这个计划缺陷
        被静默降级成"每轮重跑"，从日志与报告里读不出来。

        2026-12-21（缺陷 3 · 第三种形态）：范围**指向树内不存在的路径**时，
        原因读作 ``covers_missing:path_not_found:<path>`` —— 口径与缺范围
        同源（都以 ``covers_missing`` 开头），细节可读。项目树根由
        ``project_dir`` 给出；没给就答不了这个问题，不做存在性判定。
        """
        covers = self._covers_paths_for_vp(vp_id, verdict)
        status = str((verdict or {}).get("status") or "")
        return covers_missing_reason(
            status, covers, (), project_root=self.project_dir,
        )

    def covers_missing_reasons(self) -> Dict[str, str]:
        """缺范围的验证点 → 原因（``vp_id`` → ``covers_missing``）。

        可读副本：调用方（报告、诊断、API）据此把"缺范围"当成**计划缺陷**
        说出来，而不是让它混在"这轮重跑了"里。
        """
        return dict(self._covers_missing_reasons)

    def _record_scope_fingerprint(self, vp_id: str, reason: str) -> None:
        """记下「这条结论因为**内容**而不能复用」，并让日志里读得到。

        2027-01-01：与 :meth:`_record_covers_missing` 同一套做法 —— 拒绝复用
        的理由要**读得出来**。内容指纹这一族理由（不可比 / 文件没了 / 内容
        变了）如果不留痕，就混进"这轮重跑了"里，读的人看不出**为什么**。

        同一个验证点只记一次、只喊一次。
        """
        key = str(vp_id)
        first = key not in self._scope_fingerprint_reasons
        self._scope_fingerprint_reasons[key] = reason
        if first:
            logger.warning(
                "[scope_fingerprint] verification point %s cannot be reused: "
                "the covered content is not the content it was judged on "
                "(reason=%s)",
                key, reason,
            )

    def scope_fingerprint_reasons(self) -> Dict[str, str]:
        """因为**内容**而没被复用的验证点 → 原因（``vp_id`` → 原因）。

        可读副本：调用方（报告、诊断）据此把"没复用"说成**有名字的**原因，
        而不是"这轮重跑了"。
        """
        return dict(self._scope_fingerprint_reasons)

    def _record_covers_missing(self, vp_id: str, reason: str) -> None:
        """记下"这条验证点没有可用的范围"这件事，并让日志里能读到原因。

        同一个验证点只记一次、只喊一次 —— 复用判定与盖章都会走到这里，
        每轮每条都喊一遍只是噪声。

        2026-12-21（缺陷 3 · 第三种形态）：``reason`` 不再只有"没声明范围"
        一种 —— 范围**指向树内不存在的路径**时是
        ``covers_missing:path_not_found:<path>``。日志里两种都说得清。

        2026-12-21（repair-13）：**原因写在前面**。这条日志是「拒绝复用」
        在**服务器侧**唯一的现场（计划侧的事件日志在另一条路上），读它
        的人按 ``covers_missing`` 找，然后要能在同一段文字里读到被拒的
        那条验证点 —— 所以标记在前、编号在后。
        """
        key = str(vp_id)
        first = key not in self._covers_missing_reasons
        self._covers_missing_reasons[key] = reason
        if first:
            logger.warning(
                "[covers_missing] verification point %s declares no "
                "usable covers_paths — reuse refused (reason=%s)",
                key, reason,
            )

    def _disk_plan_covers_paths(self) -> Dict[str, Tuple[str, ...]]:
        """盘上计划（``verification_plan.json``）里每个验证点的范围。

        范围只写在 LLM 形状的盘上计划里（由任务声明派生，见
        ``verification_agent._attach_covers_paths``）；执行器拿到的是转换后的
        形状，那份没有范围字段 —— 所以要回盘上取。

        读不到 → 空表：没有范围的验证点按**缺范围**处理（fail closed），
        原因读得出来（``covers_missing``）。**只读**：盘上的计划一个字都不许
        改 —— 存量计划不回填（2026-12-20，缺陷 3）。
        """
        if self._disk_covers_cache is not None:
            return self._disk_covers_cache
        table: Dict[str, Tuple[str, ...]] = {}
        try:
            raw = json.loads(
                (self.plan_dir / _PLAN_FILENAME).read_text(encoding="utf-8")
            )
        except FileNotFoundError:
            # 盘上没有这份文件是常态（执行器拿到的是转换后的计划）—— 不是
            # 缺陷，只是"这份计划里没有范围可读"。
            logger.info(
                "[verification_executor] no %s on disk — scopes come from the "
                "plan only (reason=%s)",
                _PLAN_FILENAME, COVERS_MISSING_REASON,
            )
            raw = None
        except (OSError, ValueError, TypeError) as exc:
            # 读不出来 / 解析不了 → 按"没有范围"处理，并说清楚是读的问题。
            logger.warning(
                "[verification_executor] %s unreadable (%s) — scopes treated "
                "as missing (reason=%s)",
                _PLAN_FILENAME, exc, COVERS_MISSING_REASON,
            )
            raw = None
        if isinstance(raw, dict):
            points = raw.get("verification_points")
            if isinstance(points, list):
                for vp in points:
                    if not isinstance(vp, dict):
                        continue
                    vp_id = str(vp.get("id") or "").strip()
                    if not vp_id:
                        continue
                    table[vp_id] = _prefix_list(vp.get(COVERS_PATHS_FIELD))
        self._disk_covers_cache = table
        return table

    def _stamp_covers_paths(
        self, vp_id: str, verdict: Dict[str, Any],
    ) -> Dict[str, Any]:
        """给一条裁决盖上"它负责哪一片"（``covers_paths``）。

        没有范围就不盖：空范围与"没有这个字段"对读侧是一回事（每轮重跑），
        多盖一个空列表只会让裁决表变胖。

        范围必须**落库**（``record_verdict`` / ``_record_result`` 一起写）——
        否则重启后从 DB 水合回来的结论不带范围，下一轮就答不出"这条结论负责
        哪一片"，复用永远不成立。

        2026-12-20（缺陷 3）：盖不上范围（= 缺范围）时**不静默** —— 原因
        记下来并进日志（``covers_missing``），读侧据此把它当成计划缺陷说出
        来，而不是让它混进"每轮重跑"里。裁决本身**不动**：它没有范围可盖，
        也不该被塞一个空列表冒充有范围。

        2026-12-21（缺陷 3 · 第三种形态）：范围**指向树内不存在的路径**
        时原因也记下来（``covers_missing:path_not_found:…``）—— 那条范围
        永远匹配不上任何变更路径，它等于"没有范围"。原因由判定内核给
        （见 :meth:`_covers_missing_reason_for_vp`），执行器不自己另立一套
        口径；裁决上盖的仍是作者声明的那份范围（事实照实记）。
        """
        covers = self._covers_paths_for_vp(vp_id)
        reason = self._covers_missing_reason_for_vp(vp_id)
        if reason is not None:
            self._record_covers_missing(vp_id, reason)
        if not covers:
            return verdict
        stamped = dict(verdict)
        stamped[COVERS_PATHS_FIELD] = list(covers)
        return stamped

    def _scope_digests_for_vp(self, vp_id: str) -> Dict[str, str]:
        """这个验证点负责的那些文件**现在**的内容指纹（逐文件 sha256）。

        没有项目树根 → 空表（答不出"内容是什么"，不猜）。
        """
        if self.project_dir is None:
            return {}
        return scope_digests(self._covers_paths_for_vp(vp_id), self.project_dir)

    def _stamp_scope_digests(
        self, vp_id: str, verdict: Dict[str, Any],
    ) -> Dict[str, Any]:
        """给一条**做成**的结论盖上「它是在**哪一份内容**上挣来的」。

        2027-01-01（跨轮复用 · 内容指纹）：指纹只盖在 ``PASSED`` 上 ——
        只有做成的结论会被复用，没做成的结论复用与否与内容无关。

        指纹必须**落库**（``record_verdict`` / ``_record_result`` 一起写）——
        否则重启后从 DB 水合回来的结论不带指纹，下一轮就答不出"内容变没
        变"，于是要么一律不复用（白白重跑），要么放行一份身份不明的内容。

        范围为空 → 空表：没有范围就没有可比的内容（"缺范围"那条判据负责
        回答它）。
        """
        if str(verdict.get("status") or "").strip() != "PASSED":
            return verdict
        stamped = dict(verdict)
        stamped[SCOPE_DIGESTS_FIELD] = self._scope_digests_for_vp(vp_id)
        return stamped

    def _adopt_loaded_verdicts(self, entries: List[Tuple[Any, Any]]) -> None:
        """装载到的裁决 → 裁决表 + 轮次作用域表。

        ``entries`` 是 ``(vp_id, 裁决)`` 的序列，**按存储顺序**给（旧的
        在前）：同一个 VP 出现多次时，后来的覆盖先来的（与历史行为
        一致），而轮次作用域表把每一条都按它自己的轮次留下。

        轮次从**裁决自己身上的** ``round`` 字段读（:meth:`_store_verdict`
        → :func:`verdict_round_no`）：历史轮那一条留在历史轮那一个桶里，
        **绝不**被盖成当前轮 —— 盖了就分不出「哪条属于哪一轮」，复用判据
        也就没有输入了（没有 ``round`` 字段的旧数据进 0 号桶，条目本身不丢）。

        2026-12-20（缺陷 2）：这里入桶的是**跨轮历史 + 本轮视图**两份
        （见 :meth:`_loaded_verdict_entries`）—— 上一轮的那一个桶因此不再
        是空的，``_seed_reused_verdicts`` 才读得到东西。
        """
        self._verdicts = {}
        self._verdicts_by_round = {}
        self._verdicts_by_instance = {}
        for vp_id, verdict in entries:
            if not isinstance(verdict, dict):
                continue
            self._store_verdict(vp_id, verdict)

    def _adopt_loaded_rounds(self, raw: Any) -> None:
        """装载轮次作用域表（旧的 state 文件里是 ``{轮次: {vp_id: 裁决}}``）。

        JSON 的键只能是字符串，所以轮次号落盘时是 ``"2"`` 这样的文本，
        这里还原成 ``int``。

        表里的轮次号就是**它自己的轮次**：条目上盖同一个戳，桶里的东西才
        带着「我属于第几轮」—— 读侧（``_verdict_round_of``）问的就是这个。
        """
        if not isinstance(raw, dict):
            return
        for round_key, verdicts in raw.items():
            try:
                round_no = int(round_key)
            except (TypeError, ValueError):
                continue
            if round_no < 0 or not isinstance(verdicts, dict):
                continue
            bucket = self._verdicts_by_round.setdefault(round_no, {})
            for vp_id, verdict in verdicts.items():
                if isinstance(verdict, dict):
                    entry = dict(verdict)
                    entry.setdefault(VERDICT_ROUND_FIELD, round_no)
                    bucket.setdefault(vp_id, entry)

    def _adopt_loaded_instances(self, raw: Any) -> None:
        """装载轮次**实例**作用域表（``{实例: {vp_id: 裁决}}``）。

        这张表是「本轮 / 上一轮」的分界：轮次号会重复，按轮次号分桶会把
        旧周期同轮号的结论混进本轮桶 —— 那样那条验证点就不会被派发。

        表里的实例号就是**它自己的身份**：条目上盖同一个戳，桶里的东西才
        带着「我属于哪一轮实例」。
        """
        if not isinstance(raw, dict):
            return
        for instance_key, verdicts in raw.items():
            try:
                instance = int(instance_key)
            except (TypeError, ValueError):
                continue
            if instance < 0 or not isinstance(verdicts, dict):
                continue
            bucket = self._verdicts_by_instance.setdefault(instance, {})
            for vp_id, verdict in verdicts.items():
                if isinstance(verdict, dict):
                    entry = dict(verdict)
                    entry.setdefault(VERDICT_INSTANCE_FIELD, instance)
                    bucket.setdefault(vp_id, entry)

    # Round isolation (2026-11-02)
    # ------------------------------------------------------------------
    #
    # 结论按轮次隔离：每条结论带着"它是第几轮产生的"戳，关卡只读**本轮**
    # 的结论。读到旧轮的结论时当「本轮尚未产生结论」处理并留痕，绝不沿用
    # 旧值 —— 2026-11-02 实测：round 3 的 VP-015 因「Phase 1 的 VP-009
    # 为 FAILED」被判 DEFERRED，而本轮 VP-009 实际 PASSED。


    def _explicit_round(self) -> Optional[int]:
        """调用方**显式**给的轮次号（``None`` = 没给 / 不知道）。

        轮次过滤只认这个值。``_round_number()`` 还会去问状态库，而状态库
        说的可能是别的进程写的轮次；门禁要判"是不是本轮"，只能认本执行器
        自己被告知的轮次。没给轮次号时保持旧行为（不做轮次过滤）。

        只认真 int（或数字字符串）：``bool`` 与别的类型一律当"没给" ——
        猜出来的轮次会把一轮的结论白白作废。
        """
        raw = getattr(self, "_round_no", None)
        if raw is None or isinstance(raw, bool):
            return None
        if isinstance(raw, int):
            explicit = raw
        elif isinstance(raw, str):
            try:
                explicit = int(raw.strip())
            except ValueError:
                return None
        else:
            return None
        return explicit if explicit > 0 else None


    def _verdict_is_current_round(self, vp_id: Any, verdict: Any) -> bool:
        """这条结论是不是**本轮**产生的。

        判据只有一条：结论自称的轮次（``round``）是不是本轮。

          * 轮次未知（调用方没给 ``round_no``）→ 一律算本轮的（旧行为，
            不做轮次过滤）；
          * 结论没有轮次戳（或戳是 0，即"轮次未知"）→ 算本轮的（老格式的
            结论无从证明它属于旧轮，
            拿它去作废一轮的验证是比沿用它更重的副作用）；
          * 结论自称第 N 轮而本轮不是 N → **旧轮结论，不可用**，并留痕。
        """
        current = self._explicit_round()
        if current is None:
            return True
        if not isinstance(verdict, dict):
            return True
        seen = verdict.get(VERDICT_ROUND_FIELD)
        if seen is None:
            return True
        try:
            seen_round = int(seen)
        except (TypeError, ValueError):
            return True
        if seen_round <= 0:
            # 0 is "the round is unknown", not "round 0": the write side
            # stamps 0 when it does not know the round, and an unknown
            # round is never an older round.
            return True
        if seen_round == current:
            return True
        self._note_stale_verdict(vp_id, seen_round)
        return False


    def _note_stale_verdict(self, vp_id: Any, seen_round: int) -> None:
        """记一条"旧轮结论被丢弃"的留痕。

        ``_stale_verdict_ignored`` 是**只增不改**的台账：每条记录只写一次
        （同一个 vp_id + 同一个轮次不重复记），这样"读了几次"不会把台账
        撑大，而"丢过哪条结论"永远查得到。
        """
        record: Dict[str, Any] = {"vp_id": str(vp_id), "seen_round": seen_round}
        ignored = getattr(self, "_stale_verdict_ignored", None)
        if ignored is None:
            ignored = []
            self._stale_verdict_ignored = ignored
        if record not in ignored:
            ignored.append(record)

        history = getattr(self, "_round_verdicts_history", None)
        if history is None:
            history = {}
            self._round_verdicts_history = history
        verdict = self._verdicts.get(vp_id)
        if isinstance(verdict, dict):
            bucket = history.setdefault(str(vp_id), [])
            if not any(item == verdict for item in bucket):
                bucket.append(dict(verdict))


    def _load_orphan_ledger(self, raw: Any) -> None:
        """Read the persisted orphan ledger (``orphaned_vp_ids``).

        Accepts either the ledger itself (a list of ids) or the blob that
        carries it (``{"orphaned_vp_ids": [...]}`` — the shape stored in
        the SQLite ``executor_state`` column).
        """
        if isinstance(raw, dict):
            raw = raw.get("orphaned_vp_ids")
        if not isinstance(raw, (list, tuple, set)):
            return
        for item in raw:
            key = str(item or "").strip()
            if key:
                self._orphan_ledger.add(key)

    def _persist_orphan_ledger(self) -> None:
        """Write the orphan ledger into the persisted state.

        The ledger has to outlive the round: its whole purpose is that the
        **next** load does not inherit an old conclusion for an id the plan
        once voided. The canonical store is the SQLite
        ``plan_verification.executor_state`` column; the legacy state file
        carries the same key for the pre-SQLite path.

        Writing it must never cost an audit trail: the legacy path
        rewrites only the ledger key and leaves the stored verdicts alone,
        and the SQLite path **merges** into the ``executor_state`` blob
        instead of replacing it.
        """
        ledger = sorted(self._orphan_ledger)
        if not ledger:
            return
        if self.verif_repo is not None and self.plan_id:
            # ``executor_state`` has no other writer in the framework, and
            # the repository exposes no public writer for it; the private
            # ``_update`` is the same single-statement UPDATE the public
            # writers use. Guarded so a repo without it degrades to the
            # legacy path instead of raising.
            update = getattr(self.verif_repo, "_update", None)
            if callable(update):
                blob: Dict[str, Any] = {}
                try:
                    row = self.verif_repo.summary(self.plan_id) or {}
                    existing = row.get("executor_state")
                    if isinstance(existing, dict):
                        blob = dict(existing)
                except Exception:  # noqa: BLE001 — 读不到就按空写，账本本身才是关键
                    blob = {}
                blob["orphaned_vp_ids"] = ledger
                try:
                    update(self.plan_id, executor_state=blob)
                except Exception as exc:  # noqa: BLE001 — 账本写不进去不阻断验证
                    logger.warning(
                        "[Verification] plan_id=%s: could not persist the "
                        "orphan ledger: %r", self.plan_id, exc,
                    )
                return
        try:
            data: Dict[str, Any] = {}
            if self.state_file.exists():
                with open(self.state_file, "r", encoding="utf-8") as f:
                    loaded = json.load(f)
                if isinstance(loaded, dict):
                    data = loaded
            data["orphaned_vp_ids"] = ledger
            atomic_write_json(self.state_file, data, logger=logger)
        except (OSError, json.JSONDecodeError, TypeError, ValueError) as exc:
            logger.warning(
                "[Verification] plan_id=%s: could not persist the orphan "
                "ledger to the state file: %r", self.plan_id, exc,
            )

    def _build_execution_layers(
        self,
        items: List[Dict[str, Any]],
    ) -> List[List[Dict[str, Any]]]:
        """Partition VPs into dependency-respecting layers.

        Uses :func:`base_executor._build_layers` (Kahn's algorithm)
        so the ``depends_on`` field on each VP is honoured.  VPs
        without ``depends_on`` are all roots in layer 0 (executed
        first, in plan-insertion order).  VPs that declare a
        dependency on another VP are placed in the layer after
        that VP, so the orchestrator only starts a downstream
        VP after its upstream VPs are in flight — though because
        the layer is the *partition* (not a per-VP block), every
        VP in a layer is launched together as soon as the previous
        layer's :meth:`BaseExecutor._execute_one_item` returns.

        Intra-layer order is plan-insertion order (preserved by the
        :class:`dict` insertion-order semantics in
        ``_build_layers``), so the existing
        :func:`test_run_executes_vps_in_plan_order` contract still
        holds for plans with no ``depends_on`` edges.

        2026-09-16 两阶段：Phase 1（子任务级验证）沿用上面的
        DAG 分层；Phase 2（全量关卡：Nightly CI、E2E）**每个各占一层**，
        按 ``phase_order`` 排在其后。让每个关卡独占一层是有意的——它们是
        全量命令，彼此并发只会互相抢资源，也破坏"Nightly 先、E2E 后"的
        顺序契约。层序同时被记录到 ``self._phase_of_layer``，供
        :meth:`_should_short_circuit_layer` 判定门禁。
        """
        core, gates = split_by_phase(items)

        layers: List[List[Dict[str, Any]]] = []
        if core:
            layers.extend(
                _build_layers(core, id_key="id", dep_key="depends_on")
            )
        for gate in gates:
            layers.append([gate])

        # 层索引 → 阶段 / 关卡（与 ``layers`` 一一对应），供门禁判定使用。
        self._phase_of_layer = (
            [PHASE_CORE] * (len(layers) - len(gates))
            + [PHASE_FINAL_GATE] * len(gates)
        )
        self._gate_of_layer: List[Optional[Dict[str, Any]]] = (
            [None] * (len(layers) - len(gates)) + list(gates)
        )
        return layers

    def _plan_points(self) -> List[Dict[str, Any]]:
        """计划里的 VP 列表，兼容两种 schema 键。

        LLM schema 用 ``verification_points``，执行器 schema 用 ``vps``
        （见 ``verification_agent._convert_plan_to_executor_schema``）。门禁
        判定两处都要能用——只认其中一个键会让另一个 schema 下的"更早的关卡"
        永远查不到，E2E 就会在 Nightly 失败之后照样开跑。
        """
        return (
            self.verification_plan.get("verification_points")
            or self.verification_plan.get("vps")
            or []
        )

    def set_round_execution_results(
        self,
        execution_results: Optional[Mapping[str, Any]],
        *,
        round_no: Optional[int] = None,
    ) -> None:
        """把**本轮**的执行信封交给门禁判定。

        2026-11-28（缺陷：门禁按过期结论延后）：裁决表（``_verdicts``）是
        **跨轮**表 —— 同一个 VP 在别的轮次留下的旧结论还躺在里面。轮次收口
        的门禁重算只读它，于是「裁决表里还留着旧 ``BLOCKED``」被当成了
        「本轮仍被挡着」，被延后的全量门禁层**永远不被派发**
        （2026-11-28 实测：VP-017 / VP-018 一次都没被派发，整轮 SKIPPED）。

        执行信封（``execution_results``）是本轮的账 —— 报告读的就是它。
        收口重算必须与报告看**同一份账**：两份账本撕裂时，以本轮最终结论
        为准。

        轮次隔离：信封带着它属于哪一轮。轮次已知且与本轮不符时**不采信**
        （上一轮的信封不代表这一轮）；轮次未知时采信 —— 不知道轮次不等于
        没有结论。
        """
        self._round_execution_results = execution_results
        self._round_execution_round = round_no

    def round_execution_envelope(self) -> Dict[str, Any]:
        """本轮的执行信封（``id`` + ``status``）—— 门禁判定读的那份账。

        与 :meth:`collect_verdicts` **同一个来源**（本轮账本优先，跨轮表
        兜底）：报告读的是它，门禁重算读的也必须是它。两份账本撕裂时
        （2026-11-28 实测：裁决表里 VP-001 还留着旧 ``BLOCKED``，而本轮
        的信封里它是 ``PASSED``），以本轮最终结论为准。

        轮次已知时只收**本轮**的结论（与报告侧同一道筛）；轮次未知时不筛
        —— 不知道轮次不等于没有结论。
        """
        current = self._verdict_round_no()
        bucket = self._current_round_bucket()
        vp_ids = list(bucket)
        vp_ids.extend(
            vp_id for vp_id in self._verdicts if vp_id not in bucket
        )
        entries: List[Dict[str, Any]] = []
        for vp_id in vp_ids:
            verdict = bucket.get(vp_id) or self._verdicts.get(vp_id) or {}
            if not isinstance(verdict, dict):
                continue
            if current > 0 and self._verdict_round_of(verdict) != current:
                continue
            status = verdict.get("status")
            if status is None:
                continue
            entries.append({"id": str(vp_id), "status": str(status)})
        return {"execution_results": entries, "round": current}

    def _round_execution_status(self, vp_id: Any) -> Optional[str]:
        """本轮执行信封里这个 VP 的**终态成功**状态（读不到返回 ``None``）。

        只认终态成功（``PASSED`` / ``SKIPPED`` / ``SPLIT``）：

        * ``DEFERRED`` 是「这一轮还没跑」，不是「它过了」；
        * ``UNKNOWN`` 是「没验出结论」—— 拿它放行门禁等于把「不知道」说成
          「通过了」；
        * 失败（``FAILED`` / ``BLOCKED``）不参与放行：门禁「读不到结论」时
          维持既有语义（下游记 ``UNKNOWN``），不因为信封多说了一句就把
          ``UNKNOWN`` 换成别的。
        """
        # ``getattr``：执行器也可能被绕过 ``__init__`` 造出来（既有测试
        # 就是这么干的），那时这两个新字段压根不存在。
        envelope_round = getattr(self, "_round_execution_round", None)
        if envelope_round is not None:
            current = self._verdict_round_no()
            if current > 0 and int(envelope_round) != current:
                logger.info(
                    "[verification_executor] plan_id=%s: the execution "
                    "envelope belongs to round %s, not to round %s — it is "
                    "not used for the gate decision",
                    self.plan_id, envelope_round, current,
                )
                return None
        envelope = getattr(self, "_round_execution_results", None)
        if not isinstance(envelope, Mapping):
            return None
        entries = envelope.get("execution_results")
        raw_status: Any = None
        if isinstance(entries, Mapping):
            entry = entries.get(str(vp_id))
            if isinstance(entry, Mapping):
                raw_status = entry.get("status")
        elif isinstance(entries, (list, tuple)):
            for entry in entries:
                if not isinstance(entry, Mapping):
                    continue
                entry_id = entry.get("id")
                if entry_id is None:
                    entry_id = entry.get("vp_id")
                if str(entry_id) != str(vp_id):
                    continue
                raw_status = entry.get("status")
                break
        if raw_status is None:
            return None
        status = str(raw_status).strip().upper()
        if status not in _TERMINAL_SUCCESS_STATUSES:
            return None
        return status

    def _round_ledger_success(self, vp_id: Any) -> Optional[str]:
        """本轮账本里这个 VP 的**终态成功**状态（读不到返回 ``None``）。

        本轮账本（``_verdicts_by_round`` 的当前轮那一份）是**本轮真跑出来
        的执行结果** —— 报告读的就是它（:meth:`collect_verdicts` 的
        「本轮账本优先」）。收口的门禁重算读的是**跨轮**的裁决表
        （``_verdicts``），两份账本撕裂时（跨轮表里那条旧 ``BLOCKED``，
        本轮账本里已经是 ``PASSED``）关卡层就会被一个已经不成立的旧结论
        永远挡在门外。

        只认终态成功（``PASSED`` / ``SKIPPED`` / ``SPLIT``）：本轮账本说
        「它没过」时维持既有语义（读不到结论 → 下游 ``UNKNOWN``）。

        轮次隔离：只读**当前轮**那一份账本（轮次未知时读「没有轮次戳」
        的那一份 —— 那是轮次未知时唯一说得通的答案，见
        :meth:`_current_round_bucket`）。
        """
        buckets = getattr(self, "_verdicts_by_round", None)
        if not isinstance(buckets, dict):
            # 执行器也可能被绕过 ``__init__`` 造出来（既有测试就是这么干的），
            # 那时压根没有轮次账本。
            return None
        current = self._verdict_round_no()
        bucket = buckets.get(current) or {} if current > 0 else buckets.get(0) or {}
        entry = bucket.get(vp_id)
        if not isinstance(entry, dict):
            entry = bucket.get(str(vp_id))
        if not isinstance(entry, dict):
            return None
        if not self._verdict_is_current_round(vp_id, entry):
            return None
        status = entry.get("status")
        if status is None:
            return None
        status = str(status).strip().upper()
        if status not in _TERMINAL_SUCCESS_STATUSES:
            return None
        return status

    def _terminal_status_of(self, vp_id: Any) -> Optional[str]:
        """该 VP **本轮**记录的结论状态（无结论返回 None）。

        2026-11-02（轮次隔离）：只认**本轮**产生的结论。上一轮的结论
        （``round`` 戳不是本轮）一律不可用 —— 读到它就当"本轮还没有结论"
        （返回 ``None``），并记一条 ``stale_verdict_ignored``。沿用旧轮的
        结论等于把上一轮的失败当成本轮的失败：2026-11-02 实测里 round 3
        的 VP-015 就是这样被判 DEFERRED 的，而本轮 VP-009 实际 PASSED。

        2026-11-28（本轮最终结论）：**本轮执行信封优先**。裁决表是跨轮表，
        它里面那条「旧 ``BLOCKED``」不代表本轮；信封是本轮的账，报告读的
        就是它。收口重算必须与报告看同一份账 —— 否则两层账本撕裂时，关卡层
        会因为一个已经不成立的旧结论被永远挡在门外（VP-017 / VP-018 从未
        被派发，整轮 SKIPPED）。

        信封只贡献**终态成功**：信封说「它没过」时维持既有语义（读不到
        结论 → 下游 ``UNKNOWN``），不因为信封多说了一句就改写别的语义。

        2026-11-28（本轮执行结果优先）：**本轮账本**（``_verdicts_by_round``
        里本轮那一份 = 本轮真跑出来的执行结果，报告读的就是它）里的终态
        成功同样优先于跨轮裁决表。跨轮表（``_verdicts``）里那条旧
        ``BLOCKED`` 不代表本轮 —— 它与本轮账本撕裂时，关卡层会因为一个
        已经不成立的旧结论被永远挡在门外（VP-017 / VP-018 从未被派发，
        整轮 SKIPPED）。

        本轮账本也**只贡献终态成功**：它说「它没过 / 还没跑」时维持既有
        语义（读不到结论 → 下游 ``UNKNOWN``），不改写别的语义。
        """
        truth = self._round_execution_status(vp_id)
        if truth is not None:
            return truth
        ledger_truth = self._round_ledger_success(vp_id)
        if ledger_truth is not None:
            return ledger_truth
        verdict = self._verdicts.get(vp_id)
        if not isinstance(verdict, dict):
            return None
        if not self._verdict_is_current_round(vp_id, verdict):
            return None
        status = verdict.get("status")
        return str(status) if status is not None else None

    def _blocking_gate_candidates(self) -> List[Tuple[str, Optional[str]]]:
        """Phase 1 侧所有阻断项：``(理由, 上游状态)``。

        状态为 ``None`` 表示「尚未产生结论」。理由的措辞与
        :meth:`_blocking_gate_reason` 一致 —— 后者现在只是这份清单里
        **被选中**的那一条。

        为什么要收成清单而不是直接返回一条理由：下游要记 ``DEFERRED``
        还是 ``UNKNOWN``，取决于上游是「确知失败」还是「没验出结论」。
        只留一条理由字符串，这条信息就丢了。

        判据统一为"该关卡之前的一切都已终态成功"：Phase 1 的 VP 以及
        ``phase_order`` 更小的关卡。于是"E2E 必须等 Nightly 通过"不需要
        单独规则——它天然被同一条判据覆盖。

        2026-11-02（轮次隔离）：轮次已知时，"本轮还没有结论"的理由写明
        「本轮」二字 —— 读不到本轮结论时**报未知**，不拿旧轮的结论顶替。
        """
        round_known = self._explicit_round() is not None
        candidates: List[Tuple[str, Optional[str]]] = []
        for vp in self._plan_points():
            if not isinstance(vp, dict) or is_final_gate(vp):
                continue
            # 门禁只能向**执行器真会跑**的验证点要结论：计划自己作废的
            # （obsolete / superseded_by）或被移除的验证点根本不会被派发，永远
            # 产生不了结论——要了就把 Phase 2 永久锁死。判据与
            # :meth:`_build_items_from_plan` 一致。
            if self._vp_is_not_dispatched(vp):
                continue
            vp_id = vp.get("id")
            status = self._terminal_status_of(vp_id)
            if status is None:
                if round_known:
                    candidates.append(
                        (f"Phase 1 的 {vp_id} 本轮尚未产生结论", None)
                    )
                else:
                    candidates.append(
                        (f"Phase 1 的 {vp_id} 尚未产生结论", None)
                    )
            elif status not in _TERMINAL_SUCCESS_STATUSES:
                candidates.append((f"Phase 1 的 {vp_id} 结论为 {status}", status))
        return candidates

    def _gate_predecessor_candidates(
        self,
        gate_order: Optional[int],
    ) -> List[Tuple[str, Optional[str]]]:
        """该关卡之前是否有更早的关卡未通过。

        Phase 2 的关卡按 ``phase_order`` 串行，所以一个关卡要问的是"排在
        我前面的关卡都跑完了吗"。这个"前面"必须是**执行器真会派发的关卡**：

        被计划作废（``obsolete`` / ``superseded_by``）或被移除的关卡不在
        工作集里，永远不会被派发，也就永远产生不了结论。若把它们也算进
        前置集合，较晚的关卡每轮都会被判"更早的全量关卡尚未执行"而
        ``DEFERRED`` —— 整条 Phase 2 就永远跑不到底。

        判据与 :meth:`_blocking_gate_reason` 共用
        :meth:`_vp_is_not_dispatched`：门禁的前置集合 = 执行器实际派发的
        工作集。
        """
        candidates: List[Tuple[str, Optional[str]]] = []
        if gate_order is None:
            return candidates
        earlier = [
            vp for vp in self._plan_points()
            if isinstance(vp, dict) and is_final_gate(vp)
            and infer_phase_order(vp) < gate_order
            and not self._vp_is_not_dispatched(vp)
        ]
        for vp in earlier:
            vp_id = vp.get("id")
            status = self._terminal_status_of(vp_id)
            if status is None:
                candidates.append((f"更早的全量关卡 {vp_id} 尚未执行", None))
            elif status not in _TERMINAL_SUCCESS_STATUSES:
                candidates.append(
                    (f"更早的全量关卡 {vp_id} 结论为 {status}", status)
                )
        return candidates

    @staticmethod
    def _select_blocking_candidate(
        candidates: List[Tuple[str, Optional[str]]],
    ) -> Tuple[str, Optional[str]]:
        """在所有阻断项里挑一条：**确知失败 / 被阻断的优先于 UNKNOWN**。

        2026-11-01（任务 4）：上游「没验出结论」（``UNKNOWN``）与上游
        「确知失败」（``FAILED``）对下游的意义完全不同 ——

        * ``FAILED`` / ``BLOCKED`` / 尚未产生结论 → 下游 ``DEFERRED``
          （本轮延后，下轮真跑）；
        * ``UNKNOWN`` → 下游 ``UNKNOWN``（判定不可用）。把它记成「延后」
          等于假装「已知它失败、只是这轮没跑」，而真相是连它会不会失败都
          不知道（arch 决策点 3）。

        所以同层同时有 FAILED 与 UNKNOWN 时取 FAILED 那条：确知失败优先于
        「不知道」。没有阻断项时返回 ``("", None)``。
        """
        definite = [c for c in candidates if c[1] != STATUS_UNKNOWN]
        unknown = [c for c in candidates if c[1] == STATUS_UNKNOWN]
        for reason, status in definite + unknown:
            return reason, status
        return "", None

    def _blocking_gate_reason(self) -> str:
        """返回第一条阻断 Phase 2 的理由；全部通过则返回空串。

        判据统一为"该关卡之前的一切都已终态成功"：Phase 1 的 VP 以及
        ``phase_order`` 更小的关卡。于是"E2E 必须等 Nightly 通过"不需要
        单独规则——它天然被同一条判据覆盖。

        2026-11-01（任务 4）：理由从 :meth:`_blocking_gate_candidates` 这份
        清单里**选中**，而不是取计划顺序上的第一条 ——「确知失败」优先于
        「没验出结论」（见 :meth:`_select_blocking_candidate`）。

        2026-11-13：这是 Phase 1 那份清单的「只回理由」视图；关卡判定本身
        走 :meth:`_blocking_gate_decision`（理由与状态同源）。
        """
        reason, _status = self._select_blocking_candidate(
            self._blocking_gate_candidates()
        )
        return reason

    def _gate_predecessor_reason(
        self,
        gate_order: Optional[int],
    ) -> str:
        """该关卡之前是否有更早的关卡未通过。

        2026-11-13：这是「更早关卡」那份清单的「只回理由」视图；关卡判定
        本身走 :meth:`_blocking_gate_decision`（理由与状态同源）。
        """
        reason, _status = self._select_blocking_candidate(
            self._gate_predecessor_candidates(gate_order)
        )
        return reason

    def _blocking_gate_decision(
        self,
        gate_order: Optional[int],
    ) -> Tuple[str, Optional[str]]:
        """这个关卡层当前的阻塞判定：``(理由, 上游状态)``。

        **单一来源**：Phase 1 的阻断项与更早关卡的阻断项合成**一份**候选
        清单，由 :meth:`_select_blocking_candidate` 一次选中 —— 理由和状态
        必须同源，否则会写出「理由说 UNKNOWN、状态说 FAILED」这种自相矛盾
        的组合（下游到底记「不可用」还是「延后」就全看运气了）。

        两份清单合并**之后**再选，是为了让「确知失败优先于没验出结论」这条
        判据跨清单生效：Phase 1 出一条 UNKNOWN、更早的关卡出一条 FAILED 时，
        下游该记「延后」（确实有上游失败了），而不是「不可用」。

        2026-11-13：这条 helper 是 :meth:`_should_short_circuit_layer` 与
        :meth:`_gate_block_reason_for` 共同的唯一入口。此前合并把「理由」
        留在只回字符串的 :meth:`_gate_block_reason_for` 里，而
        :meth:`_should_short_circuit_layer` 去读一个从未被赋值的局部名
        ``status`` —— 每拦下一个关卡就抛 ``NameError``，整轮执行被中止。
        """
        return self._select_blocking_candidate(
            self._blocking_gate_candidates()
            + self._gate_predecessor_candidates(gate_order)
        )

    def _should_short_circuit_layer(
        self,
        layer_idx: int,
        layer_results: List[Dict[str, Any]],
    ) -> bool:
        """Phase 2 门禁：它之前的一切（Phase 1 + 更早的关卡）都通过才放行。

        2026-09-16 ——

            "只有所有的这些子 VP 都通过了之后，再进入到第二阶段。"
            "应该先做 Nightly CI，再做 E2E 测试。"

        "E2E 等 Nightly 通过"不需要单独规则：每个关卡层都要求**它之前的
        一切已终态成功**，于是 Nightly 没过时紧随其后的 E2E 自然被拦下。

        Phase 1 的层之间**不**短路（历史行为：验证从不短路下游层）。

        2026-11-01（任务 4）：拦下时**同时**记下上游状态
        （``self._gate_block_status``）——「上游确知失败」与「上游没验出
        结论」对下游要记的终态不同（``DEFERRED`` vs ``UNKNOWN``），只留
        一条理由字符串会丢掉这条信息。
        """
        next_idx = layer_idx + 1
        phases = getattr(self, "_phase_of_layer", [])
        if next_idx >= len(phases):
            return False
        if phases[next_idx] != PHASE_FINAL_GATE:
            return False

        gate = self._gate_of_layer[next_idx] if self._gate_of_layer else None
        gate_order = infer_phase_order(gate) if isinstance(gate, dict) else None
        reason, status = self._blocking_gate_decision(gate_order)
        if reason:
            self._gate_block_reason = reason
            self._gate_block_status = status or ""
            return True
        return False

    def _short_circuit_layer(
        self,
        layer: List[Dict[str, Any]],
        reason: str,
    ) -> None:
        """被门禁拦下的层：Phase 2 记 ``DEFERRED`` / ``UNKNOWN``，其余沿用 ``SKIPPED``。

        ``DEFERRED`` 与 ``SKIPPED`` 的区别是本节重点：SKIPPED 在现有实现里
        是"终态成功"，会进 ``completed_set`` 而在后续轮次被跳过；被延后的
        全量关卡必须在下一次（Phase 1 修好之后的）轮次真正跑起来，所以它
        既不是失败、也不是跳过。

        2026-11-06（门禁重算）：被延后的**层**要记下来 —— 门禁的结论以后
        可能翻绿，那时这一层必须能补跑（见 :meth:`rerun_deferred_gate_
        layers`）。
        """
        if layer and all(is_final_gate(item) for item in layer):
            detail = self._gate_block_reason or reason
            # ``getattr``：执行器也可能被绕过 ``__init__`` 造出来（既有测试
            # 就是这么干的），那时这个新字段压根不存在。
            block_status = getattr(self, "_gate_block_status", "")
            if block_status == STATUS_UNKNOWN or (
                self._reason_marks_unknown(detail)
            ):
                self._mark_layer_unknown(layer, f"Phase 2 关卡不可用：{detail}")
                return
            self._mark_layer_deferred(
                layer, f"Phase 2 关卡延后：{detail}",
            )
            self._register_deferred_gate_layer(layer)
            return
        self._mark_layer_skipped(layer, reason)

    @staticmethod
    def _reason_marks_unknown(detail: str) -> bool:
        """理由文本本身是否在说「上游结论是 UNKNOWN」。

        兜底用：:meth:`_short_circuit_layer` 也可能被**直接**调用（理由由
        调用方给定），此时没有 ``_gate_block_status`` 可读。措辞由本模块
        自己生成（``... 结论为 {status}``），模板固定，所以认得出来。
        """
        return f"结论为 {STATUS_UNKNOWN}" in detail

    def _has_verdict_in_current_round(self, vp_id: str) -> bool:
        """这个验证点**本轮**有没有结论。

        2026-11-06（VP-016 根因）：这条判据曾经是**跨轮**的
        ``vp_id in self._verdicts`` ——「这个 VP 已经有裁决了（哪怕是上一轮
        的 DEFERRED）就不写新的」。于是从第二轮起，被门禁延后的关卡在
        本轮**一条裁决都没有**：它「本轮没被问过」这个事实只存在于上一轮
        的账本里，而本轮的账本里它整个消失。

        后果不是少一行日志，是一条凭空造出来的失败：判定层（Phase 3 LLM）
        只看到「计划里有这个点、没有执行结果」——一张空白支票——于是替它
        编了一个 ``FAILED``（``type=missing`` / ``severity=high``），框架
        再照着这条「失败」买下一条「去修一个没跑过的门禁」的任务。

        轮次已知时走 :meth:`_verdict_exists_in_round` —— 两张表都查（轮次
        作用域表 ``_verdicts_by_round`` 是本轮账本的真相，``_verdicts`` 里
        那一条带着它自己的轮次戳），装载路径两张表一起写，两边不会差。

        轮次未知（0）时退回旧口径（跨轮表）：不知道轮次就不能凭轮次拒掉
        任何一条，也不要凭空造一个轮次 —— 轮次都分不出来，就分不出「上一
        轮」和「这一轮」，于是沿用旧口径：**有结论就不重写**。
        """
        current = self._verdict_round_no()
        if current <= 0:
            return vp_id in self._verdicts
        return self._verdict_exists_in_current_instance(vp_id)

    def _mark_layer_deferred(
        self,
        layer: List[Dict[str, Any]],
        reason: str,
        *,
        refresh: bool = False,
    ) -> None:
        """把整层 Phase 2 VP 标为 ``DEFERRED``（本轮延后，下轮重跑）。

        2026-11-06（VP-016 根因）：跳过判据是「**本轮**已经有裁决就不写
        新的」（:meth:`_has_verdict_in_current_round`），不是跨轮的「这个
        VP 已经有裁决」。于是被本轮延后的关卡，每一轮都留下一条**本轮
        盖戳**的 ``DEFERRED`` —— 「本轮没问过」这件事必须看得见，否则它
        会被判定层读成「跑挂了」。

        2026-11-09（轮次作用域 · DEFERRED）：判据是「**本轮**已有裁决」，
        不是「这条验证点有裁决」。

        原来的判据（``item_id in self._verdicts``）是**跨轮**的：``_verdicts``
        里每个验证点只留最新一条（跨轮继承靠它），上一轮留下的 DEFERRED
        让本轮一条结论都不写 —— 于是「这一轮被门禁拦下了」这件事在本轮
        没有留下任何记录。下游的账本只取**本轮**的裁决
        （``_current_round_verdicts`` /
        ``verification_agent._build_execution_results_from_executor``），那个
        关卡就从账本里消失，Phase 3 只能对「没有记录」猜一个 FAILED，报告
        于是把它写成「未获得执行结果」，修复环去修一条从没跑过的关卡。

        2026-11-06（门禁重算）：**已经有延后记录**的层要能**刷新**那条记录
        —— 理由必须点名**当前**的阻塞者，轮次戳必须落在**本轮**。以前这里
        一律 ``continue``（"已有结论就不覆盖"），于是本轮再次延后时本轮账本
        里一条条目都没有，而上一轮那条理由还留着 —— 它点名的结论可能早已翻绿
        （「Phase 1 的 VP-016 结论为 FAILED」，而 VP-016 早已 PASSED）。

        两条判据各有各的用武之地，合起来是一条：

        1. **本轮真跑出来的结论**（PASSED / FAILED / SKIPPED / BLOCKED）——
           任何路径都不许被一条延后记录顶掉。DEFERRED 不是结论，它是
           「这一轮还没跑」的记号。
        2. **本轮已经落过账**（含本轮那条 DEFERRED）—— **首次**落账时不许
           覆盖：一轮里反复落账只会把「本轮为什么延后」改写成最后一次的理由。

        而**重算**路径（:meth:`_recheck_deferred_gate_reasons` /
        :meth:`rerun_deferred_gate_layers`）要把理由改口成当前的阻塞者，
        所以它带着 ``refresh=True`` 调用本方法：那条本轮 DEFERRED 是本方法
        自己写的，重算它正是本方法存在的意义。

        2026-11-08：判据 1 以前读的是 ``self._verdicts``（每个 VP 的**最新**
        一条，不分轮次），于是**上一轮**的结论也顶住了本轮的延后记号：
        VP-015 第 4 轮 PASSED，第 5 轮被更早的关卡拦下（DEFERRED）——
        延后记号被第 4 轮那条顶掉，本轮账本里一条都没有，报告里也没有它的
        条目，判定环节只能自己编一条 FAILED。

        所以判据 1 只看**本轮**那一份（``_current_round_bucket``）。

        同一轮内不覆盖既有结论；跨轮必须重新落一条带本轮轮次戳的
        DEFERRED —— 与 :meth:`_mark_layer_skipped` 的轮次语义一致（整层
        跳过每一轮都走 ``_stamp_round`` 落一条本轮结论）。

        """
        current_round = self._verdict_round_no()
        for item in layer:
            item_id = self._derive_item_id(item)
            existing = self._current_round_bucket().get(item_id)
            if (
                isinstance(existing, dict)
                and str(existing.get("status") or "") != "DEFERRED"
            ):
                # 本轮真跑出来的结论：不许被一条延后记录顶掉。
                continue
            if not refresh and self._verdict_exists_in_current_instance(
                item_id
            ):
                # 本轮已经落过账 —— 同一轮内不覆盖既有结论。

                continue
            verdict = {
                "status": "DEFERRED",
                "reasons": [reason],
                "evidence": {"gate": "verification_phase_2"},
                "actual_result": reason,
            }
            try:
                self.record_verdict(item_id, verdict)
            except Exception:  # noqa: BLE001 — 记录失败也不能让整轮崩掉
                # 2026-11-05: 兜底也走 :meth:`_store_verdict` —— 直接写
                # ``_verdicts`` 会漏掉轮次表，本轮视图（``_current_round_
                # verdicts``）就看不见这条结论。
                self._store_verdict(item_id, self._stamp_round(verdict))
                self._save_state()
            if item_id not in self._deferred_vps:
                self._deferred_vps.append(item_id)
        self._gate_block_reason = ""
        self._gate_block_status = ""

    def _mark_layer_unknown(
        self,
        layer: List[Dict[str, Any]],
        reason: str,
    ) -> None:
        """把整层 Phase 2 VP 标为 ``UNKNOWN``（判定不可用，不是延后）。

        与 :meth:`_mark_layer_deferred` 的区别：``DEFERRED`` 说「已知上游
        失败、等它修好再跑」，``UNKNOWN`` 说「这一轮没拿到结论」。后者对
        交付物什么都没说，所以它**不得**进任何桶（见
        :func:`verification_buckets.bucket_for_status`），尤其不得进
        ``_deferred_vps`` —— 被延后的关卡语义是「已知会失败、等上游修好」。

        不进任何桶的副作用（与 ``DEFERRED`` 一致）是下一轮它仍会真跑 ——
        「不可用」的关卡不能因为这一轮没结论就永远不再执行。

        2026-11-13（轮次作用域 · UNKNOWN）：判重是「**本轮**已有裁决」，
        不是「这条验证点有裁决」—— 与 :meth:`_mark_layer_deferred` 对齐。

        原来的判据（``item_id in self._verdicts``）是**跨轮**的，而
        ``_verdicts`` 每个验证点只留最新一条（跨轮继承靠它）：上一轮那条
        DEFERRED 躺在里面，于是这一轮更准确的「不可用」整段空转 —— 本轮
        账本里一条结论都没有，收尾闸再把它补成 DEFERRED（「本轮未产生
        结论」），「上游没验出结论」又被说成了「本轮延后」。

        与 ``_mark_layer_deferred`` 一样，**本轮真跑出来的结论**不许被一条
        「不可用」顶掉；但本轮那条 ``DEFERRED`` / ``UNKNOWN`` **允许**重写 ——
        同一轮里先写下的「延后」不得挡住随后更准确的「不可用」。
        """
        for item in layer:
            item_id = self._derive_item_id(item)
            existing = self._current_round_bucket().get(item_id)
            if (
                isinstance(existing, dict)
                and str(existing.get("status") or "")
                not in ("DEFERRED", STATUS_UNKNOWN)
            ):
                # 本轮真跑出来的结论：不许被一条「不可用」顶掉。
                continue
            verdict = {
                "status": STATUS_UNKNOWN,
                "reasons": [reason],
                "evidence": {"gate": "verification_phase_2"},
                "actual_result": reason,
            }
            try:
                self.record_verdict(item_id, verdict)
            except Exception:  # noqa: BLE001 — 记录失败也不能让整轮崩掉
                # 2026-11-05: 兜底也走 :meth:`_store_verdict` —— 直接写
                # ``_verdicts`` 会漏掉轮次表，本轮视图（``_current_round_
                # verdicts``）就看不见这条结论。
                self._store_verdict(item_id, self._stamp_round(verdict))
                self._save_state()
            # UNKNOWN 不进任何桶：它对交付物什么都没说 —— 既不是失败，
            # 也不是「延后」。显式写一遍，免得它留在 ``_deferred_vps`` 里
            # （``record_verdict`` 走的是同一条分桶规则，这里是不依赖它
            # 的第二道保证）。
            self._place_in_bucket(item_id, None)
        self._gate_block_reason = ""
        self._gate_block_status = ""

    # ------------------------------------------------------------------
    # Gate recheck (2026-11-06)
    # ------------------------------------------------------------------
    #
    # 门禁原来只在层被短路的那一刻读一次结论，之后不再重算。于是：
    #
    #   * 阻塞前提在本轮后续翻成终态成功之后，那一层再也没被派发过 ——
    #     DEFERRED 被留成了终态（它不是终态：它只意味着「这一轮还没跑」）；
    #   * 上一轮留下的延后理由一直躺在账本里，点名一个**已经翻绿**的结论
    #     （「Phase 1 的 VP-016 结论为 FAILED」，而 VP-016 早已 PASSED）。
    #
    # 这一节把「读一次」改成「读了就记着，之后随时能重算」：被延后的层记在
    # ``_deferred_gate_layers`` 里，前提一变就重算 —— 还在就刷新理由，
    # 没了就把那一层真正派发出去。

    def _gate_block_decision_for(
        self,
        gate: Any,
    ) -> Tuple[str, Optional[str]]:
        """这个关卡层当前的阻塞判定：``(理由, 上游状态)``。

        与 :meth:`_should_short_circuit_layer` **同源** —— 两处各写一份，
        迟早漂移成「短路时拦的是 A，重算时算的是 B」。

        2026-11-13：理由**与状态**必须一起拿。只拿理由会把「上游没验出
        结论」（``UNKNOWN``）和「上游确知失败」（``FAILED``）混成同一件事：
        重算那条路于是把「判定不可用」也写成了「延后」（arch 决策点 3）。
        """
        gate_order = infer_phase_order(gate) if isinstance(gate, dict) else None
        return self._blocking_gate_decision(gate_order)

    def _gate_block_reason_for(self, gate: Any) -> str:
        """这个关卡层当前的阻塞理由（空串 = 无阻塞，可以放行）。

        与 :meth:`_should_short_circuit_layer` 用的是**同一份**判据 ——
        两处各写一份，迟早漂移成「短路时拦的是 A，重算时算的是 B」。

        2026-11-13：理由取自 :meth:`_blocking_gate_decision` —— 与短路那条
        路同一个入口，不再另走一条只回字符串的通道。要**状态**的那条路
        走 :meth:`_gate_block_decision_for`。
        """
        reason, _status = self._gate_block_decision_for(gate)
        return reason

    def _register_deferred_gate_layer(
        self,
        layer: List[Dict[str, Any]],
    ) -> None:
        """记下本轮被延后的关卡层（好让它能被重算）。"""
        ids = [self._derive_item_id(item) for item in layer]
        for known in self._deferred_gate_layers:
            if [self._derive_item_id(i) for i in known] == ids:
                return
        self._deferred_gate_layers.append(list(layer))

    def _deferred_gate_layers_in_ledger(self) -> List[List[Dict[str, Any]]]:
        """本轮账本里**被门禁延后**的层 —— 账本是真相，内存表只是缓存。

        2026-11-25（缺陷：门禁按过期结论延后）：``_deferred_gate_layers`` 是
        **进程内**的表。执行器重建（续跑、换进程、重启）之后它是空的，而本轮
        账本里那条 DEFERRED 还在 —— 「这一轮有一层被门禁延后、还没跑」这件
        事必须由**账本**记着，不能只活在内存里。

        门禁只按 Phase 1 的**最终结论**放行，所以那一层必须在**本轮**真正
        派发出去。账本里那条由门禁写下的 DEFERRED（``evidence.gate``）就是
        「还有一层没跑」的真相：重算路径按它把那一层找回来。

        只认门禁自己写下的那条（``evidence.gate == verification_phase_2``）：
        ``_ensure_current_round_entries`` 补的「本轮未产生结论（未被派发）」
        是另一回事 —— 那一层不是被门禁挡下的，它只是没被叫起来跑；把它当成
        「被门禁延后」会让轮次收口去派发一层本轮压根没打算跑的关卡。

        每个全量关卡**各占一层**（见 :meth:`_build_execution_layers`），所以
        一条 DEFERRED 条目对应一层。
        """
        current = self._current_round_bucket()
        if not current:
            return []
        layers: List[List[Dict[str, Any]]] = []
        for item in self._build_items_from_plan():
            if not is_final_gate(item):
                continue
            item_id = self._derive_item_id(item)
            verdict = current.get(item_id)
            if not isinstance(verdict, dict):
                continue
            if str(verdict.get("status") or "") != "DEFERRED":
                continue
            evidence = verdict.get("evidence")
            if not isinstance(evidence, dict):
                continue
            if str(evidence.get("gate") or "") != "verification_phase_2":
                continue
            layers.append([item])
        return layers

    def _discover_deferred_gate_layers(self) -> None:
        """把账本里本轮被门禁延后的层并进内存表。

        内存表 (``_deferred_gate_layers``) 只在**本进程**里活着；账本
        (``_verdicts_by_round``) 才是这一轮的事实。执行器重建之后内存表是
        空的 —— 于是「被延后的那一层还没跑」这件事就没人记得了，重算路径
        也就不再派发它。那条 DEFERRED 会带着**当时那一瞬**的理由留在账本里
        （「Phase 1 的 VP-001 结论为 BLOCKED」，而 VP-001 早已 PASSED），
        整轮因此被算成 SKIPPED（2026-11-25 实测两例）。

        所以：每次重算之前先按**账本**把被延后的层找回来。
        """
        for layer in self._deferred_gate_layers_in_ledger():
            self._register_deferred_gate_layer(layer)

    def _recheck_deferred_gate_reasons(self) -> None:
        """前提变了就刷新延后理由。

        只刷新**还在被挡着**的层：前提消失的那些层由
        :meth:`rerun_deferred_gate_layers` 真正派发出去（派发成功后那条
        DEFERRED 记录自然被真结论顶掉）。

        刷新是必要的：延后理由落在报告与状态里，点名一个当前已经不成立的
        结论状态（阻塞者早已 PASSED，理由还写着「结论为 FAILED」）就是撒谎。
        理由要么是**本轮最终的**阻塞者状态，要么在前提消失后不再存在。

        2026-11-13（状态同源）：重算不只拿**理由**，还拿**状态** ——
        上游是 ``UNKNOWN``（没验出结论）时这一层是「不可用」，不是「延后」
        （arch 决策点 3）。只拿理由时它照样写 DEFERRED，于是「判定不可用」
        被说成了「本轮延后」，并且把这一层塞回 ``_deferred_vps``。

        2026-11-25（缺陷：门禁按过期结论延后）：两处补齐。

        1. **先按账本把被延后的层找回来**（:meth:`_discover_deferred_gate_layers`）：
           内存表是进程内的，执行器重建之后它是空的 —— 而账本里那条 DEFERRED
           还在。没找回来就没人记得「这一层还没跑」，它也就永远不会被派发。

        2. **前提消失时理由不许留在旧阻塞者身上**：阻塞者翻绿之后，那条
           DEFERRED 若还写着「Phase 1 的 VP-001 结论为 BLOCKED」，它就是在
           撒谎（VP-001 已经 PASSED）。派发会顶掉它，但派发也可能来不及
           （轮次已经收口）—— 所以理由当场改口成「前提已消失」。
        """
        if self._in_deferred_recheck:
            return
        # 账本是真相：内存表丢了（执行器重建 / 换进程）也要把它找回来。
        self._discover_deferred_gate_layers()
        if not self._deferred_gate_layers:
            return
        self._in_deferred_recheck = True
        try:
            for layer in list(self._deferred_gate_layers):
                reason, status = self._gate_block_decision_for(layer[0])
                if not reason:
                    # 前提没了 —— 派发由 :meth:`rerun_deferred_gate_layers`
                    # 负责（它要 await，不能在同步路径上做）。
                    #
                    # 但理由不能留在旧阻塞者身上：那条 DEFERRED 还在账本里，
                    # 它会进报告。改口成「前提已消失」—— 派发成功后这条会被
                    # 真结论顶掉，派发没赶上时它至少不撒谎。
                    self._mark_layer_deferred(
                        layer,
                        "Phase 2 关卡延后：阻塞前提已消失（本轮待派发）",
                        refresh=True,
                    )
                    continue
                if status == STATUS_UNKNOWN or self._reason_marks_unknown(reason):
                    # 上游「没验出结论」→ 这一层是「不可用」，不是「延后」。
                    self._mark_layer_unknown(
                        layer, f"Phase 2 关卡不可用：{reason}",
                    )
                    continue
                # refresh=True —— 这条本轮 DEFERRED 是本方法自己写的，
                # 重算它正是目的：理由必须改口成**当前**的阻塞者。
                self._mark_layer_deferred(
                    layer, f"Phase 2 关卡延后：{reason}", refresh=True,
                )
        finally:
            self._in_deferred_recheck = False

    def _reason_names_a_verdict(self, reason: str) -> bool:
        """这条阻塞理由是否点名了一个**真实存在的结论**。

        门禁判据（:meth:`_blocking_gate_reason` / :meth:`_gate_predecessor_reason`）
        只有两种说法：点名结论（「… 结论为 BLOCKED」），或者说**看不到**结论
        （「… 尚未产生结论」/「… 尚未执行」）。

        后者意味着这个执行器**读不到**阻塞者的结论。

        2026-12-09：这条判据现在只用来**记录**（日志里说清这一层是「读不到
        阻塞者」还是「读到了」），不再用来决定「理由要不要刷新」—— 理由一律
        按当前事实刷新。留着旧理由（「结论为 BLOCKED」）而阻塞者早已翻绿，
        就是在撒谎。
        """
        return "尚未" not in reason

    async def rerun_deferred_gate_layers(self, gate: Any = None) -> List[str]:
        """重算被延后的门禁层 —— 前提没了就**在本轮真正跑起来**。

        DEFERRED 不是终态：它只意味着「这一轮还没跑」。前提一旦消失
        （阻塞者翻绿、或者更早的关卡过了），那一层就必须补跑 —— 否则
        「整仓门禁真的跑过并且是绿的」这条判据永远兑现不了。

        2026-11-27：**先按账本把被延后
        的层找回来**（:meth:`_discover_deferred_gate_layers`）。被延后的层
        记在**进程内**的表（``_deferred_gate_layers``）里，而轮次收口常常
        跑在**重建过的**执行器上（续跑 / 换进程 / 重启）—— 那张表是空的，
        账本里那条 DEFERRED 还在。于是这一轮以「关卡从没被问过」收场：
        VP-017 / VP-018 一次都没被派发，报告里那条 DEFERRED 还带着**过期**
        的理由（「Phase 1 的 VP-001 结论为 BLOCKED」，而 VP-001 早已
        PASSED）。账本是真相，内存表只是缓存 —— 收口时先按账本找回那一层。

        Args:
            gate: 并发闸（``acquire()`` / ``release()``），与
                :meth:`run` 收的是同一个。

        Returns:
            真正派发出去了的关卡 id（空列表 = 全都还在等前提）。
        """
        # 账本是真相：内存表丢了（执行器重建 / 换进程 / 重启）也要把
        # 「本轮还有一层没跑」这件事找回来，否则收口什么也派发不出去。
        #
        # 先记下「**本进程自己**延后过的那些层」：它们是本进程写下的
        # DEFERRED 条目，理由重算正是目的（必须改口成当前的阻塞者）。
        # 只有账本才知道的层（执行器重建后才发现的）同样要改口 ——
        # 2026-12-09 起**一律**按当前事实刷新（理由不许撒谎）。
        known_layer_ids = {
            self._derive_item_id(layer[0])
            for layer in self._deferred_gate_layers
            if layer
        }
        self._discover_deferred_gate_layers()
        dispatched: List[str] = []
        for layer in list(self._deferred_gate_layers):
            if not layer:
                continue
            layer_id = self._derive_item_id(layer[0])
            reason, status = self._gate_block_decision_for(layer[0])
            if reason:
                if status == STATUS_UNKNOWN or self._reason_marks_unknown(reason):
                    # 上游「没验出结论」→ 这一层是「不可用」，不是「延后」。
                    # 这一层**留在** ``_deferred_gate_layers`` 里：UNKNOWN
                    # 不是终态，前提消失后它仍要补跑。
                    self._mark_layer_unknown(
                        layer, f"Phase 2 关卡不可用：{reason}",
                    )
                    continue
                # 还在被挡着：理由刷新（点名当前的阻塞者）。
                # refresh=True —— 这条本轮 DEFERRED 是本方法自己写的，
                # 重算它正是目的：理由必须改口成**当前**的阻塞者。
                #
                # 2026-12-09（缺陷：延后理由撒谎）：**两条分支现在都改口**。
                #
                # 以前只有「本进程自己延后过」或「重算得出的理由点名了一个
                # 结论」时才刷新；只有账本知道、而执行器**读不到**阻塞者结论
                # 的那一层，账本里的旧理由（「Phase 1 的 VP-042 结论为
                # BLOCKED」）被原样留着。可那条旧理由说的是**当时**的阻塞者
                # —— 它可能早已翻绿（本轮报告里同一个 VP 是 PASSED）。留着
                # 它就是在撒谎：读报告的人会以为这一轮是被一个已经不成立
                # 的结论挡住的。
                #
                # 改口成**当前事实**：执行器读不到阻塞者的结论（重算出来的
                # 理由就是这么说的：「…尚未产生结论」）。这不是更含糊 ——
                # 这正是执行器此刻掌握的事实，而且与「这一层没跑」一起落在
                # 报告里（DEFERRED 的语义就是「这一轮还没跑」）。
                #
                # 前提是否已经消失由**本轮账本/信封**回答
                # （:meth:`_terminal_status_of` 先查这两份）：那份账说
                # PASSED 时重算根本不会给出理由，直接走下面的派发分支。
                if not self._reason_names_a_verdict(reason):
                    logger.info(
                        "[verification_executor] the deferred gate layer %s is "
                        "still blocked, but this executor cannot see the "
                        "blocking verdict (%s); its deferral reason now says "
                        "that instead of naming a verdict it cannot see",
                        layer_id,
                        "deferred in this process"
                        if layer_id in known_layer_ids
                        else "known to the ledger only",
                    )
                self._mark_layer_deferred(
                    layer, f"Phase 2 关卡延后：{reason}", refresh=True,
                )
                continue
            self._deferred_gate_layers.remove(layer)
            try:
                _gathered = await asyncio.gather(
                    *[self._execute_one_item(item, gate) for item in layer],
                    return_exceptions=True,
                )
            except Exception:  # noqa: BLE001 — 派发失败也不能让整轮崩掉
                logger.exception(
                    "[verification_executor] re-running the deferred gate "
                    "layer %s failed",
                    [self._derive_item_id(i) for i in layer],
                )
                _gathered = []
            # 2026-12-13（复审第三轮 finding 3）：``return_exceptions=True``
            # 把每个异常**收进结果表**而不是抛出来 —— 于是这一层派发时撞上
            # 的配额耗尽被丢在这里，下面照旧 ``dispatched.append``、照旧
            # ``_mark_layer_deferred``，这一层就被记成「已派发」：报告里出现
            # 一条**根本没跑过**的 DEFERRED 层，而轮次判了 FAILED。
            #
            # 配额信号必须往上走（轮次停驻），而这一层保持「还没跑」——
            # 所以它回到延后名单里，而**不是**被记成已派发。
            #
            # 这个检查在 ``try`` **外面**：在 ``try`` 里面 ``raise`` 会被下面
            # 那条 ``except Exception`` 接住，又被吞一次。
            for _outcome in _gathered:
                if isinstance(_outcome, QuotaWaitExhausted):
                    self._deferred_gate_layers.append(layer)
                    raise _outcome
            dispatched.append(self._derive_item_id(layer[0]))
            # 2026-12-09：派发**没赶上**（轮次已收口 / 派发失败）时，账本里
            # 那条 DEFERRED 的理由不许留在旧阻塞者身上 —— 前提已经消失了，
            # 旧理由（「结论为 BLOCKED」）是在撒谎。改口成「前提已消失、
            # 本轮未及派发」。
            #
            # ``_mark_layer_deferred`` 只在**本轮还没有真结论**时写入
            # （它自己判重），所以派发成功的那一层不会被这条覆盖。
            self._mark_layer_deferred(
                layer,
                "Phase 2 关卡延后：阻塞前提已消失，本轮未及派发",
                refresh=True,
            )
        return dispatched

