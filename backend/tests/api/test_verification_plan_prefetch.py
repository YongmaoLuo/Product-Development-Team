"""提前生成机器验证计划（``verification_plan.json``）的对外契约。

背景
----
验证轮**开始时**才会生成的那份机器计划（``verification_plan.json``），现在可以
**提前**生成一次：跑起来的时候验证轮直接复用盘上那一份，不再临时问一次模型。

这个入口（``POST /api/tasks/{plan_id}/verification-plan/generate``）走的是**与
验证轮完全相同**的那条生成路径（``VerificationAgent.generate_verification_plan()``
→ ``_persist_verification_plan``），所以机器计划的形状、护栏、范围
（``covers_paths``）都不是这个入口定的 —— 它只把「什么时候问模型」从轮次开始
挪到轮次之前。

钉住的东西
----------
* 门 1（产物门）：目录里没有 ``tasks.json`` → 409 ``artifact_conflict``；
* 门 2（来源门）：目录里已有计划书 → 409 ``verification_plan_reviewed``；
* 门 3（PRD 审核门）：审核面有没解决的决策点 → 409 ``prd_review_incomplete``；
* 门 4（既有机器计划门）：盘上已有机器计划 → 409 ``verification_plan_exists``，
  **一个字节都不许被覆盖**；``force=true`` 才重新生成；
* 门 5（工作树门）：计划没有关联的 checkout → 400 ``missing_project_dir``；
* 门 5b（**显式**的 checkout）：请求体里给了 ``project_dir`` → 就用那棵，
  且**优先于** ``plan_execution.project_dir``（库里那一列只在 start 时才写入，
  所以「任务刚生成完、还没 start 过」的 plan 只能靠它）；相对路径或不存在的
  绝对路径 → 400 ``invalid_project_dir``；
* 成功路径：机器计划落盘、每条验证点都带**非空** ``covers_paths``（任务声明了
  ``files_to_modify`` 时）、**相位推进**（仍停在 ``tasks_generation`` 的开发分支
  计划推进到 ``verification_generation``；停在别的相位的计划相位不变）、任务清单
  一个字节都没动；
* 验证轮复用：预取之后，验证轮起跑时的那次 ``generate_verification_plan()``
  **不再问模型**（复用盘上那一份）。

测试数据
--------
模型是替身（``server.create_coding_tool`` 被换成脚本化工具），所以本文件不碰
任何 provider，也不联网；所有产物都落在 pytest 的临时目录里。
"""

from __future__ import annotations

import json
import sys
from pathlib import Path
from typing import Any, Dict, List, Optional

import pytest
from fastapi.testclient import TestClient

_BACKEND_DIR = Path(__file__).resolve().parent.parent.parent
if str(_BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(_BACKEND_DIR))

import server  # noqa: E402
from server import app  # noqa: E402

client = TestClient(app)

#: 开发分支的产物：任务清单（相对名）。
TASKS = "tasks.json"
#: 验证分支的产物：计划书（相对名）。
PLAN_DOC = "verification-plan.md"
#: 机器计划：验证轮真正消费的那一份（相对名）。
MACHINE_PLAN = "verification_plan.json"
#: PRD 审核面（相对名）。
PRD_REVIEW = "review.json"
#: 开发分支的相位。
DEV_PHASE = "queued"
#: 开发分支的相位 —— 任务清单刚生成出来、机器验证计划还没生成。
TASKS_GENERATION_PHASE = "tasks_generation"
#: 机器验证计划落盘之后，开发分支计划推进到的相位。
VERIFICATION_GENERATION_PHASE = "verification_generation"

#: 端点路径（相对名）。
PREFETCH = "/api/tasks/{plan_id}/verification-plan/generate"


# ---------------------------------------------------------------------------
# 脚本化的模型替身
# ---------------------------------------------------------------------------


class _ScriptedTool:
    """生成工具的替身：每次被问都返回同一份机器计划。

    ``calls`` 记下它被问过几次 —— 「验证轮复用盘上那一份」就是靠它证明的：
    复用路径上一次都不许再问模型。
    """

    def __init__(self, plan: Optional[Dict[str, Any]] = None) -> None:
        self.plan = plan if plan is not None else _default_plan()
        self.calls: List[Dict[str, Any]] = []

    def query_json(self, prompt: str, system_instruction: str = "", **kwargs):
        self.calls.append(
            {"prompt": prompt, "system_instruction": system_instruction}
        )
        return json.loads(json.dumps(self.plan))

    # The rest of the tool surface the agent touches.  Each one refuses
    # loudly rather than answering something plausible — a silent stub
    # would let a test pass for the wrong reason.
    def __getattr__(self, name: str):  # pragma: no cover - defensive
        raise AssertionError(
            "the scripted tool was asked for %r, which this test does not "
            "expect" % name
        )


