"""Plan inventory: listing, status, summary, usage, task rows.

Extracted from ``server.py`` on 2026-09-25. See ``routes/phases.py`` for the
late-binding rule that governs every module in this package.
"""

from __future__ import annotations

from fastapi import APIRouter

from typing import Dict, List, Mapping, NamedTuple, Optional, Set, Tuple, Any
from fastapi import Body, HTTPException, Request, Response
from fastapi.responses import JSONResponse
from pathlib import Path
from datetime import datetime, timezone
import json
import os
import sqlite3
import threading
import time

# Late binding into the application module: ``server`` owns the shared
# helpers, request models and module globals, and the suite monkeypatches
# them as ``server.<name>``. Reaching them through the module object —
# rather than importing them by value — is what keeps those patches
# effective. ``server`` seeds ``sys.modules['server']`` before importing
# this module (see the wiring at the bottom of server.py).
import server as _server

# ``plan_artifacts`` 是叶子模块（只依赖 pathlib / typing），所以这里可以安全地
# 模块级导入 —— 判定「这条 plan 走哪条分支」只有一个入口，见
# :func:`plan_artifacts.detect`。
from plan_artifacts import (  # noqa: E402
    PLAN_DOC_FILENAME,
    TASKS_FILENAME,
    detect,
)

# The read model for "what may this plan's execution status be shown as".
# It is pure, and it lives in ``plan_status`` — the module that owns "one
# plan, one status" — so this module and ``routes.execution`` cannot
# answer differently about the same plan.
#
# The ASSEMBLY lives there too: ``build_plan_status`` is the one place a
# plan's status is put together, and this module is a caller of it.  The
# names imported below are the ones this module used to own and that
# other modules still reach for — they are re-exported, NOT
# re-implemented, so there is still exactly one implementation of each.
import plan_status  # noqa: E402
from plan_status import (  # noqa: E402
    ARTIFACT_CONFLICT_ERROR,
    CONFLICT_ARTIFACTS,
    LIST_DATA_SOURCE_STATE_DB,
    PlanDataMissing,
    _artifact_status,
    _artifact_status_for_plan,
    _execution_row_from_conn,
    _log_divergences,
    _read_disk_task_ids,
    _read_task_rows,
    _read_tasks_payload,
    _task_counts,
    artifact_conflict_payload,
    derive_phase_from_rows,
    listing_status_bucket,
    normalize_exec_status,
)

# ``phase_vocabulary`` 是纯词汇模块（只依赖 logging / typing，不 import
# ``plan_state``），所以这里可以安全地模块级导入：等待相位的历史别名
# （``ready``）必须在**读路径**上归一化成现行词汇（``queued``），否则列表会
# 把旧词原样透出给前端与调度器 —— 同一个等待状态，两套词汇。
from phase_vocabulary import (  # noqa: E402
    QUEUED,
    log_deprecated_ready,
    normalize_waiting_phase,
)

# The single control point for "is this plan still in play?".
#
# The three vocabularies this module used to own — the phases that end a
# plan (:data:`TERMINAL_PHASES`), the phases that end a plan's *workflow*
# (:data:`WORKFLOW_TERMINAL_PHASES`) and the run verdicts that end it
# anyway (:data:`TERMINAL_EXEC_STATUSES`) — live in ``plan_visibility``,
# next to the rules that use them.  They are bound to that module's
# tables below, under the names this module has always exported, because
# ``plan_lifecycle_service`` and the existing tests reach for them by
# those names.
#
# They are re-exported, NOT re-implemented: a second copy of a
# vocabulary is exactly the drift the control point exists to end, and
# the listing's two terminal gates must answer with the same words.
import plan_visibility  # noqa: E402
from plan_visibility import (  # noqa: E402
    PlanFacts,
    sidebar_visible,
    workflow_phase_is_terminal,
)

# The fleet's one read model.  ``fleet`` is the projection the scheduler's
# snapshot carries and the scheduler state endpoint hands on unchanged, and
# ``live_plans`` is the one function that knows how a plan is counted (a
# plan executing *and* verifying holds **one** slot, so the two sides are
# unioned by plan id rather than added up).  Both are leaf modules — no
# database, no clock, no import of this package — so a module-level import
# is safe, and it is what lets the active endpoint read the *same*
# projection the scheduler state endpoint reads instead of counting the
# working plans a second time.
from plan_scheduler.fleet import ACTIVE_ENTRIES_LABEL  # noqa: E402
from plan_scheduler.live_plans import live_plan_ids  # noqa: E402

# The executor's own answer to "will this row ever run again?".  A leaf
# module, imported here so the summary's orphan accounting and the
# dispatcher's scheduler cannot drift apart (2026-12-12).
from task_status import EXECUTOR_TERMINAL_TASK_STATUSES  # noqa: E402

router = APIRouter()

#: The plan-doc review phase — the verification branch's human review gate
#: (introduced by task 14; the phase name lives in ``plan_state``'s
#: vocabulary, this is only the constant the read paths below need).
_PLAN_DOC_REVIEW_PHASE = "verification_plan_review"

#: The phases the listing buckets **by name** instead of guessing.
#:
#: ``GET /api/plans`` speaks its own ``status`` vocabulary: a phase in this
#: set is reported as a bucket named after the phase; every other phase is
#: bucketed by the artifacts that happen to be on disk.
#:
#: This set is deliberately **not** derived from ``plan_state.PHASE_LABELS``.
#: The label table is a **display** vocabulary — it says how a phase reads on
#: screen — and it now covers every phase in the vocabulary (task 1). Tying
#: the bucket to it would turn every label added to that table into a silent
#: migration of the listing's bucket vocabulary: a plan in ``executing`` with
#: no execution record behind it would start answering ``status="executing"``
#: (the phase the execution store had just *refuted*), and a plan in
#: ``verification_running`` would stop answering the artifact-derived
#: ``queued``.
#:
#: Two phases need a bucket named after the phase, and both are named for
#: what they are:
#:
#: * ``verification_plan_review`` — the artifact heuristic does not know the
#:   plan-doc review gate and would label it ``reviewed`` (a phase that never
#:   happened);
#: * ``queued`` — the single waiting phase; the bucket for "tasks exist,
#:   nobody started them" is spelled the same way the phase is (``ready`` is
#:   only its legacy input alias and must not be emitted).
#:
#: Every other phase keeps the historical guess, so the listing's vocabulary
#: does not move under the reader.
_EXPLICIT_BUCKET_PHASES = frozenset({
    _PLAN_DOC_REVIEW_PHASE,
    QUEUED,
})


# ---------------------------------------------------------------------------
# 产物判定：读路径共用的错误语义与载荷
# ---------------------------------------------------------------------------
#
# 一个 plan 目录里可能同时躺着两类产物：``tasks.json``（开发分支）与
# ``verification-plan.md``（验证分支）。**两者共存不是冲突** —— 按「任务
# 优先」的主分支语义，这条 plan 就是一条开发分支的计划，只不过额外带着一份
# 计划书（附加产物）。
#
# 判定收敛在 :func:`plan_artifacts.detect` 这一个纯函数里（任务 1），错误体
# 收敛在 :func:`artifact_conflict_payload` 这一个函数里（本模块，两个生成
# 入口共用一个字符串）：它跟判定住在一起，拒绝是装配时读到的第一个事实。
# 这里收的是**判定结果的消费者**：单计划状态与计划列表把**主分支**和**两份
# 产物的相对名**交回去；方向不对的生成入口给出 409 ``artifact_conflict``。
#
# 共存是**单向**的，两个方向各归各位：计划书生成**放行**（计划书是任务清单
# 之后的可选附加动作，PRD 决策点 2），任务生成**被拒**（目录里已有计划书时
# 不再写任务清单 —— 不把一条纯验证分支的计划改造成开发分支）。所以任务生成
# 入口的这个 409 描述的是「**反向生成被拒**」，不再是「两类产物互斥」。
#
# 错误码字符串 ``artifact_conflict`` **保留**：它是既有 API 契约的一部分，
# 调用方拿它识别「产物状态不符」这一类回答。
#
# 响应体里只有 plan 的**相对名**（``tasks.json`` / ``verification-plan.md``）：
# 调用方拿它去自己的 plan 目录里找文件，不必知道服务器把 plan 放在哪 ——
# 绝对路径既泄露本机布局，也让响应在别的机器上不可用。

#: 产物状态不符的机器可读错误码（两个生成入口共用一个字符串）。
ARTIFACT_CONFLICT_ERROR = "artifact_conflict"

#: 载荷里交回去的两个产物：**相对名**，不是路径。
CONFLICT_ARTIFACTS: Tuple[str, ...] = (TASKS_FILENAME, PLAN_DOC_FILENAME)


def artifact_conflict_payload(
    plan_id: str,
    artifacts: "ArtifactSet",
) -> Dict[str, Any]:
    """从判定结果拼出 409 响应体（两个生成入口逐字相同）。

    Args:
        plan_id: plan id。
        artifacts: :func:`plan_artifacts.detect` 的判定结果。

    Returns:
        响应体字典。``artifacts`` 是**两个**候选产物的相对名，
        ``existing_artifacts`` 是盘上**实际存在**的那几个，``branch`` 是判定出的
        主分支。三个字段都不含绝对路径。
    """
    existing = _artifact_names(artifacts)
    has_tasks = artifacts.tasks_path is not None
    has_plan_doc = artifacts.plan_doc_path is not None
    if has_tasks and has_plan_doc:
        # 共存：**合法**。构造器拿不到「是哪个入口在问」这条信息 —— 文案一旦
        # 说「这个入口却要生成 X」，对另一个调用者来说那句话就是假的。所以这里
        # 说**规则**，不说「这个入口」。
        #
        # 共存是**单向**的，而且两个方向各归各位：计划书生成**放行**（计划书
        # 是任务清单之后的可选附加动作，PRD 决策点 2），任务生成**被拒**（目录
        # 里已有计划书时不再写任务清单）。文案不许把放行的那一侧也说成被拒 ——
        # 「已有任务清单时不再写计划书」是一句假话。
        detail = (
            "这个 plan 目录里同时存在开发任务清单（tasks.json）与验证计划书"
            "（verification-plan.md）：共存本身是合法的（主分支是开发分支，"
            "任务优先），验证计划书是任务清单之后的可选附加动作（生成计划书"
            "这个方向是放行的）；被拒的方向只有一个 —— 目录里已有计划书时不再"
            "写任务清单（不把一条纯验证分支的计划改造成开发分支）—— 框架不"
            "替你择一，也不删除任何文件 —— 由操作者裁决。"
        )
    elif has_plan_doc:
        # 只有计划书：这个载荷只可能被**任务生成**入口触发（计划书生成入口在
        # 只有计划书时是放行的），所以这里可以说死方向。
        detail = (
            "这个 plan 目录里已经有验证计划书（verification-plan.md），"
            "它属于验证分支；这个入口却要生成开发任务清单 —— 反向生成被拒："
            "框架不替你择一，也不删除任何文件 —— 由操作者裁决。"
        )
    elif has_tasks:
        # 只有任务清单：这个载荷只可能被**计划书生成**入口触发（任务生成入口
        # 在只有任务清单时是放行的），方向同样可以说死。
        detail = (
            "这个 plan 目录里已经有开发任务清单（tasks.json），"
            "它属于开发分支；这个入口却要生成验证计划书 —— 反向生成被拒："
            "框架不替你择一，也不删除任何文件 —— 由操作者裁决。"
        )
    else:
        # 盘上两类产物都没有：两个生成入口都不会走到这里，但载荷构造器不
        # 假设调用方守规矩 —— 说不知道，比说谎好。
        detail = (
            "这个 plan 目录里既没有开发任务清单（tasks.json），也没有验证计划书"
            "（verification-plan.md）—— 产物判定说它不属于任何一条分支："
            "框架不替你择一，也不删除任何文件 —— 由操作者裁决。"
        )
    return {
        "error": ARTIFACT_CONFLICT_ERROR,
        "detail": detail,
        "plan_id": plan_id,
        "artifacts": list(CONFLICT_ARTIFACTS),
        "existing_artifacts": existing,
        "branch": artifacts.branch,
    }



def _artifact_names(artifacts: "ArtifactSet") -> List[str]:
    """判定结果里**实际存在**的产物，相对名。

    两类产物的相对名是这份载荷对外的全部信息：调用方拿它去自己的 plan 目录
    里找文件，不必知道服务器把 plan 放在哪。顺序固定（任务清单在前、计划书
    在后），所以两个读者对同一条 plan 看到的顺序一样。
    """
    return [
        name
        for name, path in (
            (TASKS_FILENAME, artifacts.tasks_path),
            (PLAN_DOC_FILENAME, artifacts.plan_doc_path),
        )
        if path is not None
    ]


def _stable_phase_label(phase: Optional[str]) -> Optional[str]:
    """The stable label of ``phase``; ``None`` when the phase has none.

    The labels live in **one** place — ``plan_state.PHASE_LABELS`` (task
    14) — and every display surface reads them from there, so the same
    phase cannot be labelled two ways in two endpoints.
    """
    from plan_state import PHASE_LABELS

    key = str(phase or "")
    if not key:
        return None
    return PHASE_LABELS.get(key)



def _phase_label(phase: Optional[str]) -> str:
    """The label to display for ``phase``.

    The label is read from **one** place — ``plan_state.phase_label()``,
    the single reading entry of the one table (``plan_state.PHASE_LABELS``,
    task 1) — so the same phase cannot be labelled two ways in two
    endpoints.

    A phase the table does not know gets the Chinese fallback
    「未知阶段」.  The **raw English value is not a label**: this helper
    used to answer the phase name itself when the table missed, which is
    exactly the failure the single source removes — the page showed
    ``verification_running`` and the operator had no idea what it meant.
    The raw value still travels, in the ``phase`` field; the display
    layer (``formatPhase``) is what puts the two side by side
    (「验证中（verification_running）」).
    """
    from plan_state import phase_label

    return phase_label(phase)


def _execution_record(
    conn: sqlite3.Connection, plan_id: str,
) -> Optional[Dict[str, Any]]:
    """The ``plan_execution`` row for *plan_id*, or ``None``.

    ``None`` means "no execution record at all" — the executor never
    touched this plan, or its row was never written.  That is the only
    thing the runtime-phase rule needs to know, and it is the same
    question the listing asks with its bulk snapshot.
    """
    try:
        from state_machine.repositories.execution_repository import (
            ExecutionRepository,
        )
    except Exception:  # pragma: no cover - import guard
        return None
    try:
        return ExecutionRepository(conn).summary(plan_id)
    except Exception:
        return None


# ---------------------------------------------------------------------------
# How a degraded plans listing says so
# ---------------------------------------------------------------------------
#
# The listing filters the terminal phases (``failed``, ``completed``,
# ``stopped``, …) out of the default view, and the phase it filters on
# lives in ``plan_routing.current_phase``.  When the state database
# cannot be opened there is no phase to read: the listing degrades to a
# directory scan and answers with EVERY plan it can see.
#
# That answer is honest about what it knows and silent about what it
# does not, and the silence is the dangerous part.  "200 + a full list"
# is exactly what a reader takes for "the terminal plans were filtered
# out" — so a degraded listing has to announce itself rather than let
# the operator draw that conclusion from the shape of the answer.
#
# The verdict is reported twice, because there are two kinds of reader:
#
#   * on every row (``list_degraded`` / ``list_degraded_reason``), for
#     the consumer that reads the body — and, because a row travels
#     with the data, for the one that stores it;
#   * on the response (``X-PDT-Plans-List-Degraded``), for the consumer
#     that reads the status of the call rather than the payload.
#
# The marker is ABSENT from a listing that could read the phases.  A
# marker that is always on would say nothing, so the absence is half of
# the contract: it is what tells the two listings apart.
LIST_DEGRADED_KEY = "list_degraded"
LIST_DEGRADED_REASON = "state_db_unavailable"
LIST_DEGRADED_HEADER = "X-PDT-Plans-List-Degraded"


# ---------------------------------------------------------------------------
# Where the listing came from
# ---------------------------------------------------------------------------
#
# A listing answers 200 with an array of plans, and an array says
# nothing about WHERE it came from: an empty array from a process
# pointed at another worktree's plans root is the same shape as "this
# instance really has no plans".  A reader has to be able to tell the
# two apart, so every listing carries its provenance — which data
# source produced the rows, and which plans root that source read.
#
# The data source is deliberately coarse.  It answers the one question
# the rows themselves cannot: were the phases read from the state
# database (so the terminal filter was applied), or did the listing
# degrade to a directory scan (so it was not)?
#
# ``LIST_DATA_SOURCE_STATE_DB`` is imported from :mod:`plan_status`
# above — the same store name the phase rule's refusal names, so a
# listing that says ``state_db`` and a refusal that says ``state_db``
# are talking about the same store.
LIST_DATA_SOURCE_DIRECTORY = "directory"

#: The row-level spelling of the two provenance values.
LIST_DATA_SOURCE_KEY = "data_source"
LIST_PLANS_DIR_KEY = "plans_dir"

#: The facts every answer about this instance's data plane carries.
#:
#:   * ``kind`` — where the ROWS came from: ``state_db`` (the phases
#:     were read, so the terminal filter was applied) or ``directory``
#:     (the listing degraded to a scan);
#:   * ``state_db_path`` / ``state_db_inode`` — the database this
#:     instance reads, and the inode of that file.  The inode matters:
#:     a DIFFERENT file at the same path is a different data plane;
#:   * ``boot_id`` / ``pid`` — the process that produced the answer.
#:     The boot id is minted once per process and never changes, so two
#:     answers carrying the same one came from the same process;
#:   * ``row_count`` — how many rows the answer was built from.
#:
#: The reason they are on every row is the shape of the answer they
#: travel with: an empty array cannot say any of this by itself, and
#: an empty array is exactly what an instance serving ANOTHER tree's
#: data plane produces.
LIST_DATA_SOURCE_FIELDS = (
    "kind",
    "state_db_path",
    "state_db_inode",
    "boot_id",
    "pid",
    "row_count",
)

#: The reason a listing refuses to answer: the state database this
#: instance reads does not describe the plans tree it serves.
LIST_DATA_PLANE_MISMATCH_REASON = "state_db_does_not_describe_plans_dir"

#: The detail every such refusal answers with.
LIST_DATA_PLANE_MISMATCH_DETAIL = (
    "plans listing data source does not describe the plans directory"
)

#: The response headers carrying the same two values, for the consumer
#: that reads the status of the call rather than the payload.  The
#: first spelling of each is the canonical one; the rest are aliases,
#: so a consumer does not have to guess which one this route uses.
LIST_DATA_SOURCE_HEADERS = (
    "X-PDT-Plans-Data-Source",
    "X-PDT-Plans-Source",
)
LIST_PLANS_DIR_HEADERS = (
    "X-PDT-Plans-Dir",
    "X-PDT-Plans-Plans-Dir",
    "X-PDT-Plans-Root",
)

#: The phases that end a plan.  ``waiting_for_quota`` is NOT one of
#: them: a plan parked for capacity is alive, and it resumes when the
#: quota window opens.
#:
#: The set itself is not written here any more: it is
#: :data:`plan_visibility.LISTING_TERMINAL_PHASES`, bound to this name
#: below.  What the set MEANS is written out there, next to the rule
#: that uses it.
#:
#: What is worth repeating here is the coupling:
#:
#: * the notification layer keeps its own copy of the terminal phases
#:   and the two must stay equal — see
#:   ``backend/tests/unit/notifications/test_card_new_message_on_terminal.py``.
#:   A card that rotates on one set of phases and a listing that
#:   filters on another would disagree about which plans are over;
#: * a plan that carries a verification row is judged by
#:   :data:`WORKFLOW_TERMINAL_PHASES` alone, and that set does NOT name
#:   ``postprocess_failed`` — the phase is *parked*, not over, and the
#:   plan has to stay findable.  See :func:`_workflow_phase_is_terminal`.
TERMINAL_PHASES = plan_visibility.LISTING_TERMINAL_PHASES

#: The execution verdicts that end a plan even when the routing phase
#: does not say so.  A run that failed or was stopped is over, whatever
#: the workflow phase says — and the workflow phase is exactly what
#: stays behind when a process dies: the crash path persists the
#: verdict on the execution row and the routing row never catches up.
#:
#: (The set itself is :data:`plan_visibility.TERMINAL_EXEC_STATUSES`.)
TERMINAL_EXEC_STATUSES = plan_visibility.TERMINAL_EXEC_STATUSES

#: The phases that end a plan's **workflow** — the plan's own answer,
#: as opposed to the run's answer (:data:`TERMINAL_EXEC_STATUSES`).
#:
#: ``failed`` / ``stopped`` are deliberately NOT in this set: they are
#: the words the *run* uses, and a run that died says nothing about a
#: verification loop that is still going.  A plan that carries a
#: verification row is therefore judged by this set alone — see
#: :func:`_workflow_phase_is_terminal`.
#:
#: (The set itself is :data:`plan_visibility.WORKFLOW_TERMINAL_PHASES`.)
WORKFLOW_TERMINAL_PHASES = plan_visibility.WORKFLOW_TERMINAL_PHASES


#: The prefix of the stop reason an eviction writes on the victim's
#: execution row: ``evicted:<requester>`` — the run was stopped because
#: another plan needed the capacity, and the victim was put back in the
#: queue to wait for its next turn.
#:
#: The reason is what tells the terminal verdict (see
#: :func:`_plan_is_terminal`) that a stopped run does not always mean a
#: dead plan.
#:
#: (The constant itself is ``plan_visibility.EVICTED_STOP_REASON_PREFIX``
#: — the rule that reads it is the control point's now.)
EVICTED_STOP_REASON_PREFIX = plan_visibility.EVICTED_STOP_REASON_PREFIX

#: The execution verdict an eviction writes: the run is over, the
#: executor process is gone, the plan itself is not.
#:
#: (The constant itself is ``plan_visibility.STOPPED_EXEC_STATUS``.)
STOPPED_EXEC_STATUS = plan_visibility.STOPPED_EXEC_STATUS

#: The provenance of the last rendered listing, per view.  The rendered
#: rows carry the same two values, so this is only needed for an EMPTY
#: listing — the one answer with no row to carry the provenance, and
#: the one answer that needs it most: "no plans here" and "another
#: instance's plans root" look alike without it.
_LISTING_PROVENANCE: Dict[bool, Dict[str, Any]] = {}


def _data_source_kind(source: Any) -> str:
    """The ``kind`` of a data-source block: ``state_db`` / ``directory``.

    The block itself carries the facts; the header carries the kind,
    because a header is a flat string and the kind is the one word a
    consumer needs to branch on.
    """
    if isinstance(source, Mapping):
        return str(source.get("kind") or "")
    return str(source or "")


