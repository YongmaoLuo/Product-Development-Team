"""晚收口把真跑结果合并回来时，必须刷新 ``deferred_vp_ids``（2026-12-07）。

事故
----
第 2 轮：64 个 VP 里 62 PASSED、VP-049 **真实失败**（整仓 nightly 门禁
exit 6）、VP-050 被延后。框架却在 2/4 轮就 ``loop_stopped``、``stop_reason``
为空、**零条修复任务** —— 第 3、4 轮从未被尝试。

根因（每一环都由本文件的用例钉住）
----------------------------------
1. 执行信封在**派发之前**就建好了（``executed_at=10:10:33``），而 VP-049
   10:16:35 才起跑 —— 信封里的 ``deferred_vp_ids == ["VP-049", "VP-050"]``
   是**派发前**算出来的。
2. 晚收口把真结论合并回来时（:meth:`Orchestrator._merge_dispatched_gate_results`）
   **只动条目、不动名单** —— 一个已经被真正派发并跑过的 VP 仍然留在
   ``deferred_vp_ids`` 里。
3. 报告层照抄这份陈旧名单（:func:`_deferred_gate_ids` 的第 3 条判据），
   把 VP-049 的 ``status`` 改成 ``DEFERRED``；因为 ``actual_result`` 非空，
   exit 6 的原文被保留 —— 「正文说 FAILED、status 说 DEFERRED」就是这么
   来的。
4. 专为这种情况写的负控 :func:`_restore_ran_gate_failures` 又拿**同一份
   名单**当「这一轮没跑」的证据，把 VP-049 直接跳过 —— 账本里那条 FAILED
   永远还原不回来。
5. 0 条 FAILED + 有 DEFERRED ⇒ ``overall_status = "SKIPPED"`` ⇒ 编排器判
   「本轮什么都没判」⇒ ``loop_stopped`` ⇒ 修复生成分支根本没走到。

契约（本文件钉住）
------------------
A. :meth:`_merge_dispatched_gate_results` 合并**晚收口**的真跑结果时，必须
   同步刷新 ``deferred_vp_ids``：一个被真正派发并跑过的 VP 不再是 deferred。
   —— 判据是「它被派发了**并且**合并进来的条目带着一条真结论」。
B. :func:`_restore_ran_gate_failures` 以「这个 VP 本轮到底有没有真跑」为准
   （账本里那条 FAILED，且**不是**从别的轮次复用来的），不再拿那份可能
   陈旧的名单当「没跑」的证据。
C. 两条保护，缺一不可：
   * 真延后的 VP 仍然是 ``DEFERRED``（它的需求偏离照样被摘掉）；
   * 从别的轮次**复用**来的结论不算「本轮跑过」—— 它不得被还原成 FAILED。
"""

from __future__ import annotations

import json
import sys
from pathlib import Path
from typing import Any, Dict, List

_BACKEND_DIR = Path(__file__).resolve().parents[2]
if str(_BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(_BACKEND_DIR))

from verification_agent import VerificationAgent  # noqa: E402

#: The gate that really ran and really failed in the incident.
RAN_GATE = "VP-049"

#: The gate that really was deferred (its prerequisite had not passed).
DEFERRED_GATE = "VP-050"

#: A Phase 1 point that passed — the round's context, not the subject.
CORE_POINT = "VP-001"


# ---------------------------------------------------------------------------
# The fixtures — the incident's shapes, verbatim
# ---------------------------------------------------------------------------


def _vp(vp_id: str, **extra: Any) -> Dict[str, Any]:
    """一条验证点（计划 schema）。"""
    vp = {
        "id": vp_id,
        "method": "automated_test",
        "title": f"vp {vp_id}",
        "expected_result": "通过",
        "test_command": f"pytest tests/{vp_id}.py",
    }
    vp.update(extra)
    return vp


def _points() -> List[Dict[str, Any]]:
    """计划里的三条验证点：一条 Phase 1，两条 Phase 2 全量关卡。"""
    return [
        _vp(CORE_POINT),
        _vp(RAN_GATE, verification_phase=2, phase_order=1,
            method="full_ci", title="全量 Nightly CI"),
        _vp(DEFERRED_GATE, verification_phase=2, phase_order=2,
            method="e2e", title="全量 E2E"),
    ]


