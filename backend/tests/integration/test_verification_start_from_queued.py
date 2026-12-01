"""从 ``queued`` 起步的验证轮次：纯验证分支放行，开发分支仍然拒绝。

背景
----
计划书审完的纯验证计划**排队**等调度器准入。准入那一刻，调度器把「跑
验证轮次」这件事交给验证侧的启动入口 —— 那条入口以前只认两种相位：

* ``verification_plan_review`` —— 存量兼容：还停在审核相位上的计划直接
  ``/start``（老路没动）；
* 带着**被打断的验证轮次**检查点的计划 —— 调度器把停住的计划放回队列
  再准入它。

新路多了一种：一条**从没被打断过**的纯验证计划坐在 ``queued`` 上（它是从
审核走进来的，不是恢复了什么）。它**没有**检查点 —— 所以「靠检查点决定
恢复哪一侧」那条分派对它不成立，它必须按「这是验证」直接放行。

而开发分支从 ``queued`` 起步**仍然被拒**：开发任务没做完时验证轮次不许
开始，这条语义一个字不能松。

测试数据
--------
真实 git 仓库（``refs/pull/7/head`` 指向第二个提交）与 canonical 验证
计划书；模型是替身（``server.create_coding_tool`` 被换成脚本化工具）。
所以本文件不碰任何 provider，也不联网。
"""

from __future__ import annotations

import sys
import threading
from pathlib import Path
from typing import Any, Dict, List, Optional

import pytest
from fastapi.testclient import TestClient

_BACKEND_DIR = Path(__file__).resolve().parent.parent.parent
if str(_BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(_BACKEND_DIR))

import server  # noqa: E402
from tests.fixtures.verification_mode import register_worktree  # noqa: E402
from tests.unit.test_verification_plan_review import CANONICAL_MD  # noqa: E402
from verification_plan_review import record_action  # noqa: E402

client = TestClient(server.app)

#: canonical 文档的审核条目数：5 个计划级条目 + 2 个验证点条目。
ITEM_COUNT = 7

#: 等待相位：调度器的队列。
QUEUED_PHASE = "queued"

#: 验证轮次跑起来之后的相位。
RUNNING_PHASE = "verification_running"

#: canonical 文档里的基线行（要换成真实的仓库与 ref）。
_BASELINE_LINE = "baseline: repo=/tmp/repo ref=refs/pull/7/head pr=7"


# ---------------------------------------------------------------------------
# 模型的替身
# ---------------------------------------------------------------------------


class _ScriptedTool:
    """翻译工具的替身：返回一份固定的验证点集合。"""

    def __init__(self) -> None:
        self.prompts: List[str] = []

    def query_json(
        self,
        prompt: str,
        system_instruction: str = "",
        timeout: int = 0,
    ) -> Dict[str, Any]:
        """翻译这一步要问的东西。"""
        self.prompts.append(prompt)
        return {
            "verification_points": [
                {
                    "id": "VP-001",
                    "test_command": "pytest backend/verification_loop.py",
                },
                {
                    "id": "VP-002",
                    "test_command": "pytest backend/verification_report.py",
                },
            ]
        }


def _use_tool(monkeypatch: pytest.MonkeyPatch, tool: Any) -> None:
    """把 ``server.create_coding_tool`` 换成脚本化替身。"""
    monkeypatch.setattr(server, "create_coding_tool", lambda *a, **k: tool)


# ---------------------------------------------------------------------------
# 线程空壳：worker 不会被真的启动
# ---------------------------------------------------------------------------


class _NoOpThread:
    """A thread stand-in that never runs its target."""

    def __init__(self, target=None, daemon=None, *args, **kwargs):
        self._target = target
        self._target_args = kwargs.pop("args", ())
        self._target_kwargs = kwargs.pop("kwargs", {})

    def start(self) -> None:
        return None

    def join(self, timeout=None) -> None:
        return None

    def is_alive(self) -> bool:
        return False


@pytest.fixture
def no_worker_thread(monkeypatch: pytest.MonkeyPatch) -> None:
    """Keep the verification worker from running.

    ``/start`` spawns the worker *after* the pipeline; these cases are about
    the gate in front of the pipeline, and the worker would drive the whole
    verification loop.
    """
    monkeypatch.setattr(threading, "Thread", _NoOpThread)


# ---------------------------------------------------------------------------
# 状态库
# ---------------------------------------------------------------------------