def _data_source_block(
    kind: str,
    db_path: Optional[Path],
    row_count: int,
) -> Dict[str, Any]:
    """The facts about the data plane a listing was produced from.

    ``kind`` says where the ROWS came from; the rest says which
    instance produced them and which database it read.  The two are
    read off the same process — the one serving the request — so the
    two cannot drift apart the way a label and a filename can.
    """
    try:
        identity = _server._instance_identity(db_path)
    except Exception:  # noqa: BLE001 - an identity block must never 500
        identity = {}
    values = {
        "kind": kind,
        "state_db_path": identity.get("state_db_path"),
        "state_db_inode": identity.get("state_db_inode"),
        "boot_id": identity.get("boot_id"),
        "pid": identity.get("pid"),
        "row_count": row_count,
    }
    # The field list is the contract: a block carries exactly these
    # fields, in this order, and a new one is added by naming it there.
    return {field: values.get(field) for field in LIST_DATA_SOURCE_FIELDS}


def _resolved_state_db_path(request: Optional[Request] = None) -> Optional[Path]:
    """The state database this instance reads, or ``None``.

    ``None`` means "could not be resolved" — the live-database guard
    under pytest refuses to name it.  A listing that cannot name its
    database says so rather than naming the wrong one.
    """
    try:
        return _server._state_db_path(request)
    except Exception:  # noqa: BLE001 - a path that cannot be resolved
        return None


def _listing_provenance(data_source: Dict[str, Any]) -> Dict[str, Any]:
    """The provenance of a listing: its data source and its plans root."""
    return {
        LIST_DATA_SOURCE_KEY: data_source,
        LIST_PLANS_DIR_KEY: str(_server.PLANS_DIR),
    }


def _listing_provenance_from_rows(
    plans: List[Dict[str, Any]],
) -> Optional[Dict[str, Any]]:
    """The provenance carried by the rendered rows, or ``None``.

    ``None`` means "the rows carry none" — an empty listing.  The rows
    and the remembered value are written together, so they always
    agree; the remembered value covers the empty case, where there is
    no row left to ask.
    """
    for row in plans:
        if isinstance(row, dict) and row.get(LIST_DATA_SOURCE_KEY):
            return {
                LIST_DATA_SOURCE_KEY: row.get(LIST_DATA_SOURCE_KEY),
                LIST_PLANS_DIR_KEY: str(
                    row.get(LIST_PLANS_DIR_KEY) or _server.PLANS_DIR
                ),
            }
    return None


def _remember_listing_provenance(
    include_terminal: bool,
    provenance: Dict[str, str],
) -> None:
    """Remember a listing's provenance for the empty-listing case."""
    _LISTING_PROVENANCE[bool(include_terminal)] = dict(provenance)


def _persisted_exec_status(exec_row: Any) -> Optional[str]:
    """``plan_execution.exec_status`` of one execution row, or ``None``.

    ``None`` means "there is no verdict to read" — no row, an empty
    status, or a listing that could not read the state database.  It
    never means "the plan failed".
    """
    if not isinstance(exec_row, dict):
        return None
    status = str(exec_row.get("exec_status") or "").strip()
    return status or None


def _workflow_phase_is_terminal(
    current_phase: Any,
    *,
    has_verification: bool = False,
) -> bool:
    """Is the **workflow's** verdict terminal?

    Two vocabularies live here and they must not be mixed:

      * the workflow's own answer — the phase the plan reached:
        ``completed`` / ``verification_passed`` / ``verification_failed``
        (:data:`WORKFLOW_TERMINAL_PHASES`);
      * the run's answer — the last execution's outcome: ``failed`` /
        ``stopped`` (:data:`TERMINAL_EXEC_STATUSES`).

    A plan that carries a ``plan_verification`` row is judged by the
    first one alone.  Its run may well have died — that is exactly
    what the recovery scan writes — but the verification loop it
    started is a separate piece of work, and the panel has to be able
    to show it: a plan in a verification round, a plan whose
    verification can be started, and the result of a verification loop
    that stopped are all things a reader must still be able to see.

    Without a verification row nothing changes: the phase vocabulary is
    the full :data:`TERMINAL_PHASES` set, and the run's verdict hides
    the plan on its own (see :func:`_plan_is_terminal`).

    The rule itself lives in ``plan_visibility`` — this function is the
    listing's door onto it, so the listing's two terminal gates cannot
    answer with different vocabularies.
    """
    return workflow_phase_is_terminal(
        current_phase, has_verification=has_verification,
    )


def _persisted_stop_reason(exec_row: Any) -> Optional[str]:
    """``plan_execution.stop_reason`` of one execution row, or ``None``.

    ``None`` means "there is no reason to read" — no row, or an empty
    reason.  It never means "the run stopped for no reason": the reason
    is what tells the terminal verdict *why* a run ended, and an empty
    reason is no reason at all.
    """
    if not isinstance(exec_row, dict):
        return None
    reason = str(exec_row.get("stop_reason") or "").strip()
    return reason or None


def _plan_is_terminal(
    current_phase: Any,
    exec_status: Any,
    stop_reason: Any = None,
    *,
    has_verification: bool = False,
) -> bool:
    """Is this plan in a terminal state?

    Three verdicts, one rule:

      * the routing phase — the workflow's own answer.  A terminal
        phase ends the plan;
      * the persisted execution verdict — the run's own answer.  A run
        that failed or was stopped is over, whatever the workflow phase
        says;
      * the persisted stop reason — why that run ended.

    The second verdict is what the phase alone cannot give: when a
    process dies, the crash path persists ``failed`` on the execution
    row and the routing row stays wherever the workflow left it.  A
    listing that reads only the routing phase keeps such a plan in the
    list, as if it were still running.

    The third verdict is the one narrow exception to the second.  A
    plan the scheduler **evicted** gave way to another plan that needed
    the capacity: the run is over (``stopped``) and the plan was put
    **back in the queue** to wait for its next turn.  Its two verdicts
    contradict each other — the phase says ``queued``, the execution
    row says ``stopped`` — and a reader of only those two hides a plan
    that is still going to run.  The stop reason says which of the two
    meanings it is: ``evicted:<requester>`` means "the plan is waiting
    for its turn", not "the plan is over".

    The exception is deliberately narrow.  It needs the phase to be
    ``queued`` (a plan whose phase is ``stopped`` — the requeue that
    failed — is over whatever the reason says), it needs the run to have
    been stopped rather than failed (the crash path writes ``failed``,
    and a crashed run leaves no plan to wait), and it needs the reason
    to say ``evicted:`` (a run the operator stopped is over).  A
    two-argument call — every caller that predates the reason — keeps
    the old rule exactly.

    ``waiting_for_quota`` is not terminal: a plan parked for capacity
    is alive and resumes when the window opens, so it never enters
    :data:`TERMINAL_PHASES`.

    ``has_verification`` says the plan carries a ``plan_verification``
    row — it is in, or has been in, a verification loop.  Then the
    workflow's verdict alone decides: the run's verdict is about a
    *process*, and a dead process says nothing about a verification
    loop that is still going.  See :func:`_workflow_phase_is_terminal`.

    The rule itself lives in ``plan_visibility`` — this function is the
    listing's door onto it, so the listing, the scheduler's card read
    model and the detail page cannot answer differently about one plan.
    The facts are handed over as they are; the control point
    normalises them (a missing verdict is no verdict, and a phase that
    is not a string is not a phase).
    """
    facts = PlanFacts(
        phase=current_phase,
        has_verification=bool(has_verification),
        exec_status=exec_status,
        stop_reason=stop_reason,
    )
    return not sidebar_visible(facts)


def _mark_listing_provenance(
    response: Response,
    plans: List[Dict[str, Any]],
    include_terminal: bool,
) -> None:
    """Say, on the response, which tree this listing came from.

    The provenance is read off the rows when there are any.  An empty
    listing has no row to carry it, so the remembered provenance of the
    last rendering is used instead — and only when it was rendered from
    the root in effect now, because a provenance of another root would
    be worse than no provenance at all.
    """
    provenance = _listing_provenance_from_rows(plans)
    if provenance is None:
        remembered = _LISTING_PROVENANCE.get(bool(include_terminal))
        if remembered is not None and (
            remembered.get(LIST_PLANS_DIR_KEY) == str(_server.PLANS_DIR)
        ):
            provenance = remembered
    if provenance is None:
        return
    for header in LIST_DATA_SOURCE_HEADERS:
        response.headers[header] = _data_source_kind(
            provenance[LIST_DATA_SOURCE_KEY]
        )
    for header in LIST_PLANS_DIR_HEADERS:
        response.headers[header] = provenance[LIST_PLANS_DIR_KEY]


def _mark_listing_degraded(
    response: Response,
    plans: List[Dict[str, Any]],
) -> None:
    """Put the degradation verdict on the response, if the listing degraded.

    The verdict is read off the rows rather than recomputed: the rows
    are the ones the degraded path marked, and they are cached together
    with the rest of the payload, so a cache HIT reports the same
    degradation the cache MISS did.  A listing that could read the
    phases carries no marker, and therefore no header — that is the
    negative half of the contract.
    """
    if any(
        isinstance(row, dict) and row.get(LIST_DEGRADED_KEY)
        for row in plans
    ):
        response.headers[LIST_DEGRADED_HEADER] = LIST_DEGRADED_REASON


#: The prefix that marks a directory under the plans root as the
#: framework's own runtime state rather than a plan.
#:
#: Plan ids are ``<YYYYMMDD>-<slug>`` (``framework.ids.derive_plan_id``)
#: and ``slugify_plan_id`` strips leading and trailing ``-`` and ``.``, so
#: no plan directory can start with a dot.  The reaper's runtime
#: directory (``orphan_reaper.REAPER_DIRNAME``) does, and it is hidden on
#: purpose.
_INTERNAL_DIR_PREFIX = "."

#: The files that make a directory under the plans root a PLAN.
#:
#: A directory that carries none of them is not a plan — it is somebody
#: else's bookkeeping that happens to live under the plans root.  The
#: verification round writes its own root-cause archives there
#: (``<plan-dir>/reports/``), a reaped run leaves its directory behind,
#: and a scratch directory can be created by anything.  None of them is
#: a plan, and none of them says anything about the state database.
#:
#: The names are the ones the framework already uses for a plan's own
#: artifacts — the import, the PRD and its review, and the two branch
#: markers :func:`plan_artifacts.detect` reads (``tasks.json`` for the
#: dev branch, ``verification-plan.md`` for the verification branch).
#:
#: Two kinds of file are deliberately NOT here.  The legacy state
#: sidecars (``plan_state.json`` and ``execution.json``) are pinned as
#: "do not read" by the VP-006 static gate — production code may not
#: name them — and a plan directory that carries one of them carries a
#: task list beside it anyway.  And the OUTPUTS of a verification run
#: (``verification_plan.json``, ``verification_report.json``,
#: ``preflight_report.json``) are the run's own bookkeeping: a round
#: writes them into whatever directory it was pointed at, so they
#: cannot be what says "this directory is a plan".
PLAN_ARTIFACT_FILENAMES = (
    TASKS_FILENAME,
    PLAN_DOC_FILENAME,
    "interview.json",
    "prd.json",
    "prd.md",
    "review.json",
)


# ---------------------------------------------------------------------------
# When the data plane does not describe the tree
# ---------------------------------------------------------------------------
#
# A plans tree and a state database are two halves of one instance's
# world: the tree says which plans exist on disk, the database says what
# phase they are in.  When the tree holds plans and the database knows
# NONE of them, the two halves belong to DIFFERENT instances — the
# database is another worktree's, or another instance's.
#
# The listing built from that database is empty, and an empty array is
# exactly what "this instance has no plans" looks like on the wire.
# That is the shape the 2026-10-26 round kept meeting: the same URL
# answered ``[]`` twice and three plans once, and nothing but the
# instance behind the port had changed.
#
# So the listing REFUSES in that case instead of answering.  A refusal
# is honest ("I cannot answer this, and here is the data plane I could
# not read"); an empty array is a coincidence of shape that a reader
# takes for a fact about the plans.


class PlansDataPlaneMismatch(Exception):
    """The state database does not describe the plans tree this instance serves.

    Raised by the listing when the tree holds plans and the database
    knows none of them.  It carries the data plane that could not
    answer, so the refusal can name it.
    """

    def __init__(
        self,
        data_source: Dict[str, Any],
        directory_plan_ids: List[str],
    ) -> None:
        super().__init__(LIST_DATA_PLANE_MISMATCH_DETAIL)
        self.data_source = data_source
        self.directory_plan_ids = list(directory_plan_ids)


def _carries_plan_artifact(plan_dir: Path) -> bool:
    """Does this directory hold an artifact that only a plan holds?

    The answer decides whether the directory counts as tree evidence for
    the mismatch check.  A directory whose artifacts cannot be listed
    (an unreadable directory) contributes nothing: an unreadable
    directory is not evidence of a mismatch, and treating it as one
    would turn a permissions problem into a refusal.
    """
    for filename in PLAN_ARTIFACT_FILENAMES:
        try:
            if (plan_dir / filename).exists():
                return True
        except OSError:  # pragma: no cover - unreadable directory
            continue
    return False


def _tree_dir_names(plans_dir: Path) -> List[str]:
    """The names of EVERY directory under the plans root.

    A directory whose name starts with a DOT is the framework's own
    runtime state, not plan content.  A generated plan id is
    ``<YYYYMMDD>-<slug>`` (``framework.ids.derive_plan_id``): the date
    stamp leads, and ``slugify_plan_id`` strips leading and trailing
    ``-`` and ``.`` from the slug, so a GENERATED plan directory never
    begins with a dot.  The dot-prefixed names under the plans root are
    the framework's own runtime state — the reaper's directory
    (``orphan_reaper.REAPER_DIRNAME``, holding ``reaper.lock`` and
    ``daemon.log``) is the one that lives there — and they are hidden on
    purpose.

    Counting one of them as a plan made the mismatch check below refuse
    an instance that simply had no plans: the tree "held a plan" the
    database knew nothing about, so the answer was a 503 where the truth
    was an empty list.  The rejection contract itself is untouched — it
    still refuses a database that knows none of the REAL plans in the
    tree.

    A directory that cannot be read contributes nothing: an unreadable
    tree is not evidence of a mismatch, and treating it as one would
    turn a permissions problem into a refusal.
    """
    try:
        entries = [
            entry
            for entry in plans_dir.iterdir()
            if entry.is_dir() and not entry.name.startswith(_INTERNAL_DIR_PREFIX)
        ]
    except OSError:
        return []
    return sorted(entry.name for entry in entries)


def _every_dir_names(plans_dir: Path) -> List[str]:
    """The names of EVERY directory under the plans root, hidden ones too.

    ``_tree_dir_names`` answers a different question: it hides the
    framework's own runtime directories (the reaper's, the instance
    lock's) because they are not plan content.  This scan asks the
    blunter question the mismatch guard needs: does the tree hold
    ANYTHING at all?

    A tree that holds no directory holds no plan, no bookkeeping, no
    leftover — nothing for the state database to fail to describe, so
    an empty answer about it is a fact about THIS instance rather than
    a coincidence of shape.  The hidden directories count here: a tree
    that holds the reaper's directory holds something, and the database
    either describes it or it does not.

    A directory that cannot be read contributes nothing: an unreadable
    tree is not evidence of a mismatch.
    """
    try:
        entries = [entry for entry in plans_dir.iterdir() if entry.is_dir()]
    except OSError:
        return []
    return sorted(entry.name for entry in entries)


def _plan_dir_names(plans_dir: Path) -> List[str]:
    """The names of the PLAN directories under the plans root.

    "There is a directory here" is not "there is a plan here": the
    verification round writes its root-cause archives under the plans
    root (``<plan-dir>/reports/``), a reaped run leaves its directory
    behind, and a scratch directory can be created by anything.  Such a
    directory says nothing about the state database, so counting it as
    tree evidence refused instances that really had no plans.  A
    directory is tree evidence only when it carries a plan artifact —
    the same rule the rest of the framework uses to tell a plan from a
    non-plan.

    What the rule costs: a plan whose artifacts have not been written
    yet cannot PROVE that the tree holds a plan.  It can still prove
    that the database describes this tree — the refusal asks that
    question separately, against the tree's own directories (see
    :func:`_refuse_when_data_source_does_not_describe_the_tree`) — and
    such a plan is still LISTED, because the listing is built from the
    database's rows and not from this scan.
    """
    return [
        name
        for name in _tree_dir_names(plans_dir)
        if _carries_plan_artifact(plans_dir / name)
    ]


def _directory_plan_rows() -> List[Dict[str, Any]]:
    """The rows a directory scan produces: one per plan directory.

    The shape is the routing row's shape, so the rendering below reads
    the same fields whichever data plane produced the row.  The phase
    fields are ``None``: a scan reads no phase, so a row built from it
    can only carry what the tree itself says.

    Only REAL plans are counted.  The framework's own dot-prefixed
    runtime directories (the reaper's, see :func:`_plan_dir_names`) are
    not plans and must not turn into rows — the listing would then
    offer the operator a "plan" that is the framework's bookkeeping.
    """
    return [
        {
            "plan_id": name,
            "current_phase": None,
            "substage": None,
            "version": None,
            "updated_at": None,
            "archived": False,
        }
        for name in _plan_dir_names(_server.PLANS_DIR)
    ]


def _plan_ids_known_to_db(conn: Any) -> Set[str]:
    """The plan ids the state database holds a row for.

    EVERY ``plan_*`` table counts, not just ``plan_routing``: a plan
    can be in the tree with nothing but a verification row (its
    workflow phase was never routed), and that is a real state — the
    database describes that tree.  Only a database that knows NONE of
    the plans in the tree belongs to somebody else.

    The tables are discovered from the database itself, so a table
    added later is counted without this function knowing its name.
    """
    known: Set[str] = set()
    try:
        tables = [
            str(row[0])
            for row in conn.execute(
                "SELECT name FROM sqlite_master "
                "WHERE type = 'table' AND name LIKE 'plan%'"
            )
        ]
    except Exception:  # noqa: BLE001 - an unreadable schema is not a mismatch
        return known
    for table in tables:
        quoted = table.replace('"', '""')
        try:
            columns = {
                str(row[1]) for row in conn.execute(f'PRAGMA table_info("{quoted}")')
            }
            if "plan_id" not in columns:
                continue
            for row in conn.execute(
                f'SELECT DISTINCT plan_id FROM "{quoted}"'
            ):
                if row and row[0]:
                    known.add(str(row[0]))
        except Exception:  # noqa: BLE001 - one unreadable table is not a mismatch
            continue
    return known


def _refuse_when_data_source_does_not_describe_the_tree(
    state_db_plan_ids: Set[str],
    known_plan_ids: Set[str],
    data_source: Dict[str, Any],
) -> None:
    """Refuse to answer when the data plane does not describe the tree.

    The question is asked of the DATABASE first: does it hold a plan
    row of its own at all?  Only then does the tree come into it — and
    then as an INTERSECTION, not a count: as long as the database knows
    ONE of the plans in the tree, the two halves belong together and
    the listing answers normally.  Only when it knows NONE of them does
    the answer become a lie — and "knows NONE of them" has TWO meanings,
    only ONE of which is a mismatch:

    * the database holds plan rows and NONE of them is in this tree —
      somebody else's database.  Refuse: the empty answer built from
      it reads as "this instance has no plans", which is a fact about
      the wrong instance.
    * the database holds NO plan row at all — a fresh instance's
      database, meeting a plans root that still carries an old
      directory.  Such a database describes NOBODY's plans, so there is
      no other instance's state to be confused with: whatever the
      listing answers is a fact about THIS instance.  Refusing here
      would turn a fresh instance's sidebar into a 503.

    The tree answers the OTHER half of the question, and it answers it
    with EVERY directory it holds, not only the ones that carry a plan
    artifact.  A plan whose artifacts have not been written yet carries
    no artifact, so it cannot PROVE that the tree holds a plan — but the
    database knows it and its directory is in this tree, so the two
    halves belong together and the listing answers.  A directory that
    carries no plan artifact is somebody else's bookkeeping that
    happens to live under the plans root (the verification round's
    ``reports/`` archive, a reaped run's leftover); it says nothing
    about the state database, so the refusal counts the plan
    directories only.

    The archived plans count as known: they are read out of the tree
    itself, so a tree of archived plans is a tree this instance can
    describe.

    The two states are told apart by the DATABASE, and an EMPTY TREE
    answers on its own: a tree that holds no directory at all is not a
    mismatch whatever the database holds (a fresh instance with an
    empty tree has no plans, and saying "somebody else's database" about
    it would be a lie), and a tree that holds directories the database
    cannot describe is only a mismatch when the database holds rows of
    its OWN — those rows are somebody else's state, and an answer built
    from them lists plans that are not this instance's.
    """
    if not state_db_plan_ids:
        # The database holds no plan row of its own — it is nobody's
        # state, so there is nothing to mismatch.  Answer.
        return
    if not _every_dir_names(_server.PLANS_DIR):
        # The tree holds no directory at all: no plan, no bookkeeping,
        # no leftover.  There is nothing for the database to fail to
        # describe, so the empty answer is a fact about THIS instance
        # and not a coincidence of shape.
        #
        # 2026-11-20 (merging base): this is where the two sides of the
        # guard meet.  Base asked the TREE the question ("does it hold a
        # plan?") and answered when it did not; this branch asks the
        # DATABASE the question ("does it hold a plan row of its own?")
        # and answers when it does not.  Both answers are kept: a tree
        # that holds NOTHING is answered whatever the database holds,
        # and a database that holds nothing is answered whatever the
        # tree holds.
        #
        # The tree half is keyed on "holds a directory", not on "holds a
        # plan": a tree that holds only bookkeeping (the reaper's own
        # directory) still holds something the database cannot
        # describe, and this branch's contract refuses a foreign
        # database there (see
        # ``backend/tests/api/test_plans_listing_data_plane.py``).  Base
        # read the same tree as an instance with no plans and answered;
        # the two contracts disagree on that one shape, and the branch's
        # own test pins the refusal.
        return
    directory_plan_ids = _plan_dir_names(_server.PLANS_DIR)
    if set(_tree_dir_names(_server.PLANS_DIR)) & known_plan_ids:
        return
    raise PlansDataPlaneMismatch(data_source, directory_plan_ids)


def _plans_data_plane_mismatch_response(
    mismatch: PlansDataPlaneMismatch,
) -> JSONResponse:
    """The refusal: ``503``, with the data plane that could not answer.

    The body carries the same facts the successful answer carries — the
    database by path and by inode, the process that answered, how many
    rows it found — so a reader can see WHICH database was asked and go
    and look at it.
    """
    return JSONResponse(
        status_code=503,
        content={
            "detail": LIST_DATA_PLANE_MISMATCH_DETAIL,
            LIST_DATA_SOURCE_KEY: mismatch.data_source,
            LIST_PLANS_DIR_KEY: str(_server.PLANS_DIR),
            "reason": LIST_DATA_PLANE_MISMATCH_REASON,
            "directory_plan_count": len(mismatch.directory_plan_ids),
        },
    )


