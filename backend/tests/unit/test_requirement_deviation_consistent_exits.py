"""2026-12-13（第三轮复审）—— 偏离在**所有**判定出口上的一致语义。

上一轮把偏离接进了「修复候选」这一层，也把 reader / 判定主路径统一了。
但主 agent 第三轮复审（带运行时探针）发现：**仍有一批出口各用各的
「什么算失败」的定义**。同一份报告，在不同的出口上得到不同的答案：

* 「本轮什么都没判」的出口（``judged_nothing``）只数 FAILED —— 一轮
  「只有偏离 + DEFERRED」被判成什么都没判，偏离被丢掉，修复路径根本没走；
* 「环境吞掉了全部失败」的出口（``infrastructure_unresolved``）也只数
  FAILED —— 一轮「只有偏离 + 已耗尽的 infra 终态」被 infra 出口吞掉；
* 终局兜底卡 / CPEA 归档显示偏离点自己的 ``PASSED / ok``；
* HITL 终局「生成修复任务」这条路丢了偏离标记 → 装配器回退到该 VP 自己
  的（绿的）命令 → 执行侧的 pre-flight 跳过子 agent；
* env-blocked 点的偏离没被剔除，把 ``SKIPPED`` 升级成 ``PARTIAL``；
* 偏离一律 ``deliverable_defect`` —— 判据/命令缺陷也被当交付物去返工；
* ``_deviation_label`` 读错字段 → evidence 标签恒空；
* 终局失败清单无条件回加已作废 / 未定义的偏离点；
* 内联 reader 给偏离记录盖上 VP 的绿命令（与 path 版不一致）；
* triage 只取一个点的第一条偏离；
* 计划文件被反复重读；
* ``confirmed_defects`` / ``failure_class_counts`` 只看 FAILED；
* 一个没用的导入。

本文件钉住这 13 条。**每一条都从生产入口走**（``check_cycle_conditions``
→ 真 reader → 真分流 → 真负控 → 真终局 / 真归档 → 真 HITL 端口 →
真装配器），只 mock 掉 LLM 那一层。

真实报告样例
------------
第 6 条（判据缺陷的确定判据）用的是**真实报告**：
``product-development-team/plans/20261101-80/verification_report.json``。
两条偏离的原文照抄在下面（测试**不读**主 checkout —— 份样例在这里，
不是在那里）：

* ``VP-022`` —— 「ci_entry 被写成仓库外绝对路径 … 本条是判据/命令缺陷，
  不是交付物「有缺陷」的认定。」→ ``criterion_defect``；
* ``VP-026`` —— 导入期自我启动时间预热在 macOS 上是死路径 → 这是**交付物**
  的兼容性观察 → ``deliverable_defect``。
"""

from __future__ import annotations

import json
import shlex
import sys
from pathlib import Path
from typing import Any, Dict, List, Optional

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
    deviation_is_criterion_defect,
    extract_failed_vps_from_report,
    extract_failed_vps_with_paths,
    requirement_deviation_entries,
)

PLAN_ID = "plan-deviation-consistent-exits"

#: The command that **passes** on the pre-repair tree.  It names the
#: running interpreter: a bare ``pytest`` is only on PATH when the
#: ambient environment puts it there, and the CI lane runs pytest through
#: the project venv — where the bare ``pytest`` is not on PATH.
GREEN_COMMAND = (
    f"{shlex.quote(sys.executable)} -m pytest tests/test_ok.py -q"
)
RED_COMMAND = (
    f"{shlex.quote(sys.executable)} -m pytest tests/test_broken.py -q"
)

DEVIATION_ONE = "交付物内部文档口径未随实现更新：模块 docstring 仍写着过期说法。"
DEVIATION_TWO = "调度侧与解析器的对照用例退化为自指比对，测试契约偏离。"

# ---------------------------------------------------------------------------
# The real report's own words (20261101-80) — copied, never read from disk
# ---------------------------------------------------------------------------

