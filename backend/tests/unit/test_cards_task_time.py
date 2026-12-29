"""卡片里的任务行带上**完成/失败时间**。

背景
----
2026-12-27 操作者确认了上一项改动（PR #351：失败的验证点显示 ``round N · HH:MM 判``）
之后说：「挺好的，以后在卡片里面显示，不管是失败任务还是成功任务，都在后面加一下具体的
时间吧，这样也可以辅助用户去判断效率的问题」。

本文件钉住这件事：

  a. 卡片的任务行 —— 最近完成活动 / 失败任务详情 / 跳过的任务 —— 都带上**本地时间**
     （``MM-DD HH:MM``），**完成的与失败的都带**；
  b. 「最近完成的 VP」那一行带上与失败 VP 行**同款**的后缀（``round N · HH:MM 判``）；
  c. **旧数据没有 ``end_ts`` 时那一行一个字都不变** —— 不许为一个没有时间戳的旧任务
     编一个时间；
  d. 解析不了的戳**不炸**：退回原文，而不是显示一个错的时间；
  e. items / rows 带上 ``end_ts`` 字段 —— 调度页面那块明细面板用的是同一份字段；
  f. **活路径**：从生产入口（``build_card`` / ``build_progress_sections``）进去，
     时间就在行上 —— 否则会「绿着但什么也没发生」。

期望值**现算**（``datetime.fromisoformat(...).astimezone().strftime(...)``），不写死
时区：写死的期望值只在一个时区上是对的，而这张卡片是给**操作者自己**看的。
"""

from __future__ import annotations

import sys
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional

# ``backend/`` 在 ``sys.path`` 上，``notifications.cards`` 才 import 得到
# （与同目录其它用例同一套路）。
_BACKEND_DIR = Path(__file__).resolve().parent.parent.parent
if str(_BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(_BACKEND_DIR))

from notifications import cards  # noqa: E402
from notifications.cards import (  # noqa: E402
    _failed_task_rows,
    _failed_tasks_section,
    _recent_completed_tasks_block,
    _skipped_tasks_block,
    build_card,
    build_progress_sections,
)


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


#: 一个 UTC 的 ISO-8601 戳 —— 写侧 ``framework.clock.utcnow_iso`` 的形状。
STAMP = "2026-12-26T18:55:00Z"


def _local(stamp: str) -> str:
    """一个 UTC 戳 → 本地时区的 ``MM-DD HH:MM``（现算，不写死时区）。

    **没有时区的戳按 UTC 读** —— 写侧永远带偏移，这个分支只为旧数据，
    与 ``cards._task_clock`` 的读法一致（否则卡片与断言会差一个时区）。
    """
    parsed = datetime.fromisoformat(stamp.replace("Z", "+00:00"))
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone().strftime("%m-%d %H:%M")


def _content(elements: Any) -> str:
    """一个卡片 section 渲染出来的文字，拼成一段。

    2026-12-28：明细区块现在折进了 ``collapsible_panel`` —— 折起来不等于
    不在了，所以文字要从面板里一起读出来（``element_text_runs`` 连面板
    一起走，行内的换行与缩进原样保留）。
    """
    return "\n".join(cards.element_text_runs(elements))


def _plan_status(verification_status: str = "failed") -> Any:
    """一份最小的计划快照 —— 卡片的输入。"""
    from plan_status import PlanStatus

    return PlanStatus(
        plan_id="p1",
        phase="verification_failed",
        verification_status=verification_status,
        verification_round=2,
        verification_max_rounds=4,
        execution_in_flight=False,
        verification_in_flight=False,
        tasks={},
    )


def _tasks() -> List[Dict[str, Any]]:
    """一份任务表：完成的、失败的、跳过的，各带一个结束时间。"""
    return [
        {
            "id": "1-1", "title": "跑测试", "status": "completed",
            "end_ts": STAMP,
        },
        {
            "id": "1-2", "title": "发布", "status": "failed",
            "end_ts": "2026-12-26T19:55:00Z", "failure_reason": "断言失败",
            "attempts": 3,
        },
        {
            "id": "1-3", "title": "收尾", "status": "skipped",
            "end_ts": "2026-12-26T20:55:00Z",
        },
    ]


def _summary() -> Dict[str, Any]:
    """卡片自己那份任务计数。"""
    return {
        "state": {"current_phase": "verification_failed"},
        "tasks": {"total": 3, "completed": 1, "failed": 1, "skipped": 1},
    }


def _execution() -> Dict[str, Any]:
    """执行进度 —— 卡片与调度面板共用的那份任务表。"""
    return {"tasks": _tasks()}


