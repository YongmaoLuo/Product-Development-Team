"""验证计划的增量端点：``POST /api/verification-plan/{plan_id}/delta``。

背景
----
机器验证计划（``verification_plan.json``）里有一条验证点的**判据写错了** ——
请求规格漏了必需的请求头、断言写成了不存在的字段。这条就永远跑不出结论：
它的失败读起来像产品缺陷，修复环围着一条不成立的判据转圈。

框架内**已经有**一条路处理它：每轮验证开始前的**自动**增量评估
（``verification_agent._maybe_evaluate_plan_delta``）—— 作废掉写错的那条，
再新增一条表达正确的。但那条路是**模型**去判断该改什么；操作者已经知道
哪一条错了、错在哪儿、正确的写法是什么的时候，还要等模型自己看出来，是一种
不必要的延迟与不确定性。

所以这里开一个 REST 入口，让操作者**按正常的 REST 流程**做同一件事。

钉住的行为
----------
* **正常路径** —— 作废一条 + 新增一条：原条目被**标记**作废（带原因与轮次），
  新条目拿到**新 id**（带 ``added_round`` / ``added_reason`` / 范围），发号
  账本记下这个号，**下一次**分配的号不与它冲突。
* **负控** —— 缺 ``reason`` 的新增/作废被拒；想改已有验证点（复用它的 id）
  被拒；空增量被拒。**被拒时磁盘一个字节都不动**，连增量状态文件都不许出现。
* **护栏** —— ``code_review`` 的判据没点名审查对象文件时，那一条被**拒**
  （``rejected_definitionless``），**不占号、不落盘**。
* **验证轮在跑** → 409，盘上不动。

这些"语义"不在本文件里另写一份：解析与应用走的是
:mod:`verification_plan_delta` 的既有实现（``parse_delta_payload`` /
``apply_delta_persisted``），与自动增量评估**同一份**语义、同一份护栏、同一
份发号账本。本文件钉的是**这个入口**的契约（门、错误信封、落盘结果）。

测试数据
--------
计划里放三条验证点（``VP-001`` / ``VP-002`` / ``VP-003``）。仓库是一个
tmp 目录，里面**真的**有一个文件 —— ``code_review`` 的「审查对象」必须点名
一个**在仓库里真实存在**的文件（规则 1）。
"""

from __future__ import annotations

import json
import os
import sys
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, List, Optional

import pytest
from fastapi.testclient import TestClient

_BACKEND_DIR = Path(__file__).resolve().parent.parent.parent
if str(_BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(_BACKEND_DIR))

import server  # noqa: E402
from verification_loop import _verification_round_lock_path  # noqa: E402

client = TestClient(server.app)

#: 机器验证计划的文件名（相对计划目录）。
MACHINE_PLAN = "verification_plan.json"

#: 增量状态文件（发号账本住在里面）。
DELTA_STATE = "verification_plan_delta_state.json"


# ---------------------------------------------------------------------------
# 夹具
# ---------------------------------------------------------------------------


@pytest.fixture
def plan_id(isolated_data_root, make_plan) -> str:
    """一条计划（非调度相位 —— 验证轮没有在跑）。"""
    return make_plan(phase="verification")


@pytest.fixture
def plan_dir(plan_id: str) -> Path:
    return Path(server.PLANS_DIR) / plan_id


@pytest.fixture
def repo(tmp_path: Path) -> Path:
    """一棵**真的**仓库：里面有一个真的文件。

    ``code_review`` 的审查对象必须点名仓库里**真实存在**的文件（规则 1），
    所以这条夹具里那个文件必须真的在磁盘上。
    """
    root = tmp_path / "repo"
    target = root / "tests" / "security"
    target.mkdir(parents=True)
    (target / "test_db_permissions.py").write_text(
        "# the file a code_review verification point may name\n",
        encoding="utf-8",
    )
    return root


def _vp(
    vp_id: str,
    *,
    title: str = "",
    method: str = "api_test",
    expected_result: str = "通过",
    covers_paths: Optional[List[str]] = None,
) -> Dict[str, Any]:
    return {
        "id": vp_id,
        "title": title or f"验证点 {vp_id}",
        "related_prd_criteria": ["AC-001"],
        "verification_method": method,
        "verification_phase": 1,
        "priority": "medium",
        "expected_result": expected_result,
        "covers_paths": list(covers_paths or []),
    }


def _machine_plan() -> Dict[str, Any]:
    """盘上那份机器验证计划（三条验证点）。"""
    return {
        "plan_id": "machine-plan",
        "verification_points": [
            _vp("VP-001", title="旧的判据（写错了）"),
            _vp("VP-002"),
            _vp("VP-003"),
        ],
        "criteria": [{"id": "AC-001", "text": "系统可用"}],
    }


