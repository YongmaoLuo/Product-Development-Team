"""计划书审核完成 → 进队列（纯验证分支）。

背景
----
纯验证分支的计划没有任务清单：它不做开发执行，验证轮次就是它唯一的
工作面。计划书审完以前，它停在「计划书待审」相位上等人；审完之后它**排队**
等调度器给一个空槽位 —— 跑起来的时机由调度器说了算（容量是全局的），
而不是审核接口自己把验证轮跑起来。

本文件钉住的是这一步：

* 审核**完备**（最后一条 accept / skip 之后）→ 相位变成 ``queued``；
* 审核**不完备** → 相位一个字不动；
* **开发分支**（目录里既有 ``tasks.json`` 又有计划书）→ 相位一个字不动
  （它的计划书是**附加产物**，审核不改变相位）。

测试数据
--------
canonical 文档与审核动作端点的测试同源（七个条目：5 个计划级 + 2 个验证
点）。基线行指向一个**真的** git 仓库（``upstream_repo``）：审核完备的那
一刻基线要被冻结，冻结要解析 ``ref``，仓库不在就冻结不了。
"""

from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

_BACKEND_DIR = Path(__file__).resolve().parent.parent.parent
if str(_BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(_BACKEND_DIR))

import server  # noqa: E402
from tests.unit.test_verification_plan_review import CANONICAL_MD  # noqa: E402

client = TestClient(server.app)

#: 验证分支的产物：计划书（相对路径）。
PLAN_DOC = "verification-plan.md"

#: canonical 文档里的基线行。``/tmp/repo`` 是个**占位路径**，不是真的仓库。
_BASELINE_LINE = "baseline: repo=/tmp/repo ref=refs/pull/7/head pr=7"

#: canonical 文档的条目数：5 个计划级 + 2 个验证点。
ITEM_COUNT = 7

#: 审核相位：计划书待审。
REVIEW_PHASE = "verification_plan_review"

#: 等待相位：调度器的队列。
QUEUED_PHASE = "queued"


# ---------------------------------------------------------------------------
# 计划目录
# ---------------------------------------------------------------------------


@pytest.fixture
def plan_dir() -> Path:
    """一个空计划目录（还没有计划书）。

    ``server.PLANS_DIR`` 由 conftest 的 autouse fixture 重定向到 tmp_path，
    所以这里建的目录不会落到仓库里的 ``plans/`` 树上。
    """
    path = server.PLANS_DIR / "vp-review-queue-1"
    path.mkdir(parents=True)
    return path


def _doc(repo: Path) -> str:
    """canonical 文档，基线行指向给定的仓库。

    基线行里的仓库路径必须指向一个**真实存在**的仓库：审核完备的那一刻
    基线会被冻结，冻结要解析 ``ref`` —— 仓库不在，解析不出来，这次审核
    通过就被拒（``409 baseline_unresolvable``）。
    """
    return CANONICAL_MD.replace(
        _BASELINE_LINE,
        f"baseline: repo={repo} ref=refs/pull/7/head pr=7",
    )


def _write_doc(plan_dir: Path, text: str) -> None:
    """按字节落盘计划书（哈希是对**文件字节**算的）。"""
    (plan_dir / PLAN_DOC).write_bytes(text.encode("utf-8"))


def _seed_phase(plan_id: str, phase: str) -> None:
    """把计划落到给定的相位上（写 ``plan_routing`` 行）。

    生产里这一步发生在**计划书生成**端点：它把相位推进到
    ``verification_plan_review``，那一写同时建出 ``plan_routing`` 行。审核
    端点接手时，行已经在那里了。

    这一步不能省：行不存在时，第一次写它的是基线冻结
    （``write_verification_baseline``），而它**不写相位** —— 行会落在列的
    默认值 ``interview`` 上，审核相位凭空消失。
    """
    from plan_state import _state_db_path
    from state_machine.db.connection import open as open_db
    from state_machine.db.schema import migrate
    from state_machine.repositories.routing_repository import RoutingRepository

    conn = open_db(_state_db_path())
    try:
        migrate(conn)
        RoutingRepository(conn).write_plan_state(
            plan_id,
            phase=phase,
            completed_phases=[],
            review_rounds={},
            flags={},
            last_updated=None,
        )
    finally:
        conn.close()


