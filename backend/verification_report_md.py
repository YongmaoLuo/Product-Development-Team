"""``verification_report.json`` → Markdown 的**唯一**派生视图。

背景
----
``verification_report.json`` 是验证结论的**唯一数据源**。Markdown 只是它
的派生视图 —— 同样的 JSON 必须渲染出同样的字节，反过来不成立：Markdown 可以
被手改，但那处改动不再是数据。

所以这个模块只有两条纯函数：

    render(report_json, plan_items, review_state, repair_rows, ...) -> str
    traceability_issues(report_json, plan_json, parsed) -> list[str]

它们**不读时钟、不读环境变量、不读文件系统** —— 输出只由入参决定。输入顺序
打乱（验证点、修复行）输出字节相同，因为所有表格行都按稳定键排序。

四条硬约束
----------
1. **确定性** —— 同一份入参两次渲染字节相同。
2. **顺序无关** —— 验证点按 VP id 排序、审核状态按键排序、修复行按任务 id
   排序；入参顺序打乱不改变输出的任何一个字节。
3. **注入免疫** —— 文本里的 ``|``、换行、HTML 标签一律转义（见
   :data:`_ESCAPES`）：表格不得被拆散，标签不得被解释。
4. **skip 语义** —— 被跳过的验证点显示「未验证」，**不显示**「通过 / 失败」。
   没验过就是没验过：把它记成「通过」会让整份报告在读者眼里变成全绿。

事实来源只有入参
----------------
报告里的每一句话都来自入参：最终结论来自 ``final_verdict``，验证点来自
``verification_points``，计划书条目标题来自 ``plan_items``，审核状态来自
``review_state``，修复行来自 ``repair_rows``。本模块**不补全、不推断、不
兜底**成「通过」—— 缺什么就显示成缺（``—`` / 「未验证」）。

回溯链
------
报告里的每个验证点都必须能回溯回去：

    报告 VP → 机器计划（``verification_plan.json``）→ 计划书条目

链断在哪一环，报告就不可信 —— 读者没法确认「这条结论对应的是哪条判据」。
:func:`traceability_issues` 就是这条链的检查器，它把断链的地方列成**问题
清单**（而不是抛异常）：报告本身还要给人看，缺一条回溯不该让整份报告渲染
不出来。

两个方向都会毁掉这条链：

  * **凭空多出来的 VP** —— 报告里出现机器计划里没有的 id；
  * **delta VP 伪装成已审核条目** —— 增量新增的验证点**不在**已审核的计划书
    里，它必须自报家门（``origin="delta"`` + ``added_reason``），否则一条没人
    审过的判据会以「已审核条目」的样子出现在报告里。

被跳过的验证点同样要能查证：报告里写了「跳过」，就必须出现在
``skipped_items[]`` 里 —— 否则「跳过」和「没跑过」在报告里长得一模一样。

成本跳过
--------
成本闸（缺陷 B 第 4 条）把「执行它会让被验证产品真的调用 provider」的
验证点默认挡下，记一条 ``DEFERRED`` 裁决。``DEFERRED`` 的意思是「这轮
没跑」，**不是**「跑挂了」—— 两者混在一起，操作者会把「没花钱」读成
「失败」，然后去修一条根本没跑过的验证点。

所以报告给它们单列一节（见 :func:`_cost_deferred_rows`），不混进失败
清单；没有这类验证点时整节省略 —— 旧报告逐字节不变。

``DEFERRED`` 还有两种来路，操作者关心的程度并不一样：test 模式下被
成本门挡下（本轮本来就不该花钱，跳过是**预期**的）与别的来路（运行器
自己挡下的、计划侧声明的）。报告把前者单列一节并写清计数（见
:func:`is_test_mode_cost_skip`）—— 否则读者得逐条去翻 ``evidence``
才知道哪些是「test 模式省下来的钱」。
"""

from __future__ import annotations

from typing import Any, Dict, List, Mapping, Optional, Sequence, Set, Tuple

#: test 模式的模式名。
#:
#: 只取**名字**，不取 :func:`plan_mode.resolve_mode` —— 那个解析器对「缺失」
#: 与「非法」的值都会打一条告警，而这里是逐条读报告里的裁决：一份报告里
#: 没有模式标记的 ``DEFERRED`` 是常态，不该刷一屏告警。
from plan_mode import MODE_TEST

#: 报告里那个复用预检块的字段名与「低复用」的阈值（契约见
#: :mod:`verification_reuse_preflight`）。
#:
#: 那个模块是**叶子**（只依赖标准库），所以这里 import 它拉不出环。这个模块
#: 只**读**那个块：它是 JSON 里的数据，Markdown 只是它的另一副样子。
from verification_reuse_preflight import (
    LOW_REUSE_THRESHOLD,
    REUSE_PREFLIGHT_FIELD,
)

#: 表格单元格里没有内容时的占位符。
_MISSING_CELL = "—"

#: 裁决 → 报告里显示的中文标签。
#:
#: **skip 的标签是「未验证」而不是「跳过」**：跳过的验证点没有产生任何结论，
#: 写成「跳过」会让人以为「验过、决定不验」；「未验证」说的是同一件事里更
#: 要紧的一半 —— 没有结论。
_STATUS_LABELS: Dict[str, str] = {
    "passed": "通过",
    "pass": "通过",
    "failed": "失败",
    "fail": "失败",
    "error": "失败",
    "skipped": "未验证",
    "skip": "未验证",
    "not_run": "未验证",
    "notrun": "未验证",
    "unverified": "未验证",
    "partial": "部分通过",
    "partially_passed": "部分通过",
    "blocked": "阻塞",
}

#: 文本 → 安全 Markdown 的替换表。**顺序是契约的一部分**：
#:
#: 反斜杠必须第一个转义，否则后面加上的 ``\|`` 会被二次转义成 ``\\|``，
#: 表格就散了；``&`` 必须早于 ``<`` / ``>``，否则实体里的 ``&`` 会被再
#: 转义一次。
_ESCAPES: Tuple[Tuple[str, str], ...] = (
    ("\\", "\\\\"),
    ("|", "\\|"),
    ("`", "\\`"),
    ("*", "\\*"),
    ("&", "&amp;"),
    ("<", "&lt;"),
    (">", "&gt;"),
    ("\r\n", "\\n"),
    ("\r", "\\r"),
    ("\n", "\\n"),
)

#: 最终结论在报告 JSON 里的候选键（按优先级）。
_VERDICT_KEYS = ("final_verdict", "overall_status", "verdict", "status")

