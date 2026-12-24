"""验证计划的**增量**评估（2026-09-16）。

要解决的问题
------------
VP 清单在验证第一轮生成后就固定了：``generate_verification_plan`` 只要发现
磁盘上有计划就整份复用，而修复轮新增的任务（``repair-r*``）**不会带出任何
新 VP**。于是"修好了一个没人验的东西"这件事在机制上不可见——循环可以带着
未验证的修复通过。

于是需要：每次验证开始前重新评估一次 VP 方案的合理性，决定是否增减。

为什么必须是"增量"而不是"重新生成"
----------------------------------
2026-09-15 的 verdict 出处机制（结论只对产生它的那条命令有效）在这里会
反咬：只要 LLM 顺手改写了某条已有 VP 的 ``test_command``，那条 VP 此前挣到
的 PASSED 结论立刻因指纹失效而作废，**每一轮都要把已经通过的 VP 全部重跑**，
循环永远收敛不了。

所以本模块把动作**限死为两个**：

* ``add`` —— 新增 VP（落 Phase 1；同样要有界命令、同样过护栏）
* ``obsolete`` —— 废弃 VP（标记而非删除，保留审计痕迹）

**修改已有 VP 一律拒绝**，并在结果里记录 ``rejected_modifications`` 以便
操作者从日志回溯 LLM 是否试图越界。不做人工审批、不做数量
上限，只要有日志可回溯。

主题外 VP 的移除豁免
--------------------
上面两条（修改已有 VP 一律拒绝 / 废弃只是标记）是本模块的既有硬规则。A1′ 要
真删**主题外**的验证点 —— 与本次计划主题无关的那一条 —— 就必须有一条措辞受限
的豁免，否则规则自相矛盾。

豁免只有一种成立方式，三个限定词缺一不可：

* **判定**：相关性判定结果必须是 ``llm_irrelevant``。模型不可用时的兜底（按
  相关处理）**不构成**移除理由 —— 「没判出来」不是「主题外」。
* **审计**：移除记录必须**审计已落盘**（追加写进移除审计文件并落盘之后）才
  允许移除那个验证点。写不进去就**保留**它：一次没有审计的移除是一次静悄悄
  的严格度损失。
* **范围**：只针对**主题外**的验证点。改标题、改断言、换判据 —— 仍然一律禁止，
  只能废弃标记、保留审计痕迹。

三个限定词之外的一切情形，废弃仍然只是标记。这条豁免是**追加**在既有规则之上的
一段，不是对它们的改写。

落盘：copy-then-swap
--------------------
:func:`apply_delta` 只改内存。增量评估在复用路径上跑完就返回，磁盘上的
``verification_plan.json`` 一个字节都没动 —— 于是"作废"下一轮就复活，替换
VP 也跟着消失，修复任务照旧围绕一条已经不成立的判据生成。

:func:`apply_delta_persisted` 是"应用增量 + 让增量留下来"合成的一步：
先在深拷贝上应用，校验通过后原子替换磁盘上的计划文件，**只有写成功了**
才让调用方手里的 ``plan_data`` 换内容。任何一步失败，磁盘与内存都保持
调用前的原样 —— **内存永远不领先磁盘**。

配套的两个异常把两种失败分开：

* :class:`PlanDeltaPersistError` —— 这次增量**没有**落盘（写失败、护栏
  抛错、往返校验不过）；
* :class:`PlanChangedDuringDelta` —— 这次增量**不该**落盘（写前摘要复核
  发现计划文件已被外部改写，写回去会覆盖掉别人的改动）。

写前摘要用 :func:`plan_file_digest` 算：读入计划时记下它，写回前再算
一次，不一致就放弃这一轮增量。
"""
from __future__ import annotations

import copy
import hashlib
import json
import os
import re
import shlex
import subprocess
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Dict, FrozenSet, Iterable, List, Optional, Set, Tuple

from utils.atomic_io import atomic_write_json
from utils import atomic_io
from verification_phases import PHASE_CORE, PHASE_FINAL_GATE

#: 已废弃 VP 的标记字段（执行器据此跳过，不进任何统计桶）。
OBSOLETE_FIELD = "obsolete"
OBSOLETE_REASON_FIELD = "obsolete_reason"
OBSOLETE_ROUND_FIELD = "obsoleted_round"
#: 新增 VP 的来源标记，便于日志回溯"这条是谁加的、依据是什么"。
ADDED_REASON_FIELD = "added_reason"
ADDED_ROUND_FIELD = "added_round"
#: 计划里记录"这条定义是在哪次提交上写下的"。
DEFINED_AT_HEAD_FIELD = "defined_at_head"

#: 一条 VP **定义**必须自带的字段 —— 缺任何一条都不许占号。
#:
#: 2026-10-26（VP-031）：增量评估发过 VP-031 / 032 / 033 这三个号，但
#: 它们的定义从未落进 ``verification_plan.json``（那份文件至今仍是 30 条）。
#: 于是执行器**无定义可分派** —— 那三条 VP 这一轮一次都没跑；它们此前
#: 挣到的失败被原样沿用，报告里 VP-031 的 title / expected_result 是空的，
#: 失败却是"真的"。占了号却没有定义，比不占号更糟：多出来的那个 id 在
#: 计划里查不到，谁也说不清它要验什么。
#:
#: 所以发号之前先验定义：三个字段缺一不可，方法还必须是**受支持**的
#: （``verification_subagent.SUPPORTED_METHODS`` —— 唯一那一份清单）。
REQUIRED_DEFINITION_FIELDS: Tuple[str, ...] = (
    "title",
    "verification_method",
    "expected_result",
)

#: 替换 VP 指向"被它替换掉的那条 VP"的字段名。
#:
#: 2026-10-21：作废与替换必须**互指**才查得清"这条判据为什么不见了、换成了
#: 哪条"。方向固定为「新的指向旧的」：替换 VP 带
#: ``replacement_for = <原 VP id>``；原 VP 那一侧记的是作废痕迹
#: （``obsolete`` / ``obsolete_reason`` / ``obsoleted_round``）。
REPLACEMENT_FOR_FIELD = "replacement_for"

#: delta state 里记录"历轮分配出去的 VP id"的键。
#:
#: 2026-10-24：基础计划（磁盘上的 ``verification_plan.json``）每轮被**整份
#: 复用**，增量条目只活在内存里 —— 于是按基础计划求最大值的 id 分配器每轮
#: 都从同一个数重新开始，**同一个 id 被分了两轮**（第 3 轮的 VP-021/VP-022
#: 在第 4 轮被又分了一次，标题与判据完全不同）。而这两个 id 上一轮已经是
#: PASSED，resume 路径按 id 跳过执行，报告里留下的就是上一轮的
#: actual_result，被拿去和新 expected_result 比对后判成「验证对象错位」。
#:
#: 占位必须落在 delta state 里：**基础计划不能被改写** —— 它是「这一轮判据
#: 是什么」的唯一权威，注入占位条目会让判据与实际执行的东西对不上。
ALLOCATED_IDS_KEY = "allocated_vp_ids"

_ID_RE = re.compile(r"^VP-(\d+)$")

#: 命令行里"看起来是脚本"的 token（``*.sh`` / ``*.py``）。
#:
#: 2026-11-09（VP-025）：判据的**入口**里出现的脚本必须是 repo-relative，
#: 判据就得认得出"这条命令里提到了哪个脚本"。认脚本只认**后缀**（``.sh`` /
#: ``.py``），路径里的目录分隔符与连字符都算路径的一部分
#: （``scripts/run_tests.sh`` 是一个 token，不是三个）。
#:
#: 2026-11-24（VP-005）：这个正则**在 token 内部找**脚本路径（``finditer``），
#: 不是拿它去**匹配整个 token**（``match``）。中文标点会粘在 token 上 ——
#: 前缀匹配只看得见「run_ci.sh」这一段，看不见后面的「，全绿」，于是认出来的
#: 脚本名被撑大；反过来 token 前面带中文标点时前缀匹配整个落空，点名的脚本
#: 被静默漏认。
#:
#: 2026-12-14：这条正则现在**只**服务于绝对路径检查
#: （:func:`_absolute_script_tokens`）。曾经还有一条「``expected_result``
#: 点名的脚本必须出现在 ``ci_entry`` 里」的**名字匹配**规则用它 —— 那条规则
#: 已被语义审计取代（见 :func:`vp_definition_gaps` 的 2026-12-14 段）。
_SCRIPT_TOKEN_RE = re.compile(r"[A-Za-z0-9_./-]+\.(?:sh|py)\b")

#: ``vp_definition_gaps`` 每一条 gap 的**机器可读标识**。
#:
#: 2026-11-24（VP-005）：以前每条 gap 只有一句中文散文，消费方要靠匹配关键字
#: 区分"缺入口"与"入口写死了路径" —— 文案一改，判据就跟着失效，而失效的
#: 方向通常是"悄悄不再报"。现在每条 gap 以自己的 code 开头：散文是给人读的
#: 那一半（它可以改），code 是给机器读的那一半（它不动）。
VP_DEFINITION_GAP_CODE_MISSING_TITLE = "vp_definition_gap_code_missing_title"
VP_DEFINITION_GAP_CODE_UNSUPPORTED_METHOD = (
    "vp_definition_gap_code_unsupported_method"
)
VP_DEFINITION_GAP_CODE_API_TEST_ASSERTION = (
    "vp_definition_gap_code_api_test_assertion"
)
VP_DEFINITION_GAP_CODE_CI_ENTRY_MISSING = "vp_definition_gap_code_ci_entry_missing"
VP_DEFINITION_GAP_CODE_CI_ENTRY_ABSOLUTE_PATH = (
    "vp_definition_gap_code_ci_entry_absolute_path"
)
#: 2026-12-14：``full_ci`` 判据的**语义**不一致 —— 入口脚本（连同它的
#: 委托链）没有在执行 ``expected_result`` 声称的那件事。
#:
#: 这条 code **取代**了 2026-11-09（VP-025）那条「脚本名匹配」规则
#: （``vp_definition_gap_code_ci_entry_script_mismatch``）：名字匹配是**代理
#: 指标** —— 写法不同（经 ``exec`` 转交、换同目录相对路径）就误报，同名空
#: 脚本或压根不写脚本名就漏报。语义审计读的是脚本**正文**，判据是「入口
#: 真的在验它声称的事」，并且只有**明确判 false 且带 ``file:line`` 引用**
#: 才产出 gap。
#:
#: 语义审计的**生产**在 :mod:`vp_definition_audit`；code 登记在这里，是因为
#: :data:`VP_DEFINITION_GAP_CODES` 是全仓唯一的 gap code 词汇表 —— 消费方靠
#: 它分辨 gap 种类，code 不动。
VP_DEFINITION_GAP_CODE_CI_ENTRY_SEMANTIC_MISMATCH = (
    "vp_definition_gap_code_ci_entry_semantic_mismatch"
)

#: 2026-12-23：``code_review`` 的 ``expected_result`` 没有点名**审查对象文件**。
#:
#: 对题检查（``verification_evidence.verdict_subject_mismatch``）只以
#: ``expected_result`` 里**仓库中真实存在**的路径作为「这次到底审了谁」——
#: ``covers_paths`` 只是范围，不是权威数据源。于是判据里只写了函数名、
#: ``<fake>/...`` 占位路径、或者在判据括号里顺带提到的工具脚本时，那条工具
#: 脚本就被当成了审查对象，裁决没写它的名字就被改判 FAILED。
#:
#: 修法在**生成侧**：一条 ``code_review`` 的 ``expected_result`` 必须点名审查
#: 对象文件路径。判据写不出来（点不到名）就不该发号 —— 与"缺 ci_entry 的
#: ``full_ci``"同级。
#:
#: 生效面：**只在"新增 VP"的判据校验里**（``vp_definition_gaps`` 的
#: ``require_code_review_target=True``，由 :func:`apply_delta` 打开）。
#: 分派护栏（:func:`verification_agent.vp_dispatch_gaps`）走默认（关）——
#: 它校验的是既有计划里的条目，在那里跑这条规则等于追溯否决老计划。
VP_DEFINITION_GAP_CODE_CODE_REVIEW_NO_REVIEW_TARGET = (
    "vp_definition_gap_code_code_review_no_review_target"
)

#: 全部 gap code —— 供"每条 gap 都带一个已知 code"这类自检用。
VP_DEFINITION_GAP_CODES: FrozenSet[str] = frozenset({
    VP_DEFINITION_GAP_CODE_MISSING_TITLE,
    VP_DEFINITION_GAP_CODE_UNSUPPORTED_METHOD,
    VP_DEFINITION_GAP_CODE_API_TEST_ASSERTION,
    VP_DEFINITION_GAP_CODE_CI_ENTRY_MISSING,
    VP_DEFINITION_GAP_CODE_CI_ENTRY_ABSOLUTE_PATH,
    VP_DEFINITION_GAP_CODE_CI_ENTRY_SEMANTIC_MISMATCH,
    VP_DEFINITION_GAP_CODE_CODE_REVIEW_NO_REVIEW_TARGET,
})

