"""失败计划的分析来源加载与 problem / suggestion 提炼 —— failure_review
的**确定性**输入。

R1 要把「计划终态失败时已经落盘的分析」提炼成一条简明消息（问题 +
建议修复）。提炼本身不新增 LLM 调用，所以它需要的每一个输入都必须是
**读文件就能拿到**的事实。这个模块做那三件事：把四份产物读进来装进
一个 dataclass，再从这些事实里确定性地提炼出 problem 一句与
suggestion 一句。

四份来源
--------
* ``verification_report.json`` —— 验证结论（summary / defects / verdict）；
* ``verification_plan.json`` —— 本轮验证计划（VP 列表）；
* ``verification_repair_tasks.json`` —— 各轮修复任务快照；
* ``plan_state.json`` —— 计划相位状态（这里只取 ``verification.round``）。

读取失败的语义
--------------
失败分析是**旁路**产物：主流程已经到终态了，这里读不到东西只应该让
消息少一段，不应该把终态写入变成一次崩溃。所以：

* 文件缺失 → 对应字段 ``None``；
* JSON 损坏（截断、非法编码）→ 对应字段 ``None``；
* 文件存在但不是一个 JSON **对象** → 同样 ``None``（下游按 dict 用它，
  塞一个 list 进去只会把错误推迟到更远的地方）。

``failed_tasks`` 恒为列表，``round`` 恒为整数 —— 缺失时是 ``[]`` 和
``0``，不是 ``None``。

轮次从哪来
----------
``round`` 用于「同一 plan 同一轮只留一条决定」的去重，所以它必须能在
文件里被确定地找到。取值顺序是固定的：

1. 报告自己的 ``_metadata.round``；
2. 计划状态的 ``verification.round``；
3. 都没有 → ``0``。

导入边界
--------
本模块**不在顶层** import ``server`` / ``routes.*`` /
``verification_loop``：它们都会把这条旁路链路拉回主流程，形成循环依赖。
除标准库外，本模块只 import 三处：

* ``plan_state`` 的一个常量 —— 计划相位快照的文件名在仓库里只有那一个
  定义（见 ``phase_migration`` 里的同一处约定），而 ``plan_state`` 本身
  不 import 上面那三个模块；
* ``config_paths`` 的两个解析器 —— 计划根目录与状态库路径各自在仓库里
  只有**一个**解析器（见 ``config_paths`` 的模块说明）；
* ``hitl`` 的决策模型 / 存储，加上 ``utils.atomic_io`` 的原子写 ——
  决策的状态词表与决策存储，加上旁路记录唯一的一种写法
  （``atomic_write_json``）。这几个模块都不 import 上面那三个主流程模块。

problem 提炼
-----------
:func:`extract_problem` 按固定的优先级取一句「出了什么问题」：

1. 报告 ``summary`` 的**首段**（段落之间以空行分隔 —— 真实报告把失败
   细节写在第二块里，首段才是结论）；
2. 没有报告（或 summary 是纯空白）时，用 stop_reason 拼上**最多 2 条**
   失败 VP 标题；
3. 再没有，用失败任务的标题与 failure_reason；
4. 全都没有，给固定兜底句。

失败 VP 的**判定**来自报告的 ``verification_results``（``status !=
"PASSED"`` 的 id 集合），**顺序**来自计划的 ``verification_points`` ——
操作者熟悉的顺序是计划的顺序。报告压根没带结果清单时（没有报告这一
份产物），「哪些点失败了」是未知的，于是退化成点名计划里的前 2 条。

提炼结果不得超过 :data:`MAX_PROBLEM_CHARS` 字 —— 过长就截断并以省略号
收尾，因为这句话要塞进等待行和推送通知。

suggestion 提炼
---------------
:func:`extract_suggestion` 按 R1 固定的三级优先级给一句「接下来做什么」：

1. **未完成的修复任务**（最多 3 条）—— ``verification_repair_tasks.json``
   里带 ``status`` 的条目，凡 ``completed`` / ``done`` / ``skipped`` 的
   都算做完了，不进 suggestion；
2. 报告的 ``human_decisions`` / ``unresolved``（前 3 条）；
3. 固定兜底句 :data:`FALLBACK_SUGGESTION`。

每条目的文本取 ``title``，没有就取 ``description``；字典条目两个字段
都没有时用 ``json.dumps(..., ensure_ascii=False)`` 整条序列化 —— 宁可给
一句生硬的原文，也不丢掉一条修复任务。

提炼结果不得超过 :data:`MAX_SUGGESTION_CHARS` 字（省略号算在内）。

失败通告
--------
:func:`announce_failure` 把提炼出来的 problem / suggestion 变成一条
**记录** —— 计划终态失败时，人要看到「出了什么问题」和「接下来做什么」。

2026-12-22（操作员判定）：失败复盘**不再**是一条要人回答的 HITL 决策。
旧行为建一条只有 ``ack`` 一个选项、``strict``、没有期限的待答决策：它不
需要人做任何事，却让面板上多出一条「⏳ HITL 决策待处理 … 选项 1) ack」，
并把计划的调度一直挡在 ``hitl_pending`` 后面 —— 而且回答它还会把一个已经
失败的计划重新排队（回答走的是「非终局决策一律 resume」那条路）。

所以通告现在**只写记录**：``<plan_dir>/failure_review.json`` 里记下
problem / suggestion / created_at，以及一个**空的** ``decision_id`` ——
空的意思是「这里没有问题要人回答」。库里不再有这条决策，于是：
没有待答决策、没有「待你审核」的行、没有那条推送消息、也没有回答之后
的 requeue。

三条硬规则：

1. **绝不外抛。** 整个函数体包在 ``try`` 里：失败通告是**旁路**，
   主流程已经到终态了，通告失败绝不能把终态写入变成一次崩溃。出错时
   记一条 ``warning``（带 ``exc_info``），返回 ``None``。
2. **同 plan 同轮只记一条。** 幂等键是 ``(plan_id, round)``：同一轮里
   再通告一次，写的是**同一条记录** —— ``created_at`` 不变，
   problem / suggestion 重新提炼后覆写（同轮重复触发只能复用同一条
   记录）。换一轮是**新的一条**：旧记录是历史，新失败有自己的记录。
3. **旁路记录。** 通告把结论写进 ``<plan_dir>/failure_review.json``
   （原子写），供只读端点与计划详情页读取 —— 它们读的是文件，不查库。
   写失败只记日志。
4. **只有终态失败才通告。** 「这一次是不是该通告的终态失败」由
   :func:`is_terminal_failure` 一处判定，执行侧与验证侧共用同一条规则：
   * **理由**说这一轮在**等**（``hitl_decision_pending`` 等人类决策、
     ``waiting_for_quota`` 等配额），那不是失败 —— 等的时候问「出了什么
     问题」，问的是没有答案的问题。调用方给的理由与 executor 自己写进
     ``tasks.json`` 的理由**都**要看：调用方从外面看这一轮，executor 从
     里面看。
   * **相位**还没到失败类终态（``post_processing`` / ``executing``），那
     计划还没停下来 —— 通告说的是一个它马上就要离开的状态。可通告的相位
     与可等待的相位是**同一份**词表（:data:`FAILURE_TERMINAL_PHASES`）：
     两边曾经不是一份，通告在 ``completed`` / ``archived`` 上也发，而读侧
     只在失败类相位上保留，于是操作员收到一条失败通知，面板上却找不到
     任何可读的东西。
   * 相位**读不到**时不否决：读不到意味着这个计划还没进状态机（老计划、
     没有 routing 行），这种时候宁可靠通告那一侧 —— 没人要的复盘只是
     面板上多一行，没人被告知的失败是一个悄悄死掉的计划。

退役
----
失败复核说的是「这个失败怎么办」。计划**离开失败相位**之后，这个问题问的
是一个它已经不在的状态 —— 它必须退役，否则它会把计划的调度一直挡在
``hitl_pending`` 后面。

退役有**一条规则**、**一个地方**：:func:`retire_failure_reviews_on_phase_change`。
相位有三个写入路径（状态机的迁移、它的强制写、路由仓储的 CAS），三个都要
走这一条规则 —— 只挂在一个上面的规则，只在计划恰好那样动的时候成立。

退役的前提是**相位写确实落库了**：写没落库就退役，库里还停在 failed，
读侧却把问题藏起来，问题凭空消失，而且没有闸门挡着计划。

退役结算成的状态是 ``unroutable``，**不是** ``paused``：``paused`` 是
**open** 的（它挡调度闸门，而且可以被回答、回答之后还会恢复计划），
退役的问题必须两样都不是。

2026-12-22（记录取代决策之后）：一条**记录**没有决策行可结算，于是
「退役」落到读侧 —— 读侧用**同一份**相位词表判断记录是不是过期
（:func:`failure_review_state` 答 ``stale``），过期的记录不再被交出来。
历史决策行（这条改动之前建的）仍然按上面那条规则结算。

用法
----
::

    from failure_review import announce_failure, extract_problem, load_sources

    sources = load_sources(plan_dir, stop_reason="verification_failed")
    print(sources.report, sources.round)
    print(extract_problem(sources))
    print(announce_failure(plan_id, plan_dir=plan_dir))
"""
from __future__ import annotations