def _deferred_ledger_entry(vp_id: str) -> Dict[str, Any]:
    """账本里一条「本轮没被问过」的关卡条目（投影层写下的形状）。"""
    return {
        "id": vp_id,
        "status": "DEFERRED",
        "actual_result": (
            "本轮没被问过：Phase 2 全量关卡本轮延后"
            "（前置关卡未通过，它没有被派发）"
        ),
        "evidence": json.dumps({"gate": "verification_phase_2", "deferred": True}),
    }


def _ran_failed_ledger_entry(
    vp_id: str = RAN_GATE, *, reused_from_round: Any = None,
) -> Dict[str, Any]:
    """账本里一条**真跑过并红了**的条目（``reused_from_round`` 见下）。"""
    return {
        "id": vp_id,
        "status": "FAILED",
        "actual_result": "full_ci exit_code=6：整仓 nightly 门禁失败",
        "evidence": json.dumps({"vp_id": vp_id, "exit_code": 6}),
        "failure_class": "deliverable_defect",
        "failed_assertions": ["exit_code:6", "signal:gate_failed"],
        # ``None`` = 本轮真跑（缺这个字段也是本轮真跑）。
        "reused_from_round": reused_from_round,
    }


def _envelope_before_the_late_close() -> Dict[str, Any]:
    """派发**之前**建好的那份执行信封 —— 名单是派发前算的。"""
    return {
        "verification_points": _points(),
        "execution_results": [
            {
                "id": CORE_POINT, "status": "PASSED",
                "actual_result": "ok", "evidence": "exit_code=0",
            },
            _deferred_ledger_entry(RAN_GATE),
            _deferred_ledger_entry(DEFERRED_GATE),
        ],
        "executed_at": "2026-12-07T10:10:33",
        "deferred_vp_ids": [RAN_GATE, DEFERRED_GATE],
    }


def _rebuilt_after_the_late_dispatch() -> Dict[str, Any]:
    """晚收口之后按执行器重建的那份 —— 派发层的真结论在里面。"""
    return {
        "verification_points": _points(),
        "execution_results": [
            {
                "id": CORE_POINT, "status": "PASSED",
                "actual_result": "ok", "evidence": "exit_code=0",
            },
            _ran_failed_ledger_entry(RAN_GATE),
        ],
        "executed_at": "2026-12-07T10:27:32",
    }


def _envelope_with_a_stale_deferred_list() -> Dict[str, Any]:
    """账本已经带着真跑的 FAILED，但名单**仍然陈旧**的那份信封。

    这不是假想：``deferred_vp_ids`` 全仓只有投影层一个写点，而信封是**持久化**
    的 —— 一份从库里读回来的旧信封（上一轮写的、或者晚收口没走合并路径）
    照样能带着这份矛盾进报告层。Fix B 治的就是这一份。
    """
    envelope = _envelope_before_the_late_close()
    envelope["execution_results"] = [
        {
            "id": CORE_POINT, "status": "PASSED",
            "actual_result": "ok", "evidence": "exit_code=0",
        },
        _ran_failed_ledger_entry(RAN_GATE),
        _deferred_ledger_entry(DEFERRED_GATE),
    ]
    return envelope


def _judgment_report() -> Dict[str, Any]:
    """判定 LLM 交回来的那份报告 —— 它照着账本写 VP-049 是 FAILED。"""
    return {
        "overall_status": "FAILED",
        "summary": "VP-049 整仓 nightly 门禁 exit 6",
        "verification_results": [
            {
                "id": CORE_POINT, "status": "PASSED",
                "actual_result": "ok", "evidence": "exit_code=0",
            },
            {
                "id": RAN_GATE, "status": "FAILED",
                "actual_result": "nightly gate exited 6", "evidence": "exit_code=6",
            },
            {
                "id": DEFERRED_GATE, "status": "SKIPPED",
                "actual_result": "本轮没被问过", "evidence": "e",
            },
        ],
        "requirement_deviations": [
            {
                "verification_point_id": RAN_GATE,
                "type": "missing", "severity": "high",
                "description": "整仓门禁红",
            },
            {
                "verification_point_id": DEFERRED_GATE,
                "type": "missing", "severity": "high",
                "description": "本轮没跑",
            },
        ],
    }