def _payload() -> Dict[str, Any]:
    """调度页面那份计划状态（``build_progress_sections`` 的输入）。"""
    return {
        "plan_id": "p1",
        "current_phase": "verification_failed",
        "summary": _summary(),
        "execution": _execution(),
        "verification": {
            "verification_status": "failed",
            "verification_round": 2,
            "max_rounds": 4,
            "stop_reason": "same_failure_repeated_after_max_attempts",
            "failed_vps": ["VP-2"],
            "vps": [{"id": "VP-2", "title": "端口"}],
        },
    }


# ---------------------------------------------------------------------------
# The task rows carry the time
# ---------------------------------------------------------------------------


def test_recent_completed_rows_carry_the_local_time() -> None:
    """最近完成活动里的每一行都带上本地时间 —— 完成的与失败的都带。"""
    block = _recent_completed_tasks_block(_tasks())

    assert block is not None, "a plan with finished tasks has the block"
    text = _content(block["elements"])
    assert f"- ✅ `[1-1]` 跑测试 · {_local(STAMP)}" in text, text
    assert f"- ❌ `[1-2]` 发布 · {_local('2026-12-26T19:55:00Z')}" in text, text


def test_failed_task_rows_carry_the_local_time() -> None:
    """失败任务详情里的每一行都带上本地时间。"""
    elements = _failed_tasks_section(_execution())
    text = _content(elements)

    assert (
        f"• `[1-2]` 发布  (尝试 3/5) · {_local('2026-12-26T19:55:00Z')}"
        in text
    ), text


def test_skipped_task_rows_carry_the_local_time() -> None:
    """跳过的任务那一行也带上本地时间。"""
    block = _skipped_tasks_block({"skipped": 1}, _tasks())

    assert block is not None, "a plan with skipped tasks has the block"
    text = _content(block["elements"])
    assert f"• `[1-3]` 收尾 · {_local('2026-12-26T20:55:00Z')}" in text, text


def test_a_task_without_an_end_ts_keeps_its_line_unchanged() -> None:
    """旧数据没有 ``end_ts`` —— 那一行**一个字都不变**。

    不许为一个没有时间戳的旧任务编一个时间：那一行从前长什么样，现在
    就长什么样。
    """
    tasks = [
        {"id": "1-1", "title": "跑测试", "status": "completed"},
        {
            "id": "1-2", "title": "发布", "status": "failed",
            "failure_reason": "断言失败",
        },
        {"id": "1-3", "title": "收尾", "status": "skipped"},
    ]

    # 最近完成活动这个区块**只**收带结束时间的任务（它从前就是这样的
    # 筛选）：一个没有结束时间的任务根本进不了这个区块 —— 这一条钉的
    # 是那个筛选**没有被这次改动碰过**。
    assert _recent_completed_tasks_block(tasks) is None

    failed = _content(_failed_tasks_section({"tasks": tasks}))
    assert "• `[1-2]` 发布\n  └─ 断言失败" in failed, failed

    skipped = _skipped_tasks_block({"skipped": 1}, tasks)
    assert skipped is not None
    skipped_text = _content(skipped["elements"])
    assert "• `[1-3]` 收尾" in skipped_text, skipped_text
    # 整行逐字相等 —— 后面没有多出一个「· 时:分」。
    assert skipped_text.endswith("• `[1-3]` 收尾"), skipped_text


def test_an_empty_end_ts_keeps_its_line_unchanged() -> None:
    """空的 ``end_ts`` 与没有 ``end_ts`` 一样：什么也不加。"""
    tasks = [
        {
            "id": "1-2", "title": "发布", "status": "failed",
            "failure_reason": "断言失败", "end_ts": "",
        },
        {"id": "1-3", "title": "收尾", "status": "skipped", "end_ts": ""},
    ]

    failed = _content(_failed_tasks_section({"tasks": tasks}))
    assert "• `[1-2]` 发布\n  └─ 断言失败" in failed, failed

    skipped = _skipped_tasks_block({"skipped": 1}, tasks)
    assert skipped is not None
    skipped_text = _content(skipped["elements"])
    assert skipped_text.endswith("• `[1-3]` 收尾"), skipped_text

    # 写侧读到空串时**不编**一个时间出来。
    assert cards._task_clock("") == ""


