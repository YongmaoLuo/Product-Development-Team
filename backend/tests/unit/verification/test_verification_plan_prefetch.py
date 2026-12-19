"""提前生成机器验证计划：**复用**与**重新生成**的语义（2026-12-19）。

背景
----
验证轮开始时会调 :meth:`verification_agent.Orchestrator.
generate_verification_plan`。盘上已经有机器计划（``verification_plan.json``）
时，那一趟**复用**盘上那份，不再问模型 —— 这是验证轮要的语义（一次中断之后
续跑，不该换一批没人见过的验证点）。

「提前生成」把同一个入口提前到轮次之前用了一次，于是同一个方法多了一种
用法：**显式重新生成**（操作者改了 PRD 之后要一份新的）。这两件事由一个
开关分开，而不是由两条生成路径分开 —— 「机器计划该长成什么样」只有一份
实现。

钉住的东西
----------
* ``test_the_disk_plan_is_reused_without_asking_the_model`` —— 盘上已有机器
  计划 → **一次模型都不问**，返回的就是盘上那份；
* ``test_the_reused_plan_keeps_its_derived_covers_paths`` —— 复用路径上范围
  **不丢**（复用不改写计划的结构，所以范围必须本来就在那份计划里）；
* ``test_regenerate_asks_the_model_again`` —— ``regenerate=True`` → 重新问
  一次模型，新的一份落盘；
* ``test_a_failed_regeneration_leaves_the_old_plan_on_disk`` —— 重新生成失败
  → 盘上原来那份**不动**（一次失败的重新生成不许毁掉能用的计划）；
* ``test_every_generated_point_carries_covers_paths`` —— 生成出来的每条验证
  点都带非空范围（对应任务声明了 ``files_to_modify`` 时）。

测试命令::

    pytest backend/tests/unit/verification/test_verification_plan_prefetch.py -v
"""

from __future__ import annotations

import json
import sys
from pathlib import Path
from unittest.mock import Mock

import pytest

# ``backend/`` 与仓库根都进 sys.path：``import verification_agent`` 需要前者
# （同级模块），``prompts`` 里的 ``backend.framework.prompts`` 需要后者。
_BACKEND_DIR = Path(__file__).resolve().parents[3]
_REPO_ROOT = _BACKEND_DIR.parent
for _entry in (_BACKEND_DIR, _REPO_ROOT):
    if str(_entry) not in sys.path:
        sys.path.insert(0, str(_entry))

from verification_agent import VerificationAgent  # noqa: E402
from verification_round_scope import normalise_prefix  # noqa: E402

pytestmark = pytest.mark.unit


#: 机器计划的文件名（相对名）。
MACHINE_PLAN = "verification_plan.json"


def _plan(vp_id: str = "VP-001", title: str = "验证点") -> dict:
    """一份机器计划：一条验证点，**没有**自己声明范围。

    范围由框架从任务声明派生 —— 证明「派生」那条路是通的。
    """
    return {
        "verification_points": [
            {
                "id": vp_id,
                "title": title,
                "related_prd_criteria": "验收标准",
                "source_task_ids": ["1"],
                "verification_method": "code_review",
                "verification_phase": 1,
                "priority": "high",
                "expected_result": "验证通过",
            }
        ]
    }


def _make_agent(tmp_path: Path, plan: dict | None = None):
    """造一个只够跑 Phase-1 规划的 :class:`VerificationAgent`。

    任务清单里那条任务声明了 ``files_to_modify`` —— 所以派生得出的范围是
    ``backend/verification/``（目录前缀，带尾斜杠）。
    """
    plan_dir = tmp_path / "plan"
    plan_dir.mkdir(exist_ok=True)
    (plan_dir / "tasks.json").write_text(
        json.dumps(
            {
                "tasks": [
                    {
                        "id": "1",
                        "title": "改一处",
                        "files_to_modify": [
                            "backend/verification/orchestrator.py",
                        ],
                    }
                ]
            }
        ),
        encoding="utf-8",
    )
    project_dir = tmp_path / "project"
    project_dir.mkdir(exist_ok=True)

    tool = Mock()
    tool.query_json.return_value = json.loads(json.dumps(plan or _plan()))
    agent = VerificationAgent(
        plan_dir=plan_dir, project_dir=project_dir, coding_tool=tool,
    )
    return agent, tool, plan_dir


# ---------------------------------------------------------------------------
# 1. 复用：盘上已有机器计划 → 不问模型
# ---------------------------------------------------------------------------