def _write_tasks(plan_dir: Path) -> None:
    """落一份任务清单 —— 目录里有它，主分支就是**开发分支**。"""
    (plan_dir / "tasks.json").write_text(
        json.dumps(
            {
                "requirement": "开发分支：计划书是附加产物。",
                "tasks": [],
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )


def _post(plan_dir: Path, index: int, **body: object):
    """对第 ``index`` 条提交一次审核动作。"""
    return client.post(
        f"/api/verification-plan/{plan_dir.name}/review/item/{index}",
        json=body,
    )


def _phase(plan_dir: Path) -> str:
    """读这条计划现在的相位（权威来源是 ``plan_routing``）。"""
    return server.PlanState(plan_dir).get_current_phase()


def _accept_all(plan_dir: Path) -> None:
    """把全部条目 accept 掉 —— 最后一条让审核**完备**。"""
    for index in range(ITEM_COUNT):
        resp = _post(plan_dir, index, action="accept")
        assert resp.status_code == 200, resp.text


# ---------------------------------------------------------------------------
# 1. 审核完备 → 排队
# ---------------------------------------------------------------------------


def test_completed_review_queues_the_plan(plan_dir: Path, upstream_repo) -> None:
    """最后一条 accept 之后，计划从「计划书待审」进「排队」。

    这是整条链路的**入口**：审核完成 → 排队 → 调度器准入 → 验证轮次。
    """
    _write_doc(plan_dir, _doc(upstream_repo.repo))
    _seed_phase(plan_dir.name, REVIEW_PHASE)

    assert _phase(plan_dir) == REVIEW_PHASE

    _accept_all(plan_dir)

    assert _phase(plan_dir) == QUEUED_PHASE, (
        "审核完备的纯验证计划必须进队列等调度器准入；"
        f"实际停在 {_phase(plan_dir)!r}"
    )


def test_the_last_item_is_the_one_that_queues(plan_dir: Path, upstream_repo) -> None:
    """只有**最后**一条才排队 —— 前面每一条都不动相位。

    审核不完备的计划还在等人处置，它没有资格进队列。
    """
    _write_doc(plan_dir, _doc(upstream_repo.repo))
    _seed_phase(plan_dir.name, REVIEW_PHASE)

    for index in range(ITEM_COUNT - 1):
        resp = _post(plan_dir, index, action="accept")
        assert resp.status_code == 200, resp.text
        assert _phase(plan_dir) == REVIEW_PHASE, (
            f"第 {index} 条之后审核还没完备，相位不该动；"
            f"实际停在 {_phase(plan_dir)!r}"
        )

    resp = _post(plan_dir, ITEM_COUNT - 1, action="accept")
    assert resp.status_code == 200, resp.text
    assert resp.json()["resolved"] is True
    assert _phase(plan_dir) == QUEUED_PHASE


def test_skip_also_completes_the_review(plan_dir: Path, upstream_repo) -> None:
    """skip 也算数：带原因 skip 掉最后一条，审核同样完备，同样排队。"""
    _write_doc(plan_dir, _doc(upstream_repo.repo))
    _seed_phase(plan_dir.name, REVIEW_PHASE)

    for index in range(ITEM_COUNT - 1):
        assert _post(plan_dir, index, action="accept").status_code == 200

    resp = _post(plan_dir, ITEM_COUNT - 1, action="skip", note="本机无对应服务")
    assert resp.status_code == 200, resp.text
    assert resp.json()["resolved"] is True

    assert _phase(plan_dir) == QUEUED_PHASE, (
        "带原因的 skip 也是已处置；审核完备就该排队；"
        f"实际停在 {_phase(plan_dir)!r}"
    )


# ---------------------------------------------------------------------------
# 2. 开发分支：审核不改相位
# ---------------------------------------------------------------------------


def test_development_branch_review_does_not_move_the_phase(
    plan_dir: Path, upstream_repo
) -> None:
    """目录里既有任务清单又有计划书 → 主分支是开发分支 → 相位不动。

    开发分支的计划书是**附加产物**：它的审核不改变相位（既有语义，逐字
    不变）。这条用例把开发分支的相位**摆到**「计划书待审」上，再审一遍
    —— 如果分支判定写错（把共存目录当成纯验证分支），相位就会被推进到
    ``queued``，而开发分支的任务还没做完。
    """
    _write_doc(plan_dir, _doc(upstream_repo.repo))
    _write_tasks(plan_dir)
    _seed_phase(plan_dir.name, REVIEW_PHASE)

    assert _phase(plan_dir) == REVIEW_PHASE

    _accept_all(plan_dir)

    assert _phase(plan_dir) == REVIEW_PHASE, (
        "开发分支的计划书审核不改变相位；"
        f"实际停在 {_phase(plan_dir)!r}"
    )