def test_the_rows_carry_the_end_ts_field() -> None:
    """items / rows 带上 ``end_ts`` —— 明细面板用的是同一份字段。"""
    recent = _recent_completed_tasks_block(_tasks())
    assert recent is not None
    assert recent["items"][0]["end_ts"] == STAMP
    assert recent["items"][1]["end_ts"] == "2026-12-26T19:55:00Z"

    rows = _failed_task_rows(_execution())
    assert rows[0]["end_ts"] == "2026-12-26T19:55:00Z"

    skipped = _skipped_tasks_block({"skipped": 1}, _tasks())
    assert skipped is not None
    assert skipped["items"][0]["end_ts"] == "2026-12-26T20:55:00Z"

    # 没有结束时间的任务带的是空字符串，不是 ``None`` —— 字段在，值是空。
    empty = _failed_task_rows({"tasks": [
        {"id": "1-9", "status": "failed", "title": "旧任务"},
    ]})
    assert empty[0]["end_ts"] == ""


def test_an_unparsable_stamp_does_not_blow_up() -> None:
    """解析不了的戳**不炸**：退回原文，而不是显示一个错的时间。"""
    assert cards._task_clock("not-a-date") == "not-a-date"
    assert cards._task_clock(None) == ""
    assert cards._task_clock("") == ""

    # 同样的戳进到任务行里：行照常渲染，只是带上一段看不懂的原文。
    tasks = [
        {"id": "1-1", "title": "跑测试", "status": "completed",
         "end_ts": "not-a-date"},
    ]
    block = _recent_completed_tasks_block(tasks)
    assert block is not None
    assert "- ✅ `[1-1]` 跑测试 · not-a-date" in _content(block["elements"])


# ---------------------------------------------------------------------------
# The recently finished verification points
# ---------------------------------------------------------------------------


def test_recently_finished_vps_carry_the_round_and_the_clock() -> None:
    """「最近完成的 VP」那一行带上与失败 VP 行**同款**的后缀。"""
    progress = {
        "completed_vps": ["VP-1"],
        "vps": [
            {
                "id": "VP-1", "title": "端口", "method": "pytest",
                "verdict_round": 2, "verdict_recorded_at": STAMP,
            },
        ],
    }

    text = _content(cards._verification_sections(progress, is_terminal=False))

    assert "📜 **最近完成的 VP：**" in text, text
    assert (
        f"- `[VP-1]` 端口 `pytest` · round 2 · "
        f"{cards._verdict_clock(STAMP)} 判"
    ) in text, text


def test_recently_finished_vps_without_verdict_fields_stay_unchanged() -> None:
    """旧结论没有轮次也没有判定时间 —— 那一行**一个字都不变**。"""
    progress = {
        "completed_vps": ["VP-1"],
        "vps": [{"id": "VP-1", "title": "端口", "method": "pytest"}],
    }

    text = _content(cards._verification_sections(progress, is_terminal=False))

    assert "- `[VP-1]` 端口 `pytest`" in text, text
    assert "round" not in text, text
    assert "判" not in text, text


def test_the_recently_finished_vps_are_the_most_recent_ones() -> None:
    """「最近完成的 VP」是**按判定时间**取的最近三条。

    2026-12-29：这一段列的是 ``completed_vps`` 的**最后三条**，而那个顺序
    是**裁决表的写入顺序**（``verification_buckets.derive_index_buckets``
    的「顺序保留」契约）—— 于是「最后 3 个」不是「最近判出的 3 个」。现场
    那一轮列的是 07:00 / 07:08 / 07:19 判的三条，而同一份 payload 里最近
    判出的是 08:26 / 08:31 / 09:45 的那三条。

    判据是**结论自己的时间**（``verdict_recorded_at``），取最新的三条。
    """
    progress = {
        # 写入顺序与判定时间**故意不一致**：写入顺序里最新的那条，判得最早。
        "completed_vps": ["VP-OLD", "VP-MID", "VP-NEW"],
        "vps": [
            {"id": "VP-OLD", "title": "最早判的",
             "verdict_recorded_at": "2026-12-29T07:00:00Z"},
            {"id": "VP-MID", "title": "中间判的",
             "verdict_recorded_at": "2026-12-29T07:08:00Z"},
            {"id": "VP-NEW", "title": "最近判的",
             "verdict_recorded_at": "2026-12-29T09:45:00Z"},
        ],
    }

    text = _content(cards._verification_sections(progress, is_terminal=False))

    assert text.index("`[VP-NEW]`") < text.index("`[VP-MID]`"), text
    assert text.index("`[VP-MID]`") < text.index("`[VP-OLD]`"), text


def test_only_three_recently_finished_vps_are_shown() -> None:
    """只列三条 —— 但列的是**最近判出的**那三条。"""
    progress = {
        "completed_vps": ["VP-1", "VP-2", "VP-3", "VP-4"],
        "vps": [
            {"id": "VP-1", "title": "一",
             "verdict_recorded_at": "2026-12-29T07:00:00Z"},
            {"id": "VP-2", "title": "二",
             "verdict_recorded_at": "2026-12-29T08:00:00Z"},
            {"id": "VP-3", "title": "三",
             "verdict_recorded_at": "2026-12-29T09:00:00Z"},
            {"id": "VP-4", "title": "四",
             "verdict_recorded_at": "2026-12-29T10:00:00Z"},
        ],
    }

    text = _content(cards._verification_sections(progress, is_terminal=False))

    assert "`[VP-4]`" in text, text
    assert "`[VP-3]`" in text, text
    assert "`[VP-2]`" in text, text
    assert "`[VP-1]`" not in text, text


