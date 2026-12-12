"""2026-12-12（第二轮复审）—— 偏离与失败只有一个定义。

上一轮修的是「修复候选」这一层：``requirement_deviations`` 进得了
``extract_failed_vps_with_paths``。但**判定、终局、指纹、负控、终端清单**
这五处各写各的「什么算失败」，于是同一份报告有五个答案：

* 判定层：``overall_status = PASSED``（``_derive_overall_status`` 不看偏离）
  → ``check_cycle_conditions`` 直接走 passed，修复路径根本不跑；
* 负控闸门：偏离点的 ``evidence_command`` **本来就是绿的**（它通过了自己的
  检查才叫偏离）→ 闸门判 GREEN → ``rejected_unverifiable`` → 不派发 →
  重生成还是同一条绿命令 → 修复任务为空 → ``failures_without_repair_tasks``；
* 偏离条目硬编码 ``definition_missing=False`` → 计划没定义的点也买一条修复
  任务，而同一个点以 FAILED 出现时会被判 criterion_defect 拒掉；
* 终局的失败清单按「最新条目是不是 PASSED」过滤 → 偏离点被滤掉 → HITL
  问题里「失败点」为空；
* triage 拿 ``status: PASSED, actual_result: ok`` 当失败证据 → 评审看到的
  不是偏离文本；
* 同指纹上限只走 FAILED/timeout/SPLIT → 偏离点永远撞不上上限；
* 偏离自带的 ``evidence`` 被丢掉 → 修复 prompt 读不到失败输出。

本文件钉住 9 条修复，并且**每条都从生产入口走**（``check_cycle_conditions``
→ 真 reader → 真分流 → 真负控 → 真终局），只 mock 掉 LLM 那一步。

覆盖
----
1. 【阻断】PASSED 短路绕过偏离
2. 【阻断】负控闸门拒掉偏离修复任务
3. 【高】偏离条目的 ``definition_missing``
4. 【高】终局失败清单含偏离点
5. 【高】triage payload 含偏离文本
6. 【中】同指纹上限对偏离生效
7. 【中】偏离自带的 ``evidence`` 不丢
8. 【低】日志在路由之后才说「treated as failures」
9. 【架构】六处消费方共用同一个导出
"""

from __future__ import annotations

import json
import shlex
import sys
from pathlib import Path
from typing import Any, Dict, List, Optional
from unittest.mock import patch

import pytest

_BACKEND_DIR = Path(__file__).resolve().parents[2]
if str(_BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(_BACKEND_DIR))

from repair_generator import (  # noqa: E402
    RepairTaskAssembler,
    select_repairable_failed_vps,
)
from verification.orchestrator import VerificationOrchestrator  # noqa: E402
from verification.verification_report_reader import (  # noqa: E402
    extract_failed_vps_from_report,
    extract_failed_vps_with_paths,
    requirement_deviation_entries,
)


PLAN_ID = "plan-deviation-single-set"

#: The commands the negative control **runs** in the fixture's tree.
#:
#: They name the running interpreter explicitly.  A bare ``pytest`` is
#: only on PATH when the ambient environment happens to put it there,
#: and the CI lane runs pytest through the project venv
#: (``backend/.venv/bin/python3 -m pytest``) — where the bare ``pytest``
#: is **not** on PATH.  The gate read the command's exit 127 as "the
#: command never ran" and called the task *inconclusive* rather than
#: green, so the two tests that assert the gate's verdict failed in CI
#: and passed on a laptop.  Naming the interpreter makes the command
#: mean the same thing everywhere.
GREEN_COMMAND = (
    f"{shlex.quote(sys.executable)} -m pytest tests/test_ok.py -q"
)
RED_COMMAND = (
    f"{shlex.quote(sys.executable)} -m pytest tests/test_broken.py -q"
)