# ---------------------------------------------------------------------------
# Where the verification fields come from
# ---------------------------------------------------------------------------
#
# ONE source: the ``plan_verification`` row.  ``plan_routing.verification``
# used to be a second one — a mirror column the state machine advanced at
# every round boundary — and :func:`plan_status.build_plan_status`
# reconciled the two: a TERMINAL mirror verdict overrode a stale
# ``plan_verification`` value, and said so in a rate-limited warning.
#
# That overlay is gone, because the mirror no longer carries a verdict:
# the round-close writes go to ``plan_verification`` (the authoritative
# table), and the column's one remaining writer —
# ``RoutingRepository.write_verification_baseline`` — freezes the reviewed
# baseline, and the hash of the document it was frozen from, into it.  A
# column whose only content is a frozen baseline cannot answer "what is
# this plan's verdict", so there is nothing in it for the read path to
# reconcile against, and letting it override the authoritative row
# published exactly that — the card header said "failed" above a body
# reading "正在跑 [repair-r1-01]".  The overlay was also a read-side patch
# for a write-side miss, which its own comment said did not belong there:
# "the fix belongs in the round-close write, not in the read path".
#
# The column itself was NOT deleted, and this note must not say it was:
# the baseline lives there and nowhere else.  "Nobody writes it any more"
# would be the wrong reason to stop reading it — the right reason is
# that what it holds is not verification state.
#
# The reconciliation's rate-limit table went with it: it existed only to
# throttle the warning that overlay produced.  That is why this module
# carries no ``_RECONCILE_*`` table and no ``_warn_stale_verification``:
# there is nothing left for them to throttle.


# ---------------------------------------------------------------------------
# Where the phase comes from
# ---------------------------------------------------------------------------
#
# A plan's phase is a fact about THAT plan, and it is written down in
# that plan's own durable rows: the routing row's ``current_phase`` and
# the execution row's own verdict.  Everything else — this process's
# memory, the plans tree this instance happens to be pointed at, a value
# the implementation happened to be holding — is CONTEXT, and context
# changes while the plan does not.
#
# So the rule is a function of the rows, and the rows are its only
# inputs.  And a plan whose rows cannot be read is ANSWERED — "I cannot
# say", with the data source named — rather than handed a default
# phase: a default is a claim nobody made, and the one default that
# must never exist is the parked one, because it is global.
#
# The rule itself lives in :mod:`plan_status` next to the assembly that
# uses it — ``derive_phase_from_rows`` — and the name it has always had
# here is an alias for it, so every existing caller of ``derive_phase``
# keeps calling the same function.


#: The phase rule, under the name this module has always exported it
#: under.  It is the SAME function the assembly calls: the priority
#: between the three things a reader can know (the routing row, the
#: durable execution row, the plan's own ``tasks.json``) is fixed in
#: one place, so two readers cannot answer differently about one plan.
derive_phase = derive_phase_from_rows


def _saw_post_processing(route: Optional[Dict[str, Any]]) -> bool:
    """Has this plan been through the optional finishing stage (收尾)?

    2026-11-30: the answer comes from the routing row's phase ledger
    (``completed_phases``) — every phase the plan has LEFT is in it, so
    a plan the finishing stage ran for carries ``post_processing`` (or
    ``postprocess_failed``) in that list, durably, long after the stage
    closed the plan.

    The card needs this to say 「✅ 收尾成功」 about a plan the finishing
    stage closed, and to keep 「✅ 验证通过」 for what it is: the state
    BEFORE the finishing stage.

    Every way the answer can be unavailable answers ``False`` — a row
    that is not there, a column that is missing, a column that is not
    a JSON list.  The answer is "no evidence of a finishing stage", and
    it never raises: the snapshot must not fail over a card's title.

    Args:
        route: the ``plan_routing`` row (or ``None``).

    Returns:
        ``True`` when the ledger says the finishing stage ran.
    """
    raw = (route or {}).get("completed_phases")
    if isinstance(raw, (bytes, bytearray)):
        raw = raw.decode("utf-8", "replace")
    if isinstance(raw, str):
        try:
            raw = json.loads(raw)
        except (TypeError, ValueError):
            return False
    if not isinstance(raw, (list, tuple)):
        return False
    return any(
        str(phase) in ("post_processing", "postprocess_failed")
        for phase in raw
    )


def _build_plan_status(plan_id: str) -> Any:
    """Assemble the one plan-status snapshot every reader renders from.

    One read, one answer — and this module is a CALLER of the assembly,
    not a second copy of it.  The assembly lives in
    :func:`plan_status.build_plan_status`, next to the object it builds
    and the rules it applies, because it is the answer every reader
    renders from: the card header, the operator API, the CLI and every
    other state outlet.  A reader that assembles its own answer is a
    second answer, and two answers about one plan is the defect
    :mod:`plan_status` exists to remove.

    One read, one answer. The stores that used to answer separately —
    ``plan_routing.current_phase``, ``plan_verification``,
    ``plan_tasks``, and the two in-memory liveness records — are read
    here, together. See :mod:`plan_status` for why that matters.

    The four verification fields have exactly ONE source: the
    ``plan_verification`` row.  The mirror column the state machine
    used to advance at every round boundary is not read here at all.
    Its only remaining writer,
    ``RoutingRepository.write_verification_baseline``, freezes the
    reviewed baseline into it — and on rows that predate that change
    the column still holds the old verdict beside the baseline, since
    the baseline writer keeps every other key verbatim.  A column that
    can hold both is not a source to reconcile against; it is a record
    of what was frozen.

    The call goes through the module attribute on purpose: that is what
    makes ``plan_status.build_plan_status`` patchable, so a test that
    wants to see what a reader would do with the snapshot can stand in
    for the snapshot itself.

    2026-11-09: 快照**不再**因为「目录里两类产物同时存在」而拒绝。共存不是
    冲突 —— 按「任务优先」的主分支语义，这条 plan 就是一条开发分支的计划，
    只不过额外带着一份计划书。给出一个阶段不是替人择一，判定里已经有答案了。

    2026-12-01: 装配点本身仍然拒绝（它不替人裁决 —— 见
    :func:`plan_status.build_plan_status`），而**这条路线**带着裁决规则：
    共存按「任务优先」解决。所以这里接住装配点的那一次拒绝，按同一条规则
    再问一次 —— 拒绝留给没有规则的读者，路线给出它自己的答案。

    2026-12-01（续）：那条规则现在住在
    :func:`plan_status.build_plan_status_for_reader` 里 —— 一处规则、一扇门，
    于是没有任何两个出口能对同一条 plan 给出两个答案。这条路线也是从那扇门
    进来的。

    Raises:
        PlanDataMissing: the plan's rows are not there, and the phase
            rule refuses to invent one.  The route turns the refusal
            into a 503 that names the store that could not answer.
    """
    return plan_status.build_plan_status_for_reader(plan_id)


# ---------------------------------------------------------------------------
# Is the plans tree searchable at all?
# ---------------------------------------------------------------------------
#
# "Plan not found" is a true answer about a plan that is not there — and
# a false answer about a plan that IS there, in a tree this process is
# not looking at.  The two were told apart by nothing at all, because
# the route looked only for the plan directory and never asked whether
# the tree around it could be searched.
#
# The shape it exists for: an instance pointed at an **empty** plans
# root answers "Plan not found" for *every* plan id, and a caller that
# reads that as "this plan does not exist" never learns that the
# instance is looking in the wrong place (or that the tree it was told
# to look in is not there at all).
#
# So the tree is checked before the plan is.  A tree that cannot be
# searched is answered **503** — the plan may well exist; this instance
# cannot see it — and the directory that was searched is echoed in the
# body, so "this instance is looking in the wrong place" and "this plan
# does not exist" are told apart by the paths they carry rather than by
# a status code the caller has to interpret.

#: The detail a route answers with when the plans tree cannot be
#: searched.  Spelled the same way in every answer that carries it.
PLANS_DIR_UNAVAILABLE_DETAIL = "plans dir unavailable"

#: How many plan ids a diagnostic answer carries.  The list exists so a
#: reader can compare the instance that answered with the plan it asked
#: about; twenty is enough for that comparison and short enough to keep
#: the body small.
AVAILABLE_PLAN_IDS_LIMIT = 20

#: The state of the serving instance's state plane.
#:
#:   * ``"absent"`` — there is no state database file at all.  Nothing
#:     was ever routed through this instance, so there is no state to
#:     be empty about: the tree it serves is what it answers from.
#:   * ``"unreadable"`` — there is one and it could not be read.
#:   * ``"empty"`` — there is one and it holds no plan rows.  A state
#:     that knows none of the plans in the tree is somebody else's
#:     state — the same mismatch the plans listing refuses to answer
#:     through (see
#:     :func:`_refuse_when_data_source_does_not_describe_the_tree`).
#:   * ``"readable"`` — there is one and it holds plan rows.
STATE_PLANE_ABSENT = "absent"
STATE_PLANE_UNREADABLE = "unreadable"
STATE_PLANE_EMPTY = "empty"
STATE_PLANE_READABLE = "readable"

#: The detail a route answers with when the serving instance's state
#: plane holds no plan of its own.  Spelled the same way in every
#: answer that carries it.
PLAN_STATE_EMPTY_DETAIL = "plan state empty"

#: The detail a route answers with when the serving instance's state
#: plane could not be read at all.
PLAN_STATE_UNREADABLE_DETAIL = "plan state unavailable"


def _scan_plans_tree(plans_dir: Path) -> Tuple[Optional[str], Tuple[str, ...]]:
    """Look in the plans tree — (why it cannot be searched, the plans in it).

    The ways a search is impossible, and none of them may be answered
    "the plan is not there":

    * **missing** — the tree this process was pointed at is not there;
    * **not a directory** — something that is not a tree is there;
    * **unreadable** — the tree cannot be listed (permissions);
    * **empty** — the tree lists, but there is nothing in it.

    The empty case is the one that cannot be told apart from "the plan
    does not exist" by looking at the plan alone: an instance whose data
    plane is empty says "not found" about every id.

    A stray *file* in the tree (``.DS_Store`` and friends) is not a plan
    and must not make an empty data plane look populated — so the tree
    counts as searchable only when it holds at least one directory.

    The plan ids come out of the same scan: they are the directories in
    the tree, and they are what the answer carries so a reader can see
    what the answering instance can serve.

    The path is used as it is configured (``str(plans_dir)``), not
    resolved: the answer names the directory the operator pointed the
    instance at, and resolving it would answer with a different
    spelling of the same place.
    """
    if not plans_dir.exists():
        return "missing", ()
    if not plans_dir.is_dir():
        return "not a directory", ()
    try:
        # ``os.scandir`` rather than ``Path.iterdir()``: this runs on
        # every status read, and the status route is polled every few
        # seconds per plan.  The scan reads the directory once and
        # builds no Path objects for the entries it looks at.
        with os.scandir(plans_dir) as entries:
            plan_ids = sorted(entry.name for entry in entries if entry.is_dir())
    except OSError:
        return "unreadable", ()
    if not plan_ids:
        return "empty", ()
    return None, tuple(plan_ids[:AVAILABLE_PLAN_IDS_LIMIT])


def _plans_dir_unavailable_reason(plans_dir: Path) -> Optional[str]:
    """Why the plans tree cannot be searched — ``None`` when it can."""
    return _scan_plans_tree(plans_dir)[0]


class _ServingPlane(NamedTuple):
    """What the SERVING instance can see.

    The facts every answer about a plan this instance cannot find
    carries: the state database it reads (by path and by inode), the
    plan ids that database holds, the plan directories in the tree it
    serves, and whether the plan the caller asked about has rows of its
    own.
    """

    state_db_path: Optional[Path]
    state_db_inode: Optional[int]
    state_db_plan_ids: Tuple[str, ...]
    tree_plan_ids: Tuple[str, ...]
    state_plane: str
    plan_has_rows: bool

    @property
    def available_plan_ids(self) -> Tuple[str, ...]:
        """The plan ids this instance can see — capped, in a stable order.

        The state's own rows come first: they are the plans this
        instance knows about.  The tree's directories follow: they are
        the plans it can serve.  A reader comparing this list with the
        plan it asked about can see at once whether it is talking to
        the instance that holds that plan.
        """
        ids: List[str] = []
        for plan_id in tuple(self.state_db_plan_ids) + tuple(self.tree_plan_ids):
            if plan_id in ids:
                continue
            ids.append(plan_id)
            if len(ids) >= AVAILABLE_PLAN_IDS_LIMIT:
                break
        return tuple(ids)


def _plan_ids_in_db(conn: Any) -> Tuple[str, ...]:
    """The plan ids the state database holds a row for — capped.

    Both tables that carry a plan's own row count: a plan can be in the
    tree with nothing but an execution row (its workflow phase was
    never routed), and that is a real state.
    """
    ids: List[str] = []
    for statement in (
        "SELECT DISTINCT plan_id FROM plan_routing ORDER BY plan_id LIMIT ?",
        "SELECT DISTINCT plan_id FROM plan_execution ORDER BY plan_id LIMIT ?",
    ):
        try:
            rows = conn.execute(statement, (AVAILABLE_PLAN_IDS_LIMIT,)).fetchall()
        except Exception:  # noqa: BLE001 - one unreadable table is not a crash
            continue
        for row in rows:
            plan_id = str(row[0]) if row and row[0] else ""
            if plan_id and plan_id not in ids:
                ids.append(plan_id)
    return tuple(ids[:AVAILABLE_PLAN_IDS_LIMIT])


def _serving_plane(plan_id: str, tree_plan_ids: Tuple[str, ...]) -> _ServingPlane:
    """Read the serving instance's data plane — once per answer.

    The state database is opened once and read for three things at
    once: the plan ids it holds (the ``available_plan_ids`` the answer
    carries), whether the plan the caller asked about has rows of its
    own, and whether the state plane holds anything at all.
    """
    db_path = _resolved_state_db_path()
    inode: Optional[int] = None
    if db_path is not None:
        try:
            inode = int(db_path.stat().st_ino)
        except OSError:
            inode = None

    state_plane = STATE_PLANE_ABSENT
    db_ids: Tuple[str, ...] = ()
    plan_has_rows = False
    if db_path is not None and db_path.exists():
        # There IS a state database.  Whether it holds anything is a
        # different question from whether there is one at all, and the
        # two are told apart here: an instance with no state database
        # has never routed a plan — the tree it serves is what it
        # answers from — while an instance whose state database holds
        # no plan rows has a state that does not describe the tree.
        state_plane = STATE_PLANE_UNREADABLE
        sm = None
        try:
            sm = _server._open_state_machine()
            if sm is not None:
                conn, routing, execution, _verification, _artifact = sm
                db_ids = _plan_ids_in_db(conn)
                plan_has_rows = (
                    bool(routing.current(plan_id))
                    or bool(execution.summary(plan_id))
                )
                state_plane = (
                    STATE_PLANE_READABLE if db_ids else STATE_PLANE_EMPTY
                )
        except Exception:  # noqa: BLE001 - an unreadable state is not a 500
            _server.logger.exception(
                "[plan_status] state plane read failed plan=%s", plan_id,
            )
            db_ids = ()
            plan_has_rows = False
        finally:
            _server._close_state_machine(sm)
    return _ServingPlane(
        state_db_path=db_path,
        state_db_inode=inode,
        state_db_plan_ids=db_ids,
        tree_plan_ids=tree_plan_ids,
        state_plane=state_plane,
        plan_has_rows=plan_has_rows,
    )


def _plane_diagnostics(plans_dir: Path, plane: _ServingPlane) -> Dict[str, Any]:
    """The facts the answer carries about the instance that gave it.

    The same fields in every answer this route gives about a plan it
    cannot find — the ``404`` and the ``503`` answers alike — so a
    caller can compare them field by field instead of guessing from a
    status code.
    """
    return {
        "searched_dir": str(plans_dir),
        "state_db_path": (
            str(plane.state_db_path) if plane.state_db_path is not None else None
        ),
        "state_db_inode": plane.state_db_inode,
        "available_plan_ids": list(plane.available_plan_ids),
    }


#: The detail a route answers with when the plan's durable rows could
#: not be read.  Spelled the same way in every answer that carries it.
PLAN_DATA_UNAVAILABLE_DETAIL = "plan data unavailable"


def _plan_data_unavailable_response(
    plan_id: str,
    plans_dir: Path,
    plan_dir: Path,
    error: PlanDataMissing,
    diagnostics: Dict[str, Any],
) -> JSONResponse:
    """The answer to "I cannot say what phase this plan is in".

    ``503`` because the plan may well be there — this instance cannot
    see it.  The body names the store that could not answer
    (``data_source``) and the tree that was searched, so "the plan does
    not exist" and "this instance is looking in the wrong place" are
    told apart by the paths and the store they carry rather than by a
    status code the caller has to interpret.
    """
    return JSONResponse(
        status_code=503,
        content={
            "detail": PLAN_DATA_UNAVAILABLE_DETAIL,
            LIST_DATA_SOURCE_KEY: error.data_source,
            "plan_id": plan_id,
            "plans_dir": str(plans_dir),
            "plan_dir": str(plan_dir),
            **diagnostics,
        },
    )


@router.get("/api/plan/{plan_id}/status")
def get_plan_status(plan_id: str):
    """The single, consistent view of one plan — everything a card needs.

    Prefer this over reassembling a verdict from
    ``/summary`` + ``/execution/{id}/progress`` + ``/verification/{id}/progress``:
    those are three reads at three instants, and re-deriving an answer
    from them is how the card and the database came to disagree
    (2026-09-23). The three sub-payloads are still here, for the card
    *body* — but they are gathered in one server-side pass, so they
    describe one moment. The verdict itself is the top-level
    ``PlanStatus`` fields.

    ``divergences`` is empty when the stores agree.

    The two ways this route can refuse to answer are a contract of their
    own, and they are told apart deliberately:

    * a **malformed** id is a bad request — ``400``, with the same body
      every other plan-id route answers it with;
    * a **legal but unknown** id is a plan that does not exist —
      ``404`` with the detail ``Plan not found``.

    And there is a third answer, which is not about the id at all:
    a plans tree this instance **cannot search** is answered ``503``,
    because in that state "the plan does not exist" is not a fact this
    instance is entitled to state.  An empty tree says "not found"
    about every id, and a caller that believes it is looking for a
    plan that was deleted never learns that the instance is looking in
    the wrong place.  See :func:`_plans_dir_unavailable_reason`.

    The same reasoning covers the state plane: an instance whose state
    database holds no plan of its own cannot say that a plan it does
    not hold is missing, so it answers ``503`` there too.  See
    :func:`_serving_plane`.

    Every one of those answers carries the facts of the **serving**
    instance — the tree that was searched, the state database that was
    read (by path and by inode), and the plan ids that instance can
    see — because an answer that cannot be attributed to an instance
    cannot be told apart from the answer of an instance that is
    looking at another round's data plane.  That confusion is what
    made two earlier rounds read "the plan is gone" out of an answer
    that really said "you asked the wrong instance".

    The validation is asked for here rather than left to happen on the
    way to ``PLANS_DIR / plan_id``.  ``_plan_dir`` does validate, so the
    refusal is observable either way — but a route whose contract rests
    on a helper it happens to call has no contract at all: the day that
    helper is relaxed (and it is a plausible relaxation, because the
    codebase already carries ``_is_renderable_plan_id`` for stored ids
    that predate the traversal guard), this route would answer ``200``
    with ``plan_id: ".."`` and the repository root's contents as if they
    were a plan.  Asking for the guard at the entry is what keeps the
    refusal a decision of this route instead of a side effect of
    another one.
    """
    _server._validated_plan_id(plan_id)   # uniform contract — see that function
    plans_dir = Path(_server.PLANS_DIR)
    unavailable, tree_plan_ids = _scan_plans_tree(plans_dir)
    if unavailable is not None:
        # The tree could not be searched, so "the plan is not there" is
        # not an answer this instance may give.  503 says "ask again
        # once there is a tree to search", and the directory that could
        # not be searched is named so an operator can see *which* tree
        # was searched — the answer that tells "this instance is looking
        # in the wrong place" apart from "this plan does not exist".
        plane = _serving_plane(plan_id, tree_plan_ids)
        return JSONResponse(
            status_code=503,
            content={
                "detail": PLANS_DIR_UNAVAILABLE_DETAIL,
                **_plane_diagnostics(plans_dir, plane),
            },
        )
    plan_dir = _server._plan_dir(plan_id)
    if not plan_dir.exists():
        # 2026-10-25 (repair-r1-29): a 404 says **where** it looked.
        # "Plan not found" is a true answer about a plan that is not
        # there — and a false answer about a plan that IS there, in
        # another instance's tree.  The two are told apart by the paths
        # the answer carries: the plans root this process is configured
        # with, and the plan directory it resolved inside it.
        #
        # The ``detail`` stays what it was (a client that keys off the
        # message keeps working) and no stack trace is added: the point
        # of these fields is to say which directory was searched, not to
        # explain the search.  The execution routes answer the same way
        # — see ``backend/routes/execution.py``.
        #
        # ``searched_dir`` is the spelling the 503 answer above uses as
        # well, so the two answers can be compared field by field: a
        # 404 means "the tree was searched and the plan is not in it",
        # a 503 means "the tree was never searched".
        #
        # 2026-10-26 (repair-r1-44): the tree is not the only place a
        # plan lives.  When the durable state holds rows for this plan
        # and the tree does not hold its directory, "Plan not found" is
        # FALSE — the plan is there, in the store that decides where it
        # is, and this instance is simply pointed at a tree that does
        # not hold it.  That is the shape that collapsed every plan at
        # once in the failed round: one wrong directory, one answer,
        # every plan.  So the durable state gets the last word, and the
        # answer is a refusal with the store named.
        plane = _serving_plane(plan_id, tree_plan_ids)
        diagnostics = _plane_diagnostics(plans_dir, plane)
        if plane.plan_has_rows:
            return _plan_data_unavailable_response(
                plan_id,
                plans_dir,
                plan_dir,
                PlanDataMissing(
                    LIST_DATA_SOURCE_STATE_DB,
                    "the plan's rows are in the durable state, but its "
                    "directory is not in this instance's plans tree",
                ),
                diagnostics,
            )
        if plane.state_plane in (STATE_PLANE_EMPTY, STATE_PLANE_UNREADABLE):
            # 2026-10-26: the state plane holds no plan of this
            # instance's own.  The plan may well be somewhere else, and
            # this instance cannot see it — so "Plan not found" is not
            # an answer it is entitled to give, and it would be the
            # SAME answer for every plan id, which is exactly what the
            # earlier rounds ran into: an instance looking at somebody
            # else's data plane, saying "not found" about everything.
            # 503 says "this instance cannot see whether the plan
            # exists", and the diagnostics name the state that could
            # not answer.
            return JSONResponse(
                status_code=503,
                content={
                    "detail": (
                        PLAN_STATE_EMPTY_DETAIL
                        if plane.state_plane == STATE_PLANE_EMPTY
                        else PLAN_STATE_UNREADABLE_DETAIL
                    ),
                    **diagnostics,
                },
            )
        return JSONResponse(
            status_code=404,
            content={
                "detail": "Plan not found",
                "plans_dir": str(plans_dir),
                "plan_dir": str(plan_dir),
                **diagnostics,
            },
        )
    try:
        return _plan_status_payload(plan_id)
    except PlanDataMissing as error:
        # The plan's files are here and its rows are not: the phase rule
        # refused to invent one.  The refusal is the answer — a default
        # phase would be a claim nobody made, and the parked one is
        # global by construction.
        plane = _serving_plane(plan_id, tree_plan_ids)
        return _plan_data_unavailable_response(
            plan_id, plans_dir, plan_dir, error,
            _plane_diagnostics(plans_dir, plane),
        )


