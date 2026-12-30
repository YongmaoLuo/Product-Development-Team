"""判定（Phase 3）结论的**持久记录** —— 「最新最终判定」的 sidecar。

问题
----
``plan_verification.verdicts`` 里存的是 **Phase 2 执行器的原始裁决**，而
操作者看到的「这一轮到底过了几个、失败几个」是 **Phase 3 判定之后**的结论。
两者本来会漂：判定层把一条 FAILED 翻成 PASSED、把一条 PASSED 降成 PARTIAL，
而读侧 ``/api/verification/{id}/progress`` 的三个终态桶只从裁决表派生 ——
于是卡片上写着「失败 12」，判定结论明明是「失败 5 + 部分 3」。

2026-12-30 现场（132 个验证点的第 1 轮）：判定
结论是 PASSED 103 / FAILED 5 / PARTIAL 3 / SKIPPED 4 / UNKNOWN 17，而进度
接口仍然回答 99 / 12 / 21。

为什么不能只靠 ``verification_report.json``
-----------------------------------------
那份报告**不是**判定的家：判定结果只写进它，而它是**会被覆盖**的 ——
  * 一轮被 base-drift 拦下时，它被写成 ``overall_status: BLOCKED`` +
    ``verification_results: []``（空轮）；
  * 新一轮开工时，``snapshot_round_results`` + ``clear_round_results`` 把
    顶层的 ``verification_results`` 清空。
两种覆盖都会把判定结论**抹掉**，所以判定结论必须落在一处**不会被空轮覆盖**
的地方 —— 就是本模块写的这个 sidecar。

本模块的三个职责
----------------
1. **写**：``write_judged_results`` 把这一轮的判定结论原子地落到
   ``plans/{id}/verification_judged_results.json``；
2. **读**：``read_judged_results`` 把它读回来（读不出来就是「没有判定」，
   不是「判定为空」）；
3. **映射**：``bucket_for_judged_status`` 把判定状态映射到**终态桶**。

映射为什么不直接改 ``verification_buckets.bucket_for_status``
--------------------------------------------------------------
``bucket_for_status`` 是**写侧与读侧共用**的唯一规则（执行器的
``_backfill_index_lists_from_verdicts`` 也走它）。给它加上 ``PARTIAL`` 会
连带改变**写侧**的索引回填语义 —— 那是另一件事，本模块不碰。判定状态到
终态桶的映射因此放在**这一层**：共用的状态（PASSED / FAILED / BLOCKED /
SKIPPED / UNKNOWN / DEFERRED / INCONCLUSIVE）仍然走那一份规则，只有
``PARTIAL``（判定层自己的词）在这一层落地。

判定状态 → 终态桶
-----------------
====================  ==========================================
判定状态               桶
====================  ==========================================
``PASSED``            completed
``FAILED``            failed
``PARTIAL``           failed（与 FAILED 同等）
``BLOCKED``           failed
``SKIPPED``           skipped
``UNKNOWN``           不进任何终态桶（留在 pending）
``DEFERRED``          不进任何终态桶（留在 pending）
``INCONCLUSIVE``      不进任何终态桶（留在 pending）
====================  ==========================================

``PARTIAL`` 与 ``FAILED`` 同等的理由：orchestrator 把 PARTIAL 当**失败**
种修复任务（``verification_orchestrator`` 的修复任务生成读的是同一份判定
结论）。把 PARTIAL 放进完成桶 = 一条要修的判据被记成「过了」。
"""

from __future__ import annotations

import json
import logging
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Mapping, Optional

from utils.atomic_io import atomic_write_json
from verification_buckets import (
    BUCKET_COMPLETED,
    BUCKET_DEFERRED,
    BUCKET_FAILED,
    BUCKET_SKIPPED,
    bucket_for_status,
)

logger = logging.getLogger(__name__)

#: sidecar 的文件名（落在计划自己的目录里）。
#:
#: 名字里带 ``judged`` 而不是 ``report``：它**不是**报告 —— 报告会被空轮
#: 覆盖，这份不会被（见模块 docstring）。
JUDGED_RESULTS_FILENAME = "verification_judged_results.json"

#: sidecar 的格式版本。读不懂的版本**不读**：一份读不懂的记录等于没有，
#: 而没有等于「回到裁决表派生」—— 那是安全的一侧。
JUDGED_RESULTS_VERSION = 1

