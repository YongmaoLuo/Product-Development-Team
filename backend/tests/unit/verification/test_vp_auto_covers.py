"""VP 生成 / 复用 / 增量时自动补 ``covers_paths``（2026-12-19）。

背景
----
``verification_round_scope.may_reuse`` 的判据 2 要求 VP 有非空
``covers_paths``；没有 → 该 VP 每轮重跑。生成路径上 ``_attach_covers_paths``
只认「作者声明」或「``source_task_ids`` → ``files_to_modify`` 派生」，且
``create_empty=True`` 让每条 VP 都带键（可能是 ``[]``）—— 于是作者没声明、
任务也派生不出的 VP 永远没有范围，每轮全量重跑。

本文件钉住生成期 / 复用期 / 增量新增 VP 的自动补范围口径：

1. 缺键**或值为空**的 VP 从文本里明确命名、能在 repo 布局里唯一解析的路径
   推断 ``covers_paths``（生成路径落盘）；
2. 已有**非空** ``covers_paths`` 不被覆盖；
3. 生成期「空列表可补」与 存量回填口径「已有键（含空列表）不动」是
   两个口径（``fill_empty`` 开关）；
4. delta 新增的 VP 也会被补，并随增量落盘持久化；
5. 拿不到 repo 布局（无 project_dir / 无 ``.git`` / 布局为空）→ 生成端
   **拒绝落盘**（fail closed：抛 ``CoversPathsContractError``，原因
   ``covers_missing``，计划不落盘）—— 生成端不再写出 ``covers_paths: []``
   的验证点（2026-12-20 缺陷 3）。
"""

from __future__ import annotations

import copy
import json
import sys
from pathlib import Path
from typing import Any, Dict, List
from unittest.mock import Mock

import pytest

_BACKEND_DIR = Path(__file__).resolve().parents[3]
_REPO_ROOT = _BACKEND_DIR.parent
for _entry in (_BACKEND_DIR, _REPO_ROOT):
    if str(_entry) not in sys.path:
        sys.path.insert(0, str(_entry))

from verification_scope_backfill import (  # noqa: E402
    backfill_plan_covers,
    infer_plan_covers,
)

pytestmark = pytest.mark.unit


# ---------------------------------------------------------------------------
# helpers
# ---------------------------------------------------------------------------


def _touch(root: Path, rel: str) -> Path:
    path = root / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("x", encoding="utf-8")
    return path


def _llm_vp(**extra: Any) -> Dict[str, Any]:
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


def _make_generate_agent(
    tmp_path: Path,
    vp: Dict[str, Any],
    *,
    tasks: Any = None,
    project_files: tuple[str, ...] = (),
):
    """造一个只够跑 Phase-1 生成的 agent。

    ``project_dir`` 默认是空目录（用于无布局用例）；需要布局时用
    ``tasks`` 指向另一棵有文件的树，或直接写 ``project_files``。
    """
    from verification_agent import VerificationAgent

    plan_dir = tmp_path / "plan"
    plan_dir.mkdir(parents=True, exist_ok=True)
    project_dir = tmp_path / "project"
    project_dir.mkdir(parents=True, exist_ok=True)
    for rel in project_files:
        _touch(project_dir, rel)
    if tasks is not None:
        (plan_dir / "tasks.json").write_text(
            json.dumps(tasks, ensure_ascii=False), encoding="utf-8",
        )

    tool = Mock()
    tool.query_json.return_value = {"verification_points": [copy.deepcopy(vp)]}
    agent = VerificationAgent(
        plan_dir=plan_dir, project_dir=project_dir, coding_tool=tool,
    )
    return agent, plan_dir, project_dir


# ---------------------------------------------------------------------------
# 1. 生成路径：缺 / 空 covers_paths 自动从文本明确点名的路径补齐
# ---------------------------------------------------------------------------


def test_generated_vp_gets_covers_from_explicit_text_path(tmp_path):
    """生成路径：任务派生不出（create_empty 给了 []）→ 文本推断补上并落盘。

    repo 根来自 plan 的 ``tasks.json`` 里任务的 ``project_dir``（不是 agent
    的空 ``project_dir``）—— 验证 「plan 的 project_dir」这一来源。
    """
    repo = tmp_path / "repo"
    _touch(repo, "backend/harness/mcode.py")
    agent, plan_dir, _ = _make_generate_agent(
        tmp_path,
        _llm_vp(expected_result="检查 backend/harness/mcode.py 的 spawn 接线"),
        tasks={"tasks": [{
            "id": "T-1", "title": "x",
            "project_dir": str(repo),
            "files_to_modify": [],
        }]},
    )
    # agent 的 project_dir 是空的 —— 只有 tasks.json 的 project_dir 有布局。
    assert list((tmp_path / "project").iterdir()) == []

    plan = agent.generate_verification_plan(retry_llm=1)

    point = plan["verification_points"][0]
    assert point["covers_paths"] == ["backend/harness/mcode.py"]
    saved = json.loads(
        (plan_dir / "verification_plan.json").read_text(encoding="utf-8")
    )
    assert saved["verification_points"][0]["covers_paths"] == ["backend/harness/mcode.py"]