DEVIATION_ONE = "交付物内部文档口径未随实现更新：模块 docstring 仍写着过期说法。"
DEVIATION_TWO = "调度侧与解析器的对照用例退化为自指比对，测试契约偏离。"
DEVIATION_EVIDENCE = "assert docstring is up to date\nE   AssertionError: stale"


# ---------------------------------------------------------------------------
# Helpers — the artefacts on disk
# ---------------------------------------------------------------------------


def _plan_points(
    *vp_ids: str,
    test_command: str = "",
    commands: Optional[Dict[str, str]] = None,
) -> Dict[str, Any]:
    points = []
    for vp_id in vp_ids:
        point = {
            "id": vp_id,
            "title": f"point {vp_id}",
            "priority": "high" if vp_id == "VP-001" else "medium",
            "verification_method": "automated_test",
        }
        command = (commands or {}).get(vp_id, test_command)
        if command:
            point["evidence_command"] = command
        points.append(point)
    return {"verification_points": points}


def _deviation(
    vp_id: str,
    description: str,
    *,
    deviation_type: str = "changed",
    severity: str = "low",
    evidence: str = "",
) -> Dict[str, Any]:
    deviation: Dict[str, Any] = {
        "verification_point_id": vp_id,
        "type": deviation_type,
        "description": description,
        "severity": severity,
    }
    if evidence:
        deviation["evidence"] = evidence
    return deviation


def _passed(vp_id: str) -> Dict[str, Any]:
    return {
        "id": vp_id, "status": "PASSED",
        "actual_result": "ok", "evidence": "e",
    }


@pytest.fixture
def plan_dir(tmp_path):
    d = tmp_path / "plans" / PLAN_ID
    d.mkdir(parents=True, exist_ok=True)
    return d


def _write(plan_dir: Path, report: Dict[str, Any], plan: Dict[str, Any]):
    (plan_dir / "verification_report.json").write_text(
        json.dumps(report, ensure_ascii=False), encoding="utf-8"
    )
    (plan_dir / "verification_plan.json").write_text(
        json.dumps(plan, ensure_ascii=False), encoding="utf-8"
    )


def _read_report(plan_dir: Path) -> Dict[str, Any]:
    return json.loads(
        (plan_dir / "verification_report.json").read_text(encoding="utf-8")
    )


# ---------------------------------------------------------------------------
# The orchestrator double — the same shape the previous round's e2e used
# ---------------------------------------------------------------------------


class _Tool:
    """A coding tool that wants to split everything, and repairs it."""

    def __init__(self):
        self.prompts: List[str] = []

    def query_json(self, prompt, system_instruction, timeout=None):
        self.prompts.append(prompt)
        if "repair 或 split" in prompt:
            return {"decisions": [{
                "vp_id": vp_id, "action": "split",
                "split_hint": "by_directory", "reason": "整树太大",
            } for vp_id in ("VP-001", "VP-002")]}
        return {"tasks": [{
            "failed_vp_id": vp_id,
            "title": f"修 {vp_id} 的偏离",
            "description": DEVIATION_ONE,
            "acceptance_criteria": "偏离消失",
            "files_to_modify": ["backend/agent.py"],
        } for vp_id in ("VP-001", "VP-002")]}


class _PlanState:
    def __init__(self):
        self.calls: List[str] = []

    def get_verification_round(self) -> int:
        return 4

    def get_verification_max_rounds(self) -> int:
        return 6

    def __getattr__(self, name):
        def _c(*a, **k):
            self.calls.append(name)
        return _c


class _Repo:
    def __init__(self):
        self.verdicts: List[Dict[str, Any]] = []

    def summary(self, plan_id):
        return {"verdicts": []}

    def append_verdict(self, plan_id, verdict):
        self.verdicts.append(verdict)