def _is_verification_not_started(error: HTTPException) -> bool:
    """Is this 404 the handler saying "verification has not started"?

    ``get_verification_progress`` answers ``HTTPException(404, {"error":
    "verification not started"})`` when the executor has not written a
    progress state yet — the normal state of every plan that is still
    executing.  So it is an **answer**, not a fault, and the snapshot
    has to treat it as one.

    The check is exact on purpose.  A 404 whose detail says something
    else (the plan is not in the tree, a plain string) is a different
    answer, and it keeps being logged as the failure it is — the
    blanket ``except`` below stays in charge of everything this does
    not recognise.
    """
    return (
        error.status_code == 404
        and isinstance(error.detail, dict)
        and error.detail.get("error") == "verification not started"
    )


def _plan_status_payload(plan_id: str) -> Dict[str, Any]:
    """``PlanStatus`` + the three detail sections, read once.

    The detail sections are read through the same handler functions the
    standalone endpoints serve, so there is one implementation of each;
    a failure in any one of them degrades that section rather than
    failing the whole snapshot (an operator asking "where is this plan"
    should still get an answer).

    The degradation is partial, not total.  A section that reads
    ``None`` says "this section is unreadable" — but the execution
    section used to swallow the plan's execution verdict along with
    it, and "the execution section is unreadable" is not the same
    answer as "the plan's state is unknown".  So the execution section
    falls back to the durable row's verdict (see
    :func:`_degraded_execution_section`) and the task counts are always
    present (see :func:`_base_status_payload`).
    """
    payload = _base_status_payload(plan_id)
    # 2026-10-26 (merge): 快照本体仍走本分支的 :func:`_base_status_payload`
    # （它多做一件事：任务计数永远在场）。快照的两个键（``current_phase``
    # 与它的稳定标签）由渲染点一并给出 —— 路线不再自己拼这两个键。
    # 2026-12-01（合入 origin/main）：上游新增的**同级**公共字段 ``label``
    # 在这里给出 —— 它是相位的**中文标签**（``phase`` 仍是机器值），两者
    # **平铺**而不是嵌成 ``{code, label}`` 对象，标签只从
    # :func:`plan_state.phase_label` 那一张表读出（表里没登记的相位给
    # 「未知阶段」）。``current_phase`` / ``current_phase_label`` 仍由渲染点
    # （:func:`plan_status.render_status`）一并给出 —— 路线不自己拼那两个键。
    payload["label"] = _phase_label(payload.get("phase"))
    # 2026-11-09: 产物判定的事实也进载荷 —— **主分支**与**盘上实际存在的两份
    # 产物的相对名**。共存不是冲突：主分支是 dev（任务优先），计划书是附加
    # 产物。计划列表给的是同一份判定（:func:`plan_artifacts.detect`），两个
    # 读者不许对同一条 plan 给出两个答案。
    artifacts = detect(_server._plan_dir(plan_id))
    payload["branch"] = artifacts.branch
    payload["artifacts"] = _artifact_names(artifacts)
    # 2026-11-30: the finishing-stage evidence travels with the status payload —
    # it is the routing row's phase ledger, and the card's title reads it from
    # this payload.  Every way the probe can fail answers False: "no evidence
    # of a finishing stage" is the answer that keeps the card from claiming one.
    try:
        _pp_conn, _pp_routing, _pp_verification = _server._open_verification_state()
        try:
            _pp_route = _pp_routing.current(plan_id)
        finally:
            _pp_conn.close()
        payload["post_processing_seen"] = _saw_post_processing(_pp_route)
    except Exception:
        _server.logger.exception(
            "[plan_status] post-processing probe failed plan=%s", plan_id,
        )
        payload["post_processing_seen"] = False
    for key, handler in (
        ("summary", _plan_summary_section),
        ("execution", _server.get_execution_progress),
        ("verification", _server.get_verification_progress),
    ):
        try:
            payload[key] = handler(plan_id)
        except Exception as error:
            if (
                key == "verification"
                and isinstance(error, HTTPException)
                and _is_verification_not_started(error)
            ):
                # 2026-11-04: "verification not started" is a normal
                # answer — the plan is still executing and the
                # verification round has not begun.  It used to fall
                # into the blanket handler below and be reported as a
                # broken section: a full traceback at ERROR level,
                # 2393 times in two hours, for every plan still
                # running.  The section stays ``None`` (there is
                # nothing to show yet) and the reason is said once,
                # quietly, so an operator can still tell "not started
                # yet" from "the section broke".
                payload[key] = None
                _server.logger.debug(
                    "[plan_status] verification not started plan=%s", plan_id,
                )
                continue
            _server.logger.exception(
                "[plan_status] %s section failed plan=%s", key, plan_id,
            )
            payload[key] = (
                _degraded_execution_section(plan_id)
                if key == "execution" else None
            )
    # The progress view (task 15): the one formatted progress object the
    # card and the page render, attached to the detail response that
    # already exists.  It is **added** to the payload — every key above
    # is still there, and the view is read *out of* the payload, so the
    # phase it carries is the very phase the response carries.
    payload["progress_view"] = _progress_view_section(payload)
    return payload


def _now_epoch() -> float:
    """The clock the progress view is measured against.

    One read per response, and a function of its own rather than an
    inline ``time.time()``: the view is pure and takes the moment as an
    argument, so the moment has to be read in one place.  Two readers of
    the same snapshot must not report two different durations.
    """
    return time.time()


def _progress_payload(payload: Mapping[str, Any]) -> Dict[str, Any]:
    """The progress sub-payload the progress view is built from.

    Two things, and only two:

    * the **plan clock's origin** — the durable ``plan_execution`` row's
      ``started_at``.  That is the clock the view reads: it is counted
      from the moment the plan began, so it survives a restart, while
      the slot clock (which a restart resets to zero) would tell the
      operator that a plan that has been at it for half an hour just
      started.  The in-process stamp is the fallback for a row that
      carries none;
    * the **running tasks** — the rows the execution section already
      carries.  The route picks them out; the view formats them.

    The task counts are deliberately **not** here.  The view falls back
    to the snapshot's own counts, so the numbers inside
    ``progress_view`` are the very numbers the response already carries
    under ``tasks``: one response must not answer "how much is left to
    do" twice.
    """
    execution = payload.get("execution")
    execution = execution if isinstance(execution, Mapping) else {}
    row = _persisted_execution_row(str(payload.get("plan_id") or "")) or {}
    tasks = execution.get("tasks")
    running = [
        task for task in (tasks if isinstance(tasks, list) else [])
        if isinstance(task, Mapping)
        and str(task.get("status") or "").strip().lower() == "in_progress"
    ]
    return {
        "started_at": row.get("started_at") or execution.get("started_at"),
        "in_progress_tasks": running,
    }


def _progress_view_section(payload: Mapping[str, Any]) -> Dict[str, Any]:
    """The plan's progress view — formatted once, by the one builder.

    ``build_progress_view`` is pure and reads no clock: the moment is
    handed to it, and it takes a snapshot (the payload) and a progress
    sub-payload and answers with formatted strings.  What comes back is
    handed on **as it is** — the route does not touch it, because a
    route that reformats what the builder formatted is a second
    translation point, and two translation points are the disease this
    object was written to cure.

    The snapshot is passed as the mapping it is: the builder reads a
    mapping and an object alike, and handing it the very payload the
    response carries is what keeps the view's phase and the response's
    phase the same value by construction.
    """
    from plan_status import build_progress_view

    view = build_progress_view(
        payload,
        _progress_payload(payload),
        now=_now_epoch(),
    )
    return view.to_dict()


def _base_status_payload(plan_id: str) -> Dict[str, Any]:
    """The snapshot itself, with the task counts guaranteed present.

    The counts are the numbers every consumer asks for ("how much is
    left to do"), so they are never optional: even a snapshot that
    could not be assembled at all answers with zeros rather than with a
    missing key.  ``ensure_task_counts`` is what turns "the counts
    section could not be read" into "the counts are zero" without
    discarding the counts that were read fine.
    """
    from plan_status import ensure_task_counts

    try:
        payload = plan_status.render_status(
            _build_plan_status(plan_id), "plan",
        )
    except PlanDataMissing:
        # A refusal is not a failure to degrade.  The phase rule said
        # "I cannot say" because the plan's rows are not there, and
        # degrading it into a default phase would turn that refusal into
        # a claim — the exact thing the refusal exists to prevent.  So
        # it travels up to the route, which answers 503 and names the
        # store that could not answer.
        raise
    except HTTPException:
        # A deliberate refusal is not a failure to degrade either.  If
        # the snapshot ever refuses on purpose, the refusal travels up
        # unchanged — degrading it into the empty default would turn
        # "I cannot say" into a claim.
        #
        # 2026-11-09: 这条分支曾经专门接住 409 ``artifact_conflict``
        # （目录里两类产物同时存在 → 状态快照不给）。共存合法之后，那个
        # 拒绝已经不存在了：主分支由「任务优先」定下来，状态快照给得出来。
        raise
    except Exception:
        # The snapshot is built from several stores and one of them may
        # be unreadable in a way its own handler did not anticipate.
        # The plan's phase and counts are then unknown — but "unknown"
        # is an answer (zeros, an empty phase), not a 500 for the
        # operator who asked.
        _server.logger.exception(
            "[plan_status] snapshot build failed plan=%s", plan_id,
        )
        # The degraded answer is a snapshot too: it goes through the
        # same rendering point as every other one, so the fields a
        # reader expects are there even when the facts are empty.
        payload = plan_status.render_status(
            plan_status.degraded_status(plan_id), "plan",
        )
        # 2026-11-30: the snapshot could not be assembled at all, so there is
        # no phase ledger to read — and "no evidence of a finishing stage" is
        # the answer that keeps the card from claiming one.
        payload.setdefault("post_processing_seen", False)
    payload["tasks"] = ensure_task_counts(payload.get("tasks"))
    return payload


def _persisted_execution_row(plan_id: str) -> Optional[Dict[str, Any]]:
    """The durable ``plan_execution`` row for ``plan_id``, on its own
    connection.

    The standalone read, for the callers that have no connection open
    (the degraded execution section).  ``None`` means "no row to read".
    """
    try:
        sm = _server._open_state_machine()
    except Exception:
        # A state.db that cannot even be opened is a missing row, not a
        # failed request — the caller degrades to "the phase was not
        # read from the execution row".
        _server.logger.exception(
            "[plan_status] execution row read failed plan=%s", plan_id,
        )
        return None
    if sm is None:
        # No state.db yet — nothing was ever recorded for this plan.
        return None
    try:
        conn, _routing, _execution, _verification, _artifact = sm
        return _execution_row_from_conn(conn, plan_id)
    finally:
        _server._close_state_machine(sm)


def _execution_row_status(plan_id: str) -> Optional[str]:
    """``plan_execution.exec_status`` — the execution row's own verdict.

    Read straight from the state-machine row, because that row is the
    only place an execution verdict lives: ``waiting_for_quota`` is
    written there and nowhere else.

    ``None`` means "there is no verdict to read" — no row, an empty
    ``exec_status``, or an unreadable database.  It never means "the
    plan failed", and it is not a failure of the read: the caller uses
    it to decide whether a degraded section has anything to preserve.
    """
    row = _persisted_execution_row(plan_id)
    if row is None:
        return None
    status = str(row.get("exec_status") or "").strip()
    return status or None


def _persisted_routing_phase(plan_id: str) -> Optional[str]:
    """``plan_routing.current_phase`` — the workflow's own answer.

    Read on its own connection, for the callers that have no handle
    open.  ``None`` means "there is no phase to read" — no routing row,
    or an unreadable database.

    It is the counterpart of :func:`_execution_row_status`: the row says
    how the LAST run ended, the routing row says where the plan IS.
    A reader that shows one without the other shows a stale verdict
    (see :func:`plan_status.normalize_exec_status`).
    """
    try:
        sm = _server._open_state_machine()
    except Exception:
        return None
    if sm is None:
        return None
    try:
        conn, routing, _execution, _verification, _artifact = sm
        row = routing.current(plan_id)
        if not isinstance(row, dict):
            return None
        phase = str(row.get("current_phase") or "").strip()
        return phase or None
    except Exception:
        return None
    finally:
        _server._close_state_machine(sm)


def _degraded_execution_section(plan_id: str) -> Optional[Dict[str, Any]]:
    """The execution section of a plan whose section read failed.

    A section that cannot be read must not take the plan's state with
    it.  The execution verdict is the one field a consumer cannot do
    without — it is the difference between "parked, waiting for
    capacity" and "failed" — and it is durable: it lives in the
    ``plan_execution`` row, not in the handler that just failed.  So
    the degraded section carries that verdict and blanks everything
    else.

    ``None`` when the row carries no verdict: there is nothing to
    preserve, and inventing one would be a lie.  A plan with no
    execution record has no execution status, and a reader is better
    off knowing that than being handed a made-up one.
    """
    status = _execution_row_status(plan_id)
    if status is None:
        return None
    # The verdict is reconciled against the workflow's answer, exactly as
    # the full section does it: a plan that finished must not go on
    # reporting the verdict of a run that was interrupted long before.
    status = normalize_exec_status(_persisted_routing_phase(plan_id), status)
    return {
        "plan_id": plan_id,
        "pid": None,
        "project_dir": "",
        "execution_status": status,
        "tasks": [],
        "current": None,
        "next": None,
        "counts": {
            "total": 0, "completed": 0, "failed": 0,
            "in_progress": 0, "pending": 0,
        },
        "current_activity": None,
        "stop_reason": None,
        "stop_detail": None,
        "api_error": None,
        "started_at": None,
        "ended_at": None,
        "execution_stop_reason": None,
        # A reader has to be able to tell a reduced answer from a
        # complete one: everything except the verdict is missing here.
        "degraded": True,
    }


def _plan_summary_section(plan_id: str) -> Optional[Dict[str, Any]]:
    """``/summary``'s body, built without a FastAPI route context.

    ``_get_plan_summary_body`` declares a ``request`` parameter but never
    reads it, so the section can be assembled outside a request — which
    is the point: one read, one moment.
    """
    sm = _server._open_state_machine()
    try:
        return _get_plan_summary_body(None, plan_id, sm)
    finally:
        if sm is not None:
            _server._close_state_machine(sm)


def _paused_executions() -> List[Dict[str, Any]]:
    """Every plan carrying an un-consumed pause checkpoint.

    The counterpart to the two in-memory registries below, and the one
    that survives a restart: ``_execution_state`` /
    ``_verification_state`` die with the process that populated them,
    while a checkpoint on disk is exactly the record a resume needs.
    So this is read from the plan directories, not from memory.

    Every entry has the same four keys — a consumer should never have
    to branch on which kind of interruption it is looking at. A plan
    with no checkpoint is simply absent from the list; a checkpoint
    that cannot be read is treated as absent too, so a torn file can
    never turn this read-only listing into an error.
    """
    from pause_state import checkpoint_path, checkpoint_summary

    plans_dir = _server.PLANS_DIR
    entries: List[Dict[str, Any]] = []
    try:
        plan_dirs = sorted(plans_dir.iterdir())
    except OSError:
        # No plans directory yet (fresh install), or one that vanished
        # under us. Either way there is nothing paused in it.
        return entries

    for plan_dir in plan_dirs:
        if not plan_dir.is_dir():
            continue
        # Existence first: this listing is polled by the supervisor on
        # every tick, and the common answer is "no checkpoint".
        try:
            if not checkpoint_path(plan_dir).exists():
                continue
            summary = checkpoint_summary(plan_dir)
        except OSError:
            _server.logger.warning(
                "[system_active] could not read a pause checkpoint dir=%s",
                plan_dir, exc_info=True,
            )
            continue
        if not summary:
            continue
        entries.append({
            "plan_id": plan_dir.name,
            "kind": summary.get("kind"),
            "paused_at": summary.get("paused_at"),
            "interrupted_task_count": int(
                summary.get("interrupted_task_count") or 0
            ),
        })
    return entries


# ---------------------------------------------------------------------------
# The active list
# ---------------------------------------------------------------------------
#
# "What is running right now" is answered from the authority's record
# and from the plan's own process ledger — and from nowhere else.
#
# The roster comes from ``plan_routing``'s executor columns: a plan is
# on the list because the record says it was handed to an executor, not
# because a process table walk happened to find something.  That is
# what keeps the answer a statement about the WORKFLOW: the scheduler's
# own worker, the nightly job and every other process on the machine
# are outside the plan's records, so they cannot be counted here.
#
# The liveness comes from two places that agree with each other: the
# executor identity the row carries (probed against the kernel) and
# the plan's own ledger of the child processes it started.  A process
# the workflow did not dispatch — a service the plan uses, a tool it
# ran — is in the ledger but is not the plan's executor, so its
# liveness never turns a plan into "executing".

#: The stage roles that run a plan's work.  A routing row that names
#: this role is running the plan's tasks.
_EXECUTION_STAGE_ROLE = "execution"

#: The stage roles that run a verification round.  They are counted as
#: verification work: the answer the endpoint gives is "how many
#: executions and how many verification cycles", and a repair round is
#: part of the verification cycle.
_VERIFICATION_STAGE_ROLES = ("repair", "verification")


def _active_type(stage_role: str) -> str:
    """The bucket a declared executor belongs to."""
    if stage_role == _EXECUTION_STAGE_ROLE:
        return "execution"
    if stage_role in _VERIFICATION_STAGE_ROLES:
        return "verification"
    # An unknown role is reported as verification rather than guessed
    # as execution: the two buckets are what the system-wide stop and
    # start dispatch on, and sending a plan to the wrong one is worse
    # than admitting the role is not one of ours.
    return "verification"


def _active_executor_detail(plan_id: str) -> Optional[Dict[str, Any]]:
    """The active detail for ``plan_id`` — or ``None``.

    This function **renders**; it does not judge.  Whether the plan is
    working right now is answered by :func:`server._live_plan_ids`, the
    one helper both this endpoint and the scheduler's facts reader ask,
    and this function is handed a plan that helper already named.  It
    answers ``None`` only when the plan names no executor at all — the
    row that says nobody was handed it.
    """
    import process_ledger

    try:
        status = plan_status.build_plan_status(plan_id)
    except Exception:  # noqa: BLE001 — a status read degrades, it does not fail
        _server.logger.exception(
            "[system_active] the status of plan=%s could not be read", plan_id,
        )
        return None

    executor = status.executor
    if executor is None:
        return None

    try:
        live = process_ledger.live_records(_server._plan_dir(plan_id))
    except Exception:  # noqa: BLE001 — a status read degrades, it does not fail
        _server.logger.exception(
            "[system_active] the process ledger of plan=%s could not be read",
            plan_id,
        )
        live = {}

    processes = plan_status.executor_ledger_processes(live)

    return {
        # The envelope is the snapshot's: the roster describes the plan
        # through the same rendering point every other outlet uses, so
        # the roster entry and the plan's own status endpoint cannot
        # disagree about the version, the phase or the generation.
        **plan_status.render_status(status, "execution"),
        "type": _active_type(executor.role),
        "status": status.phase,
        "started_at": executor.started_at,
        "pid": executor.pid,
        "role": executor.role,
        "processes": processes,
        # The round and the verification's own status come from the
        # authority's record too.  The old answer carried them as well,
        # and they are worth carrying: "which round is this" is the
        # first question an operator asks about a verification.
        "round": status.verification_round,
        "verification_status": status.verification_status,
    }


# The fleet's reading, as the active endpoint sees it
# ---------------------------------------------------------------------------
#
# ``GET /api/system/active`` and ``GET /api/scheduler/state`` answer the
# same question — *how many plans are working right now* — and they used
# to answer it two different ways: the scheduler asked the database's
# rows and the process's tables, the active endpoint asked the two
# in-memory tables alone.  The rules drifted apart, so the panel could
# show a free slot while the workflow was working on it, and neither
# number was wrong on its own terms.
#
# The plan count is therefore **read**, not counted a second time: it is
# the fleet's own ``plan_count`` — the number the scheduler's snapshot
# carries and the state endpoint hands on unchanged.  One projection,
# two endpoints, one answer.
#
# The entry count stays what this endpoint has always counted — the
# execution entries and the verification entries added up — and it
# travels with its unit, so a reader cannot mistake it for the plan
# count.  ``total_active`` stays the entry count: it is the field the
# panel reads for the number of agents in flight, and it is kept for
# compatibility, not because it counts plans.


def _fleet_reading(request: Optional[Request]) -> Mapping[str, Any]:
    """Return the fleet's reading, or an empty reading when there is none.

    The reading is the block the scheduler's snapshot carries under
    ``fleet``.  The scheduler state endpoint hands the very same block
    on, so reading it here is what makes the two endpoints agree by
    construction rather than by coincidence.

    Every failure answers with **no reading** rather than raising: no
    scheduler hung on the app, a snapshot that could not be read, a
    snapshot that is not a document.  This endpoint is polled by the
    supervisor and by the heartbeat, and an endpoint that fails takes
    the poller down with it — the caller falls back to the process's
    own tables instead.
    """
    if request is None:
        # Called as a plain function (the stop-all route does that):
        # there is no app to read a scheduler from.
        return {}
    engine = getattr(request.app.state, "scheduler_engine", None)
    if engine is None:
        return {}
    try:
        snapshot = engine.snapshot()
    except Exception:  # noqa: BLE001 — the endpoint keeps answering
        _server.logger.exception(
            "[system_active] the scheduler's snapshot could not be read"
        )
        return {}
    if not isinstance(snapshot, Mapping):
        return {}
    fleet = snapshot.get("fleet")
    if not isinstance(fleet, Mapping):
        return {}
    return fleet


