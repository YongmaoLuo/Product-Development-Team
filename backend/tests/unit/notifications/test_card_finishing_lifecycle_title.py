"""卡片的标题按**收尾生命周期**走：收尾中 / 收尾失败 / 收尾成功。

一次事故（2026-11-30）：某个计划验证通过、要求书写着、于是进了收尾
阶段；收尾第一项没过，卡片说「⚠️ 收尾失败（待决定是否续跑）」；操作者
回答之后收尾跑完，计划关闭 —— 那张卡片却变成了「✅ 验证通过」。

这就是操作者问的那句话：「进入到『验证通过』『收尾中』的状态，它就肯定
是在『收尾中』了呀。那要么就『收尾失败』，要么就『收尾成功』，怎么能够
回到『验证通过』的状态呢？」

**收尾一旦开始，卡片就不再出现「验证通过」。** 理由不是措辞偏好：
「验证通过」是收尾**之前**的状态，一张说「验证通过」的收尾中卡片，把
操作者带回计划已经离开的那个阶段；一张说「验证通过」的已完成卡片，说
的是一个比计划实际结局更早的结局。

这个文件钉住三件事：

1. **收尾中**（``post_processing``）的标题是「🧹 收尾中 · <plan_id>」，
   **不含**「验证通过」；
2. **收尾成功**（``completed`` 且计划经历过收尾）的标题是
   「✅ 收尾成功 · <plan_id>」，**不含**「验证通过」；
3. **没进过收尾**的验证通过计划（相位 ``verification_passed``）仍然是
   「✅ 验证通过 · <plan_id>」—— 判定语义变了，变的是**收尾之后**的
   那些卡片。

还有一条**从生产入口进去**的用例（``test_the_notifier_pushes_the_…``）：
标题这条判定住在 ``_resolve_header`` 里，而生产上给一个已完成的计划
造卡片走的是 ``FeishuNotifier._rebuild_card`` → ``build_verification_card``
—— 那条路上没有计划摘要，只有快照。所以「经历过收尾」这个事实必须**在
快照里**，否则生产路径上的卡片拿不到它。

「经历过收尾」的事实从哪来：计划的相位账本（``completed_phases`` ——
计划**离开**过的每个相位都在里面）。收尾阶段跑过的计划，账本里就有
``post_processing``；这条记录是**持久**的，收尾把计划关掉之后它还在。
"""

from __future__ import annotations

import json

import pytest

from notifications.cards import _resolve_header
from plan_status import PlanStatus


PLAN_ID = "p-card-finishing-lifecycle"

#: 一个真的跑完了任务的计划。
TASKS = {"total": 12, "completed": 12, "failed": 0, "skipped": 0}


def _header(
    *,
    phase: str,
    verification_status: str,
    post_processing_seen: bool = False,
    tasks=None,
) -> str:
    """一张卡片的标题（纯函数那一层）。"""
    counts = dict(TASKS if tasks is None else tasks)
    status = PlanStatus(
        plan_id=PLAN_ID,
        phase=phase,
        verification_status=verification_status,
        post_processing_seen=post_processing_seen,
        tasks=dict(counts),
    )
    return _resolve_header(status, counts)["title"]


# ---------------------------------------------------------------------------
# 1. 收尾中
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "verification_status",
    ["running", "passed"],
    ids=["verdict-not-yet-recorded", "verdict-already-passed"],
)
def test_post_processing_title_does_not_say_verification_passed(
    verification_status,
):
    """收尾中的标题不含「验证通过」。

    旧行为：标题是「✅ 验证通过 · 🧹 收尾中 · <plan_id>」—— 它把
    操作者带回收尾**之前**的那个状态。收尾期间验证状态可能还没记，
    也可能已经记成 ``passed``；两种都得是同一句。
    """
    title = _header(
        phase="post_processing",
        verification_status=verification_status,
    )

    assert title == f"🧹 收尾中 · {PLAN_ID}", title
    assert "验证通过" not in title, title


def test_post_processing_title_is_the_same_whatever_the_verdict_reads():
    """收尾期间验证状态可能是 ``running`` 也可能是 ``passed``。

    两种情况下标题都是同一句 —— 收尾阶段在跑，卡片就说收尾在跑。
    """
    running = _header(phase="post_processing", verification_status="running")
    passed = _header(phase="post_processing", verification_status="passed")

    assert running == passed, (running, passed)


# ---------------------------------------------------------------------------
# 2. 收尾成功
# ---------------------------------------------------------------------------


