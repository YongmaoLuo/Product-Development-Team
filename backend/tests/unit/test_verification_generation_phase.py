"""开发分支「机器验证计划生成」相位（``verification_generation``）。

背景
----
开发分支的计划在 ``tasks.json`` 生成之后停在 ``tasks_generation``。之后调用
``POST /api/tasks/{plan_id}/verification-plan/generate`` 生成机器验证计划
（``verification_plan.json``）—— 那个入口过去**不改相位**，所以从相位上看不出
「这份计划生成了没有」。

现在多了一个相位：机器验证计划**成功落盘**之后，仍停在 ``tasks_generation`` 的
开发分支计划推进到 ``verification_generation``。

钉住的东西
----------
1. **词汇**：相位在 ``VALID_PHASES`` 里、不在 ``TERMINAL_PHASES`` 里、在
   ``CREATION_PHASES`` 里、在 ``plan_lifecycle.ACTIVE_PHASES`` 里，且有稳定标签
   「验证任务生成」。
2. **出边**：``tasks_generation`` 有一条到它的边；它的出边集合与
   ``tasks_generation`` 对齐（``ready``/``queued``/``executing``/
   ``tasks_generation``/``test_refining``）。
3. **执行门禁豁免**：它的名字以 ``verification`` 开头，但它还在**任务生成阶段**
   —— 机器验证计划只是开发分支上的一件附加产物，落盘那一刻计划并没有「执行
   完成」。不豁免的话它会在自己刚被写下的那一步被门禁拦下。负控：其余
   ``verification*`` 相位仍然受门禁约束。
4. **转移真的走得通**：``tasks_generation → verification_generation → queued``
   在生产状态机上成立。

每个目录用**独立的子目录**：``PlanState`` 落到 ``plan_routing`` 表里，键是目录
名。同一个目录名在一个测试里先后放不同的产物，读到的会是第一次写下的那一行。
"""

from __future__ import annotations

import json
import sys
from pathlib import Path

_BACKEND_DIR = Path(__file__).resolve().parent.parent.parent
if str(_BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(_BACKEND_DIR))

import plan_lifecycle  # noqa: E402
import plan_state  # noqa: E402
from plan_state import (  # noqa: E402
    CREATION_PHASES,
    PHASE_LABELS,
    PHASE_TRANSITIONS,
    TERMINAL_PHASES,
    VALID_PHASES,
    VERIFICATION_PHASE_TRANSITIONS,
    PlanState,
)

#: 新相位的名字。
PHASE = "verification_generation"

#: 它的出边集合（两表并集）—— 与 ``tasks_generation`` 对齐。
EXPECTED_EXITS = frozenset({
    "ready",
    "queued",
    "executing",
    "tasks_generation",
    "test_refining",
})


def _make_plan_dir(root: Path, name: str) -> Path:
    """建一个空的 plan 目录。

    每个用例用**自己的**目录名：``plan_routing`` 的键就是目录名，同名目录会
    复用上一次写下的 ``current_phase``。
    """
    d = root / name
    d.mkdir(parents=True, exist_ok=True)
    return d


def _write_plan_state(
    plan_dir: Path,
    phase: str,
    completed_phases: list | None = None,
) -> None:
    """写一份旧的 ``plan_state.json``，把计划直接放在某个阶段上。"""
    (plan_dir / "plan_state.json").write_text(
        json.dumps({
            "plan_id": plan_dir.name,
            "current_phase": phase,
            "completed_phases": list(completed_phases or []),
            "review_rounds": {"prd": 0, "arch": 0, "test": 0},
            "flags": {"arch_enabled": False, "test_enabled": False},
        }),
        encoding="utf-8",
    )


# ---------------------------------------------------------------------------
# 1) 词汇
# ---------------------------------------------------------------------------


def test_the_phase_is_in_the_vocabulary():
    """新相位进入阶段词汇，且不是终态。"""
    assert PHASE in VALID_PHASES, (
        f"{PHASE} 必须在 VALID_PHASES 里；实际有 {VALID_PHASES!r}"
    )
    assert PHASE not in TERMINAL_PHASES, (
        f"{PHASE} 不是终态；实际落在 TERMINAL_PHASES 里"
    )