#: 结论本身是 dict 时，取哪个字段当结论文本。
_VERDICT_TEXT_KEYS = (
    "verdict",
    "status",
    "result",
    "state",
    "decision",
    "value",
    "text",
    "name",
)

#: 计划书条目的标题字段（``plan_items`` 的值是 dict 时）。
_PLAN_ITEM_TITLE_KEYS = ("title", "name", "summary", "description", "text", "content")

#: 验证点的说明文字字段（按优先级取第一个非空）。
#:
#: ``actual_result`` 排在最前：它是**这一轮跑出来的结论**（「登录接口返回
#: 200 且字段齐全」），而 ``evidence`` 是结论背后的长证据 —— 几千字的一坨
#: 塞进一个表格单元格里，那不是「说明」，是噪音。计划侧的条目没有
#: ``actual_result``，它落到 ``title`` —— 与从前一样。
_VP_DETAIL_KEYS = (
    "actual_result",
    "title",
    "detail",
    "details",
    "evidence",
    "notes",
    "note",
    "reason",
    "summary",
    "message",
    "description",
    "command",
    "test_command",
)

#: 审核状态的状态字段 / 备注字段。
_REVIEW_STATE_KEYS = ("status", "state", "verdict", "decision", "result")
_REVIEW_NOTE_KEYS = ("note", "reason", "comment", "detail", "details", "summary")

#: 修复行的 id / 验证点 / 说明字段。
_REPAIR_ID_KEYS = ("task_id", "id", "repair_id", "task")
_REPAIR_VP_KEYS = ("vp_id", "verification_point", "vp", "plan_item_id")
_REPAIR_DETAIL_KEYS = (
    "title",
    "description",
    "detail",
    "details",
    "note",
    "notes",
    "reason",
    "summary",
    "message",
)

#: 三张表的表头。
#:
#: 「验证点结果」表多一列「原因」（2026-12-21，缺陷 3）—— 被拒的验证点与
#: 它"为什么被拒"必须出现在报告里：拒绝原因此前只落在执行日志，报告看上去
#: 一切正常，"这条验证点没有可用范围"这个计划缺陷就查不到。
#:
#: 这一列是**条件列**：报告里没有缺范围的原因时，表头与表格逐字节不变
#: （存量报告不许因为多一列而变样 —— 见
#: ``tests/unit/test_report_test_mode_cost_section.py`` 的黄金输出）。
_VP_HEADER = ("VP", "计划书条目", "状态", "说明", "原因")
_VP_HEADER_WITHOUT_REASON = ("VP", "计划书条目", "状态", "说明")
_REVIEW_HEADER = ("条目", "审核状态", "说明")
_REPAIR_HEADER = ("修复任务", "验证点", "状态", "说明")

#: 报告里「缺范围原因」所在的字段 —— 执行器的 ``covers_missing_reasons()``
#: 经供数链路（``verification_loop`` → 报告构建）写进报告 JSON。
#:
#: 值是 ``{vp_id: 原因}``；原因以 ``covers_missing`` 开头（既有匹配口径），
#: 细节可读（如 ``covers_missing:path_not_found:<path>``）。
COVERS_MISSING_REASONS_FIELD = "covers_missing_reasons"

#: 「缺范围」小节的标题（渲染时前面加 ``##``）。
COVERS_MISSING_SECTION_TITLE = "范围缺失（covers_missing）"

#: 「缺范围」小节的表头。
_COVERS_MISSING_HEADER = ("VP", "原因")

#: 「因成本跳过」小节的表头。
_COST_DEFERRED_HEADER = ("VP", "成本", "原因")

#: 「因成本跳过」小节的标题（渲染时前面加 ``##``）。
COST_DEFERRED_SECTION_TITLE = "因成本跳过（DEFERRED）"

#: 「test 模式下因成本门跳过」小节的标题（渲染时前面加 ``##``）。
#:
#: 标题本身是常量，**条数是数据** —— 计数（``（共 N 条）``）在渲染时补上。
COST_GATE_TEST_MODE_SECTION_TITLE = "test 模式下因成本门跳过"

#: 复用标记：一条结论是从**第几轮**复用来的。
#:
#: **缺这个字段 = 本轮真跑**。复用是例外，而例外必须说得出凭什么 ——
#: 凭什么就是这一条。没有它，「本轮真跑」与「复用上一轮的结论」在报告里
#: 长得一模一样：一份 27 条全绿的报告可能只有 7 个验证点真的跑过。
REUSED_FROM_ROUND_FIELD = "reused_from_round"

#: 「复用」小节的标题（渲染时前面加 ``##``）。
REUSE_SECTION_TITLE = "复用"

#: 「复用」小节的表头。
_REUSE_HEADER = ("VP", "状态", "来源")

#: 「复用预检」小节的标题（渲染时前面加 ``##``）。
#:
#: 它与「复用」小节说的**不是**一件事：「复用」列的是**哪几条**结论是复用来的，
#: 「复用预检」说的是这一轮**整体**复用了多少、复用率多少、没复用的主因是什么。
#: 报告要能自己看出「复用有没有生效」，就得有一节说这个 —— 账本与轮次日志里
#: 有这些数，但报告之前自己一个字都不说。
REUSE_PREFLIGHT_SECTION_TITLE = "复用预检"

#:
#: 三套叫法都真实存在：``verification_results`` 是执行器写回报告的标准字段，
#: ``results`` 是判断阶段 LLM schema 的字段名，``verification_points`` 是
#: 计划侧的验证点（执行之后状态会落回它）。三处都可能出现 ``DEFERRED`` ——
#: 全读，按 VP id 合并。
_COST_DEFERRED_FIELDS = ("verification_results", "results", "verification_points")

#: 报告里装着**验证点结论**的字段（按优先级，结论侧优先）。
#:
#: 与 :data:`_COST_DEFERRED_FIELDS` 同一套叫法、同一套理由 —— 只是这里取的是
#: 全部结论，而不只是 ``DEFERRED`` 那几条。计划侧的 ``verification_points``
#: 排在最后：它给的是计划书条目（``plan_item_id``），结论侧给的是状态与结论，
#: 两者互补时结论侧说了算。
_VP_ENTRY_FIELDS = ("verification_results", "results", "verification_points")

#: 「因成本跳过」的状态值（大写比较）。
_COST_DEFERRED_STATUS = "DEFERRED"

#: 原因字段（``reasons`` 之外的单值候选）。
_COST_REASON_KEYS = ("reason", "detail", "details", "message", "summary", "note", "notes")

#: 报告里列出「被跳过」的验证点 id 的字段。
#:
#: **必须有** —— 报告里写了「跳过」却没进这个清单，「跳过」和「没跑过」在
#: 报告里就长得一模一样，读者没法判断这条结论到底是被跳过了还是漏跑了。
SKIPPED_ITEMS_FIELD = "skipped_items"