def _record_routing_row(
    plan_id: str,
    *,
    phase: str,
    verification: Dict[str, Any],
) -> None:
    """写 ``plan_routing`` 行：相位 + 记录下来的基线。"""
    from config_paths import resolve_state_db_path
    from state_machine.db.connection import open as open_db
    from state_machine.db.schema import migrate
    from state_machine.repositories.routing_repository import RoutingRepository

    conn = open_db(resolve_state_db_path())
    try:
        migrate(conn)
        repo = RoutingRepository(conn)
        repo.write_plan_state(
            plan_id,
            phase=phase,
            completed_phases=[],
            review_rounds={},
            flags={},
            last_updated=None,
        )
        baseline = verification.get("baseline")
        if baseline is not None:
            repo.write_verification_baseline(
                plan_id,
                baseline,
                verification.get("baseline_doc_sha256", ""),
            )
    finally:
        conn.close()


def _routing_phase(plan_id: str) -> Optional[str]:
    """计划当前的 routing 阶段。"""
    from config_paths import resolve_state_db_path
    from state_machine.db.connection import open as open_db

    conn = open_db(resolve_state_db_path())
    try:
        row = conn.execute(
            "SELECT current_phase FROM plan_routing WHERE plan_id = ?",
            (plan_id,),
        ).fetchone()
        return None if row is None else row[0]
    finally:
        conn.close()


# ---------------------------------------------------------------------------
# 计划
# ---------------------------------------------------------------------------


class _Plan:
    """一个计划：id、目录、原来的 project_dir。"""

    def __init__(self, plan_id: str, plan_dir: Path, project_dir: Path) -> None:
        self.plan_id = plan_id
        self.plan_dir = plan_dir
        self.project_dir = project_dir


@pytest.fixture
def make_queued_verification_plan(
    upstream_repo, workspace_root, plan_sqlite_seeder
):
    """造一条排队中的纯验证计划：审核完备、基线已冻结、相位 ``queued``。

    这就是新链路的中点：审核完成把它送进队列，它坐在队列里等调度器准入。
    从这里 ``/start`` 必须放行 —— 它没有被打断过，所以没有检查点可依赖。
    """
    counter = {"n": 0}

    def _make() -> _Plan:
        counter["n"] += 1
        plan_id = f"queued-verify-{counter['n']}"
        plan_dir = server.PLANS_DIR / plan_id
        plan_dir.mkdir(parents=True)

        doc = CANONICAL_MD.replace(
            _BASELINE_LINE,
            "baseline: repo={} ref={} pr={}".format(
                upstream_repo.repo,
                upstream_repo.pr_ref,
                upstream_repo.pr_number,
            ),
        )
        (plan_dir / "verification-plan.md").write_bytes(doc.encode("utf-8"))

        for index in range(ITEM_COUNT):
            record_action(plan_dir, index, "accept")

        baseline = {
            "repo_dir": str(upstream_repo.repo),
            "ref": upstream_repo.pr_ref,
            "commit_sha": upstream_repo.head_sha(),
            "pr_number": upstream_repo.pr_number,
        }
        _record_routing_row(
            plan_id,
            phase=QUEUED_PHASE,
            verification={
                "status": "pending",
                "round": 0,
                "max_rounds": 3,
                "stop_reason": None,
                "baseline": baseline,
            },
        )

        project_dir = plan_dir / "project"
        project_dir.mkdir()
        plan_sqlite_seeder(
            plan_dir,
            plan_id,
            phase=QUEUED_PHASE,
            project_dir=str(project_dir),
        )

        # worktree 的位置在请求之前就是已知的（工作区根 + plan id）：
        # 交给 teardown 收走，测试不留东西在盘上。
        register_worktree(upstream_repo.repo, workspace_root / plan_id)

        return _Plan(plan_id, plan_dir, project_dir)

    return _make


@pytest.fixture
def make_queued_development_plan(plan_sqlite_seeder):
    """造一条排队中的**开发分支**计划：``tasks.json`` 在场，相位 ``queued``。"""
    counter = {"n": 0}

    def _make() -> _Plan:
        counter["n"] += 1
        plan_id = f"queued-dev-{counter['n']}"
        plan_dir = server.PLANS_DIR / plan_id
        plan_dir.mkdir(parents=True)
        (plan_dir / "tasks.json").write_text(
            '{"tasks": []}', encoding="utf-8"
        )

        _record_routing_row(
            plan_id,
            phase=QUEUED_PHASE,
            verification={
                "status": "pending",
                "round": 0,
                "max_rounds": 3,
                "stop_reason": None,
            },
        )

        project_dir = plan_dir / "project"
        project_dir.mkdir()
        plan_sqlite_seeder(
            plan_dir, plan_id, phase=QUEUED_PHASE, project_dir=str(project_dir)
        )
        return _Plan(plan_id, plan_dir, project_dir)

    return _make