#: 判定层自己的状态词：执行器的词表里没有它（见
#: ``verification_agent.JUDGMENT_CHUNK_ALLOWED_STATUSES``）。
STATUS_PARTIAL = "PARTIAL"

#: 判定结论里 ``actual_result`` 的长度上限。飞书卡片的契约 —— 卡片把原因
#: 渲染成一行引文，太长会把卡片撑爆（与 ``routes.verification`` 的
#: ``MAX_ACTUAL_RESULT_LEN`` 同一个上限）。
MAX_JUDGED_ACTUAL_RESULT_LEN = 500


def judged_results_path(plan_dir: Any) -> Path:
    """sidecar 的路径（``plans/{id}/verification_judged_results.json``）。"""
    return Path(plan_dir) / JUDGED_RESULTS_FILENAME


def bucket_for_judged_status(status: Any) -> Optional[str]:
    """一条**判定**结论属于哪个终态桶；不属于任何桶时返回 ``None``。

    共用的状态走共用的规则（:func:`verification_buckets.bucket_for_status`），
    只有 ``PARTIAL`` 在这一层落地（见模块 docstring）。

    ``DEFERRED`` 与 ``INCONCLUSIVE`` 共用的规则把它们放进
    :data:`~verification_buckets.BUCKET_DEFERRED` 桶 —— 那**不是**终态桶
    （「这一轮没验出结论，下一轮要重跑」），所以这里返回 ``None``：留在
    pending。折算成失败会凭空生产一条修复任务，折算成成功会把没验过的
    东西记成「验证通过」。

    :param status: 判定状态（``"PASSED"`` / ``"FAILED"`` / ``"PARTIAL"`` …）。
    :return: ``completed_vps`` / ``failed_vps`` / ``skipped_vps`` 之一，
        或 ``None``（不进任何终态桶）。
    """
    if not isinstance(status, str):
        return None
    text = status.strip().upper()
    if text == STATUS_PARTIAL:
        # PARTIAL 与 FAILED 同等：orchestrator 按失败种修复任务。
        return BUCKET_FAILED
    bucket = bucket_for_status(text)
    if bucket == BUCKET_DEFERRED:
        # 「没验出结论」不是终态。
        return None
    return bucket


def _judged_entry(entry: Mapping[str, Any]) -> Optional[Dict[str, Any]]:
    """一条判定结论 → sidecar 里的那一条（``None`` = 这条不算数）。"""
    if not isinstance(entry, Mapping):
        return None
    vp_id = str(entry.get("id") or "").strip()
    if not vp_id:
        # 一条没有主语的结论什么也不说明。
        return None
    status = str(entry.get("status") or "").strip().upper()
    if not status:
        return None
    actual = entry.get("actual_result")
    actual_text = actual.strip() if isinstance(actual, str) else ""
    return {
        "id": vp_id,
        "status": status,
        "actual_result": actual_text[:MAX_JUDGED_ACTUAL_RESULT_LEN],
    }


def write_judged_results(
    plan_dir: Any,
    *,
    round_number: int,
    results: Any,
    instance: int = 0,
    written_at: Optional[str] = None,
) -> bool:
    """把这一轮的判定结论落到 sidecar（原子写，best-effort）。

    **只在真实判定上调用**：降级报告（``_generate_minimal_report``）与
    判定合并被拒的轮次都不许调用它 —— 那两种不是「最终结论」。

    原子写（临时文件 + ``os.replace``）：读侧永远看到一份完整的 JSON，
    不会读到写了一半的文件。

    Best-effort：写不进去只记一条日志，不抛 —— 一份 sidecar 写不出来
    不该把一整轮验证带下去（那一轮照样有结论，只是进度接口退回裁决表
    派生）。

    :param plan_dir: 计划自己的目录。
    :param round_number: 这一轮的轮次号（读侧拿它与
        ``plan_verification.round`` 对照 —— 轮次号不一致就说明这是上一轮
        的判定，不该压住当前轮）。
    :param results: 判定结论的条目（``{"id", "status", "actual_result"}``）。
    :param instance: 这一轮的实例号（记录用；读侧目前不拿它做闸门）。
    :param written_at: 写入时刻（ISO）。缺省用现在。
    :return: 写成功为 ``True``。
    """
    entries: List[Dict[str, Any]] = []
    seen: set = set()
    for raw in results or []:
        entry = _judged_entry(raw) if isinstance(raw, Mapping) else None
        if entry is None:
            continue
        if entry["id"] in seen:
            # 同一个 id 出现两次：后写覆盖前写（与裁决表的口径一致）。
            entries = [e for e in entries if e["id"] != entry["id"]]
        seen.add(entry["id"])
        entries.append(entry)

    payload = {
        "version": JUDGED_RESULTS_VERSION,
        "round": int(round_number or 0),
        "instance": int(instance or 0),
        "written_at": written_at or datetime.now(timezone.utc).isoformat(),
        "results": entries,
    }

    path = judged_results_path(plan_dir)
    try:
        atomic_write_json(path, payload, indent=2, ensure_ascii=False)
    except Exception as exc:  # noqa: BLE001 — best-effort
        logger.warning(
            "judged_results_write_failed: %s could not write the judged "
            "results sidecar (%s): %s",
            path, exc, exc,
        )
        return False
    return True