#: 增量新增的验证点在报告里的来源标记值。
DELTA_ORIGIN = "delta"

#: 增量新增的验证点必须自带的依据字段（为什么会有这条 VP）。
DELTA_REASON_FIELD = "added_reason"

#: 判定为「跳过」的状态（小写比较）。
#:
#: 只收**明确的**跳过语义：``not_run`` / ``unverified`` 这类是「还没验过」，
#: 与「决定不验」不是一回事，把它们混进来会让「跳过」这个清单失去意义。
_SKIP_STATUSES = frozenset({"skipped", "skip"})

#: 机器计划里验证点列表的候选键（LLM schema / 执行器 schema 两套叫法）。
_PLAN_POINT_KEYS = ("verification_points", "vps")


def _escape(text: Any) -> str:
    """把一段文本变成表格 / 正文里安全的 Markdown。

    转义五件事（顺序见 :data:`_ESCAPES`）：

      1. 反斜杠 —— 先转，否则后加的 ``\\|`` 会被二次转义；
      2. 竖线 —— 表格分隔符，不转义表格就散架；
      3. 反引号 / 星号 —— 不转义会被解释成代码 / 强调；
      4. ``&`` / ``<`` / ``>`` —— HTML 实体，标签不得被解释；
      5. 换行 / 回车 —— 一行表格不能被换行拆成两行。

    :param text: 任意值（非字符串按空处理）。
    :return: 转义后的文本。
    """
    if not isinstance(text, str):
        return ""
    escaped = text
    for raw, replacement in _ESCAPES:
        escaped = escaped.replace(raw, replacement)
    return escaped


def _text(value: Any) -> str:
    """取一段纯文本：字符串去首尾空白，其它类型一律空。

    :param value: 任意值。
    :return: 文本（可能为空串）。
    """
    if not isinstance(value, str):
        return ""
    return value.strip()


def _first_text(value: Any, keys: Sequence[str]) -> str:
    """从一个值里取第一段非空文本。

    * 字符串 → 去掉首尾空白后的自身；
    * dict → 按 ``keys`` 的顺序取第一个非空字段（字段值再递归一次）；
    * 其它类型 → 空串（**不 str() 兜底** —— 拿一个 dict 的 repr 当标题只会
      把内部结构泄进报告）。

    :param value: 任意值。
    :param keys: dict 情形下按优先级尝试的字段名。
    :return: 文本（可能为空串）。
    """
    if isinstance(value, str):
        return value.strip()
    if isinstance(value, Mapping):
        for key in keys:
            text = _first_text(value.get(key), keys)
            if text:
                return text
        return ""
    return ""


def _status_label(raw: Any, missing: str = "未验证") -> str:
    """把一条状态翻成报告里显示的标签。

    * 已知状态 → :data:`_STATUS_LABELS` 里的中文标签；
    * 未知状态 → 原文（调用方负责转义）—— 不猜、不兜底成「通过」；
    * 状态缺失 → ``missing``。

    :param raw: 报告里的 ``status`` 字段。
    :param missing: 状态缺失时显示什么。
    :return: 标签文本。
    """
    text = _text(raw)
    if not text:
        return missing
    return _STATUS_LABELS.get(text.lower(), text)


def _plan_item_cell(plan_items: Mapping[str, Any], plan_item_id: str) -> str:
    """计划书条目在表格里的展示文本。

    查得到标题 → ``标题（条目 id）``（留 id 是为了能反查回计划书）；查不到
    标题 → 条目 id 本身。

    :param plan_items: ``{条目 id: 标题或条目 dict}``。
    :param plan_item_id: 条目 id。
    :return: 展示文本（可能为空串）。
    """
    if not plan_item_id:
        return ""
    title = _first_text(plan_items.get(plan_item_id), _PLAN_ITEM_TITLE_KEYS)
    if not title:
        return plan_item_id
    if title == plan_item_id:
        return title
    return f"{title}（{plan_item_id}）"


def _vp_entries(report: Mapping[str, Any]) -> List[Mapping[str, Any]]:
    """报告里的验证点结论条目（按 VP id 合并，结论侧优先）。

    三套叫法都真实存在（见 :data:`_VP_ENTRY_FIELDS`）：``verification_results``
    是执行器写回报告的标准字段，``results`` 是判断阶段 LLM schema 的字段名，
    ``verification_points`` 是计划侧的验证点。全读，按 VP id 合并 ——
    同一个验证点散在两个字段里时两边的字段互补（计划侧给 ``plan_item_id``，
    结论侧给状态与结论），**后来的字段只补空，不覆盖**已有的值。

    :param report: 报告 JSON。
    :return: 条目列表（每条是一个 dict）。
    """
    merged: Dict[str, Dict[str, Any]] = {}
    order: List[str] = []
    for field in _VP_ENTRY_FIELDS:
        container = report.get(field)
        if not isinstance(container, (list, tuple)):
            continue
        for entry in container:
            if not isinstance(entry, Mapping):
                continue
            vp_id = _text(entry.get("id")) or _text(entry.get("vp_id"))
            key = vp_id or f"#{len(order)}"
            known = merged.get(key)
            if known is None:
                merged[key] = dict(entry)
                order.append(key)
                continue
            for name, value in entry.items():
                if not known.get(name):
                    known[name] = value
    return [merged[key] for key in order]


def _reused_from_round(entry: Mapping[str, Any]) -> Optional[int]:
    """一条结论是从**第几轮**复用来的。

    ``None`` = 本轮真跑。缺这个字段就是本轮真跑 —— 复用是例外，而例外
    必须说得出凭什么；答不上来就当没有例外。

    :param entry: 报告里的一条验证点结论。
    :return: 来源轮次（``None`` = 本轮真跑）。
    """
    raw = entry.get(REUSED_FROM_ROUND_FIELD)
    if raw is None or isinstance(raw, bool):
        return None
    try:
        round_no = int(raw)
    except (TypeError, ValueError):
        return None
    return round_no if round_no > 0 else None


def _covers_missing_reasons(report: Mapping[str, Any]) -> Dict[str, str]:
    """报告里「缺范围」的原因表（``vp_id`` → 原因）。

    值来自执行器的 ``covers_missing_reasons()``（经供数链路写进报告 JSON）。
    形状认不出来（不是映射）→ 空表（当"没有原因"），报告因此照旧渲染 ——
    畸形持久化输入不许把报告渲染带崩。
    """
    raw = report.get(COVERS_MISSING_REASONS_FIELD)
    if not isinstance(raw, Mapping):
        return {}
    reasons: Dict[str, str] = {}
    for vp_id, reason in raw.items():
        text = _text(reason)
        if not text:
            continue
        reasons[_text(vp_id)] = text
    return reasons


