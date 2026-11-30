"""停在 ``postprocess_failed`` 的计划仍然留在计划列表里。

背景
----
2026-11-30：``postprocess_failed`` 被收进了 ``TERMINAL_PHASES``（通知层与
``backend/routes/plans.py`` 两处，两处相等由既有测试钉住）—— 收尾失败从此会
旋转卡片、发一张新卡，旋转同时就是一次 bypass，于是「收尾失败」不再被
min_interval 的窗口挡住。

但 ``postprocess_failed`` 是**停放**相位，不是结束相位：计划停在那里等人
决定要不要续跑（``POST /api/verification/{id}/continue``）。所以它不能从
默认列表里消失 —— 消失了，操作者就找不到这个计划，也就没法决定。

这里钉住的是列表那一侧的判定
----------------------------
* 带验证行的计划（``post_processing`` 只能从 ``verification_passed`` 进，
  所以停在 ``postprocess_failed`` 的计划必然带验证行）由**工作流**终态相位
  判定，``postprocess_failed`` 不在其中 —— 它不是终态，留在列表里；
* 判定入口是纯函数 ``_plan_is_terminal``，这里直接钉它 —— 路由那一层怎么
  读验证行是另一回事，判定本身就在这里。
"""

from __future__ import annotations

import pytest

pytestmark = pytest.mark.unit


def _plans_module():
    """``routes.plans`` —— 只能这样导入。

    ``routes.plans`` 在模块层导入 ``server``，而 ``server`` 又反过来导入
    ``routes.plans``，所以两个里先导入的那个必须是 ``server``。
    """
    import server  # noqa: F401  — 先导入，而且是故意的
    from routes import plans

    return plans


def test_postprocess_failed_is_in_the_terminal_phase_set() -> None:
    """它确实在终态集合里 —— 收尾阶段结束了。"""
    plans = _plans_module()

    assert "postprocess_failed" in plans.TERMINAL_PHASES


def test_a_parked_postprocess_failed_plan_is_not_terminal() -> None:
    """停在收尾失败上的计划**不是**终态：它等人决定要不要续跑。

    带验证行的计划由工作流终态相位判定（``WORKFLOW_TERMINAL_PHASES``），
    那个集合里没有 ``postprocess_failed`` —— 于是它留在默认列表里，
    操作者找得到它。
    """
    plans = _plans_module()

    assert plans._plan_is_terminal(
        "postprocess_failed", None, None, has_verification=True,
    ) is False


def test_the_workflow_vocabulary_does_not_name_postprocess_failed() -> None:
    """带验证行时用的是**工作流**那套相位词表，它不认收尾失败。"""
    plans = _plans_module()

    assert "postprocess_failed" not in plans.WORKFLOW_TERMINAL_PHASES
    assert plans._workflow_phase_is_terminal(
        "postprocess_failed", has_verification=True,
    ) is False
