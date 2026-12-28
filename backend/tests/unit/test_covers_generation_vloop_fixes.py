"""生成端的 ``covers_paths`` 契约：**每条新验证点都必须带非空范围**。

背景
----
一条验证点能不能在下一轮复用，取决于它声明的范围（``covers_paths``）——
范围与本轮变更集不相交、且上一轮 PASSED，才允许复用（见
:mod:`verification_round_scope`）。

生成端此前允许产出 ``covers_paths=[]`` 的验证点：作者没声明、任务也派生不
出时，``_attach_covers_paths`` 就写一个空列表了事（``create_empty=True``
那条路）。后果是那条验证点**永远**没有范围 —— 读侧按"没有范围"处理，每轮
重跑（目标计划 ``20261023-PDT-MiniMax-Code-CLI`` 的 93 条验证点里有 28 条
落在这条路上），跨轮复用因此从未发生。

2026-12-20（缺陷 3）把这条口径改成 **fail closed**：

* **作者声明优先** → **由 ``source_task_ids`` 推导目录前缀** → **都不行就
  在持久化前拒绝**（计划不落盘，抛 :class:`CoversPathsContractError`）；
* ``_fill_covers_paths_from_text`` **只填空值**，绝不覆盖已声明的非空范围；
* 畸形输入（形状认不出来 / 越界路径）**安全报错**，不当成"没声明"。

本文件钉住这四条：

1. ``test_generation_requires_non_empty_covers`` —— 非空范围是硬要求；
2. ``test_generation_derives_prefix_from_source_task_ids`` —— 目录前缀由
   ``source_task_ids`` 对应任务的 ``files_to_modify`` 推导；
3. ``test_generation_rejects_before_persist_when_undeducible`` —— 推导不出
   时**持久化前**拒绝（计划不落盘）；
4. ``test_fill_covers_paths_from_text_fills_empty_only`` —— 只填空不覆盖。

另附两条边界：畸形形状报错、越界路径（绝对路径 / ``..``）判为非法。

测试命令::

    pytest backend/tests/unit/test_covers_generation_vloop_fixes.py -v
"""

from __future__ import annotations

import json
import sys
from pathlib import Path
from typing import Any, Dict, List
from unittest.mock import Mock

import pytest

# ``backend/`` 与仓库根都进 sys.path：``import verification_agent`` 需要前者
# （同级模块），``prompts`` 里的 ``backend.framework.prompts`` 需要后者。
_BACKEND_DIR = Path(__file__).resolve().parents[2]
_REPO_ROOT = _BACKEND_DIR.parent
for _entry in (_BACKEND_DIR, _REPO_ROOT):
    if str(_entry) not in sys.path:
        sys.path.insert(0, str(_entry))

from verification_agent import (  # noqa: E402
    CoversPathsContractError,
    VerificationAgent,
    _attach_covers_paths,
    _authored_covers_paths,
    _fill_covers_paths_from_text,
    _require_non_empty_covers_paths,
)

pytestmark = pytest.mark.unit


# ---------------------------------------------------------------------------
# helpers
# ---------------------------------------------------------------------------


def _llm_vp(**extra: Any) -> Dict[str, Any]:
    """一条最小可用的验证点（模型生成的那种形状）。"""
    vp: Dict[str, Any] = {
        "id": "VP-001",
        "title": "验证点",
        "related_prd_criteria": "验收标准 1",
        "verification_method": "code_review",
        "verification_phase": 1,
        "priority": "high",
        "expected_result": "验证通过",
    }
    vp.update(extra)
    return vp


def _make_agent(
    tmp_path: Path,
    vp: Dict[str, Any],
    *,
    tasks: Any = None,
    project_files: tuple[str, ...] = (),
):
    """造一个只够跑 Phase-1 生成的 agent（模型是 mock）。"""
    plan_dir = tmp_path / "plan"
    plan_dir.mkdir(parents=True, exist_ok=True)
    project_dir = tmp_path / "project"
    project_dir.mkdir(parents=True, exist_ok=True)
    for rel in project_files:
        target = project_dir / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text("x", encoding="utf-8")
    if tasks is not None:
        (plan_dir / "tasks.json").write_text(
            json.dumps(tasks, ensure_ascii=False), encoding="utf-8",
        )

    tool = Mock()
    tool.query_json.return_value = {"verification_points": [dict(vp)]}
    agent = VerificationAgent(
        plan_dir=plan_dir, project_dir=project_dir, coding_tool=tool,
    )
    return agent, plan_dir