#: 增量新增的条目里，**原样**搬进新 VP 的可选字段（骨架之外的判据载荷）。
#:
#: 2026-10-14（VP-009 退休）：add 分支曾经只搬 id/title/related_prd_criteria/
#: verification_method/priority/expected_result/verification_phase 与审计三件套，
#: ``request`` / ``assertions`` / ``target_url`` / ``timeout_seconds`` /
#: ``execution_group`` 从不被读取 —— 落地即消失。于是新增的 ``api_test`` VP 因缺
#: ``request`` 被 :func:`verification_api_runner.validate_vp` 判为不可运行，又被
#: ``verification_agent._maybe_evaluate_plan_delta`` 的护栏**整条丢弃**。
#: 后果不是「少一条 VP」，而是「作废旧 VP + 新增一条表达正确的」这条路在框架层
#: 根本不存在 —— 只能眼看着旧判据继续失败。
#:
#: 只在 delta 条目**确实写了**该键时才搬，不给每条新增 VP 凭空塞五个键。
#:
#: 2026-10-21：``replacement_for`` 也在这里 —— 替换 VP 与被它替换掉的那条
#: VP 之间的指向关系必须落到计划文件里，否则"作废"在审计时是断的链：磁盘上
#: 只看得到一条被作废的判据，看不到接替它的是哪条。
#:
#: 2026-11-08（repair-04）：``ci_entry`` 也在这里 —— 它是 ``full_ci`` 的
#: **判据载荷**（整仓门禁的判定依据就是这条入口的退出码），与 ``request``
#: 对 ``api_test`` 是同一类东西。不透传它，增量写下的入口落地即消失：落地
#: 的是一条没有入口的空壳 ``full_ci``，被 :func:`vp_definition_gaps` 判成
#: "缺 ci_entry" —— 而增量 LLM 明明写了。那条 gap 就是一句假话，操作者照着
#: 它重声明多少次都过不去。
#
# 2026-12-21：``covers_paths`` 也在这里 —— 增量新增的验证点自己声明的
#: **覆盖面**（它管的文件夹）。它不声明就不会被派生（派生读的是任务的
#: ``files_to_modify``），于是"这条验证点管哪一片代码"在增量落地的条目
#: 上是空的：读侧把空范围当成"每轮重跑"，这条新判据每轮都白跑一遍。
#: 同样只在该键**确实写了**时才搬。
ADD_THROUGH_FIELDS: Tuple[str, ...] = (
    "request",
    "assertions",
    "target_url",
    "timeout_seconds",
    "execution_group",
    "ci_entry",
    "covers_paths",
    REPLACEMENT_FOR_FIELD,
)

# ---------------------------------------------------------------------------
# 仓库强制的请求头（提示词要教给增量 LLM 的那一条）
# ---------------------------------------------------------------------------
#
# 2026-10-24：本仓库对 ``/api/*`` 强制要求一个自定义请求头
# （``backend/request_guard.py``）。不带它的 ``/api/*`` 请求一律 403，响应体
# 是错误信封而不是业务数据 —— 于是「漏了这个头」写出来的 ``api_test``，
# 它的断言**永远无法满足**。
#
# 提示词不教这件事，增量 LLM 就会再造一条同样漏头的验证点（本轮 VP-004 就是
# 这么来的）。所以这里从 ``request_guard`` 直接取名字与取值，而不是把字面量
# 抄进提示词 —— 抄一份就会漂。
try:  # pragma: no cover - 兜底分支只在 request_guard 不可导入时走到
    from request_guard import (
        GUARDED_PREFIX as _GUARDED_PREFIX,
        REQUEST_HEADER as _REQUEST_HEADER,
        REQUEST_HEADER_VALUE as _REQUEST_HEADER_VALUE,
    )
except Exception:  # noqa: BLE001 - 文案不该因为一次导入失败就整个模块不可用
    _GUARDED_PREFIX = "/api/"
    _REQUEST_HEADER = "X-PDT-Request"
    _REQUEST_HEADER_VALUE = "1"

#: 提示词里说「带上这个头」时用的写法：``X-PDT-Request: 1``。
GUARD_HEADER_SPEC = f"{_REQUEST_HEADER}: {_REQUEST_HEADER_VALUE}"


# ---------------------------------------------------------------------------
# 输入采集
# ---------------------------------------------------------------------------


def load_tasks(plan_dir: Path) -> List[Dict[str, Any]]:
    """读 ``tasks.json`` 的任务列表（读不到就返回空表）。"""
    path = Path(plan_dir) / "tasks.json"
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return []
    tasks = data.get("tasks") if isinstance(data, dict) else data
    return [t for t in tasks or [] if isinstance(t, dict)]


def collect_new_tasks(
    plan_dir: Path, seen_task_ids: List[str],
) -> Tuple[List[Dict[str, Any]], List[str]]:
    """返回 ``(本轮新增的任务, 当前全部任务 id)``。

    "新增"= 不在 ``seen_task_ids`` 里的任务。修复轮追加的 ``repair-r*``
    正是靠这条判据被识别出来。
    """
    seen = set(seen_task_ids or [])
    tasks = load_tasks(plan_dir)
    all_ids = [str(t.get("id")) for t in tasks if t.get("id") is not None]
    fresh = [t for t in tasks if str(t.get("id")) not in seen]
    return fresh, all_ids


def task_files_to_modify(task: Dict[str, Any]) -> List[str]:
    """一个任务声明的 ``files_to_modify``（字符串、去重、保序）。

    字段缺失、为空、不是列表、里面有非字符串 —— 都**不报错**，只是拿不到
    路径。一条任务没有声明改动文件时，"审查对象必须是本轮改的文件"这件事
    就没有依据，框架不该因此崩掉。
    """
    raw = (task or {}).get("files_to_modify")
    if not isinstance(raw, (list, tuple)):
        return []
    paths: List[str] = []
    for item in raw:
        text = str(item or "").strip()
        if text and text not in paths:
            paths.append(text)
    return paths


def collect_acceptance(plan_dir: Path) -> List[str]:
    """从 ``prd.json`` 收集验收标准条目（供"新增必须有依据"判定）。"""
    path = Path(plan_dir) / "prd.json"
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return []
    acceptance = data.get("acceptance") if isinstance(data, dict) else None
    out: List[str] = []
    if isinstance(acceptance, list):
        for item in acceptance:
            if isinstance(item, str):
                out.append(item)
            elif isinstance(item, dict):
                text = item.get("criteria") or item.get("description") or item.get("title")
                if text:
                    out.append(str(text))
    elif isinstance(acceptance, dict):
        out.extend(f"{k}: {v}" for k, v in acceptance.items())
    return out


def next_vp_id(
    plan_data: Dict[str, Any],
    reserved_ids: Optional[Iterable[str]] = None,
    *,
    avoid_ids: Iterable[str] = (),
) -> str:
    """分配一个不与现有 VP、也不与历轮已分配 id 冲突的新 id（``VP-0NN`` 递增）。

    ``reserved_ids`` 是**历轮已经分配出去、但不在 ``plan_data`` 里**的 id：
    增量条目只活在内存里，基础计划看不到它们（见
    :data:`ALLOCATED_IDS_KEY` 的说明）。不跳过它们就会出现「同一个 id 分了
    两轮」—— 上一轮已 PASSED 的 VP 被新一轮的同名条目顶掉，而 resume 路径
    按 id 跳过执行，报告里留下的是上一轮的结果。

    ``avoid_ids`` 是同一个东西的另一个名字：**发号账本**
    （``allocated_vp_ids``）里已经发出去的号。跳过它们的理由不只是"撞号"，
    而是**继承**：那个号在 SQLite 里可能还留着上一轮的裁决（VP-031 的
    FAILED、VP-033 的 PASSED）。重新发出去同一个号，新验证点就会继承旧结论
    —— 一次都没跑就记成失败，或者一次都没跑就被当成"验证通过"而跳过
    （2026-10-25）。

    两个参数等价，取并集；跳过是**向前**跳的：id 单调递增，宁可留空号也
    不复用。

    **只有能产出完整定义的条目才配调用它**（见 :func:`missing_definition_fields`
    与 :func:`apply_delta`）：发出去的号必须有定义跟在后面，否则分配账本上
    会留下一个"有 id、无定义"的占位 —— 而执行器对这种条目没有分派前校验，
    会按缺省方法把它派出去（2026-10-24 的 VP-031）。
    """
    highest = 0
    for vp in plan_data.get("verification_points") or []:
        if not isinstance(vp, dict):
            continue
        match = _ID_RE.match(str(vp.get("id", "")))
        if match:
            highest = max(highest, int(match.group(1)))
    avoided = {
        str(vp_id).strip().upper()
        for vp_id in list(reserved_ids or ()) + list(avoid_ids or ())
        if str(vp_id or "").strip()
    }
    candidate = highest + 1
    while f"VP-{candidate:03d}".upper() in avoided:
        candidate += 1
    return f"VP-{candidate:03d}"


# ---------------------------------------------------------------------------
# 定义完整性（2026-10-26）
# ---------------------------------------------------------------------------
#
# 「这条 VP 到底要验什么」由定义说了算。定义不完整（没标题、没方法、没
# 预期结果）时，框架**没有办法核对**跑出来的结论 —— 它既不知道该跑什么，
# 也不知道跑出来的算不算数。于是这种条目不许占号。
#
# 2026-10-29：判据**只有一份** —— :func:`missing_definition_fields`。
# 以前这里有两条尺子（``vp_definition_gaps`` 只查标题与方法，
# ``missing_definition_fields`` 查三样），发号前用前一条、分派前用后一条，
# 于是"``expected_result`` 是空的条目"在发号那一步被放过了：它拿到号、
# 写进计划，而框架**没有办法核对**一条没有预期结果的结论。
#
# 2026-11-09（合并 base）：两条尺子合成**一份实现** —— 标题、方法、预期结果
# 三样（:func:`missing_definition_fields`）**加上**方法自己必需的判据载荷
# （``full_ci`` 的 ``ci_entry``、``api_test`` 的断言路径，
# :func:`_method_payload_gaps`）。:func:`vp_definition_gaps` 留作「这条 VP
# 能不能跑」的旧口径（它不查 ``expected_result``），两条读的是同一份实现。
#
# 2026-11-09（合并 base，第二处）：两侧在"``expected_result`` 缺了怎么办"
# 上是对立的 —— 本分支要求操作者自己写（VP-035，框架不替人发明判据），
# base 那边兜一句 "验证通过"。合成后的口径是：**判据是机器写的那条**
# （``full_ci`` 的退出码，:func:`_expected_result_is_implied`）不另要散文，
# 其余方法的散文**必须**由操作者写。两侧各自钉住的行为都还在：本分支的
# "缺 expected_result 的新增不占号"（``code_review``）与 base 的
# "带入口的 full_ci 新增落进计划、入口原样透传"。


def supported_methods() -> Tuple[str, ...]:
    """当前受支持的验证方法。

    唯一那一份清单在 :mod:`verification_subagent`（``SUPPORTED_METHODS``）。
    这里**不复制**它：两份清单必然漂移，而漂移的产物是"一条用着已退役
    方法的 VP 被写进计划"，它跑不出结论也删不掉。
    """
    from verification_subagent import SUPPORTED_METHODS

    return SUPPORTED_METHODS


def missing_definition_fields(item: Any) -> List[str]:
    """这条条目**缺**哪些定义字段（空列表 = 定义完整）。

    这是"一条验证点的定义完不完整"的**唯一**判据 —— 发号前
    (:func:`apply_delta`) 与分派前 (``verification_agent.vp_dispatch_gaps``)
    用的是同一个函数。两处对"完整"的看法一旦漂移，同一条条目会在一处被
    放行、在另一处被判成"没有定义"。

    Args:
        item: 一条增量条目，或计划里的一条 VP（两种 schema 的字段名一致：
            ``title`` / ``verification_method`` / ``expected_result``）。

    Returns:
        缺失字段的列表。方法不受支持时也列在这里（值里带上那个方法名，
        便于日志直接看出是"方法过时"而不是"方法没写"）。

    2026-11-09（合并 base）：``expected_result`` 这一项对**判据是机器写的**
    方法不适用 —— ``full_ci`` 的结论就是那条入口的退出码（见
    :func:`_expected_result_is_implied`）。其余方法照旧要求操作者写下它。
    """
    if not isinstance(item, dict):
        return list(REQUIRED_DEFINITION_FIELDS)

    missing: List[str] = []
    if not str(item.get("title") or "").strip():
        missing.append("title")

    method = str(item.get("verification_method") or "").strip()
    if not method:
        missing.append("verification_method")
    elif method not in supported_methods():
        missing.append(f"verification_method={method!r}(不受支持)")

    if (
        not str(item.get("expected_result") or "").strip()
        and not _expected_result_is_implied(item)
    ):
        missing.append("expected_result")

    # 2026-11-08（repair-04 / VP-024）：**方法自己必需的字段**也得在场 ——
    # 一条 ``full_ci`` 没有 ``ci_entry``、一条 ``api_test`` 的断言路径写不
    # 用，都跑不出结论。判据与 :func:`vp_definition_gaps` 同一把尺子
    # （:func:`_method_payload_gaps`）。
    missing.extend(_method_payload_gaps(item))

    # 2026-12-01（合并 base）：base 那边的尺子还查**入口说得清说不清** ——
    # 入口必须是 repo-relative（VP-025）。这条检查原本只住在
    # :func:`vp_definition_gaps`（旧口径），于是 base 那边「发号前就拒掉一条
    # 入口写死了绝对路径的 full_ci」的行为在本分支的尺子上丢了：新增照样
    # 拿号、落进计划，跑起来才发现入口指向某台机器上的路径（base 的
    # ``test_apply_delta_rejects_full_ci_addition_with_an_inconsistent_entry``
    # 钉的就是这条）。
    #
    # 2026-12-14（合并 base 41c4839）：同一条规则里的「``expected_result``
    # 点名的脚本得在入口里」那一半**删掉了**（名字匹配是代理指标，见
    # :func:`_ci_entry_consistency_gaps` 的注释）—— 剩下的只有 repo-relative
    # 这一条，两把尺子读的是同一份实现。
    #
    # 现在**两把尺子读的是同一份实现**（:func:`_ci_entry_consistency_gaps`）：
    # 发号前（:func:`apply_delta`）与分派前
    # （``verification_agent.vp_dispatch_gaps``）看到的是同一份缺口。
    missing.extend(_ci_entry_consistency_gaps(item))

    return missing


def definition_is_complete(item: Any) -> bool:
    """这条条目构成一份**完整**的定义吗？"""
    return not missing_definition_fields(item)