def test_generated_vp_with_unresolvable_text_is_rejected_before_persist(tmp_path):
    """文本里的路径解析不到 / 有歧义 → 推导不出范围 → 生成端拒绝落盘。

    2026-12-20（缺陷 3）起的新契约是 **fail closed**：生成端**不得**写出
    ``covers_paths: []`` 的验证点 —— 那样一条验证点永远没有范围，既不参与
    跨轮复用（读侧按"没有范围"处理），也看不出"为什么没复用"。作者声明、
    任务派生、文本推断三条来源都给不出范围时，在**持久化前**拒绝：抛
    :class:`CoversPathsContractError`（原因 ``covers_missing``，与读侧逐字
    一致），计划**不落盘**。

    旧契约断言的是"保持空列表并被持久化" —— 那正是新契约禁止的行为。
    """
    from verification_agent import CoversPathsContractError

    repo = tmp_path / "repo"
    _touch(repo, "pkg/a/README.md")
    _touch(repo, "pkg/b/README.md")
    agent, plan_dir, _ = _make_generate_agent(
        tmp_path,
        _llm_vp(expected_result="README.md 里的说明仍然正确"),
        tasks={"tasks": [{"id": "T-1", "title": "x", "project_dir": str(repo)}]},
    )

    with pytest.raises(CoversPathsContractError) as excinfo:
        agent.generate_verification_plan(retry_llm=1)

    # 原因标识与读侧同源：范围缺失在两侧是同一件事。
    assert excinfo.value.reason == "covers_missing", excinfo.value
    # 拒绝要指名道姓：调用方不必重走一遍计划就知道是谁缺范围。
    assert excinfo.value.vp_ids == ["VP-001"], excinfo.value
    # 拒绝 = 不落盘：盘上不许留一份"看起来能跑"的计划。
    assert not (plan_dir / "verification_plan.json").exists(), (
        "拒绝落盘的计划不许在盘上留一份"
    )


def test_generated_vp_existing_covers_not_overwritten(tmp_path):
    """已有非空 covers_paths 不被文本推断覆盖（作者声明优先）。"""
    agent, _plan_dir, _ = _make_generate_agent(
        tmp_path,
        _llm_vp(
            expected_result="backend/harness/mcode.py 的行为",
            covers_paths=["frontend/src/"],
        ),
        project_files=("backend/harness/mcode.py",),
    )

    plan = agent.generate_verification_plan(retry_llm=1)

    assert plan["verification_points"][0]["covers_paths"] == ["frontend/src"]


# ---------------------------------------------------------------------------
# 2. 生成期「空列表可补」与 存量回填口径「已有键一律不动」的区别
# ---------------------------------------------------------------------------


def _plan_with_empty_and_missing():
    return {
        "verification_points": [
            {
                "id": "VP-1",
                "title": "空列表可补",
                "expected_result": "backend/harness/mcode.py 的行为",
                "covers_paths": [],
            },
            {
                "id": "VP-2",
                "title": "缺键可补",
                "expected_result": "backend/harness/mcode.py 的行为",
            },
            {
                "id": "VP-3",
                "title": "已有非空不动",
                "expected_result": "backend/harness/mcode.py 的行为",
                "covers_paths": ["frontend/src"],
            },
        ]
    }


def test_fill_empty_switch_distinguishes_generation_from_stock_backfill():
    """默认（存量回填）：已有键含 [] 不动；fill_empty=True：空列表也补。"""
    layout = ["backend/harness/mcode.py"]

    stock = _plan_with_empty_and_missing()
    stock_written = backfill_plan_covers(stock, layout)
    stock_vps = {vp["id"]: vp for vp in stock["verification_points"]}
    assert set(stock_written) == {"VP-2"}
    assert stock_vps["VP-1"]["covers_paths"] == []
    assert stock_vps["VP-2"]["covers_paths"] == ["backend/harness/mcode.py"]
    assert stock_vps["VP-3"]["covers_paths"] == ["frontend/src"]

    # infer_plan_covers 的默认口径也不把已有空列表的 VP 列进来。
    assert set(infer_plan_covers(
        _plan_with_empty_and_missing(), layout,
    )) == {"VP-2"}

    generation = _plan_with_empty_and_missing()
    generation_written = backfill_plan_covers(
        generation, layout, fill_empty=True,
    )
    generation_vps = {vp["id"]: vp for vp in generation["verification_points"]}
    assert set(generation_written) == {"VP-1", "VP-2"}
    assert generation_vps["VP-1"]["covers_paths"] == ["backend/harness/mcode.py"]
    assert generation_vps["VP-2"]["covers_paths"] == ["backend/harness/mcode.py"]
    # 已有非空仍然不动。
    assert generation_vps["VP-3"]["covers_paths"] == ["frontend/src"]