def _make_agent(tmp_path: Path):
    """一个跑在临时计划目录上的 agent，判定层由 stub 回答。"""
    from unittest.mock import Mock

    plan_dir = tmp_path / "plan"
    plan_dir.mkdir(parents=True, exist_ok=True)
    project_dir = tmp_path / "project"
    project_dir.mkdir(parents=True, exist_ok=True)

    coding_tool = Mock()
    coding_tool.query_json.return_value = _judgment_report()
    return VerificationAgent(
        plan_dir=plan_dir, project_dir=project_dir, coding_tool=coding_tool,
    )


def _statuses(report: Dict[str, Any]) -> Dict[str, Any]:
    return {
        str(vr.get("id")): vr.get("status")
        for vr in (report.get("verification_results") or [])
    }


def _deviation_ids(report: Dict[str, Any]) -> List[str]:
    return [
        str(d.get("verification_point_id"))
        for d in (report.get("requirement_deviations") or [])
    ]


# ---------------------------------------------------------------------------
# A. 晚收口必须刷新 ``deferred_vp_ids``
# ---------------------------------------------------------------------------


def test_the_late_close_drops_a_dispatched_gate_from_the_deferred_list() -> None:
    """被真正派发并跑过的 VP，合并之后不再是 deferred。

    回归用例（摘掉 Fix A 必红）：合并前名单里有 VP-049，合并进来的派发层
    条目说它 FAILED —— 名单必须同步摘掉它。
    """
    merged = VerificationAgent._merge_dispatched_gate_results(
        _envelope_before_the_late_close(),
        _rebuilt_after_the_late_dispatch(),
        [RAN_GATE],
    )

    assert RAN_GATE not in merged["deferred_vp_ids"], (
        "一个已经被真正派发并跑过的 VP 不得继续留在 deferred_vp_ids 里；"
        f"名单是 {merged['deferred_vp_ids']!r}"
    )
    # The entry itself still carries the real conclusion — the merge is
    # not allowed to trade one truth for the other.
    entry = next(
        er for er in merged["execution_results"] if er.get("id") == RAN_GATE
    )
    assert entry["status"] == "FAILED", entry
    assert entry["failed_assertions"] == ["exit_code:6", "signal:gate_failed"], entry


def test_the_late_close_keeps_a_gate_it_never_dispatched_deferred() -> None:
    """负控：晚收口没派发的关卡，名字必须原封不动留在名单里。

    「没被派发」是这份名单唯一该管的事 —— 刷新名单不许顺手把真延后的
    关卡也摘掉（那会把一个没跑过的门禁报成跑过）。
    """
    merged = VerificationAgent._merge_dispatched_gate_results(
        _envelope_before_the_late_close(),
        _rebuilt_after_the_late_dispatch(),
        [DEFERRED_GATE],  # 派发的是另一条；它在本轮仍然被挡着
    )

    assert merged["deferred_vp_ids"] == [RAN_GATE, DEFERRED_GATE], (
        "没被派发的关卡不得被摘出 deferred_vp_ids；"
        f"名单是 {merged['deferred_vp_ids']!r}"
    )


def test_the_late_close_keeps_a_dispatched_gate_deferred_without_a_verdict() -> None:
    """负控：派发了、但重建的账本里**没有**它的结论 → 名单不动。

    「派发」不等于「跑出了结论」。名单的判据是「合并进来的条目带着一条真
    结论」，不是「它出现在 dispatched 里」—— 否则一次崩溃的派发会把一个
    什么都没问出来的关卡报成跑过。
    """
    rebuilt = _rebuilt_after_the_late_dispatch()
    rebuilt["execution_results"] = [
        er for er in rebuilt["execution_results"] if er.get("id") != RAN_GATE
    ]

    merged = VerificationAgent._merge_dispatched_gate_results(
        _envelope_before_the_late_close(), rebuilt, [RAN_GATE],
    )

    assert RAN_GATE in merged["deferred_vp_ids"], (
        "派发后没有拿到任何结论的关卡不得被摘出 deferred_vp_ids；"
        f"名单是 {merged['deferred_vp_ids']!r}"
    )