def _covers_missing_rows(reasons: Mapping[str, str]) -> List[List[str]]:
    """「缺范围」小节的数据行（已转义、按 VP id 排序）。

    这一节把**被拒的验证点**与**为什么被拒**摆在一起：被拒的验证点可能
    根本不在「验证点结果」表里（它这一轮压根没跑），只在表里加一列读不
    到它。
    """
    prepared = sorted(
        (vp_id, reason) for vp_id, reason in reasons.items() if reason
    )
    return [
        [_escape(vp_id or _MISSING_CELL), _escape(reason)]
        for vp_id, reason in prepared
    ]


def _vp_rows(
    report: Mapping[str, Any],
    plan_items: Mapping[str, Any],
    covers_reasons: Optional[Mapping[str, str]] = None,
) -> List[List[str]]:
    """验证点表的数据行（已转义、按 VP id 排序）。

    这里只放**本轮真跑**的结论 —— 复用来的那些单列一节（见
    :func:`_reuse_rows`）。两者混在一张表里，读者就分不清「这一轮跑过」
    与「上一轮跑过、这轮没动它所以复用了」。

    排序键包含这一行渲染出来的全部内容，所以两个入参顺序不同的报告渲染
    出来的表格逐行相同。

    :param report: 报告 JSON。
    :param plan_items: 计划书条目表（由 :func:`render` 保证是 mapping）。
    :param covers_reasons: 缺范围的原因表（``vp_id`` → 原因）。给了就多
        一列「原因」；没给（或为空）→ 表格逐字节不变。
    :return: 数据行列表。
    """
    reasons = covers_reasons or {}
    prepared: List[Tuple[str, str, str, str, str]] = []
    for point in _vp_entries(report):
        if _reused_from_round(point) is not None:
            continue
        vp_id = _text(point.get("id")) or _text(point.get("vp_id"))
        plan_item_id = _text(point.get("plan_item_id")) or vp_id
        prepared.append(
            (
                vp_id,
                plan_item_id,
                _status_label(point.get("status")),
                _first_text(point, _VP_DETAIL_KEYS),
                _plan_item_cell(plan_items, plan_item_id),
            )
        )

    prepared.sort(key=lambda row: (row[0], row[1], row[2], row[3]))
    rows = [
        [
            _escape(row[0] or _MISSING_CELL),
            _escape(row[4] or row[1] or _MISSING_CELL),
            _escape(row[2]),
            _escape(row[3] or _MISSING_CELL),
        ]
        for row in prepared
    ]
    if not reasons:
        return rows
    for index, row in enumerate(prepared):
        rows[index].append(_escape(reasons.get(row[0], "")))
    return rows


def _reuse_rows(report: Mapping[str, Any]) -> List[List[str]]:
    """「复用」小节的数据行（已转义、按 VP id 排序）。

    复用来的结论写清它**来自第几轮** —— 「复用自第 1 轮」就是那条结论的
    凭据，读者不必去翻上一轮的日志才知道它是不是真的跑过。

    :param report: 报告 JSON。
    :return: 数据行列表（每行三格：VP / 状态 / 来源）。
    """
    prepared: List[Tuple[str, str, str]] = []
    for point in _vp_entries(report):
        source_round = _reused_from_round(point)
        if source_round is None:
            continue
        vp_id = _text(point.get("id")) or _text(point.get("vp_id"))
        prepared.append(
            (
                vp_id,
                _status_label(point.get("status")),
                f"复用自第 {source_round} 轮",
            )
        )

    prepared.sort(key=lambda row: (row[0], row[1], row[2]))
    return [
        [
            _escape(row[0] or _MISSING_CELL),
            _escape(row[1]),
            _escape(row[2]),
        ]
        for row in prepared
    ]


def _int_text(value: Any) -> Optional[str]:
    """一个计数显示成文本；不是计数就 ``None``（不显示，也不补 0）。

    补出来的 ``0`` 与真的 ``0`` 在报告里长得一模一样 —— 读者分不出来，
    而「分不出来」正是这份数据要解决的问题。

    :param value: 任意值。
    :return: 计数的文本；不是整数计数时 ``None``。
    """
    if isinstance(value, bool) or not isinstance(value, int):
        return None
    return str(value)


def _reuse_preflight_lines(report: Mapping[str, Any]) -> List[str]:
    """「复用预检」小节的正文行。

    这一节说的是**这一轮**的复用预检：复用了多少、复用率多少、没复用的
    主因是什么、复用率低不低。它只读报告里那个 ``reuse_preflight`` 块 ——
    JSON 是唯一数据源，Markdown 是它的派生视图，这一节的话不许比 JSON
    多说一个字。

    没有块就没有这一节：没有判定可报的时候，一节空话不如没有（这一份
    报告写于复用预检落地之前，它就该与之前**逐字节**相同）。

    :param report: 报告 JSON。
    :return: 正文行列表（没有块时是空列表）。
    """
    block = report.get(REUSE_PREFLIGHT_FIELD)
    if not isinstance(block, Mapping):
        return []

    counts = block.get("counts")
    counts = counts if isinstance(counts, Mapping) else {}
    rate = block.get("reused_rate")
    reasons = block.get("top_reasons")
    reasons = reasons if isinstance(reasons, (list, tuple)) else []

    lines: List[str] = []

    # 计数摘要：只写账本里有的那几项 —— 缺的那项不补 0。
    parts: List[str] = []
    for label, key in (
        ("共 {} 个 VP", "total"),
        ("复用 {} 条", "reused"),
        ("本轮派发 {} 条", "dispatched"),
        ("本轮已判 {} 条", "already_concluded"),
        ("本轮延后 {} 条", "deferred"),
    ):
        count = _int_text(counts.get(key))
        if count is None:
            continue
        parts.append(label.format(count))
    if parts:
        round_text = _text(block.get("round")) or _int_text(block.get("round"))
        title = (
            f"第 {round_text} 轮复用预检" if round_text else "本轮复用预检"
        )
        lines.append(_escape(f"{title}：" + " / ".join(parts) + "。"))

    # 复用率：算不出来就说算不出来 —— 一个编出来的 0% 会让读者以为
    # 「这一轮一条都没复用」。
    if isinstance(rate, (int, float)) and not isinstance(rate, bool):
        lines.append(f"复用率：{rate * 100:.1f}%")
    else:
        lines.append(
            "复用率：无法计算（本轮要处理的验证点为 0，"
            "或账本里没有 total / already_concluded）。"
        )

    if reasons:
        lines.append(f"复用判断理由（Top {len(reasons)}）：")
        for entry in reasons:
            if not isinstance(entry, Mapping):
                continue
            reason = _text(entry.get("reason"))
            if not reason:
                continue
            count = _int_text(entry.get("count")) or "?"
            lines.append(f"- {_escape(reason)} × {count}")

    if block.get("low_reuse") is True:
        threshold = f"{LOW_REUSE_THRESHOLD:.0%}"
        if isinstance(rate, (int, float)) and not isinstance(rate, bool):
            lines.append(
                f"⚠️ 复用率低于 {threshold}（本轮 {rate * 100:.1f}%）："
                "复用不足，token 成本偏高。"
            )
        else:
            lines.append(
                f"⚠️ 复用率低于 {threshold}：复用不足，token 成本偏高。"
            )
    return lines