def _make_orchestrator(plan_dir, tmp_path, monkeypatch, *, tool=None):
    """An orchestrator wired to a temporary state db and a real tree.

    The tree is **real**: the negative control runs the tasks' commands in
    it, so an empty directory would make every command "red" for the wrong
    reason.  The previous round's e2e relied on exactly that accident
    (``pytest`` exiting 4 because there was no ``tests/`` directory), and
    this round's brief forbids it — so the tree here gets a test that
    genuinely fails and a command that genuinely passes.
    """
    project_dir = tmp_path / "proj"
    (project_dir / "tests").mkdir(parents=True)
    (project_dir / "tests" / "test_ok.py").write_text(
        "def test_ok():\n    assert True\n", encoding="utf-8"
    )
    (project_dir / "tests" / "test_broken.py").write_text(
        "def test_broken():\n    assert False\n", encoding="utf-8"
    )

    from state_machine.db.connection import open as open_db
    from state_machine.db.schema import migrate

    db = tmp_path / "state.db"
    conn = open_db(db)
    migrate(conn)
    conn.close()
    monkeypatch.setenv("PDT_STATE_DB_PATH", str(db))

    from vp_split import VpSplitter
    monkeypatch.setattr(
        VpSplitter, "collect_test_files",
        lambda self, scope, timeout=300: [
            "tests/visual/test_a.py", "tests/bench/test_b.py",
        ],
    )

    o = VerificationOrchestrator.__new__(VerificationOrchestrator)
    o.plan_dir = plan_dir
    o.project_dir = project_dir
    o.coding_tool = tool or _Tool()
    o.plan_state = _PlanState()
    o.verif_repo = _Repo()
    o._failure_history = {}
    o._previous_failed_ids = None
    o._consecutive_same_failure_rounds = 0
    o._MAX_CONSECUTIVE_SAME_FAILURE_ROUNDS = 3
    o._current_repair_tasks = []
    o._current_vp_splits = []
    o._waiting_for_user = False
    o._unjudged_streak = 0
    o._failure_fingerprints = {}
    o._failure_fingerprint_rules = {}
    o._same_fingerprint_runs = {}
    o._same_failure_counts = {}
    o._last_round = 0
    o.logger = None

    class _Gen:
        coding_tool = o.coding_tool

        def generate_repair_contents(self, failed_vps, round_number,
                                     previous_failure_feedback=None,
                                     repair_outcomes=None):
            from repair_generator import _build_repair_contents_prompt
            prompt = _build_repair_contents_prompt(
                failed_vps, round_number, plan_dir, project_dir,
                previous_failure_feedback=previous_failure_feedback,
                repair_outcomes=repair_outcomes,
            )
            return o.coding_tool.query_json(prompt, "", 600).get("tasks", [])

    o.repair_generator = _Gen()
    return o


@pytest.fixture
def deviation_orch(plan_dir, tmp_path, monkeypatch):
    """A round whose points all **passed** and which nevertheless deviates.

    ``overall_status`` is ``PASSED`` — the accident this round's first
    finding is about: the report said the round was fine while the same
    report listed two requirement deviations.
    """
    report = {
        "overall_status": "PASSED",
        "verification_results": [
            _passed("VP-001"),
            _passed("VP-002"),
        ],
        "requirement_deviations": [
            _deviation("VP-001", DEVIATION_ONE),
            _deviation("VP-002", DEVIATION_TWO),
        ],
    }
    _write(
        plan_dir, report,
        _plan_points("VP-001", "VP-002", test_command=GREEN_COMMAND),
    )
    return _make_orchestrator(plan_dir, tmp_path, monkeypatch)


# ---------------------------------------------------------------------------
# 1. 【阻断】PASSED 短路绕过偏离
# ---------------------------------------------------------------------------


def test_a_passed_round_with_deviations_is_not_judged_passed(deviation_orch):
    """``overall_status: PASSED`` + 2 偏离 → 不判 passed，进修复候选。

    生产入口：``check_cycle_conditions``。候选集合、终局判决都由真实代码
    算出，只 mock 掉 LLM 那一步。
    """
    report = _read_report(deviation_orch.plan_dir)

    result = deviation_orch.check_cycle_conditions(report, round_number=4)

    assert result["status"] != "passed", (
        "a round that carries requirement deviations is not a passed round — "
        f"got {result['status']!r}"
    )
    assert [t.get("failed_vp_id") for t in result["repair_tasks"]] == [
        "VP-001", "VP-002",
    ], result["repair_tasks"]
    assert result["stop_reason"] is None, result["stop_reason"]