def test_the_report_keeps_a_late_dispatched_gate_failed(tmp_path: Path) -> None:
    """整条链：信封 → 晚收口合并 → 报告层 ⇒ VP-049 是 FAILED，不是 DEFERRED。

    这是事故本身。断言四件事：
      * VP-049 的 ``status`` 是 FAILED；
      * ``overall_status`` 不是 SKIPPED；
      * VP-049 的需求偏离**留在**报告里 —— 报告层按陈旧名单判它「本轮没被
        问过」时会连它的偏离一起摘掉，而负控还原只还原状态、不还原偏离；
      * 修复路径看得见这个失败。
    """
    agent = _make_agent(tmp_path)
    merged = VerificationAgent._merge_dispatched_gate_results(
        _envelope_before_the_late_close(),
        _rebuilt_after_the_late_dispatch(),
        [RAN_GATE],
    )

    report = agent.generate_verification_report(merged, retry_llm=1)
    statuses = _statuses(report)

    assert statuses.get(RAN_GATE) == "FAILED", (
        f"真跑过并红了的关卡不得被洗成 DEFERRED；报告是 {statuses!r}"
    )
    assert report.get("overall_status") != "SKIPPED", report.get("overall_status")
    assert report.get("overall_status") == "FAILED", report.get("overall_status")
    assert RAN_GATE in _deviation_ids(report), (
        f"真失败的需求偏离不得被当成「本轮没被问过」摘掉；{_deviation_ids(report)!r}"
    )
    # The gate that really was deferred stays deferred.
    assert statuses.get(DEFERRED_GATE) == "DEFERRED", statuses
    assert DEFERRED_GATE not in _deviation_ids(report), _deviation_ids(report)

    # The repair path sees it: this is the extraction the orchestrator
    # feeds repair-task generation from.
    from verification.orchestrator import VerificationOrchestrator

    orchestrator = VerificationOrchestrator.__new__(VerificationOrchestrator)
    failed = orchestrator._extract_failed_vps_with_evidence(report)
    assert RAN_GATE in failed, (
        f"修复路径必须看得见这个真失败；它看见的是 {sorted(failed)!r}"
    )
    assert DEFERRED_GATE not in failed, sorted(failed)


# ---------------------------------------------------------------------------
# B. 负控以「本轮到底有没有真跑」为准，不以那份名单为准
# ---------------------------------------------------------------------------


def test_the_report_restores_a_ran_gate_under_a_stale_deferred_list(
    tmp_path: Path,
) -> None:
    """名单陈旧、账本说真跑过并红了 ⇒ 报告仍然是 FAILED。

    回归用例（摘掉 Fix B 必红）：``deferred_vp_ids`` 是一份**持久化**的
    投影答案，全仓只有投影层一个写点 —— 一份从库里读回来的旧信封照样能
    带着「名单说延后、账本说 FAILED」的矛盾进报告层。负控的判据必须是
    「这个 VP 本轮到底有没有真跑」，不能是那份名单。
    """
    agent = _make_agent(tmp_path)
    envelope = _envelope_with_a_stale_deferred_list()
    assert RAN_GATE in envelope["deferred_vp_ids"], "这份信封必须是陈旧的"

    report = agent.generate_verification_report(envelope, retry_llm=1)
    statuses = _statuses(report)

    assert statuses.get(RAN_GATE) == "FAILED", (
        f"账本里的真失败必须还原成 FAILED；报告是 {statuses!r}"
    )
    assert report.get("overall_status") == "FAILED", report.get("overall_status")


def test_a_conclusion_reused_from_another_round_is_not_restored(
    tmp_path: Path,
) -> None:
    """负控：从别的轮次**复用**来的 FAILED 不算「本轮跑过」。

    ``reused_from_round`` 是账本里「这条结论属于哪一轮」的唯一凭据
    （``None`` / 缺字段 = 本轮真跑）。一条复用来的结论证明的是**上一轮**
    跑过 —— 它不得把一个本轮没跑的关卡还原成 FAILED。
    """
    agent = _make_agent(tmp_path)
    envelope = _envelope_with_a_stale_deferred_list()
    envelope["execution_results"] = [
        er if er.get("id") != RAN_GATE
        else _ran_failed_ledger_entry(RAN_GATE, reused_from_round=1)
        for er in envelope["execution_results"]
    ]

    report = agent.generate_verification_report(envelope, retry_llm=1)
    statuses = _statuses(report)

    assert statuses.get(RAN_GATE) == "DEFERRED", (
        f"复用来的结论不算本轮跑过，不得还原成 FAILED；报告是 {statuses!r}"
    )
    assert report.get("overall_status") != "FAILED", report.get("overall_status")