def _default_plan() -> Dict[str, Any]:
    """一份机器计划：一条验证点，**没有**自己声明范围。

    范围由框架从任务声明派生（``source_task_ids`` → ``files_to_modify``），
    所以这份计划正是「模型没声明范围」的那一种 —— 它证明派生那条路是通的。
    """
    return {
        "verification_points": [
            {
                "id": "VP-001",
                "title": "验证点",
                "related_prd_criteria": "验收标准",
                "source_task_ids": ["1"],
                "verification_method": "code_review",
                "verification_phase": 1,
                "priority": "high",
                "expected_result": "验证通过",
            }
        ]
    }


def _raiser(exc: BaseException):
    """一个「每次被问都抛这个异常」的替身函数。"""

    def _query_json(*args: Any, **kwargs: Any):
        raise exc

    return _query_json


# ---------------------------------------------------------------------------
# 一个开发分支的计划
# ---------------------------------------------------------------------------


class _DevPlan:
    """一个开发分支的计划：任务清单 + 一棵关联的 checkout。

    ``project_dir`` 为 ``None`` 表示这个计划**没有**关联的 checkout —— 那正是
    「任务刚生成完、还没 start 过」的 plan 的样子（``plan_execution`` 那一列
    只在 ``/api/execution/{id}/start`` 时才写入）。
    """

    def __init__(
        self,
        plan_id: str,
        plan_dir: Path,
        project_dir: Optional[Path],
        tool: _ScriptedTool,
    ) -> None:
        self.plan_id = plan_id
        self.plan_dir = plan_dir
        self.project_dir = project_dir
        self.tool = tool


def _write_tasks(plan_dir: Path, files: Optional[List[str]] = None) -> None:
    """写一份开发任务清单（``{"tasks": [...]}`` 载荷）。"""
    payload = {
        "tasks": [
            {
                "id": "1",
                "title": "改一处",
                "files_to_modify": list(
                    files if files is not None
                    else ["backend/verification/orchestrator.py"]
                ),
            }
        ]
    }
    (plan_dir / TASKS).write_text(
        json.dumps(payload), encoding="utf-8",
    )


def _write_plan_state(plan_dir: Path, phase: str) -> None:
    """写一份 ``plan_state.json``，把计划直接放在某个相位上。

    这一步不是装饰：``plan_routing`` 行是由**第一次真正的写**建出来的
    （构造 ``PlanState`` 不再写），``plan_sqlite_seeder`` 用这份文件把行建
    出来。没有它，行不存在，相位就只能靠产物推断（``tasks.json`` → queued）。
    """
    (plan_dir / "plan_state.json").write_text(
        json.dumps({
            "plan_id": plan_dir.name,
            "current_phase": phase,
            "completed_phases": [],
            "review_rounds": {"prd": 0, "arch": 0, "test": 0},
            "flags": {"arch_enabled": False, "test_enabled": False},
        }),
        encoding="utf-8",
    )


@pytest.fixture
def dev_plan(tmp_path: Path, plan_sqlite_seeder, monkeypatch) -> _DevPlan:
    """一个开发分支的计划：任务清单在盘上，checkout 关联好了，模型是替身。

    目录名故意不带日期前缀：``classify_plan`` 只把 ``YYYYMMDD-*`` 认成历史
    归档计划，带日期就意味着这个计划在列表里是「archived」。
    """
    plan_id = "prefetch-verification-plan-1"
    plan_dir = server.PLANS_DIR / plan_id
    plan_dir.mkdir(parents=True, exist_ok=True)
    _write_tasks(plan_dir)

    project_dir = tmp_path / "checkout"
    project_dir.mkdir(exist_ok=True)

    plan_sqlite_seeder(
        plan_dir,
        plan_id,
        phase=DEV_PHASE,
        project_dir=str(project_dir),
    )

    tool = _ScriptedTool()
    monkeypatch.setattr(server, "create_coding_tool", lambda *a, **k: tool)

    return _DevPlan(plan_id, plan_dir, project_dir, tool)