import json
import logging
import re
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Mapping, Optional, Sequence, Set

# 计划相位快照的文件名。**不**在本模块里再写一遍字面量：仓库里已经有一处
# 规范定义（``plan_state.PLAN_STATE_FILENAME``），而
# ``backend/tests/static_gates/test_no_json_state_filename_in_backend_source.py``
# 把「生产代码里出现该文件名」当成违规 —— 第二份字面量既会污染那个闸门的
# 噪音，也会让「文件名只有一个定义」这件事失去意义。
#
# 终态相位的集合也取自同一处 —— 「什么是终态」只有一个定义。
from plan_state import PLAN_STATE_FILENAME, normalize_phase

# 计划根目录与状态库路径 —— 各自在仓库里只有一个解析器。
from config_paths import resolve_plans_dir, resolve_state_db_path
# 决策的模型 / 存储。
# 2026-12-22：失败复盘不再建决策，所以 ``hitl.service`` 不再是本模块的
# 依赖 —— 决策只有一条落库路径，而这条记录**不**走那条路。
from hitl.models import DecisionStatus
from hitl.store import HitlStore
# 旁路记录的原子写。
from utils.atomic_io import atomic_write_json

logger = logging.getLogger(__name__)

__all__ = [
    "COMPLETED_REPAIR_STATUSES",
    "FAILURE_REVIEW_FILENAME",
    "FAILURE_REVIEW_SOURCE",
    "FAILURE_TERMINAL_PHASES",
    "FALLBACK_PROBLEM",
    "FALLBACK_SUGGESTION",
    "FailureSources",
    "MAX_FAILED_VP_TITLES",
    "MAX_PROBLEM_CHARS",
    "MAX_SUGGESTION_CHARS",
    "MAX_SUGGESTION_ITEMS",
    "PARKED_STOP_REASONS",
    "REVIEW_FOREIGN",
    "REVIEW_MISSING",
    "REVIEW_RECORDED",
    "REVIEW_SETTLED",
    "REVIEW_STALE",
    "REVIEW_UNKNOWN",
    "REVIEW_WAITING",
    "RETIRED_FAILURE_REVIEW_NOTE",
    "announce_failure",
    "build_question",
    "extract_problem",
    "extract_suggestion",
    "failure_review_phases",
    "failure_review_stale_plans",
    "failure_review_state",
    "is_failure_terminal_phase",
    "is_terminal_failure",
    "load_sources",
    "normalized_phase",
    "read_review",
    "retire_failure_review",
    "retire_failure_reviews_on_phase_change",
    "retire_plan_failure_reviews",
]

#: 验证结论报告 —— summary / defects / verdict 都在这里。
REPORT_FILENAME = "verification_report.json"
#: 本轮验证计划（VP 列表）。
VERIFICATION_PLAN_FILENAME = "verification_plan.json"
#: 各轮修复任务快照。
REPAIR_TASKS_FILENAME = "verification_repair_tasks.json"

#: problem 的长度上限（**含**结尾的省略号）。R1 规定 problem ≤300 字。
MAX_PROBLEM_CHARS = 300
#: stop_reason 一级最多带几条失败 VP 标题（R1：最多 2 条）。
MAX_FAILED_VP_TITLES = 2
#: 所有来源都空着时的兜底句。
FALLBACK_PROBLEM = "计划进入终态失败，未见验证报告"

#: suggestion 的长度上限（**含**结尾的省略号）。R1 规定 suggestion ≤200 字。
MAX_SUGGESTION_CHARS = 200
#: suggestion 一级最多点名几条修复任务 / 待确认项（R1：最多 3 条）。
MAX_SUGGESTION_ITEMS = 3
#: 所有来源都空着时的 suggestion 兜底句。
FALLBACK_SUGGESTION = "建议重跑验证或人工排查（详见 verification_report.json）"

#: 修复任务的「已完成」状态值。带这些状态的条目不再需要建议，R1 规定
#: suggestion 只点名**未完成**的修复任务。
COMPLETED_REPAIR_STATUSES = frozenset({"completed", "done", "skipped"})

#: 停止理由里那些说的是「这一轮在**等**」而不是「这一轮失败了」的。
#:
#: ``hitl_decision_pending`` —— 这一轮停下来等人回答一个决策；等的时候
#: 问「出了什么问题」，问的是一个没有答案的问题。
#: ``waiting_for_quota`` —— 这一轮停下来等配额；那是排队，不是失败。
#:
#: 这个集合是 :func:`is_terminal_failure` 的判据之一，**不**在这里判断
#: 相位：相位与理由合起来才是「该不该通告」的那一条规则。
PARKED_STOP_REASONS = frozenset({
    "hitl_decision_pending",
    "waiting_for_quota",
})

#: **失败类**终态相位 —— 计划「因为失败而停住」的那几个相位。
#:
#: 这**不是** :data:`plan_state.TERMINAL_PHASES`。那个集合回答的是
#: 「计划停住了吗」，``completed`` 也在里面；这一个回答的是一个更窄的问题：
#: 「计划是不是**失败**地停在那儿」。做完的计划不是失败 —— 一条关于
#: 已完成计划的失败复核，是关于一个计划**已经不在的状态**的问题。
#:
#: 三个词都是工作流用来表示「这个计划以失败告终」的词：
#:
#: * ``failed`` —— 这一轮失败，或验证链失败；
#: * ``stopped`` —— 计划被停下（操作员点的，或刹车踩的）；
#: * ``verification_loop_stopped`` —— 验证循环自己放弃了（轮次用尽）。
#:   它的兄弟 ``verification_failed`` **故意不在**这里：验证轮次失败会
#:   排修复任务，而修复任务**还有活要干**。
#:
#: ``postprocess_failed`` 也**故意不在**这里：收尾阶段失败由收尾子系统
#: 自己的问题负责，失败复核不该替它说话。
FAILURE_TERMINAL_PHASES = frozenset({
    "failed",
    "stopped",
    "verification_loop_stopped",
})

#: 失败通告的**旁路记录** —— 写在 ``<plan_dir>/`` 下，供只读端点与等待行
#: 读取。它是计划目录里的运行时产物，不是仓库里的文件。
FAILURE_REVIEW_FILENAME = "failure_review.json"

#: 失败通告决策的 ``source``。决策的 schema 里没有 ``kind`` 字段，所以
#: 「这是一条失败通告」由 ``source`` 承载（问题文本里的前缀是给人看的
#: 同一件事）。
#:
#: 2026-12-22：失败复盘不再是一条决策了 —— 它是一条**记录**。这个
#: ``source`` 仍然留着：它标的是**历史**决策行（这条改动之前建的），
#: 退役路径还要认出它们。
FAILURE_REVIEW_SOURCE = "failure_review"