def test_a_gate_that_really_was_deferred_stays_deferred(tmp_path: Path) -> None:
    """负控：真延后的关卡不得被负控顺手还原成失败。

    这条钉住「不会把真延后的 VP 误判成跑过」：账本里它是 DEFERRED，
    没有任何东西说它本轮跑过 —— 报告必须是 DEFERRED，偏离必须被摘掉。
    """
    agent = _make_agent(tmp_path)
    envelope = _envelope_before_the_late_close()  # 两条关卡都真延后

    report = agent.generate_verification_report(envelope, retry_llm=1)
    statuses = _statuses(report)

    assert statuses.get(RAN_GATE) == "DEFERRED", statuses
    assert statuses.get(DEFERRED_GATE) == "DEFERRED", statuses
    assert RAN_GATE not in _deviation_ids(report), _deviation_ids(report)
    assert DEFERRED_GATE not in _deviation_ids(report), _deviation_ids(report)


# ---------------------------------------------------------------------------
# C. ``confirmed_defects`` —— 写边界读它，判定层必须写它
# ---------------------------------------------------------------------------
#
# 生产读者只有一个，但它是活的：写边界的
# ``VerificationPersistenceManager._build_repair_records`` 拿
# ``confirmed_defects[]`` 的 ``vp_id`` / ``repair_task_id`` 去和计划任务的
# commit 对账。判定层原先从不写这个字段，写边界于是把它补成 ``[]`` ——
# 一份有真失败的报告，在那个读者眼里和一份没有失败的报告长得一模一样。


def _defect_vp_ids(report: Dict[str, Any]) -> List[str]:
    return [
        str(d.get("vp_id"))
        for d in (report.get("confirmed_defects") or [])
        if isinstance(d, dict)
    ]


def test_a_really_failed_gate_is_a_confirmed_defect() -> None:
    """终态 FAILED 的条目必须进 ``confirmed_defects``。

    回归用例（摘掉 Fix C 必红）：写边界读这个字段，而判定层原先从不写它
    —— 读者拿到的是 ``[]``，一份有真失败的报告和一份没有失败的报告在它
    眼里没有区别。
    """
    from verification_agent import _confirmed_defects

    report = {
        "verification_results": [
            {"id": CORE_POINT, "status": "PASSED"},
            {
                "id": RAN_GATE, "status": "FAILED",
                "failure_class": "deliverable_defect",
            },
            {"id": DEFERRED_GATE, "status": "DEFERRED"},
        ]
    }

    defects = _confirmed_defects(report)

    assert _defect_vp_ids({"confirmed_defects": defects}) == [RAN_GATE], defects
    # The reader joins on these two names; both must be there.
    assert defects[0]["repair_task_id"] == "", (
        "本轮确认的缺陷此刻还没有修复任务 —— 留空，读者会按 vp_id 去找；"
        f"写成了 {defects[0]['repair_task_id']!r} 是在编一个不存在的任务"
    )


def test_a_class_that_buys_no_repair_task_is_not_a_confirmed_defect() -> None:
    """负控：``infra`` / ``criterion_defect`` 不是缺陷。

    这两类框架明说**不生成修复任务**（该重试的是验证本身 / 该由人重新表达
    判据）。把它们算成缺陷，等于给一份不会有人修的东西开一条修复记录。
    """
    from verification_agent import _confirmed_defects

    report = {
        "verification_results": [
            {"id": "VP-INFRA", "status": "FAILED", "failure_class": "infra"},
            {
                "id": "VP-CRITERION", "status": "FAILED",
                "failure_class": "criterion_defect",
            },
            {
                "id": RAN_GATE, "status": "FAILED",
                "failure_class": "deliverable_defect",
            },
        ]
    }

    defects = _confirmed_defects(report)

    assert _defect_vp_ids({"confirmed_defects": defects}) == [RAN_GATE], defects


def test_the_report_carries_the_confirmed_defect_end_to_end(
    tmp_path: Path,
) -> None:
    """整条链：信封 → 报告层 ⇒ ``confirmed_defects`` 里有 VP-049。

    跑在所有还原之后：真延后的 VP-050 是 DEFERRED，不进名单；真跑真红的
    VP-049 进名单。
    """
    agent = _make_agent(tmp_path)
    merged = VerificationAgent._merge_dispatched_gate_results(
        _envelope_before_the_late_close(),
        _rebuilt_after_the_late_dispatch(),
        [RAN_GATE],
    )

    report = agent.generate_verification_report(merged, retry_llm=1)

    assert _defect_vp_ids(report) == [RAN_GATE], (
        f"真失败必须出现在 confirmed_defects 里；报告是 {report.get('confirmed_defects')!r}"
    )
