"""验证轮预算：由验证点（VP）数量推导（2027-01-01）。

为什么是这个模块
----------------
验证要跑多少轮，与「这个计划有多少个验证点」强相关。历史 147 个 plan 的
口径（跨 reset 的累计轮数）：``cum = 0.537 × n_vps − 5.2``，R² = 0.67；
任务数的 R² = 0.53；代码行数只有 0.19，而且 start 时根本不可知。

固定 4 轮只覆盖 44% 的 plan —— 剩下的计划在收敛之前就被砍断了。所以预算
改成**按 VP 数推导**：

    ``max_rounds = max(4, ceil(0.75 × n_vps))``

这个模块是那条公式的**唯一控制点**：启动时按 VP **总数**推导，reset 时按
「还没 PASSED 的 VP 数」重新推导（同一公式）。它只做纯计算与读盘，不写任何
东西，也不 import ``server``（避免循环导入）。

读数口径
--------
* ``verification_plan.json`` 的 ``verification_points[].id`` —— 计划里
  声明了哪些验证点。
* ``verification_report.json`` 的 ``verification_results[]`` —— 上一轮
  判定了哪些验证点。每条带 ``id`` 与 ``status``；**只有** ``status ==
  "PASSED"`` 算已解决，其余一切（FAILED / PARTIAL / SKIPPED / DEFERRED /
  UNKNOWN …）都算**未解决**。

「未解决」的集合是两份文件的**并集**：计划里有、报告里还没判定的验证点算
未解决（它还没被证明通过）。报告缺失 → 全部验证点都算未解决；两份文件都没有
→ 拿不到数据，调用方回落自己的默认值。
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any, Dict, List, Optional, Union

#: 预算的下限 —— 也是拿不到 VP 数时的回落值。
#:
#: 2026-09-19：3 → 4。同失败即停的收敛判定（同一失败集合连续两轮即停）
#: 已经能把原地打转的循环在第 2 轮切断，所以上限不必再兼任主要收敛机制；
#: 放宽到 4 是给「失败集合在缩小」的计划多一轮修复的机会。
#:
#: 这个值**等于** ``server.DEFAULT_MAX_VERIFICATION_ROUNDS``（那里是它作为
#: 回落值的同名常量）。两份定义刻意分开：本模块不许 import ``server``（会
#: 循环导入），所以这里独立写死同一个数字 —— 由
#: ``tests/unit/test_verification_round_budget.py`` 把两者钉在一起。
DEFAULT_MIN_ROUNDS = 4

#: API 允许的预算上限（``ResetRoundsRequest`` / ``ResetVerificationRequest``
#: 的 ``le=1000``）。推导出的数字超过它就夹到这里。
MAX_ROUNDS_CAP = 1000

#: 每多少个验证点换一轮。0.75 —— 历史上每轮大约消化掉三分之四的验证点。
ROUNDS_PER_VP_NUMERATOR = 3
ROUNDS_PER_VP_DENOMINATOR = 4

#: ``plans/<id>/`` 下两份读数的文件名。
MACHINE_PLAN_FILENAME = "verification_plan.json"
REPORT_FILENAME = "verification_report.json"

#: 判定为「已解决」的唯一状态词。其余一切（FAILED / PARTIAL / SKIPPED /
#: DEFERRED / UNKNOWN …）都算未解决。
PASSED_STATUS = "PASSED"


def rounds_for_vp_count(n_vps: Optional[int]) -> int:
    """The round budget for a plan with ``n_vps`` verification points.

    ``max(4, ceil(0.75 × n_vps))``，夹在 API 的上限（1000）之内。
    ``n_vps`` 为 ``None`` 或 ``<= 0`` → 4（没有验证点就没有轮次可跑，
    但下限仍然成立）。

    上取整用整数算式 ``(3n + 3) // 4`` —— 它与 ``ceil(0.75 * n)`` 逐个整数
    相等（见单测里与 ``math.ceil`` 的交叉验证），但不会在大数上被浮点舍入
    骗到。
    """
    if n_vps is None or n_vps <= 0:
        return DEFAULT_MIN_ROUNDS
    scaled = (
        ROUNDS_PER_VP_NUMERATOR * n_vps + ROUNDS_PER_VP_DENOMINATOR - 1
    ) // ROUNDS_PER_VP_DENOMINATOR
    return min(MAX_ROUNDS_CAP, max(DEFAULT_MIN_ROUNDS, scaled))


def _read_json(path: Path) -> Optional[Dict[str, Any]]:
    """读一个 JSON 对象文件；读不到 / 坏掉 / 不是对象 → ``None``。"""
    try:
        raw = path.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError):
        return None
    try:
        data = json.loads(raw)
    except (ValueError, TypeError):
        return None
    return data if isinstance(data, dict) else None


def vp_ids(plan_dir: Union[str, Path]) -> Optional[List[str]]:
    """The plan's verification-point ids, or ``None`` when unknowable.

    读 ``<plan_dir>/verification_plan.json`` 的 ``verification_points[].id``。

    ``None`` = 拿不到数据：文件缺失、读不动、JSON 坏掉、不是对象，或者
    ``verification_points`` 不是列表（那份文件不是一份 VP 清单）。**空列表**
    是有效答案（这个计划没有验证点）。

    注意 ``None`` 与 ``[]`` 的区别：``None`` 让调用方回落自己的默认预算，
    ``[]`` 让预算落到下限 4。
    """
    data = _read_json(Path(plan_dir) / MACHINE_PLAN_FILENAME)
    if data is None:
        return None
    points = data.get("verification_points")
    if not isinstance(points, list):
        return None
    ids: List[str] = []
    seen = set()
    for point in points:
        if not isinstance(point, dict):
            continue
        vp_id = point.get("id")
        if not isinstance(vp_id, str):
            continue
        cleaned = vp_id.strip()
        if not cleaned or cleaned in seen:
            continue
        seen.add(cleaned)
        ids.append(cleaned)
    return ids


def unresolved_vp_ids(plan_dir: Union[str, Path]) -> Optional[List[str]]:
    """The verification points that are **not** resolved yet.

    读 ``<plan_dir>/verification_report.json`` 的 ``verification_results[]``
    （每条带 ``id`` 与 ``status``）：只有 ``status == "PASSED"`` 算已解决，
    其余一切（FAILED / PARTIAL / SKIPPED / DEFERRED / UNKNOWN …）都算未解决。

    全集 = 计划清单的 id ∪ 报告里的 id：**计划里有、报告里还没判定的验证点
    算未解决**（它还没被证明通过）。

    * 报告缺失 / 坏掉 → 全部验证点都算未解决（等同总数）。
    * 计划与报告都没有 → ``None``（拿不到数据，调用方回落自己的默认值）。
    """
    plan_ids = vp_ids(plan_dir)
    report = _read_json(Path(plan_dir) / REPORT_FILENAME)
    report_results = report.get("verification_results") if report else None
    if not isinstance(report_results, list):
        report_results = None

    if plan_ids is None and report_results is None:
        return None

    passed = set()
    reported: List[str] = []
    seen_reported = set()
    for entry in report_results or []:
        if not isinstance(entry, dict):
            continue
        vp_id = entry.get("id")
        if not isinstance(vp_id, str):
            continue
        cleaned = vp_id.strip()
        if not cleaned:
            continue
        if cleaned not in seen_reported:
            seen_reported.add(cleaned)
            reported.append(cleaned)
        if entry.get("status") == PASSED_STATUS:
            passed.add(cleaned)

    union: List[str] = []
    seen_union = set()
    for vp_id in list(plan_ids or []) + reported:
        if vp_id in seen_union:
            continue
        seen_union.add(vp_id)
        union.append(vp_id)

    return [vp_id for vp_id in union if vp_id not in passed]


def derived_max_rounds(
    plan_dir: Union[str, Path],
    *,
    unresolved_only: bool = False,
) -> Optional[int]:
    """The derived round budget for a plan, or ``None`` when unknowable.

    * ``unresolved_only=False`` → 按 VP **总数**推导（启动时用）。
    * ``unresolved_only=True`` → 按「还没 PASSED 的 VP 数」推导（reset 时用）。

    ``None`` = 拿不到数据（没有 VP 清单、没有报告），调用方回落自己的默认
    预算 / 沿用旧预算。
    """
    if unresolved_only:
        ids = unresolved_vp_ids(plan_dir)
    else:
        ids = vp_ids(plan_dir)
    if ids is None:
        return None
    return rounds_for_vp_count(len(ids))