#: 失败通告记录的 ``record_id`` 的前缀。记录不是决策，所以它没有
#: ``decision_id``；它有自己的身份，形状是
#: ``failure-review:<plan_id>:<round>``。
FAILURE_REVIEW_RECORD_PREFIX = "failure-review:"

#: 旁路记录里**必须**有的字段。少一个就说明这份记录不是本模块写的，
#: 读它的人（只读端点、等待行）宁可什么也不读，也不要读一半。
_REVIEW_REQUIRED_KEYS = ("decision_id", "problem", "suggestion", "created_at")

#: 段落之间的分隔 —— 一行空行。真实报告的 summary 把失败细节写在第二块
#: （``\n\n`` 之后），所以「首段」要按空行切，而不是按换行切。
_PARAGRAPH_SPLIT = re.compile(r"\n\s*\n")


@dataclass
class FailureSources:
    """失败提炼的输入事实。

    ``report`` / ``verification_plan`` / ``repair_tasks`` 是解析出来的
    JSON 对象，或者 ``None``（没有那份文件，或者那份文件坏了）。
    ``stop_reason`` 与 ``failed_tasks`` 由调用方给 —— 提炼不负责推导
    「为什么停了」。``round`` 是去重用的轮次号，见 :func:`load_sources`。
    """

    report: Optional[Dict[str, Any]] = None
    verification_plan: Optional[Dict[str, Any]] = None
    repair_tasks: Optional[Dict[str, Any]] = None
    stop_reason: Optional[str] = None
    failed_tasks: List[Dict[str, Any]] = field(default_factory=list)
    round: int = 0


def _read_json_object(path: Path) -> Optional[Dict[str, Any]]:
    """Read one JSON **object**, or ``None``.

    ``None`` means: the file is not there, it cannot be read, it does not
    parse, or it parses into something that is not an object. None of
    those is worth an exception here — the caller wants "what is known",
    not "why it is unknown".
    """
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return data if isinstance(data, dict) else None


def _as_round(value: Any) -> Optional[int]:
    """A round number, or ``None`` when the value is not one.

    ``bool`` is an ``int`` in Python, and ``True`` is not round 1.
    """
    if isinstance(value, bool) or not isinstance(value, int):
        return None
    return value


def _round_from_report(report: Optional[Dict[str, Any]]) -> Optional[int]:
    """The round the report itself carries.

    The report's own field is ``_metadata.round``.  The round the
    verification actually wrote the report for is
    ``_metadata.current_round`` — that is the field the persistence
    layer fills in (``verification_persistence.py``), and on
    2026-12-22 it was the **only** one there, so the review was filed
    against round ``0``.

    ``_metadata.round`` is read first: when a report carries both, the
    explicit one wins.
    """
    if not isinstance(report, dict):
        return None
    metadata = report.get("_metadata")
    if not isinstance(metadata, dict):
        return None
    round_number = _as_round(metadata.get("round"))
    if round_number is not None:
        return round_number
    return _as_round(metadata.get("current_round"))


def _round_from_plan_state(plan_state: Optional[Dict[str, Any]]) -> Optional[int]:
    """The round the plan state carries (``verification.round``)."""
    if not isinstance(plan_state, dict):
        return None
    verification = plan_state.get("verification")
    if not isinstance(verification, dict):
        return None
    return _as_round(verification.get("round"))


def load_sources(
    plan_dir: Path,
    *,
    stop_reason: Optional[str] = None,
    failed_tasks: Optional[List[Dict[str, Any]]] = None,
) -> FailureSources:
    """Load the analysis artefacts a failed plan left behind.

    :param plan_dir: The plan's directory (the one holding
        ``verification_report.json`` and friends). A directory that does
        not exist is not an error — every field comes back empty.
    :param stop_reason: Why the plan stopped, as the caller knows it.
        Carried through untouched; this module never infers it.
    :param failed_tasks: The plan tasks that failed, as the caller knows
        them. Carried through untouched (copied, so a later mutation of
        the caller's list cannot rewrite what was loaded).
    :return: The four artefacts plus the carried-through facts and the
        round number.

    The round number is taken from the report's ``_metadata.round``,
    then from its ``_metadata.current_round``; when the report carries
    neither, from the plan state's ``verification.round``; when neither
    does, ``0``.
    """
    directory = Path(plan_dir)

    report = _read_json_object(directory / REPORT_FILENAME)
    verification_plan = _read_json_object(directory / VERIFICATION_PLAN_FILENAME)
    repair_tasks = _read_json_object(directory / REPAIR_TASKS_FILENAME)
    plan_state = _read_json_object(directory / PLAN_STATE_FILENAME)

    round_number = _round_from_report(report)
    if round_number is None:
        round_number = _round_from_plan_state(plan_state)
    if round_number is None:
        round_number = 0

    return FailureSources(
        report=report,
        verification_plan=verification_plan,
        repair_tasks=repair_tasks,
        stop_reason=stop_reason,
        failed_tasks=list(failed_tasks) if failed_tasks else [],
        round=round_number,
    )


def _first_paragraph(text: str) -> str:
    """The first non-empty paragraph of ``text`` (``""`` when there is none).

    Paragraphs are separated by a blank line — the convention the
    report's ``summary`` is written in.  Whitespace-only text has no
    paragraph at all, which is exactly how "the summary is empty" is
    detected.
    """
    for chunk in _PARAGRAPH_SPLIT.split(text):
        chunk = chunk.strip()
        if chunk:
            return chunk
    return ""


def _summary_problem(sources: FailureSources) -> str:
    """Level 1 — the report's ``summary`` first paragraph."""
    report = sources.report
    if not isinstance(report, dict):
        return ""
    summary = report.get("summary")
    if not isinstance(summary, str):
        return ""
    return _first_paragraph(summary)


def _failed_vp_ids(report: Optional[Dict[str, Any]]) -> Optional[Set[str]]:
    """Ids the report marks as *not* passed; ``None`` when it says nothing.

    ``None`` means "the report carries no result list at all" — that is
    a different fact from "no VP failed" (an empty set).  The
    difference is why the stop_reason level falls back to naming the
    first verification points: with no report there is nothing to
    narrow them down with.
    """
    if not isinstance(report, dict):
        return None
    results = report.get("verification_results")
    if not isinstance(results, list):
        return None
    failed: Set[str] = set()
    for entry in results:
        if not isinstance(entry, dict):
            continue
        vp_id = entry.get("id")
        if not isinstance(vp_id, str) or not vp_id:
            continue
        if entry.get("status") != "PASSED":
            failed.add(vp_id)
    return failed


def _failed_vp_titles(sources: FailureSources) -> List[str]:
    """Titles of the failing verification points, at most two.

    The **membership** comes from the report (``status != "PASSED"``);
    the **order** comes from the plan's ``verification_points`` — the
    order the operator knows the points in.
    """
    plan = sources.verification_plan
    if not isinstance(plan, dict):
        return []
    points = plan.get("verification_points")
    if not isinstance(points, list):
        return []
    failed = _failed_vp_ids(sources.report)
    titles: List[str] = []
    for point in points:
        if not isinstance(point, dict):
            continue
        if failed is not None and point.get("id") not in failed:
            continue
        title = point.get("title")
        if not isinstance(title, str) or not title.strip():
            continue
        titles.append(title.strip())
        if len(titles) >= MAX_FAILED_VP_TITLES:
            break
    return titles


def _stop_reason_problem(sources: FailureSources) -> str:
    """Level 2 — the stop reason plus up to two failing VP titles."""
    parts: List[str] = []
    stop_reason = sources.stop_reason
    if isinstance(stop_reason, str) and stop_reason.strip():
        parts.append(stop_reason.strip())
    parts.extend(_failed_vp_titles(sources))
    return "；".join(parts)


def _failed_tasks_problem(sources: FailureSources) -> str:
    """Level 3 — the failed tasks' titles and their failure reasons."""
    tasks = sources.failed_tasks
    if not isinstance(tasks, list):
        return ""
    parts: List[str] = []
    for task in tasks:
        if not isinstance(task, dict):
            continue
        title = task.get("title")
        if not isinstance(title, str) or not title.strip():
            continue
        reason = task.get("failure_reason")
        if isinstance(reason, str) and reason.strip():
            parts.append(f"{title.strip()}（{reason.strip()}）")
        else:
            parts.append(title.strip())
    return "；".join(parts)