def _expected_result_is_implied(item: Dict[str, Any]) -> bool:
    """这条判据**自带**机器写的结论，所以不必另写一句散文。

    2026-11-09（合并 base）：本分支要求每条新增自带 ``expected_result``
    （VP-035 —— 框架拿什么去比，必须是操作者写下的），base 那边的尺子
    （:func:`vp_definition_gaps`）不查它，缺了就兜一句 "验证通过"。

    两侧只有一条判据是**机器写的**：``full_ci`` 的结论**就是**那条入口的
    退出码（``verification_ci_runner.validate_vp`` 的口径：「整仓门禁的判定
    依据就是这条入口的退出码」）。它的结论由脚本给出，框架不写散文也
    知道拿什么去比 —— 所以一条**带入口**的 full_ci 新增不必自带
    ``expected_result``（base 的 ``test_added_full_ci_keeps_the_ci_entry_it
    _declared`` 钉的就是这条：入口原样透传、条目落进计划）。

    入口不在场时**不算**：那时这条 VP 什么都跑不出来，缺口必须点名
    ``ci_entry``（:func:`_method_payload_gaps`），不能靠"预期结果也算齐了"
    蒙混过去。其余方法（``code_review`` / ``api_test`` / …）的结论都是
    模型给的散文，**必须**由操作者写下来 —— 框架不替人发明判据。
    """
    method = str(item.get("verification_method") or "").strip()
    if method != "full_ci":
        return False
    entry = item.get("ci_entry")
    return isinstance(entry, str) and bool(entry.strip())


def _method_payload_gaps(item: Dict[str, Any]) -> List[str]:
    """**方法自己必需的判据载荷**缺了什么（空列表 = 都在场）。

    2026-11-08（repair-04 / VP-024）：判据只看 title 与 method，于是
    **方法自己必需的字段**没人管 —— 一条 ``verification_method`` 是
    ``full_ci`` 却**没有 ``ci_entry``** 的 VP 在 ``apply_delta`` 里照样拿到
    id、落进计划（VP-024 就是这么进的计划，round 2 替换 VP-022 时漏抄了
    这个字段）。它跑起来在 schema 校验阶段就被拒（``ci_entry_missing``），
    整仓门禁连同既有 500+ 用例的回归**一次都没跑过**，而计划看上去是齐的。

    2026-11-09（repair-18）：本文件与 base 合并时，两侧改的是这一段 ——
    ``api_test`` 的断言载荷检查来自本分支，``full_ci`` 的 ``ci_entry``
    检查来自 base。冲突按「两侧意图都保留」解决，于是两条检查挂在同一
    条 if/elif 链上（``elif`` 挂的是 ``api_test``）。**两支都要留着**：
    删掉 ``full_ci`` 那一支，就不再拦「缺 ci_entry 的 full_ci」，那条判据
    会一路跑到 schema 校验才被拒。

    口径与 ``verification_ci_runner.validate_vp`` 一致：入口必须是一个
    **非空字符串**（空串、纯空白、非字符串都算没给）。

    2026-12-01（合并 base）：gap 本身也得**机器可读** —— 每条 gap 以自己的
    code 开头（``VP_DEFINITION_GAP_CODE_*``），散文跟在后面。base 那边的
    ``vp_definition_gaps`` 已经是这个形状，两把尺子读的是**同一份实现**，
    于是本函数也用同一个形状产出缺口：散文那一半可以改，code 那一半不动。
    """
    method = str(item.get("verification_method") or "").strip()
    gaps: List[str] = []
    if method == "api_test":
        gaps.extend(_api_test_assertion_gaps(item))
    elif method == "full_ci":
        # 整仓门禁的判定依据**就是**这条入口的退出码：没有入口，这条 VP
        # 跑不出任何结论 —— 与 ``verification_ci_runner.validate_vp`` 的
        # ``ci_entry_missing`` 口径保持一致。
        entry = item.get("ci_entry")
        if not isinstance(entry, str) or not entry.strip():
            gaps.append(_gap(
                VP_DEFINITION_GAP_CODE_CI_ENTRY_MISSING,
                "full_ci 必须给出 ci_entry"
                "（整仓门禁的判定依据就是这条入口的退出码）",
            ))
    return gaps


def _ci_entry_consistency_gaps(item: Dict[str, Any]) -> List[str]:
    """入口**说得清说不清**（空列表 = 说得清）。

    2026-11-09（VP-025）：入口**跑的是什么**与验收文本**说的是什么**必须对得上，
    否则这条判据"跑绿了"证明的根本不是它声称的那件事。**一条**形式规则
    （不猜语义）：

    * ``ci_entry`` 里的脚本必须是 **repo-relative** —— 绝对路径是某台机器上
      的路径，换个 checkout 就指向别的东西。

    VP-025 的入口写的是绝对路径的 ``scripts/ci_gha.sh``（GHA 派发器，路径写死
    在那台机器上）。以前这里只校验"是不是非空字符串"，于是这种形式冲突静默
    通过 —— 定义被判完整，跑起来才发现入口对不上。

    入口**不在场**时这条不查：「没给入口」和「入口写错了」是两件事，前者
    已经有一条缺口在说话（:func:`_method_payload_gaps`），同一条判据缺两遍话，
    说的还是两件不同的事。

    2026-12-01（合并 base）：本函数是 base 那边的实现，被抽出来是为了让
    :func:`missing_definition_fields`（本分支的尺子）与
    :func:`vp_definition_gaps`（base 的旧口径）读**同一份**缺口 —— 两侧各自
    住一份实现时，本分支的尺子上就少了这条检查，于是 base 那边
    「发号前就拒掉一条入口写死了绝对路径的 full_ci」的行为没了。

    2026-12-14（合并 base 41c4839）：当年还有第二条规则 —— ``expected_result``
    点名的脚本（``*.sh`` / ``*.py``）必须出现在 ``ci_entry`` 的脚本集合里。
    那条**名字匹配**规则**删掉了**，因为它是**代理指标**：它比的是名字，不是
    "入口真的在跑哪件事"。误报的方向很具体：VP-013 的入口是
    ``bash scripts/ci_gate.sh``，而 ``scripts/ci_gate.sh`` 的正文第 24-25 行
    就是 ``exec bash "${SCRIPT_DIR}/ci_gha.sh" "$@"`` —— 转交是真的，名字却在
    ``ci_entry`` 里看不见，于是判据被判"缺脚本"并拦下。漏报的方向同样具体：
    同名空脚本、``expected_result`` 压根不写脚本名、或者只用注释提一句，
    都照样放行。
    现在这件事由 :mod:`vp_definition_audit` 的**语义审计**负责：读入口脚本的
    正文（沿 ``exec`` / ``source`` 委托链 1-2 层），判"这条入口真的在验它
    声称的事"，并要求给出 ``file:line`` 引用。审计**fail-open**（失败/超时/
    拿不准都不拦），只有明确判 ``consistent: false`` 且带引用才产出 gap
    （:data:`VP_DEFINITION_GAP_CODE_CI_ENTRY_SEMANTIC_MISMATCH`）。
    """
    gaps: List[str] = []
    method = str(item.get("verification_method") or "").strip()
    if method != "full_ci":
        return gaps
    entry = item.get("ci_entry")
    if not isinstance(entry, str) or not entry.strip():
        return gaps
    for token in _absolute_script_tokens(entry):
        gaps.append(_gap(
            VP_DEFINITION_GAP_CODE_CI_ENTRY_ABSOLUTE_PATH,
            "full_ci 的 ci_entry 必须是 repo-relative"
            f"（不能是绝对路径）：{token}",
        ))
    return gaps


def _command_tokens(command: str) -> List[str]:
    """把一条命令拆成 token（分词失败时退回空白切分）。

    ``shlex.split`` 在引号不配对时抛 :class:`ValueError` —— 一条写歪的
    ``ci_entry`` 不该把整条判据的检查带崩，所以退回空白切分：切得糙一点，
    但**不抛**。
    """
    try:
        return shlex.split(command)
    except ValueError:
        return command.split()


def _gap(code: str, prose: str) -> str:
    """一条 gap：``<code>: <中文散文>``。

    code 是**机器可读**的那一半（消费方靠它区分 gap 种类），散文是给人读的
    那一半。散文可以改，code 不动 —— 判据"变了就悄悄失效"这条毛病出在散文
    上，不在 code 上。
    """
    return f"{code}: {prose}"


def _script_fragments(command: str) -> List[str]:
    """命令里提到的脚本**片段**（去重保序）。

    认的是 token **内部**的脚本路径，不是整个 token：

    * 脚本名后面粘着中文标点时（``run_ci.sh，全绿``），拿整个 token 取
      basename 得到的是「run_ci.sh，全绿」—— 与验收文本里的「run_ci.sh」
      不相等，一条完全合法的判据被误报成"入口没跑那个脚本"；
    * token 前面带中文标点时（``0：scripts/run_tests.sh``），前缀匹配整个
      落空 —— 点名的脚本被静默漏认，真缺口永远不报。

    漏报比误报更难发现：误报会被人看见（操作者会照着它改），漏报只会让
    一条对不上的判据安静地通过。

    ``VAR=脚本`` 这种写法也归在这里：脚本名在 ``=`` 后面，而 ``=`` 不在正则
    的字符类里，片段自然就是等号之后那截路径。
    """
    fragments: List[str] = []
    for token in _command_tokens(command):
        for match in _SCRIPT_TOKEN_RE.finditer(token):
            fragment = match.group(0)
            if fragment not in fragments:
                fragments.append(fragment)
    return fragments


def _absolute_script_tokens(command: str) -> List[str]:
    """命令里以绝对路径出现的脚本片段。

    只看**脚本**：入口里那条绝对路径可能是环境而不是判据本身
    （``ln -sfn /opt/shared/venv backend/.venv``，VP-022 冻结入口里就有这条）——
    把它算成"入口写死了路径"是假话，而假话比没有话更贵。

    报出去的是**片段本身**（``/abs/run_ci.sh``），不是它所在的整个 token：
    ``SCRIPT=/abs/run_ci.sh`` 的片段是那条路径，token 是赋值。
    """
    tokens: List[str] = []
    for fragment in _script_fragments(command):
        if not os.path.isabs(os.path.expanduser(fragment)):
            continue
        if fragment not in tokens:
            tokens.append(fragment)
    return tokens


