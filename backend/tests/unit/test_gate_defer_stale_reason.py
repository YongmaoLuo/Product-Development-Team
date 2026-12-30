"""门禁延后：理由不许撒谎 + 被延后的关卡必须补跑（2026-12-09）。

事故
----
一轮验证里，一个 Phase 2 全量关卡（VP-050）被记为 ``DEFERRED``，理由是
「Phase 1 的 VP-042 结论为 BLOCKED」—— 而**同一轮的报告里 VP-042 是
PASSED**（11:40:13 写下，带截图与 DOM 证据）。那一轮 89 个验证点里，
**只有 VP-050 一条事件都没有**：它从未被派发。

根因（两段）
------------
1. **生产路径写下的结论没有命令指纹。**
   ``VerificationExecutor._record_result``（``BaseExecutor.run`` 每个 VP 都走
   它）只盖了定义指纹 / 轮次戳 / 范围戳，**没有盖命令指纹**；而
   ``verification_verdict_provenance.is_stale`` 的规则是「**没有指纹 = 失效**」
   —— 于是重建执行器时 ``_backfill_index_lists_from_verdicts`` 把这些结论
   从裁决表与轮次表里**整条摘掉**。执行器于是看不见自己刚跑出来的 PASSED。

2. **门禁重算因此看不到阻塞者，于是保留旧理由且不派发。**
   ``rerun_deferred_gate_layers`` 的 else 分支（"只有账本知道、而执行器
   读不到阻塞者结论"）把账本里的旧理由**原样留着** —— 可那条旧理由点名的
   结论可能早已翻绿。理由落在报告里，留着它就是在撒谎。

契约（本文件钉住）
------------------
1. **跨装载可见性**：生产路径写下的结论，重建执行器之后**仍然可见**，
   ``is_stale`` 不判它失效，``_terminal_status_of`` 读得到它的 ``PASSED``。
2. **同轮补跑**：被门禁延后的关卡层，阻塞者翻绿之后，轮次收口时**必须**
   把它派发出去（返回值里含该关卡 id）。
3. **理由不撒谎**：账本里那条 ``DEFERRED`` 的理由**不许**出现「结论为
   BLOCKED / FAILED」这类与本轮最终报告冲突的措辞。

三条用例
--------
* ``test_a_verdict_written_by_the_production_path_survives_a_reload`` —— 契约 1
  （负控：把 ``_record_result`` 的指纹戳去掉，这条必须变红）；
* ``test_a_gate_layer_is_dispatched_after_its_blocker_turns_green`` —— 契约 2；
* ``test_a_deferral_reason_never_names_a_verdict_the_executor_cannot_see``
  —— 契约 3（**不依赖**契约 1 的修复：执行器读不到阻塞者时理由也必须改口）。
"""

from __future__ import annotations

import asyncio
import sys
from pathlib import Path
from typing import Any, Dict, List, Optional

_BACKEND_DIR = Path(__file__).resolve().parent.parent.parent
if str(_BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(_BACKEND_DIR))

from verification_executor import VerificationExecutor  # noqa: E402
from verification_verdict_provenance import (  # noqa: E402
    FINGERPRINT_FIELD,
    command_fingerprint,
    is_stale,
)


# ---------------------------------------------------------------------------
# Harness
# ---------------------------------------------------------------------------

_PLAN_ID = "plan-gate-defer"


def _vp(vp_id: str, method: str = "automated_test", **extra) -> Dict[str, Any]:
    """一条验证点（执行器 schema）。"""
    vp = {
        "id": vp_id,
        "method": method,
        "title": f"vp {vp_id}",
        "expected_result": "通过",
        "test_command": f"pytest tests/{vp_id}.py",
    }
    vp.update(extra)
    return vp


def _plan(*vps: Dict[str, Any]) -> Dict[str, Any]:
    return {"vps": list(vps)}


def _make_executor(
    plan: Dict[str, Any],
    tmp_path: Path,
    verdicts: Dict[str, str],
    *,
    round_no: Optional[int] = 1,
    verif_repo: Any = None,
):
    """执行器：runner 按 ``verdicts[vp_id]`` 返回状态。

    同一个 ``tmp_path`` 建出来的两个执行器共用一个 ``plan_dir``，所以第二个
    会把第一个写下的裁决从状态文件里读回来 —— **轮次续跑**就是这样看见
    上一段过程的结论的（也是「进程内的延后层表丢了、账本还在」的那一幕）。
    """
    plan_dir = tmp_path / "plan"
    plan_dir.mkdir(parents=True, exist_ok=True)
    calls: List[str] = []

    async def runner(vp: Dict[str, Any]) -> Dict[str, Any]:
        vp_id = vp["id"]
        calls.append(vp_id)
        return {
            "status": verdicts.get(vp_id, "PASSED"),
            "reasons": [f"{vp_id} stub"],
            "evidence": {},
        }

    executor = VerificationExecutor(
        verification_plan=plan,
        plan_id=_PLAN_ID,
        plan_dir=plan_dir,
        sub_agent_runner=runner,
        verif_repo=verif_repo,
        round_no=round_no,
    )
    return executor, calls