def _write_machine_plan(plan_dir: Path, data: Optional[Dict[str, Any]] = None) -> Path:
    path = plan_dir / MACHINE_PLAN
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        json.dumps(data if data is not None else _machine_plan(), indent=2,
                   ensure_ascii=False),
        encoding="utf-8",
    )
    return path


def _read_machine_plan(plan_dir: Path) -> Dict[str, Any]:
    return json.loads(
        (plan_dir / MACHINE_PLAN).read_text(encoding="utf-8")
    )


def _post(plan_id: str, body: Dict[str, Any]):
    return client.post(
        f"/api/verification-plan/{plan_id}/delta",
        json=body,
    )


def _code_review_add(
    *,
    title: str = "审查新增的判据",
    # 2026-12-26：默认理由**点名**了现有 VP（VP-001）。这个入口接的是
    # :mod:`verification_plan_delta` 的同一份语义，而纯新增（一次增量里
    # 没有任何 obsolete）必须点名它核对过的现有 VP —— 不点名的会被整条拒掉，
    # 整个请求 400。
    #
    # 替换式的那一条（见 ``test_the_delta_lands_on_disk``）**故意**传一个
    # 不点名的理由：替换式不受这道门槛约束。
    reason: str = "旧的判据写错了，这条是表达正确的那条（VP-001 覆盖不到）",
    expected_result: str = "",
    covers_paths: Optional[List[str]] = None,
) -> Dict[str, Any]:
    return {
        "title": title,
        "verification_method": "code_review",
        "verification_phase": 1,
        "priority": "medium",
        "related_prd_criteria": ["AC-001"],
        "expected_result": expected_result,
        "reason": reason,
        "covers_paths": list(covers_paths or []),
    }


def _by_id(plan: Dict[str, Any], vp_id: str) -> Dict[str, Any]:
    for vp in plan.get("verification_points") or []:
        if str(vp.get("id")) == vp_id:
            return vp
    raise AssertionError(f"{vp_id} is not in the plan: {plan!r}")


# ---------------------------------------------------------------------------
# 1. 正常路径：作废一条 + 新增一条
# ---------------------------------------------------------------------------


def test_the_delta_lands_on_disk(plan_id, plan_dir, repo):
    """作废一条 + 新增一条：磁盘上看得见，账本记着新号。

    这是整个入口存在的原因：把「作废掉写错的那条，再加一条正确的」变成一次
    受支持的调用，而不是手改 ``verification_plan.json``。
    """
    _write_machine_plan(plan_dir)

    resp = _post(plan_id, {
        "obsolete": [
            {"id": "VP-001", "reason": "请求规格漏了必需的请求头，永远跑不出结论"},
        ],
        "add": [_code_review_add(
            # 替换式：这一次增量里有 obsolete，**不受**纯新增门槛约束 ——
            # 理由里不点名任何 VP 编号也照样接受（2026-12-26）。
            reason="旧的判据写错了，这条是表达正确的那条",
            expected_result="审查对象：tests/security/test_db_permissions.py",
            covers_paths=["tests/security/test_db_permissions.py"],
        )],
        "round": 3,
        "project_dir": str(repo),
    })

    assert resp.status_code == 200, resp.text
    payload = resp.json()
    assert payload["plan_id"] == plan_id
    assert payload["is_empty"] is False

    plan = _read_machine_plan(plan_dir)

    # 原来那条：**标记**作废（不是删除），带原因与轮次。
    obsoleted = _by_id(plan, "VP-001")
    assert obsoleted["obsolete"] is True
    assert obsoleted["obsolete_reason"] == (
        "请求规格漏了必需的请求头，永远跑不出结论"
    )
    assert obsoleted["obsoleted_round"] == 3
    assert obsoleted["title"] == "旧的判据（写错了）", (
        "obsolete marks, it never rewrites: the point's own fields stay"
    )

    # 新增那条：新 id、带依据与轮次、范围原样带过去。
    added_ids = [entry["id"] for entry in payload["added"]]
    assert len(added_ids) == 1, payload
    new_id = added_ids[0]
    assert new_id not in ("VP-001", "VP-002", "VP-003")
    added = _by_id(plan, new_id)
    assert added["added_reason"] == "旧的判据写错了，这条是表达正确的那条"
    assert added["added_round"] == 3
    assert added["verification_method"] == "code_review"
    assert added["covers_paths"] == ["tests/security/test_db_permissions.py"]

    # 作废与新增都在响应里说清楚。
    assert [entry["id"] for entry in payload["obsoleted"]] == ["VP-001"]
    assert payload["rejected_additions"] == []
    assert payload["rejected_obsoletes"] == []
    assert payload["rejected_modifications"] == []
    assert payload["rejected_definitionless"] == []