def vp_definition_gaps(
    vp: Dict[str, Any],
    *,
    target_paths: Optional[Iterable[str]] = None,
    repo_root: Optional[Any] = None,
    require_code_review_target: bool = False,
) -> List[str]:
    """这条 VP 还差什么才能算一条**完整**的定义（空列表 = 完整）。

    "完整"是执行器能判它的最低要求：**有标题**（说清要断言什么），
    **方法在 ``SUPPORTED_METHODS`` 里**（框架会照它跑），**方法自己必需的
    判据载荷在场**（``full_ci`` 的 ``ci_entry``）。缺任何一样，这条 VP 就
    跑不出结论 —— 重做交付物也救不了它，只能由操作者重新表达。

    2026-10-24（VP-031）：这个判据以前只存在于护栏
    （``verification_agent._plan_delta_guard``），也就是**发号之后**才检查：
    号已经发出去了，条目却被整条丢掉，于是分配账本上留下一个没有定义的
    占位 id。把判据提到发号之前，缺定义的条目连号都拿不到。

    2026-11-06（VP-018）：``api_test`` 的断言载荷也在这里查。裸成员名
    （``json_path: "decision_id"``）不是路径 —— 执行器解析不出来，那条
    判据跑出来的失败是「subject not found」，读起来像产品缺陷（VP-018 就是
    这么被修了一轮，其实产品完全正常）。路径写法在**发号之前**就要说清。

    2026-10-29（判据合成一条）：本分支把「发号前用哪把尺子、分派前用哪把
    尺子」合成**一份**（:func:`missing_definition_fields`，它多查一样
    ``expected_result``）。这条函数留作**旧口径** —— 「这条 VP 能不能跑」
    （标题 + 方法 + 方法载荷），不查 ``expected_result``。两把尺子读的是
    同一份实现：方法载荷那部分在 :func:`_method_payload_gaps` 里。

    2026-11-09（VP-025）：入口**给了**还不够，它还得**说得清**。一条
    **形式**规则（不猜语义）：

    * ``ci_entry`` 里的脚本必须是 **repo-relative** —— 绝对路径是某台机器上
      的路径，换个 checkout 就指向别的东西。

    ``expected_result`` 点名的脚本（``*.sh`` / ``*.py``）必须出现在
    ``ci_entry`` 的脚本集合里 —— 这条规则曾经在这里（VP-025 的第二条），
    **2026-12-14 被删掉了**：它是**名字匹配**的代理指标，既会误报（入口经
    ``exec`` 转交到另一个脚本时，那个脚本名不在 ``ci_entry`` 里，转交却是
    真的），也会漏报（同名空脚本、验收文本压根不写脚本名）。现在这件事由
    :mod:`vp_definition_audit` 的**语义审计**负责 —— 读入口脚本的正文（沿
    ``exec`` / ``source`` 委托链 1-2 层），判「入口真的在验它声称的事」，
    要求给出 ``file:line`` 引用，失败/拿不准一律 fail-open。

    2026-11-24（VP-005）：gap 本身也得**机器可读**。每条 gap 以自己的 code
    开头（``VP_DEFINITION_GAP_CODE_*``），散文跟在后面：消费方靠 code 区分
    gap 种类，不靠猜中文关键字 —— 文案一改，判据就跟着失效，而失效的方向
    通常是"悄悄不再报"。

    只读词汇表，不改任何东西 —— VP 的声明字段不可变：判据写错或缺失时由
    操作者重新表达，执行器不替它发明。

    ``target_paths`` 与 ``repo_root`` 是 **2026-12-23** 加的两个可选参数 ——
    签名向后兼容（不传就还是那一个参数）：

    * ``target_paths`` —— 本轮新增任务的 ``files_to_modify`` 并集。给了它，
      ``code_review`` 的审查对象还必须**落在本轮改动范围内**（见
      :func:`_code_review_target_gaps` 的规则 2）。不给就不跑规则 2。
    * ``repo_root`` —— 仓库根。给了它，``code_review`` 点名的路径还必须在
      仓库里**真实存在**（规则 1）。不给就只认路径形状。

    ``require_code_review_target``（2026-12-23，默认 ``False``）是**规则 1
    本身的开关**：它管的是"code_review 的 ``expected_result`` 必须点名审查
    对象文件"这条**生成侧**约束要不要跑。

    * **只有新增 VP 的判据校验会把它打开**（:func:`apply_delta` 传
      ``True``）—— 新生成的 ``code_review`` 必须点名审查对象，写不出来就
      不该发号。
    * **分派护栏不打开它**（:func:`verification_agent.vp_dispatch_gaps` 走
      默认）。它校验的是**既有计划里的条目**：把规则 1 用在那里等于**追溯**
      否决老计划 —— 一条 2026-12-23 之前写下的散文判据（"citations.json
      给出……出处"）会被整批判成 BLOCKED / criterion_defect，把老计划打死。
      这些旧 VP 本来就因为 ``_expected_paths`` 为空而跳过对题检查，不会
      误判。

    所以这条规则的生效面是**生成侧**，不是"所有 code_review"。
    """
    gaps: List[str] = []
    title = str(vp.get("title") or "").strip()
    if not title:
        gaps.append(_gap(
            VP_DEFINITION_GAP_CODE_MISSING_TITLE,
            "缺少 title（没有标题就没有判据）",
        ))
    method = str(vp.get("verification_method") or "").strip()
    # 2026-12-01（合并 base）：方法清单**只有一份** —— :func:`supported_methods`
    # （它去 :mod:`verification_subagent` 取那一份唯一的清单）。base 那边在
    # 本函数里另做了一次局部 import；两处读的是同一份列表，用同一个入口
    # 读就不必再记一次「清单在哪」。
    if method not in supported_methods():
        gaps.append(_gap(
            VP_DEFINITION_GAP_CODE_UNSUPPORTED_METHOD,
            f"verification_method {method or '(missing)'} 不在 "
            f"{list(supported_methods())} 里",
        ))
    # 2026-11-09（repair-18）：本文件与 base 合并时，两侧改的是这一段 ——
    # ``api_test`` 的断言载荷检查来自本分支，``full_ci`` 的 ``ci_entry``
    # 检查来自 base。**两支都要留着**：删掉 ``full_ci`` 那一支，
    # ``vp_definition_gaps`` 就不再拦「缺 ci_entry 的 full_ci」，那条判据
    # 会一路跑到 schema 校验才被拒。
    #
    # 2026-12-17（合并 base 41c4839）：两支已经**不是**一条 if/elif 链上
    # 的两个分支了 —— 它们各自住进了 :func:`_method_payload_gaps`
    # （``api_test`` 断言载荷 + ``full_ci`` 缺 ci_entry）与
    # :func:`_ci_entry_consistency_gaps`（入口写死了绝对路径），
    # 本分支的「两把尺子读的是**同一份**实现」那条约定因此**继续成立**，
    # 而 base 那边的机器可读 code 形状也一并带过来（散文那一半可以改，
    # code 那一半不动）。
    gaps.extend(_method_payload_gaps(vp))
    # 2026-12-01（合并 base）：入口**说得清说不清**的那条形式规则住在
    # :func:`_ci_entry_consistency_gaps` —— 与 :func:`missing_definition_fields`
    # 读的是**同一份实现**（发号前与分派前看同一份缺口）。
    gaps.extend(_ci_entry_consistency_gaps(vp))
    # 2026-12-23（合并 base 6fca90ee）：base 那边的第三条分支是
    # ``code_review`` —— ``expected_result`` 必须点名审查对象文件。
    #
    # 判据是验收判据 —— 它说审的是谁，框架就按它对题。点名不到位时，
    # 对题检查会拿判据里**恰好存在**的那个文件（往往是判据括号里顺带提到
    # 的工具脚本）当审查对象，于是裁决没写那个名字就被改判 FAILED。
    # 与"缺 ci_entry 的 full_ci"同级：点不到名就不该发号。
    #
    # 为什么**不**在分派护栏上跑这条规则：分派护栏
    # （``verification_agent.vp_dispatch_gaps``）校验的是**既有计划里
    # 的条目**。在那里跑等于**追溯**否决老计划 —— 一条 2026-12-23 之前
    # 写下的散文判据（"citations.json 给出……出处"）会被整批判成
    # BLOCKED / criterion_defect，把老计划打死。那些旧 VP 本来就因为
    # ``_expected_paths`` 为空而跳过对题检查，不会误判。
    #
    # 目标只约束**生成侧**（新生成的 code_review 必须点名审查对象），
    # 不追溯否决既有 plan 的旧 VP。
    #
    # 2026-12-24（合并 base 6fca90ee）：两侧的意图**都**留着 —— 本分支的
    # 两条 helper 调用（``api_test`` 断言载荷 + ``full_ci`` 的 ``ci_entry``
    # 与绝对路径）**不动**，base 那边的 ``code_review`` 分支**加在它们
    # 之后**（不是同一条 if/elif 链上的第三个分支 —— 三条检查互不遮蔽：
    # ``api_test`` 与 ``full_ci`` 走 helper，``code_review`` 走自己的规则）。
    if method == "code_review" and require_code_review_target:
        gaps.extend(_code_review_target_gaps(
            vp, target_paths=target_paths, repo_root=repo_root,
        ))
    return gaps


def inherited_expected_result(item: Any, points: Iterable[Any]) -> str:
    """替换条目从被替换那条**继承**的预期结果（没有就空串）。

    2026-10-29（VP-035）：编排器（``verification/orchestrator.py`` 的
    ``_apply_criterion_replacement``）只把**提案**的标题、方法与载荷搬进
    增量条目 —— 提案的 ``expected_result`` 没有被搬过来。于是发号前的闸门
    （要求三样齐全，见 :func:`missing_definition_fields`）会把每一个替换
    条目都拒掉，「作废旧 VP + 新增一条」这条路整个不存在：判据坏了就只
    能一直坏着。

    规矩与编排器那边一致：**提案写了以提案为准，提案没写就继承被替换那条
    的**（继承，而不是凭空发明）。只对**替换**条目生效 —— 普通新增缺预期
    结果仍然拿不到号（见 :func:`missing_definition_fields`）。

    Args:
        item: 一条增量条目。只有带 ``replacement_for`` 的条目才有继承
            可言；其余条目一律返回空串。
        points: 计划里已有的 VP（``verification_points``）。

    Returns:
        被替换那条的预期结果；条目不是替换、找不到被替换的那条、或者那条
        本身没有预期结果时，都是空串。
    """
    if not isinstance(item, dict):
        return ""
    replaced_id = str(item.get(REPLACEMENT_FOR_FIELD) or "").strip()
    if not replaced_id:
        return ""
    for vp in points or ():
        if not isinstance(vp, dict):
            continue
        if str(vp.get("id") or "").strip().upper() != replaced_id.upper():
            continue
        return str(vp.get("expected_result") or "").strip()
    return ""