# ---------------------------------------------------------------------------
# 1. 非空 covers 是硬要求
# ---------------------------------------------------------------------------


def test_generation_requires_non_empty_covers():
    """每条验证点都必须带非空范围 —— 缺范围的验证点被列出来。"""
    plan = [
        {"id": "VP-001", "covers_paths": ["backend/verification"]},
        {"id": "VP-002", "covers_paths": []},
        {"id": "VP-003"},
    ]

    missing = _require_non_empty_covers_paths(plan)

    assert missing == ["VP-002", "VP-003"], missing


def test_require_non_empty_covers_accepts_a_fully_scoped_plan():
    """全部带范围 → 没有缺范围的验证点。"""
    plan = [
        {"id": "VP-001", "covers_paths": ["backend/verification"]},
        {"id": "VP-002", "covers_paths": ["backend/tests/unit/"]},
    ]

    assert _require_non_empty_covers_paths(plan) == []


# ---------------------------------------------------------------------------
# 2. 目录前缀由 source_task_ids 推导
# ---------------------------------------------------------------------------


def test_generation_derives_prefix_from_source_task_ids():
    """作者没声明 → 由 ``source_task_ids`` 对应任务的 ``files_to_modify``
    取文件本身（2026-12-28 起不再取父目录）。"""
    plan = [{"id": "VP-001", "source_task_ids": ["task-2"], "covers_paths": []}]
    task_rows = [
        {
            "id": "task-2",
            "files_to_modify": [
                "backend/verification/orchestrator.py",
                "backend/tests/unit/test_x.py",
            ],
        }
    ]

    result = _attach_covers_paths(plan, task_rows)

    assert result[0]["covers_paths"] == [
        "backend/verification/orchestrator.py",
        "backend/tests/unit/test_x.py",
    ]


def test_authored_covers_win_over_the_derived_prefix():
    """作者声明优先：声明的范围不被任务派生结果覆盖。"""
    plan = [
        {
            "id": "VP-001",
            "source_task_ids": ["task-2"],
            "covers_paths": ["frontend/src/"],
        }
    ]
    task_rows = [
        {"id": "task-2", "files_to_modify": ["backend/verification/x.py"]},
    ]

    result = _attach_covers_paths(plan, task_rows)

    assert result[0]["covers_paths"] == ["frontend/src"]


# ---------------------------------------------------------------------------
# 3. 推导不出 → 持久化前拒绝
# ---------------------------------------------------------------------------


def test_generation_rejects_before_persist_when_undeducible(tmp_path):
    """作者没声明、任务也派生不出 → 抛错，且计划**不落盘**。"""
    agent, plan_dir = _make_agent(
        tmp_path,
        _llm_vp(source_task_ids=["task-2"]),
        tasks={"tasks": [{
            "id": "task-2", "title": "任务", "files_to_modify": [],
        }]},
    )

    with pytest.raises(CoversPathsContractError) as excinfo:
        agent.generate_verification_plan(retry_llm=1)

    assert excinfo.value.reason == "covers_missing", excinfo.value
    assert "VP-001" in str(excinfo.value), excinfo.value
    assert not (plan_dir / "verification_plan.json").exists(), (
        "拒绝落盘的计划不许在盘上留一份"
    )