def test_the_new_id_is_recorded_in_the_ledger_and_never_reused(
    plan_id, plan_dir, repo,
):
    """新号进**发号账本**，下一次分配的号不与它冲突。

    同一个号发两次，新验证点就会继承旧号在状态库里的裁决 —— 一次都没跑就
    被当成"验证通过"而跳过。账本是"这个号发出去过"的唯一记录。
    """
    _write_machine_plan(plan_dir)

    resp = _post(plan_id, {
        "add": [_code_review_add(
            expected_result="审查对象：tests/security/test_db_permissions.py",
        )],
        "project_dir": str(repo),
    })
    assert resp.status_code == 200, resp.text
    first_id = resp.json()["added"][0]["id"]

    state = json.loads((plan_dir / DELTA_STATE).read_text(encoding="utf-8"))
    assert first_id in state["allocated_vp_ids"], (
        "the issued id must be recorded in the ledger: "
        f"{state!r}"
    )

    # 再来一次：拿到的号必须是**下一个**，不是刚才那个。
    resp2 = _post(plan_id, {
        "add": [_code_review_add(
            title="第二条",
            expected_result="审查对象：tests/security/test_db_permissions.py",
        )],
        "project_dir": str(repo),
    })
    assert resp2.status_code == 200, resp2.text
    second_id = resp2.json()["added"][0]["id"]
    assert second_id != first_id, (
        "the second delta must not hand out the same id again: "
        f"{first_id!r} / {second_id!r}"
    )
    assert second_id > first_id, (
        f"ids are handed out monotonically: {first_id!r} / {second_id!r}"
    )

    state2 = json.loads((plan_dir / DELTA_STATE).read_text(encoding="utf-8"))
    assert set(state2["allocated_vp_ids"]) >= {first_id, second_id}


def test_an_obsolete_only_delta_lands_without_touching_the_ledger(
    plan_id, plan_dir,
):
    """只作废、不新增：计划落盘，**发号账本**不动。

    账本记的是"这个号发出去过"。只作废不新增就**没有号发出去** ——
    账本里不该多出任何东西，也就不该凭空造出那个状态文件。
    """
    _write_machine_plan(plan_dir)

    resp = _post(plan_id, {
        "obsolete": [{"id": "VP-001", "reason": "判据写错了"}],
    })

    assert resp.status_code == 200, resp.text
    payload = resp.json()
    assert payload["added"] == []
    assert [entry["id"] for entry in payload["obsoleted"]] == ["VP-001"]
    assert payload["allocated_vp_ids"] == []

    plan = _read_machine_plan(plan_dir)
    obsoleted = _by_id(plan, "VP-001")
    assert obsoleted["obsolete"] is True
    assert obsoleted["obsolete_reason"] == "判据写错了"
    assert not (plan_dir / DELTA_STATE).exists(), (
        "no id was issued — the ledger file must not be created: "
        f"{sorted(p.name for p in plan_dir.iterdir())!r}"
    )


def test_the_response_carries_no_absolute_path(plan_id, plan_dir, repo):
    """响应里没有本机绝对路径。

    计划目录、仓库根、状态库路径都不该从接口出去 —— 那是调用方不需要知道的
    本机布局。
    """
    _write_machine_plan(plan_dir)

    resp = _post(plan_id, {
        "add": [_code_review_add(
            expected_result="审查对象：tests/security/test_db_permissions.py",
        )],
        "project_dir": str(repo),
    })

    assert resp.status_code == 200, resp.text
    body = resp.text
    assert str(repo) not in body, body
    assert str(plan_dir) not in body, body
    assert str(server.PLANS_DIR) not in body, body


# ---------------------------------------------------------------------------
# 2. 负控：被拒时磁盘一个字节都不动
# ---------------------------------------------------------------------------


def _assert_plan_untouched(plan_dir: Path, before: bytes) -> None:
    after = (plan_dir / MACHINE_PLAN).read_bytes()
    assert after == before, (
        "a refused delta must not touch the plan file on disk"
    )
    assert not (plan_dir / DELTA_STATE).exists(), (
        "a refused delta must not even create the ledger file"
    )