# ---------------------------------------------------------------------------
# 1. 纯验证分支：从 ``queued`` 起步放行
# ---------------------------------------------------------------------------


def test_queued_verification_plan_starts_without_a_checkpoint(
    make_queued_verification_plan,
    monkeypatch,
    no_worker_thread,
) -> None:
    """排队中的纯验证计划可以直接起验证轮次 —— 没有检查点也放行。

    这条计划**从来没被打断过**：它不是恢复了什么，是第一次跑。所以
    「靠检查点决定恢复哪一侧」那条分派对它不成立 —— 放行必须由「这是
    验证分支、审核完备」这个事实来回答。
    """
    plan = make_queued_verification_plan()
    tool = _ScriptedTool()
    _use_tool(monkeypatch, tool)

    resp = client.post(f"/api/verification/{plan.plan_id}/start")

    assert resp.status_code == 200, resp.text
    assert _routing_phase(plan.plan_id) == RUNNING_PHASE, (
        "验证轮次跑起来了，相位必须推进到 verification_running"
    )


# ---------------------------------------------------------------------------
# 2. 开发分支：从 ``queued`` 起步仍然被拒
# ---------------------------------------------------------------------------


def test_queued_development_plan_is_still_refused(
    make_queued_development_plan,
    monkeypatch,
    no_worker_thread,
) -> None:
    """开发分支从 ``queued`` 起步**仍然被拒**（409 STATE_NOT_ALLOWED）。

    新路只给纯验证分支：开发任务没做完时验证轮次不许开始 —— 这条语义
    一个字都不能松。开发分支唯一能从 ``queued`` 起步的情形是**带着被打断
    的验证轮次检查点**（调度器把停住的计划放回队列再准入它），那条路
    本文件没有碰。

    拒绝信封以 #235 的 state-authority 为准：``409`` +
    ``{"error": {"code": "STATE_NOT_ALLOWED", "current_phase": "queued"}}``。
    旧信封（``reason: stage_mismatch``）随路由行单一写者一起退休。
    """
    plan = make_queued_development_plan()
    tool = _ScriptedTool()
    _use_tool(monkeypatch, tool)

    resp = client.post(f"/api/verification/{plan.plan_id}/start")

    assert resp.status_code == 409, resp.text
    body = resp.json()
    assert body["error"]["code"] == "STATE_NOT_ALLOWED", resp.text
    assert body["error"]["current_phase"] == QUEUED_PHASE, resp.text
    assert _routing_phase(plan.plan_id) == QUEUED_PHASE, (
        "被拒的启动不改相位"
    )


# ---------------------------------------------------------------------------
# 3. 生命周期门面的显式入口（调度器走的就是它）
# ---------------------------------------------------------------------------


def test_the_lifecycle_facade_starts_the_verification_round(
    make_queued_verification_plan,
    monkeypatch,
    no_worker_thread,
) -> None:
    """门面的显式入口：``start_verification`` 跑的是验证轮次。

    调度器的出口调的就是它（``server._scheduler_sink``）：准入一条排队中的
    纯验证计划时，出口问「这条计划怎么开始」，答案不能是「跑开发任务」——
    它没有任务清单。

    门面的这个入口**不看暂停检查点**：检查点回答的是「被打断的是哪一侧」，
    而这条计划从来没被打断过。检查点不参与分派，但仍然在派发之前被读，
    所以回显里带着它（被打断的轮次从这里启动仍然是「恢复」）。
    """
    from plan_lifecycle_service import PlanLifecycleService

    plan = make_queued_verification_plan()
    tool = _ScriptedTool()
    _use_tool(monkeypatch, tool)

    result = PlanLifecycleService().start_verification(plan.plan_id)

    assert result.dispatched == "verification", result
    assert result.final_phase == RUNNING_PHASE, result
    assert _routing_phase(plan.plan_id) == RUNNING_PHASE, (
        "验证轮次跑起来了，相位必须推进到 verification_running"
    )