# ---------------------------------------------------------------------------
# 3. 复用路径：磁盘计划装载时补缺 / 空
# ---------------------------------------------------------------------------


def test_reuse_path_fills_empty_covers_on_disk_plan(tmp_path):
    """复用路径：磁盘计划里 ``covers_paths: []`` 的 VP 也会被补上。"""
    from verification_agent import VerificationAgent

    repo = tmp_path / "repo"
    (repo / ".git").mkdir(parents=True)  # 用 .git 祖先解析 repo 根
    _touch(repo, "backend/harness/mcode.py")
    plan_dir = repo / "plans" / "p-1"
    plan_dir.mkdir(parents=True)
    disk_plan = {
        "verification_points": [
            _llm_vp(
                id="VP-001",
                expected_result="backend/harness/mcode.py 的行为",
                covers_paths=[],
            )
        ]
    }
    (plan_dir / "verification_plan.json").write_text(
        json.dumps(disk_plan, ensure_ascii=False), encoding="utf-8",
    )
    empty_project = tmp_path / "empty_project"
    empty_project.mkdir()
    agent = VerificationAgent(
        plan_dir=plan_dir, project_dir=empty_project, coding_tool=None,
    )

    plan = agent.generate_verification_plan(retry_llm=1)

    assert plan["verification_points"][0]["covers_paths"] == ["backend/harness/mcode.py"]


def test_reuse_path_fills_missing_covers_key(tmp_path):
    """复用路径：磁盘计划里**没有** ``covers_paths`` 键的 VP 也会被补上。

    用 ``tasks.json`` 任务的 ``project_dir`` 提供布局（区别于上面那条的
    ``.git`` 祖先来源）。
    """
    from verification_agent import VerificationAgent

    repo = tmp_path / "repo"
    _touch(repo, "backend/harness/mcode.py")
    plan_dir = tmp_path / "plan"
    plan_dir.mkdir()
    (plan_dir / "verification_plan.json").write_text(
        json.dumps({
            "verification_points": [
                _llm_vp(expected_result="backend/harness/mcode.py 的行为"),
            ]
        }, ensure_ascii=False),
        encoding="utf-8",
    )
    (plan_dir / "tasks.json").write_text(
        json.dumps({"tasks": [{
            "id": "T-1", "title": "t", "project_dir": str(repo),
        }]}),
        encoding="utf-8",
    )
    empty_project = tmp_path / "empty_project"
    empty_project.mkdir()
    agent = VerificationAgent(
        plan_dir=plan_dir, project_dir=empty_project, coding_tool=None,
    )

    plan = agent.generate_verification_plan(retry_llm=1)

    assert plan["verification_points"][0]["covers_paths"] == ["backend/harness/mcode.py"]


# ---------------------------------------------------------------------------
# 4. delta 新增 VP 也会被补，并随增量落盘持久化
# ---------------------------------------------------------------------------


class _FakeCodingTool:
    def __init__(self, payload: Dict[str, Any]) -> None:
        self.payload = payload
        self.calls: List[Dict[str, Any]] = []

    def query_json(self, prompt=None, system_instruction=None, scene=None, **kwargs):
        self.calls.append({"scene": scene, "prompt": prompt})
        return json.loads(json.dumps(self.payload))