def test_completed_after_the_finishing_stage_says_finishing_succeeded():
    """收尾跑完、计划关闭 → 「✅ 收尾成功」。"""
    title = _header(
        phase="completed",
        verification_status="passed",
        post_processing_seen=True,
    )

    assert title == f"✅ 收尾成功 · {PLAN_ID}", title
    assert "验证通过" not in title, title


def test_completed_without_the_finishing_stage_still_says_done():
    """没进过收尾的计划关闭了 → 「✅ 已完成」（不是「收尾成功」）。"""
    title = _header(
        phase="completed",
        verification_status="passed",
        post_processing_seen=False,
    )

    assert title == f"✅ 已完成 · {PLAN_ID}", title
    assert "验证通过" not in title, title


def test_a_finished_plan_never_says_verification_passed():
    """相位是 ``completed`` 的计划，标题里**没有**「验证通过」。

    这条是事故本身：收尾失败 → 操作者回答 → 收尾跑完 → 计划关闭，
    卡片却写着「✅ 验证通过」。
    """
    for seen in (True, False):
        title = _header(
            phase="completed",
            verification_status="passed",
            post_processing_seen=seen,
        )
        assert "验证通过" not in title, (seen, title)


# ---------------------------------------------------------------------------
# 3. 回归：没进过收尾的验证通过计划，一字不改
# ---------------------------------------------------------------------------


def test_a_plan_that_never_finished_still_says_verification_passed():
    """没进过收尾 → 仍然是「✅ 验证通过」。"""
    title = _header(
        phase="verification_passed",
        verification_status="passed",
        post_processing_seen=False,
    )

    assert title == f"✅ 验证通过 · {PLAN_ID}", title


# ---------------------------------------------------------------------------
# 生产路径：通知器给一个已完成的计划造卡片
# ---------------------------------------------------------------------------


def _summary(*, completed_phases) -> dict:
    """一份计划摘要（收尾阶段跑过的计划，账本里有 ``post_processing``）。"""
    return {
        "plan_id": PLAN_ID,
        "state": {
            "current_phase": "completed",
            "stage": "completed",
            "completed_phases": list(completed_phases),
            "verification": {
                "status": "passed",
                "round": 1,
                "max_rounds": 3,
                "stop_reason": None,
            },
        },
        "tasks": dict(TASKS),
        "execution": {
            "status": "completed",
            "project_dir": None,
            "started_at": None,
            "ended_at": None,
            "pid": None,
            "stop_reason": None,
            "sync_targets": None,
        },
        "artifacts": [],
    }


def _verification_progress() -> dict:
    return {
        "plan_id": PLAN_ID,
        "verification_status": "passed",
        "verification_round": 1,
        "max_rounds": 3,
        "stop_reason": None,
        "current_vp": None,
        "completed_vps": [],
        "failed_vps": [],
        "skipped_vps": [],
        "pending_vps": [],
        "vps": [],
        "current_layer": None,
        "layer_summaries": {},
        "counts": {
            "completed": 5, "failed": 0, "skipped": 0,
            "in_progress": 0, "pending": 0, "total": 5,
        },
        "last_updated_at": "2026-11-30T00:00:00Z",
    }


@pytest.mark.parametrize(
    "completed_phases,expect",
    [
        pytest.param(
            ["verification_running", "post_processing"],
            f"✅ 收尾成功 · {PLAN_ID}",
            id="went-through-the-finishing-stage",
        ),
        pytest.param(
            ["verification_running"],
            f"✅ 已完成 · {PLAN_ID}",
            id="never-entered-the-finishing-stage",
        ),
    ],
)
def test_the_notifier_pushes_the_finishing_lifecycle_title(
    completed_phases,
    expect,
):
    """**从生产入口进去**：通知器给一个已完成的计划造卡片。

    这条路上没有计划摘要（``build_verification_card`` 自己造一份），
    只有快照 —— 所以「经历过收尾」这个事实必须在快照里，标题才说得
    出「收尾成功」。
    """
    from unittest.mock import patch

    from notifications.feishu_notifier import FeishuNotifier
    from status_payload import build_payload

    payload = build_payload(
        PLAN_ID,
        _summary(completed_phases=completed_phases),
        {"plan_id": PLAN_ID, "status": "completed", "tasks": []},
        _verification_progress(),
    )
    notifier = FeishuNotifier()
    with patch(
        "notifications.feishu_notifier.fetch_plan_status",
        return_value=payload,
    ):
        card, _, _, _ = notifier._rebuild_card(PLAN_ID, set())

    title = card["header"]["title"]["content"]
    assert title == expect, (
        title,
        json.dumps(payload, ensure_ascii=False)[:200],
    )
    assert "验证通过" not in title, title