def test_the_derived_overall_status_of_a_deviating_round_is_partial():
    """派生出来的轮次结论：有偏离就不是 PASSED。

    这是「单一真值」的那一处：报告的 ``overall_status`` 由这一份派生算
    出来，偏离进了派生，报告就不会再说谎。
    """
    from verification_agent import _derive_overall_status

    entries = [{"id": "VP-001", "status": "PASSED"}]
    deviations = [_deviation("VP-001", DEVIATION_ONE)]

    assert _derive_overall_status(entries, deviations) == "PARTIAL"
    # 没有偏离时，旧的判定一字不变。
    assert _derive_overall_status(entries, []) == "PASSED"
    assert _derive_overall_status(entries) == "PASSED"


def test_the_report_written_by_the_agent_says_partial_when_it_deviates():
    """报告落盘时，``overall_status`` 不能还写着 PASSED。"""
    from verification_agent import _derive_overall_status

    report_data = {
        "overall_status": "PASSED",
        "verification_results": [_passed("VP-001")],
        "requirement_deviations": [_deviation("VP-001", DEVIATION_ONE)],
    }
    # 判定层与报告层用的是同一份派生。
    report_data["overall_status"] = _derive_overall_status(
        report_data.get("verification_results", []),
        report_data.get("requirement_deviations"),
    )
    assert report_data["overall_status"] == "PARTIAL"


# ---------------------------------------------------------------------------
# 2. 【阻断】负控闸门会拒掉偏离修复任务
# ---------------------------------------------------------------------------


def test_a_deviation_task_with_a_green_command_is_still_dispatched(
    deviation_orch,
):
    """偏离任务 + 绿命令 → 仍然派发，并记下跳过理由。

    普通任务的负控行为**一字不变**：同样的绿命令在普通任务上仍然是
    ``rejected_unverifiable``。
    """
    green = GREEN_COMMAND
    deviation_task = {
        "id": "RT-1", "failed_vp_id": "VP-001",
        "test_command": green,
        "requirement_deviation": True,
        "requirement_deviation_only": True,
    }
    ordinary_task = {
        "id": "RT-2", "failed_vp_id": "VP-009",
        "test_command": green,
    }

    kept, records = deviation_orch._apply_negative_control(
        [deviation_task, ordinary_task], 4,
        failed_vps=[
            {"id": "VP-001", "requirement_deviation": True,
             "requirement_deviation_only": True},
        ],
    )

    # 偏离任务被派发。
    kept_ids = [t.get("id") for t in kept]
    assert "RT-1" in kept_ids, kept_ids
    deviation_record = next(r for r in records if r["task_id"] == "RT-1")
    assert deviation_record["status"] == (
        "negative_control_skipped_requirement_deviation"
    ), deviation_record
    assert deviation_record["dispatched"] is True, deviation_record

    # 普通任务**一字不变**：绿 → 拒掉、不派发。
    assert "RT-2" not in kept_ids, kept_ids
    ordinary_record = next(r for r in records if r["task_id"] == "RT-2")
    assert ordinary_record["status"] == "rejected_unverifiable", ordinary_record
    assert ordinary_record.get("dispatched") is None, ordinary_record


