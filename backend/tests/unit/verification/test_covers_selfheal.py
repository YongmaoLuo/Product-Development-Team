"""``covers_paths`` 的证据自愈（2026-12-28）。

一条验证点的证据点名了一个仓库文件、而它不在 ``covers_paths`` 里 →
声明过窄 → 补上（只加不减，补的是文件级条目）。PASSED 与 FAILED 都补：
一轮验证跑完，每条裁决的 citations / 证据就是它**实际验证了什么**的事后
事实。

测试命令::

    pytest backend/tests/unit/verification/test_covers_selfheal.py -v
"""

from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest

_BACKEND_DIR = Path(__file__).resolve().parents[3]
_REPO_ROOT = _BACKEND_DIR.parent
for _entry in (_BACKEND_DIR, _REPO_ROOT):
    if str(_entry) not in sys.path:
        sys.path.insert(0, str(_entry))

from verification_covers_selfheal import (  # noqa: E402
    REPORT_WIDENED_FIELD,
    widen_covers_from_results,
)

pytestmark = pytest.mark.unit


def _make_tree(tmp_path):
    project = tmp_path / "project"
    (project / "backend").mkdir(parents=True)
    (project / "backend" / "a.py").write_text("a = 1\n", encoding="utf-8")
    (project / "backend" / "b.py").write_text("b = 1\n", encoding="utf-8")
    (project / "backend" / "other.py").write_text("o = 1\n", encoding="utf-8")
    plan_dir = tmp_path / "plan"
    plan_dir.mkdir()
    return project, plan_dir


def _write_plan(plan_dir, covers=("backend/a.py",)):
    plan = {
        "verification_points": [
            {"id": "VP-001", "covers_paths": list(covers)},
            {"id": "VP-002", "covers_paths": ["backend/other.py"]},
        ]
    }
    path = plan_dir / "verification_plan.json"
    path.write_text(json.dumps(plan, ensure_ascii=False), encoding="utf-8")
    return path


def _read_plan(path):
    return json.loads(path.read_text(encoding="utf-8"))


def _vp_covers(path, vp_id="VP-001"):
    for vp in _read_plan(path)["verification_points"]:
        if vp["id"] == vp_id:
            return vp["covers_paths"]
    raise AssertionError(vp_id)


def test_failed_verdict_widens_covers_with_evidence_files(tmp_path):
    """FAILED 裁决的证据里点名了一个范围外的仓库文件 → 补成文件级条目。"""
    project, plan_dir = _make_tree(tmp_path)
    path = _write_plan(plan_dir)
    results = [{
        "id": "VP-001",
        "status": "FAILED",
        "actual_result": "backend/b.py:12 断言不成立",
        "evidence": json.dumps({"raw": ["backend/b.py:12 — 出错"]}),
    }]

    widened = widen_covers_from_results(
        path, results, plan_dir=plan_dir, project_root=project,
    )

    assert widened == [{"vp_id": "VP-001", "added": ["backend/b.py"]}]
    assert _vp_covers(path) == ["backend/a.py", "backend/b.py"]


def test_passed_verdict_is_widened_too(tmp_path):
    """PASSED 也补（2026-12-28）：它的证据同样说明了它实际验证了哪些文件。"""
    project, plan_dir = _make_tree(tmp_path)
    path = _write_plan(plan_dir)
    results = [{
        "id": "VP-001",
        "status": "PASSED",
        "actual_result": "backend/b.py:12 已核对通过",
        "evidence": {"raw": ["backend/b.py:12"]},
    }]

    widened = widen_covers_from_results(
        path, results, plan_dir=plan_dir, project_root=project,
    )

    assert widened == [{"vp_id": "VP-001", "added": ["backend/b.py"]}]
    assert _vp_covers(path) == ["backend/a.py", "backend/b.py"]


def test_deferred_and_unknown_verdicts_are_not_widened(tmp_path):
    """DEFERRED / UNKNOWN 不参与复用，证据再点名文件也不补。"""
    project, plan_dir = _make_tree(tmp_path)
    path = _write_plan(plan_dir)
    before = path.read_bytes()
    results = [
        {"id": "VP-001", "status": "DEFERRED", "evidence": "backend/b.py"},
        {"id": "VP-001", "status": "UNKNOWN", "evidence": "backend/b.py"},
    ]

    widened = widen_covers_from_results(
        path, results, plan_dir=plan_dir, project_root=project,
    )

    assert widened == []
    assert path.read_bytes() == before