def test_a_point_without_a_timestamp_goes_last() -> None:
    """没有判定时间的那些**排在最后**，并保持它们原来的次序。

    没有时间戳就没有资格进「最近」—— 排在哪都是编的，而把它们排在前面
    就是把一条旧结论说成新的。
    """
    progress = {
        "completed_vps": ["VP-NO-STAMP", "VP-NEW"],
        "vps": [
            {"id": "VP-NO-STAMP", "title": "没有时间"},
            {"id": "VP-NEW", "title": "最近判的",
             "verdict_recorded_at": "2026-12-29T09:45:00Z"},
        ],
    }

    text = _content(cards._verification_sections(progress, is_terminal=False))

    assert text.index("`[VP-NEW]`") < text.index("`[VP-NO-STAMP]`"), text


# ---------------------------------------------------------------------------
# The production paths — 绿着但什么也没发生，是最坏的一种绿
# ---------------------------------------------------------------------------


def test_the_card_shows_the_time_on_its_task_rows() -> None:
    """**活路径**：卡片（``build_card``）的任务行上带着时间。"""
    card = build_card(
        "p1",
        _plan_status(),
        summary=_summary(),
        execution_progress=_execution(),
    )

    text = _content(card["body"]["elements"])
    assert f"- ✅ `[1-1]` 跑测试 · {_local(STAMP)}" in text, text
    assert (
        f"• `[1-2]` 发布  (尝试 3/5) · {_local('2026-12-26T19:55:00Z')}"
        in text
    ), text
    assert f"• `[1-3]` 收尾 · {_local('2026-12-26T20:55:00Z')}" in text, text


def test_the_panel_shows_the_time_on_its_task_rows() -> None:
    """**活路径**：调度页面（``build_progress_sections``）的任务行上带着时间。

    这个入口是 ``GET /api/scheduler/plan/{id}/detail`` 调的那一个 ——
    它喂的是 ``execution.tasks``，也就是任务表本身。
    """
    sections = build_progress_sections(_payload())

    by_kind = {section["kind"]: section for section in sections}

    recent = by_kind["recent_completed"]
    assert f"- ✅ `[1-1]` 跑测试 · {_local(STAMP)}" in recent["text"], recent
    assert (
        f"- ❌ `[1-2]` 发布 · {_local('2026-12-26T19:55:00Z')}"
        in recent["text"]
    ), recent
    assert recent["items"][0]["end_ts"] == STAMP

    failure = by_kind["failure"]
    assert (
        f"• `[1-2]` 发布  (尝试 3/5) · {_local('2026-12-26T19:55:00Z')}"
        in failure["text"]
    ), failure
    assert failure["items"][0]["end_ts"] == "2026-12-26T19:55:00Z"

    skipped = by_kind["skipped"]
    assert f"• `[1-3]` 收尾 · {_local('2026-12-26T20:55:00Z')}" in skipped["text"], skipped
    assert skipped["items"][0]["end_ts"] == "2026-12-26T20:55:00Z"


def test_the_panel_and_the_card_say_the_same_time() -> None:
    """卡片与面板是同一个事实的两面 —— 两边的时间必须是同一个。"""
    sections = build_progress_sections(_payload())
    by_kind = {section["kind"]: section for section in sections}
    card = build_card(
        "p1",
        _plan_status(),
        summary=_summary(),
        execution_progress=_execution(),
    )
    card_text = _content(card["body"]["elements"])

    # 这两个区块的**整段**文字：面板画的就是卡片画的那一段。
    for kind in ("recent_completed", "skipped"):
        assert by_kind[kind]["text"] in card_text, (
            f"the {kind} section says something the card does not say:\n"
            f"  panel: {by_kind[kind]['text']!r}\n"
            f"  card:  {card_text!r}"
        )

    # 失败任务那一段在面板上少两个缩进空格（面板逐行去掉了行首空白，
    # 卡片保留着它）—— 所以比的是**那一行**，不是整段。
    failure_row = (
        f"• `[1-2]` 发布  (尝试 3/5) · {_local('2026-12-26T19:55:00Z')}"
    )
    assert failure_row in by_kind["failure"]["text"], by_kind["failure"]["text"]
    assert failure_row in card_text, card_text