def _review_rows(review_state: Mapping[str, Any]) -> List[List[str]]:
    """审核状态表的数据行（已转义、按条目键排序）。

    :param review_state: ``{条目 id: 审核状态}``，值可以是字符串或 dict
        （由 :func:`render` 保证是 mapping）。
    :return: 数据行列表。
    """
    rows: List[List[str]] = []
    for key in sorted(review_state.keys(), key=lambda item: str(item)):
        value = review_state[key]
        if isinstance(value, Mapping):
            state = _first_text(value, _REVIEW_STATE_KEYS)
            note = _first_text(value, _REVIEW_NOTE_KEYS)
        else:
            state = _text(value)
            note = ""
        rows.append(
            [
                _escape(str(key)),
                _escape(state or _MISSING_CELL),
                _escape(note or _MISSING_CELL),
            ]
        )
    return rows


def _repair_rows(
    repair_rows: Sequence[Mapping[str, Any]],
) -> List[List[str]]:
    """修复任务表的数据行（已转义、按任务 id 排序）。

    :param repair_rows: 修复行列表（由 :func:`render` 保证是序列）。
    :return: 数据行列表。
    """
    prepared: List[Tuple[str, str, str, str]] = []
    for row in repair_rows:
        if not isinstance(row, Mapping):
            continue
        task_id = _first_text(row, _REPAIR_ID_KEYS)
        prepared.append(
            (
                task_id,
                _first_text(row, _REPAIR_VP_KEYS),
                _status_label(row.get("status"), missing=_MISSING_CELL),
                _first_text(row, _REPAIR_DETAIL_KEYS),
            )
        )

    prepared.sort(key=lambda row: (row[0], row[1], row[2], row[3]))
    return [[_escape(value or _MISSING_CELL) for value in row] for row in prepared]

def cost_deferred_entries(report: Mapping[str, Any]) -> List[Mapping[str, Any]]:
    """报告里状态为 ``DEFERRED`` 的验证点条目（按字段优先级，未去重）。

    :param report: 报告 JSON。
    :return: 条目列表（每条是一个 mapping）。
    """
    entries: List[Mapping[str, Any]] = []
    for field in _COST_DEFERRED_FIELDS:
        container = report.get(field)
        if not isinstance(container, (list, tuple)):
            continue
        for entry in container:
            if not isinstance(entry, Mapping):
                continue
            if _text(entry.get("status")).upper() != _COST_DEFERRED_STATUS:
                continue
            entries.append(entry)
    return entries


#: 旧名（私有）保留为别名 —— 按旧名调用的地方不至于断。
_cost_deferred_entries = cost_deferred_entries


def _entry_plan_mode(entry: Mapping[str, Any]) -> str:
    """一条结论声明的计划模式（小写；取不到就是空串）。

    标记有两处：条目顶层的 ``plan_mode`` 与证据里的 ``evidence.plan_mode``。
    执行器把模式写进证据（成本门据此记下裁决），计划侧也可能直接把它写在
    条目上 —— 两处都认。

    :param entry: 报告里的一条验证点结论。
    :return: 模式文本（小写；可能为空串）。
    """
    raw = _text(entry.get("plan_mode"))
    if not raw:
        evidence = entry.get("evidence")
        if isinstance(evidence, Mapping):
            raw = _text(evidence.get("plan_mode"))
    return raw.lower()


def is_test_mode_cost_skip(entry: Mapping[str, Any]) -> bool:
    """这条结论是不是「test 模式下被成本门挡下」。

    判据只有两条：状态是 ``DEFERRED``（这轮没跑，不是跑挂了），且计划
    模式标成 ``test``（本轮本来就不该花钱，跳过是预期行为）。别的来路的
    ``DEFERRED`` 不归这一节管 —— 它们留在普通「因成本跳过」小节里。

    :param entry: 报告里的一条验证点结论。
    :return: 是 test 模式的成本门跳过则 ``True``。
    """
    if not isinstance(entry, Mapping):
        return False
    if _text(entry.get("status")).upper() != _COST_DEFERRED_STATUS:
        return False
    return _entry_plan_mode(entry) == MODE_TEST


def _cost_value(entry: Mapping[str, Any]) -> str:
    """一条验证点声明的成本。

    先看条目自己的 ``cost`` 字段（计划侧声明的），再看裁决证据里的
    ``evidence.cost``（执行侧写回的）；两处都缺就留空（渲染成 ``—``）——
    不猜成本。

    :param entry: 报告里的一条验证点结论。
    :return: 成本文本（可能为空串）。
    """
    cost = _text(entry.get("cost"))
    if cost:
        return cost
    evidence = entry.get("evidence")
    if isinstance(evidence, Mapping):
        return _text(evidence.get("cost"))
    return ""


def _reason_text(entry: Mapping[str, Any]) -> str:
    """一条验证点结论的原因文本。

    ``reasons`` 是列表就按 ``"; "`` 连起来；是单个字符串就原样用；都没有
    就退回单值字段（``reason`` / ``detail`` / ...）。

    :param entry: 报告里的一条验证点结论。
    :return: 原因文本（可能为空串）。
    """
    reasons = entry.get("reasons")
    if isinstance(reasons, (list, tuple)):
        parts = [_text(item) for item in reasons]
        parts = [part for part in parts if part]
        if parts:
            return "; ".join(parts)
    elif isinstance(reasons, str):
        text = reasons.strip()
        if text:
            return text
    return _first_text(entry, _COST_REASON_KEYS)


