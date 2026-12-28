"""TDD spec — 给存量 VP 补 ``covers_paths``（``verification_scope_backfill``）。

背景
----
``may_reuse`` 的第二条判据要求 VP 有**非空** ``covers_paths``；存量计划
（例如 mcode 计划 84 个 VP）没有这个字段，于是每轮全量重跑。本文件钉住回填
能力的口径：

1. 只从 VP 文本里**明确点名**、能在 repo 布局里**唯一解析**的路径推断；
   占位符 / URL / 歧义 / 解析不到 → 不写（空保持空，安全侧）。
2. 输出与 :func:`normalise_prefix` 同口径：**点名了文件就写那个文件**，点名
   了目录就写那个目录（反斜杠、尾斜杠、``./`` 归一化）。文本里明确点名的
   文件不再降级成父目录 —— 有明确证据时范围就该窄到那个文件。
3. 已有 ``covers_paths`` 的 VP 一律不动；只新增 ``covers_paths`` 一个字段；
   幂等。
4. 填上 covers 之后 ``may_reuse`` 对给定 changed 的真假：
   可复用 / 相交重跑 / 共享面重跑；缺 covers 的 VP 恒为 False。
5. CLI 可复跑：``--covers-out`` 产出带 ``basis`` 的 JSON，默认不碰计划，
   ``--apply`` 才原子写回。

测试命令::

    pytest backend/tests/unit/verification/test_scope_backfill.py -v
"""

from __future__ import annotations

import copy
import json
import sys
from pathlib import Path

import pytest

_BACKEND_DIR = Path(__file__).resolve().parents[3]
_REPO_ROOT = _BACKEND_DIR.parent
for _entry in (_BACKEND_DIR, _REPO_ROOT):
    if str(_entry) not in sys.path:
        sys.path.insert(0, str(_entry))

from verification_round_scope import is_shared_surface, may_reuse  # noqa: E402
from verification_scope_backfill import (  # noqa: E402
    backfill_plan_covers,
    discover_repo_paths,
    infer_covers_for_vp,
    infer_plan_covers,
    main,
)

pytestmark = pytest.mark.unit


# ---------------------------------------------------------------------------
# 1. 抽取口径
# ---------------------------------------------------------------------------


def test_infer_covers_from_explicit_paths_has_auditable_basis():
    vp = {
        "id": "VP-A",
        "title": "spawn 点门禁",
        "expected_result": "检查 backend/harness/mcode.py:713 的接线，以及 "
                           "backend/tests/static_gates/test_single_spawn_point.py 的登记。",
        "assertions": [{"name": "引用 backend/harness/runner.py"}],
        "related_prd_criteria": "见 backend/routes/verification.py:12",
    }
    layout = [
        "backend/harness/mcode.py",
        "backend/harness/runner.py",
        "backend/routes/verification.py",
        "backend/tests/static_gates/test_single_spawn_point.py",
    ]

    entry = infer_covers_for_vp(vp, layout)

    assert entry["covers_paths"] == [
        "backend/harness/mcode.py",
        "backend/harness/runner.py",
        "backend/routes/verification.py",
        "backend/tests/static_gates/test_single_spawn_point.py",
    ]
    # 依据点名了「提及 → 仓库路径 → 前缀」，可逐条复核。
    assert "backend/harness/mcode.py" in entry["basis"]
    assert "backend/tests/static_gates/test_single_spawn_point.py" in entry["basis"]
    assert "-> backend/harness/mcode.py" in entry["basis"]


def test_bare_basename_resolves_only_when_unique():
    layout = ["backend/server.py", "pkg/a/README.md", "pkg/b/README.md"]

    unique_vp = {"id": "VP-1", "expected_result": "server.py 的启动顺序不变"}
    ambiguous_vp = {"id": "VP-2", "expected_result": "README.md 里有说明"}

    unique_entry = infer_covers_for_vp(unique_vp, layout)
    ambiguous_entry = infer_covers_for_vp(ambiguous_vp, layout)

    assert unique_entry["covers_paths"] == ["backend/server.py"]
    assert "server.py" in unique_entry["basis"]
    # 歧义 → 拿不准，不写。
    assert ambiguous_entry["covers_paths"] == []
    assert "README.md" in ambiguous_entry["basis"]


def test_placeholders_urls_and_unresolved_paths_leave_covers_empty():
    vp = {
        "id": "VP-3",
        "title": "用量报告",
        "expected_result": "plans/<id>/usage_report.json 的 by_scene 字段；"
                           "请求地址 http://127.0.0.1:8080/api/plans；"
                           "参考 ~/.pdt/subagent_metrics.db；工具 delegate.sh。",
        "assertions": [],
        "related_prd_criteria": "",
    }
    layout = ["backend/harness/mcode.py"]

    entry = infer_covers_for_vp(vp, layout)

    assert entry["covers_paths"] == []
    assert "left empty" in entry["basis"]