def _fleet_plan_count(
    fleet: Mapping[str, Any],
    details: List[Dict[str, Any]],
) -> int:
    """Return how many **plans** are working.

    The fleet's own count when there is a reading to take it from — the
    scheduler's number, so the two endpoints cannot drift apart.

    Without a reading (no scheduler, or a snapshot that could not be
    read) the process's own tables are the fallback, and the fallback
    unions the two sides by plan id rather than adding them up: a plan
    that executes *and* verifies is one plan holding one slot, not two.
    """
    counted = fleet.get("plan_count")
    if counted is not None:
        try:
            return int(counted)
        except (TypeError, ValueError):
            _server.logger.warning(
                "[system_active] the fleet's plan count is not a number: %r",
                counted,
            )
    execution_ids = [
        detail["plan_id"]
        for detail in details
        if detail.get("type") == _EXECUTION_TYPE
    ]
    verification_ids = [
        detail["plan_id"]
        for detail in details
        if detail.get("type") == _VERIFICATION_TYPE
    ]
    return len(live_plan_ids(execution_ids, verification_ids))


def _active_entries_label(fleet: Mapping[str, Any]) -> str:
    """Return the unit of the entry count.

    The fleet's own wording when there is a reading to take it from, so
    the number and its unit come from one place; the fleet's own
    constant otherwise.
    """
    label = fleet.get("active_entries_label")
    if isinstance(label, str) and label:
        return label
    return ACTIVE_ENTRIES_LABEL


@router.get("/api/system/active")
def get_active_tasks(request: Request = None):
    """
    Quick snapshot of how many the workflow tasks are currently running.

    Inspects:
      - server._live_plan_ids(): the one answer for "what is running
        right now" — the authority's roster and the process facts,
        asked of the same helper the scheduler's capacity panel asks
      - pause checkpoints on disk: plans interrupted but not resumed

    Returns:
      {
        "execution_running": <int>,
        "verification_running": <int>,
        "total_active": <int>,
        "details": [
          {"plan_id": ..., "type": "execution"|"verification", "status": ..., ...},
          ...
        ],
        "paused_executions": [
          {"plan_id": ..., "kind": ..., "paused_at": ..., "interrupted_task_count": ...},
          ...
        ]
      }

    ``paused_executions`` is computed BEFORE the empty-state
    short-circuit below and returned from every path. The short-circuit
    is exactly the state of a freshly-restarted server — which is the
    one moment the pause list matters most, since a plan that was
    paused before the restart has no in-memory state left to report.
    A response that carried the list only on the non-empty path would
    answer "nothing is paused" at precisely the moment a resume is
    waiting to be found.
    """
    details: List[Dict[str, Any]] = []
    paused_executions = _paused_executions()
    # The fleet's reading is read once, here, and it is the plan count's
    # only source — the scheduler's own ``plan_count``, so the panel and
    # the API cannot answer "how many plans are working" two different
    # ways.  It is read on **both** paths — the empty answer and the busy
    # one — and it never raises: no scheduler, an unreadable snapshot and
    # a snapshot that is not a document all answer with "no reading".
    fleet = _fleet_reading(request)
    # The roster is the one answer the whole process asks:
    # :func:`server._live_plan_ids` is what the scheduler's facts reader
    # is handed as well, so the capacity panel and this panel cannot
    # disagree about what is running.  The helper derives its roster
    # from the authority's record — the plans whose routing row declares
    # an executor identity — and judges each of them by the process
    # facts.  Nothing else can put a plan on this list: not the
    # scheduler's own worker, not the nightly job, and not the two
    # in-memory registries this endpoint used to read (they hold the
    # work the backend process started, and they lose everything on a
    # restart).
    for plan_id in sorted(_server._live_plan_ids()):
        detail = _active_executor_detail(plan_id)
        if detail is not None:
            details.append(detail)

    execution_running = sum(1 for d in details if d["type"] == "execution")
    verification_running = sum(1 for d in details if d["type"] == "verification")
    return {
        "execution_running": execution_running,
        "verification_running": verification_running,
        # How many **plans** those entries belong to — the scheduler's
        # own count, so the panel and the API say one number.
        "plan_count": _fleet_plan_count(fleet, details),
        # How many **entries** the backend is tracking, and the unit it
        # is counted in.  ``total_active`` is the same number under its
        # old name and stays for compatibility.
        "active_entries": len(details),
        "active_entries_label": _active_entries_label(fleet),
        "total_active": len(details),
        "details": details,
        "paused_executions": paused_executions,
    }


# ---------------------------------------------------------------------------
# System-wide stop / start
# ---------------------------------------------------------------------------
#
# Restarting the backend is a two-step operation: stop everything that is
# running, then start everything that was paused. Done per plan, that is N
# calls and N chances to forget one — and the plan that was forgotten
# either keeps a subprocess alive across the restart or is never resumed,
# leaving the operator with a plan that "quietly stopped doing something".

#: The two kinds of work the system-wide endpoints know how to stop and
#: start. ``get_active_tasks`` names them in ``details[*]["type"]`` and a
#: pause checkpoint names them in ``kind`` — the same two words, which is
#: what lets one dispatcher serve both endpoints.
_EXECUTION_TYPE = "execution"
_VERIFICATION_TYPE = "verification"

#: The file the global stop writes and the global start consumes. It
#: lives next to the state database — the one directory the backend
#: already owns — and its name says what it is.
_BATCH_FILENAME = "stop_all_batch.json"

#: Bumped only on an incompatible change to the batch document's shape.
#: A record written by a newer PDT is ignored rather than half-read.
_BATCH_VERSION = 1

#: The kind reported for a batch member that has nothing to resume. It
#: is a marker, not a real kind: no start route owns it.
_NO_CHECKPOINT_KIND = "no_checkpoint"


def _failure_text(exc: BaseException) -> str:
    """A short reason for a plan that could not be stopped or started.

    ``HTTPException`` carries a ``detail`` that is often a dict whose
    ``error`` key is the machine-readable reason ("conflict",
    "not_found"). That dict is the operator's own answer, so it is what
    the result row repeats.
    """
    detail = getattr(exc, "detail", None)
    if isinstance(detail, dict):
        error = detail.get("error")
        if error:
            return str(error)
        return str(detail.get("detail") or detail)
    if detail:
        return str(detail)
    text = str(exc).strip()
    return text or type(exc).__name__


def _response_error(outcome: Any) -> Optional[str]:
    """The error an outcome carries, or ``None`` when it carries none.

    Not every failure raises: the verification routes answer a CAS
    conflict with a 409 *response*. Both shapes have to reach the
    operator as the same ``ok: false`` row, or a conflicting plan would
    be reported as a successful stop — the one answer that must never be
    wrong.
    """
    status = getattr(outcome, "status_code", None)
    if status is None:
        return None
    try:
        status = int(status)
    except (TypeError, ValueError):
        return None
    if status < 400:
        return None
    body = getattr(outcome, "body", None)
    if body:
        try:
            payload = json.loads(body)
        except (TypeError, ValueError):
            payload = None
        if isinstance(payload, dict):
            error = payload.get("error")
            if error:
                return str(error)
            reason = payload.get("reason")
            if reason:
                return str(reason)
    return f"http_{status}"


def _run_for_plan(plan_id: str, kind: str, action: Any) -> Dict[str, Any]:
    """One plan's stop/start, isolated: a failure is a row, not a 500.

    A global stop that gives up half way through is worse than one that
    reports what it could not do — the operator has to be able to see
    which plans are still running.
    """
    try:
        outcome = action(plan_id)
    except Exception as exc:  # noqa: BLE001 — one plan must not stop the rest
        _server.logger.warning(
            "[system_stop_start] %s failed plan=%s", kind, plan_id,
            exc_info=True,
        )
        return {
            "plan_id": plan_id,
            "type": kind,
            "ok": False,
            "error": _failure_text(exc),
        }
    error = _response_error(outcome)
    if error:
        return {
            "plan_id": plan_id,
            "type": kind,
            "ok": False,
            "error": error,
        }
    return {"plan_id": plan_id, "type": kind, "ok": True}


def _batch_path() -> Optional[Path]:
    """Where the stop_all batch record lives.

    Next to the state database — the directory the backend already
    owns — resolved through ``_server._state_db_path`` so a test (or a
    deployment that moves the database) gets the right answer instead
    of a hard-coded ``.pdt``.

    ``None`` when the path cannot be resolved at all: the record is a
    convenience, and a stop that cannot place it must still stop.
    """
    try:
        return Path(_server._state_db_path()).parent / _BATCH_FILENAME
    except Exception:  # noqa: BLE001 — the path is not worth a 500
        return None


def _write_stop_all_batch(plan_ids: List[str]) -> bool:
    """Record the plans this stop stopped, for the next start to resume.

    The record is the *batch*: the set of plans one global stop
    touched. It is written atomically, so a stop killed mid-write
    leaves the previous record intact rather than a torn one.

    A stop that stopped nothing still writes a record — an empty one.
    "Nothing was running" and "nothing was ever stopped" are different
    answers, and only the first one may resume a plan.
    """
    from utils.atomic_io import atomic_write_json

    path = _batch_path()
    if path is None:
        _server.logger.warning(
            "[system_stop_start] cannot resolve the state db path; "
            "no stop_all batch was recorded"
        )
        return False
    payload = {
        "version": _BATCH_VERSION,
        "written_at": datetime.now(timezone.utc).isoformat(),
        "plan_ids": list(plan_ids),
    }
    try:
        atomic_write_json(path, payload, logger=_server.logger, reraise=True)
    except OSError as exc:
        _server.logger.warning(
            "[system_stop_start] could not write the stop_all batch %s (%s); "
            "the next start_all will have nothing to resume",
            path, type(exc).__name__,
        )
        return False
    return True


def _read_stop_all_batch() -> Optional[Dict[str, Any]]:
    """The recorded stop_all batch, or ``None`` when there is not one.

    Every unusable record answers ``None``: absent, unreadable, not
    JSON, JSON but not an object, a version this code does not know, or
    a ``plan_ids`` that is not a list. A damaged record costs a
    resume — never an exception, and never a wrong resume.
    """
    path = _batch_path()
    if path is None:
        return None
    try:
        with open(path, "r", encoding="utf-8") as f:
            data = json.load(f)
    except FileNotFoundError:
        return None
    except (OSError, ValueError, UnicodeDecodeError) as exc:
        # ``ValueError`` covers ``json.JSONDecodeError``.
        _server.logger.warning(
            "[system_stop_start] ignoring an unreadable stop_all batch %s (%s)",
            path, type(exc).__name__,
        )
        return None
    if not isinstance(data, dict):
        return None
    if data.get("version") != _BATCH_VERSION:
        _server.logger.warning(
            "[system_stop_start] ignoring a stop_all batch %s with version %r",
            path, data.get("version"),
        )
        return None
    if not isinstance(data.get("plan_ids"), list):
        return None
    return data


def _batch_plan_ids(batch: Optional[Dict[str, Any]]) -> List[str]:
    """The plan ids of a batch record, in the order they were stopped."""
    if not batch:
        return []
    plan_ids: List[str] = []
    seen: set = set()
    for raw in batch.get("plan_ids") or []:
        plan_id = str(raw or "").strip()
        if not plan_id or plan_id in seen:
            continue
        # A plan id is a directory name, never a path: refuse anything
        # that could point outside PLANS_DIR.
        if plan_id in (".", "..") or "/" in plan_id or "\\" in plan_id:
            continue
        seen.add(plan_id)
        plan_ids.append(plan_id)
    return plan_ids


def _consume_stop_all_batch() -> None:
    """Delete the batch record: the global start consumes it.

    A failure here is a warning, not an error: the resume already
    happened, and a record that could not be deleted only means a
    second start_all would try the same batch again.
    """
    path = _batch_path()
    if path is None:
        return
    try:
        path.unlink()
    except FileNotFoundError:
        return
    except OSError as exc:
        _server.logger.warning(
            "[system_stop_start] could not delete the stop_all batch %s (%s); "
            "a second start_all would try the same batch again",
            path, type(exc).__name__,
        )


@router.post("/api/system/stop_all")
def stop_all_tasks():
    """Stop every plan that is running, in one call.

    The first half of a backend restart, and the counterpart of
    :func:`start_all_tasks`. The operator asks for one stop instead of
    one stop per plan, and the answer says what happened to each of
    them.

    The list of plans comes from :func:`get_active_tasks` — the same
    read the supervisor polls — so "what is running" has one answer in
    this codebase and not two that can disagree.

    Each plan is stopped by the route that owns its kind: an execution
    through ``stop_execution``, a verification through
    ``stop_verification``. Both are imported *inside* the function: the
    route modules import ``server``, which imports this one, so a
    module-level import here would be circular.

    One plan's failure is one row. The others are still stopped.

    The plans this call actually stopped are recorded as a *batch* (see
    :func:`_write_stop_all_batch`), and the batch is the only thing
    the global start will resume. Without it, a restart would pick up
    every checkpoint left on disk — including the ones a previous,
    unrelated stop left days ago.
    """
    from routes.execution import stop_execution
    from routes.verification import stop_verification

    actions = {
        _EXECUTION_TYPE: stop_execution,
        _VERIFICATION_TYPE: stop_verification,
    }

    results: List[Dict[str, Any]] = []
    handled: set = set()
    for detail in (get_active_tasks() or {}).get("details") or []:
        plan_id = str(detail.get("plan_id") or "")
        kind = str(detail.get("type") or "")
        action = actions.get(kind)
        # A plan is handled once: the two registries are independent, so
        # the same plan can be listed as an execution *and* as a
        # verification, and stopping it twice would report a conflict
        # for a plan that is in fact fine.
        if not plan_id or action is None or plan_id in handled:
            continue
        handled.add(plan_id)
        results.append(_run_for_plan(plan_id, kind, action))

    # Only the plans that were really stopped belong to the batch: a
    # plan that refused to stop has nothing to resume, and listing it
    # would make the next start report a phantom failure.
    _write_stop_all_batch([
        row["plan_id"] for row in results if row.get("ok") is True
    ])
    return {"results": results}


def _checkpoint_kind(plan_id: str) -> Tuple[bool, str]:
    """``(a checkpoint was there, the kind it names)`` for one plan.

    A checkpoint that cannot be read counts as absent — the same
    degradation every other reader of it makes, so a torn file can
    never turn this listing into an error.
    """
    from pause_state import checkpoint_path, read_pause_checkpoint

    try:
        plan_dir = _server.PLANS_DIR / plan_id
        if not checkpoint_path(plan_dir).exists():
            return False, ""
        checkpoint = read_pause_checkpoint(plan_dir)
    except OSError:
        return False, ""
    if not isinstance(checkpoint, dict):
        return False, ""
    return True, str(checkpoint.get("kind") or "")


def _start_targets(batch_plan_ids: List[str]) -> List[Tuple[str, str]]:
    """Every plan in the batch that has something to resume, and how.

    The batch is the *only* source of candidates. A plan this stop did
    not stop is not resumed, however old its checkpoint is: a restart
    must not wake up the leftovers of an unrelated stop from days ago.

    Within the batch, two things can make a plan resumable:

    * a **pause checkpoint on disk** — the durable half of a stop, and
      the one that survives the restart this endpoint exists for. The
      checkpoint's ``kind`` says which start owns the plan.
    * a **recovered verification whose thread is gone** — the backend
      was killed mid-round, so the round is in the database but nothing
      is running it. Such a plan has no checkpoint (it was killed, not
      stopped), and without this source it could never be started
      again: its recovered state still says "running", so the start
      endpoint would answer 409 forever.

    A batch member with neither is reported as ``_NO_CHECKPOINT_KIND``
    rather than dropped: silence would leave the operator believing the
    whole batch was resumed.
    """
    targets: List[Tuple[str, str]] = []
    for plan_id in batch_plan_ids:
        has_checkpoint, kind = _checkpoint_kind(plan_id)
        if has_checkpoint:
            # A checkpoint with an unknown (or empty) kind is still a
            # checkpoint: the caller reports it as unsupported rather
            # than as "nothing to resume".
            targets.append((plan_id, kind))
            continue
        # 2026-11-28 (VP-013): the recovered round's facts are NOT in
        # the handle table.  ``_verification_state`` carries handles
        # and nothing else; the round's own facts (status, round,
        # thread, the recovered marker) live in the legacy registry,
        # which is where the production recovery path writes them
        # (``_recover_verification_states``).  Reading the handle table
        # here therefore asked a question nobody had answered: the
        # branch was constantly false, and a hard-killed round was
        # reported as ``no_checkpoint`` and silently skipped.
        #
        # ``_legacy_round_record`` is the reader that knows the old
        # record's shape (the stray-in-the-handle-table compatibility
        # ladder); it is the only reader allowed to answer "is this a
        # recovered round?" for this route.
        record = _server._legacy_round_record(plan_id)
        if (
            isinstance(record, dict)
            and record.get("recovered") is True
            and record.get("thread") is None
        ):
            # The recovered marker is what makes a hard-killed plan
            # resumable; a round that is genuinely running owns a live
            # thread and must be left alone, or two rounds would run
            # over one plan.
            targets.append((plan_id, _VERIFICATION_TYPE))
            continue
        targets.append((plan_id, _NO_CHECKPOINT_KIND))
    return targets


@router.post("/api/system/start_all")
def start_all_tasks():
    """Resume the batch this stop stopped, in one call.

    The second half of a backend restart, and the counterpart of
    :func:`stop_all_tasks`.

    The targets are the plans named by the batch the global stop
    recorded — and only those. A checkpoint left on disk by an earlier,
    unrelated stop is not resumed: the restart belongs to the batch,
    not to every pause that ever happened.

    Within the batch, a plan is resumed from its pause checkpoint on
    disk, or — for a verification whose thread a hard kill took away —
    from its recovered state. Each is started by the route that owns
    its kind.

    The execution start is handed an explicitly empty request: the
    checkpoint carries the project directory the work was happening in,
    and a request that named one would redirect the resumed work to a
    directory it was never written for.

    One plan's failure is one row. The others are still started.

    The batch is consumed: the record is deleted once the resume has
    been attempted, whatever the per-plan outcome, so a second
    ``start_all`` is a no-op instead of a second resume.

    The answer carries the batch it acted on (``"batch"``), and
    ``"detail"`` when there was none to act on.
    """
    from routes.execution import start_execution
    from routes.verification import start_verification

    def _start_execution(plan_id: str) -> Any:
        return start_execution(plan_id, _server.StartExecutionRequest())

    def _start_verification(plan_id: str) -> Any:
        return start_verification(plan_id)

    actions = {
        _EXECUTION_TYPE: _start_execution,
        _VERIFICATION_TYPE: _start_verification,
    }

    batch = _read_stop_all_batch()
    batch_plan_ids = _batch_plan_ids(batch)

    results: List[Dict[str, Any]] = []
    for plan_id, kind in _start_targets(batch_plan_ids):
        if kind == _NO_CHECKPOINT_KIND:
            # A plan of the batch that has nothing to resume. Reported
            # as one row: the other plans of the batch are still
            # started.
            results.append({
                "plan_id": plan_id,
                "type": "unknown",
                "ok": False,
                "error": "no_checkpoint",
            })
            continue
        action = actions.get(kind)
        if action is None:
            # A checkpoint nobody can resume. Reported rather than
            # dropped: silence would leave the operator believing the
            # whole fleet was resumed.
            results.append({
                "plan_id": plan_id,
                "type": kind or "unknown",
                "ok": False,
                "error": "unsupported_kind",
            })
            continue
        results.append(_run_for_plan(plan_id, kind, action))

    # The batch is consumed whatever the rows say: a batch that
    # survived its own start would be resumed a second time.
    _consume_stop_all_batch()

    if batch is None:
        return {
            "results": results,
            "batch": None,
            "detail": "no stop_all batch on record",
        }
    return {"results": results, "batch": batch}


# ---------------------------------------------------------------------------
# The listing's stale-while-revalidate half
# ---------------------------------------------------------------------------
#
# The sidebar asks for the listing every thirty seconds and the answer
# takes three to fifteen seconds to compute (2026-12-19: a full read of
# the plans tree, the state database and every per-plan file).  A request
# that waits for that answer is a request the sidebar cannot keep up
# with — the polls pile up behind each other and the page stops.
#
# So an expired answer goes out **at once** and a thread of its own
# rebuilds it.  The reader gets the listing it had; the next reader gets
# the rebuilt one.  Two edges are stated here because they are the ones
# a reader has to know:
#
#   * **A write is not answered with a stale listing.**  A mutating
#     request drops the cache (see ``server._invalidate_plans_cache_on_
#     mutation``), so the read after a write computes a fresh listing
#     instead of handing out the one from before it.
#   * **A refresh that fails keeps the answer on hand.**  The thread
#     swallows the failure, the listing stays where it is, and the next
#     poll tries again.

#: How long a background refresh may take before it is worth a warning.
_PLAN_LISTING_REFRESH_WARN_SECONDS: float = 1.0

#: The refreshes that are running, by the query parameter they refresh.
_PLAN_LISTING_REFRESHES: Dict[bool, threading.Event] = {}

#: The lock that guards the refresh bookkeeping.
_PLAN_LISTING_REFRESH_LOCK = threading.Lock()


def _empty_listing_provenance(
    request: Optional[Request] = None,
) -> Dict[str, Any]:
    """The provenance of a listing of a plans root that does not exist.

    The listing says which tree it read; a root that is not there is
    still a tree that was read (and found empty), and the answer has to
    name it — an empty list that names no tree cannot be told apart
    from "this instance has no plans".
    """
    return _listing_provenance(
        _data_source_block(
            LIST_DATA_SOURCE_DIRECTORY,
            _resolved_state_db_path(request),
            0,
        )
    )


def _refresh_plan_listing_in_background(include_terminal: bool) -> bool:
    """Rebuild the listing in a thread of its own.

    Returns ``True`` when this call started the refresh and ``False``
    when one was already running — the single flight that keeps a burst
    of expired polls from turning into a burst of full reads.

    The thread does not touch the request it was started from: the
    listing is a function of the plans tree and the state database, and
    both are resolved from the process, not from the request.
    """
    with _PLAN_LISTING_REFRESH_LOCK:
        if include_terminal in _PLAN_LISTING_REFRESHES:
            return False
        _PLAN_LISTING_REFRESHES[include_terminal] = threading.Event()

    # The generation the answer is built under: a write that lands while
    # the refresh runs must not be undone by its write-back.
    generation = _server._plans_cache_generation()

    def _refresh() -> None:
        started = time.monotonic()
        try:
            if not _server.PLANS_DIR.exists():
                result: List[Dict[str, Any]] = []
                provenance = _empty_listing_provenance()
            else:
                result, provenance = _list_plans_impl(None, include_terminal)
        except PlansDataPlaneMismatch:
            # The refusal is the answer now.  Drop the cached listing so
            # the next reader refuses too, instead of being handed the
            # payload of a world that can no longer answer.
            _server.invalidate_plans_cache()
            _server.logger.warning(
                "[plans] the background refresh of the listing refused: the "
                "state database no longer describes the plans tree; the "
                "cached listing was dropped",
            )
            return
        except Exception:  # noqa: BLE001 — a failed refresh keeps the answer
            _server.logger.exception(
                "[plans] the background refresh of the listing failed; the "
                "listing on hand is kept",
            )
            return
        else:
            _remember_listing_provenance(include_terminal, provenance)
            _server._write_plans_cache(
                include_terminal, result, generation=generation
            )
        finally:
            with _PLAN_LISTING_REFRESH_LOCK:
                _PLAN_LISTING_REFRESHES.pop(include_terminal, None)
            duration = time.monotonic() - started
            if duration >= _PLAN_LISTING_REFRESH_WARN_SECONDS:
                _server.logger.warning(
                    "[plans] the background refresh of the listing took %.3fs",
                    duration,
                )

    threading.Thread(
        target=_refresh,
        name="pdt-plans-listing-refresh",
        daemon=True,
    ).start()
    return True