@pytest.fixture
def dev_plan_without_checkout(
    tmp_path: Path, plan_sqlite_seeder, monkeypatch
) -> _DevPlan:
    """一个开发分支的计划：任务清单在盘上，但**没有**关联的 checkout。

    这正是「任务刚生成完、还没 start 过」的 plan 的样子 ——
    ``plan_execution.project_dir`` 那一列只在 ``/api/execution/{id}/start``
    （带 project_dir）时写入，所以那样的 plan 那一列是空的。

    worktree 已经拉好了、只是还没 start —— 提前生成机器计划对这样的 plan 恰恰
    最有用，而它只能靠请求体里**显式**指一棵。
    """
    plan_id = "prefetch-verification-plan-no-checkout"
    plan_dir = server.PLANS_DIR / plan_id
    plan_dir.mkdir(parents=True, exist_ok=True)
    _write_tasks(plan_dir)

    plan_sqlite_seeder(plan_dir, plan_id, phase=DEV_PHASE)

    tool = _ScriptedTool()
    monkeypatch.setattr(server, "create_coding_tool", lambda *a, **k: tool)

    return _DevPlan(plan_id, plan_dir, None, tool)


@pytest.fixture
def dev_plan_at_tasks_generation(
    tmp_path: Path, plan_sqlite_seeder, monkeypatch
) -> _DevPlan:
    """一个**停在** ``tasks_generation`` 的开发分支计划。

    这是「任务清单刚生成出来、机器验证计划还没生成」那条路上的计划 —— 预取
    成功之后，它要推进到 ``verification_generation``。

    plan_id 故意与 ``dev_plan`` 那个不同：``plan_routing`` 的键是目录名，
    同名目录会复用上一次写下的 ``current_phase``。
    """
    plan_id = "prefetch-verification-generation-plan-1"
    plan_dir = server.PLANS_DIR / plan_id
    plan_dir.mkdir(parents=True, exist_ok=True)
    _write_tasks(plan_dir)
    _write_plan_state(plan_dir, TASKS_GENERATION_PHASE)

    project_dir = tmp_path / "checkout-generation"
    project_dir.mkdir(exist_ok=True)

    plan_sqlite_seeder(
        plan_dir,
        plan_id,
        phase=TASKS_GENERATION_PHASE,
        project_dir=str(project_dir),
    )

    tool = _ScriptedTool()
    monkeypatch.setattr(server, "create_coding_tool", lambda *a, **k: tool)

    return _DevPlan(plan_id, plan_dir, project_dir, tool)


def _record_cwd(
    monkeypatch: pytest.MonkeyPatch, tool: _ScriptedTool
) -> List[Optional[str]]:
    """把 ``create_coding_tool`` 换成会记下 ``cwd`` 的替身。

    记 ``cwd`` 是「真的用了这棵树」的**唯一**证据：请求体里带了一个目录，
    不等于那个目录被用上了 —— 门 5 有可能读的是库里那一列，或者读的是别处。
    """
    seen: List[Optional[str]] = []

    def _fake_create_coding_tool(*args: Any, **kwargs: Any):
        cwd = kwargs.get("cwd")
        if cwd is None and args:
            cwd = args[0]
        seen.append(cwd)
        return tool

    monkeypatch.setattr(server, "create_coding_tool", _fake_create_coding_tool)
    return seen


def _prefetch(plan: _DevPlan, **body: Any):
    """调用预取端点。"""
    return client.post(PREFETCH.format(plan_id=plan.plan_id), json=body or None)


def _phase_of(plan_dir: Path) -> Optional[str]:
    """计划当前的阶段（走生产读路径）。"""
    from plan_state import PlanState

    return PlanState(plan_dir).get_current_phase()


# ---------------------------------------------------------------------------
# 1) 门 1：产物门
# ---------------------------------------------------------------------------


def test_prefetch_refuses_a_plan_without_tasks(dev_plan: _DevPlan) -> None:
    """目录里没有 ``tasks.json`` → 409 ``artifact_conflict``。

    这个入口服务的是**开发分支**：纯验证分支的机器计划是计划书的翻译产物，
    归计划书审核那条路管。
    """
    (dev_plan.plan_dir / TASKS).unlink()

    resp = _prefetch(dev_plan)

    assert resp.status_code == 409, resp.text
    body = resp.json()
    assert body["error"] == "artifact_conflict", body
    assert not dev_plan.tool.calls, (
        "产物门在问模型之前就拒了这条请求；模型被问了 %d 次"
        % len(dev_plan.tool.calls)
    )
    assert not (dev_plan.plan_dir / MACHINE_PLAN).exists(), (
        "被拒绝的请求不许在盘上留下机器计划"
    )


# ---------------------------------------------------------------------------
# 2) 门 2：来源门
# ---------------------------------------------------------------------------