def test_a_point_that_failed_and_deviated_keeps_its_negative_control(
    deviation_orch,
):
    """FAILED **且**偏离 → 负控照旧判，不跳过。

    偏离标记有两种事实：「只偏离」（自己的检查通过了）与「既失败又偏离」
    （判决本身就是失败证据，命令是红的）。后者的闸门**一字不变** ——
    这一轮不允许放宽任何闸门。
    """
    green = GREEN_COMMAND
    both_task = {
        "id": "RT-3", "failed_vp_id": "VP-004",
        "test_command": green,
        "requirement_deviation": True,
        # 刻意**不**带 requirement_deviation_only：它既失败又偏离。
    }

    kept, records = deviation_orch._apply_negative_control(
        [both_task], 4,
        failed_vps=[
            {"id": "VP-004", "requirement_deviation": True},
        ],
    )

    assert [t.get("id") for t in kept] == [], kept
    record = next(r for r in records if r["task_id"] == "RT-3")
    assert record["status"] == "rejected_unverifiable", record


def test_a_deviation_repair_task_does_not_carry_the_points_green_command(
    plan_dir, tmp_path, monkeypatch,
):
    """装配器不给偏离任务盖该 VP 的（绿的）命令。

    VP 的命令是它**通过**的那条检查 —— 偏离正是「检查通过了，但交付物
    没做到要求说的那件事」。盖上去有两个致命后果：编排侧的负控读成绿
    → 拒掉任务；执行侧的 pre-flight 读成绿 → 跳过子 agent。
    """
    _write(
        plan_dir,
        {
            "overall_status": "PASSED",
            "verification_results": [_passed("VP-001")],
            "requirement_deviations": [_deviation("VP-001", DEVIATION_ONE)],
        },
        _plan_points("VP-001", test_command=GREEN_COMMAND),
    )
    failed_vps = extract_failed_vps_with_paths(
        plan_dir / "verification_report.json",
        plan_dir / "verification_plan.json",
    )
    assembler = RepairTaskAssembler(
        round_number=4,
        failed_vps=failed_vps,
        vp_test_commands={"VP-001": GREEN_COMMAND},
        plan_path=plan_dir / "verification_plan.json",
    )
    tasks = assembler.assemble([{
        "failed_vp_id": "VP-001",
        "title": "修 VP-001 的偏离",
        "description": DEVIATION_ONE,
        "acceptance_criteria": "偏离消失",
        "files_to_modify": ["backend/agent.py"],
    }])

    assert len(tasks) == 1, tasks
    assert tasks[0]["test_command"] == "", (
        "a deviation task must not carry the point's own (green) command: "
        f"{tasks[0]['test_command']!r}"
    )
    assert tasks[0].get("requirement_deviation") is True, tasks[0]


def test_the_deviation_round_dispatches_its_tasks_through_the_real_gate(
    deviation_orch,
):
    """端到端：偏离这一轮的任务**真的**过了负控，没有被拒。

    这一条不许靠「空 project_dir 让 pytest 退出 4」制造红色：偏离任务的
    命令是空的，负控根本不会去跑它 —— 它是被**跳过**的，不是被跑红的。
    """
    report = _read_report(deviation_orch.plan_dir)

    result = deviation_orch.check_cycle_conditions(report, round_number=4)

    assert result["repair_tasks"], result
    for task in result["repair_tasks"]:
        assert task.get("requirement_deviation") is True, task
    records = result.get("negative_control_records") or []
    assert records, "the round must record what the gate did"
    for record in records:
        assert record["status"] == (
            "negative_control_skipped_requirement_deviation"
        ), record


# ---------------------------------------------------------------------------
# 3. 【高】偏离条目硬编码 definition_missing=False
# ---------------------------------------------------------------------------


def test_a_deviation_about_an_undefined_point_is_not_a_repair_candidate(
    plan_dir,
):
    """计划只定义了 VP-001，偏离说的是 VP-999 → 不是修复候选。

    与 FAILED 路径**同源**：同一个点以 FAILED 出现时会被判
    criterion_defect 拒掉，以偏离出现时也必须一样。
    """
    _write(
        plan_dir,
        {
            "overall_status": "PASSED",
            "verification_results": [_passed("VP-001")],
            "requirement_deviations": [_deviation("VP-999", DEVIATION_ONE)],
        },
        _plan_points("VP-001"),
    )
    failed_vps = extract_failed_vps_with_paths(
        plan_dir / "verification_report.json",
        plan_dir / "verification_plan.json",
    )

    undefined = [vp for vp in failed_vps if vp["id"] == "VP-999"]
    assert undefined, failed_vps
    assert undefined[0]["definition_missing"] is True, undefined[0]

    repairable, filtered = select_repairable_failed_vps(failed_vps)
    assert "VP-999" not in [vp["id"] for vp in repairable], repairable
    refused = {item["id"]: item for item in filtered}
    assert "VP-999" in refused, filtered
    assert refused["VP-999"]["failure_class"] == "criterion_defect", refused