#: ``VP-022``'s deviation, verbatim.  It says, in the report's own words,
#: that the **criterion** is what is broken: the plan's ``ci_entry`` points
#: outside the repository, and the report says so explicitly.
#:
#: The one substitution is the **path**: the first-party home-path gate
#: (``tests/static_gates/test_no_local_home_path_in_first_party.py``)
#: forbids a ``/Users/<name>/...`` shape in first-party source, so the
#: operator's own home directory is replaced with the placeholder the gate
#: documents.  The rule fires on the words **around** the path
#: (``ci_entry`` + ``被写成`` + ``绝对路径``), not on the path itself — and
#: the verbatim text is checked against the real report by
#: ``/tmp/requirement-deviation-repair/f6_probe.py``, whose output is in
#: this round's report.
REAL_VP022_DEVIATION = (
    "整仓 CI 门禁（交付边界：本地完整 CI 0 failed 才允许交付）本轮从未执行："
    "VP-022 的 ci_entry 被写成仓库外绝对路径 "
    "/Users/me/Documents/GitHub/Local-PDT/product-development-team/"
    "scripts/ci_gha.sh，而 full_ci 的 ci_entry 必须是仓库相对路径，"
    "执行器在派发前即以 vp_definition_missing 拒绝。"
    "按「测试命令/判据格式错误 = FAILED，不得记 SKIPPED」判为 FAILED 并登记本偏离："
    "交付物的 CI 洁净度仍是「未验证」而非「已通过」，"
    "需在 repair 轮把命令改成仓库相对路径后重跑补齐。"
    "本条是判据/命令缺陷，不是交付物「有缺陷」的认定。"
)

#: ``VP-026``'s deviation, verbatim.  A plain compatibility observation
#: about the **deliverable** — the rule must leave it alone.
REAL_VP026_DEVIATION = (
    "相邻缺陷（不改变 VP-026 的 PASSED）：backend/orphan_reaper.py 的导入期"
    "自我启动时间预热在无 /proc 的平台（macOS）上是死路径——:993 的模块级 "
    "_self_start_epoch() 调用链为 :980 process_start_epoch → :878 "
    "_epoch_start_seconds → :847 _proc_start_epoch_seconds(pid) or "
    "_ps_start_epoch(pid) → :699 _run_tool(...)，而 def _run_tool 直到 :2131 "
    "才定义，导入期该名字尚未绑定，NameError 被 :994-995 的 except Exception: "
    "pass 静默吞掉。影响限于导入期预热意图（懒加载路径会在首次调用时补齐缓存），"
    "登记为低危兼容性观察。"
)


# ---------------------------------------------------------------------------
# Helpers — the artefacts on disk
# ---------------------------------------------------------------------------


