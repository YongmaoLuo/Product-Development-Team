"""复用预检的判定结果 → 报告里的 ``reuse_preflight`` 块。

背景（2027-01-02，token-opt-2 第 4 步）
--------------------------------------
复用预检（:meth:`verification_executor.VerificationExecutor._run_reuse_preflight`）
在每轮开工时判一次：这一轮**复用**上一轮的哪些结论、哪些**重跑**、以及为什么。
判完的结果落在两个地方 —— 账本 ``plan_verification.progress_state["reuse"]``
与轮次日志 —— 但**报告自己不说**：一份报告看不出这一轮复用率是 90% 还是 0%，
于是「复用没生效」只能靠翻日志才能发现。

这个模块只做一件事：把**已经判好的**结果整理成报告能带的那一块
（``reuse_preflight``）。它**不判**复用，也不改任何派发逻辑 —— 判定在
执行器那边，账本是那里写的，这里只是把它抄进报告。

三条口径，写在这里是因为它们是这份数据的**契约**：

* **不补数** —— ``counts`` 原样照抄账本里的那份，缺哪项就是缺哪项。
  一个编出来的 ``0`` 和一个真的 ``0`` 在报告里长得一模一样，读者分不出来，
  而「分不出来」正是这份数据要解决的问题。
* **不复算** —— ``reused_rate`` 与 ``low_reuse`` 由账本里的 ``counts``
  算出来，算不出来就写 ``null``（分母为 0 / 计数不全），不拿别的数凑。
* **不跨轮** —— 一条判断只对它自己那一轮成立。上一轮的判断留在账本里，
  把它当这一轮的报出去，报告就说了一件假话（读侧早有同一道闸：
  ``routes.verification._reuse_for_current_round``）。

这个模块是**叶子**：只依赖标准库，谁都能 import 它而不牵出别的东西。
"""

from __future__ import annotations

from typing import Any, Dict, List, Mapping, Optional

#: 报告里那个块的字段名（``verification_report.json`` 的顶层键）。
REUSE_PREFLIGHT_FIELD = "reuse_preflight"

#: 复用率低于这个值就算「低复用」。
#:
#: 一半是**一半的验证点没复用** —— 另一半的 token 花在了重跑上。
LOW_REUSE_THRESHOLD = 0.5

#: ``top_reasons`` 最多列几条。
#:
#: 五条够看出「为什么没复用」的主因，再多就成清单了 —— 清单是给人看完
#: 就忘的东西，报告要的是**一眼看得出**的那种理由。
TOP_REASONS_LIMIT = 5


def _count(value: Any) -> Optional[int]:
    """一个计数：整数就是它，其它一律「不知道」。

    ``bool`` 不是计数（``True`` 是 1 吗？不是 —— 它是一个被当成了整数的
    布尔），所以这里不收它。

    :param value: 任意值。
    :return: 整数计数；不是整数时 ``None``。
    """
    if isinstance(value, bool) or not isinstance(value, int):
        return None
    return value


def reuse_preflight_for_round(
    reuse: Any,
    round_no: Any,
) -> Optional[Dict[str, Any]]:
    """这一轮的复用判断 —— 但**只当它真是这一轮的**。

    ``plan_verification.progress_state.reuse`` 是**写一次就留着的**：
    这一轮还没判的时候，那一列里放的还是**上一轮**的判断。把它当这一轮的
    报出去，报告就会同时说两个轮次的话（读侧早有同一道闸，见
    ``routes.verification._reuse_for_current_round``）。

    所以判断必须能**归到某一轮**：``reuse["round"]`` 与这一轮的轮次号
    不是同一个数，就不是这一轮的判断。

    :param reuse: 账本里 ``progress_state`` 的 ``reuse`` 那块（任何形状）。
    :param round_no: 这一轮的轮次号。
    :return: 这一轮的判断（``reuse`` 本身）；不是这一轮时 ``None``。
    """
    if not isinstance(reuse, Mapping):
        return None
    reuse_round = reuse.get("round")
    if isinstance(reuse_round, bool):
        # 布尔不是轮次号 —— 不猜它是哪一轮的。
        return None
    if isinstance(reuse_round, str):
        reuse_round = reuse_round.strip()
        reuse_round = int(reuse_round) if reuse_round.isdigit() else None
    if not isinstance(reuse_round, int):
        # 判断里没有轮次 → 归不到任何一轮 → 不算数。
        return None
    if isinstance(round_no, bool) or not isinstance(round_no, int):
        return None
    if reuse_round != round_no:
        return None
    return dict(reuse)