# ---------------------------------------------------------------------------
# 4. 【高】终局人类可见的失败清单漏掉偏离点
# ---------------------------------------------------------------------------


def test_the_terminal_failed_list_names_the_deviating_point(deviation_orch):
    """PASSED + 偏离 → 终局清单里必须有这个点。

    偏离把链停掉时，HITL 问题/终端 CPEA 里的「失败点」不能是空的。
    """
    report = _read_report(deviation_orch.plan_dir)

    failed_ids = deviation_orch._terminal_failed_vp_ids(
        report, deviation_orch._extract_failed_ids(report),
    )

    assert "VP-001" in failed_ids, failed_ids
    assert "VP-002" in failed_ids, failed_ids

    points = deviation_orch._terminal_failed_points(report, failed_ids)
    by_id = {p["id"]: p for p in points}
    assert "VP-001" in by_id, points
    assert DEVIATION_ONE in by_id["VP-001"]["verdict"], by_id["VP-001"]


# ---------------------------------------------------------------------------
# 5. 【高】triage 拿 PASSED 当失败证据
# ---------------------------------------------------------------------------


def test_the_triage_payload_carries_the_deviation_text(deviation_orch):
    """偏离点的 triage payload 必须带偏离文本，而不是 ``ok``。"""
    report = _read_report(deviation_orch.plan_dir)

    payload = deviation_orch._triage_vp_payload("VP-001", report)

    assert payload.get("requirement_deviation") is True, payload
    assert DEVIATION_ONE in str(payload.get("actual_result") or ""), payload
    assert payload.get("deviation") == DEVIATION_ONE, payload
    assert payload.get("deviation_type") == "changed", payload
    assert payload.get("deviation_severity") == "low", payload

    # 评审能引用到的那段「记录的失败文本」也必须带着偏离。
    history = deviation_orch._triage_failure_history("VP-001", report, 4)
    assert history, history
    assert DEVIATION_ONE in str(history[-1].get("actual_result") or ""), history


# ---------------------------------------------------------------------------
# 6. 【中】同指纹上限对偏离无效
# ---------------------------------------------------------------------------


def test_the_same_deviation_repeated_is_blocked_by_the_cap(deviation_orch):
    """同一偏离重复 2 次后，第 3 次撞上同指纹上限。

    上限是 :data:`_MAX_SAME_FINGERPRINT_REPAIRS`（2 次修复）：第 3 轮
    同一个指纹时，点被记成 ``blocked`` 并交给人。
    """
    report = {
        "overall_status": "PASSED",
        "verification_results": [_passed("VP-001")],
        "requirement_deviations": [_deviation("VP-001", DEVIATION_ONE)],
    }
    candidates = [{
        "id": "VP-001",
        "requirement_deviation": True,
        "failure_class": "deliverable_defect",
    }]

    for round_number in (1, 2, 3):
        deviation_orch._record_round_fingerprints(report, set())
        repairable, deferred = deviation_orch._route_failed_vps(
            list(candidates), round_number,
        )
        if round_number < 3:
            assert [vp["id"] for vp in repairable] == ["VP-001"], (
                f"round {round_number} must still repair the deviation"
            )
            assert deferred == [], deferred

    # 第 3 轮：同一个指纹修过 2 次 → 不再派修复任务，交给人。
    assert repairable == [], repairable
    assert deferred, deferred
    blocked = deferred[0]
    assert blocked["id"] == "VP-001", blocked
    assert blocked.get("blocked") is True, blocked