def _deferred_entries(executor: VerificationExecutor) -> List[Dict[str, Any]]:
    """本轮账本里所有 DEFERRED 条目。"""
    return [
        dict(verdict)
        for verdict in executor._current_round_bucket().values()
        if isinstance(verdict, dict)
        and str(verdict.get("status") or "") == "DEFERRED"
    ]


def _reason_blob(entry: Dict[str, Any]) -> str:
    """一条 DEFERRED 条目的全部理由文本。"""
    reasons = " ".join(str(r) for r in (entry.get("reasons") or []))
    return f"{reasons} {entry.get('actual_result') or ''}"


# ---------------------------------------------------------------------------
# 契约 1：跨装载可见性
# ---------------------------------------------------------------------------


def test_a_verdict_written_by_the_production_path_survives_a_reload(
    tmp_path: Path,
) -> None:
    """生产路径写下的结论，重建执行器之后**仍然可见**。

    这一条钉的是 :meth:`VerificationExecutor._record_result` —— 那是
    ``BaseExecutor.run`` 每个 VP 都走的**生产路径**。它以前只盖定义指纹 /
    轮次戳 / 范围戳，不盖**命令指纹**；而 ``is_stale`` 的规则是「没有指纹 =
    失效」，于是重建执行器时这些结论被整条摘掉 —— 执行器看不见自己刚跑
    出来的 PASSED。

    负控：把 ``_record_result`` 里的 ``verdict_provenance.stamp`` 去掉，
    这条必须变红。
    """
    plan = _plan(_vp("VP-042"))

    executor, calls = _make_executor(plan, tmp_path, {"VP-042": "PASSED"})
    asyncio.run(executor.run(max_parallel=1))
    assert "VP-042" in calls, "这条验证点必须真的跑过（生产路径）"

    written = executor._verdicts["VP-042"]
    assert written["status"] == "PASSED"
    assert FINGERPRINT_FIELD in written, (
        "生产路径写下的结论必须带上出处指纹 —— 「没有指纹 = 失效」的规则 "
        "会让它在重建之后被整条摘掉"
    )
    assert written[FINGERPRINT_FIELD] == command_fingerprint(
        executor._current_command_for("VP-042"),
    )

    # 重建执行器（同一个 plan_dir）—— 结论必须**仍然可见**。
    rebuilt, _ = _make_executor(plan, tmp_path, {})
    assert "VP-042" in rebuilt._verdicts, (
        "命令没变的结论在重建之后不许消失 —— 那是跨轮复用的前提"
    )
    assert is_stale(
        rebuilt._verdicts["VP-042"],
        rebuilt._current_command_for("VP-042"),
    ) is False, "命令没变 ⇒ 结论没过期"
    assert rebuilt._terminal_status_of("VP-042") == "PASSED", (
        "门禁重算读的就是这条结论：读不到它，被延后的关卡层就永远不派发"
    )


# ---------------------------------------------------------------------------
# 契约 2：同轮补跑
# ---------------------------------------------------------------------------


def test_a_gate_layer_is_dispatched_after_its_blocker_turns_green(
    tmp_path: Path,
) -> None:
    """阻塞者翻绿之后，轮次收口时那一层**必须**被派发出去。

    顺序就是事故里的顺序：

    1. Phase 1 的 VP-001 是 BLOCKED → Phase 2 关卡层被门禁延后；
    2. 阻塞者在本轮翻成 PASSED —— 走**生产路径**
       （``_record_result``，与 ``BaseExecutor.run`` 写结论的是同一个入口）；
    3. 执行器被重建（续跑 / 换进程 / 重启 —— 生产上真实发生过）；
    4. 轮次收口：``rerun_deferred_gate_layers`` **必须**把那一层派发出去。

    第 2 步走生产路径是承重的：那条命令的指纹必须跟着结论一起落盘，
    否则第 3 步的重建会把它当成「出处过期」整条丢掉（事故的根因）。
    """
    plan = _plan(
        _vp("VP-001"),
        _vp("VP-GATE", verification_phase=2, phase_order=1, title="全量 Nightly CI"),
    )

    # 1. 阻塞者没过 → 关卡层被延后。
    first, first_calls = _make_executor(
        plan, tmp_path, {"VP-001": "BLOCKED"}, round_no=1,
    )
    asyncio.run(first.run(max_parallel=1))
    assert "VP-GATE" not in first_calls, "阻塞者没过时关卡不得执行"
    assert first._verdicts["VP-GATE"]["status"] == "DEFERRED"

    # 2. 阻塞者在本轮翻成 PASSED —— 生产路径。
    first._record_result(
        "VP-001",
        {"status": "PASSED", "reasons": ["重试通过"], "evidence": {}},
    )

    # 3. 执行器重建（同一个 plan_dir、同一轮号）。
    second, second_calls = _make_executor(plan, tmp_path, {}, round_no=1)

    # 4. 轮次收口：那一层必须被派发出去。
    dispatched = asyncio.run(second.rerun_deferred_gate_layers())

    assert "VP-GATE" in dispatched, (
        f"阻塞者已经是终态成功，被延后的关卡层必须在本轮补跑；"
        f"实际派发了 {dispatched!r}"
    )
    assert "VP-GATE" in second_calls, "补跑必须真的执行，不许只是报告一下"
    assert second._verdicts["VP-GATE"]["status"] == "PASSED", (
        "补跑必须产出真实结论，不能还留着一条 DEFERRED"
    )