def _truncate(text: str) -> str:
    """Cap ``text`` at :data:`MAX_PROBLEM_CHARS`, ellipsis included."""
    if len(text) <= MAX_PROBLEM_CHARS:
        return text
    return text[: MAX_PROBLEM_CHARS - 1] + "…"


def extract_problem(sources: FailureSources) -> str:
    """The one-line "what went wrong" message for a failed plan.

    Three levels, in the order R1 fixes them:

    1. the report's ``summary`` first paragraph;
    2. the stop reason plus at most two failing verification point
       titles;
    3. the failed tasks' titles and their failure reasons.

    When no level has anything to say, the fixed sentence
    :data:`FALLBACK_PROBLEM` is returned.  The result never exceeds
    :data:`MAX_PROBLEM_CHARS` characters — a long summary is cut and
    marked with an ellipsis, because the message has to fit into a
    waiting row and a push notification.
    """
    for level in (
        _summary_problem(sources),
        _stop_reason_problem(sources),
        _failed_tasks_problem(sources),
    ):
        if level:
            return _truncate(level)
    return FALLBACK_PROBLEM


def _entry_text(entry: Any) -> str:
    """The human-readable text of one entry (``""`` when there is none).

    A string entry is its own text.  A dict entry speaks through
    ``title``, or ``description`` when it has no title.  A dict that
    carries neither is dumped whole with ``json.dumps`` — a raw JSON
    blob is a poor sentence, but it still names the repair task, and
    dropping the entry would drop the only thing the operator has to
    act on.
    """
    if isinstance(entry, str):
        return entry.strip()
    if entry is None:
        return ""
    if isinstance(entry, dict):
        for key in ("title", "description"):
            value = entry.get(key)
            if isinstance(value, str) and value.strip():
                return value.strip()
    try:
        return json.dumps(entry, ensure_ascii=False)
    except (TypeError, ValueError):
        return ""


def _is_completed_repair_task(entry: Any) -> bool:
    """Whether a repair task entry says it is already done.

    Only dict entries can carry a ``status``.  The comparison ignores
    case and surrounding whitespace: the status is written by a
    generator, not by a schema, and ``Completed`` means the same thing
    as ``completed``.
    """
    if not isinstance(entry, dict):
        return False
    status = entry.get("status")
    if not isinstance(status, str):
        return False
    return status.strip().lower() in COMPLETED_REPAIR_STATUSES


def _repair_task_titles(sources: FailureSources) -> List[str]:
    """Titles of the repair tasks that are still outstanding, at most three.

    The tasks live in ``verification_repair_tasks.json`` under the
    ``tasks`` key.  A snapshot without that key (or with an empty list)
    simply has nothing to suggest — the caller falls through to the
    next level.
    """
    repair_tasks = sources.repair_tasks
    if not isinstance(repair_tasks, dict):
        return []
    tasks = repair_tasks.get("tasks")
    if not isinstance(tasks, list):
        return []
    titles: List[str] = []
    for task in tasks:
        if _is_completed_repair_task(task):
            continue
        text = _entry_text(task)
        if not text:
            continue
        titles.append(text)
        if len(titles) >= MAX_SUGGESTION_ITEMS:
            break
    return titles


def _report_decision_items(sources: FailureSources) -> List[str]:
    """The report's human decisions and unresolved items, at most three.

    ``human_decisions`` comes first: those are the questions an
    operator was already asked to answer, so they are the ones worth
    repeating.  ``unresolved`` follows — what the verification could
    not settle on its own.
    """
    report = sources.report
    if not isinstance(report, dict):
        return []
    items: List[str] = []
    for key in ("human_decisions", "unresolved"):
        entries = report.get(key)
        if not isinstance(entries, list):
            continue
        for entry in entries:
            text = _entry_text(entry)
            if text:
                items.append(text)
    return items[:MAX_SUGGESTION_ITEMS]


def _truncate_suggestion(text: str) -> str:
    """Cap ``text`` at :data:`MAX_SUGGESTION_CHARS`, ellipsis included."""
    if len(text) <= MAX_SUGGESTION_CHARS:
        return text
    return text[: MAX_SUGGESTION_CHARS - 1] + "…"


def _base_drift_suggestion(sources: FailureSources) -> str:
    """The suggestion for a round that stopped on a base-drift conflict.

    A base-drift conflict is neither a product defect nor a repair
    task the executor can run: it is the **branch** that has to be
    reconciled with its base, or a merge attempt that has already been
    spent.  The generic fallback sentence says neither — on 2026-12-22
    the operator was told to "re-run the verification" for a round that
    could not possibly pass, because the attempt budget had run out.

    Two situations, and they need different words:

    * a repair task **exists** — the conflict is being worked on, and
      the suggestion names the task so the operator can follow it;
    * no task exists — either the plan refused to write one (the
      attempt budget is spent), or there was nothing to write.  Then
      the suggestion says what a human has to do.

    Returns ``""`` when this is not a base-drift stop at all: the
    caller then falls through to the next level.
    """
    report = sources.report if isinstance(sources.report, dict) else {}
    raw_conflicts = report.get("base_drift_conflicts")
    conflicts = raw_conflicts if isinstance(raw_conflicts, dict) else {}
    if (
        sources.stop_reason != "base_drift_conflicts"
        and not isinstance(raw_conflicts, dict)
    ):
        return ""

    conflict_files = conflicts.get("conflict_files")
    file_count = len(conflict_files) if isinstance(conflict_files, list) else 0
    base_ref = str(conflicts.get("base_ref") or "base")
    task_id = str(
        report.get("base_drift_repair_task_id")
        or conflicts.get("base_drift_repair_task_id")
        or ""
    )
    raw_declined = conflicts.get("base_drift_repair_task_declined")
    declined = raw_declined if isinstance(raw_declined, dict) else {}

    if task_id:
        return f"建议修复：合并 {base_ref} 冲突（{file_count} 个文件，任务 {task_id}）"
    if str(declined.get("reason") or "") == "attempts_exhausted":
        # 历史报告兼容：2026-12-26 起新代码不再产生这个 reason（base-drift
        # 合并修复任务不再有次数上限），但旧计划的报告还留在盘上，仍要读得懂。
        return (
            f"base 漂移合并冲突：{base_ref} 冲突 {file_count} 个文件；"
            f"未自动建修复任务（已尝试 {declined.get('attempts')} 次，"
            f"上限 {declined.get('limit')}）"
            "——需人工解冲突后重跑，或提高上限"
        )
    return f"合并 {base_ref} 冲突（{file_count} 个文件）：需人工解冲突后重跑验证"


def extract_suggestion(sources: FailureSources) -> str:
    """The one-line "what to do about it" message for a failed plan.

    Three levels, in the order R1 fixes them:

    1. the titles of the repair tasks that are **not** done yet (at
       most three) — ``建议修复：…``;
    2. the report's ``human_decisions`` / ``unresolved`` (at most three)
       — ``待人工确认：…``;
    3. the fixed sentence :data:`FALLBACK_SUGGESTION`.

    Between the second level and the fallback sits one more case: a
    round that stopped on a **base-drift conflict** says so in its own
    words (see :func:`_base_drift_suggestion`).  It is not a level of
    its own — it does not outrank a repair task or a pending decision —
    but the fallback sentence is wrong for it: "re-run the
    verification" is not what a branch that cannot be merged needs.

    The result never exceeds :data:`MAX_SUGGESTION_CHARS` characters —
    a long title is cut and marked with an ellipsis, because the
    message has to fit into a waiting row and a push notification.
    """
    titles = _repair_task_titles(sources)
    if titles:
        return _truncate_suggestion("建议修复：" + "；".join(titles))
    items = _report_decision_items(sources)
    if items:
        return _truncate_suggestion("待人工确认：" + "；".join(items))
    base_drift = _base_drift_suggestion(sources)
    if base_drift:
        return _truncate_suggestion(base_drift)
    return FALLBACK_SUGGESTION