# ---------------------------------------------------------------------------
# 7. 【中】偏离自带的 evidence 被丢掉
# ---------------------------------------------------------------------------


def test_a_deviation_keeps_its_own_evidence(plan_dir):
    """带 evidence 的偏离 → 条目里能指到它。"""
    _write(
        plan_dir,
        {
            "overall_status": "PASSED",
            "verification_results": [_passed("VP-001")],
            "requirement_deviations": [
                _deviation("VP-001", DEVIATION_ONE,
                           evidence=DEVIATION_EVIDENCE),
            ],
        },
        _plan_points("VP-001"),
    )
    report_path = plan_dir / "verification_report.json"
    plan_path = plan_dir / "verification_plan.json"

    path_reader = extract_failed_vps_with_paths(report_path, plan_path)
    entry = next(vp for vp in path_reader if vp["id"] == "VP-001")
    # The path reader keeps the evidence as a **summary** (one line), so
    # the newlines are collapsed — the text itself must be there.
    assert "assert docstring is up to date" in entry["evidence_summary"], entry
    assert "AssertionError: stale" in entry["evidence_summary"], entry
    assert any(
        path.endswith("/requirement_deviations/0/evidence")
        for path in entry["evidence_paths"]
    ), entry["evidence_paths"]

    inline_reader = extract_failed_vps_from_report(report_path, plan_path)
    inline_entry = next(vp for vp in inline_reader if vp["id"] == "VP-001")
    assert inline_entry["evidence"] == DEVIATION_EVIDENCE, inline_entry
    assert str(inline_entry.get("evidence_path") or "").endswith(
        "/requirement_deviations/0/evidence"
    ), inline_entry


# ---------------------------------------------------------------------------
# 8. 【低】日志在路由之前就宣称「treated as failures」
# ---------------------------------------------------------------------------


def test_an_infra_terminal_with_a_deviation_is_not_called_treated(
    plan_dir, tmp_path, monkeypatch, capsys,
):
    """infra 终态 + 偏离 → 日志不把它算作 treated。

    这条日志说的是「这一轮当成失败来修了哪些点」，所以它必须只数**真的
    进了修复路径**的点。infra 终态的点会被 defer，根本没修。

    这一轮有三个点：

    * ``VP-001`` 通过了自己的检查，却偏离了要求 → 进修复路径；
    * ``VP-002`` 的环境先垮了（infra 终态），它也偏离了要求 → 被
      **defer**，不进修复路径；
    * ``VP-003`` 真失败了 → 让这一轮不被「全是 infra 终态」的出口提前
      结束（那个出口是另一道闸门，这里不碰它）。

    日志里必须出现 VP-001、**不能**出现 VP-002。
    """
    report = {
        "overall_status": "FAILED",
        "verification_results": [
            _passed("VP-001"),
            {
                "id": "VP-002",
                "status": "BLOCKED",
                "infrastructure_unresolved": True,
                "failure_terminal": "infrastructure_unresolved",
                "reason_code": "infrastructure_unresolved",
                "failure_class": "infra",
                "actual_result": "环境一直挂",
                "evidence": "e",
            },
            {
                "id": "VP-003",
                "status": "FAILED",
                "actual_result": "断言没成立",
                "evidence": "traceback",
            },
        ],
        "requirement_deviations": [
            _deviation("VP-001", DEVIATION_ONE),
            _deviation("VP-002", DEVIATION_TWO),
        ],
    }
    _write(
        plan_dir, report,
        _plan_points(
            "VP-001", "VP-002", "VP-003",
            commands={
                "VP-001": GREEN_COMMAND,
                "VP-002": GREEN_COMMAND,
                # 真失败的点配一条真红的命令。
                "VP-003": RED_COMMAND,
            },
        ),
    )
    orch = _make_orchestrator(plan_dir, tmp_path, monkeypatch)

    capsys.readouterr()
    orch.check_cycle_conditions(_read_report(plan_dir), round_number=4)
    out = capsys.readouterr().out

    treated = [
        line for line in out.splitlines() if "treated as failures" in line
    ]
    assert treated, out
    assert "VP-001" in treated[0], treated
    assert "VP-002" not in treated[0], (
        f"the infra terminal was deferred, so it must not be counted as "
        f"treated: {treated}"
    )