def test_delta_added_vp_gets_covers_and_is_persisted(tmp_path):
    """复用路径上的增量新增 VP 也拿到 covers_paths，并随落盘持久化。

    同时钉住复用路径补出的范围在增量写回时一并落盘（``VP-001`` 的
    ``covers_paths: []`` 被补上 —— 走的是 fill_empty）。
    """
    from verification_agent import VerificationAgent

    plan_dir = tmp_path / "plan"
    plan_dir.mkdir()
    project_dir = tmp_path / "project"
    project_dir.mkdir()
    _touch(project_dir, "backend/harness/mcode.py")
    _touch(project_dir, "backend/routes/verification.py")

    def write_tasks(ids):
        (plan_dir / "tasks.json").write_text(
            json.dumps({"tasks": [{"id": i, "title": "t"} for i in ids]}),
            encoding="utf-8",
        )

    write_tasks(["T-1"])
    (plan_dir / "prd.json").write_text(
        json.dumps({"acceptance": ["验收标准 1"]}), encoding="utf-8",
    )
    (plan_dir / "verification_plan.json").write_text(
        json.dumps({
            "plan_id": "p-1",
            "verification_points": [
                _llm_vp(
                    id="VP-001",
                    title="老判据",
                    expected_result="backend/routes/verification.py 保持不变",
                    covers_paths=[],
                )
            ],
        }, ensure_ascii=False, indent=2),
        encoding="utf-8",
    )

    # 第 1 轮：只记基线（没有新增任务）。
    round1 = VerificationAgent(
        plan_dir=plan_dir, project_dir=project_dir,
        coding_tool=_FakeCodingTool({"add": [], "obsolete": []}),
    )
    round1._current_round = 1
    round1.persistence.start_round(1)
    round1.generate_verification_plan()

    # 第 2 轮：新增任务 → delta 评估加一条点名仓库路径的新 VP。
    write_tasks(["T-1", "repair-r1"])
    payload = {
        "add": [{
            "title": "新增判据",
            "verification_method": "code_review",
            "related_prd_criteria": "验收标准 1",
            "expected_result": "检查 backend/harness/mcode.py 的接线",
            # 2026-12-26：这是一次**纯新增**（``obsolete`` 为空），所以 reason
            # 必须点名它核对过的现有 VP —— VP-001 只覆盖
            # backend/routes/verification.py，验不到 backend/harness/mcode.py
            # 的接线。
            "reason": (
                "修复轮新增任务需要验证；"
                "VP-001 覆盖不到 backend/harness/mcode.py 的接线"
            ),
        }],
        "obsolete": [],
    }
    round2 = VerificationAgent(
        plan_dir=plan_dir, project_dir=project_dir,
        coding_tool=_FakeCodingTool(payload),
    )
    round2._current_round = 2
    round2.persistence.start_round(2)

    plan = round2.generate_verification_plan()

    by_id = {vp["id"]: vp for vp in plan["verification_points"]}
    assert by_id["VP-001"]["covers_paths"] == ["backend/routes/verification.py"]
    assert by_id["VP-002"]["covers_paths"] == ["backend/harness/mcode.py"]

    on_disk = json.loads(
        (plan_dir / "verification_plan.json").read_text(encoding="utf-8")
    )
    disk_by_id = {vp["id"]: vp for vp in on_disk["verification_points"]}
    assert disk_by_id["VP-001"]["covers_paths"] == ["backend/routes/verification.py"]
    assert disk_by_id["VP-002"]["covers_paths"] == ["backend/harness/mcode.py"]


# ---------------------------------------------------------------------------
# 5. 无 repo 布局 → 生成端拒绝落盘（fail closed）
# ---------------------------------------------------------------------------


def test_no_repo_layout_rejects_generation_before_persist(tmp_path):
    """没有任何仓库布局（空 project_dir / 无 .git / 无 project_dir）→ 推导不出
    范围 → 生成端拒绝落盘（fail closed）。

    旧契约是"不写范围，落一份带 ``covers_paths: []`` 的计划"；新契约下那份
    计划根本不许落盘 —— 生成端抛 :class:`CoversPathsContractError`（原因
    ``covers_missing``），盘上不留计划文件。

    注意与下面那条 **复用路径**的用例对照：复用路径不 strict，存量计划里
    没有 ``covers_paths`` 键就仍然没有键（存量不回填，见 PRD 决策点 5 ②）。
    """
    from verification_agent import CoversPathsContractError

    agent, plan_dir, _ = _make_generate_agent(
        tmp_path,
        _llm_vp(expected_result="backend/harness/mcode.py 的行为"),
    )

    with pytest.raises(CoversPathsContractError) as excinfo:
        agent.generate_verification_plan(retry_llm=1)

    assert excinfo.value.reason == "covers_missing", excinfo.value
    assert excinfo.value.vp_ids == ["VP-001"], excinfo.value
    assert not (plan_dir / "verification_plan.json").exists(), (
        "拒绝落盘的计划不许在盘上留一份"
    )


def test_no_repo_layout_writes_nothing_on_reuse(tmp_path):
    """复用路径：没有仓库布局 → 连 ``covers_paths`` 键都不新增。"""
    from verification_agent import VerificationAgent

    plan_dir = tmp_path / "plan"
    plan_dir.mkdir()
    (plan_dir / "verification_plan.json").write_text(
        json.dumps({
            "verification_points": [
                _llm_vp(expected_result="backend/harness/mcode.py 的行为"),
            ]
        }, ensure_ascii=False),
        encoding="utf-8",
    )
    empty_project = tmp_path / "empty_project"
    empty_project.mkdir()
    agent = VerificationAgent(
        plan_dir=plan_dir, project_dir=empty_project, coding_tool=None,
    )

    plan = agent.generate_verification_plan(retry_llm=1)

    assert "covers_paths" not in plan["verification_points"][0]