# ---------------------------------------------------------------------------
# 契约 3：理由不撒谎
# ---------------------------------------------------------------------------


def test_a_deferral_reason_never_names_a_verdict_the_executor_cannot_see(
    tmp_path: Path,
) -> None:
    """执行器读不到阻塞者的结论时，理由**不许**点名一个结论状态。

    构造的是事故里的那一幕：**阻塞者在本轮报告里是 PASSED，但执行器读不到
    它的结论**。两层账本撕裂时，门禁重算算出来的理由是「…尚未产生结论」
    —— 执行器此刻掌握的事实。账本里那条旧理由（「… 结论为 BLOCKED」）说的是
    **当时**的阻塞者，它可能早已翻绿；留着它就是在撒谎。

    这一条**不依赖**「生产路径盖指纹」那条修复：即使执行器因为别的原因
    读不到阻塞者（例如计划改写了验收命令，结论的出处对不上了），理由也
    必须改口成当前事实。
    """
    from state_machine.db.connection import open as open_db
    from state_machine.db.schema import migrate
    from state_machine.repositories.verification_repository import (
        VerificationRepository,
    )

    db_path = tmp_path / "pdt.db"
    conn = open_db(db_path)
    try:
        migrate(conn)
        repo = VerificationRepository(conn)
        repo.insert(_PLAN_ID, "running")
        repo.init_round(_PLAN_ID, round_n=1, max_rounds=3)

        plan = _plan(
            _vp("VP-001"),
            _vp("VP-GATE", verification_phase=2, phase_order=1, title="全量 Nightly CI"),
        )

        # 1. 阻塞者是 BLOCKED → 关卡层被延后，理由点名当时的阻塞者。
        first, first_calls = _make_executor(
            plan, tmp_path, {"VP-001": "BLOCKED"}, round_no=1, verif_repo=repo,
        )
        asyncio.run(first.run(max_parallel=1))
        assert "VP-GATE" not in first_calls
        assert first._verdicts["VP-GATE"]["status"] == "DEFERRED"
        assert "结论为 BLOCKED" in _reason_blob(first._verdicts["VP-GATE"]), (
            "延后理由必须点名**当时**的阻塞者"
        )

        # 2. 计划改写了 VP-001 的验收命令 —— 它的结论的出处对不上了，
        #    重建之后执行器会把它当成「出处过期」摘掉（于是读不到它）。
        changed = _plan(
            _vp("VP-001", test_command="pytest tests/VP-001.py --rerun"),
            _vp("VP-GATE", verification_phase=2, phase_order=1, title="全量 Nightly CI"),
        )
        second, _ = _make_executor(
            changed, tmp_path, {}, round_no=1, verif_repo=repo,
        )
        assert "VP-001" not in second._verdicts, (
            "出处对不上的结论在重建之后会被摘掉 —— 这一条用例要的就是这个形态"
        )

        # 3. 阻塞者在本轮翻绿了 —— 落库（报告读的就是这份账）。
        repo.append_verdict(_PLAN_ID, {
            "vp_id": "VP-001",
            "status": "PASSED",
            "worker_id": "other",
            "seq": 99,
            "reasons": ["重试通过"],
            "evidence": {},
        })
        # 2026-12-30：裁决住在账本里（``plan_verdict_ledger``），旧的
        # ``verdicts`` 列从 v8 起是空的。
        stored = [
            v for v in repo.verdicts(_PLAN_ID)
            if isinstance(v, dict) and v.get("vp_id") == "VP-001"
        ]
        assert stored and stored[-1].get("status") == "PASSED", (
            "本轮的账本里阻塞者是 PASSED —— 这正是旧理由所冲突的那一条"
        )

        # 4. 轮次收口：执行器读不到阻塞者 ⇒ 理由必须改口成当前事实。
        asyncio.run(second.rerun_deferred_gate_layers())

        for entry in _deferred_entries(second):
            blob = _reason_blob(entry)
            assert "结论为 BLOCKED" not in blob, (
                f"理由不许点名一个与本轮报告冲突的结论：{blob!r}"
            )
            assert "结论为 FAILED" not in blob, (
                f"理由不许点名一个与本轮报告冲突的结论：{blob!r}"
            )
    finally:
        conn.close()