# ---------------------------------------------------------------------------
# The announcement
# ---------------------------------------------------------------------------


def build_question(problem: str, suggestion: str) -> str:
    """The question a human is asked about a failed plan.

    The text is the problem, then the suggestion, on two lines::

        [failure_review] 验证失败：登录接口 500
        建议：建议修复：修复登录接口

    The ``[failure_review]`` prefix is how the kind is marked **in the
    text**: the decision schema carries no ``kind`` field, so the
    prefix is what a reader of the question sees.  The machine-readable
    counterpart is the decision's ``source`` field, which says the same
    thing.
    """
    return "[failure_review] " + problem + "\n建议：" + suggestion


def _plan_directory(plan_id: str, plan_dir: Optional[Path]) -> Path:
    """The directory the failure is announced in.

    Given explicitly when the caller knows it; otherwise the plan's own
    directory under the plans root — the same root every other
    plan-artefact writer resolves through
    :func:`config_paths.resolve_plans_dir`.
    """
    if plan_dir is not None:
        return Path(plan_dir)
    return resolve_plans_dir() / plan_id


def _announcement_round(
    round_number: Optional[int], sources: FailureSources
) -> int:
    """The round the announcement belongs to.

    The caller's round wins when it is a usable one (a non-negative
    integer — a round is a counter); otherwise the round the loaded
    sources carry, which is ``0`` when nothing said which round this
    was.
    """
    if isinstance(round_number, bool) or not isinstance(round_number, int):
        return sources.round
    if round_number < 0:
        return sources.round
    return round_number


def _review_round(review: Mapping[str, Any]) -> int:
    """The round a stored record belongs to.

    A record that carries no round belongs to round ``0`` — the same
    convention :func:`load_sources` uses for "nothing said which round
    this was".
    """
    value = review.get("round")
    if isinstance(value, bool) or not isinstance(value, int):
        return 0
    return value


def _record_created_at(directory: Path, round_number: int) -> str:
    """When this round's record was first written.

    The same round announced twice is **one** record: its ``created_at``
    is the first one's, so a second announcement does not read as a
    second failure.  A different round is a different record, so it gets
    a fresh stamp.
    """
    existing = read_review(directory)
    if existing is not None and _review_round(existing) == round_number:
        stamp = str(existing.get("created_at") or "")
        if stamp:
            return stamp
    return datetime.now(timezone.utc).isoformat()


def _write_review(directory: Path, payload: Dict[str, Any]) -> None:
    """Write the sidecar, atomically, and never raise.

    A sidecar that cannot be written is a lost convenience, not a lost
    decision: the decision is already in the store, and the caller
    still gets its ``decision_id`` back.
    """
    try:
        atomic_write_json(
            directory / FAILURE_REVIEW_FILENAME, payload, logger=logger
        )
    except Exception:  # noqa: BLE001 - the sidecar is a convenience.
        logger.warning(
            "failure_review: writing %s failed", FAILURE_REVIEW_FILENAME,
            exc_info=True,
        )


def _is_parked_reason(reason: Optional[str]) -> bool:
    """Whether the reason says the run is *waiting*, not *failing*."""
    if not reason:
        return False
    return str(reason).strip() in PARKED_STOP_REASONS


def _executor_stop_reason(directory: Path) -> Optional[str]:
    """The reason the executor wrote down, as the executor saw it.

    The caller of :func:`announce_failure` sees the run from the outside
    ("the executor exited with unfinished tasks"); the executor saw the
    reason from the inside ("waiting for a human decision").  The two
    are different facts about the same run, and only the inner one says
    whether the run actually failed — so both are read.

    ``None`` means "the executor wrote nothing down" — no file, an
    unreadable file, a broken file, or a file that is not an object.
    """
    from plan_artifacts import TASKS_FILENAME

    data = _read_json_object(Path(directory) / TASKS_FILENAME)
    if not data:
        return None
    reason = data.get("stop_reason")
    if not reason:
        return None
    return str(reason)


def _plan_phase(plan_id: str) -> Optional[str]:
    """The plan's current phase, read from the one authority for it.

    ``plan_routing.current_phase`` is the authority; the legacy
    ``plan_state.json`` is a read-only cache of it, so it is not read
    here.  ``None`` means **unknown** — the row is not there, or it
    cannot be read — and unknown is not the same as "not terminal".

    The state-machine imports are inside the function on purpose: this
    module's top level imports nothing but ``plan_state`` /
    ``config_paths`` / ``hitl`` / ``utils``, and the import boundary is
    part of the module's contract (see the module docstring).
    """
    return _routing_phases([plan_id]).get(plan_id)


def _routing_phases(plan_ids: Sequence[str]) -> Dict[str, Optional[str]]:
    """The plans' current phases, read in one pass.

    Every plan's phase is ``None`` when it cannot be read — the row is
    not there, or the database cannot be opened.  ``None`` means
    **unknown**, and unknown is not the same as "not terminal".

    The state-machine imports are inside the function on purpose: this
    module's top level imports nothing but ``plan_state`` /
    ``config_paths`` / ``hitl`` / ``utils``, and the import boundary is
    part of the module's contract (see the module docstring).

    One pass, one connection: the panel polls the read model every few
    seconds, and a tree with a dozen announced failures must not turn
    one poll into a dozen database opens.

    **One plan's bad row does not cost the others their phase.**  The
    read of each plan is guarded on its own, so a row that cannot be
    read leaves **that** plan unknown and the rest are read as usual.
    A single try around the whole loop would answer "every phase is
    unknown" for one broken row — and unknown means *keep the review*,
    so one bad row would keep a dozen questions alive that should have
    been retired.
    """
    wanted = [plan_id for plan_id in plan_ids if plan_id]
    phases: Dict[str, Optional[str]] = {plan_id: None for plan_id in wanted}
    if not wanted:
        return phases
    try:
        from state_machine.db.connection import open as open_db
        from state_machine.db.schema import migrate
        from state_machine.repositories.routing_repository import (
            RoutingRepository,
        )

        conn = open_db(resolve_state_db_path())
        try:
            migrate(conn)
            routing = RoutingRepository(conn)
            for plan_id in wanted:
                try:
                    row = routing.current(plan_id)
                except Exception:  # noqa: BLE001 - one bad row is not a verdict.
                    logger.warning(
                        "failure_review: the phase of plan %s could not be read",
                        plan_id,
                        exc_info=True,
                    )
                    continue
                if not row:
                    continue
                phase = row.get("current_phase")
                if not phase:
                    continue
                phases[plan_id] = str(phase)
        finally:
            conn.close()
    except Exception:  # noqa: BLE001 - the phase is a fact, not a verdict.
        logger.warning(
            "failure_review: reading the phases of %s failed",
            ", ".join(wanted),
            exc_info=True,
        )
        return {plan_id: None for plan_id in wanted}
    return phases


def failure_review_phases(plan_ids: Sequence[str]) -> Dict[str, Optional[str]]:
    """The plans' current phases, read **once**, for the panel's readers.

    The panel answers one request with two panels — 「等待中」 and
    「待你审核」 — and the two are two views of **one** question.  They
    must not disagree, so the phases are read once per request and the
    same map is handed to both readers.  Reading them twice would let
    the two panels see two different phases of the same plan (the plan
    moved in between), and would open the database twice per poll.

    A phase that cannot be read is ``None`` — **unknown**, which is not
    the same as "not terminal".
    """
    return _routing_phases(list(plan_ids))