def _top_reasons(decisions: Any) -> List[Dict[str, Any]]:
    """没复用的那些理由，按条数排，取前几条。

    条数相同的按**第一次出现的先后**排 —— 排序必须是确定的：同一份账本
    每次渲染出来的报告得一模一样，否则「报告变了」这件事就分不清是
    判定变了还是渲染抖了。

    没有理由的条目不算：一条没有理由的决定说不出「为什么」，把它算成
    一个空理由只会占掉前五名的位置。

    :param decisions: 账本里的 ``decisions``（任何形状）。
    :return: ``[{"reason": ..., "count": N}]``，最多 ``TOP_REASONS_LIMIT`` 条。
    """
    if not isinstance(decisions, (list, tuple)):
        return []
    counts: Dict[str, int] = {}
    for decision in decisions:
        if not isinstance(decision, Mapping):
            continue
        reason = decision.get("reason")
        if not isinstance(reason, str):
            continue
        text = reason.strip()
        if not text:
            continue
        counts[text] = counts.get(text, 0) + 1
    ordered = sorted(counts.items(), key=lambda item: -item[1])
    return [
        {"reason": reason, "count": count}
        for reason, count in ordered[:TOP_REASONS_LIMIT]
    ]


def build_reuse_preflight_block(payload: Any) -> Optional[Dict[str, Any]]:
    """账本里那份判断 → 报告里的 ``reuse_preflight`` 块。

    块里的五个字段：

    * ``round`` —— 判断自己说的轮次（判断里没有就不写这个键）；
    * ``counts`` —— 账本里的那份计数，**原样**（缺项不补）；
    * ``reused_rate`` —— ``reused / (total - already_concluded)``，三位小数；
      分母为 0（或计数不全）时是 ``None``（JSON 里就是 ``null``）；
    * ``top_reasons`` —— 没复用的理由，按条数排的前五条；
    * ``low_reuse`` —— 复用率低于一半且分母大于 0。

    :param payload: 账本里 ``progress_state["reuse"]`` 的那份判断。
    :return: 那个块；判断不是一份判断时 ``None``。
    """
    if not isinstance(payload, Mapping):
        return None

    raw_counts = payload.get("counts")
    counts: Dict[str, Any] = (
        dict(raw_counts) if isinstance(raw_counts, Mapping) else {}
    )
    decisions = payload.get("decisions")
    decision_list = (
        list(decisions) if isinstance(decisions, (list, tuple)) else []
    )

    total = _count(counts.get("total"))
    already_concluded = _count(counts.get("already_concluded"))
    reused = _count(counts.get("reused"))

    # 分母 = 这一轮**要处理**的条数：已经有结论的那些不算（它们这一轮
    # 根本没跑，复不复用都与它们无关）。计数不全时**分母不知道** ——
    # 拿 0 凑出来的分母会算出一个看着像真的复用率。
    denominator: Optional[int] = None
    if total is not None and already_concluded is not None:
        denominator = total - already_concluded

    reused_rate: Optional[float] = None
    if denominator is not None and denominator > 0 and reused is not None:
        reused_rate = round(reused / denominator, 3)

    block: Dict[str, Any] = {}
    round_no = payload.get("round")
    if round_no is not None:
        block["round"] = round_no
    block["counts"] = counts
    block["reused_rate"] = reused_rate
    block["top_reasons"] = _top_reasons(decision_list)
    block["low_reuse"] = bool(
        reused_rate is not None and reused_rate < LOW_REUSE_THRESHOLD
    )
    return block