def _deferred_groups(report: Mapping[str, Any]) -> List[Dict[str, Any]]:
    """``DEFERRED`` 条目按 VP id 合并后的分组（成本 / 原因互补）。

    同一条验证点可能同时出现在报告的几个字段里（计划侧给 ``cost``，执行
    侧给 ``reasons``）—— 按 VP id 合并，字段互补。

    合并**先于**分类：一条 VP 只要有一份记录写着「test 模式」，它就归
    test 模式那节 —— 同一条 VP 不该在两节里各出现一次。

    :param report: 报告 JSON。
    :return: 分组列表（每组含 ``vp_id`` / ``cost`` / ``reason`` /
        ``test_mode``，按 VP id 排序）。
    """
    merged: Dict[str, Dict[str, Any]] = {}
    for index, entry in enumerate(cost_deferred_entries(report)):
        vp_id = _text(entry.get("id")) or _text(entry.get("vp_id"))
        key = vp_id or f"#{index}"
        cost = _cost_value(entry)
        reason = _reason_text(entry)
        known = merged.get(key)
        if known is None:
            merged[key] = {
                "vp_id": vp_id,
                "cost": cost,
                "reason": reason,
                "test_mode": is_test_mode_cost_skip(entry),
            }
        else:
            known["cost"] = known["cost"] or cost
            known["reason"] = known["reason"] or reason
            known["test_mode"] = known["test_mode"] or is_test_mode_cost_skip(entry)
    return sorted(
        merged.values(),
        key=lambda group: (group["vp_id"], group["cost"], group["reason"]),
    )


def _deferred_rows(groups: Sequence[Mapping[str, Any]]) -> List[List[str]]:
    """把分组变成表格行（VP / 成本 / 原因，已转义）。

    :param groups: :func:`_deferred_groups` 的分组。
    :return: 数据行列表（每行三格）。
    """
    return [
        [
            _escape(group["vp_id"] or _MISSING_CELL),
            _escape(group["cost"] or _MISSING_CELL),
            _escape(group["reason"] or _MISSING_CELL),
        ]
        for group in groups
    ]


def _cost_deferred_rows(report: Mapping[str, Any]) -> List[List[str]]:
    """「因成本跳过（DEFERRED）」小节的数据行（已转义、按 VP id 排序）。

    ``DEFERRED`` 的意思是「这轮没跑」—— 它**不是**失败。成本闸把「执行
    这个验证点会烧 provider 配额」的验证点挡下，操作者必须一眼看出「没
    花钱」与「跑挂了」的区别，所以这些条目单独成节，不混进失败清单。

    **test 模式的成本门跳过不在这里** —— 它们单列一节（见
    :func:`_test_mode_cost_skip_rows`），因为「本轮不该花钱所以跳过」与
    「别的来路挡下的」在报告里该被分开看。

    :param report: 报告 JSON。
    :return: 数据行列表（每行三格：VP / 成本 / 原因）。
    """
    return _deferred_rows(
        [group for group in _deferred_groups(report) if not group["test_mode"]]
    )


def _test_mode_cost_skip_rows(report: Mapping[str, Any]) -> List[List[str]]:
    """「test 模式下因成本门跳过」小节的数据行（已转义、按 VP id 排序）。

    :param report: 报告 JSON。
    :return: 数据行列表（每行三格：VP / 成本 / 原因）。
    """
    return _deferred_rows(
        [group for group in _deferred_groups(report) if group["test_mode"]]
    )


def _table(header: Sequence[str], rows: Sequence[Sequence[str]]) -> str:
    """拼一张 Markdown 表格。

    :param header: 表头单元格（已转义）。
    :param rows: 数据行（已转义）。
    :return: 表格文本。
    """
    lines = [
        "| " + " | ".join(header) + " |",
        "| " + " | ".join("---" for _ in header) + " |",
    ]
    for row in rows:
        lines.append("| " + " | ".join(row) + " |")
    return "\n".join(lines)


def _final_verdict(report: Mapping[str, Any]) -> str:
    """报告的最终结论。

    按 :data:`_VERDICT_KEYS` 的优先级找；找不到就说「未提供」—— 不猜。

    :param report: 报告 JSON。
    :return: 结论文本。
    """
    for key in _VERDICT_KEYS:
        text = _first_text(report.get(key), _VERDICT_TEXT_KEYS)
        if text:
            return text
    return "未提供"


# ---------------------------------------------------------------------------
# 回溯链检查
# ---------------------------------------------------------------------------


def _entry_id(entry: Any) -> str:
    """取一个条目的 id：dict 看 ``id`` / ``vp_id``，对象看同名属性。

    :param entry: 条目（dict、dataclass、任意带 ``id`` 的对象）。
    :return: 条目 id（可能为空串）。
    """
    if isinstance(entry, Mapping):
        return _text(entry.get("id")) or _text(entry.get("vp_id"))
    for name in ("id", "vp_id"):
        text = _text(getattr(entry, name, ""))
        if text:
            return text
    return ""


def _plan_index(plan_json: Any) -> Dict[str, Any]:
    """机器计划里「验证点 id → 条目」的索引。

    认三种形状：``{"verification_points": [...]}`` / ``{"vps": [...]}`` /
    列表本身；以及 ``{id: 条目}`` 的映射（键本身就是 id）。

    :param plan_json: 机器计划的内容（``None`` 表示「没有计划」）。
    :return: id → 条目的索引（没有计划时是空表）。
    """
    index: Dict[str, Any] = {}
    if isinstance(plan_json, Mapping):
        points: Optional[List[Any]] = None
        for key in _PLAN_POINT_KEYS:
            if key in plan_json:
                value = plan_json.get(key)
                points = list(value) if isinstance(value, (list, tuple)) else []
                break
        if points is not None:
            for point in points:
                vp_id = _entry_id(point)
                if vp_id:
                    index[vp_id] = point
            return index
        # ``{id: 条目}`` 的形状：键本身就是 id。
        for key, value in plan_json.items():
            if isinstance(key, str) and key:
                index[key] = value
        return index
    if isinstance(plan_json, (list, tuple)):
        for point in plan_json:
            vp_id = _entry_id(point)
            if vp_id:
                index[vp_id] = point
    return index