def test_prefetch_refuses_a_plan_that_has_a_reviewed_plan_doc(
    dev_plan: _DevPlan,
) -> None:
    """目录里已有计划书 → 409 ``verification_plan_reviewed``。

    那时机器计划的真源是**计划书**（机器计划是它的派生物），不是模型的产物。
    这里再生成一份模型计划，验证轮起跑时会因「与计划书不等价」被拒 ——
    那是一次白花的模型调用。
    """
    (dev_plan.plan_dir / PLAN_DOC).write_text("# 计划书\n", encoding="utf-8")

    resp = _prefetch(dev_plan)

    assert resp.status_code == 409, resp.text
    body = resp.json()
    assert body["error"] == "verification_plan_reviewed", body
    assert not dev_plan.tool.calls, (
        "来源门在问模型之前就拒了这条请求；模型被问了 %d 次"
        % len(dev_plan.tool.calls)
    )


# ---------------------------------------------------------------------------
# 3) 门 3：PRD 审核门
# ---------------------------------------------------------------------------


def test_prefetch_refuses_a_plan_with_unresolved_prd_review(
    dev_plan: _DevPlan,
) -> None:
    """PRD 审核面有没解决的决策点 → 409 ``prd_review_incomplete``。

    口径与既有计划书生成入口**同一份实现**（``accepted`` 或 ``skipped`` 才算
    已解决），所以两个入口对同一条 plan 给出同一个答案。
    """
    (dev_plan.plan_dir / PRD_REVIEW).write_text(
        json.dumps({"items": [{"index": 0, "status": "pending"}]}),
        encoding="utf-8",
    )

    resp = _prefetch(dev_plan)

    assert resp.status_code == 409, resp.text
    body = resp.json()
    assert body["error"] == "prd_review_incomplete", body
    assert body["pending"] == [0], body
    assert body["review_readable"] is True, body
    assert not dev_plan.tool.calls, (
        "PRD 门在问模型之前就拒了这条请求；模型被问了 %d 次"
        % len(dev_plan.tool.calls)
    )


def test_prefetch_accepts_a_resolved_prd_review(dev_plan: _DevPlan) -> None:
    """审核面都审完了（``accepted`` / ``skipped``）→ 放行。

    这是门 3 的另一半：门认的是「还有没有没解决的」，不是「有没有审核面」。
    """
    (dev_plan.plan_dir / PRD_REVIEW).write_text(
        json.dumps(
            {
                "items": [
                    {"index": 0, "status": "accepted"},
                    {"index": 1, "status": "skipped"},
                ]
            }
        ),
        encoding="utf-8",
    )

    resp = _prefetch(dev_plan)

    assert resp.status_code == 200, resp.text


# ---------------------------------------------------------------------------
# 4) 门 4：既有机器计划不许被静默覆盖
# ---------------------------------------------------------------------------


def test_prefetch_refuses_to_overwrite_an_existing_machine_plan(
    dev_plan: _DevPlan,
) -> None:
    """盘上已有机器计划 → 409 ``verification_plan_exists``，一个字节都不许动。

    静默覆盖会让「验证轮正在跑的那份」与「下一轮读到的那份」变成两个不同的
    验证对象，而没有人被问过。
    """
    machine_plan_path = dev_plan.plan_dir / MACHINE_PLAN
    machine_plan_path.write_text(
        json.dumps({"verification_points": [{"id": "VP-OLD"}]}),
        encoding="utf-8",
    )
    before = machine_plan_path.read_bytes()

    resp = _prefetch(dev_plan)

    assert resp.status_code == 409, resp.text
    body = resp.json()
    assert body["error"] == "verification_plan_exists", body
    assert body["verification_plan_path"] == MACHINE_PLAN, body
    assert machine_plan_path.read_bytes() == before, (
        "被拒绝时盘上那份机器计划一个字节都不许被改"
    )
    assert not dev_plan.tool.calls, (
        "既有计划门在问模型之前就拒了这条请求；模型被问了 %d 次"
        % len(dev_plan.tool.calls)
    )


def test_prefetch_with_force_regenerates_the_machine_plan(
    dev_plan: _DevPlan,
) -> None:
    """``force=true`` → 显式重新生成，盘上那份被换成新的一份。

    force 是**显式**的：调用方说了「我要重新生成」，所以覆盖不是静默的。
    """
    machine_plan_path = dev_plan.plan_dir / MACHINE_PLAN
    machine_plan_path.write_text(
        json.dumps({"verification_points": [{"id": "VP-OLD"}]}),
        encoding="utf-8",
    )

    resp = _prefetch(dev_plan, force=True)

    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["verification_point_ids"] == ["VP-001"], body
    persisted = json.loads(machine_plan_path.read_text(encoding="utf-8"))
    assert [
        vp["id"] for vp in persisted["verification_points"]
    ] == ["VP-001"], persisted