def test_the_disk_plan_is_reused_without_asking_the_model(tmp_path):
    """盘上已有机器计划 → 一次模型都不问，返回的就是盘上那份。

    这一条是「提前生成」的全部意义：跑起来的时候验证轮不再临时生成一次。
    """
    agent, tool, plan_dir = _make_agent(tmp_path)

    # 第一趟：生成，落盘。
    first = agent.generate_verification_plan(retry_llm=1)
    assert tool.query_json.call_count == 1
    assert (plan_dir / MACHINE_PLAN).exists()

    # 第二趟（验证轮起跑时的那一趟）：复用，模型一次都不问。
    reused = agent.generate_verification_plan(retry_llm=1)

    assert tool.query_json.call_count == 1, (
        "盘上已有机器计划时，验证轮不许再问一次模型；实际问了 %d 次"
        % tool.query_json.call_count
    )
    assert [vp["id"] for vp in reused["verification_points"]] == [
        vp["id"] for vp in first["verification_points"]
    ], reused


def test_the_reused_plan_keeps_its_derived_covers_paths(tmp_path):
    """复用路径上范围**不丢**。

    复用路径的契约是「只标注、不重问」：它不改写计划的结构，所以范围必须
    **本来就在**那份计划里 —— 范围丢了，那些验证点每轮都要重跑。
    """
    agent, tool, plan_dir = _make_agent(tmp_path)

    generated = agent.generate_verification_plan(retry_llm=1)
    persisted = json.loads(
        (plan_dir / MACHINE_PLAN).read_text(encoding="utf-8")
    )
    assert persisted["verification_points"][0]["covers_paths"] == [
        "backend/verification/",
    ], persisted

    tool.query_json.reset_mock()
    reused = agent.generate_verification_plan(retry_llm=1)

    assert tool.query_json.call_count == 0
    for vp in reused["verification_points"]:
        assert vp.get("covers_paths"), (
            "复用路径上范围不许丢；实际是 %r" % (vp,)
        )
    # 形状上有一处差别，是**既有**的归一化，不是丢东西：生成路径把目录前缀写成
    # 「目录」的形状（带尾斜杠），复用路径把它归一化掉尾斜杠。两种写法读侧都认
    # （``normalise_prefix``），所以**范围本身**没变。
    assert reused["verification_points"][0]["covers_paths"] == [
        "backend/verification",
    ], reused
    assert normalise_prefix(
        ["backend/verification/"]
    ) == tuple(reused["verification_points"][0]["covers_paths"]), (
        "归一化之后两份写法必须是同一个范围"
    )


# ---------------------------------------------------------------------------
# 2. 重新生成：显式绕过复用
# ---------------------------------------------------------------------------


def test_regenerate_asks_the_model_again(tmp_path):
    """``regenerate=True`` → 重新问一次模型，新的一份落盘。"""
    agent, tool, plan_dir = _make_agent(tmp_path)

    agent.generate_verification_plan(retry_llm=1)
    assert tool.query_json.call_count == 1

    tool.query_json.return_value = _plan(vp_id="VP-002", title="新验证点")
    regenerated = agent.generate_verification_plan(retry_llm=1, regenerate=True)

    assert tool.query_json.call_count == 2, (
        "显式重新生成必须真的再问一次模型；实际问了 %d 次"
        % tool.query_json.call_count
    )
    assert [vp["id"] for vp in regenerated["verification_points"]] == [
        "VP-002",
    ], regenerated
    persisted = json.loads(
        (plan_dir / MACHINE_PLAN).read_text(encoding="utf-8")
    )
    assert [vp["id"] for vp in persisted["verification_points"]] == ["VP-002"], (
        persisted
    )


def test_a_failed_regeneration_leaves_the_old_plan_on_disk(tmp_path):
    """重新生成失败 → 盘上原来那份**不动**。

    一次失败的重新生成不许毁掉能用的计划：失败走的是「返回失败占位计划、
    不落盘」那条路，所以旧文件还在。
    """
    agent, tool, plan_dir = _make_agent(tmp_path)

    agent.generate_verification_plan(retry_llm=1)
    before = (plan_dir / MACHINE_PLAN).read_bytes()

    tool.query_json.side_effect = RuntimeError("the model is down")
    failed = agent.generate_verification_plan(retry_llm=1, regenerate=True)

    assert failed.get("plan_generation_failed") is True, failed
    assert (plan_dir / MACHINE_PLAN).read_bytes() == before, (
        "一次失败的重新生成不许改掉盘上原来那份"
    )


# ---------------------------------------------------------------------------
# 3. 范围：生成的每条验证点都带
# ---------------------------------------------------------------------------


def test_every_generated_point_carries_covers_paths(tmp_path):
    """生成出来的每条验证点都带非空范围（任务声明了 ``files_to_modify`` 时）。"""
    agent, _tool, plan_dir = _make_agent(tmp_path)

    plan = agent.generate_verification_plan(retry_llm=1)

    points = plan["verification_points"]
    assert points, plan
    for vp in points:
        assert vp.get("covers_paths"), (
            "每条验证点都必须带非空的 covers_paths；实际是 %r" % (vp,)
        )

    persisted = json.loads(
        (plan_dir / MACHINE_PLAN).read_text(encoding="utf-8")
    )
    for vp in persisted["verification_points"]:
        assert vp.get("covers_paths"), (
            "落盘的那份也得带着范围；实际是 %r" % (vp,)
        )