def test_prefix_normalisation_and_directory_mentions():
    # 布局里的反斜杠 / ./ 前缀同样归一化；**目录提及不再写进范围**
    # （2026-12-28：covers_paths 只接受具体文件）。
    layout = ["./backend\\harness\\mcode.py", "backend/verification/"]
    vp = {
        "id": "VP-4",
        "expected_result": "backend/harness/mcode.py 与 backend/verification 两条范围",
    }

    entry = infer_covers_for_vp(vp, layout)

    assert entry["covers_paths"] == ["backend/harness/mcode.py"]
    for prefix in entry["covers_paths"]:
        assert "\\" not in prefix
        assert not prefix.endswith("/")
    assert "directory mentions ignored" in entry["basis"]


def test_task_rows_extend_the_layout():
    vp = {"id": "VP-5", "expected_result": "新增 backend/tests/unit/test_future.py 覆盖该分支"}
    layout = ["backend/harness/mcode.py"]
    tasks = [{"id": "1", "files_to_modify": ["backend/tests/unit/test_future.py"]}]

    entry = infer_covers_for_vp(vp, layout, task_rows=tasks)

    assert entry["covers_paths"] == ["backend/tests/unit/test_future.py"]


def test_discover_repo_paths_walks_a_plain_directory(tmp_path):
    (tmp_path / "backend" / "harness").mkdir(parents=True)
    (tmp_path / "backend" / "harness" / "mcode.py").write_text("x", encoding="utf-8")
    (tmp_path / "node_modules").mkdir()
    (tmp_path / "node_modules" / "skip.js").write_text("x", encoding="utf-8")

    paths = discover_repo_paths(tmp_path)

    assert "backend/harness/mcode.py" in paths
    assert all(not p.startswith("node_modules/") for p in paths)


# ---------------------------------------------------------------------------
# 2. 补齐规则：已有不动 / 空保持空 / 幂等 / 不写其它字段
# ---------------------------------------------------------------------------


def _sample_plan():
    return {
        "verification_points": [
            {
                "id": "VP-1",
                "title": "缺 covers 但能推断",
                "expected_result": "backend/harness/mcode.py 的行为",
                "assertions": [{"name": "a"}],
            },
            {
                "id": "VP-2",
                "title": "已有 covers 不动",
                "expected_result": "backend/harness/mcode.py 也会被推断但不该覆盖",
                "covers_paths": ["backend/auth/"],
                "assertions": [{"name": "b"}],
            },
            {
                "id": "VP-3",
                "title": "已有空 covers 保持空",
                "expected_result": "backend/harness/mcode.py 不应被写入",
                "covers_paths": [],
                "assertions": [],
            },
            {
                "id": "VP-4",
                "title": "缺 covers 且推不出",
                "expected_result": "浏览器页面显示「暂无计划」",
                "assertions": [],
            },
        ]
    }


def test_backfill_only_adds_covers_paths_and_respects_existing():
    plan = _sample_plan()
    before = copy.deepcopy(plan)
    layout = ["backend/harness/mcode.py", "backend/auth/token.py"]

    written = backfill_plan_covers(plan, layout)

    vps = {vp["id"]: vp for vp in plan["verification_points"]}
    assert set(written) == {"VP-1"}
    assert vps["VP-1"]["covers_paths"] == ["backend/harness/mcode.py"]
    # 已有（非空 / 空列表）一律不动 —— 连归一化都不做。
    assert vps["VP-2"]["covers_paths"] == ["backend/auth/"]
    assert vps["VP-3"]["covers_paths"] == []
    # 推不出 → 不写键（空保持空）。
    assert "covers_paths" not in vps["VP-4"]

    # 除 VP-1 新增 covers_paths 外，其余字段逐字不变。
    after = plan
    for old_vp, new_vp in zip(before["verification_points"], after["verification_points"]):
        if old_vp["id"] != "VP-1":
            assert new_vp == old_vp
        else:
            added = set(new_vp) - set(old_vp)
            assert added == {"covers_paths"}
            for key in old_vp:
                assert new_vp[key] == old_vp[key]


def test_backfill_is_idempotent():
    plan = _sample_plan()
    layout = ["backend/harness/mcode.py", "backend/auth/token.py"]

    first = backfill_plan_covers(plan, layout)
    snapshot = copy.deepcopy(plan)
    second = backfill_plan_covers(plan, layout)

    assert set(first) == {"VP-1"}
    assert second == {}
    assert plan == snapshot