@router.get("/api/plans")
def list_plans(
    request: Request,
    response: Response,
    include_terminal: bool = False,
):
    """List all plans.

    By default, plans in terminal states (``stopped``, ``completed``,
    ``failed``, ``verification_loop_stopped``, ``verification_passed``,
    ``verification_failed``) are filtered out — they are historical
    artifacts that no longer need a sidebar entry. Pass
    ``?include_terminal=true`` to see the full list (e.g. for
    audit / cleanup scripts).

    ``waiting_for_quota`` is NOT one of the terminal phases: a plan
    parked for capacity is alive and will resume when the window opens,
    so it stays in the sidebar.

    The terminal decision reads TWO verdicts, not one: the routing
    phase (the workflow's answer) and the persisted execution row (the
    run's answer).  A run that failed or was stopped is over whatever
    the workflow phase says — see :func:`_plan_is_terminal`.

    Provenance
    ----------
    The answer says which tree it read: ``data_source``
    (``state_db`` when the phases came from the state database,
    ``directory`` when the listing degraded to a directory scan) and
    ``plans_dir`` (the root it read).  Both appear on every row and on
    the response headers, so an empty list from a process pointed at
    another worktree's plans root cannot be mistaken for "this
    instance has no plans".

    The ``data_source`` of a row is a BLOCK, not a word: it carries the
    kind (``state_db`` / ``directory``) together with the facts about
    the data plane the rows came from — the database by path and by
    inode, the process that answered (pid + boot id) and how many rows
    it found.  The kind is what the response header carries; the block
    is what a reader needs to tell this answer apart from another
    instance's answer about the same URL.

    Refusal
    -------
    A plans tree and a state database are two halves of one instance's
    world.  When the tree holds plans and the database knows NONE of
    them, the two halves belong to different instances — and the
    listing built from that database is empty, which is exactly what
    "this instance has no plans" looks like on the wire.

    So the listing refuses in that case: ``503``, with the data plane
    that could not answer named in the body.  An empty array is a
    coincidence of shape that a reader takes for a fact; a refusal is
    an answer about what this instance could and could not read.

    Degradation
    -----------
    The terminal filter needs the phase, and the phase lives in the
    state database.  When that database cannot be opened, the listing
    degrades to a directory scan: it answers 200 with every plan it can
    see and it CANNOT filter the terminal ones.  Such an answer carries
    the degradation marker — on every row
    (``list_degraded``) and on the response
    (``X-PDT-Plans-List-Degraded``) — because "200 + a full list" is
    what a reader takes for "the terminal plans were filtered out".
    See :data:`LIST_DEGRADED_KEY`.

    Reads
    -----
    * RoutingRepository.list_all(data_dir=PLANS_DIR) — single
      aggregate call returning BOTH new (SQLite) and archived
      (directory-derived) rows. Archived rows carry
      ``archived=True`` and DO NOT carry stage / current_phase
      fields.
    * ExecutionRepository.snapshot_for_list(plan_ids) — the execution
      row of every listed plan, read from the state database.  It
      carries the run's own verdict (``exec_status``), which is part of
      the terminal decision, plus the run-state fields
      (``exec_pid`` / ``project_dir`` …); the workflow phase comes from
      the routing row above, not from here (schema v6).  Archived rows
      have no execution rows so they get ``None``.

    Architecture decision point 5 forbids an in-memory aggregation
    facade: this route composes the two repositories directly
    (no intermediate facade object).  Human-readable fields
    (``requirement``, ``created_at``, ``steps``) are still derived
    from the on-disk JSON files because those fields are slated
    for a separate "interview_repository" / "artifact metadata"
    task and are out of scope for this refactor.

    Caching
    -------
    The rendered list is cached in :data:`_PLANS_CACHE` for
    :data:`_PLANS_CACHE_TTL_SECONDS` seconds, keyed on the
    ``include_terminal`` query parameter. Mutation endpoints call
    :func:`invalidate_plans_cache` to drop the snapshot the moment
    they know it is stale; absent explicit invalidation, the TTL
    guarantees self-healing within a small bounded delay.

    The degradation verdict and the provenance are read off the cached
    rows, so a cache hit reports the same verdict and the same tree the
    cache miss did.
    """
    cached = _server._read_plans_cache(include_terminal)
    if cached is not None:
        _mark_listing_degraded(response, cached)
        _mark_listing_provenance(response, cached, include_terminal)
        return cached
    # The answer has gone stale but it is still an answer: hand it out at
    # once and rebuild it behind the request.  The sidebar's poll is
    # every thirty seconds and the rebuild takes seconds — a poll that
    # waited for the rebuild would be a poll that arrives late.
    stale = _server._stale_plans_cache(include_terminal)
    if stale is not None:
        _mark_listing_degraded(response, stale)
        _mark_listing_provenance(response, stale, include_terminal)
        _refresh_plan_listing_in_background(include_terminal)
        return stale
    # Fast-path: empty PLANS_DIR — skip the state-machine open + DB scan +
    # bulk snapshot entirely. A fresh install with no plans (or a runtime
    # where PLANS_DIR hasn't been populated yet) hits this on every
    # sidebar poll; the cache-miss path would otherwise pay for an
    # empty RoutingRepository.list_all() + ExecutionRepository.snapshot
    # even though both return no rows.
    if not _server.PLANS_DIR.exists():
        empty: List[Dict[str, Any]] = []
        # The state database was NOT read on this path, so the answer
        # comes from the plans directory — the root that does not
        # exist.  Say so: an empty list that names no tree cannot be
        # told apart from "another instance's tree, and it has no
        # plans".
        _remember_listing_provenance(
            include_terminal,
            _empty_listing_provenance(request),
        )
        _server._write_plans_cache(include_terminal, empty)
        _mark_listing_provenance(response, empty, include_terminal)
        return empty
    try:
        result, provenance = _list_plans_impl(request, include_terminal)
    except PlansDataPlaneMismatch as mismatch:
        # The state database this instance reads does not describe the
        # tree it serves.  Refuse, and name the data plane that could
        # not answer — an empty array here would read as "there is
        # nothing here", which is a fact about the WRONG instance.
        return _plans_data_plane_mismatch_response(mismatch)
    _remember_listing_provenance(include_terminal, provenance)
    _server._write_plans_cache(include_terminal, result)
    _mark_listing_degraded(response, result)
    _mark_listing_provenance(response, result, include_terminal)
    return result


def _list_plans_impl(
    request: Request, include_terminal: bool
) -> Tuple[List[Dict[str, Any]], Dict[str, Any]]:
    """Compute the ``/api/plans`` payload from disk.

    Returns the rendered rows AND the provenance of that rendering —
    the data source and the plans root.  The rows cannot carry it on
    their own when the listing is empty, and an empty listing is
    exactly the answer that needs it: "no plans here" and "another
    instance's plans root" look alike without it.

    This is the cache-miss path; ``list_plans`` wraps it with the
    TTL + explicit-invalidation layer above.

    2026-09-23: the state-machine connection is opened here and
    released in a ``finally``, so the descriptor's lifetime does not
    depend on which of the 200 lines below happens to return. The body
    lives in :func:`_list_plans_body` and receives the handle instead
    of opening its own.

    Raises :class:`PlansDataPlaneMismatch` when the state database
    does not describe the plans tree this instance serves — the caller
    turns that into a refusal rather than an empty answer.
    """
    sm = _server._open_state_machine(request)
    try:
        return _list_plans_body(request, include_terminal, sm)
    finally:
        _server._close_state_machine(sm)


def _list_plans_body(
    request: Request,
    include_terminal: bool,
    sm: Optional[Tuple[Any, ...]],
) -> Tuple[List[Dict[str, Any]], Dict[str, Any]]:
    """Build the plan list using an already-open state-machine handle.

    ``sm`` is injected rather than opened here: the caller owns its
    lifetime. It may legitimately be ``None`` (no ``state.db`` yet), in
    which case the legacy directory-listing path below still answers.

    Returns the rows and their provenance — see :func:`_list_plans_impl`.
    """
    # A listing without a state machine has no phase to filter on, so
    # it is a DEGRADED listing: the terminal-phase filter below cannot
    # be applied to it.  The rows it produces say so — see
    # :data:`LIST_DEGRADED_KEY` for why the answer must not be silent
    # about it.
    degraded = sm is None

    # -- the data plane, resolved BEFORE anything is rendered ----------
    # The answer has to be able to say which database it read, and it
    # has to say it even when the answer is empty: an empty array is
    # exactly what an instance serving another tree's data plane
    # produces, and it cannot say so by itself.
    db_path = _resolved_state_db_path(request)

    # 2026-10-26 (merge): main 的运行相位反驳与终局相位集合，两边都要。
    from plan_status import resolve_phase

    # The terminal phases live at module level: :data:`TERMINAL_PHASES`
    # (the whole phase vocabulary that ends a plan) and
    # :data:`WORKFLOW_TERMINAL_PHASES` (the subset that is the *workflow's*
    # own verdict, as opposed to the run's).  The distinction matters for a
    # plan that carries a verification row — see
    # :func:`_workflow_phase_is_terminal`.
    #
    # There is deliberately **no second copy** of the set here: the
    # listing has ONE terminal gate, and that gate asks which vocabulary
    # applies (see :func:`_plan_is_terminal`).  A local set beside it
    # would be a second, contradicting answer to the same question.

    plans: List[Dict[str, Any]] = []

    # The plan ids the state database holds a row for.  Read BEFORE the
    # rows are built, because it decides which data plane produces them
    # (see the fallback below) and because the guard below reads the
    # same set.
    state_db_plan_ids: Set[str] = set()

    if sm is None:
        # Fresh install (no state.db yet) — fall back to directory
        # listing only so the route still returns SOMETHING.  This
        # preserves the legacy on-disk-JSON path for the migration
        # window.
        routing_rows: List[Dict[str, Any]] = []
        if _server.PLANS_DIR.exists():
            for d in sorted(_server.PLANS_DIR.iterdir()):
                if d.is_dir():
                    routing_rows.append(
                        {
                            "plan_id": d.name,
                            "current_phase": None,
                            "substage": None,
                            "version": None,
                            "updated_at": None,
                            "archived": False,
                        }
                    )
        row_count = len(routing_rows)
    else:
        _, routing, execution, _verification, _artifact = sm
        state_db_plan_ids = _plan_ids_known_to_db(sm[0])
        routing_rows = routing.list_all(data_dir=_server.PLANS_DIR)
        row_count = len(routing_rows)
        if not state_db_plan_ids:
            # The database holds NO plan row of its own.  It is nobody's
            # state, so there is nothing to be confused with (the guard
            # below lets it answer) — but it also describes NOTHING, and
            # a listing built from it alone would be EMPTY, which reads
            # as "this instance has no plans" about a tree that still
            # holds a plan directory.
            #
            # So the rows fall back to the tree, the way the
            # no-database path above does.  The rows the database DID
            # contribute stay: the archived plans are read out of the
            # tree itself, and they are the only rows that know the
            # difference between an archived plan and a live one.
            covered = {
                str(row.get("plan_id"))
                for row in routing_rows
                if isinstance(row, dict) and row.get("plan_id")
            }
            routing_rows = list(routing_rows) + [
                row for row in _directory_plan_rows()
                if str(row.get("plan_id")) not in covered
            ]
            # The database contributed no row of its own, and that is
            # what the answer says about it.
            row_count = 0

    # -- where this listing comes from ---------------------------------
    # The state database was read when there is one — the phases are
    # authoritative and the terminal filter was applied.  Without one
    # the listing is a directory scan, and the answer has to say so.
    # The block carries the facts about the data plane as well as the
    # kind: the database by path and by inode, the process that
    # answered, and how many rows the answer was built from.
    data_source = _data_source_block(
        LIST_DATA_SOURCE_STATE_DB if sm is not None
        else LIST_DATA_SOURCE_DIRECTORY,
        db_path,
        row_count,
    )
    provenance = _listing_provenance(data_source)

    # -- the data plane must describe the tree this instance serves ----
    # A database that knows NONE of the plans in the tree is somebody
    # else's database, and the listing built from it is empty — which
    # is exactly what "this instance has no plans" looks like.  Refuse
    # instead of answering that.
    #
    # A database that holds NO plan row at all is a different state: it
    # is a fresh instance's database, it describes nobody's plans, and
    # the answer it produces is a fact about this instance.  Refusing
    # there would 503 a sidebar that has nothing to be confused with.
    if sm is not None:
        # The archived plans are read out of the tree itself, so they
        # are known to this instance even when no table holds them.
        known_plan_ids = set(state_db_plan_ids) | {
            str(row.get("plan_id"))
            for row in routing_rows
            if isinstance(row, dict) and row.get("archived") and row.get("plan_id")
        }
        _refuse_when_data_source_does_not_describe_the_tree(
            state_db_plan_ids, known_plan_ids, data_source,
        )

    # ``plan_routing`` can hold ids that predate the plan-id validator
    # (a state.db can carry a ``'..'`` row from
    # the traversal era). Every per-row access below funnels through
    # ``_plan_dir``, so the first such row would raise and take down the
    # whole listing — one legacy row hiding every real plan. Skip and
    # log instead; URL routes still 400 a bad id, only this full-table
    # rendering is resilient.
    renderable_rows: List[Dict[str, Any]] = []
    for row in routing_rows:
        if _server._is_renderable_plan_id(row.get("plan_id")):
            renderable_rows.append(row)
        else:
            _server.logger.warning(
                "Skipping plan_routing row with unrenderable id %r in "
                "plans listing (row predates the plan-id validator)",
                row.get("plan_id"),
            )
    routing_rows = renderable_rows

    # -- the row order is the plan id, and only the plan id --------------
    # The listing's order is a **contract**: the frontend renders the rows
    # the way they arrive and never sorts them itself ("the order is the
    # listing's own" — ``frontend/app.js``).  A contract needs a stable
    # basis, and the database's row order is not one: ``plan_routing`` is
    # read back ``updated_at`` DESC, so the same set of plans written in a
    # different order produces a different listing, and a caller that
    # addresses a row by index addresses the wrong plan.
    #
    # Sorting here — after the renderable-id filter, before any row is
    # rendered — makes the order a function of the plan ids alone, and it
    # makes the two read paths (the state database and the directory
    # fallback) agree: the fallback already walks the directory in name
    # order, so both now answer with the same listing.
    routing_rows = sorted(
        routing_rows, key=lambda row: str(row.get("plan_id") or "")
    )

    # Bulk-fetch execution rows for every non-archived plan_id.
    new_plan_ids = [
        r["plan_id"] for r in routing_rows if not r.get("archived")
    ]
    execution_by_plan: Dict[str, Optional[Dict[str, Any]]] = {}
    if sm is not None and new_plan_ids:
        _, _, execution, _, _ = sm
        execution_by_plan = execution.snapshot_for_list(new_plan_ids)

    # Bulk-fetch the verification rows for the same plan_ids.  They are the
    # third verdict this listing needs: a plan that carries one is in — or
    # has been in — a verification loop, and the run's verdict does not
    # speak for that loop.  Only the ids that HAVE a row come back, so
    # membership in this mapping is the evidence.
    verification_by_plan: Dict[str, Dict[str, Any]] = {}
    if sm is not None and new_plan_ids:
        _, _, _, verification, _ = sm
        verification_by_plan = verification.snapshot_for_list(new_plan_ids)

    for row in routing_rows:
        plan_id = row["plan_id"]
        plan_dir = _server._plan_dir(plan_id)
        is_archived = bool(row.get("archived"))

        # 产物判定：这条 plan 走哪条分支、盘上有哪些产物。判定来自
        # :func:`plan_artifacts.detect`（唯一入口）。
        #
        # 2026-11-09: 共存（两类产物同时存在）**不是冲突** —— 主分支是 dev
        # （任务优先），计划书是附加产物。列表曾经把这种 plan 丢进 ``conflict``
        # 桶，现在没有了：条目给出主分支与两份产物的相对名。
        artifacts = detect(plan_dir)

        has_interview = (plan_dir / "interview.json").exists() if plan_dir.exists() else False
        has_prd = (
            (plan_dir / "prd.json").exists() or (plan_dir / "prd.md").exists()
        ) if plan_dir.exists() else False
        has_review = (plan_dir / "review.json").exists() if plan_dir.exists() else False
        has_tasks = (plan_dir / "tasks.json").exists() if plan_dir.exists() else False
        has_arch = (plan_dir / "arch-design.md").exists() if plan_dir.exists() else False
        has_test = (plan_dir / "test-design.md").exists() if plan_dir.exists() else False

        # For new (non-archived) plans: derive current_phase from
        # the plan_execution row, fall back to status heuristic.
        # For archived plans: skip the heuristic; archive_scan
        # has already said everything that's relevant.
        if is_archived:
            current_phase = None
            steps_dict: Dict[str, bool] = {
                "interview": has_interview,
                "prd": has_prd,
                "review": has_review,
                "arch": has_arch,
                "test": has_test,
                "tasks": has_tasks,
            }
            exec_pid = None
            status = "archived"
        else:
            status = _artifact_status(
                has_tasks=has_tasks,
                has_review=has_review,
                has_prd=has_prd,
                has_interview=has_interview,
            )

            # ``current_phase`` used to be read from the ``plan_execution``
            # row — the "display-only mirror" of the routing phase — with
            # ``status`` (a heuristic guessed from which documents happen
            # to exist on disk) as the fallback for plans that had no
            # execution row at all.  Schema v6 removed that column, so
            # this reads the authority: ``plan_routing.current_phase``,
            # the same column ``_build_plan_status`` and every card
            # already use.  One phase column, one answer.
            #
            # The heuristic survives ONLY as the fallback for a plan with
            # no routing row, which is the archived / no-state.db path
            # where there is no recorded phase to report at all.  Note
            # that its vocabulary is NOT the phase vocabulary
            # (``reviewed`` / ``interviewed`` / ``new`` are not valid
            # phases), so preferring it would reintroduce exactly the
            # two-vocabulary split v5 removed.
            exec_row = execution_by_plan.get(plan_id)
            # The execution record is read BEFORE the phase is decided,
            # because whether the recorded phase can be believed depends
            # on it (see the runtime-phase check below).
            routing_phase = str(row.get("current_phase") or "")
            # 2026-10-25 (R10): ``ready`` 是 ``queued`` 的历史别名。存量
            # ``plan_routing`` 行里还存着它，而启动时的迁移（``phase_migration``）
            # 可能还没跑过、或跑在另一个库上 —— **读路径必须自己兜住**，否则
            # 列表会把旧词原样透出给前端与调度器。
            #
            # 归一化只动**相位词汇**，不动这一行的其它语义：这一行仍然返回
            # （不跳过、不 500），桶（``status``）仍按下面的既有规则算。命中
            # 别名时留一条 warning —— 旧数据要清得掉，先得知道它在哪儿。
            routing_phase, aliased = normalize_waiting_phase(routing_phase)
            if aliased:
                log_deprecated_ready(_server.logger, plan_id, "plans.list")
            current_phase = routing_phase or status
            # 启发式兜底也可能说出旧词：等待桶在等待相位合并之前叫
            # ``ready``。相位字段同样不能说旧词汇，所以这里 **静默** 归一
            # 化：启发式是当场算出来的，不是存量数据，不值得为它刷一条
            # 弃用日志（真正的旧数据来自上面那一行）。
            current_phase, _ = normalize_waiting_phase(current_phase)

            # 2026-10-26 (merge): 终局判定**两边都要**。
            #
            # 本分支的 :func:`_plan_is_terminal` 看的是两个裁决：路由相位
            # （工作流的答案）与持久化的执行行（这一轮运行的答案）。第二个是
            # 单看相位给不出来的 —— 进程死掉时工作流相位留在原地，裁决留在行
            # 上；只读相位的列表会把一条死掉的计划继续摆在列表里，仿佛它还在
            # 跑。它还明确把 ``waiting_for_quota`` 排除在终局之外：等配额的
            # 计划是活的，窗口一开就继续。
            #
            # 2026-11-02: 第三个裁决进来了 —— **验证行**（``plan_verification``）。
            # 有验证行的计划是在（或进过）一轮验证里的，那轮验证是另一件活：
            # 执行的裁决说的是**进程**的死活，对还开着的验证循环什么也证明不了。
            # 所以有验证行时只看**工作流**的终局相位
            # （:data:`WORKFLOW_TERMINAL_PHASES`）：执行裁决（``failed`` /
            # ``stopped``）单独一条不许把这样的计划藏起来 —— 验证中、能启动
            # 验证、验证循环停下来的结果，都是面板必须看得见的东西。没有验证
            # 行的失败计划保持原样：它就是结束了。
            persisted_exec_status = _persisted_exec_status(exec_row)
            has_verification_row = plan_id in verification_by_plan
            # The stop reason is the third verdict: it tells a *stopped*
            # run apart from a *dead plan*.  A plan the scheduler
            # evicted was put back in the queue — it is waiting for its
            # next turn, not gone — so the listing must not filter it
            # out on the strength of the execution row alone.
            persisted_stop_reason = _persisted_stop_reason(exec_row)
            # The ONE terminal gate of this listing.
            #
            # Two verdicts, one rule: the phase verdict and the run's
            # verdict.  :func:`_plan_is_terminal` owns both — and it owns
            # the question of WHICH phase vocabulary applies.  With a
            # verification row only the workflow's own verdict counts
            # (:func:`_workflow_phase_is_terminal`): the run's verdict is
            # about a *process*, and says nothing about a verification
            # loop that is still going.  Without one the full phase
            # vocabulary applies, so a failed plan that carries no
            # verification row stays hidden exactly as before.
            #
            # There is deliberately no second, parallel phase test beside
            # this one: it would answer the same question a second time
            # with the *other* vocabulary — which is exactly how a plan
            # whose verification loop is still going disappeared from the
            # default listing once already.  The redundant parallel clause
            # came back in a merge-conflict resolution (cfba0c53) although
            # the code before it (e5a725d8) never had it.  One gate, one
            # rule.
            if not include_terminal and _plan_is_terminal(
                current_phase,
                persisted_exec_status,
                persisted_stop_reason,
                has_verification=has_verification_row,
            ):
                continue

            # An **explicit bucket**: a phase the listing must not
            # guess — the guess is made from which documents happen to
            # exist on disk, and it does not know the plan-doc review
            # phase, so that phase was labelled ``reviewed`` (a phase
            # that never happened). The bucket is named after the phase,
            # and the phase column is the authority.
            #
            # The set of such phases is ``_EXPLICIT_BUCKET_PHASES`` — the
            # listing's own vocabulary. It is deliberately NOT "the phases
            # that have a stable label" (``plan_state.PHASE_LABELS``): the
            # label table is a **display** vocabulary and it now covers
            # every phase in the vocabulary (task 1), so reading the
            # bucket off it would give every phase a named bucket and
            # silently migrate the listing's vocabulary — a plan in
            # ``executing`` with no execution record behind it would start
            # answering ``status="executing"``, the very phase the
            # execution store refutes below. A plan with NO routing row
            # keeps the guess as its only answer, because there is no
            # recorded phase to bucket by.
            #
            # The bucket is decided LAST (see below): for a phase in that
            # set the phase column is the authority on "where is this
            # plan", so the bucket is named after the phase even if an
            # execution happens to be live — the entry still carries
            # ``pid`` for that.
            explicit_bucket = (
                routing_phase
                if routing_phase in _EXPLICIT_BUCKET_PHASES
                else None
            )

            exec_pid = None
            exec_status = None
            exec_state = _server._execution_state.get(plan_id)
            if isinstance(exec_state, dict):
                exec_status = exec_state.get("status")
                exec_pid = exec_state.get("pid")
            if isinstance(exec_row, dict):
                if exec_status is None:
                    exec_status = exec_row.get("exec_status")
                if exec_pid is None:
                    pid_from_repo = exec_row.get("exec_pid")
                    if isinstance(pid_from_repo, int):
                        exec_pid = pid_from_repo

            # ``executing`` is the one phase in the vocabulary that does
            # not describe a plan's ARTEFACTS — it describes a PROCESS:
            # "the executor is running this plan right now".  So it is the
            # one phase the execution store can refute, and the store is
            # read here for that reason.
            #
            # The routing row can hold such a phase with nothing running
            # behind it.  The way it happens: a plan directory carrying a
            # legacy ``plan_state.json`` is imported once by
            # ``plan_state.PlanState._load_state``, which copies the
            # JSON's ``current_phase`` into ``plan_routing`` verbatim.  A
            # fixture left behind by a test run — or a plan whose executor
            # was killed and whose row was never reconciled — then carries
            # "executing" forever.
            #
            # The listing answered ``status=ready`` (no pid, no execution
            # row) with ``current_phase=executing`` for those: two answers
            # for one plan, and anything that counts ``current_phase`` to
            # answer "how many plans are running?" over-counts by every
            # one of them.
            #
            # A plan the executor never touched cannot be executing, so
            # with no execution record at all the runtime claim is not
            # merely stale — it is impossible, and the phase falls back to
            # the same artifact-derived ``status`` this route already
            # falls back to when a plan has no routing row.  A plan that
            # IS running keeps its phase: the in-memory
            # ``_execution_state`` entry exists from before the phase is
            # stamped, and the persisted row from before the subprocess
            # is spawned.
            #
            # ``verification_running`` is deliberately NOT included: a
            # verification round records its liveness in
            # ``plan_verification`` / ``_verification_state``, not in
            # ``plan_execution``, so "no execution row" says nothing
            # about it.
            #
            # The judgement itself lives in
            # ``plan_status.resolve_phase`` — the single-plan status
            # endpoint calls the SAME function with the same fallback, so
            # the two readers cannot answer differently about one plan.
            current_phase = resolve_phase(
                current_phase,
                execution_recorded=(
                    exec_row is not None or exec_state is not None
                ),
                fallback=status,
            )

            # The second terminal gate: the phase AFTER the runtime claim
            # was refuted.  Same rule as the first one — a plan that
            # carries a verification row is judged by the workflow's
            # verdict alone.
            if not include_terminal and _workflow_phase_is_terminal(
                current_phase, has_verification=has_verification_row
            ):
                continue

            if (
                exec_status == "running"
                and isinstance(exec_pid, int)
                and exec_pid > 0
            ):
                status = "running"
            else:
                exec_pid = None

            # 2026-11-22: 桶由**相位 / 验证行**推出，不再由「目录里有没有
            # tasks.json」猜。
            #
            # 猜出来的桶把**所有**有 ``tasks.json``、执行行又没说 running 的
            # 计划都报成 ``queued`` —— 包括失败的和停止的。线上实测就是一条
            # 已经停下的计划在列表里显示「排队中」（前端 ``phaseLabel`` 把它
            # 翻成中文）。相位列才是「这条计划现在是什么」的权威：桶跟着它走，
            # 启发式只在**没有相位**（空串 / 没有 routing 行）时兜底。
            #
            # 验证行要一起读：修复相位（``verification_repairing``）自己不说是
            # 死是活 —— 它只说「修复任务在等着跑」，是「操作者停过」还是
            # 「修复没跑成」只有验证行知道（见
            # :func:`plan_status.listing_status_bucket`）。
            #
            # 读验证行不许把列表搞挂：读不到就按「没有验证行」算，桶退回
            # 启发式，接口照常 200。
            verification_status = ""
            verification_stop_reason = ""
            try:
                verification_row = verification_by_plan.get(plan_id) or {}
                verification_status = str(
                    verification_row.get("verification_status") or ""
                )
                verification_stop_reason = str(
                    verification_row.get("verification_stop_reason") or ""
                )
            except Exception:  # noqa: BLE001 — 一个列表不许因为一行而 500
                _server.logger.exception(
                    "[plans.list] could not read the verification row "
                    "plan=%s", plan_id,
                )

            phase_bucket = listing_status_bucket(
                current_phase,
                verification_status=verification_status,
                verification_stop_reason=verification_stop_reason,
            )
            if phase_bucket is not None:
                status = phase_bucket
            elif explicit_bucket is not None:
                status = explicit_bucket

            steps_dict = {
                "interview": has_interview,
                "prd": has_prd,
                "review": has_review,
                "arch": has_arch,
                "test": has_test,
                "tasks": has_tasks,
            }

        # Human-readable fields.  For archived plans use the
        # requirement_first_line captured at archive-scan time;
        # for new plans, derive from the on-disk interview.json
        # — the same path the legacy implementation used.
        requirement_text = ""
        created_at_text = ""
        if is_archived:
            requirement_text = str(row.get("requirement_first_line") or "")[:100]
            created_at_text = str(row.get("created_at") or "")
        else:
            interview_data = {}
            if has_interview:
                try:
                    # 2026-09-23: reuse the connection the wrapper
                    # opened. This used to call _open_state_machine()
                    # per plan, inside the loop, and drop the handle —
                    # one leaked SQLite connection per plan with an
                    # interview artifact, on every GET /api/plans.
                    if sm is not None:
                        _, _, _, _, artifact_repo = sm
                        interview_data = artifact_repo.query_interview(plan_id) or {}
                    else:
                        interview_data = {}
                except Exception:
                    interview_data = {}
            requirement_text = str(
                interview_data.get("dimensions", {}).get("goals", "")
            )[:100] if interview_data else ""
            created_at_text = (
                interview_data.get("created_at", "") if interview_data else ""
            )

        flags = (
            {"arch_enabled": False, "test_enabled": False}
            if is_archived
            else {"arch_enabled": False, "test_enabled": False}
        )
        if not is_archived:
            # ``flags`` used to live in ``plan_state.json``; it is
            # now a JSON column on the plan_execution row (see
            # state_machine.repositories.execution_repository).  Read
            # it via the bulk-snapshot already populated above rather
            # than opening the legacy JSON file directly.
            exec_row = execution_by_plan.get(plan_id)
            if isinstance(exec_row, dict):
                row_flags = exec_row.get("flags")
                if isinstance(row_flags, dict):
                    flags = dict(row_flags)
                else:
                    flags = {"arch_enabled": False, "test_enabled": False}
            else:
                flags = {"arch_enabled": False, "test_enabled": False}

        entry: Dict[str, Any] = {
            "id": plan_id,
            "status": status,
            "requirement": requirement_text,
            "created_at": created_at_text,
            "flags": flags,
            "steps": steps_dict,
            "pid": exec_pid,
            "archived": is_archived,
        }
        if is_archived:
            # Archived rows expose only the public identifiers; they
            # MUST NOT carry stage / current_phase / substage /
            # version keys (those are SQLite state-machine semantics
            # that do not apply to archived plans).
            entry["requirement_first_line"] = requirement_text
            # The **display pair** is on every row, though (task 13):
            # an archived plan's phase is the ``archived`` phase — the
            # bucket this row already carries — and its label is
            # 「已归档」.  A row without a label leaves the display
            # surface to guess, which is the failure this contract
            # removes; the state-machine keys stay absent above.
            entry["phase"] = "archived"
            entry["label"] = _phase_label("archived")
        else:
            entry["current_phase"] = current_phase
            # The same stable label the status interface returns, read
            # from the same table — one phase, one label, two endpoints.
            entry["current_phase_label"] = _phase_label(current_phase)
            # The sibling pair the contract names (task 13): ``phase`` —
            # the raw machine value, **unchanged** — and ``label`` — its
            # Chinese label, never empty.  They sit **beside** the
            # existing keys, which stay: the old names are what the
            # current readers use, and the new ones are an addition.
            entry["phase"] = current_phase
            entry["label"] = _phase_label(current_phase)
        if degraded:
            # This row's phase is NOT authoritative: it came from the
            # directory fallback, where no phase could be read and the
            # terminal filter could not be applied.  Say so on the row
            # itself, so the answer cannot be read as "the terminal
            # plans were filtered out".
            entry[LIST_DEGRADED_KEY] = True
            entry[f"{LIST_DEGRADED_KEY}_reason"] = LIST_DEGRADED_REASON
            # The same verdict under the name the execution section
            # already uses, so a consumer that reads one vocabulary
            # finds it either way.
            entry["degraded"] = True
        # Every row carries the provenance of the listing it came from:
        # which data source produced it, and which plans root that
        # source read.
        entry.update(provenance)
        # 产物判定的事实也进条目：**主分支**与**盘上实际存在的产物的相对名**。
        # 共存不是冲突 —— 主分支是 dev（任务优先），计划书是附加产物，两份产物
        # 的相对名都在这里。状态接口给的是同一份判定，两个读者不许对同一条
        # plan 给出两个答案。
        entry["branch"] = artifacts.branch
        entry["artifacts"] = _artifact_names(artifacts)
        plans.append(entry)
    return plans, provenance