def _doc_ids(parsed: Any) -> Set[str]:
    """计划书条目的 id 集合。

    认三种形状：解析产物（``items`` 属性 / ``items`` 键）、条目列表、
    ``{id: 条目}`` 映射。

    :param parsed: 计划书的解析产物（``None`` 表示「没有计划书」）。
    :return: 条目 id 集合。
    """
    ids: Set[str] = set()
    if parsed is None:
        return ids
    if isinstance(parsed, Mapping):
        if "items" in parsed:
            value = parsed.get("items")
            entries = list(value) if isinstance(value, (list, tuple)) else []
            for entry in entries:
                vp_id = _entry_id(entry)
                if vp_id:
                    ids.add(vp_id)
            return ids
        # ``{id: 条目}`` 的形状：键本身就是 id。
        ids.update(key for key in parsed.keys() if isinstance(key, str) and key)
        return ids
    entries = getattr(parsed, "items", None)
    if isinstance(entries, (list, tuple)):
        for entry in entries:
            vp_id = _entry_id(entry)
            if vp_id:
                ids.add(vp_id)
        return ids
    if isinstance(parsed, (list, tuple)):
        for entry in parsed:
            vp_id = _entry_id(entry)
            if vp_id:
                ids.add(vp_id)
    return ids


def _skipped_ids(report: Mapping[str, Any]) -> Set[str]:
    """报告里 ``skipped_items[]`` 列出的验证点 id。

    认两种形状：id 字符串列表 / ``{id: 依据}`` 映射。

    :param report: 报告 JSON。
    :return: 被跳过的验证点 id 集合。
    """
    value = report.get(SKIPPED_ITEMS_FIELD)
    ids: Set[str] = set()
    if isinstance(value, (list, tuple)):
        for item in value:
            if isinstance(item, str):
                text = item.strip()
                if text:
                    ids.add(text)
                continue
            vp_id = _entry_id(item)
            if vp_id:
                ids.add(vp_id)
    elif isinstance(value, Mapping):
        ids.update(key for key in value.keys() if isinstance(key, str) and key)
    return ids


def _is_delta_vp(point: Mapping[str, Any], plan_entry: Any) -> bool:
    """这条验证点是不是**增量新增**的（delta）。

    判据是「有人在报告或机器计划里承认它是增量来的」：报告里写了
    ``origin="delta"`` / ``added_reason``，或者机器计划里那条带着
    ``added_reason``（增量模块给新增 VP 留的审计字段）。

    :param point: 报告里的验证点。
    :param plan_entry: 机器计划里对应的条目（可能没有）。
    :return: 是不是 delta VP。
    """
    if _text(point.get("origin")).lower() == DELTA_ORIGIN:
        return True
    if _text(point.get(DELTA_REASON_FIELD)):
        return True
    if isinstance(plan_entry, Mapping):
        if _text(plan_entry.get(DELTA_REASON_FIELD)):
            return True
        if _text(plan_entry.get("origin")).lower() == DELTA_ORIGIN:
            return True
    return False


def traceability_issues(
    report_json: Mapping[str, Any],
    plan_json: Optional[Mapping[str, Any]] = None,
    parsed: Any = None,
) -> List[str]:
    """检查报告的回溯链，返回**问题清单**（没有问题就是空列表）。

    链是这样一条：

        报告 VP → 机器计划（``verification_plan.json``）→ 计划书条目

    查三类问题：

    1. **断链** —— 报告里的 VP 在机器计划里找不到（``… not in
       verification_plan.json``），或在计划书里找不到（``… not in plan
       document``）。
    2. **delta VP 伪装成已审核条目** —— 增量新增的验证点必须自报家门：
       ``origin="delta"`` 与 ``added_reason`` 缺一不可。
    3. **跳过没有登记** —— 报告里状态是「跳过」的验证点必须出现在
       ``skipped_items[]`` 里。

    delta VP **不查前两类断链**：它本来就不在已审核的计划书里（增量条目只
    活在内存中），强求它出现在计划书里等于要求它伪装成已审核条目。它必须
    自报家门，靠的是那两个字段。

    :param report_json: ``verification_report.json`` 的内容。
    :param plan_json: 机器计划 ``verification_plan.json`` 的内容（``None``
        表示「没有计划」，不查断链）。
    :param parsed: 计划书的解析产物（``None`` 表示「没有计划书」，不查
        计划书那一环）。
    :return: 问题清单（每条一句话，按 VP id 排序，同一条 VP 的问题按固定
        顺序排列）。

    **不抛异常**：报告还要给人看，缺一条回溯不该让整份报告渲染不出来。
    """
    report = report_json if isinstance(report_json, Mapping) else {}
    points = report.get("verification_points")
    if not isinstance(points, (list, tuple)):
        points = []

    plan_index = _plan_index(plan_json) if plan_json is not None else {}
    doc_ids = _doc_ids(parsed) if parsed is not None else set()
    skipped = _skipped_ids(report)

    prepared: List[Tuple[Tuple[str, ...], str, str, Mapping[str, Any]]] = []
    for point in points:
        if not isinstance(point, Mapping):
            continue
        vp_id = _text(point.get("id")) or _text(point.get("vp_id"))
        plan_item_id = _text(point.get("plan_item_id"))
        sort_key = (
            vp_id,
            plan_item_id,
            _text(point.get("status")).lower(),
            _text(point.get("origin")).lower(),
            _text(point.get(DELTA_REASON_FIELD)),
        )
        prepared.append((sort_key, vp_id, plan_item_id, point))
    prepared.sort(key=lambda row: row[0])

    issues: List[str] = []
    for _sort_key, vp_id, plan_item_id, point in prepared:
        if not vp_id:
            issues.append("verification point missing id")
            continue

        plan_entry = plan_index.get(vp_id)
        delta = _is_delta_vp(point, plan_entry)

        if delta:
            # 增量新增的 VP：不在已审核的计划书里是正常的，但它必须说清自己
            # 是增量来的 —— 否则它以「已审核条目」的样子出现在报告里。
            if _text(point.get("origin")).lower() != DELTA_ORIGIN:
                issues.append(f"{vp_id} delta VP missing origin=delta")
            if not _text(point.get(DELTA_REASON_FIELD)):
                issues.append(f"{vp_id} delta VP missing added_reason")
        else:
            # 第一环：报告 VP → 机器计划 VP。
            if plan_json is not None:
                traced = vp_id in plan_index or (
                    bool(plan_item_id) and plan_item_id in plan_index
                )
                if not traced:
                    issues.append(f"{vp_id} not in verification_plan.json")
            # 第二环：机器计划 VP → 计划书条目。
            if parsed is not None:
                traced = vp_id in doc_ids or (
                    bool(plan_item_id) and plan_item_id in doc_ids
                )
                if not traced:
                    issues.append(f"{vp_id} not in plan document")

        # 跳过的验证点必须在 ``skipped_items[]`` 里登记。
        status = _text(point.get("status")).lower()
        if status in _SKIP_STATUSES and vp_id not in skipped:
            issues.append(f"{vp_id} skipped but not listed in skipped_items")

    return issues