def test_infer_plan_covers_only_reports_missing_keys():
    plan = _sample_plan()
    layout = ["backend/harness/mcode.py"]

    entries = infer_plan_covers(plan, layout)

    assert set(entries) == {"VP-1", "VP-4"}
    assert entries["VP-1"]["covers_paths"] == ["backend/harness/mcode.py"]
    assert entries["VP-4"]["covers_paths"] == []
    assert entries["VP-4"]["basis"]


# ---------------------------------------------------------------------------
# 3. 填上 covers 之后 may_reuse 的真假
# ---------------------------------------------------------------------------


def _covers_after_backfill():
    vp = {
        "id": "VP-R",
        "expected_result": "backend/harness/mcode.py 的 spawn 逻辑",
        "assertions": [],
    }
    entry = infer_covers_for_vp(vp, ["backend/harness/mcode.py"])
    assert entry["covers_paths"] == ["backend/harness/mcode.py"]
    return entry["covers_paths"]


def test_may_reuse_true_when_changed_disjoint_from_backfilled_covers():
    covers = _covers_after_backfill()
    changed = ("backend/routes/verification.py", "CHANGELOG.md")

    shared_hit = any(is_shared_surface(path) for path in changed)
    assert shared_hit is False
    assert may_reuse("PASSED", covers, changed, shared_hit) is True


def test_may_reuse_false_when_changed_intersects_backfilled_covers():
    covers = _covers_after_backfill()
    changed = ("backend/harness/mcode.py",)

    assert may_reuse("PASSED", covers, changed, False) is False


def test_may_reuse_false_on_shared_surface():
    covers = _covers_after_backfill()
    changed = ("backend/prompts.py",)

    # 调用方预算是 True → False；就算调用方传错 False，判据自己也会复核共享面。
    assert may_reuse("PASSED", covers, changed, True) is False
    assert may_reuse("PASSED", covers, changed, False) is False


def test_may_reuse_false_without_covers():
    """对照：缺 covers 的 VP 恒 False（哪怕本轮没有任何变更）。"""
    changed = ("backend/routes/verification.py",)
    assert may_reuse("PASSED", [], changed, False) is False
    assert may_reuse("PASSED", [], (), False) is False


# ---------------------------------------------------------------------------
# 4. CLI：可复跑、产出带依据的 covers.json、默认不落盘
# ---------------------------------------------------------------------------


def test_cli_outputs_basis_json_and_apply_is_idempotent(tmp_path):
    plan_dir = tmp_path / "plan"
    plan_dir.mkdir()
    repo = tmp_path / "repo"
    (repo / "backend" / "harness").mkdir(parents=True)
    (repo / "backend" / "harness" / "mcode.py").write_text("x", encoding="utf-8")

    plan = {
        "verification_points": [
            {
                "id": "VP-1",
                "title": "可推断",
                "expected_result": "backend/harness/mcode.py 的行为",
                "assertions": [{"name": "a"}],
                "priority": "high",
            },
            {
                "id": "VP-2",
                "title": "不可推断",
                "expected_result": "页面显示空态",
                "assertions": [],
                "priority": "low",
            },
        ]
    }
    plan_path = plan_dir / "verification_plan.json"
    plan_path.write_text(json.dumps(plan, ensure_ascii=False), encoding="utf-8")
    (plan_dir / "tasks.json").write_text(
        json.dumps({"tasks": [{"id": "1", "files_to_modify": ["backend/harness/mcode.py"]}]}),
        encoding="utf-8",
    )
    out = tmp_path / "covers.json"
    original_plan_text = plan_path.read_text(encoding="utf-8")

    rc = main([
        "--plan-dir", str(plan_dir),
        "--repo-root", str(repo),
        "--covers-out", str(out),
    ])

    assert rc == 0
    assert plan_path.read_text(encoding="utf-8") == original_plan_text
    covers = json.loads(out.read_text(encoding="utf-8"))
    assert set(covers) == {"VP-1", "VP-2"}
    assert covers["VP-1"]["covers_paths"] == ["backend/harness/mcode.py"]
    assert "backend/harness/mcode.py" in covers["VP-1"]["basis"]
    assert covers["VP-2"]["covers_paths"] == []
    assert covers["VP-2"]["basis"]

    # --apply 只补 covers_paths；再来一次不变（幂等）。
    assert main(["--plan-dir", str(plan_dir), "--repo-root", str(repo), "--apply"]) == 0
    applied = json.loads(plan_path.read_text(encoding="utf-8"))
    vp1 = applied["verification_points"][0]
    assert vp1["covers_paths"] == ["backend/harness/mcode.py"]
    assert vp1["priority"] == "high"
    assert "covers_paths" not in applied["verification_points"][1]
    applied_text = plan_path.read_text(encoding="utf-8")

    assert main(["--plan-dir", str(plan_dir), "--repo-root", str(repo), "--apply"]) == 0
    assert plan_path.read_text(encoding="utf-8") == applied_text