# ---------------------------------------------------------------------------
# 5) 门 5：工作树门
# ---------------------------------------------------------------------------


def test_prefetch_refuses_a_plan_without_a_checkout(
    dev_plan: _DevPlan, monkeypatch: pytest.MonkeyPatch
) -> None:
    """计划没有关联的 checkout → 400 ``missing_project_dir``。

    与验证轮自己那道门**同一个答案**：生成计划要读的那棵树，验证轮也要读。
    """
    monkeypatch.setattr(server, "_get_project_dir", lambda plan_id: None)

    resp = _prefetch(dev_plan)

    assert resp.status_code == 400, resp.text
    body = resp.json()
    assert body["error"] == "missing_project_dir", body
    assert not dev_plan.tool.calls, (
        "工作树门在问模型之前就拒了这条请求；模型被问了 %d 次"
        % len(dev_plan.tool.calls)
    )


# ---------------------------------------------------------------------------
# 5b) 门 5：显式给的 project_dir
# ---------------------------------------------------------------------------


def test_prefetch_uses_an_explicitly_given_project_dir(
    dev_plan_without_checkout: _DevPlan,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """显式给了 ``project_dir`` → 就用那棵树，机器计划落盘。

    这是「任务刚生成完、还没 start 过」的 plan 唯一的用法：
    ``plan_execution.project_dir`` 那一列是空的，但 worktree 已经拉好了 ——
    调用方说「就用这棵」。

    断言的是**用的到底是哪棵树**（记下 ``create_coding_tool`` 拿到的 ``cwd``），
    不是「请求体里带了一个目录」。
    """
    assert server._get_project_dir(
        dev_plan_without_checkout.plan_id
    ) is None, (
        "这个用例的前提就是「计划没有关联的 checkout」"
    )

    checkout = tmp_path / "explicit-checkout"
    checkout.mkdir()
    seen = _record_cwd(monkeypatch, dev_plan_without_checkout.tool)

    resp = _prefetch(dev_plan_without_checkout, project_dir=str(checkout))

    assert resp.status_code == 200, resp.text
    assert (dev_plan_without_checkout.plan_dir / MACHINE_PLAN).exists(), (
        "机器计划必须落盘"
    )
    assert dev_plan_without_checkout.tool.calls, "模型被问过了"
    assert len(seen) == 1, "生成工具必须只被造出来一次；实际 %d 次" % len(seen)
    assert Path(seen[0]) == Path(checkout).resolve(), (
        "必须用的是显式给的那棵树；实际用的是 %r" % (seen[0],)
    )
    # 这个端点的响应刻意不泄露本机绝对路径。
    for literal in (str(checkout), str(Path(checkout).resolve())):
        assert literal not in resp.text, (
            "载荷里不许出现绝对路径 %s；实际响应：%s" % (literal, resp.text)
        )


def test_prefetch_prefers_the_explicit_project_dir_over_the_recorded_one(
    dev_plan: _DevPlan,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """显式给的**优先于** ``plan_execution.project_dir``。

    ``dev_plan`` 那一列**有**值，而请求体指的是另一棵树 —— 用的是请求体指的
    那棵：调用方说了「就用这棵」，它比库里记着的那棵更近。
    """
    assert server._get_project_dir(dev_plan.plan_id) is not None, (
        "这个用例的前提就是「库里记着一棵 checkout」"
    )

    other = tmp_path / "other-checkout"
    other.mkdir()
    seen = _record_cwd(monkeypatch, dev_plan.tool)

    resp = _prefetch(dev_plan, project_dir=str(other))

    assert resp.status_code == 200, resp.text
    assert len(seen) == 1, "生成工具必须只被造出来一次；实际 %d 次" % len(seen)
    assert Path(seen[0]) == Path(other).resolve(), (
        "显式给的必须赢过库里那一列；实际用的是 %r" % (seen[0],)
    )
    assert Path(seen[0]) != Path(dev_plan.project_dir).resolve(), (
        "不能退回库里那一棵"
    )


def test_prefetch_refuses_a_relative_project_dir(dev_plan: _DevPlan) -> None:
    """相对路径 → 400 ``invalid_project_dir``。

    相对路径会在 server 进程的工作目录（主 checkout）上 resolve 成**另一棵**
    合法目录 —— 那不是调用方说的那棵，而错误要晚到「生成出来的范围对不上」
    才显形。所以必须拒，而不是照单全收。
    """
    resp = _prefetch(dev_plan, project_dir="relative/checkout")

    assert resp.status_code == 400, resp.text
    body = resp.json()
    assert body["error"] == "invalid_project_dir", body
    assert body["plan_id"] == dev_plan.plan_id, body
    assert not dev_plan.tool.calls, (
        "工作树门在问模型之前就拒了这条请求；模型被问了 %d 次"
        % len(dev_plan.tool.calls)
    )
    assert not (dev_plan.plan_dir / MACHINE_PLAN).exists(), (
        "被拒绝的请求不许在盘上留下机器计划"
    )


def test_prefetch_refuses_a_project_dir_that_does_not_exist(
    dev_plan: _DevPlan,
    tmp_path: Path,
) -> None:
    """不存在的绝对路径 → 400 ``invalid_project_dir``。

    与共享校验器（``project_dir_guard``）同一口径：目录必须**已经**存在，且是
    一个目录 —— 它绝不替调用方创建。
    """
    missing = tmp_path / "no-such-checkout"

    resp = _prefetch(dev_plan, project_dir=str(missing))

    assert resp.status_code == 400, resp.text
    body = resp.json()
    assert body["error"] == "invalid_project_dir", body
    assert body["plan_id"] == dev_plan.plan_id, body
    assert "does not exist" in body["detail"], body
    assert not dev_plan.tool.calls, (
        "工作树门在问模型之前就拒了这条请求；模型被问了 %d 次"
        % len(dev_plan.tool.calls)
    )
    assert not (dev_plan.plan_dir / MACHINE_PLAN).exists(), (
        "被拒绝的请求不许在盘上留下机器计划"
    )
    # 响应不泄露本机绝对路径（这个端点刻意如此）。
    for literal in (str(missing), str(Path(missing).resolve())):
        assert literal not in resp.text, (
            "载荷里不许出现绝对路径 %s；实际响应：%s" % (literal, resp.text)
        )


def test_prefetch_without_a_checkout_and_without_an_explicit_one(
    dev_plan_without_checkout: _DevPlan,
) -> None:
    """既没有 checkout、也没显式给 → 400 ``missing_project_dir``。

    显式的那条口子**不改变**「两者都没有」时的答案：还是同一道门、同一个错误
    码 —— 只是多了一个「调用方自己指了一棵」的办法。
    """
    resp = _prefetch(dev_plan_without_checkout)

    assert resp.status_code == 400, resp.text
    body = resp.json()
    assert body["error"] == "missing_project_dir", body
    assert not dev_plan_without_checkout.tool.calls, (
        "工作树门在问模型之前就拒了这条请求；模型被问了 %d 次"
        % len(dev_plan_without_checkout.tool.calls)
    )


# ---------------------------------------------------------------------------
# 6) 计划不存在 / 计划 id 非法
# ---------------------------------------------------------------------------


def test_prefetch_refuses_an_unknown_plan() -> None:
    """目录不存在 → 404 ``plan_not_found``。"""
    resp = client.post(
        PREFETCH.format(plan_id="prefetch-no-such-plan"),
    )
    assert resp.status_code == 404, resp.text
    assert resp.json()["error"] == "plan_not_found", resp.text


def test_prefetch_refuses_a_traversal_plan_id() -> None:
    """计划 id 是 ``..`` → 400，不许在计划根之外落任何东西。

    写的是**编码过**的 ``%2E%2E``：客户端会把字面量 ``..`` 规范化掉，那样
    请求根本到不了这个处理函数（它会落到别的路由上）。编码写法才真的走到
    入口的第一道门。
    """
    resp = client.post(
        PREFETCH.format(plan_id="%2E%2E"),
    )
    assert resp.status_code == 400, resp.text
    body = resp.json()
    assert body["error"] == "Invalid plan id", body


# ---------------------------------------------------------------------------
# 7) 成功路径
# ---------------------------------------------------------------------------


def test_prefetch_writes_the_machine_plan_with_covers_paths(
    dev_plan: _DevPlan,
) -> None:
    """成功路径：机器计划落盘，每条验证点都带**非空**范围，相位不变。

    范围（``covers_paths``）是复用判据的输入：一条验证点没有范围，它每轮都要
    重跑。所以「每条验证点都带范围」不是锦上添花 —— 它是这份预取计划**能用**
    的前提。
    """
    tasks_before = (dev_plan.plan_dir / TASKS).read_bytes()
    phase_before = _phase_of(dev_plan.plan_dir)

    resp = _prefetch(dev_plan)

    assert resp.status_code == 200, resp.text
    body = resp.json()

    machine_plan_path = dev_plan.plan_dir / MACHINE_PLAN
    assert machine_plan_path.exists(), "机器计划必须落盘"
    persisted = json.loads(machine_plan_path.read_text(encoding="utf-8"))

    points = persisted["verification_points"]
    assert points, persisted
    for vp in points:
        assert vp.get("covers_paths"), (
            "每条验证点都必须带非空的 covers_paths；实际是 %r" % (vp,)
        )
    # 范围是**派生**出来的：从任务声明的 ``files_to_modify`` 来，不是模型
    # 凭空发明的路径。
    assert points[0]["covers_paths"] == ["backend/verification/orchestrator.py"], points[0]

    # 载荷给出可观测信息。
    assert body["verification_plan_path"] == MACHINE_PLAN, body
    assert body["verification_points_count"] == len(points), body
    assert body["verification_point_ids"] == [vp["id"] for vp in points], body
    assert body["covers_paths_coverage"] == {
        "with_covers_paths": len(points),
        "without_covers_paths": 0,
    }, body
    assert body["covers_paths"]["VP-001"] == ["backend/verification/orchestrator.py"], body

    # 不改相位：生成机器计划是附加动作。
    assert body["current_phase"] == phase_before, body
    assert _phase_of(dev_plan.plan_dir) == phase_before, (
        "预取不许改这条 plan 的相位"
    )
    # 任务清单一个字节都没动。
    assert (dev_plan.plan_dir / TASKS).read_bytes() == tasks_before, (
        "预取不许动任务清单"
    )
    assert dev_plan.tool.calls, "模型被问过了（计划是它写的）"


def test_prefetch_payload_holds_no_absolute_path(dev_plan: _DevPlan) -> None:
    """载荷里不许出现本机的绝对路径。"""
    resp = _prefetch(dev_plan)

    assert resp.status_code == 200, resp.text
    for literal in ("/Users/", "/home/", str(dev_plan.plan_dir)):
        assert literal not in resp.text, (
            "载荷里不许出现绝对路径 %s；实际响应：%s" % (literal, resp.text)
        )


# ---------------------------------------------------------------------------
# 7c) 相位推进：机器验证计划落盘之后，开发分支计划离开 tasks_generation
# ---------------------------------------------------------------------------


def test_prefetch_advances_a_tasks_generation_plan(
    dev_plan_at_tasks_generation: _DevPlan,
) -> None:
    """机器验证计划**成功落盘**之后，仍停在 ``tasks_generation`` 的计划推进到
    ``verification_generation``。

    这条边回答的是「从相位上看得出这份机器验证计划生成了没有」—— 旧的行为
    里，生成成功与生成失败之后相位长得一模一样。

    断言走的是**生产读路径**（``PlanState``）与端点自己的返回值。
    """
    plan_dir = dev_plan_at_tasks_generation.plan_dir
    assert _phase_of(plan_dir) == TASKS_GENERATION_PHASE, (
        "这个用例的前提就是「计划停在 tasks_generation」"
    )

    resp = _prefetch(dev_plan_at_tasks_generation)

    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["current_phase"] == VERIFICATION_GENERATION_PHASE, body
    assert _phase_of(plan_dir) == VERIFICATION_GENERATION_PHASE, (
        "机器验证计划落盘之后，计划必须离开 tasks_generation"
    )
    assert (plan_dir / MACHINE_PLAN).exists(), "机器计划必须落盘"


# ---------------------------------------------------------------------------
# 7b) provider 侧的失败：每个都有**自己的**答案
# ---------------------------------------------------------------------------


def test_prefetch_answers_503_when_the_provider_has_no_room(
    dev_plan: _DevPlan,
) -> None:
    """provider 侧没有位子 → 503「等」，而不是「生成失败」。

    配额耗尽与场景门拒绝都是**容量**问题，不是「这次没生成出来」—— 判死会让
    操作者以为计划本身有问题，而等一会儿就能拿到。
    """
    from coding_tool import SceneProviderUnavailable

    dev_plan.tool.query_json = _raiser(
        SceneProviderUnavailable(
            "every provider this scene approves is parked or out of width",
            scene="verification",
            reason="no_capacity",
        )
    )

    resp = _prefetch(dev_plan)

    assert resp.status_code == 503, resp.text
    body = resp.json()
    assert body["error"] == "verification_waiting_for_quota", body
    assert body["retry_after"] == 60, body
    assert not (dev_plan.plan_dir / MACHINE_PLAN).exists(), (
        "被拒绝的请求不许在盘上留下机器计划"
    )


def test_prefetch_answers_502_when_the_provider_refuses(
    dev_plan: _DevPlan,
) -> None:
    """provider 拒绝了这次调用 → 502「这次没生成出来」。"""
    from coding_tool import ApiError

    dev_plan.tool.query_json = _raiser(ApiError("the provider refused"))

    resp = _prefetch(dev_plan)

    assert resp.status_code == 502, resp.text
    body = resp.json()
    assert body["error"] == "verification_plan_generation_failed", body
    assert not (dev_plan.plan_dir / MACHINE_PLAN).exists(), (
        "被拒绝的请求不许在盘上留下机器计划"
    )


def test_prefetch_answers_422_when_the_plan_has_ungradeable_api_tests(
    dev_plan: _DevPlan,
) -> None:
    """生成出来的 ``api_test`` 验证点运行器判不了 → 422，没有落盘。

    这不是「这次没生成出来」，是「生成出来的东西没法验」—— 所以答案与
    provider 拒绝（502）不同：前者要人改计划，后者等一会儿就好。
    """
    dev_plan.tool.plan = {
        "verification_points": [
            {
                "id": "VP-001",
                "title": "验证点",
                "related_prd_criteria": "验收标准",
                "verification_method": "api_test",
                "verification_phase": 1,
                "priority": "high",
                "expected_result": "验证通过",
                # 少了 ``request``：运行器判不了这条。
                "assertions": [{"type": "status_code", "equals": 200}],
            }
        ]
    }

    resp = _prefetch(dev_plan)

    assert resp.status_code == 422, resp.text
    body = resp.json()
    assert body["error"] == "verification_plan_invalid", body
    assert not (dev_plan.plan_dir / MACHINE_PLAN).exists(), (
        "判不了的计划不许落盘"
    )


# ---------------------------------------------------------------------------
# 8) 验证轮复用：预取之后不再问模型
# ---------------------------------------------------------------------------


def test_the_round_reuses_the_prefetched_plan_without_asking_the_model(
    dev_plan: _DevPlan,
) -> None:
    """预取之后，验证轮起跑时的那次生成**不再问模型**。

    这一条是「提前生成」的全部意义：跑起来的时候不再临时生成一次。

    走的是验证轮**真正**用的那个入口 —— ``VerificationAgent.
    generate_verification_plan()``（``verification_agent.py``）—— 所以断言的不是
    「某个内部方法被调用过」，而是「验证轮会消费的那份计划，与预取落盘的那份
    是同一份，而且模型一次都没有被问」。
    """
    assert _prefetch(dev_plan).status_code == 200

    calls_after_prefetch = len(dev_plan.tool.calls)
    assert calls_after_prefetch == 1, (
        "预取问了一次模型；实际 %d 次" % calls_after_prefetch
    )

    from verification_agent import VerificationAgent

    agent = VerificationAgent(
        plan_dir=dev_plan.plan_dir,
        project_dir=dev_plan.project_dir,
        coding_tool=dev_plan.tool,
    )
    reused = agent.generate_verification_plan()

    assert len(dev_plan.tool.calls) == calls_after_prefetch, (
        "验证轮不许再问模型 —— 盘上已经有那份计划了；实际问了 %d 次"
        % len(dev_plan.tool.calls)
    )
    persisted = json.loads(
        (dev_plan.plan_dir / MACHINE_PLAN).read_text(encoding="utf-8")
    )
    assert [
        vp["id"] for vp in reused["verification_points"]
    ] == [
        vp["id"] for vp in persisted["verification_points"]
    ], reused


def test_the_round_reuse_keeps_the_derived_covers_paths(
    dev_plan: _DevPlan,
) -> None:
    """复用路径上范围**不丢**：盘上那份带着派生出来的范围被原样读回。

    复用路径的契约是「只标注、不重问」（见 ``verification_agent.py`` 里复用
    分支的注释）：它不改写计划的结构，所以范围必须**本来就在**那份计划里。
    """
    assert _prefetch(dev_plan).status_code == 200

    from verification_agent import VerificationAgent

    agent = VerificationAgent(
        plan_dir=dev_plan.plan_dir,
        project_dir=dev_plan.project_dir,
        coding_tool=dev_plan.tool,
    )
    reused = agent.generate_verification_plan()

    for vp in reused["verification_points"]:
        assert vp.get("covers_paths"), (
            "复用路径上范围不许丢；实际是 %r" % (vp,)
        )