def _seed_plan_routing_phase(plan_id: str, phase: str) -> None:
    """Give a plan that has none a ``plan_routing`` row through the authority, holding ``current_phase=phase`` when it creates it.

    Task #3.9: the interview phase is now tracked in
    ``plan_routing`` so the routing table is the single source of
    truth for the current workflow phase. Before this change,
    ``PlanState._load_state`` fell through to ``_default_state`` →
    ``_infer_phase`` and derived the phase from file-existence
    (e.g. ``interview.json`` present ⇒ ``interview_complete``),
    which mis-classified a fresh plan whose first
    ``interviewer.start()`` call had already written
    ``interview.json``.

    The row is written by ``state_authority.ensure_routing_row`` --
    the authority is the only writer of an authority row, because it
    is where the row's version, generation and epoch are decided
    together.  The call asks the question this seed always asked --
    *does this plan have a routing row?* -- and it is safe to ask
    twice: a plan that has no row gets one (at ``version`` 0), and a
    plan that already has one keeps its phase, its version and its
    generation, so a re-run never regresses a plan that has advanced
    past ``phase``.  The authority migrates the database itself, so
    the caller does not have to.

    The write is **create-only**: the row is created when it is
    missing, and when it is already there *not one column* is
    written.  A plan whose row has already advanced past ``phase``
    (e.g. ``prd_review``) is therefore never regressed by a re-run —
    that is what keeps a restart on a live plan safe.  Failures are
    non-fatal — the legacy file fallback still works.

    The repo + connection follow the same resolution as the rest
    of the server (see ``_state_db_path``): ``PDT_STATE_DB_PATH``
    env override first, then the canonical repo-root ``state.db``.
    """
    try:
        import state_authority

        state_authority.ensure_routing_row(
            plan_id,
            phase,
            state_authority.Actor(role="route", pid=os.getpid()),
            db_path=_server._state_db_path(),
        )
    except Exception as exc:  # noqa: BLE001
        # Non-fatal: legacy file fallback still works. Log via the
        # server logger so an operator can diagnose persistent
        # SQLite failures (e.g. migration schema drift).
        _server.logger.warning(
            "_seed_plan_routing_phase(%s, %s) failed: %s",
            plan_id, phase, exc,
        )


def _pending_decisions_block(plan_id: str) -> Dict[str, Any]:
    """The plan's outstanding human decisions.

    This is the block the three projections that answer "how is this
    plan doing" carry: the plan summary, the execution progress and
    the verification progress.  They share it so a consumer that has
    learned to read one has learned to read the other two — a plan
    waiting for a human has to look the same wherever it is looked
    at.

    Only ``pending`` decisions are listed.  An answered, defaulted or
    unroutable decision is settled: it is history, not work, and
    listing it would send the operator to answer a question nobody is
    waiting for any more.

    A decision table that cannot be read degrades to an empty block
    rather than a 500.  These endpoints answer "how is this plan
    doing", and a locked or missing decision table must not turn that
    question into a failed request — the honest answer is "nothing is
    outstanding", and the log says what actually happened.
    """
    try:
        from hitl.service import list_decisions

        decisions = list_decisions(plan_id, "pending")
    except Exception as exc:  # noqa: BLE001
        # Deliberately broad: the import, the database and the row
        # decoder can each fail, and none of them is a reason to
        # refuse the whole projection.
        _server.logger.warning(
            "pending_decisions_read_failed plan=%s: %s", plan_id, exc,
        )
        return {"count": 0, "items": []}

    items = [
        {
            "decision_id": decision.decision_id,
            "question": decision.question,
            "source": decision.source,
            "created_at": decision.created_at,
        }
        for decision in decisions
    ]
    return {"count": len(items), "items": items}


@router.get("/api/plan/{plan_id}/summary")
def get_plan_summary(request: Request, plan_id: str):
    """Aggregated plan summary — route wrapper owning the DB handle.

    The payload is built by :func:`_get_plan_summary_body`, which
    receives an already-open state-machine handle. Splitting them lets
    the connection be released in a ``finally`` even though the body
    has a single terminal ``return`` deep inside its own branches.
    """
    sm = _server._open_state_machine(request)
    try:
        return _get_plan_summary_body(request, plan_id, sm)
    finally:
        _server._close_state_machine(sm)


def _normalize_summary_verification_status(raw_status: Any) -> str:
    """Map an orchestrator status onto the public status set.

    The table is :data:`server._VERIFICATION_STATUS_NORMALIZATION` — the
    same one ``routes.verification._normalize_verification_status`` uses
    for ``GET /api/verification/{id}/status``.  Both endpoints read the
    same row, so both must speak the same vocabulary.

    An unrecognised value is returned **verbatim**: it is a value this
    code does not understand, and reporting it as ``not_started`` would
    claim a plan never ran a verification round when the table says
    otherwise.
    """
    if not raw_status:
        return "not_started"
    return _server._VERIFICATION_STATUS_NORMALIZATION.get(raw_status, raw_status)


def _summary_current_phase(routing_repo: Any, plan_id: str) -> Optional[str]:
    """The plan's current phase, read from ``plan_routing``.

    Read from the routing repository (not from the already-loaded
    ``state``) so the summary and ``/api/verification/{id}/status``
    consult the same row for the same answer.
    """
    if routing_repo is None:
        return None
    try:
        route = routing_repo.current(plan_id)
    except Exception:  # noqa: BLE001 — an unreadable row is "no phase"
        return None
    if not isinstance(route, dict):
        return None
    return route.get("current_phase")


def _authoritative_verification_block(
    plan_id: str,
    routing_repo: Any,
    verification_repo: Any,
    state: Dict[str, Any],
) -> Dict[str, Any]:
    """The ``state.verification`` block, sourced from ``plan_verification``.

    2026-11-04: the summary reported ``plan_routing.verification`` — a
    *mirror* column the verification loop used to write on its way past.
    The authoritative record is the ``plan_verification`` row, the same
    table ``GET /api/verification/{id}/status`` reads.  The two had
    drifted apart on live plans (two plans reported a verdict the
    authoritative table contradicted), so the summary answered "how did
    verification go?" with a value nobody else agreed with.

    The four lifecycle keys (``status`` / ``round`` / ``max_rounds`` /
    ``stop_reason``) are replaced by the row's values.  Everything else
    in the block is carried over untouched — in particular the frozen
    ``baseline`` / ``baseline_doc_sha256``, which the modules deciding
    whether a plan may enter verification read from there.

    A plan that has no ``plan_verification`` row has never run a
    round, and says so with the documented defaults.  A plan whose phase
    is ``verification_running`` IS running, even when the row has not
    been stamped yet — the same rule the status endpoint applies.
    """
    # Copy first: the baseline keys live in the same dict and must
    # survive the override of the four lifecycle keys.
    block = dict(state.get("verification") or {})

    record: Optional[Dict[str, Any]] = None
    if verification_repo is not None:
        try:
            record = verification_repo.current(plan_id)
        except Exception:  # noqa: BLE001 — an unreadable row is "no row"
            record = None

    if record is None:
        status = "not_started"
        round_n = 0
        max_rounds = _server.DEFAULT_MAX_VERIFICATION_ROUNDS
        stop_reason: Optional[str] = None
    else:
        status = _normalize_summary_verification_status(
            record.get("verification_status")
        )
        round_n = record.get("round", 0)
        max_rounds = record.get(
            "max_rounds", _server.DEFAULT_MAX_VERIFICATION_ROUNDS,
        )
        stop_reason = record.get("verification_stop_reason")

    if _summary_current_phase(routing_repo, plan_id) == "verification_running":
        status = "running"

    block["status"] = status
    block["round"] = round_n
    block["max_rounds"] = max_rounds
    block["stop_reason"] = stop_reason
    return block