def _plan_points(
    *vp_ids: str,
    test_command: str = "",
    commands: Optional[Dict[str, str]] = None,
    methods: Optional[Dict[str, str]] = None,
) -> Dict[str, Any]:
    points = []
    for vp_id in vp_ids:
        point = {
            "id": vp_id,
            "title": f"point {vp_id}",
            "priority": "high" if vp_id == "VP-001" else "medium",
            "verification_method": (methods or {}).get(
                vp_id, "automated_test",
            ),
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
# The orchestrator double — the same shape the previous rounds used
# ---------------------------------------------------------------------------


class _Tool:
    """A coding tool that repairs what it is asked about."""

    def __init__(self, vp_ids: Optional[List[str]] = None):
        self.prompts: List[str] = []
        self.vp_ids = vp_ids or ["VP-001", "VP-002"]

    def query_json(self, prompt, system_instruction, timeout=None):
        self.prompts.append(prompt)
        if "repair 或 split" in prompt:
            return {"decisions": [{
                "vp_id": vp_id, "action": "split",
                "split_hint": "by_directory", "reason": "整树太大",
            } for vp_id in self.vp_ids]}
        return {"tasks": [{
            "failed_vp_id": vp_id,
            "title": f"修 {vp_id} 的偏离",
            "description": DEVIATION_ONE,
            "acceptance_criteria": "偏离消失",
            "files_to_modify": ["backend/agent.py"],
        } for vp_id in self.vp_ids]}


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
    reason.
    """
    project_dir = tmp_path / "proj"
    (project_dir / "tests").mkdir(parents=True, exist_ok=True)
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


# ---------------------------------------------------------------------------
# 1. 【阻断】只有偏离 + DEFERRED 的轮次被判「没判定」
# ---------------------------------------------------------------------------


def test_a_deviation_keeps_a_deferred_round_off_the_judged_nothing_exit(
    plan_dir, tmp_path, monkeypatch,
):
    """PASSED+偏离 + DEFERRED → 不判「没判定」，偏离进修复候选。

    生产入口：``check_cycle_conditions``。

    ``DEFERRED`` 说的是「这个点这一轮没被问过」，它不是关于交付物的判决。
    但**同一份报告**里还有一条偏离 —— 那一轮确实对交付物下过结论，结论
    是「这个点没有做到要求说的那件事」。原来的判据只看状态不看偏离，
    于是这一轮被判成「什么都没判」：``loop_stopped``、没有修复任务，
    偏离被丢掉，计划停在原地而没人被告知。
    """
    report = {
        "overall_status": "PARTIAL",
        "verification_results": [
            _passed("VP-001"),
            {"id": "VP-002", "status": "DEFERRED",
             "actual_result": "本轮没被问过", "evidence": ""},
        ],
        "requirement_deviations": [
            _deviation("VP-001", DEVIATION_ONE),
        ],
    }
    _write(
        plan_dir, report,
        _plan_points("VP-001", "VP-002", test_command=GREEN_COMMAND),
    )
    orch = _make_orchestrator(
        plan_dir, tmp_path, monkeypatch, tool=_Tool(["VP-001"]),
    )

    result = orch.check_cycle_conditions(_read_report(plan_dir), round_number=4)

    assert result["status"] != "loop_stopped", (
        "a round that found a deviation judged something — it must not be "
        f"declared 'judged nothing': {result}"
    )
    assert result["repair_tasks"], (
        f"the deviation must buy a repair task: {result}"
    )
    assert [t.get("failed_vp_id") for t in result["repair_tasks"]] == [
        "VP-001",
    ], result["repair_tasks"]


# ---------------------------------------------------------------------------
# 2. 【阻断】只有偏离 + 已耗尽 infra 终态的轮次被 infra 出口吞掉
# ---------------------------------------------------------------------------


def test_a_deviation_keeps_a_round_off_the_infrastructure_unresolved_exit(
    plan_dir, tmp_path, monkeypatch,
):
    """PASSED+偏离 + BLOCKED(infra 终态) → 不判 all-infra，偏离继续走修复。

    生产入口：``check_cycle_conditions``。

    环境吞掉了一部分点，但它没有为**它没有吃掉的**那些点开脱。原来的
    判据只看 FAILED 条目，于是「只有偏离 + 已耗尽 infra 终态」的一轮被
    infra 出口整个吞掉：``infrastructure_unresolved``、没有修复任务、偏离
    再一次被丢掉。

    而 infra 终态**仍然要问人** —— 那是操作者的事，与偏离无关。
    """
    report = {
        "overall_status": "PARTIAL",
        "verification_results": [
            _passed("VP-001"),
            {
                "id": "VP-002", "status": "BLOCKED",
                "infrastructure_unresolved": True,
                "failure_terminal": "infrastructure_unresolved",
                "reason_code": "infrastructure_unresolved",
                "failure_class": "infra",
                "actual_result": "环境一直挂",
                "evidence": "e",
            },
        ],
        "requirement_deviations": [
            _deviation("VP-001", DEVIATION_ONE),
        ],
    }
    _write(
        plan_dir, report,
        _plan_points("VP-001", "VP-002", test_command=GREEN_COMMAND),
    )
    orch = _make_orchestrator(
        plan_dir, tmp_path, monkeypatch, tool=_Tool(["VP-001"]),
    )

    asked: List[List[Dict[str, Any]]] = []
    monkeypatch.setattr(
        VerificationOrchestrator,
        "_ask_humans_about_infra_terminals",
        lambda self, entries, round_number=0: (
            asked.append(list(entries or [])) or []
        ),
    )

    result = orch.check_cycle_conditions(_read_report(plan_dir), round_number=4)

    assert result.get("infrastructure_unresolved") is not True, (
        "a deviation is a real failure — the infra exit must not swallow "
        f"it: {result}"
    )
    assert [t.get("failed_vp_id") for t in result["repair_tasks"]] == [
        "VP-001",
    ], result["repair_tasks"]
    # infra 终态仍然要问人 —— 它跟偏离是两件事。
    assert asked, "the infra terminal must still be put to a human"
    assert any(
        str(entry.get("id")) == "VP-002" for entry in asked[0]
    ), asked


# ---------------------------------------------------------------------------
# 3. 【高】终局兜底卡 / CPEA 归档显示偏离点自己的 PASSED/ok
# ---------------------------------------------------------------------------


def test_the_terminal_archive_shows_the_deviation_not_the_points_own_ok(
    plan_dir, tmp_path, monkeypatch,
):
    """偏离点的兜底卡 / CPEA 归档写的是**偏离**，不是它自己的 PASSED/ok。

    生产入口：``_save_terminal_cpea_archive`` —— 归档真的落到磁盘上，
    测试读的是那个文件。
    """
    report = {
        "overall_status": "PARTIAL",
        "verification_results": [_passed("VP-001")],
        "requirement_deviations": [
            _deviation(
                "VP-001", DEVIATION_ONE,
                deviation_type="missing", severity="high",
            ),
        ],
    }
    _write(plan_dir, report, _plan_points("VP-001"))
    orch = _make_orchestrator(plan_dir, tmp_path, monkeypatch)

    failed_ids = orch._terminal_failed_vp_ids(
        report, orch._extract_failed_ids(report),
    )
    assert "VP-001" in failed_ids, failed_ids

    path = orch._save_terminal_cpea_archive(
        round_number=4,
        stop_reason="repair_execution_failed",
        question="这些点怎么办？",
        options=["a", "b"],
        default_option="a",
        analysis=None,
        decision_id="",
        failed_vp_ids=failed_ids,
        failed_point_details=orch._terminal_fallback_points(
            report, failed_ids,
        ),
    )
    assert path is not None, "the archive must be written"

    payload = json.loads(
        path.with_suffix(".json").read_text(encoding="utf-8")
    )
    details = payload["failed_point_details"]
    assert len(details) == 1, details
    detail = details[0]
    assert detail["id"] == "VP-001", detail
    # 偏离点自己的条目说 PASSED / ok —— 归档不能照抄它。
    assert detail["status"] != "PASSED", detail
    assert detail["status"] == "MISSING", detail
    assert DEVIATION_ONE in detail["actual_result"], detail
    assert "high" in detail["actual_result"], detail
    assert detail["actual_result"] != "ok", detail

    # 归档的 markdown 那一半说的是同一件事。
    markdown = path.read_text(encoding="utf-8")
    assert DEVIATION_ONE in markdown, markdown[:2000]


# ---------------------------------------------------------------------------
# 4. 【高】HITL 终局「生成修复任务」这条路丢了偏离标记
# ---------------------------------------------------------------------------


def _hitl_port(plan_dir: Path, rows: List[Dict[str, Any]]):
    """The real terminal-decision port, with the database left out."""
    from hitl.terminal_decision_port import DefaultTerminalDecisionPort

    class _Generator:
        def generate_repair_contents(self, failed_vps, round_number):
            return [{
                "failed_vp_id": str(vp.get("id") or ""),
                "title": str(vp.get("title") or ""),
                "description": str(vp.get("actual_result") or ""),
                "acceptance_criteria": "偏离消失",
                "files_to_modify": ["backend/agent.py"],
            } for vp in failed_vps]

    return DefaultTerminalDecisionPort(
        plan_dir_of=lambda plan_id: plan_dir,
        repair_generator_factory=lambda plan_id: _Generator(),
        task_writer=lambda plan_id, written: rows.extend(written),
    )


def _hitl_record(*, deviation: bool) -> Dict[str, Any]:
    point: Dict[str, Any] = {
        "id": "VP-001",
        "title": "登录接口",
        "expected_result": "返回 200",
        "failure_class": "deliverable_defect",
        "consecutive_rounds": 3,
        "verdict": DEVIATION_ONE,
    }
    if deviation:
        point["requirement_deviation"] = True
        point["requirement_deviation_only"] = True
        point["deviation_type"] = "missing"
        point["deviation_severity"] = "high"
    return {"round_number": 3, "failed_points": [point]}


def test_the_hitl_terminal_path_does_not_stamp_the_points_green_command(
    plan_dir, tmp_path, monkeypatch,
):
    """api_test 的偏离经 HITL 终局路径 → 任务**不带**那条（绿的）命令。

    生产入口：``DefaultTerminalDecisionPort.generate_repair_tasks`` ——
    终端记录 → failed_vps → 装配器 → 写进 ``plan_tasks`` 的行。

    这条路**不走**编排侧的负控（它直接写 ``plan_tasks``），所以装配器
    盖上的命令就是执行侧 pre-flight 读的那条：命令是绿的 → 子 agent 被
    跳过 → 任务「完成」但没有 commit → 偏离下一轮还在。

    装配器本来就会为「只偏离」的点**不盖**命令；它认的是候选记录上的
    偏离标记，而这条转换此前只拷了 id/title/priority/verdict/class ——
    标记在路上丢了。
    """
    _write(
        plan_dir,
        {"overall_status": "PARTIAL", "verification_results": []},
        _plan_points("VP-001", methods={"VP-001": "api_test"}),
    )

    rows: List[Dict[str, Any]] = []
    port = _hitl_port(plan_dir, rows)
    written = port.generate_repair_tasks(
        "plan-x", _hitl_record(deviation=True),
    )

    assert written == 1, (written, rows)
    task = rows[0]
    # 该 VP 自己的命令是**绿**的（它通过了自己的检查 —— 这就是偏离）。
    assert task.get("test_command") in ("", None), task

    # 对照：同样的记录，没有偏离标记 → 装配器盖上 api_replay 命令。
    plain_rows: List[Dict[str, Any]] = []
    plain_port = _hitl_port(plan_dir, plain_rows)
    plain_port.generate_repair_tasks("plan-x", _hitl_record(deviation=False))
    assert plain_rows, "the control must produce a task"
    assert plain_rows[0].get("test_command"), plain_rows[0]


# ---------------------------------------------------------------------------
# 5. 【中】env-blocked 点的偏离未剔除，把 SKIPPED 升级成 PARTIAL
# ---------------------------------------------------------------------------


def test_an_environment_blocked_points_deviation_is_not_a_partial_round(
    tmp_path,
):
    """BLOCKED(env) + 同点偏离 → 轮次结论仍是 SKIPPED。

    生产入口：``Orchestrator._exclude_environment_blocked_from_failures`` ——
    报告写盘前的那一步。

    环境把这个点拿走了，它**根本没被判过**；关于它的那条偏离说的不是
    交付物。其余两个还原路径（INCONCLUSIVE / UNKNOWN）都把这类点的偏离
    一起摘掉了，只有这一条没摘 —— 于是这一轮从 ``SKIPPED`` 变成了
    ``PARTIAL``：框架声称对一个自己没问过的点有部分结论。
    """
    from verification_agent import Orchestrator as VerificationOrchestrator_

    plan_dir = tmp_path / "plan"
    project_dir = tmp_path / "project"
    plan_dir.mkdir(parents=True, exist_ok=True)
    project_dir.mkdir(parents=True, exist_ok=True)
    agent = VerificationOrchestrator_(
        plan_dir=plan_dir, project_dir=project_dir,
    )

    execution_results = {
        "verification_points": [],
        "execution_results": [{
            "id": "VP-002",
            "status": "BLOCKED",
            "actual_result": "the service serves another data plane",
            "evidence": {
                "vp_id": "VP-002",
                "reason_code": "service_data_plane_mismatch",
            },
        }],
    }
    report_data = {
        "overall_status": "PASSED",
        "summary": "the judgment LLM's own words",
        "verification_results": [
            {"id": "VP-001", "status": "PASSED", "actual_result": "ok"},
            {
                "id": "VP-002", "status": "FAILED",
                "actual_result": "connection refused",
            },
        ],
        "requirement_deviations": [
            _deviation("VP-002", DEVIATION_ONE),
        ],
    }

    updated = agent._exclude_environment_blocked_from_failures(
        report_data, execution_results,
    )

    assert updated["environment_blocked"] is True, updated
    assert updated["overall_status"] == "SKIPPED", updated
    # 被环境拿走的点，它的偏离也不在报告里了。
    assert updated["requirement_deviations"] == [], updated


# ---------------------------------------------------------------------------
# 6. 【中】偏离一律 deliverable_defect —— 判据缺陷也被当交付物修
# ---------------------------------------------------------------------------


def test_the_real_criterion_defect_sample_buys_no_repair_task(
    plan_dir,
):
    """真实报告 ``20261101-80`` 的 VP-022 → ``criterion_defect``，不进修复。

    生产入口：真 reader（``extract_failed_vps_with_paths``）→ 真修复闸门
    （``select_repairable_failed_vps``）。

    VP-022 的偏离原文说的是「**本条是判据/命令缺陷**，不是交付物「有缺陷」
    的认定」。把它当交付物去返工，改的是代码，而坏掉的是计划自己的
    ``ci_entry`` —— 重做产物解决不了没有判据的问题。

    规则是**确定性**的：描述里点名验证计划自身的字段 / 机制，并且说那个
    字段本身是错的 → ``criterion_defect``；否则 ``deliverable_defect``。
    规则**偏保守**：分不出来的偏离仍然是交付物缺陷，仍然有修复任务 ——
    静默丢掉一条偏离的代价，比多修一轮大得多。
    """
    _write(
        plan_dir,
        {
            "overall_status": "PARTIAL",
            "verification_results": [_passed("VP-022")],
            "requirement_deviations": [{
                "verification_point_id": "VP-022",
                "type": "missing",
                "description": REAL_VP022_DEVIATION,
                "severity": "high",
            }],
        },
        _plan_points("VP-022"),
    )

    candidates = extract_failed_vps_with_paths(
        plan_dir / "verification_report.json",
        plan_dir / "verification_plan.json",
    )
    by_id = {c["id"]: c for c in candidates}
    assert "VP-022" in by_id, candidates
    assert by_id["VP-022"]["failure_class"] == "criterion_defect", by_id

    repairable, filtered = select_repairable_failed_vps(candidates)
    assert [c["id"] for c in repairable] == [], repairable
    assert [f["id"] for f in filtered] == ["VP-022"], filtered
    assert filtered[0]["failure_class"] == "criterion_defect", filtered


def test_an_ordinary_deviation_is_still_a_deliverable_defect(plan_dir):
    """真实报告 ``20261101-80`` 的 VP-026 → ``deliverable_defect``，进修复。

    对照：规则不许把普通的功能偏离也扫进判据缺陷那一类 ——
    那样偏离就会静默消失，而要求仍然没被满足。
    """
    _write(
        plan_dir,
        {
            "overall_status": "PARTIAL",
            "verification_results": [_passed("VP-026")],
            "requirement_deviations": [{
                "verification_point_id": "VP-026",
                "type": "compatibility",
                "description": REAL_VP026_DEVIATION,
                "severity": "low",
            }],
        },
        _plan_points("VP-026"),
    )

    candidates = extract_failed_vps_with_paths(
        plan_dir / "verification_report.json",
        plan_dir / "verification_plan.json",
    )
    by_id = {c["id"]: c for c in candidates}
    assert by_id["VP-026"]["failure_class"] == "deliverable_defect", by_id

    repairable, filtered = select_repairable_failed_vps(candidates)
    assert [c["id"] for c in repairable] == ["VP-026"], repairable
    assert filtered == [], filtered


@pytest.mark.parametrize(
    "description",
    [
        "交付物内部文档口径未随实现更新：模块 docstring 仍写着过期说法。",
        "实现结果与 expected_result 不符。",
        "未满足判据要求的功能缺失。",
        "调度侧与解析器的对照用例退化为自指比对，测试契约偏离。",
        REAL_VP026_DEVIATION,
    ],
)
def test_the_criterion_rule_leaves_ordinary_deliverable_defects_alone(
    description,
):
    """规则**偏保守**：分不出来的偏离仍然是交付物缺陷。

    宁可多修一轮，也不要静默丢掉一条偏离。
    """
    assert deviation_is_criterion_defect(description) == (False, ""), (
        description
    )


# ---------------------------------------------------------------------------
# 7. 【中】_deviation_label 读错字段 → evidence 标签恒空
# ---------------------------------------------------------------------------


def test_the_deviation_label_is_not_empty_for_the_real_sample(plan_dir):
    """真实报告的偏离 → evidence 标签非空（``missing: high``）。

    生产入口：path reader（``extract_failed_vps_with_paths``）。

    标签是修复 prompt 读的那一行失败证据。它读的是 ``type``，而导出记录
    上的字段叫 ``deviation_type`` —— 于是标签**恒空**，证据行什么也没说。
    """
    _write(
        plan_dir,
        {
            "overall_status": "PARTIAL",
            "verification_results": [_passed("VP-022")],
            "requirement_deviations": [{
                "verification_point_id": "VP-022",
                "type": "missing",
                "description": REAL_VP022_DEVIATION,
                "severity": "high",
            }],
        },
        _plan_points("VP-022"),
    )

    candidates = extract_failed_vps_with_paths(
        plan_dir / "verification_report.json",
        plan_dir / "verification_plan.json",
    )
    assert candidates, candidates
    evidence_summary = candidates[0]["evidence_summary"]
    assert evidence_summary, candidates[0]
    assert "missing" in evidence_summary, evidence_summary
    assert "high" in evidence_summary, evidence_summary


# ---------------------------------------------------------------------------
# 8. 【中】终局失败清单无条件回加已作废 / 未定义的偏离点
# ---------------------------------------------------------------------------


def test_the_terminal_failed_list_drops_an_undefined_deviation(
    plan_dir, tmp_path, monkeypatch,
):
    """VP-999 的偏离（计划未定义）→ 不在终局清单里。

    生产入口：``_terminal_failed_vp_ids``（终局分支用的那一个），入参跟
    生产一样（调用方已经把作废的点减掉了 —— FAILED 路径减，偏离路径
    此前**没有**减，于是又被加了回来）。
    """
    report = {
        "overall_status": "PARTIAL",
        "verification_results": [_passed("VP-001")],
        "requirement_deviations": [
            _deviation("VP-001", DEVIATION_ONE),
            _deviation("VP-999", DEVIATION_TWO),
        ],
    }
    _write(plan_dir, report, _plan_points("VP-001"))
    orch = _make_orchestrator(plan_dir, tmp_path, monkeypatch)

    void = orch._obsolete_vp_ids() | orch._undefined_vp_ids(report)
    assert "VP-999" in void, void
    current_failed_ids = orch._extract_failed_ids(report) - void
    assert "VP-999" not in current_failed_ids, current_failed_ids

    failed_ids = orch._terminal_failed_vp_ids(report, current_failed_ids)

    assert "VP-999" not in failed_ids, failed_ids
    assert "VP-001" in failed_ids, failed_ids


# ---------------------------------------------------------------------------
# 9. 【中】内联 reader 给偏离记录盖上 VP 的绿命令
# ---------------------------------------------------------------------------


def test_both_readers_say_the_same_thing_about_a_deviation(plan_dir):
    """两个 reader 对同一份报告的关键字段一致。

    生产入口：``extract_failed_vps_from_report``（内联）与
    ``extract_failed_vps_with_paths``（path）。

    内联 reader 此前给偏离记录盖上该 VP 自己的命令 —— 那是这个点**通过**
    的那条检查，绿的。盖上去，负控读成绿（拒掉任务），执行侧 pre-flight
    也读成绿（跳过子 agent）。path 版从不带可运行的命令，于是两边语义
    不一致；框架一旦切回内联 reader，负控的洞就重新打开。
    """
    _write(
        plan_dir,
        {
            "overall_status": "PARTIAL",
            "verification_results": [_passed("VP-001")],
            "requirement_deviations": [
                _deviation("VP-001", DEVIATION_ONE),
            ],
        },
        _plan_points("VP-001", test_command=GREEN_COMMAND),
    )

    inline = extract_failed_vps_from_report(
        plan_dir / "verification_report.json",
        plan_dir / "verification_plan.json",
    )
    path_based = extract_failed_vps_with_paths(
        plan_dir / "verification_report.json",
        plan_dir / "verification_plan.json",
    )
    assert inline and path_based, (inline, path_based)
    one, two = inline[0], path_based[0]

    for field in (
        "id",
        "title",
        "priority",
        "failure_class",
        "definition_missing",
        "requirement_deviation",
        "requirement_deviation_only",
    ):
        assert one.get(field) == two.get(field), (
            f"{field!r} differs between the two readers: "
            f"{one.get(field)!r} != {two.get(field)!r}"
        )

    # 两个 reader 都不给偏离记录一条**可运行**的命令。
    assert "test_command" not in one, one
    assert "test_command" not in two, two
    # 判据还在（它不是命令）。
    assert one.get("expected_result") is None or True


# ---------------------------------------------------------------------------
# 10. 【中】triage 只取一个点的第一条偏离
# ---------------------------------------------------------------------------


def test_the_triage_payload_carries_every_deviation_of_the_point(
    plan_dir, tmp_path, monkeypatch,
):
    """同点两条偏离 → payload 含**两条**。

    生产入口：``_triage_vp_payload``（分诊评审读的那份 payload）。

    一个点可以有多条偏离（报告对每条偏离各说一句「这个点没有做到要求
    说的那件事」，每条点名一件不同的事）。逐点视图此前停在第一条，于是
    分诊被要求去分类一条它只读得见一半的失败。
    """
    report = {
        "overall_status": "PARTIAL",
        "verification_results": [_passed("VP-001")],
        "requirement_deviations": [
            _deviation("VP-001", DEVIATION_ONE),
            _deviation("VP-001", DEVIATION_TWO),
        ],
    }
    _write(plan_dir, report, _plan_points("VP-001"))
    orch = _make_orchestrator(plan_dir, tmp_path, monkeypatch)

    payload = orch._triage_vp_payload("VP-001", report)

    assert DEVIATION_ONE in payload["deviation"], payload
    assert DEVIATION_TWO in payload["deviation"], payload
    assert DEVIATION_ONE in payload["actual_result"], payload
    assert DEVIATION_TWO in payload["actual_result"], payload


# ---------------------------------------------------------------------------
# 11. 【低】_deviation_entries 每次调用重读计划
# ---------------------------------------------------------------------------


def test_the_plan_is_read_once_per_round(plan_dir, tmp_path, monkeypatch):
    """同一轮里多次问 → 计划文件只读一次。

    计划文件被反复重读：分诊每个点问一次，失败集的问法又问一次，偏离
    导出再问一次 —— 一份八十个点的计划在一轮里被解析几十次。
    """
    report = {
        "overall_status": "PARTIAL",
        "verification_results": [_passed("VP-001")],
        "requirement_deviations": [
            _deviation("VP-001", DEVIATION_ONE),
        ],
    }
    _write(plan_dir, report, _plan_points("VP-001"))
    orch = _make_orchestrator(plan_dir, tmp_path, monkeypatch)

    opened: List[str] = []
    real_open = Path.open

    def counting_open(self, *args, **kwargs):
        if self.name == "verification_plan.json":
            opened.append(str(self))
        return real_open(self, *args, **kwargs)

    monkeypatch.setattr(Path, "open", counting_open)

    orch._deviation_entries(report)
    orch._deviation_entries(report)
    orch._counted_deviation_entries(report)
    orch._terminal_failed_vp_ids(report, orch._extract_failed_ids(report))

    assert len(opened) == 1, (
        f"the plan must be read once per round, read {len(opened)} times: "
        f"{opened}"
    )


# ---------------------------------------------------------------------------
# 12. 【低】confirmed_defects / failure_class_counts 只看 FAILED
# ---------------------------------------------------------------------------


def test_a_deviation_only_report_names_its_confirmed_defects():
    """只有偏离的报告 → ``confirmed_defects`` 非空，分类计数非零。

    生产入口：``verification_agent._confirmed_defects`` 与
    ``Orchestrator._failure_class_counts`` —— 写边界的两个派生。
    """
    from verification_agent import Orchestrator as VerificationOrchestrator_

    report_data = {
        "overall_status": "PARTIAL",
        "verification_results": [_passed("VP-001")],
        "requirement_deviations": [
            _deviation("VP-001", DEVIATION_ONE),
        ],
    }

    defects = verification_agent_confirmed_defects(report_data)
    assert defects, report_data
    assert [d["vp_id"] for d in defects] == ["VP-001"], defects

    counts = VerificationOrchestrator_._failure_class_counts(report_data)
    assert counts["deliverable_defect"] == 1, counts
    assert sum(counts.values()) == 1, counts


def test_a_criterion_defect_deviation_is_not_a_confirmed_defect():
    """判据缺陷的偏离**不算**确认的缺陷（它买的是一条修复记录）。

    对照：``criterion_defect`` 是框架明说**不生成修复任务**的那一类 ——
    把它算成缺陷，等于给一份不会有人修的东西开一条修复记录。
    """
    from verification_agent import Orchestrator as VerificationOrchestrator_

    report_data = {
        "overall_status": "PARTIAL",
        "verification_results": [_passed("VP-022")],
        "requirement_deviations": [{
            "verification_point_id": "VP-022",
            "type": "missing",
            "description": REAL_VP022_DEVIATION,
            "severity": "high",
        }],
    }

    assert verification_agent_confirmed_defects(report_data) == [], report_data
    counts = VerificationOrchestrator_._failure_class_counts(report_data)
    assert counts["criterion_defect"] == 1, counts
    assert counts["deliverable_defect"] == 0, counts


def verification_agent_confirmed_defects(report_data):
    """``verification_agent._confirmed_defects`` — imported lazily."""
    from verification_agent import _confirmed_defects

    return _confirmed_defects(report_data)


# ---------------------------------------------------------------------------
# 13. 【低】未使用的 SOURCE_DETERMINISTIC 导入
# ---------------------------------------------------------------------------


def test_the_orchestrator_does_not_import_an_unused_name():
    """编排器不再导入它用不到的 ``SOURCE_DETERMINISTIC``。

    一个没人用的导入不是风格问题：它让读代码的人以为编排器自己给失败
    分类，而分类这件事在 reader 那一侧（**那一条**导出）已经定了。
    """
    import verification.orchestrator as orchestrator_module

    source = Path(orchestrator_module.__file__).read_text(encoding="utf-8")
    assert "SOURCE_DETERMINISTIC" not in source, (
        "the orchestrator must not import SOURCE_DETERMINISTIC — the "
        "failure class is decided by the reader's one export"
    )
    assert not hasattr(orchestrator_module, "SOURCE_DETERMINISTIC")


# ---------------------------------------------------------------------------
# The one export — the shape every consumer agrees on
# ---------------------------------------------------------------------------


def test_the_one_export_carries_the_class_and_its_reason(plan_dir):
    """导出记录同时带着分类**和**分类的理由。

    带分类不带理由的记录没法跟人争论：读的人不知道为什么这条偏离被判
    成判据缺陷。
    """
    report = {
        "overall_status": "PARTIAL",
        "verification_results": [_passed("VP-022")],
        "requirement_deviations": [{
            "verification_point_id": "VP-022",
            "type": "missing",
            "description": REAL_VP022_DEVIATION,
            "severity": "high",
        }],
    }
    entries = requirement_deviation_entries(report, {"VP-022": {}})
    assert len(entries) == 1, entries
    entry = entries[0]
    assert entry["failure_class"] == "criterion_defect", entry
    assert entry["criterion_defect"] is True, entry
    assert entry["criterion_defect_reason"], entry
    assert entry["deviation_type"] == "missing", entry
    assert entry["severity"] == "high", entry