def test_file_already_covered_is_not_added(tmp_path):
    """证据点名的文件已在范围里 → 不重复补。"""
    project, plan_dir = _make_tree(tmp_path)
    path = _write_plan(plan_dir)
    results = [{
        "id": "VP-001",
        "status": "FAILED",
        "evidence": {"raw": ["backend/b.py:1", "backend/a.py:2"]},
    }]

    widened = widen_covers_from_results(
        path, results, plan_dir=plan_dir, project_root=project,
    )

    # backend/a.py 已在范围里（不补），backend/b.py 补。
    assert widened == [{"vp_id": "VP-001", "added": ["backend/b.py"]}]
    assert _vp_covers(path) == ["backend/a.py", "backend/b.py"]


def test_citations_artifact_adds_the_cited_file(tmp_path):
    """code_review 的结构化出处（``citations.json``）也算证据。"""
    project, plan_dir = _make_tree(tmp_path)
    path = _write_plan(plan_dir)
    artifact = plan_dir / "vp_artifacts" / "VP-001" / "citations.json"
    artifact.parent.mkdir(parents=True)
    artifact.write_text(
        json.dumps({"citations": [{"file": "backend/b.py", "line": 3}]}),
        encoding="utf-8",
    )
    results = [{"id": "VP-001", "status": "FAILED", "evidence": "{}"}]

    widened = widen_covers_from_results(
        path, results, plan_dir=plan_dir, project_root=project,
    )

    assert widened == [{"vp_id": "VP-001", "added": ["backend/b.py"]}]


def test_repair_task_files_to_modify_are_added(tmp_path):
    """修复任务的 ``files_to_modify`` 按 ``failed_vp_id`` 归到验证点上。"""
    project, plan_dir = _make_tree(tmp_path)
    path = _write_plan(plan_dir)
    (plan_dir / "verification_repair_tasks.json").write_text(
        json.dumps({
            "rounds": [{
                "round": 1,
                "tasks": [{
                    "id": "repair-1",
                    "failed_vp_id": "VP-001",
                    "files_to_modify": ["backend/b.py"],
                }],
            }],
        }),
        encoding="utf-8",
    )
    results = [{"id": "VP-001", "status": "FAILED", "evidence": "{}"}]

    widened = widen_covers_from_results(
        path, results, plan_dir=plan_dir, project_root=project,
    )

    assert widened == [{"vp_id": "VP-001", "added": ["backend/b.py"]}]


def test_paths_outside_the_repo_tree_are_ignored(tmp_path):
    """不存在的路径 / 绝对路径 / 越界路径 / .pdt 证据路径一律不算。"""
    project, plan_dir = _make_tree(tmp_path)
    path = _write_plan(plan_dir)
    results = [{
        "id": "VP-001",
        "status": "FAILED",
        "actual_result": (
            f"{project}/backend/b.py:1 "
            "backend/nope.py:2 ../outside.py:3 "
            "/etc/passwd:4 .pdt/evidence/notes.md:5"
        ),
        "evidence": "{}",
    }]

    widened = widen_covers_from_results(
        path, results, plan_dir=plan_dir, project_root=project,
    )

    # 绝对路径下的仓库文件（project 根前缀）会被归一化成仓库相对路径。
    assert widened == [{"vp_id": "VP-001", "added": ["backend/b.py"]}]


def test_empty_covers_is_left_alone(tmp_path):
    """没有声明范围（空 ``covers_paths``）是另一类问题，自愈不碰它。"""
    project, plan_dir = _make_tree(tmp_path)
    path = _write_plan(plan_dir, covers=[])
    results = [{
        "id": "VP-001",
        "status": "FAILED",
        "evidence": {"raw": ["backend/b.py:1"]},
    }]

    widened = widen_covers_from_results(
        path, results, plan_dir=plan_dir, project_root=project,
    )

    assert widened == []
    assert _vp_covers(path) == []


def test_report_field_name_is_stable():
    assert REPORT_WIDENED_FIELD == "covers_paths_widened"


def test_agent_hook_wires_the_widening(tmp_path):
    """``VerificationAgent._widen_covers_from_results`` 把报告接到自愈上。"""
    from verification_agent import VerificationAgent

    project, plan_dir = _make_tree(tmp_path)
    _write_plan(plan_dir)
    agent = VerificationAgent(
        plan_dir=plan_dir, project_dir=project, coding_tool=None,
    )

    widened = agent._widen_covers_from_results({
        "verification_results": [{
            "id": "VP-001",
            "status": "FAILED",
            "evidence": {"raw": ["backend/b.py:1"]},
        }],
    })

    assert widened == [{"vp_id": "VP-001", "added": ["backend/b.py"]}]