def normalized_phase(phase: Optional[str]) -> Optional[str]:
    """The phase as the vocabulary spells it today.

    Two vocabularies have to be folded together before a phase can be
    judged, because the **rows** were written by older versions of the
    framework:

    * :func:`plan_state.normalize_phase` maps the phases that were
      renamed (``verification_rerunning`` → ``verification_repairing``,
      ``verification_stopping`` → ``user_stopping``);
    * ``plan_lifecycle._PHASE_ALIASES`` maps the pre-v5 **stage** words
      that a row written before the migration may still carry —
      ``terminal_failed`` → ``failed``, ``terminal_done`` →
      ``completed`` and the rest.

    A row that still carries ``terminal_failed`` says the plan
    **failed**, and a review about a failed plan must not be retired
    because the word is old.  Judging the raw word instead would throw
    the review away — and the plan it is about really did fail.

    The ``plan_lifecycle`` import is inside the function on purpose:
    this module's top level imports nothing but ``plan_state`` /
    ``config_paths`` / ``hitl`` / ``utils``, and the import boundary is
    part of the module's contract (see the module docstring).
    """
    if phase is None:
        return None
    normalized = normalize_phase(phase)
    if not isinstance(normalized, str):
        return normalized
    from plan_lifecycle import _PHASE_ALIASES

    return _PHASE_ALIASES.get(normalized.strip().lower(), normalized)


def is_failure_terminal_phase(phase: Optional[str]) -> bool:
    """Whether the phase is one of the failure-shaped terminal phases.

    The one definition of "this plan is sitting in a failure":
    :data:`FAILURE_TERMINAL_PHASES`.  A phase that is not there (or not
    readable) is not a failure phase.

    The phase is **normalized** first (see :func:`normalized_phase`), so
    a row that still carries an old word — ``terminal_failed`` — is
    judged as the phase it stood for.
    """
    if not phase:
        return False
    return str(normalized_phase(phase) or "").strip() in FAILURE_TERMINAL_PHASES


def failure_review_stale_plans(
    plan_ids: Sequence[str],
    *,
    phases: Optional[Dict[str, Optional[str]]] = None,
) -> Dict[str, bool]:
    """Which of these plans have left the failure-shaped terminal phases.

    A failure review is a question about a plan that **failed**.  Once
    the plan has left the failure phases — it is running again, it
    finished, it is in the finishing stage — the question is about a
    state the plan is no longer in, and it must not keep a row on the
    operator's panel.

    **A phase that cannot be read is not a veto.**  Unknown means the
    routing row is not there or the database cannot be opened, and the
    doubt resolves towards **keeping** the question: a review nobody
    needed is one row on a panel, while a review that was thrown away
    because the database was busy is a failure nobody was told about.
    The same rule :func:`is_terminal_failure` applies on the other
    side of the same question.

    Parameters
    ----------
    plan_ids:
        The plans to judge.
    phases:
        The phases already read for these plans, when the caller has
        them.  The panel answers **one** request with **two** panels, and
        the two must not disagree about one question — so the caller
        reads the phases **once** and hands the same map to both
        readers.  ``None`` means "read them here".

    Returns
    -------
    dict
        ``plan_id`` → whether that plan's failure review has gone
        stale.  A plan that is not in the argument is not in the
        answer.
    """
    if phases is None:
        phases = _routing_phases(list(plan_ids))
    else:
        missing = [plan_id for plan_id in plan_ids if plan_id not in phases]
        if missing:
            # The map the caller handed over does not cover every plan
            # that was asked about.  The ones it does not cover are
            # read here rather than answered "unknown": unknown means
            # *keep the review*, and a map that was built for another
            # question must not keep a question alive by accident.
            phases = {**phases, **_routing_phases(missing)}
    return {
        plan_id: (
            phases.get(plan_id) is not None
            and not is_failure_terminal_phase(phases.get(plan_id))
        )
        for plan_id in plan_ids
        if plan_id
    }


#: The note a retired failure review is settled with.
#:
#: The question is settled as ``unroutable`` — the store's own word for
#: a question that is not asked any more — and **not** as ``paused``.
#: ``paused`` is an **open** state (:data:`hitl.service.OPEN_STATUSES`):
#: it holds the scheduling gate shut
#: (:data:`hitl.service.BLOCKING_STATUSES`), and
#: :func:`hitl.service.answer_decision` accepts an answer to it and
#: resumes the plan through it.  A retired question must do neither: the
#: plan has already left the failure phases, so it must not keep the
#: schedule shut, and the question must not be answerable any more.
#:
#: The note says **why**, so an audit reader knows the question was
#: retired because the plan left the failure phases — not because
#: somebody answered it.
RETIRED_FAILURE_REVIEW_NOTE = (
    "failure review retired: the plan has left the failure terminal "
    "phases, so the question is no longer asked"
)

#: The states a failure review can be in, as the **readers** see them.
#:
#: The two panels, the detail view and the read-only endpoint all ask
#: the same question about a review — *is this still a question somebody
#: waits for?* — and they must not answer it differently.  These four
#: words are that one answer.
#:
#: ``waiting``
#:     The decision is pending and the plan is still in a failure phase.
#:     This is the only state a review is shown in.
#: ``settled``
#:     The decision is no longer pending: it was retired, answered or
#:     defaulted.  It is not waiting for anybody.
#: ``stale``
#:     The decision is still pending, but the plan has left the failure
#:     phases: the question is about a state the plan is no longer in.
#:     It is settled on the way out.
#: ``unknown``
#:     The decision could not be read — the store is busy, or the row
#:     belongs to another plan.  **Unknown is not a reason to hide a
#:     question**: the doubt resolves towards keeping it.
#: ``missing``
#:     There is **no such decision** — the sidecar names a row that is
#:     not in the store.  That is not a doubt: the question does not
#:     exist, so there is nothing to wait for.
#: ``foreign``
#:     The decision belongs to **another plan**.  That is not a doubt
#:     either — it is a fact, and the fact says the question is not this
#:     plan's question at all.  A sidecar can be copied, and a copied
#:     one must not put a row on this plan's panel: the row would sit
#:     there forever (the question is about the other plan, so it is
#:     never stale here and never retired here) and it could not be
#:     answered from here either.
#: ``recorded``
#:     2026-12-22: the review is a **record**, not a question.  Nobody
#:     waits for it, nothing has to be answered, and it holds the plan's
#:     schedule nowhere.  It is still shown while the plan is in a
#:     failure phase, and it stops being shown once the plan leaves it
#:     (that is the ``stale`` answer below).  The sidecar says which it
#:     is: an **empty** ``decision_id`` names a record, a filled one
#:     names a decision.
REVIEW_WAITING = "waiting"
REVIEW_SETTLED = "settled"
REVIEW_STALE = "stale"
REVIEW_UNKNOWN = "unknown"
REVIEW_MISSING = "missing"
REVIEW_FOREIGN = "foreign"
REVIEW_RECORDED = "recorded"


def _retire_with_store(
    store: HitlStore, decision_id: str, plan_id: str, note: str
) -> bool:
    """Retire one decision through an open store."""
    decision = store.get(decision_id)
    if decision is None:
        return False
    if str(getattr(decision, "plan_id", "") or "") != str(plan_id):
        # The decision belongs to **another** plan.  The record that
        # named it is a copy, a leftover, or a mistake — and retiring
        # it would answer a question somebody else is waiting for.
        logger.warning(
            "failure_review: the decision %s belongs to plan %s, not to "
            "plan %s — it is left alone",
            decision_id,
            getattr(decision, "plan_id", None),
            plan_id,
        )
        return False
    if getattr(decision, "status", None) != DecisionStatus.PENDING.value:
        # Only a question somebody still waits for is retired.  A
        # question that was already retired or answered is left exactly
        # as it is — and the call writes nothing, so the steady-state
        # poll stays read-only.
        return False
    return bool(store.mark_unroutable(decision_id, note=note))