def render(
    report_json: Mapping[str, Any],
    plan_items: Optional[Mapping[str, Any]] = None,
    review_state: Optional[Mapping[str, Any]] = None,
    repair_rows: Optional[Sequence[Mapping[str, Any]]] = None,
    plan_json: Optional[Mapping[str, Any]] = None,
    parsed: Any = None,
) -> str:
    """把验证报告渲染成 Markdown。

    :param report_json: ``verification_report.json`` 的内容（含
        ``final_verdict`` 与 ``verification_points``）。
    :param plan_items: ``{计划书条目 id: 标题或条目 dict}``。
    :param review_state: ``{条目 id: 审核状态}``（值可以是字符串或 dict）。
    :param repair_rows: 修复行（每行一个 dict）。
    :param plan_json: 机器计划 ``verification_plan.json`` 的内容。给了它
        （或给了 ``parsed``）才会做回溯检查。
    :param parsed: 计划书的解析产物（:func:`traceability_issues` 认得
        ``items`` 属性 / ``items`` 键 / ``{id: 条目}`` 映射三种形状）。
    :return: Markdown 文本（以单个换行结尾）。

    输出结构固定，「最终结论」与「验证点结果」两节恒在；「审核状态」与
    「修复任务」两节**没有内容时整节省略** —— 空表不携带信息。

    「验证点结果」一节只放**本轮真跑**的结论；复用来的那些单列在「复用」
    一节里，写清来自第几轮。两者混在一张表里，读者就分不清「这一轮跑过」
    与「上一轮跑过、这一轮没动它所以复用了」—— 一份 27 条全绿的报告可能
    只有 7 个验证点真的跑过。


    「因成本跳过（DEFERRED）」一节只在**确实有被成本闸挡下的验证点**时
    出现：没被挡下就不该占一节。它单列的原因是 ``DEFERRED`` 是「这轮
    没跑」而不是「跑挂了」—— 两者混在一起，操作者会把「没花钱」读成
    「失败」。

    「test 模式下因成本门跳过」一节只放**test 模式**被成本闸挡下的那些
    验证点，并写清有几条：这一类是本轮**预期**省下来的钱，与其它来路的
    ``DEFERRED`` 不是一回事，混在一节里读者得逐条翻 ``evidence`` 才分得
    出来。没有这类验证点时整节省略 —— 旧报告逐字节不变。

    「回溯问题」一节只在**给了机器计划 / 计划书且确实查出问题**时出现：
    没给就不查（无从查起），查了没问题就不渲染（空节不携带信息）。

    「范围缺失（covers_missing）」一节只放**被拒的验证点**与**为什么被拒**
    （2026-12-21，缺陷 3）：拒绝原因此前只落在执行日志，报告看上去一切正
    常，那条"没有可用范围"的计划缺陷就查不到。有这类原因时，「验证点结
    果」表多一列「原因」；没有 → 表格与整份报告逐字节不变。

    「复用预检」一节只放**这一轮的复用预检摘要**（复用了多少、复用率多少、
    没复用的主因、复用率低不低）：报告此前自己一个字都不说复用率，复用没
    生效只能靠翻账本或轮次日志才发现（2027-01-02，token-opt-2 第 4 步）。
    报告里没有那个 ``reuse_preflight`` 块时整节省略 —— 没有判定可报的时候，
    一节空话不如没有。
    """
    report = report_json if isinstance(report_json, Mapping) else {}
    items = plan_items if isinstance(plan_items, Mapping) else {}
    reviews = review_state if isinstance(review_state, Mapping) else {}
    repairs = repair_rows if isinstance(repair_rows, (list, tuple)) else []
    covers_reasons = _covers_missing_reasons(report)

    sections = [
        "# 验证报告",
        "## 最终结论\n" + _escape(_final_verdict(report)),
        "## 验证点结果\n" + _table(
            _VP_HEADER if covers_reasons else _VP_HEADER_WITHOUT_REASON,
            _vp_rows(report, items, covers_reasons),
        ),
    ]

    # 2026-12-21（缺陷 3）：被拒的验证点与它的原因单列一节。
    #
    # 原因此前只落在执行日志里 —— 报告看上去一切正常，"这条验证点没有可用
    # 范围"这个计划缺陷在报告里查不到。没有这类原因时整节省略（旧报告
    # 逐字节不变）。
    covers_rows = _covers_missing_rows(covers_reasons)
    if covers_rows:
        sections.append(
            "## "
            + COVERS_MISSING_SECTION_TITLE
            + "\n"
            + _table(_COVERS_MISSING_HEADER, covers_rows)
        )

    reuse_rows = _reuse_rows(report)
    if reuse_rows:
        sections.append(
            "## " + REUSE_SECTION_TITLE + "\n" + _table(_REUSE_HEADER, reuse_rows)
        )

    # 2027-01-02（token-opt-2 第 4 步）：这一轮的**复用预检**摘要。
    #
    # 「复用」小节说的是**哪几条**复用来的，「复用预检」说的是这一轮**整体**
    # 复用了多少、复用率多少、没复用的主因是什么 —— 报告要能自检复用率，
    # 就得有一节把它自己算出来的那几个数写出来。复用率低于一半时明说：
    # 读者不必去翻账本才知道这一轮的 token 花在哪儿了。
    reuse_preflight_lines = _reuse_preflight_lines(report)
    if reuse_preflight_lines:
        sections.append(
            "## "
            + REUSE_PREFLIGHT_SECTION_TITLE
            + "\n"
            + "\n".join(reuse_preflight_lines)
        )

    deferred_rows = _cost_deferred_rows(report)
    if deferred_rows:
        sections.append(
            "## "
            + COST_DEFERRED_SECTION_TITLE
            + "\n"
            + _table(_COST_DEFERRED_HEADER, deferred_rows)
        )

    test_mode_rows = _test_mode_cost_skip_rows(report)
    if test_mode_rows:
        sections.append(
            "## "
            + COST_GATE_TEST_MODE_SECTION_TITLE
            + "（共 "
            + str(len(test_mode_rows))
            + " 条）\n"
            + _table(_COST_DEFERRED_HEADER, test_mode_rows)
        )

    review_rows = _review_rows(reviews)
    if review_rows:
        sections.append("## 审核状态\n" + _table(_REVIEW_HEADER, review_rows))

    repair_table = _repair_rows(repairs)
    if repair_table:
        sections.append("## 修复任务\n" + _table(_REPAIR_HEADER, repair_table))
    if plan_json is not None or parsed is not None:
        issues = traceability_issues(report, plan_json, parsed)
        if issues:
            sections.append(
                "## 回溯问题\n"
                + "\n".join("- " + _escape(issue) for issue in issues)
            )

    return "\n\n".join(sections) + "\n"