def test_an_add_without_a_reason_is_refused(plan_id, plan_dir, repo):
    """新增缺 ``reason`` → 拒绝，盘上不动。

    "新增必须有依据"：没有依据的新增是一条没人能解释为什么存在的验证点。
    """
    _write_machine_plan(plan_dir)
    before = (plan_dir / MACHINE_PLAN).read_bytes()

    item = _code_review_add(
        expected_result="审查对象：tests/security/test_db_permissions.py",
    )
    item.pop("reason")

    resp = _post(plan_id, {"add": [item], "project_dir": str(repo)})

    assert resp.status_code == 400, resp.text
    assert resp.json()["error"] == "delta_rejected"
    assert resp.json()["rejected_additions"], resp.text
    _assert_plan_untouched(plan_dir, before)


def test_a_pure_addition_that_names_no_vp_is_refused(plan_id, plan_dir, repo):
    """纯新增没点名任何现有 VP → 拒绝，盘上不动。

    这是 **REST 入口**（生产入口）上的证据：这个端点走的是
    :mod:`verification_plan_delta` 的同一份语义，纯新增门槛就在那条路上
    生效。替换式（带 obsolete）照旧接受 —— 见
    ``test_the_delta_lands_on_disk``。
    """
    _write_machine_plan(plan_dir)
    before = (plan_dir / MACHINE_PLAN).read_bytes()

    resp = _post(plan_id, {
        "add": [_code_review_add(
            reason="本轮新增了任务，当前没有 VP 覆盖它",
            expected_result="审查对象：tests/security/test_db_permissions.py",
        )],
        "project_dir": str(repo),
    })

    assert resp.status_code == 400, resp.text
    body = resp.json()
    assert body["error"] == "delta_rejected"
    assert body["rejected_additions"], resp.text
    assert "纯新增必须点名" in body["rejected_additions"][0]["why"], resp.text
    _assert_plan_untouched(plan_dir, before)


def test_an_obsolete_without_a_reason_is_refused(plan_id, plan_dir):
    """作废缺 ``reason`` → 拒绝，盘上不动。"""
    _write_machine_plan(plan_dir)
    before = (plan_dir / MACHINE_PLAN).read_bytes()

    resp = _post(plan_id, {"obsolete": [{"id": "VP-001"}]})

    assert resp.status_code == 400, resp.text
    assert resp.json()["error"] == "delta_rejected"
    assert resp.json()["rejected_obsoletes"], resp.text
    _assert_plan_untouched(plan_dir, before)


def test_reusing_an_existing_id_is_refused(plan_id, plan_dir, repo):
    """在 ``add`` 里复用已有验证点的 id → 拒绝（修改已有验证点一律不做）。

    这是**修改**已有验证点：那条验证点此前挣到的通过结论会因判据变了而失效，
    整轮重跑。改判据是操作者显式重新生成计划的事。
    """
    _write_machine_plan(plan_dir)
    before = (plan_dir / MACHINE_PLAN).read_bytes()

    item = _code_review_add(
        expected_result="审查对象：tests/security/test_db_permissions.py",
    )
    item["id"] = "VP-002"

    resp = _post(plan_id, {"add": [item], "project_dir": str(repo)})

    assert resp.status_code == 400, resp.text
    body = resp.json()
    assert body["error"] == "delta_rejected"
    assert body["rejected_modifications"], resp.text
    assert body["rejected_modifications"][0]["id"] == "VP-002"
    _assert_plan_untouched(plan_dir, before)


def test_an_empty_delta_is_refused(plan_id, plan_dir):
    """两个列表都空 → 400 ``empty_delta``，盘上不动。"""
    _write_machine_plan(plan_dir)
    before = (plan_dir / MACHINE_PLAN).read_bytes()

    resp = _post(plan_id, {})

    assert resp.status_code == 400, resp.text
    assert resp.json()["error"] == "empty_delta"
    _assert_plan_untouched(plan_dir, before)


def test_a_code_review_without_a_named_target_is_refused(plan_id, plan_dir, repo):
    """``code_review`` 没点名审查对象文件 → 那一条被拒，**不占号、不落盘**。

    护栏在**发号之前**判定（``apply_delta`` → ``vp_definition_gaps``）：缺完整
    定义的条目连号都拿不到 —— 号发出去了、条目却被丢掉，会在分配账本上留下
    一个"有 id、无定义"的占位，而执行器对这种条目没有分派前校验。
    """
    _write_machine_plan(plan_dir)
    before = (plan_dir / MACHINE_PLAN).read_bytes()

    resp = _post(plan_id, {
        "add": [_code_review_add(
            expected_result="审查通过即可",
        )],
        "project_dir": str(repo),
    })

    assert resp.status_code == 200, resp.text
    payload = resp.json()
    assert payload["added"] == [], (
        "the point without a named review target must not land: "
        f"{payload!r}"
    )
    assert payload["rejected_definitionless"], (
        "the refusal must be reported, not swallowed: "
        f"{payload!r}"
    )
    assert payload["allocated_vp_ids"] == [], (
        "a refused point must not take an id: "
        f"{payload!r}"
    )
    _assert_plan_untouched(plan_dir, before)