def retire_failure_review(
    decision_id: str,
    *,
    plan_id: str,
    store: Optional[HitlStore] = None,
    note: str = RETIRED_FAILURE_REVIEW_NOTE,
) -> bool:
    """Retire one failure-review question; ``True`` when this call did it.

    A retired question is settled as ``unroutable``: the question is not
    asked any more, nobody waits for it, and it must not hold the plan's
    schedule shut behind it.  The transition is **pending-only**, so
    calling this twice settles once — the second call finds the row
    settled and writes nothing.  A question that was already answered is
    left exactly as it is — it was answered, and this is not its story to
    tell.

    **The decision must belong to ``plan_id``.**  The read side finds
    the decision through a sidecar that lives in the plan's own
    directory, and a sidecar can be copied: retiring a decision that
    belongs to another plan would answer a question somebody else is
    waiting for.  The ownership is checked before anything is written.

    Parameters
    ----------
    decision_id:
        The decision to retire.
    plan_id:
        The plan the decision must belong to.
    store:
        The store to write through.  One is opened for the call when not
        given; a store that cannot be opened answers ``False``.
    note:
        The note the retirement is recorded with.

    Returns
    -------
    bool
        ``True`` when this call is the one that retired the decision.
    """
    if not decision_id or not plan_id:
        return False
    try:
        if store is not None:
            return _retire_with_store(store, decision_id, plan_id, note)
        with HitlStore(resolve_state_db_path()) as opened:
            return _retire_with_store(opened, decision_id, plan_id, note)
    except Exception:  # noqa: BLE001 - a question that cannot be retired is not a failure.
        logger.warning(
            "failure_review: the decision %s could not be retired",
            decision_id,
            exc_info=True,
        )
        return False


def retire_plan_failure_reviews(
    plan_id: str,
    *,
    store: Optional[HitlStore] = None,
    note: str = RETIRED_FAILURE_REVIEW_NOTE,
) -> List[str]:
    """Retire every pending failure-review question of one plan.

    This is the **write** half of the retirement: the plan has left the
    failure phases, so the questions asked about that failure are no
    longer asked.  The read side does the same thing when it notices —
    this is the path that does not depend on anybody polling the panel.

    Only the **pending** questions are retired, and only the ones that
    belong to this plan.  The questions that were already retired or
    answered are left as they are.

    Returns
    -------
    list of str
        The ids of the decisions this call retired.
    """
    if not plan_id:
        return []
    retired: List[str] = []
    try:
        if store is not None:
            opened: Any = store
            close = False
        else:
            opened = HitlStore(resolve_state_db_path())
            close = True
        try:
            for decision in list(opened.list_by_plan(plan_id)):
                if getattr(decision, "source", None) != FAILURE_REVIEW_SOURCE:
                    continue
                decision_id = str(getattr(decision, "decision_id", "") or "")
                if not decision_id:
                    continue
                if _retire_with_store(opened, decision_id, plan_id, note):
                    retired.append(decision_id)
        finally:
            if close:
                opened.close()
    except Exception:  # noqa: BLE001 - a question that cannot be retired is not a failure.
        logger.warning(
            "failure_review: the failure reviews of plan %s could not be retired",
            plan_id,
            exc_info=True,
        )
    return retired


def retire_failure_reviews_on_phase_change(
    plan_id: str,
    previous_phase: Optional[str],
    new_phase: Optional[str],
    *,
    store: Optional[HitlStore] = None,
) -> List[str]:
    """Retire the plan's failure reviews when the plan left a failure phase.

    **This is the one rule, and every phase change goes through it.**
    A plan's phase can be written by three different paths — the plan
    state's transition machinery, its forced writes, and the routing
    repository's compare-and-set — and the failure review has to be
    retired on **all** of them.  A rule that lives on one of them is a
    rule that is true only when the plan happened to move that way: the
    question stays pending, the scheduler's admission reads the pending
    decisions, and the plan sits at ``hitl_pending`` until somebody
    happens to poll the panel.

    The rule itself:

    * the plan was in a **failure** phase (:func:`is_failure_terminal_phase`)
      and
    * it is **not** in one any more —

    then the failure review about that failure is settled.  Both sides
    are judged by :func:`is_failure_terminal_phase`, so the phases are
    normalised on both sides of the comparison: a row that still
    carries ``terminal_failed`` counts as ``failed``, and a phase with
    stray whitespace counts as itself.  The announce gate and the read
    side judge the phases the same way, and this rule must not be the
    one place that disagrees.

    The retirement is **never** this function's business to fail over:
    it happens after the phase write has landed, it never raises, and a
    review that cannot be retired is left pending — which is the safe
    direction (the question stays answerable and the schedule stays
    shut behind it, which is what a pending question means).

    Parameters
    ----------
    plan_id:
        The plan whose phase moved.
    previous_phase:
        The phase the plan was in, as it was written.
    new_phase:
        The phase the plan is in now.
    store:
        The store to write through.  One is opened for the call when
        not given.

    Returns
    -------
    list of str
        The ids of the decisions this call retired.
    """
    if not plan_id:
        return []
    if not is_failure_terminal_phase(previous_phase):
        return []
    if is_failure_terminal_phase(new_phase):
        return []
    return retire_plan_failure_reviews(plan_id, store=store)


def failure_review_state(
    plan_id: str,
    decision_id: str,
    *,
    stale: Optional[Mapping[str, bool]] = None,
    store: Optional[HitlStore] = None,
) -> str:
    """Where this failure review stands — the one judgement the readers share.

    The two panels, the detail view and the read-only endpoint all ask
    the same question about a review — *is this still a question
    somebody waits for?* — and they must not answer it differently: a
    review that is on one panel and not on the other is worse than a
    review that is on neither.  This function is that one answer.

    The answer is one of :data:`REVIEW_WAITING`,
    :data:`REVIEW_SETTLED`, :data:`REVIEW_STALE`, :data:`REVIEW_MISSING`,
    :data:`REVIEW_FOREIGN`, :data:`REVIEW_UNKNOWN` and
    :data:`REVIEW_RECORDED`.

    **Unknown is not a reason to hide a question.**  A store that cannot
    be opened and a row that cannot be read answer ``unknown``: the
    doubt resolves towards keeping the review, because a review nobody
    needed is one row on a panel while a review that was thrown away
    because the database was busy is a failure nobody was told about.

    **A decision of another plan is a different answer.**  A sidecar
    can be copied, and a copied one names a decision that belongs to
    somebody else.  That is a **fact**, not a doubt: the question is
    not this plan's question, so it answers ``foreign`` — and the
    readers leave it alone.  It is not ``unknown``, because a doubt
    that resolves towards keeping the review would put the row on this
    plan's panel forever: the question is about the other plan, so it
    never goes stale here and is never retired here, and it cannot be
    answered from here either.

    **A decision that is not there is a different answer.**  A sidecar
    that names a row the store does not hold answers ``missing``: the
    question does not exist, so there is nothing to wait for and nothing
    to retire.

    **A review that is a record is not a question at all.**  2026-12-22:
    an **empty** ``decision_id`` says the review is a record — there is
    no decision, nobody waits for one, and the record holds the plan's
    schedule nowhere.  It is shown while the plan is still in a failure
    phase (``recorded``) and stops being shown once the plan leaves it
    (``stale`` — the same answer a stale decision gets).

    Parameters
    ----------
    plan_id:
        The plan the review belongs to.  A decision of another plan is
        ``foreign`` — it is not this plan's question.
    decision_id:
        The decision the sidecar names.  Empty names a **record**.
    stale:
        Which of these plans have left the failure phases, as
        :func:`failure_review_stale_plans` answers it.  The caller that
        already has the map hands it over, so the phases are read **once**
        per request and both panels see the same ones.
    store:
        The store to read through.  One is opened for the call when not
        given.
    """
    if not plan_id:
        return REVIEW_UNKNOWN
    if not decision_id:
        # 2026-12-22 — a record, not a question.  Nobody waits for it, so
        # there is no row to read and nothing to retire; what the readers
        # still have to know is whether the plan is **still** in a failure
        # phase, because a record about a failure the plan has left is a
        # record about a state the plan is no longer in.
        if stale is None:
            stale = failure_review_stale_plans([plan_id])
        if stale.get(plan_id):
            return REVIEW_STALE
        return REVIEW_RECORDED
    try:
        if store is not None:
            opened: Any = store
            close = False
        else:
            opened = HitlStore(resolve_state_db_path())
            close = True
        try:
            decision = opened.get(decision_id)
        finally:
            if close:
                opened.close()
    except Exception:  # noqa: BLE001 - a row that cannot be read is not a failure.
        logger.warning(
            "failure_review: the decision %s could not be read",
            decision_id,
            exc_info=True,
        )
        return REVIEW_UNKNOWN
    if decision is None:
        return REVIEW_MISSING
    if str(getattr(decision, "plan_id", "") or "") != str(plan_id):
        # The decision belongs to **another** plan: it is not this
        # plan's question.  A copied sidecar must not put a row on this
        # plan's panel — the row would never go stale here, never be
        # retired here, and could not be answered from here either.
        return REVIEW_FOREIGN
    if str(getattr(decision, "status", "") or "") != DecisionStatus.PENDING.value:
        # Retired, answered or defaulted: the question is not waiting
        # for anybody any more.
        return REVIEW_SETTLED
    if stale is None:
        stale = failure_review_stale_plans([plan_id])
    if stale.get(plan_id):
        return REVIEW_STALE
    return REVIEW_WAITING