def test_the_phase_has_a_stable_label():
    """稳定标签是「验证任务生成」。"""
    assert PHASE_LABELS[PHASE] == "验证任务生成", (
        f"{PHASE} 的稳定标签必须是 '验证任务生成'；"
        f"实际是 {PHASE_LABELS[PHASE]!r}"
    )


def test_the_phase_is_a_creation_phase():
    """它是**创建阶段**：机器验证计划已生成，但还没开始执行。"""
    assert PHASE in CREATION_PHASES, (
        f"{PHASE} 必须在 CREATION_PHASES 里；实际有 {sorted(CREATION_PHASES)!r}"
    )


def test_the_phase_is_active_in_the_lifecycle():
    """生命周期分类：这条计划还在戏里（它还能自己往前走）。"""
    assert PHASE in plan_lifecycle.ACTIVE_PHASES, (
        f"{PHASE} 必须在 plan_lifecycle.ACTIVE_PHASES 里"
    )
    assert plan_lifecycle.is_active(PHASE) is True
    assert plan_lifecycle.classify(PHASE) is plan_lifecycle.LifecycleClass.ACTIVE


# ---------------------------------------------------------------------------
# 2) 出边
# ---------------------------------------------------------------------------


def test_tasks_generation_can_reach_the_phase():
    """``tasks_generation`` 有一条到新相位的边（不是碰巧可达）。"""
    assert PHASE in PHASE_TRANSITIONS["tasks_generation"], (
        f"tasks_generation 必须声明一条到 {PHASE} 的边；"
        f"实际有 {PHASE_TRANSITIONS['tasks_generation']!r}"
    )


def test_the_phase_declares_its_exits():
    """它的出边集合与 ``tasks_generation`` 对齐。

    ``transition_to`` unions the two tables before it looks a target up, so
    the contract is the *effective* legality set — which table holds a row is
    not a behavioural difference.
    """
    allowed = set(PHASE_TRANSITIONS.get(PHASE, []))
    allowed.update(VERIFICATION_PHASE_TRANSITIONS.get(PHASE, []))
    assert allowed == set(EXPECTED_EXITS), (
        f"{PHASE} 的出边必须是 {sorted(EXPECTED_EXITS)!r}；实际有 {sorted(allowed)!r}"
    )


# ---------------------------------------------------------------------------
# 3) 执行门禁豁免
# ---------------------------------------------------------------------------


def test_the_phase_is_not_behind_the_execution_gate():
    """新相位**不**在「执行已完成」门禁之后。

    它的名字以 ``verification`` 开头，但它还在**任务生成阶段**：机器验证计划
    只是开发分支上的一件附加产物，落盘那一刻计划并没有「执行完成」。不豁免的
    话，它会在自己刚被写下的那一步抛 ``ValueError``。
    """
    assert plan_state._is_gated_verification_phase(PHASE) is False, (
        f"{PHASE} 不该受执行门禁约束"
    )


def test_the_gate_still_gates_the_other_verification_phases():
    """负控：豁免只针对新相位，其余 ``verification*`` 相位照旧受门禁约束。

    判据写成 ``startswith("verification") and phase not in (...)`` 时，真正的
    风险是**排除得太宽** —— 把执行门禁对所有验证相位一起关掉。
    """
    assert plan_state._is_gated_verification_phase("verification") is True
    assert plan_state._is_gated_verification_phase("verification_running") is True
    assert plan_state._is_gated_verification_phase("verification_plan_review") is False


# ---------------------------------------------------------------------------
# 4) 转移真的走得通
# ---------------------------------------------------------------------------


def test_the_transition_works_on_the_real_state_machine(tmp_path):
    """``tasks_generation → verification_generation → queued`` 成立。

    ``completed_phases`` 里没有 ``execution`` —— 执行门禁是这条边上唯一的
    拦路虎，豁免生效时它不该再拦。
    """
    plan_dir = _make_plan_dir(tmp_path, "plan")
    _write_plan_state(plan_dir, "tasks_generation", completed_phases=[])
    ps = PlanState(plan_dir)
    ps.reload()

    ps.transition_to(PHASE)

    assert ps.get_current_phase() == PHASE, (
        f"tasks_generation → {PHASE} 必须合法；实际停在 {ps.get_current_phase()!r}"
    )

    ps.transition_to("queued")

    assert ps.get_current_phase() == "queued", (
        f"{PHASE} → queued 必须合法；实际停在 {ps.get_current_phase()!r}"
    )