def current_git_head(project_dir: Optional[Path]) -> str:
    """``project_dir`` 当前的 git HEAD（取不到就返回空串）。

    空串意味着"不知道判它的是哪次提交" —— 调用方据此走"无法证明出处"
    那一条路（与 :mod:`verification_verdict_provenance` 的"没有指纹 =
    失效"同一个方向）。

    只读一次 git，不写任何东西；git 不可用（不是仓库、没有 git）时
    安静地返回空串 —— 记不出 HEAD 不该拦住一轮验证。
    """
    if not project_dir:
        return ""
    try:
        proc = subprocess.run(
            ["git", "-C", str(project_dir), "rev-parse", "HEAD"],
            capture_output=True,
            text=True,
            timeout=15,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return ""
    if proc.returncode != 0:
        return ""
    return proc.stdout.strip()


def materialize_plan(
    plan_data: Dict[str, Any],
    plan_file: Path,
    *,
    head: str = "",
) -> Dict[str, Any]:
    """把计划**原子**写回 ``verification_plan.json``。

    为什么必须落盘：增量评估发出去的 id 只有带着定义落进计划文件，下
    一轮（以及任何别的进程）才知道"VP-031 到底要验什么"。只在内存里发号
    的话，执行器看到的是一份没有这条定义的计划 —— 它无定义可分派，那条
    VP 既没跑、也没被记成"跑不了"，只剩一条历史失败被沿用（VP-031）。

    写失败**不抛**：这一轮照常继续（内存里的计划仍然完整），但摘要里
    会记下失败原因 —— 静默的写失败正是"定义没落盘"这类事故的成因。

    Returns:
        ``{"written": bool, "path": str, "head": str, "error": str}``
    """
    result: Dict[str, Any] = {
        "written": False,
        "path": str(plan_file),
        "head": head,
        "error": "",
    }
    try:
        atomic_write_json(
            plan_file, plan_data, indent=2, ensure_ascii=False, reraise=True,
        )
    except Exception as exc:  # noqa: BLE001 — 写不下去不能毁掉这一轮
        result["error"] = f"{type(exc).__name__}: {exc}"
        return result
    result["written"] = True
    return result


#: 每一条 ``json_path`` 都必须以它开头。
#:
#: 2026-11-06（VP-018）：执行器解析的是 ``$.a.b`` 这一族路径 —— 裸成员名
#: （``a``）**不是**路径，它解析不出来。于是那条断言报的是「subject not
#: found」，读起来像产品没返回那个字段，而响应体里其实什么都有（VP-018 的
#: 四条断言就是这么被误判成产品缺陷、整整修了一轮的）。判据写错这件事本身
#: 是信号，必须在**校验层**就说出来。
JSON_PATH_ROOT = "$"


def json_path_root_error(path: Any) -> Optional[str]:
    """``path`` 不是一条可用的 ``json_path`` 时的原因；可用则返回 ``None``。

    可用 = 以 ``$`` 开头（``$.a`` / ``$.a[0].b``）。裸成员名（``a``）不是
    路径：执行器解析不出来，断言于是报「subject not found」—— 读起来像产品
    没返回那个字段，其实字段就在响应体里。

    这条要求在**校验层**（:func:`vp_definition_gaps`）就该说出来：判据写错是
    判据的问题，不是交付物的问题，让它在执行期变成 4 条看不懂的失败，只会让
    下一轮把同一件事再当成产品缺陷修一遍。

    2026-11-08：这段实现原本住在 ``verification_api_runner`` 里。那个模块是
    本仓的**冻结面**（``backend/tests/static_gates/
    test_verification_mode_scope_gates.py`` 把它整份钉在基线上），改动它会
    让整仓门禁失败。于是判据搬到这里 —— 本模块不在冻结面里，且它才是真正
    下发判据的地方：写不进来的判据**到不了**执行器，"裸路径悄悄通过"因此
    在机制上不成立，而不只是"多半不会"。
    """
    if not isinstance(path, str) or not path.strip():
        return "json_path 必须是非空字符串"
    if not path.startswith(JSON_PATH_ROOT):
        return (
            f"json_path 必须以 `{JSON_PATH_ROOT}` 开头（收到 {path!r}）；"
            f"应写成 `{JSON_PATH_ROOT}.{path}`"
        )
    return None


def _api_test_assertion_gaps(vp: Dict[str, Any]) -> List[str]:
    """``api_test`` 的断言载荷里，写法用不了的地方。

    只查 ``json_path``：它必须是带 ``$`` 根的路径（``$.decision_id``）。
    裸成员名解析不出来，判据因此跑不出结论 —— 而它跑出来的失败长成
    「subject not found」的样子，读起来像产品没返回字段。

    其余的键（主体 / 比较符 / 空比较符）由 ``verification_api_runner`` 的
    schema 校验管：护栏（``verification_agent._plan_delta_guard``）在落盘前
    还会再查一遍，两道关卡看的是同一份词汇表。
    """
    assertions = vp.get("assertions")
    if not isinstance(assertions, list):
        return []
    gaps: List[str] = []
    for index, assertion in enumerate(assertions):
        if not isinstance(assertion, dict) or "json_path" not in assertion:
            continue
        reason = json_path_root_error(assertion.get("json_path"))
        if reason is not None:
            gaps.append(_gap(
                VP_DEFINITION_GAP_CODE_API_TEST_ASSERTION,
                f"assertions[{index}].{reason}",
            ))
    return gaps


# ---------------------------------------------------------------------------
# code_review 的审查对象（2026-12-23）
# ---------------------------------------------------------------------------
#
# 审查对象由 ``expected_result`` 点名 —— 判据是验收判据，它说审的是谁，框架
# 就按它对题。``covers_paths`` 只是**范围**（这条 VP 管哪一片代码），不是
# 权威数据源，所以生成侧必须把审查对象写进判据本身。
#
# 下面这套抽取只认**仓库相对**的文件路径形状：带目录、带扩展名
# （``tests/security/test_db_permissions.py``、``scripts/ci/check_skips.py``）。
# 不算的：
#
# * ``<fake>/...`` 这类**占位路径** —— 尖括号里不是真文件；
# * 裸文件名（``x.py``）—— 没有目录，说不清是仓库里的哪个文件；
# * 绝对路径（``/usr/lib/x.py``）—— 那是某台机器上的路径。
#
# 抽取逻辑是独立的一份小实现，**不 import** ``verification_evidence``：那个
# 模块是**读侧**（对题检查），本模块是**写侧**（判据校验），两者各自演进 ——
# 让写侧依赖读侧，会把一条读侧的改动变成写侧的改动，也把一个本不该有的依赖
# 引进判据下发这条路。
_REVIEW_TARGET_RUN_RE = re.compile(r"[A-Za-z0-9_.\-/<>]+")
_REVIEW_TARGET_EXT_RE = re.compile(r"\.[A-Za-z][A-Za-z0-9]*$")


def _review_target_paths(text: str) -> List[str]:
    """``text`` 里点名的**仓库相对**文件路径（去重、保序）。

    形状是"带目录、带扩展名"的路径（见上面的说明）。下面这些**不算**：

    * ``<fake>/...`` 之类的占位路径（整段含尖括号 → 丢掉）；
    * 裸文件名（没有目录）；
    * 绝对路径与带 ``..`` 的路径（不是仓库相对路径）。
    """
    paths: List[str] = []
    for match in _REVIEW_TARGET_RUN_RE.finditer(text or ""):
        candidate = match.group(0).strip().rstrip(".-")
        while candidate.startswith("./"):
            candidate = candidate[2:]
        if not candidate or candidate.startswith("/"):
            continue
        segments = candidate.split("/")
        if any("<" in segment or ">" in segment for segment in segments):
            continue
        if any(segment in ("", ".", "..") for segment in segments):
            continue
        if len(segments) < 2:
            continue
        if not _REVIEW_TARGET_EXT_RE.search(segments[-1]):
            continue
        if candidate not in paths:
            paths.append(candidate)
    return paths


def _normalize_repo_path(value: Any) -> str:
    """一条路径的**比较用**写法：统一 ``/``、去首尾 ``./`` 与末尾 ``/``。"""
    text = str(value or "").strip().replace("\\", "/")
    while text.startswith("./"):
        text = text[2:]
    return text.rstrip("/")


def _path_hits_target(named: str, target: str) -> bool:
    """``named`` 点名的文件算不算命中 ``target``（本轮改动的文件）。

    命中 = 两条路径**相等**，或者一条是另一条的**目录前缀**（点名了目录下的
    文件，或点名了目录本身）。
    """
    left = _normalize_repo_path(named).lower()
    right = _normalize_repo_path(target).lower()
    if not left or not right:
        return False
    if left == right:
        return True
    return left.startswith(right + "/") or right.startswith(left + "/")


def _repo_path_exists(repo_root: Any, relative: str) -> bool:
    """``relative`` 是不是 ``repo_root`` 下**真实存在**的文件。"""
    if repo_root is None:
        return False
    try:
        root = Path(str(repo_root)).resolve()
        target = (root / relative).resolve()
        target.relative_to(root)
    except (ValueError, OSError, RuntimeError, TypeError):
        return False
    return target.exists()


def _code_review_target_gaps(
    vp: Dict[str, Any],
    *,
    target_paths: Optional[Iterable[str]] = None,
    repo_root: Optional[Any] = None,
) -> List[str]:
    """``code_review`` 的 ``expected_result`` 有没有点名审查对象文件。

    两条规则：

    1. **点名**：``expected_result`` 里至少有一个仓库相对的文件路径
       （``tests/security/test_db_permissions.py`` 这种形状）。给了
       ``repo_root`` 时，那条路径还必须在仓库里**真实存在** —— 写一个不存在的
       路径不算点名。
    2. **点在范围内**：调用方给了 ``target_paths``（本轮新增任务的
       ``files_to_modify`` 并集）时，点名的路径里至少有一个要**落在本轮改动
       范围内**。点了一个真实存在、但本轮根本没改的文件，等于审错了对象。

    没有 ``target_paths`` 时只跑规则 1 —— 规则 2 需要"本轮改了什么"这个
    事实，没有它就不该拦。
    """
    gaps: List[str] = []
    named = _review_target_paths(str(vp.get("expected_result") or ""))
    if repo_root is not None:
        named = [
            path for path in named if _repo_path_exists(repo_root, path)
        ]
    if not named:
        gaps.append(_gap(
            VP_DEFINITION_GAP_CODE_CODE_REVIEW_NO_REVIEW_TARGET,
            "code_review 的 expected_result 必须点名审查对象文件路径"
            "（仓库内、相对仓库根的真实文件，形如"
            "「审查对象：tests/security/example.py」）；"
            "只写函数名/常量名、<占位>/... 这类不存在的路径，"
            "或在判据括号里顺带提到某个工具脚本，都不算点名审查对象",
        ))
        return gaps

    targets = [
        str(target).strip()
        for target in (target_paths or [])
        if str(target or "").strip()
    ]
    if not targets:
        return gaps
    if not any(
        _path_hits_target(path, target)
        for path in named
        for target in targets
    ):
        gaps.append(_gap(
            VP_DEFINITION_GAP_CODE_CODE_REVIEW_NO_REVIEW_TARGET,
            "code_review 的 expected_result 点名的审查对象不在本轮改动范围内："
            "点名了 {}，本轮改动的是 {}".format(
                "、".join(named), "、".join(targets),
            ),
        ))
    return gaps


# ---------------------------------------------------------------------------
# 结果契约
# ---------------------------------------------------------------------------


@dataclass
class PlanDelta:
    """增量评估结果。``rejected_modifications`` 是审计用：LLM 试图改动
    已有 VP 时在这里留痕（可回溯）。"""

    added: List[Dict[str, Any]] = field(default_factory=list)
    obsoleted: List[Dict[str, Any]] = field(default_factory=list)
    rejected_additions: List[Dict[str, Any]] = field(default_factory=list)
    rejected_obsoletes: List[Dict[str, Any]] = field(default_factory=list)
    rejected_modifications: List[Dict[str, Any]] = field(default_factory=list)
    raw: Dict[str, Any] = field(default_factory=dict)

    @property
    def is_empty(self) -> bool:
        return not self.added and not self.obsoleted

    def to_dict(self) -> Dict[str, Any]:
        return {
            "added": list(self.added),
            "obsoleted": list(self.obsoleted),
            "rejected_additions": list(self.rejected_additions),
            "rejected_obsoletes": list(self.rejected_obsoletes),
            "rejected_modifications": list(self.rejected_modifications),
        }


# ---------------------------------------------------------------------------
# 提示词
# ---------------------------------------------------------------------------

DELTA_SYSTEM_PROMPT = f"""你是资深测试架构师，负责维护一份**已经存在**的验证计划（VP 清单）。

本轮你的唯一职责是判断：这份计划需不需要**新增**或**废弃**验证点。
**只允许这两个动作。**

硬规则（违反即作废）：

1. **绝不修改已有验证点**——标题、断言、方法都不许改。
   已有 VP 的判定依据一旦改动，它此前挣到的通过结论会因出处指纹失效而作废，
   导致整轮重跑。需要改判据时由操作者显式重新生成计划，不在你的职责内。

   **唯一的豁免（其余硬规则一律照旧）**：只有**主题外**的验证点可以被真正移除
   —— 也就是相关性判定结果为 ``llm_irrelevant``、且移除记录**审计已落盘**
   （已经追加写进移除审计文件）的那一条，由框架在归档之后移除。除此之外一律
   只废弃标记、不删除：判定不可用（兜底按相关处理）、审计写不进去、或判定理由
   不是「主题外」—— 都不构成移除理由。**这个豁免不由你执行**，你只输出 add /
   obsolete。
2. **新增必须有依据**：每条新增都要指出它对应哪条验收标准、哪个本轮新增
   的任务、或哪个本轮改动引入的新行为。没有依据的新增一律不接受。
3. **废弃要谨慎**：只有当该验证点对应的功能/验收标准已不存在或被明确移除
   时才废弃。废弃是标记，不是删除（保留审计痕迹）。
4. 验证点是**黑盒验收**视角：从用户可见行为、公开接口、真实链路出发。
   **不要**新增"再跑一遍单元测试"这类与执行阶段重复的开发自测。
5. 数量以现实为准，不设上限；但宁缺毋滥——没有依据就不要加。
6. **方法与阶段必须配套**。验证点里**没有**"可执行命令"字段 —— 判据由
   方法自己决定，由框架或证据核对来判定：

   | 方法 | 阶段 | 用途 |
   |---|---|---|
   | `api_test` | 1 | 打真实接口、按断言判定（框架执行，无 LLM） |
   | `code_review` | 1 | 代码审查，必须给出可核对的引用（citations） |
   | `ui_validation` | 1 | 浏览器实测单条交互 |
   | `e2e` | **2** | 真实浏览器跑完整链路 |
   | `full_ci` | **2** | 整仓门禁（lint + 全部测试），必须给 `ci_entry` 指向仓库自己的 CI 入口 |

   `e2e` / `full_ci` **只用于 Phase 2**；写在 Phase 1 上会被就地提升到
   Phase 2。**「Nightly CI 全过」这类整仓门禁属于 Phase 2**，不要写成
   Phase 1 —— 写在 Phase 1 会让它在每条子功能都没验完时就开跑，把整轮堵死。
   新增的验证点默认落 Phase 1，只有这类全量关卡才写
   `"verification_phase": 2。

7. **`api_test` 必须自带判据载荷**。只给标题和预期结果的 `api_test` 等于
   没给：`request` / `assertions` 缺失时它跑不出任何结论，会被框架整条丢弃。
   每条新增的 `api_test` 必须写全：
   - `request`：`{{"method": "GET", "url": "{{{{svc.<name>.url}}}}/<path>",
     "headers": {{...}}, "body": null, "timeout_seconds": 30}}`。服务地址用
     占位符 `{{{{svc.<name>.url}}}}`，不要写死端口。
   - `assertions`：非空数组。每条断言**恰好一个**主体，主体只能是
     `status` / `header` / `json_path` / `body_contains` /
     `body_not_contains`；`header` 与 `json_path` 还必须再给一个比较符
     （`equals` / `contains` / `not_contains` / `exists` / `length_gte` / …），
     而 `status` / `body_contains` / `body_not_contains` 自带期望值，不要再
     加比较符。
   - **`json_path` 必须以 `$` 开头**：`$.decision_id` / `$.items[0].id`。
     裸成员名（`decision_id`）**不是**路径 —— 框架解析不出来，那条断言会
     报「subject not found」，读起来像产品没返回字段，而字段其实就在响应
     体里。写错路径的新增会被挡在计划之外（连 id 都不会发出去）。

8. **打 `{_GUARDED_PREFIX}` 的请求必须带上仓库强制的守卫头**：
   `{GUARD_HEADER_SPEC}`（见 `backend/request_guard.py`）。不带这个头的
   `{_GUARDED_PREFIX}` 请求一律 403，响应体是错误信封而不是业务数据 ——
   那样写出来的断言永远不可能满足。
   反过来，「缺该头 → 403」本身可以是**另一条**验证点的判据；两条互不影响，
   不要因为要给新验证点补这个头就去改那条守卫验证点。

9. **已有验证点的请求规格写错了怎么办**：**作废它 + 新增一条正确的**，
   不要改它（硬规则 1）。最常见的场景就是硬规则 8：已有 `api_test` 漏了那个
   请求头，它的断言因此永远无法满足。这时在 `obsolete` 里写明原因把它标记
   掉，同时在 `add` 里给出表达正确的那一条（`request` 与 `assertions` 写全）。
   作废是标记不是删除，审计痕迹要留着。

10. **每条新增必须自带完整定义**：标题、方法、预期结果三样缺一不可（方法
    只能是上表里的五个）。缺任何一样，这条新增**不会占号** —— 2026-10-26：
    占了号却没有定义的验证点谁也分派不了，它此前挣到的失败还会被沿用成
    别的轮次的结论。**`full_ci` 还必须自带 `ci_entry`**：整仓门禁的判定依据
    **就是**这条入口的退出码 —— 没有入口的 `full_ci` 跑不出任何结论，框架会
    在**发号之前**就把它整条拒掉（"缺 ci_entry"），连一个 id 都拿不到。写一
    条对项目 CI 适配脚本的调用（例如 `bash scripts/ci_gate.sh`），不要写内联
    复合命令。

11. **`code_review` 的 `expected_result` 必须点名审查对象文件**。一条
    `code_review` 的 `expected_result` 要**以审查对象开头**：先写清被审查的
    **仓库内文件路径**（相对仓库根，取自本轮新增任务的 `files_to_modify`），
    再写逐条判据。例如：

    `"expected_result": "审查对象：tests/security/example.py —— ① …；② …"`

    下面这些**都不算**点名审查对象：

    - 只写函数名 / 常量名（`check_db_permissions()`、`DB_ROLE`）；
    - `<fake>/...` 这类**仓库里根本不存在的占位路径**；
    - 在判据的括号里**顺带提到**某个工具脚本（`scripts/ci/check_skips.py`）。

    框架只以 `expected_result` 里点名的**仓库中真实存在的文件**作为「这次
    到底审了谁」—— 点错了对象，裁决就会因为"没提到那个文件"而被改判
    FAILED。审查对象必须是**仓库里真实存在**、且属于**本轮改动范围**的
    文件；点不到名（或点名了本轮根本没改的文件）的 `code_review`，它连 id
    都拿不到。

输出必须是**纯 JSON**（不要 markdown 代码块）：

{{
  "add": [
    {{
      "title": "验证点标题",
      "related_prd_criteria": "对应的验收标准 / 任务 id / 新行为说明",
      "verification_method": "api_test|code_review|ui_validation|e2e|full_ci",
      "verification_phase": 1,
      "priority": "medium",
      "expected_result": "审查对象：tests/security/example.py —— 逐条判据写在这里",  // code_review 的形状：必须点名审查对象文件
      "reason": "为什么现在需要新增它（依据）",
      "request": {{                      // api_test 必填
        "method": "GET",
        "url": "{{{{svc.api.url}}}}/api/items",
        "headers": {{"Accept": "application/json", "{_REQUEST_HEADER}": "{_REQUEST_HEADER_VALUE}"}},
        "body": null,
        "timeout_seconds": 30
      }},
      "assertions": [                    // api_test 必填
        {{"name": "状态码", "status": 200}},
        {{"name": "响应类型是 JSON", "header": "content-type", "contains": "json"}}
      ],
      "ci_entry": "bash scripts/ci_gate.sh"   // full_ci 必填
    }}
  ],
  "obsolete": [
    {{"id": "VP-0NN", "reason": "为什么不再需要它"}}
  ]
}}

没有需要增减的，就输出 {{"add": [], "obsolete": []}} —— 这是最常见的答案。
"""


def build_delta_prompt(
    plan_data: Dict[str, Any],
    new_tasks: List[Dict[str, Any]],
    acceptance: List[str],
    round_number: int,
) -> str:
    """构造增量评估的用户提示词。"""
    lines: List[str] = [f"当前验证轮次：第 {round_number} 轮", ""]

    lines.append("## 现有验证点清单（禁止修改其中任何一条）")
    for vp in plan_data.get("verification_points") or []:
        if not isinstance(vp, dict):
            continue
        flag = " [已废弃]" if vp.get(OBSOLETE_FIELD) else ""
        lines.append(
            f"- {vp.get('id')}{flag}｜{vp.get('verification_method', '')}"
            f"｜{str(vp.get('title', ''))[:80]}"
            f"｜依据：{str(vp.get('related_prd_criteria', ''))[:120]}"
        )
        # 请求规格也要进提示词。增量 LLM 只有看得见那条请求长什么样，才发现
        # 得了「它的请求规格漏了仓库强制的请求头」——而漏头会让断言永远无法
        # 满足。没有这一段，漏头这件事**不可见**，也就无从作废它。
        request = vp.get("request")
        if isinstance(request, dict):
            headers = request.get("headers") or {}
            header_text = "、".join(
                f"{name}: {value}" for name, value in headers.items()
            ) or "（无）"
            lines.append(
                f"  └ 请求：{request.get('method', '')} "
                f"{request.get('url', '')}｜请求头：{header_text}"
            )
    lines.append("")

    lines.append("## 本轮新增的任务（执行阶段新加的工作，可能缺少覆盖）")
    if new_tasks:
        for task in new_tasks:
            # 2026-10-24：描述**不再截断**。描述是「新增必须有依据」的依据
            # 来源：截断到 200 字，增量 LLM 只能猜一个请求规格出来，而不是照
            # 着任务真正要求的接口写 —— 于是新增的 api_test 拿不到判据载荷。
            #
            # 2026-12-23：带上 ``files_to_modify``。一条 `code_review` 的
            # `expected_result` 必须点名**审查对象文件**，而审查对象就是本轮
            # 改的那个文件 —— 增量 LLM 看不见它，就只能猜（或者写一个
            # `<fake>/...` 占位路径）。任务清单里没有这一列时，"点名审查
            # 对象"这条硬规则根本无从遵守。
            line = (
                f"- {task.get('id')}｜{str(task.get('title', ''))[:80]}"
                f"｜{str(task.get('description', ''))}"
            )
            files = task_files_to_modify(task)
            if files:
                line += "｜files_to_modify: {}".format(", ".join(files))
            lines.append(line)
    else:
        lines.append("（无）")
    lines.append("")

    lines.append("## PRD 验收标准")
    if acceptance:
        for item in acceptance:
            lines.append(f"- {str(item)[:200]}")
    else:
        lines.append("（未读取到验收标准）")
    lines.append("")

    lines.append(
        "请判断是否需要新增或废弃验证点。记住：修改已有验证点是被禁止的；"
        "新增必须给出依据；没有需要增减时返回空的 add / obsolete。"
    )
    lines.append(
        "如果某条已有验证点的**请求规格写错了**（最常见的是打 "
        f"{_GUARDED_PREFIX} 却漏了 {GUARD_HEADER_SPEC} 这个必需请求头，"
        "断言因此永远无法满足），**不要改它**：在 obsolete 里写明原因把它作废掉，"
        "同时在 add 里新增一条表达正确的（request 与 assertions 都要写全）。"
    )
    lines.append(
        "唯一的例外是**主题外**的验证点：相关性判定结果为 `llm_irrelevant`、"
        "且移除记录**审计已落盘**的那一条，由框架在归档之后移除。除此之外，"
        "废弃只标记、不删除 —— 你不要输出任何删除动作。"
    )
    return "\n".join(lines)


# ---------------------------------------------------------------------------
# 解析与应用
# ---------------------------------------------------------------------------


def parse_delta_payload(
    raw: Any, plan_data: Dict[str, Any],
    reserved_ids: Optional[Iterable[str]] = None,
) -> PlanDelta:
    """把 LLM 返回的 JSON 规整成 :class:`PlanDelta`，并在此处执行硬约束。

    就地执行的约束：

    * ``add`` 里带 ``id`` 且该 id 已存在 → 视为"试图修改已有 VP"，拒绝并记入
      ``rejected_modifications``。
    * ``add`` 缺 ``reason`` → 拒绝（"新增必须有依据"）。
    * ``obsolete`` 指向不存在的 id／已废弃的 id → 记入 ``rejected_additions``
      之外的拒绝清单（复用 ``rejected_modifications`` 会混淆语义，这里同样
      归入 ``rejected_additions`` 之外的记录，但保留原始项）。

    ``reserved_ids`` 是历轮分配出去、但不在 ``plan_data`` 里的 id（增量条目
    只活在内存里）。复用它们同样等于「顶掉一条已经跑过/判过的验证点」，所以
    与复用基础计划里的 id 一样按"试图修改已有 VP"拒绝。
    """
    delta = PlanDelta(raw=raw if isinstance(raw, dict) else {})
    if not isinstance(raw, dict):
        return delta

    existing_ids = {
        str(vp.get("id"))
        for vp in plan_data.get("verification_points") or []
        if isinstance(vp, dict)
    }
    reserved = {str(rid) for rid in (reserved_ids or ())}
    taken_ids = existing_ids | reserved
    already_obsolete = {
        str(vp.get("id"))
        for vp in plan_data.get("verification_points") or []
        if isinstance(vp, dict) and vp.get(OBSOLETE_FIELD)
    }

    for item in raw.get("add") or []:
        if not isinstance(item, dict):
            continue
        if not str(item.get("title", "")).strip():
            delta.rejected_additions.append(
                {"item": item, "why": "缺少 title"}
            )
            continue
        item_id = item.get("id")
        if item_id and str(item_id) in taken_ids:
            # 用户硬约束：不允许修改已有 VP。
            delta.rejected_modifications.append(
                {"id": str(item_id), "item": item,
                 "why": (
                     "试图复用已有 VP id（等价于修改已有验证点）"
                     if str(item_id) in existing_ids
                     else "试图复用历轮已分配的 VP id（增量 id 必须跨轮单调）"
                 )}
            )
            continue
        if not str(item.get("reason", "")).strip():
            delta.rejected_additions.append(
                {"item": item, "why": "缺少 reason（新增必须有依据）"}
            )
            continue
        delta.added.append(dict(item))

    for item in raw.get("obsolete") or []:
        if not isinstance(item, dict):
            continue
        vp_id = str(item.get("id", ""))
        if not vp_id or vp_id not in existing_ids:
            delta.rejected_obsoletes.append(
                {"item": item, "why": f"obsolete 指向不存在的 VP：{vp_id!r}"}
            )
            continue
        if vp_id in already_obsolete:
            continue  # 幂等：已经废弃过的不重复记
        if not str(item.get("reason", "")).strip():
            delta.rejected_obsoletes.append(
                {"item": item, "why": "obsolete 缺少 reason"}
            )
            continue
        delta.obsoleted.append({"id": vp_id, "reason": str(item["reason"])})

    return delta


def _declared_phase(item: Dict[str, Any]) -> int:
    """Read an added item's ``verification_phase``; illegal → Phase 1.

    The planner owns phase assignment (see the ``verification_phases``
    module docstring); this only carries its declaration through.
    """
    try:
        phase = int(item.get("verification_phase", PHASE_CORE))
    except (TypeError, ValueError):
        return PHASE_CORE
    return PHASE_FINAL_GATE if phase == PHASE_FINAL_GATE else PHASE_CORE


def apply_delta(
    plan_data: Dict[str, Any],
    delta: PlanDelta,
    round_number: int,
    reserved_ids: Optional[Iterable[str]] = None,
    *,
    avoid_ids: Iterable[str] = (),
    plan_file: Optional[Path] = None,
    project_dir: Optional[Path] = None,
    head: Optional[str] = None,
    target_paths: Optional[Iterable[str]] = None,
    repo_root: Optional[Any] = None,
) -> Dict[str, Any]:
    """就地应用增量，返回可写日志的摘要。

    新增的 VP 默认落 **Phase 1**，但**尊重条目自己声明的**
    ``verification_phase``：增量评估确实可能覆盖到全量关卡（例如本轮新增了
    一条 Nightly CI 要求），而把这种关卡塞进 Phase 1 会让它在每条子功能都
    还没验完时就开跑，白白阻塞整轮 —— that round就出现过一条
    「Nightly CI 全过」被按 Phase 1 排进去、整轮只能 SKIPPED 的情况
    （2026-09-19）。阶段判定权仍在规划 LLM 手里，这里只负责把它的声明带过去。

    ``reserved_ids`` 是历轮已经分配出去的 id（见 :data:`ALLOCATED_IDS_KEY`）：
    新条目必须跳过它们，id 才跨轮单调。``avoid_ids`` 是同一个东西的另一个
    名字（**发号账本**），两个参数取并集。摘要里的 ``allocated_vp_ids`` 记下
    本轮**实际分配出去**的 id（含随后被护栏丢弃的那些）—— 丢掉的 id 同样
    不能被下一轮复用。

    **发号之前先看定义**（2026-10-24，VP-031）：产不出完整定义的条目
    （没有标题、方法不在 ``SUPPORTED_METHODS`` 里、或没有预期结果）连号都
    拿不到 —— 它既不落进计划，也不占掉一个 id。理由见
    :func:`missing_definition_fields`：号已经发出去了、条目却被整条丢掉，
    会在分配账本上留下一个"有 id、无定义"的占位，而执行器对这种条目没有
    分派前校验，会按缺省方法把它派出去。
    同一次拒绝在三条审计线上都留痕：``rejected_definitionless``（本行）、
    ``rejected_incomplete``（分支侧的同义键），以及
    ``delta.rejected_additions`` 里的那条"为什么不占号"。

    给了 ``plan_file`` 就把计划**原子**写回那份文件：发出去的号必须带着
    定义一起落地，否则下一轮读到的仍是一份没有这条定义的计划。写入时
    的 git HEAD 一并记在摘要（``written_head``）与每条新 VP 上
    （``defined_at_head``）—— 裁决要钉住"判它的是哪次提交"。

    2026-12-24（合并 base 6fca90ee）：base 那边的尺子
    （:func:`vp_definition_gaps`）**也**在这里跑 —— 两侧的缺口**取并集**：
    本分支的尺子（``missing_definition_fields``：标题 + 方法 + 预期结果 +
    方法载荷 + 入口一致性）与 base 那边的尺子（``vp_definition_gaps``：
    机器可读的 gap code）。

    ``target_paths``（本轮新增任务的 ``files_to_modify`` 并集）与
    ``repo_root`` 透传给 :func:`vp_definition_gaps` —— 2026-12-23 起，
    ``code_review`` 的审查对象必须点名**本轮真的改了**的那个文件。

    这是**生成侧**的入口，所以 ``vp_definition_gaps`` 的
    ``require_code_review_target`` 在这里恒为 ``True``：**新生成**的
    ``code_review`` 必须点名审查对象，写不出来就拿不到号。分派护栏
    （:func:`verification_agent.vp_dispatch_gaps`）不走这条路，它校验既有
    计划里的条目，那条规则在它那里保持关闭（不追溯否决老计划）。
    """
    points = plan_data.setdefault("verification_points", [])
    summary: Dict[str, Any] = {
        "added": [],
        "obsoleted": [],
        "rejected_additions": len(delta.rejected_additions),
        "rejected_obsoletes": len(delta.rejected_obsoletes),
        "rejected_modifications": len(delta.rejected_modifications),
        # 2026-10-24（VP-031）：发号之前被判"产不出完整定义"的条目。留痕
        # 是因为它们是被**丢掉的** —— 静默丢弃的话，审计里看不出"这一轮
        # 评估新增了几条、丢了几条、丢在哪儿"。
        "rejected_definitionless": [],
        # 分支侧的同义键：同一次拒绝的第二份留痕（两条审计线都要有）。
        "rejected_incomplete": [],
        # 2026-10-25（VP-031）：本次**发出去过**的号。
        #
        # 它与 ``added`` 不是一回事：``added`` 是"落进计划"的条目，而这里
        # 是"发出去过"的号 —— 护栏后来整条剔除的那些也在内（号已经发出
        # 去了，只是没落进计划）。发号账本记的是后者：这个号已经被用过，
        # 重新发出去会让新验证点继承旧号的裁决。
        "allocated_vp_ids": [],
        # 分支侧：增量是否已经**落盘**、落盘失败的原因、写入时的 git HEAD。
        "materialized": False,
        "materialize_error": "",
        "written_head": "",
    }
    reserved = {
        str(rid).strip().upper()
        for rid in list(reserved_ids or ()) + list(avoid_ids or ())
        if str(rid or "").strip()
    }

    resolved_head = head if head is not None else current_git_head(project_dir)
    summary["written_head"] = resolved_head

    for item in delta.added:
        # 2026-10-29（VP-035）：**替换**条目继承被替换那条的预期结果
        # （提案自己写了就以提案为准 —— 见
        # :func:`inherited_expected_result`）。发号前的闸门要求三样齐全，
        # 而编排器没有把提案的 ``expected_result`` 搬进增量条目 —— 不继承
        # 的话，替换条目永远拿不到号。
        effective = item
        if not str(item.get("expected_result") or "").strip():
            inherited = inherited_expected_result(item, points)
            if inherited:
                effective = dict(item)
                effective["expected_result"] = inherited
        vp = {
            # id 在下面发 —— 只在定义完整时才发（见本函数末尾的注释）。
            "id": "",
            "title": str(effective.get("title") or "").strip(),
            "related_prd_criteria": str(
                effective.get("related_prd_criteria", ""),
            ),
            # 2026-09-19: 默认值不再是退休的 ``automated_test``。空串会被
            # ``_maybe_evaluate_plan_delta`` 的护栏整条丢弃 —— "宁可少一条
            # VP，也不要一条永远跑不出结论的验收点"，而不是凭空造一个已经
            # 不存在的 method 塞进计划。
            # 2026-10-26: 方法与预期结果在发号前已经验过非空，这里不再
            # 兜默认值 —— 兜底等于把"没写"变成"写了默认"，那份默认没人
            # 核对过。
            # 2026-10-29: 方法**去掉首尾空白** —— 闸门判的是去掉空白之后
            # 的那个方法，写进计划的必须是同一个：否则闸门放行、计划里却
            # 躺着一个"看着像、其实认不出来"的方法。
            "verification_method": str(
                effective.get("verification_method") or "",
            ).strip(),
            "priority": str(effective.get("priority", "medium")),
            "expected_result": str(effective.get("expected_result") or ""),
            # 2026-09-19: VP 早已没有 ``test_command``（C8 删掉了它）。这里
            # 曾经把 delta 里的 ``test_command`` 透传进来，等于给新 VP 重新
            # 塞一个已经退休的字段，让下游按"有命令可跑"去理解它。
            "verification_phase": _declared_phase(effective),
            ADDED_REASON_FIELD: str(effective.get("reason", "")),
            ADDED_ROUND_FIELD: round_number,
            # 2026-10-26: 这条定义是在哪次提交上写下的。
            DEFINED_AT_HEAD_FIELD: resolved_head,
        }
        # 2026-10-14: 判据载荷原样透传。见 ADD_THROUGH_FIELDS。
        for key in ADD_THROUGH_FIELDS:
            if key in effective:
                vp[key] = effective[key]
        # 2026-10-24（VP-031）：**先看定义，再发号**。
        #
        # 以前是"先发号、再由护栏整条丢掉"。于是分配账本上留下了一个没有
        # 定义的占位 id（VP-031），而执行器对"有 id、无定义"的条目没有
        # 分派前校验 —— 它按缺省方法把这条空壳派给了 coding tool，整轮取消
        # 后被记成 FAILED。缺定义的条目现在连号都拿不到：它既不落进计划，
        # 也不占掉一个 id。
        #
        # 2026-10-29：判据换成 :func:`missing_definition_fields` —— 标题、
        # 受支持的方法、**预期结果**三样缺一不可。以前这里用的是另一把
        # 只查前两样的尺子，于是 ``expected_result`` 是空的条目照样拿到号、
        # 写进计划 —— 而框架**没有办法核对**一条没有预期结果的结论：它既
        # 不知道跑出来的算不算数，也不知道拿什么去比。增量提示词的硬规则
        # 10 早就写着"三样缺一不可"，这里只是把它兑现。
        #
        # 2026-10-29：判的是**生效后**的条目（``effective``）—— 替换条目
        # 的预期结果可能是继承来的（见 :func:`inherited_expected_result`），
        # 判据与写进计划的必须是同一个。
        missing = missing_definition_fields(effective)
        # 2026-12-23：**新增** VP 走生成侧约束 ——
        # ``code_review`` 的 ``expected_result`` 必须点名审查对象文件。
        #
        # ``require_code_review_target=True`` 是这条规则**唯一**的开关：
        # 分派护栏（``verification_agent.vp_dispatch_gaps``）走的是同一个
        # 判据，但它校验的是**既有计划里的条目**，在那里跑这条规则等于
        # 追溯否决老计划（散文判据的旧 code_review VP 会被整批判成
        # criterion_defect）。这里只管**新生成**的条目。
        #
        # 2026-12-24（合并 base 6fca90ee）：**两把尺子都跑**，缺口取
        # **并集** —— 本分支的 ``missing_definition_fields``（预期结果那
        # 一半）与 base 那边的 ``vp_definition_gaps``（机器可读的 gap code
        # + code_review 审查对象）。任何一把尺子说"不完整"这条新增就
        # 拿不到号，两边的意图因此**都**留着。
        review_gaps = vp_definition_gaps(
            vp,
            target_paths=target_paths,
            repo_root=repo_root,
            require_code_review_target=True,
        )
        gaps = list(missing) + list(review_gaps)
        if gaps:
            summary["rejected_definitionless"].append({
                "title": vp["title"],
                # 2026-12-24（合并 base 6fca90ee）：``gaps`` 记的是**两把尺子
                # 的并集** —— 本分支的缺字段名与 base 那边的机器可读 gap
                # code 都在里面（base 的 ``code_review`` 审查对象那条就是靠
                # 它的 code 被认出来的）。``missing`` 仍是本分支那把尺子的
                # 原始读数，两个键都在，审计两侧都能读自己那一份。
                "gaps": list(gaps),
                "missing": list(missing),
            })
            # 分支侧的第二条留痕：同一个拒绝也写进 ``rejected_incomplete``
            # 与 ``delta.rejected_additions``（"为什么不占号"）。
            summary["rejected_incomplete"].append(
                {
                    "title": str(item.get("title", "")),
                    "missing": list(missing),
                }
            )
            delta.rejected_additions.append(
                {
                    "item": item,
                    "why": (
                        "定义不完整，缺少："
                        + "、".join(gaps)
                        + "（不占号：占了号却没有定义的 VP 谁也分派不了）"
                    ),
                }
            )
            continue
        new_id = next_vp_id(plan_data, reserved_ids=reserved)
        reserved.add(new_id.upper())
        vp["id"] = new_id
        summary["allocated_vp_ids"].append(new_id)
        points.append(vp)
        summary["added"].append(
            {"id": new_id, "title": vp["title"], "reason": vp[ADDED_REASON_FIELD]}
        )

    by_id = {
        str(vp.get("id")): vp
        for vp in points
        if isinstance(vp, dict)
    }
    for item in delta.obsoleted:
        vp = by_id.get(item["id"])
        if vp is None:
            continue
        vp[OBSOLETE_FIELD] = True
        vp[OBSOLETE_REASON_FIELD] = item["reason"]
        vp[OBSOLETE_ROUND_FIELD] = round_number
        summary["obsoleted"].append(
            {"id": item["id"], "reason": item["reason"]}
        )

    # 拒绝计数在最后统一算 —— apply_delta 自己也会往
    # ``rejected_additions`` 里追加（定义不完整的条目）。
    summary["rejected_additions"] = len(delta.rejected_additions)
    summary["rejected_obsoletes"] = len(delta.rejected_obsoletes)
    summary["rejected_modifications"] = len(delta.rejected_modifications)

    # 2026-10-26: 发出去的号必须带着定义**落进计划文件**。只在内存里发号
    # 的话，下一轮读到的仍是一份没有这条定义的计划（VP-031）。
    if plan_file is not None and (summary["added"] or summary["obsoleted"]):
        materialized = materialize_plan(
            plan_data, plan_file, head=resolved_head,
        )
        summary["materialized"] = bool(materialized.get("written"))
        summary["materialize_error"] = str(materialized.get("error", ""))

    return summary


# ---------------------------------------------------------------------------
# 原子持久化（copy-then-swap）
# ---------------------------------------------------------------------------
#
# 2026-10-21：``apply_delta`` 只改内存。增量评估在复用路径上跑完就返回，
# 磁盘上的 ``verification_plan.json`` 一个字节都没动 —— 于是"作废"下一轮就
# 复活，替换 VP 也跟着消失，修复任务照旧围绕一条已经不成立的判据生成。
#
# 修法不是"再写一次文件"，而是把"应用增量"和"让增量留下来"合成一步：
# 先在深拷贝上应用，校验通过后原子替换磁盘上的计划文件，**只有写成功了**
# 才让调用方手里的 ``plan_data`` 换内容。任何一步失败，磁盘与内存都保持
# 调用前的原样 —— 内存永远不领先磁盘。


class PlanDeltaPersistError(RuntimeError):
    """增量没有落盘。

    抛出这个异常时，**磁盘上的计划文件与调用方持有的 ``plan_data`` 都保持
    调用前的原样** —— 内存不会领先磁盘（copy-then-swap 的另一半）。
    """


class PlanChangedDuringDelta(PlanDeltaPersistError):
    """写前摘要复核发现计划文件已被外部改写。

    它是 :class:`PlanDeltaPersistError` 的子类：同样意味着"这次增量没有
    落盘"，只是原因不同 —— 不是写失败，而是**不该**写。磁盘上的计划已经
    不是调用方读入时那一份了，写回会覆盖掉别人的改动，所以宁可放弃这一轮
    增量。
    """


def plan_file_digest(plan_file: Path) -> Optional[str]:
    """计划文件内容的 sha256（十六进制）；文件不存在时返回 ``None``。

    这就是 :func:`apply_delta_persisted` 的 ``expected_digest`` 用的那个摘要：
    读入计划时记下它，写回前再算一次；不一致说明计划在增量评估期间被外部
    改过。
    """
    target = Path(plan_file)
    try:
        return hashlib.sha256(target.read_bytes()).hexdigest()
    except FileNotFoundError:
        return None
    except OSError as exc:
        raise PlanDeltaPersistError(f"读计划文件失败：{target}（{exc}）") from exc


def _vp_markers(plan: Dict[str, Any]) -> Dict[str, Tuple[bool, Any]]:
    """VP id → ``(是否作废, replacement_for)``，用于往返一致性核对。

    只取这两样：它们是"作废与替换"这条链上**唯一不能丢**的标记。id 集合
    也顺带被钉住了（字典的键就是 id 集合）。
    """
    markers: Dict[str, Tuple[bool, Any]] = {}
    for vp in plan.get("verification_points") or []:
        if not isinstance(vp, dict):
            continue
        markers[str(vp.get("id"))] = (
            bool(vp.get(OBSOLETE_FIELD)),
            vp.get(REPLACEMENT_FOR_FIELD),
        )
    return markers


def _prune_summary(candidate: Dict[str, Any], summary: Dict[str, Any]) -> None:
    """把摘要裁剪到**落盘后**还站得住的那些条目。

    护栏可能把不合格的新增 VP 整条剔除。那条 VP 根本没进计划文件，摘要里
    再留着它就是撒谎 —— 而"摘要为空"正是"不写盘"的判据（见
    :func:`apply_delta_persisted` 第 4 步），留着会让一次全被拒的增量照样
    落盘。

    作废那一侧要多看一层：**撤回**作废标记时（护栏否掉了替换 VP → 原 VP
    不能先死），那条 VP 还在计划里，但落盘后它并不作废。摘要里再留着
    "已作废 VP-0NN"同样是撒谎，而且会让一次**什么都没落盘**的增量白白写
    一次盘（写出来的内容与原来一字不差）。

    所以作废的判据不是"那条 VP 还在不在"，而是"那条 VP 落盘后到底作不
    作废"—— 摘要描述的是落盘后的内容。
    """
    points = [
        vp for vp in candidate.get("verification_points") or []
        if isinstance(vp, dict)
    ]
    present = {str(vp.get("id")) for vp in points}
    obsolete_after_write = {
        str(vp.get("id")) for vp in points if vp.get(OBSOLETE_FIELD)
    }
    summary["added"] = [
        entry for entry in summary.get("added") or []
        if str(entry.get("id")) in present
    ]
    summary["obsoleted"] = [
        entry for entry in summary.get("obsoleted") or []
        if str(entry.get("id")) in obsolete_after_write
    ]


def apply_delta_persisted(
    plan_file: Path,
    plan_data: Dict[str, Any],
    delta: PlanDelta,
    round_number: int,
    *,
    post_apply: Optional[Callable[[Dict[str, Any], Dict[str, Any]], None]] = None,
    expected_digest: Optional[str] = None,
    avoid_ids: Iterable[str] = (),
    reserved_ids: Optional[Iterable[str]] = None,
    head: Optional[str] = None,
    target_paths: Optional[Iterable[str]] = None,
    repo_root: Optional[Any] = None,
) -> Dict[str, Any]:
    """把一次增量**原子地**落到 ``plan_file``；失败时内存不领先磁盘。

    契约（九步）：

    1. ``candidate = copy.deepcopy(plan_data)``；
    2. ``summary = apply_delta(candidate, delta, round_number)``；
    3. ``post_apply(candidate, summary)`` —— 护栏在**落盘之前**生效；
    4. 本次**发出去过**的号并进发号账本（状态文件的 ``allocated_vp_ids``）
       —— 护栏把新增整条剔除时计划一个字节都不动，但号已经发出去，必须
       记下来；
    5. ``summary["added"]`` 与 ``summary["obsoleted"]`` 都为空 → 不写盘，
       直接返回；
    6. ``payload = json.loads(json.dumps(candidate, ensure_ascii=False))`` 做
       一次 JSON 往返校验（往返后整份内容必须与 candidate 相等），并核对 VP
       id 集合与 ``obsolete`` / ``replacement_for`` 标记和 candidate 一致 ——
       **写下去的就是校验过的这一份**；
    7. ``expected_digest`` 与 ``plan_file`` 当前 sha256 不一致 → 抛
       :class:`PlanChangedDuringDelta`，不写；
    8. ``atomic_write_json(plan_file, payload, indent=2, ensure_ascii=False,
       reraise=True)``；
    9. 第 8 步成功之后才 ``plan_data.clear(); plan_data.update(payload)``
       （copy-then-swap，调用方持有的对象引用不变），并返回 ``summary``。

    第 2/3/6/7/8 步任一异常 → 抛 :class:`PlanDeltaPersistError`（第 7 步抛
    的是它的子类 :class:`PlanChangedDuringDelta`），**磁盘与 ``plan_data``
    都保持原样**。

    Args:
        plan_file: 计划文件（``verification_plan.json``）的路径。
        plan_data: 调用方持有的计划对象；落盘成功后它的内容被换成磁盘上的
            那一份（对象本身不变，引用不变）。
        delta: 本轮增量。
        round_number: 当前验证轮次（写进 ``obsoleted_round`` /
            ``added_round``）。
        post_apply: 护栏。签名 ``(candidate, summary) -> None``：它在候选
            计划上做判定（"新增的 VP 必须过 method / schema 检查"），不合格
            的整条剔除，并把 ``summary`` 改成与剔除后一致。护栏在写盘之前
            跑，所以"不合格的 VP"不会先落盘再被撤。
        expected_digest: 读入计划时记下的 sha256。写盘前复核一次：不一致
            说明计划在增量评估期间被外部改过，放弃这一轮增量而不是覆盖它。
        avoid_ids: **发号账本**里已经发出去的号（状态文件的
            ``allocated_vp_ids``）。新号必须避开它们 —— 同一个号重新发出去
            会让新验证点继承旧号的裁决（2026-10-25 的 VP-031）。
        reserved_ids: 历轮分配出去、但不在计划里的 id（占位集合）。与
            ``avoid_ids`` 取并集 —— 两者说的是同一件事的两种读法：占位用来
            拒绝"复用旧号"，账本用来避开"发过的号"。
        head: 写入这些定义时的 git HEAD。缺省时由 :func:`apply_delta` 自己去
            读当前 HEAD；给了就以它为准，并写进每条新 VP 的
            ``defined_at_head`` 与摘要的 ``written_head`` —— 裁决要钉住
            "判它的是哪次提交"。
        target_paths: 本轮新增任务的 ``files_to_modify`` 并集。透传给
            :func:`vp_definition_gaps`：``code_review`` 的审查对象必须点名
            **本轮真的改了**的那个文件（2026-12-23）。
        repo_root: 仓库根。透传给 :func:`vp_definition_gaps`：`code_review`
            点名的路径必须在仓库里真实存在。

    这里**不需要**（也不提供）"要不要点名审查对象"的开关：``apply_delta``
    是**新增 VP 的入口**，那条生成侧约束在它里面恒为开。分派护栏
    （:func:`verification_agent.vp_dispatch_gaps`）不走这里，它校验既有计划
    里的条目，那条规则在它那里保持关闭（不追溯否决老计划）。

    Returns:
        可写日志的摘要（与 :func:`apply_delta` 同一个形状）：``added`` /
        ``obsoleted`` 描述的是**落盘后**的内容。
    """
    target = Path(plan_file)

    # 1) copy-then-swap 的前半段：先在深拷贝上做，内存此刻还没被碰过。
    candidate = copy.deepcopy(plan_data)

    # 1.5) 发号账本里的号一律避开。
    #
    # 2026-10-25（VP-031）：账本是"这个号已经发出去过"的唯一记录，而它
    # 就写在**这个**状态文件里 —— 所以落盘这一步自己就知道该避开哪些号，
    # 不必指望调用方记得传。调用方传的 ``avoid_ids`` 只是额外的约束，
    # 两边取并集。
    avoid = list(avoid_ids or ()) + list(reserved_ids or ())
    for allocated_id in load_delta_state(target.parent).get("allocated_vp_ids") or []:
        key = str(allocated_id or "").strip()
        if key and key not in avoid:
            avoid.append(key)

    # 2) 应用增量。
    try:
        summary = apply_delta(
            candidate, delta, round_number, avoid_ids=avoid,
            reserved_ids=reserved_ids,
            head=head,
            target_paths=target_paths, repo_root=repo_root,
        )
    except Exception as exc:
        raise PlanDeltaPersistError(f"应用增量失败：{exc}") from exc

    # 3) 护栏：新增的 VP 必须在落盘前过完检查。
    if post_apply is not None:
        try:
            post_apply(candidate, summary)
        except Exception as exc:
            raise PlanDeltaPersistError(f"增量护栏失败：{exc}") from exc

    # 3.5) 摘要只描述落盘后还站得住的条目（护栏剔除掉的不算"已新增"）。
    _prune_summary(candidate, summary)

    # 4) 发号账本：本次发出的号必须记进 ``allocated_vp_ids``。
    #
    # 2026-10-25（VP-031）：这个键磁盘上早就有（就在这个状态文件里），却
    # 从来没有写者 —— 全仓没有任何代码读写它。于是"这个号已经发出去过"
    # 无处可查，下一次发号会重新拿到同一个号（计划最高 VP-030 → 又发
    # VP-031），新验证点于是继承旧号的裁决。
    #
    # 这一步**在"写盘"之前**，因为它记的是"号发出去了"，不是"条目落盘
    # 了"：护栏把新增整条剔除时（VP-031 的来历）计划一个字节都不会动，
    # 但号已经发出去 —— 那个号必须被记下来，不能再发第二次。
    #
    # 记的是**发出去过**的号（``summary["allocated_vp_ids"]``），不是
    # "落进计划"的号（``summary["added"]``）。
    #
    # 只往**已经存在**的状态文件里并：那个文件归调用方所有（agent 每轮都
    # 写它），本函数不创建它 —— 计划落盘这一步的契约是"计划目录里除计划
    # 文件外不留下本函数产生的文件"
    # （``tests/integration/test_plan_delta_persisted.py`` 钉的就是这一条）。
    # 文件不存在时本次并账被跳过，号仍在摘要里，调用方可以自己落盘。
    issued = [
        str(vp_id).strip()
        for vp_id in (summary.get("allocated_vp_ids") or [])
        if str(vp_id or "").strip()
    ]
    if issued and (target.parent / _DELTA_STATE_FILENAME).is_file():
        record_allocated_vp_ids(target.parent, issued)

    # 5) 全部被拒 → 不写盘，内存也不动。
    if not summary["added"] and not summary["obsoleted"]:
        return summary

    # 5) JSON 往返校验：写下去的就是校验过的这一份。
    #    ``json.dumps`` 除了 ``TypeError``（不可序列化） / ``ValueError``
    #    （循环引用）还会抛 ``RecursionError``（结构深到编码器自己撑不住）。
    #    契约是"这一步任一异常 → PlanDeltaPersistError" —— 漏出去一个裸异常，
    #    调用方拿到的就不是"这次增量没有落盘"这个可处理的信号。
    try:
        payload = json.loads(json.dumps(candidate, ensure_ascii=False))
    except (TypeError, ValueError, RecursionError) as exc:
        raise PlanDeltaPersistError(
            f"计划内容无法通过 JSON 往返校验：{exc}"
        ) from exc
    if payload != candidate:
        # 往返之后内容变了（元组变列表、整型键变字符串键……）：写下去的就不是
        # 调用方手里那份计划了，落盘等于悄悄换了一份计划。
        raise PlanDeltaPersistError(
            "计划内容 JSON 往返后与原内容不一致，拒绝落盘"
        )
    if _vp_markers(payload) != _vp_markers(candidate):
        raise PlanDeltaPersistError(
            "计划内容 JSON 往返后发生变化（VP 集合或作废/替换标记漂了），"
            "拒绝落盘"
        )

    # 6) 写前摘要复核：计划在增量评估期间被别人改过 → 放弃这一轮。
    if expected_digest is not None:
        current = plan_file_digest(target)
        if current != expected_digest:
            raise PlanChangedDuringDelta(
                f"计划文件在增量评估期间被改写：期望摘要 {expected_digest}，"
                f"实际 {current}"
            )

    # 7) 原子替换：临时文件 + fsync + os.replace，读者不会看到半个文件。
    try:
        atomic_io.atomic_write_json(
            target, payload, indent=2, ensure_ascii=False, reraise=True,
        )
    except OSError as exc:
        raise PlanDeltaPersistError(f"计划文件落盘失败：{exc}") from exc
    except (TypeError, ValueError) as exc:
        raise PlanDeltaPersistError(f"计划文件落盘失败：{exc}") from exc

    # 8) 只有写成功了才让内存生效（调用方持有的对象引用不变）。
    plan_data.clear()
    plan_data.update(payload)

    # 9) 摘要：描述落盘后的内容。
    return summary


# ---------------------------------------------------------------------------
# 评估状态（跨轮记忆"哪些任务已经看过"）
# ---------------------------------------------------------------------------

_DELTA_STATE_FILENAME = "verification_plan_delta_state.json"


def load_delta_state(plan_dir: Path) -> Dict[str, Any]:
    path = Path(plan_dir) / _DELTA_STATE_FILENAME
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except (OSError, json.JSONDecodeError):
        return {}


def save_delta_state(plan_dir: Path, state: Dict[str, Any]) -> None:
    """写增量评估状态。

    ``allocated_vp_ids``（**发号账本**）与"看过哪些任务"住在同一个文件
    里，而写这个文件的调用方各写各的：``verification_agent`` 写的是"看过
    哪些任务"，发号账本由 :func:`record_allocated_vp_ids` 写。谁后写谁
    覆盖整份文件 —— 账本会被"看过哪些任务"那次写冲掉，"已经发出去过"这个
    事实于是只活在一轮里。

    所以这里做**合并**：调用方没带这个键时，保留磁盘上已有的账本。
    """
    path = Path(plan_dir) / _DELTA_STATE_FILENAME
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        payload = dict(state)
        if "allocated_vp_ids" not in payload:
            existing = load_delta_state(plan_dir).get("allocated_vp_ids")
            if existing:
                payload["allocated_vp_ids"] = list(existing)
        path.write_text(
            json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8",
        )
    except OSError:
        pass  # 记忆文件写不进去不影响本轮评估


def build_delta_state(
    previous: Optional[Dict[str, Any]],
    *,
    seen_task_ids: List[str],
    round_number: int,
    summary: Optional[Dict[str, Any]] = None,
    head: str = "",
) -> Dict[str, Any]:
    """把本轮的增量评估结果落进 delta state。

    state 记三样东西：

    * ``seen_task_ids`` —— 哪些任务已经看过（决定下一轮要不要评估）；
    * ``allocated_vp_ids`` —— **发出去过**的号（累计，不随轮次清零）。
      这是"哪些 VP 是增量评估发的"的唯一记录；2026-10-26 的 VP-031 就是
      一个发出去过、却没人说得清它要验什么的号；
    * ``written_head`` —— 写入这些定义时的 git HEAD。裁决要钉住"判它的是
      哪次提交"，发出去的号也一样 —— 否则跨提交沿用无从发现。

    Args:
        previous: 上一轮的 state（``load_delta_state`` 的结果）。``None``
            或空 dict 都可以。
        seen_task_ids: 本轮已看过的任务 id。
        round_number: 本轮轮次。
        summary: 本轮的增量摘要（``apply_delta`` 的返回值）。
        head: 写入这些定义时的 git HEAD。缺省时取 ``summary`` 里的
            ``written_head``。
    """
    prev = previous if isinstance(previous, dict) else {}
    allocated: List[str] = [
        str(vp_id) for vp_id in (prev.get("allocated_vp_ids") or [])
    ]
    for vp_id in (summary or {}).get("allocated_vp_ids") or []:
        vp_id = str(vp_id)
        if vp_id not in allocated:
            allocated.append(vp_id)

    written_head = head or str((summary or {}).get("written_head") or "")
    if not written_head:
        written_head = str(prev.get("written_head") or "")

    return {
        "seen_task_ids": list(seen_task_ids),
        "round": round_number,
        "last_delta": summary or {},
        "allocated_vp_ids": allocated,
        "written_head": written_head,
    }


# ---------------------------------------------------------------------------
# 历轮分配过的 VP id（跨轮占位）
# ---------------------------------------------------------------------------


def _vp_id_sort_key(vp_id: str) -> Tuple[int, str]:
    """按数字段排序（``VP-999`` 必须排在 ``VP-1000`` 前面）。"""
    match = _ID_RE.match(str(vp_id))
    number = int(match.group(1)) if match else 0
    return (number, str(vp_id))


def allocated_vp_ids(state: Dict[str, Any]) -> Set[str]:
    """读出 state 里记着的"历轮分配过的 VP id"。

    认不出的 id（格式不对、不是 VP-0NN）直接丢掉 —— 占位集合宁可少一个，
    也不能把乱七八糟的字符串当成 id。
    """
    raw = (state or {}).get(ALLOCATED_IDS_KEY) or []
    if not isinstance(raw, (list, tuple, set)):
        return set()
    out: Set[str] = set()
    for item in raw:
        text = str(item)
        if _ID_RE.match(text):
            out.add(text)
    return out


def merge_allocated_ids(
    state: Dict[str, Any],
    summary: Optional[Dict[str, Any]] = None,
) -> List[str]:
    """把本轮分配出去的 id 累加进 state 的 ``allocated_vp_ids``。

    返回累加后的完整列表（按数字段升序）。**不就地修改** ``state`` ——
    落盘由调用方决定（:func:`save_delta_state`）。
    """
    ids = allocated_vp_ids(state)
    for extra in ((summary or {}).get("allocated_vp_ids") or []):
        text = str(extra)
        if _ID_RE.match(text):
            ids.add(text)
    return sorted(ids, key=_vp_id_sort_key)


def record_allocated_vp_ids(
    plan_dir: Path, vp_ids: Iterable[str],
) -> List[str]:
    """把发出去的号并进发号账本，返回合并后的账本。

    这个键是"这个号已经发出去过"的**唯一**记录。下一次发号必须避开它
    （见 :func:`next_vp_id` 的 ``avoid_ids``）：一个被跳过、从未落进计划的
    号（VP-031 那样）如果被重新发出去，新验证点会继承它在 SQLite 里的旧
    结论 —— 一次都没跑就记成失败，或者一次都没跑就被当成"验证通过"。

    账本是**累加**的：这一轮发出的号并进去，之前发出去的号不会被抹掉。

    **只往已经存在的状态文件里并**（见
    :func:`apply_delta_persisted` 第 4 步的说明）：增量状态文件归调用方
    所有，本函数不创建它。文件不存在时账本只存在于返回值里。
    """
    state = load_delta_state(plan_dir)
    allocated: List[str] = []
    for item in state.get("allocated_vp_ids") or []:
        key = str(item or "").strip()
        if key and key not in allocated:
            allocated.append(key)
    for vp_id in vp_ids or ():
        key = str(vp_id or "").strip()
        if key and key not in allocated:
            allocated.append(key)
    path = Path(plan_dir) / _DELTA_STATE_FILENAME
    if path.is_file():
        state["allocated_vp_ids"] = allocated
        save_delta_state(plan_dir, state)
    return allocated