def is_terminal_failure(
    plan_id: str,
    *,
    plan_dir: Optional[Path] = None,
    stop_reason: Optional[str] = None,
) -> bool:
    """Whether this failure is a terminal one worth announcing.

    **This is the one rule.**  The execution side (a run that ended
    ``failed``) and the verification side (a verification chain that
    ended ``failed``) ask the same question — "is this a terminal
    failure a human should look at?" — and they get the same answer,
    because they ask the same function.

    Two facts decide it.

    1. **The reason.**  A run that stopped because it is *waiting*
       (:data:`PARKED_STOP_REASONS`) has not failed.  Both the caller's
       reason and the executor's own record are consulted: the caller
       looks at the run from the outside, the executor saw the reason
       from the inside, and the inner reason is the one that says
       whether the work broke.
    2. **The phase.**  A failure is worth announcing when the plan has
       reached a **failure-shaped** terminal phase — one of
       :data:`FAILURE_TERMINAL_PHASES`.  A plan that is still on its way
       (``post_processing``, ``executing``) is not there yet, and the
       announcement would describe a state the plan is about to leave.

    **The phase that announces and the phase that keeps are the same
    set.**  The read side answers "is this review still waiting?" with
    the very same :data:`FAILURE_TERMINAL_PHASES`, and a review is
    retired exactly when the plan leaves it.  The two sides used to
    disagree: the announcement fired in every terminal phase
    (``completed`` and ``archived`` among them), while the read side
    only kept the review in the failure-shaped ones — so a failure was
    announced and then retired by the first poll that read it.  The
    operator was told about a failure and could find nothing to read.
    One vocabulary removes the gap: what can be announced is what can
    be waited for.

    A phase that cannot be read is **not** a veto.  Unknown means the
    plan is not in the state machine yet (a legacy plan, a plan with
    no routing row), and the doubt resolves towards announcing: a
    review nobody needed is one row on a panel, a failure nobody was
    told about is a plan that died quietly.
    """
    directory = _plan_directory(plan_id, plan_dir)
    if _is_parked_reason(stop_reason):
        return False
    if _is_parked_reason(_executor_stop_reason(directory)):
        return False
    phase = _plan_phase(plan_id)
    if phase is not None and not is_failure_terminal_phase(phase):
        return False
    return True


def announce_failure(
    plan_id: str,
    *,
    plan_dir: Optional[Path] = None,
    stop_reason: Optional[str] = None,
    failed_tasks: Optional[List[Dict[str, Any]]] = None,
    round: Optional[int] = None,
) -> Optional[str]:
    """Announce a failed plan to a human, and report the record.

    The plan has reached its terminal failure.  This leaves a **record**
    behind — what went wrong, what should happen about it, and when it
    was noticed — for the read-only consumers (the plan's detail view and
    the read-only endpoint).

    2026-12-22: this used to ask the question "what went wrong, and what
    should happen next?" as a **decision** — a row a human could answer on
    the panel.  The only answer it offered was ``ack``, so it asked
    somebody to do nothing, and it cost them a message ("⏳ HITL 决策待处理
    … 选项 1) ack"), held the plan's schedule behind a question nobody was
    going to answer, and — because answering a decision that is not a
    terminal record resumes the plan — restarted a plan that had already
    failed.  So the announcement is now a record and nothing else: there
    is no row in ``plan_decisions``, no message, and nothing to answer.

    Parameters
    ----------
    plan_id:
        The plan the failure belongs to.
    plan_dir:
        Where the plan's artefacts live.  Defaults to the plan's own
        directory under the plans root.
    stop_reason:
        Why the plan stopped, as the caller knows it.
    failed_tasks:
        The tasks that failed, as the caller knows them.
    round:
        The round this failure belongs to.  Defaults to the round the
        loaded artefacts carry.

    Returns
    -------
    The ``record_id`` of the record the failure was announced as, or
    ``None`` when the announcement itself failed.

    The function **never raises**.  The announcement is a side path: the
    plan has already failed, and a failure to report the failure must
    not become a second failure.  Every error is logged (with
    ``exc_info``) and reported as ``None``.

    Announcing the same plan twice in the same round is idempotent: the
    record that is already there is the one this announcement writes —
    its ``created_at`` is kept, so the second announcement is not a second
    record.

    **Only a terminal failure is announced.**  The question "is this a
    terminal failure worth announcing?" is asked once, by
    :func:`is_terminal_failure`, and both callers — the execution side
    and the verification side — get the same answer.  A run that is
    waiting for a human, and a plan that has not reached its terminal
    phase yet, produce no record at all: there is no failure to review.
    """
    try:
        directory = _plan_directory(plan_id, plan_dir)
        if not is_terminal_failure(
            plan_id, plan_dir=directory, stop_reason=stop_reason,
        ):
            logger.info(
                "failure_review: plan %s is not a terminal failure — "
                "nothing is announced",
                plan_id,
            )
            return None
        try:
            directory.mkdir(parents=True, exist_ok=True)
        except OSError:
            # A directory that cannot be created is not fatal here: the
            # sidecar write below reports the problem on its own.
            pass

        sources = load_sources(
            directory,
            stop_reason=stop_reason,
            failed_tasks=failed_tasks,
        )
        round_number = _announcement_round(round, sources)
        problem = extract_problem(sources)
        suggestion = extract_suggestion(sources)
        question = build_question(problem, suggestion)

        # 2026-12-22 — the record, not a decision.  The ``decision_id``
        # is **empty**: that is what says "there is no question here",
        # and the readers read it as such.
        record_id = f"{FAILURE_REVIEW_RECORD_PREFIX}{plan_id}:{round_number}"
        created_at = _record_created_at(directory, round_number)

        _write_review(
            directory,
            {
                "decision_id": "",
                "record_id": record_id,
                "problem": problem,
                "suggestion": suggestion,
                "created_at": created_at,
                "plan_id": plan_id,
                "round": round_number,
                "question": question,
            },
        )
        return record_id
    except Exception:  # noqa: BLE001 - the announcement must never raise.
        logger.warning(
            "failure_review: announcing the failure of plan %s failed", plan_id,
            exc_info=True,
        )
        return None


def read_review(plan_dir: Path) -> Optional[Dict[str, Any]]:
    """Read the failure-review sidecar of a plan, or ``None``.

    The read-only consumers — the panel's read-only endpoint, the
    waiting row — read the sidecar rather than the store: they show
    what was announced, and they must not be able to change it.

    ``None`` means "there is nothing to show": no sidecar, a sidecar
    that does not parse, or a sidecar that is missing one of the fields
    :data:`_REVIEW_REQUIRED_KEYS`.  The function never raises — a
    read-only consumer must not fall over because a file is broken.
    """
    path = Path(plan_dir) / FAILURE_REVIEW_FILENAME
    try:
        raw = path.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError):
        return None
    try:
        data = json.loads(raw)
    except ValueError:
        return None
    if not isinstance(data, dict):
        return None
    if any(key not in data for key in _REVIEW_REQUIRED_KEYS):
        return None
    return data