def test_a_code_review_naming_a_missing_file_is_refused(
    plan_id, plan_dir, repo,
):
    """点名了一个**仓库里不存在**的文件 → 同样被拒。

    规则 1 的完整形态：给了仓库根，点名的路径必须在仓库里**真实存在**。
    写一个不存在的路径不算点名审查对象。
    """
    _write_machine_plan(plan_dir)
    before = (plan_dir / MACHINE_PLAN).read_bytes()

    resp = _post(plan_id, {
        "add": [_code_review_add(
            expected_result="审查对象：tests/security/test_not_there.py",
        )],
        "project_dir": str(repo),
    })

    assert resp.status_code == 200, resp.text
    payload = resp.json()
    assert payload["added"] == [], payload
    assert payload["rejected_definitionless"], payload
    _assert_plan_untouched(plan_dir, before)


def test_a_code_review_outside_the_changed_scope_is_refused(
    plan_id, plan_dir, repo,
):
    """给了 ``target_paths``：点名的对象不在本轮改动范围内 → 被拒。

    审一个本轮根本没改的文件，等于审错了对象。
    """
    _write_machine_plan(plan_dir)
    before = (plan_dir / MACHINE_PLAN).read_bytes()

    resp = _post(plan_id, {
        "add": [_code_review_add(
            expected_result="审查对象：tests/security/test_db_permissions.py",
        )],
        "target_paths": ["backend/routes/plans.py"],
        "project_dir": str(repo),
    })

    assert resp.status_code == 200, resp.text
    payload = resp.json()
    assert payload["added"] == [], payload
    assert payload["rejected_definitionless"], payload
    _assert_plan_untouched(plan_dir, before)


# ---------------------------------------------------------------------------
# 3. 门：计划在、计划书在、验证轮不在跑
# ---------------------------------------------------------------------------


def test_an_unknown_plan_is_a_404(plan_dir):
    """计划目录不存在 → 404 ``plan_not_found``。"""
    resp = _post("no-such-plan", {"obsolete": [{"id": "VP-001", "reason": "x"}]})

    assert resp.status_code == 404, resp.text
    assert resp.json()["error"] == "plan_not_found"


def test_a_plan_without_a_machine_plan_is_a_404(plan_id, plan_dir):
    """目录在、机器验证计划不在 → 404 ``verification_plan_not_found``。"""
    plan_dir.mkdir(parents=True, exist_ok=True)

    resp = _post(plan_id, {"obsolete": [{"id": "VP-001", "reason": "x"}]})

    assert resp.status_code == 404, resp.text
    assert resp.json()["error"] == "verification_plan_not_found"


def test_a_live_round_refuses_the_delta(plan_id, plan_dir, repo):
    """验证轮在跑 → 409 ``verification_round_running``，盘上不动。

    盘上那份机器计划是**这一轮**的验证对象：在它跑的时候换掉，这一轮与下一
    轮验的就不是同一批东西了。

    判据用**轮租约**（``verification_round.lock``）：它是跨进程的证据 ——
    一轮跑在另一个后端进程里、或者跑在后端重启之前，租约都还在。
    """
    _write_machine_plan(plan_dir)
    before = (plan_dir / MACHINE_PLAN).read_bytes()

    # 一个**别的**活进程的 pid（不是本进程）—— 租约因此算"有人在跑"。
    holder_pid = os.getppid()
    assert holder_pid > 0 and holder_pid != os.getpid()
    lease_path = _verification_round_lock_path(plan_dir)
    lease_path.parent.mkdir(parents=True, exist_ok=True)
    heartbeat = datetime.now().isoformat()
    lease_path.write_text(
        json.dumps({
            "plan_id": plan_dir.name,
            "pid": holder_pid,
            "started_at": heartbeat,
            "heartbeat": heartbeat,
            "token": "test-token",
        }),
        encoding="utf-8",
    )

    resp = _post(plan_id, {
        "obsolete": [{"id": "VP-001", "reason": "判据写错了"}],
        "add": [_code_review_add(
            expected_result="审查对象：tests/security/test_db_permissions.py",
        )],
        "project_dir": str(repo),
    })

    assert resp.status_code == 409, resp.text
    assert resp.json()["error"] == "verification_round_running"
    _assert_plan_untouched(plan_dir, before)