def read_judged_results(plan_dir: Any) -> Optional[Dict[str, Any]]:
    """读 sidecar；读不出来（没有 / 坏了 / 版本不认识）时返回 ``None``。

    ``None`` 的意思是「**没有判定**」，不是「判定为空」—— 读侧据此回到
    裁决表派生（保持现状）。
    """
    path = judged_results_path(plan_dir)
    try:
        raw = path.read_text(encoding="utf-8")
    except (OSError, ValueError):
        return None
    try:
        document = json.loads(raw)
    except (TypeError, ValueError):
        return None
    if not isinstance(document, dict):
        return None
    if document.get("version") != JUDGED_RESULTS_VERSION:
        # 读不懂的版本不读（见 ``JUDGED_RESULTS_VERSION``）。
        return None
    if not isinstance(document.get("results"), list):
        return None
    return document


def judged_round(document: Optional[Mapping[str, Any]]) -> int:
    """sidecar 记的轮次号；读不出来时是 ``0``。"""
    if not isinstance(document, Mapping):
        return 0
    try:
        return int(document.get("round") or 0)
    except (TypeError, ValueError):
        return 0


def judged_written_at(document: Optional[Mapping[str, Any]]) -> Optional[str]:
    """sidecar 记的写入时刻；没有时是 ``None``。"""
    if not isinstance(document, Mapping):
        return None
    value = document.get("written_at")
    if isinstance(value, str) and value.strip():
        return value.strip()
    return None


def judged_buckets(
    document: Optional[Mapping[str, Any]],
) -> Dict[str, Optional[str]]:
    """sidecar → ``{vp_id: 桶名或 None}``。

    只收**认识**的状态：一个看不懂的状态不进任何桶（与裁决表的口径一致
    —— 看不懂的结论折算成失败比不进桶更糟）。
    """
    out: Dict[str, Optional[str]] = {}
    if not isinstance(document, Mapping):
        return out
    for raw in document.get("results") or []:
        if not isinstance(raw, Mapping):
            continue
        vp_id = str(raw.get("id") or "").strip()
        if not vp_id:
            continue
        status = str(raw.get("status") or "").strip().upper()
        if not status:
            continue
        bucket = bucket_for_judged_status(status)
        if bucket is None and status not in ("UNKNOWN", "DEFERRED", "INCONCLUSIVE"):
            # 一个**不认识的**状态：它不进任何桶，但也不许把一条已经
            # 有结论的验证点从桶里踢出去（那会让它变成 pending）。
            continue
        out[vp_id] = bucket
    return out


def judged_reasons(
    document: Optional[Mapping[str, Any]],
) -> Dict[str, str]:
    """sidecar → ``{vp_id: actual_result}``（只收有文字的）。"""
    out: Dict[str, str] = {}
    if not isinstance(document, Mapping):
        return out
    for raw in document.get("results") or []:
        if not isinstance(raw, Mapping):
            continue
        vp_id = str(raw.get("id") or "").strip()
        actual = raw.get("actual_result")
        if not vp_id or not isinstance(actual, str):
            continue
        text = actual.strip()
        if text:
            out[vp_id] = text[:MAX_JUDGED_ACTUAL_RESULT_LEN]
    return out


__all__ = [
    "JUDGED_RESULTS_FILENAME",
    "JUDGED_RESULTS_VERSION",
    "MAX_JUDGED_ACTUAL_RESULT_LEN",
    "STATUS_PARTIAL",
    "bucket_for_judged_status",
    "judged_buckets",
    "judged_reasons",
    "judged_results_path",
    "judged_round",
    "judged_written_at",
    "read_judged_results",
    "write_judged_results",
]