def test_generation_persists_a_fully_scoped_plan(tmp_path):
    """推导得出范围 → 计划正常落盘（拒绝不是"一律不落盘"）。"""
    agent, plan_dir = _make_agent(
        tmp_path,
        _llm_vp(source_task_ids=["task-2"]),
        tasks={"tasks": [{
            "id": "task-2",
            "title": "任务",
            "files_to_modify": ["backend/verification/orchestrator.py"],
        }]},
    )

    plan = agent.generate_verification_plan(retry_llm=1)

    assert plan["verification_points"][0]["covers_paths"] == [
        "backend/verification/orchestrator.py",
    ]
    persisted = json.loads(
        (plan_dir / "verification_plan.json").read_text(encoding="utf-8")
    )
    assert persisted["verification_points"][0]["covers_paths"] == [
        "backend/verification/orchestrator.py",
    ]


# ---------------------------------------------------------------------------
# 4. 文本推断只填空值
# ---------------------------------------------------------------------------


def test_fill_covers_paths_from_text_fills_empty_only(tmp_path):
    """已有非空范围不被覆盖；空范围被文本里点名的路径补上。"""
    repo = tmp_path / "repo"
    (repo / "backend" / "harness").mkdir(parents=True)
    (repo / "backend" / "harness" / "mcode.py").write_text(
        "x", encoding="utf-8",
    )
    plan_dir = tmp_path / "plan"
    plan_dir.mkdir()

    points: List[Dict[str, Any]] = [
        {
            "id": "VP-001",
            "expected_result": "检查 backend/harness/mcode.py 的接线",
            "covers_paths": [],
        },
        {
            "id": "VP-002",
            "expected_result": "检查 backend/harness/mcode.py 的接线",
        },
        {
            "id": "VP-003",
            "expected_result": "检查 backend/harness/mcode.py 的接线",
            "covers_paths": ["frontend/src"],
        },
    ]

    written = _fill_covers_paths_from_text(
        points, plan_dir, project_dir=repo,
    )

    assert written == 2, written
    assert points[0]["covers_paths"] == ["backend/harness/mcode.py"]
    assert points[1]["covers_paths"] == ["backend/harness/mcode.py"]
    # 已有非空范围：文本推断不碰它。
    assert points[2]["covers_paths"] == ["frontend/src"]


# ---------------------------------------------------------------------------
# 5. 边界：畸形输入安全报错 / 越界路径判为非法
# ---------------------------------------------------------------------------


def test_malformed_covers_shape_is_reported_not_ignored():
    """形状认不出来的 ``covers_paths`` 是**报错**，不是"当成没声明"。"""
    with pytest.raises(CoversPathsContractError) as excinfo:
        _authored_covers_paths({"backend": "verification"}, strict=True)

    assert excinfo.value.reason == "covers_missing", excinfo.value


def test_out_of_tree_prefix_is_rejected():
    """绝对路径 / ``..`` 越界路径判为非法（不是范围）。"""
    with pytest.raises(CoversPathsContractError):
        _authored_covers_paths(["/etc/passwd"], strict=True)

    with pytest.raises(CoversPathsContractError):
        _authored_covers_paths(["../outside/tree"], strict=True)


def test_legal_prefix_survives_the_strict_check():
    """项目树内的真实文件路径不受严格检查影响（默认树根 = 本仓）。"""
    assert _authored_covers_paths(
        ["backend/verification_agent.py", "backend/prompts.py"], strict=True,
    ) == ["backend/verification_agent.py", "backend/prompts.py"]


# ---------------------------------------------------------------------------
# 6. 边界：声明的范围指向树内**不存在**的路径
# ---------------------------------------------------------------------------


def test_authored_covers_pointing_at_a_missing_path_is_refused(tmp_path):
    """声明的范围指向树内不存在的路径 → 判非法（不再放宽成祖先目录）。

    2026-12-28：``covers_paths`` 只接受具体文件 —— 旧口径「降级到最近已存在
    的祖先目录」只会产出一条目录范围，随该口径一起拆掉。树里**认识**这个
    区域（``backend/`` 在），所以"这条路径在不在树里"答得出来：不在 →
    fail closed。
    """
    repo = tmp_path / "repo"
    (repo / "backend" / "harness").mkdir(parents=True)

    with pytest.raises(CoversPathsContractError) as excinfo:
        _authored_covers_paths(
            ["backend/definitely_not_a_dir_zzz"], strict=True, project_root=repo,
        )

    assert "definitely_not_a_dir_zzz" in str(excinfo.value), excinfo.value