def _get_plan_summary_body(
    request: Request, plan_id: str, sm: Optional[Tuple[Any, ...]],
) -> Dict[str, Any]:
    """Aggregated plan summary for AI agents — state, flags, available docs, task counts.

    Reads
    -----
    * :class:`PlanState`  — current state-machine JSON snapshot
      (kept for the ``state`` key, which is a fat object beyond
      what the four repositories cover — verification sub-state,
      completed_phases, etc.).
    * :class:`ArtifactRepository.list_for_plan` — the new
      ``artifacts`` manifest; replaces the implicit "does the file
      exist?" check that used to live in the ``docs`` block.
    * :class:`ExecutionRepository.summary` — execution metadata
      (status, project_dir, pid, ...) sourced from plan_execution.

    Architecture decision point 5: no in-memory aggregation facade.
    Each value the response carries is sourced from a repository
    or kept on disk intentionally (legacy JSON fields that the
    state-machine refactor has not yet ingested).
    """
    plan_dir = _server._plan_dir(plan_id)
    if not plan_dir.exists():
        raise HTTPException(404, "Plan not found")

    state = _server.PlanState(plan_dir).get_state()

    docs = {
        "interview": (plan_dir / "interview.json").exists(),
        "prd": (plan_dir / "prd.md").exists() or (plan_dir / "prd.json").exists(),
        "arch": (plan_dir / "arch-design.md").exists(),
        "test": (plan_dir / "test-design.md").exists(),
        "tasks": (plan_dir / "tasks.json").exists(),
    }

    task_counts = {"total": 0, "completed": 0, "failed": 0, "pending": 0, "in_progress": 0}
    tasks_file = plan_dir / "tasks.json"
    if tasks_file.exists():
        try:
            data = json.loads(tasks_file.read_text())
            tasks = data.get("tasks", [])
            # Track the original disk count so we can decide whether
            # to extend ``total`` later when orphans are appended (see
            # the 2026-09-10 v4 follow-up hydrate step below).  If
            # hydrate is skipped (no runtime DB), the original
            # ``len(tasks)`` is still the right total.
            disk_task_count = len(tasks)
            task_counts["total"] = disk_task_count

            # Overlay SQLite runtime state onto each task before counting.
            # Without this overlay, task counts reflect the static
            # tasks.json (all status=None / pending) and Telegram
            # progress cards show "进行中 0  待执行 50" even when 43
            # tasks have actually completed.  Mirrors the runtime
            # overlay applied in /api/execution/{id}/progress below.
            try:
                from state_machine.db.connection import open as open_db
                from state_machine.db.schema import migrate
                from state_machine.repositories.plan_task_repository import (
                    PlanTaskRepository,
                )

                runtime_conn = open_db(_server._state_db_path())
                try:
                    migrate(runtime_conn)
                    repo = PlanTaskRepository(runtime_conn)
                    runtime = repo.load_all(plan_id)
                    # 2026-09-10 (v4 follow-up): hydrate DB-only orphan
                    # rows so the summary / Feishu card see the same
                    # task set the dispatcher does. Without this step,
                    # ``plan_tasks`` carries 79 rows but ``tasks.json``
                    # only carries 63 (v3 → v4 R3-1 race stripped
                    # static fields from 16 rows before the executor
                    # re-saved ``tasks.json``). The agent's hot path
                    # already does this via ``agent.py:_load_tasks``
                    # orphan reconcile; mirror that here so the
                    # summary endpoint doesn't lie about progress.
                    disk_ids = {t.get("id") for t in tasks if isinstance(t, dict)}
                    _TERMINAL = EXECUTOR_TERMINAL_TASK_STATUSES
                    for tid, rt in runtime.items():
                        if tid in disk_ids:
                            continue
                        status = rt.get("status") or "pending"
                        if status in _TERMINAL:
                            # Already-finished orphan — count it but
                            # don't surface a placeholder (the
                            # dispatcher never re-runs terminal rows).
                            # 2026-09-12 plan v14 follow-up: also pull
                            # the real title so the failure card shows
                            # which task failed, not the bare id.
                            _orphan_rt_term = rt  # alias for symmetry
                            _real_title_term = (
                                _orphan_rt_term.get("title")
                                or _orphan_rt_term.get("description")
                                or ""
                            ).strip()
                            tasks.append({
                                "id": tid,
                                "title": _real_title_term or f"Task {tid} (DB-only)",
                                "status": status,
                                # 2026-09-14: copy failure_reason /
                                # end_ts through so the card's "❌
                                # 失败任务详情" section can render the
                                # real reason instead of "未知原因".
                                # The progress-endpoint hydrate
                                # (db_orphan_terminal, ~server.py:8240)
                                # already carries these fields; the
                                # summary hydrate had drifted and
                                # dropped them.
                                "failure_reason": rt.get("failure_reason"),
                                "end_ts": rt.get("end_ts"),
                                "_origin": "db_orphan_terminal",
                            })
                            continue
                        # Non-terminal orphan — surface as a
                        # placeholder so the Feishu progress bar
                        # reflects the work the dispatcher will
                        # actually pick up. Prefer the runtime row's
                        # title over the placeholder so the operator
                        # sees the real task identity (2026-09-12).
                        _real_title = (rt.get("title") or rt.get("description") or "").strip()
                        tasks.append({
                            "id": tid,
                            "title": _real_title or f"Task {tid} (DB-only)",
                            "description": (
                                rt.get("description")
                                or f"recovered from plan_tasks DB (no static "
                                   f"fields on disk; status={status!r}; see "
                                   f"plan_tasks row for the real task identity)"
                            ),
                            "status": status,
                            "updated_time": rt.get("end_ts"),
                            "_origin": "db_orphan",
                        })
                    for t in tasks:
                        if not isinstance(t, dict):
                            continue
                        # Only overlay disk-originated tasks — the
                        # placeholders we just appended already carry
                        # the right status.
                        if t.get("_origin") in ("db_orphan", "db_orphan_terminal"):
                            continue
                        rt = runtime.get(t.get("id"))
                        if not rt:
                            continue
                        if "status" in rt:
                            t["status"] = rt["status"]
                finally:
                    runtime_conn.close()
            except (sqlite3.OperationalError, OSError):
                # State-machine not on disk yet — tasks.json carries
                # the runtime fields directly (legacy / pre-migration).
                pass

            for t in tasks:
                st = t.get("status", "pending")
                if st in task_counts:
                    task_counts[st] += 1

            # 2026-09-10 v4 follow-up: re-sync ``total`` so the
            # progress bar reflects the *hydrated* task set, not just
            # disk.  Without this, a plan whose DB has 16 orphans
            # would show ``total=63`` while ``completed=75`` —
            # i.e. "完成 119%".  After hydrate, ``len(tasks)`` includes
            # every disk row + every DB-only orphan we appended above.
            task_counts["total"] = len(tasks)

        except Exception:
            pass

    project_dir = _server._get_project_dir(plan_id)
    exec_status = "not_started"
    started_at = None
    ended_at = None
    stop_reason = None
    sync_targets = None
    pid = None
    s = _server._execution_state.get(plan_id)
    if s:
        exec_status = s.get("status", "not_started")
        started_at = s.get("started_at")
        ended_at = s.get("ended_at")
        stop_reason = s.get("stop_reason")
        sync_targets = s.get("sync_targets")
        pid = s.get("pid")
    # ``sync_targets`` lives in the in-memory ``_execution_state`` dict
    # (it is a runtime-only field, not persisted to SQLite).  The
    # legacy ``execution.json`` fallback was removed because writes
    # already flow through ``_execution_state``; on cross-restart,
    # ``sync_targets`` defaults to ``None`` (the executor re-syncs it
    # the first time it touches the per-plan record).

    # ---- state-machine enrichment ----
    # The handle arrives from get_plan_summary, which closes it.
    artifacts_manifest: List[Dict[str, Any]] = []
    execution_row_from_sm: Optional[Dict[str, Any]] = None
    routing_phase: Optional[str] = None
    if sm is not None:
        _, routing_repo, execution_repo, _verification_repo, artifact_repo = sm
        try:
            artifacts_manifest = artifact_repo.list_for_plan(plan_id)
        except Exception:
            artifacts_manifest = []
        try:
            execution_row_from_sm = execution_repo.summary(plan_id)
        except Exception:
            execution_row_from_sm = None
        # The workflow's answer about this plan — read on the same handle
        # as the execution row, so the status shown below can be
        # reconciled against it.
        try:
            routing_row = routing_repo.current(plan_id)
            if isinstance(routing_row, dict):
                routing_phase = str(
                    routing_row.get("current_phase") or ""
                ).strip() or None
        except Exception:
            routing_phase = None

        # 2026-11-04: the verification block is owned by
        # ``plan_verification`` — the table ``/api/verification/{id}/
        # status`` reads — not by the ``plan_routing.verification``
        # mirror column.  The two had drifted apart on live plans, so
        # the summary reported a verdict the authoritative table
        # contradicted.  The keys do not change, so
        # the consumers (feishu_notifier / cards) need no change; they
        # just start reading the authoritative value.
        #
        # Without a state machine (``sm is None``) there is nothing to
        # read the authoritative value from, so the plan state's own
        # value stands — no key added, none dropped.
        state["verification"] = _authoritative_verification_block(
            plan_id=plan_id,
            routing_repo=routing_repo,
            verification_repo=_verification_repo,
            state=state,
        )

        # When the state-machine has a row for this plan, it is
        # authoritative for ``exec_status`` / ``pid`` / ``project_dir``
        # etc. — replacing the legacy direct read of execution.json.
        if isinstance(execution_row_from_sm, dict):
            if execution_row_from_sm.get("exec_status") and not s:
                exec_status = execution_row_from_sm["exec_status"]
            if execution_row_from_sm.get("exec_pid") and not pid:
                pid = execution_row_from_sm["exec_pid"]
            if (
                execution_row_from_sm.get("project_dir")
                and project_dir is None
            ):
                project_dir = Path(execution_row_from_sm["project_dir"])
            # 2026-09-13: fill started_at / stop_reason from the row too
            # when there is no in-memory record (post-restart readback).
            # Without this, /summary reported None for both on every plan
            # whose execution was not live in memory — the plan card then
            # showed blank status fields after an backend server restart.
            if not s:
                if started_at is None:
                    started_at = execution_row_from_sm.get("started_at")
                if stop_reason is None:
                    stop_reason = execution_row_from_sm.get("stop_reason")

    # The status shown is reconciled against the WORKFLOW's answer before
    # it leaves this handler: the execution row records the LAST run, and
    # a plan that finished keeps the verdict of a run that was interrupted
    # long before it finished.  Showing that verdict is how a completed
    # plan reads as "failed" here.  See
    # ``plan_status.normalize_exec_status``.
    exec_status = normalize_exec_status(routing_phase, exec_status)

    return {
        "plan_id": plan_id,
        "state": state,
        "review_rounds": state.get("review_rounds", {"prd": 0, "arch": 0, "test": 0}),
        "docs": docs,
        "tasks": task_counts,
        "execution": {
            "status": exec_status,
            "project_dir": str(project_dir) if project_dir else None,
            "started_at": started_at,
            "ended_at": ended_at,
            "pid": pid,
            "stop_reason": stop_reason,
            "sync_targets": sync_targets,
        },
        "artifacts": artifacts_manifest,
        # The decisions that are still waiting for a human.  The same
        # block the two progress projections carry, so a consumer that
        # polls any of the three reads the same shape.  Always present
        # — an empty block means "nothing is outstanding", which is an
        # answer, not a missing key.
        "pending_decisions": _pending_decisions_block(plan_id),
        # Compact per-plan LLM usage (2026-09-21). Cached report only —
        # /summary is polled frequently, and re-aggregating would take a
        # CC Switch DB snapshot on every poll. Full report:
        # GET /api/plan/{plan_id}/usage
        "usage": _server._usage_summary_block(plan_id),
    }


@router.get("/api/plan/{plan_id}/usage")
def get_plan_usage(plan_id: str, refresh: bool = False):
    """Per-plan LLM usage, aggregated from CC Switch's own ledger.

    Answers "what did this plan actually cost" — new input / output /
    cache-read / cache-creation tokens plus the billed USD, broken down
    by ledger source, provider, model, scene, task and day, with a
    cross-check against the backend's own first-hand accounting.

    Query params
    ------------
    ``refresh=true``
        Re-aggregate before answering. Otherwise the persisted
        ``plans/<id>/usage_report.json`` is returned when present, and
        the report is computed on demand when it is not (so the endpoint
        is useful before the first execution finishes).
    """
    if not _server._plan_dir(plan_id).exists():
        raise HTTPException(404, "Plan not found")
    if refresh:
        _server._refresh_usage_report(plan_id, block=True)
    report = _server._read_cached_usage_report(plan_id)
    if report is None:
        try:
            report = _server.plan_usage.build_usage_report(plan_id)
        except Exception as exc:
            _server.logger.warning("usage_report_build_failed plan=%s", plan_id,
                           exc_info=True)
            raise HTTPException(
                503, f"usage report unavailable for {plan_id}: {exc}"
            )
    return report


@router.get("/api/plan/{plan_id}/tasks")
def get_plan_tasks(plan_id: str):
    """Return a summary of the plan's tasks with lifecycle counts."""
    plan_dir = _server._plan_dir(plan_id)
    if not plan_dir.exists():
        raise HTTPException(404, "Plan not found")

    tasks_file = plan_dir / "tasks.json"
    tasks: list = []
    if tasks_file.exists():
        data = json.loads(tasks_file.read_text())
        if isinstance(data, dict):
            tasks = data.get("tasks", [])
        elif isinstance(data, list):
            tasks = data

    # SQLite runtime overlay so per-task ``status`` reflects what the
    # executor wrote, not the static tasks.json.  See the matching
    # overlay above in get_plan_summary for the rationale.
    try:
        from state_machine.db.connection import open as open_db
        from state_machine.db.schema import migrate
        from state_machine.repositories.plan_task_repository import (
            PlanTaskRepository,
        )

        runtime_conn = open_db(_server._state_db_path())
        try:
            migrate(runtime_conn)
            runtime = PlanTaskRepository(runtime_conn).load_all(plan_id)
            for t in tasks:
                if not isinstance(t, dict):
                    continue
                rt = runtime.get(t.get("id"))
                if not rt:
                    continue
                if "status" in rt:
                    t["status"] = rt["status"]
        finally:
            runtime_conn.close()
    except (sqlite3.OperationalError, OSError):
        pass

    summary = {
        "total": len(tasks),
        "completed": 0,
        "failed": 0,
        "pending": 0,
        "in_progress": 0,
    }
    for task in tasks:
        if isinstance(task, dict):
            status = task.get("status")
            if status in summary:
                summary[status] += 1

    return {"plan_id": plan_id, "tasks": summary}


# ---------------------------------------------------------------------------
# 框架修复条目：受守卫的删除（dismiss）
# ---------------------------------------------------------------------------
#
# 调度页的框架修复分区要给出一个「删除 / 忽略」动作。这里是它的受守卫
# 形态：**还有修复计划在跑、或者修复 PR 还占着某个仓库的合并槽的条目删
# 不了** —— 删掉它等于把还在飞的工作藏起来，而所有等着这个修复的计划会
# 继续挂着，且没有人再看着它们。所以「拒绝」是默认，「删除」是例外。
#
# 删除要落两处，两处都不能少：
#
# * 计划的 ``framework_fix`` 块 —— 条目住在那里。块里保留读模型需要的
#   事实（``fingerprint``、修复计划号），多出删除记录，并**释放挂起**：
#   这个计划不再等这个缺陷了。
# * 只追加的审计链 —— 一条 ``framework_fix_dismissed`` 事件，带着原因。
#   审计链活得比写下它的那次进程久，所以「为什么删的」在块没了之后仍然
#   答得出来。

#: 删除在审计链上留下的事件类型。
FRAMEWORK_FIX_DISMISSED_EVENT = "framework_fix_dismissed"

#: 拒绝删除时的错误码。
FRAMEWORK_FIX_ACTIVE_ERROR = "framework_fix_active"

#: 没带原因时的错误码 —— 没人能解释的删除不是删除。
FRAMEWORK_FIX_MISSING_REASON_ERROR = "missing_reason"

#: 计划不存在时的错误码。
FRAMEWORK_FIX_PLAN_NOT_FOUND_ERROR = "plan_not_found"

#: 状态库没跑框架修复迁移时的错误码 —— 没人能说出正在修什么，那就谁都
#: 不许删。
FRAMEWORK_FIX_UNAVAILABLE_ERROR = "framework_fix_registry_unavailable"


def _optional_text(value: Any) -> Optional[str]:
    """A non-empty string, or ``None``."""
    if isinstance(value, str) and value.strip():
        return value.strip()
    return None


def _framework_fix_registry() -> Optional[Any]:
    """The framework-fix registry, or ``None`` when there is none to talk to.

    The registry refuses to create its own schema, so a state database
    that never ran the framework-fix migration has no registry at all.
    The endpoint says so (503) instead of pretending the lane is
    empty: "there is nothing to dismiss" and "we cannot tell what is
    being worked on" are two different answers, and only one of them is
    safe to act on.
    """
    from framework_fix.registry import FrameworkFixRegistry

    try:
        return FrameworkFixRegistry()
    except Exception:  # noqa: BLE001
        # SchemaNotMigratedError (the migration never ran) or a database
        # that cannot be opened — both mean "there is no registry to
        # ask", and both are the caller's 503.
        return None


def _routing_row_exists(plan_id: str) -> bool:
    """Does this plan have a ``plan_routing`` row?

    A read and nothing else — no migration, no row creation.  The
    answer decides whether the dismissal may be written into the plan's
    framework-fix block: the block lives in that row, and writing one
    for a plan that has no row would plant a row nobody asked for.
    """
    from state_machine.db.connection import open as open_db

    try:
        conn = open_db(_server._state_db_path())
    except Exception:  # noqa: BLE001
        return False
    try:
        row = conn.execute(
            "SELECT 1 FROM plan_routing WHERE plan_id = ?", (plan_id,)
        ).fetchone()
    except sqlite3.Error:
        return False
    finally:
        conn.close()
    return row is not None


def _entry_fingerprint(
    registry: Any, plan_id: str, block: Dict[str, Any]
) -> Optional[str]:
    """Which defect is this plan's framework-fix entry about?

    Two ways to name a defect.  A held business plan names it in its
    block (``fingerprint``).  A repair plan does not hold anything — it
    *is* the repair — so its entry is the defect the registry says it
    is repairing (the registry row carries ``fix_plan_id``).  The block
    is asked first and the registry second: a block can be missing for
    reasons that have nothing to do with what kind of plan this is.
    """
    named = _optional_text(block.get("fingerprint"))
    if named:
        return named
    try:
        rows = registry.list_registry()
    except (sqlite3.Error, ValueError):
        return None
    for row in rows:
        if str(row.get("fix_plan_id") or "") != plan_id:
            continue
        candidate = _optional_text(row.get("fingerprint"))
        if candidate:
            return candidate
    return None


def _defect_is_open(registry: Any, fingerprint: Optional[str]) -> bool:
    """Is somebody still repairing this defect?

    ``open`` (and its synonym ``active``) means the repair is in
    flight; ``reopened`` means the defect came back and is being
    repaired again.  Both are work that is in flight.  A status word
    outside the closed set is **not** read as "not open": it means the
    data is broken, and broken data is not evidence that the repair
    finished — so the dismissal is refused and an operator can look at
    it.
    """
    if not fingerprint:
        return False
    from framework_fix.registry import (
        REGISTRY_STATUS_OPEN,
        REGISTRY_STATUS_REOPENED,
        normalize_status,
    )

    try:
        row = registry.lookup(fingerprint)
    except (sqlite3.Error, ValueError):
        return True
    if row is None:
        return False
    try:
        status = normalize_status(row.get("status"))
    except ValueError:
        return True
    return status in (REGISTRY_STATUS_OPEN, REGISTRY_STATUS_REOPENED)


def _merge_lease_holders(plan_id: str, fix_plan_id: Optional[str]) -> List[str]:
    """Which of these plans still hold a repository's merge slot?

    A lease row means a repair PR for that repository is open and has
    not been merged yet — the repair is still in flight, so the entry
    must not be dismissed.  The lease is held by the **repair** plan:
    for a repair plan that is the plan itself, for a held business plan
    it is the plan it waits on.
    """
    from state_machine.db.connection import open as open_db

    try:
        conn = open_db(_server._state_db_path())
    except Exception:  # noqa: BLE001
        return []
    try:
        rows = conn.execute(
            "SELECT fix_plan_id FROM framework_fix_merge_lease "
            "WHERE fix_plan_id = ? OR fix_plan_id = ?",
            (plan_id, fix_plan_id or ""),
        ).fetchall()
    except sqlite3.Error:
        return []
    finally:
        conn.close()
    return [str(row[0]) for row in rows]


def _dismissal_recorded(plan_id: str, fingerprint: Optional[str]) -> bool:
    """Has this plan's entry already been dismissed?

    Two records of the same fact: the plan's block (where the entry
    lives) and the append-only audit chain (where the dismissal was
    written down).  A plan without a routing row has no block, so the
    chain is the only place that can answer — and the chain is exactly
    the place that must answer, because the chain is what outlives the
    process that dismissed the entry.
    """
    from state_machine.db.connection import open as open_db

    try:
        conn = open_db(_server._state_db_path())
    except Exception:  # noqa: BLE001
        return False
    try:
        rows = conn.execute(
            "SELECT payload_json FROM framework_fix_event "
            "WHERE event_type = ? AND (fingerprint = ? OR fingerprint IS NULL)",
            (FRAMEWORK_FIX_DISMISSED_EVENT, fingerprint or ""),
        ).fetchall()
    except sqlite3.Error:
        return False
    finally:
        conn.close()
    for row in rows:
        try:
            payload = json.loads(row[0]) if row[0] else {}
        except (TypeError, ValueError):
            continue
        if isinstance(payload, dict) and payload.get("plan_id") == plan_id:
            return True
    return False


def _attached_plan_ids(registry: Any, fingerprint: Optional[str]) -> List[str]:
    """The plans that are waiting on this defect's repair.

    They are recorded in the dismissal event, not because the dismissal
    is theirs to make, but because "who was still waiting when this was
    dismissed" is a fact the audit chain should hold.
    """
    if not fingerprint:
        return []
    try:
        rows = registry.list_attach(fingerprint)
    except (sqlite3.Error, ValueError):
        return []
    seen: List[str] = []
    for row in rows:
        plan_id = _optional_text(row.get("plan_id"))
        if plan_id and plan_id not in seen:
            seen.append(plan_id)
    return sorted(seen)


def _record_dismissal(
    plan_id: str,
    block: Dict[str, Any],
    reason: str,
    fingerprint: Optional[str],
    fix_plan_id: Optional[str],
    registry: Any,
) -> None:
    """Write the dismissal down.

    The block goes through the production writer
    (``plan_state._write_routing_framework_fix``) so the column is
    encoded the way every other writer encodes it — and it is written
    *additively*: the block keeps the facts the read model needs, and
    only the four keys this dismissal is about change.  The writer is
    a private helper on purpose: ``PlanState``'s public block API can
    enter a block and clear one, but it cannot record "this entry was
    dismissed, and here is why".

    A plan with no routing row gets no block: writing one would plant
    a row nobody asked for — the audit chain is the record in that
    case.
    """
    from plan_state import _write_routing_framework_fix

    if _routing_row_exists(plan_id):
        updated = dict(block)
        updated["dismissed"] = True
        updated["dismiss_reason"] = reason
        updated["dismissed_at"] = datetime.now(timezone.utc).isoformat()
        # The hold is released: the plan is not waiting on this defect
        # any more.  Everything else the block says stays as it is.
        updated["hold"] = False
        _write_routing_framework_fix(plan_id, updated)

    registry.append_event(
        FRAMEWORK_FIX_DISMISSED_EVENT,
        {
            "plan_id": plan_id,
            "reason": reason,
            "fingerprint": fingerprint,
            "fix_plan_id": fix_plan_id,
            "attached_plans": _attached_plan_ids(registry, fingerprint),
        },
        fingerprint=fingerprint,
        fix_plan_id=fix_plan_id,
    )


@router.post("/api/plan/{plan_id}/framework-fix/dismiss")
def dismiss_framework_fix_entry(
    plan_id: str,
    payload: Optional[Dict[str, Any]] = Body(default=None),
) -> Any:
    """Dismiss this plan's framework-fix entry — guarded.

    Answers
    -------
    * **200** ``{"dismissed": true}`` — the entry is dismissed: the
      plan's framework-fix block records it and releases the hold, and
      the audit chain carries one ``framework_fix_dismissed`` event
      with the reason.  Dismissing twice is the same as dismissing
      once — the second call answers 200 and writes nothing.
    * **400** ``{"error": "missing_reason"}`` — no reason.  A
      dismissal nobody can explain is not a dismissal.
    * **404** ``{"error": "plan_not_found"}`` — no such plan.
    * **409** ``{"error": "framework_fix_active", "fingerprint": ...}``
      — the defect is still being repaired, or a repair PR still holds
      the repository's merge slot.  Nothing is dismissed: the entry
      stays exactly as it was, and the plans waiting on that repair
      stay blocked with somebody still looking after them.
    * **503** ``{"error": "framework_fix_registry_unavailable"}`` — the
      state database has not run the framework-fix migration, so nobody
      can tell what is being worked on.
    """
    reason = payload.get("reason") if isinstance(payload, dict) else None
    reason = _optional_text(reason)
    if reason is None:
        return JSONResponse(
            status_code=400,
            content={"error": FRAMEWORK_FIX_MISSING_REASON_ERROR},
        )

    plan_dir = _server._plan_dir(plan_id)
    if not plan_dir.exists() and not _routing_row_exists(plan_id):
        return JSONResponse(
            status_code=404,
            content={"error": FRAMEWORK_FIX_PLAN_NOT_FOUND_ERROR},
        )

    registry = _framework_fix_registry()
    if registry is None:
        return JSONResponse(
            status_code=503,
            content={"error": FRAMEWORK_FIX_UNAVAILABLE_ERROR},
        )

    from plan_state import PlanState

    plan_state = PlanState(plan_dir)
    kind = plan_state.get_plan_kind()
    block = plan_state.get_framework_fix()

    # The repair plan that owns the entry: a repair plan owns itself, a
    # held business plan owns the plan that is repairing its defect.
    fix_plan_id = (
        plan_id if kind == "framework_fix"
        else (_optional_text(block.get("fix_plan_id")) or plan_id)
    )

    fingerprint = _entry_fingerprint(registry, plan_id, block)

    # Already dismissed → the same answer, and no second event.
    if block.get("dismissed") is True or _dismissal_recorded(
        plan_id, fingerprint
    ):
        return {"dismissed": True}

    # Guard one: the defect is still being repaired.
    if _defect_is_open(registry, fingerprint):
        return JSONResponse(
            status_code=409,
            content={
                "error": FRAMEWORK_FIX_ACTIVE_ERROR,
                "fingerprint": fingerprint,
            },
        )

    # Guard two: a repair PR still holds the repository's merge slot.
    holders = _merge_lease_holders(plan_id, fix_plan_id)
    if holders:
        return JSONResponse(
            status_code=409,
            content={
                "error": FRAMEWORK_FIX_ACTIVE_ERROR,
                "fingerprint": fingerprint,
            },
        )

    _record_dismissal(
        plan_id, block, reason, fingerprint, fix_plan_id, registry
    )

    return {"dismissed": True}