# ---------------------------------------------------------------------------
# 9. 【架构】六处消费方共用同一个导出
# ---------------------------------------------------------------------------


def test_every_failure_set_consumer_reads_the_same_set(deviation_orch):
    """同一份报告，六个消费方给出同一份失败集。

    * reader（path）—— 修复候选
    * ``_extract_failed_ids`` —— 同因计数
    * ``_extract_failed_vps_with_evidence`` —— 失败历史
    * ``_round_fingerprint_records`` —— 指纹
    * ``_terminal_failed_vp_ids`` —— 终局清单
    * ``_extract_failed_keys`` —— 决策键
    """
    report = _read_report(deviation_orch.plan_dir)
    expected = {"VP-001", "VP-002"}

    candidates = extract_failed_vps_with_paths(
        deviation_orch.plan_dir / "verification_report.json",
        deviation_orch.plan_dir / "verification_plan.json",
    )
    assert {vp["id"] for vp in candidates} == expected, candidates
    assert deviation_orch._extract_failed_ids(report) == expected
    assert {
        vp_id for vp_id, _class in deviation_orch._extract_failed_keys(report)
    } == expected
    assert set(
        deviation_orch._extract_failed_vps_with_evidence(report)
    ) == expected
    assert set(deviation_orch._round_fingerprint_records(report)) == expected
    assert set(
        deviation_orch._terminal_failed_vp_ids(
            report, deviation_orch._extract_failed_ids(report),
        )
    ) == expected


def test_the_one_export_is_the_only_place_that_reads_the_deviations():
    """结构护栏：编排器不自己读 ``requirement_deviations``。

    「单一真值」不是一句口号：编排器里**不允许**再出现一次直接的
    ``report.get("requirement_deviations")`` —— 每一处都得问那个导出。
    """
    source = (
        _BACKEND_DIR / "verification" / "orchestrator.py"
    ).read_text(encoding="utf-8")
    assert 'report.get("requirement_deviations"' not in source, (
        "the orchestrator must read the deviations through "
        "requirement_deviation_entries, not through the report"
    )
    assert 'report["requirement_deviations"]' not in source, (
        "the orchestrator must read the deviations through "
        "requirement_deviation_entries, not through the report"
    )


def test_the_export_computes_definition_missing_the_same_way_as_the_failed_path(
    plan_dir,
):
    """同一个规则：计划没定义的点，两条路径都判 criterion_defect。"""
    from verification.failure_history import failure_class_of

    _write(
        plan_dir,
        {
            "overall_status": "PASSED",
            "verification_results": [
                {"id": "VP-404", "status": "FAILED",
                 "actual_result": "x", "evidence": "y"},
            ],
            "requirement_deviations": [_deviation("VP-999", DEVIATION_ONE)],
        },
        _plan_points("VP-001"),
    )
    report = json.loads(
        (plan_dir / "verification_report.json").read_text(encoding="utf-8")
    )
    plan = {"VP-001": {"id": "VP-001"}}

    entries = requirement_deviation_entries(
        report, plan, plan_known=True, report_path=plan_dir / "verification_report.json",
    )
    assert entries, entries
    assert entries[0]["definition_missing"] is True, entries[0]
    assert entries[0]["failure_class"] == "criterion_defect", entries[0]

    # FAILED 路径：同一个规则。
    failed_class = failure_class_of(
        {"id": "VP-404"}, defined_vp_ids=set(plan), vp_id="VP-404",
    )
    assert failed_class == "criterion_defect", failed_class