def test_authored_covers_missing_path_is_refused_without_an_explicit_root():
    """调用方没给树根 → 用本模块所在的项目根，判非法照旧成立。

    兜底树根取自模块自身的位置（进程就跑在这棵树上），不是"当前工作目录"
    —— 后者可能是任何地方。
    """
    with pytest.raises(CoversPathsContractError) as excinfo:
        _authored_covers_paths(
            ["backend/definitely_not_a_dir_zzz"], strict=True,
        )

    assert "definitely_not_a_dir_zzz" in str(excinfo.value), excinfo.value


def test_authored_covers_in_an_unknown_area_is_not_judged(tmp_path):
    """树里**没有**这个区域 → 生成期答不出"路径在不在" → 不判非法。

    说一条路径"不存在"要有依据：依据是树。树里连 ``frontend/`` 都没有，
    那么"``frontend/src`` 在不在树里"这个问题就没有答案 —— 那个区域可能
    正是这次要新建的模块，替树猜它不存在等于卡掉一份正常的计划。

    读侧不依赖这条宽松：范围只要不在树里，读侧就 fail closed（拒绝复用，
    原因读得出）—— 见 ``test_covers_fail_closed_vloop_fixes.py``。
    """
    repo = tmp_path / "repo"
    (repo / "backend").mkdir(parents=True)

    assert _authored_covers_paths(
        ["frontend/src"], strict=True, project_root=repo,
    ) == ["frontend/src"]


def test_authored_covers_at_the_repository_root_is_kept_as_authored(tmp_path):
    """仓库**根**下的文件没有祖先目录可降级 → 原样保留（不判非法）。

    仓库根不是一条范围（没有前缀的条目匹配不上任何路径），所以顶层文件
    没有"就近放宽"的地方可去 —— 答不出"它该落在哪"，就不替它猜。
    """
    repo = tmp_path / "repo"
    (repo / "backend").mkdir(parents=True)

    assert _authored_covers_paths(
        ["README.md"], strict=True, project_root=repo,
    ) == ["README.md"]


def test_authored_covers_still_refused_when_no_ancestor_directory_exists(tmp_path):
    """连祖先**目录**都不存在、而区域又是"已知"的 → 仍然判非法。

    降级需要一条能落脚的祖先目录。没有它就答不出"这条范围该落在哪"，
    于是保留原来的判定（fail closed）：区域已知却答不出路径在不在树里，
    那是计划缺陷，不该被悄悄放宽成别的东西。
    """
    repo = tmp_path / "repo"
    repo.mkdir()
    # ``backend`` 在树里，但它**不是目录** —— 踩不到"祖先目录"这一条。
    (repo / "backend").write_text("x", encoding="utf-8")

    with pytest.raises(CoversPathsContractError) as excinfo:
        _authored_covers_paths(
            ["backend/never_created.py"], strict=True, project_root=repo,
        )

    assert "never_created.py" in str(excinfo.value), excinfo.value


def test_generation_refuses_a_missing_covers_path_instead_of_widening(tmp_path):
    """作者声明了不存在的路径 → 生成被拒、计划不落盘（不再放宽成目录）。

    2026-12-28：旧口径把它降级成祖先目录后落盘；「只接受具体文件」之后
    没有可以落脚的目录，只能 fail closed。
    """
    agent, plan_dir = _make_agent(
        tmp_path, _llm_vp(covers_paths=["backend/definitely_not_a_dir_zzz"]),
        project_files=("backend/harness/mcode.py",),
    )

    with pytest.raises(CoversPathsContractError) as excinfo:
        agent.generate_verification_plan(retry_llm=1)

    assert "definitely_not_a_dir_zzz" in str(excinfo.value), excinfo.value
    assert not (plan_dir / "verification_plan.json").exists(), (
        "被拒的计划不许落盘"
    )
