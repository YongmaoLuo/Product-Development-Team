"""验证轮预算按 VP 数推导（2027-01-01）。

背景
----
验证要跑多少轮，与「计划有多少个验证点」强相关（历史 147 个 plan，跨 reset
累计轮数口径：``cum = 0.537 × n_vps − 5.2``，R²=0.67；任务数 R²=0.53；代码
行数只有 0.19 且 start 时不可知）。固定的 4 轮只覆盖 44% 的 plan，所以预算
改成按 VP 数推导：

    ``max_rounds = max(4, ceil(0.75 × n_vps))``

这个文件钉住那条公式本身，以及「哪些 VP 算还没解决」这条读数口径。读盘那
一半（``vp_ids`` / ``unresolved_vp_ids``）是 reset 路径的输入：reset 之后
预算按「还没 PASSED 的 VP 数」重算，而不是沿用旧预算。

只有 ``status == "PASSED"`` 算已解决 —— FAILED / PARTIAL / SKIPPED /
DEFERRED / UNKNOWN 等等一切都算**未解决**。这条口径与
``failure_review._failed_vp_ids`` 一致（``status != "PASSED"`` 即失败）。
"""

from __future__ import annotations

import json
import math
from pathlib import Path

import pytest

import verification_round_budget as vrb


# ---------------------------------------------------------------------------
# 公式
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("n_vps,expected", [
    # 没有验证点 / 不知道有多少 → 下限 4。
    (0, 4),
    (None, 4),
    (-5, 4),
    # 5 个 VP 还在下限之内（ceil(3.75) = 4）。
    (1, 4),
    (5, 4),
    # 6 个 VP 起就离开了下限。
    (6, 5),
    # 历史样本里的两个真实规模：33 个 VP → 25 轮；146 个 VP → 110 轮。
    (33, 25),
    (146, 110),
    # 荒谬大的数被夹在 API 的上限（1000）之内。
    (10 ** 9, 1000),
    (10 ** 18, 1000),
])
def test_rounds_for_vp_count(n_vps, expected: int) -> None:
    assert vrb.rounds_for_vp_count(n_vps) == expected


def test_the_integer_ceiling_is_the_float_formula() -> None:
    """整数算式 ``(3n + 3) // 4`` 与 ``ceil(0.75 × n)`` 逐个整数相等。

    生产路径用整数算式（不会在大数上被浮点舍入骗到），但它必须**就是**
    那条产品公式 —— 这条断言把两者钉在一起。
    """
    for n_vps in range(0, 1000):
        assert vrb.rounds_for_vp_count(n_vps) == max(
            4, math.ceil(0.75 * n_vps),
        )


def test_the_floor_is_the_server_default() -> None:
    """``DEFAULT_MIN_ROUNDS`` 与 ``server.DEFAULT_MAX_VERIFICATION_ROUNDS``
    是同一个数字 —— 一个是下限，一个是回落值，指向同一条底线。
    """
    import server

    assert vrb.DEFAULT_MIN_ROUNDS == server.DEFAULT_MAX_VERIFICATION_ROUNDS
    assert vrb.DEFAULT_MIN_ROUNDS == 4


def test_the_cap_is_the_api_maximum() -> None:
    """上限是 API 允许的最大预算（``le=1000``）。"""
    assert vrb.MAX_ROUNDS_CAP == 1000


# ---------------------------------------------------------------------------
# 读盘：计划里的 VP 清单
# ---------------------------------------------------------------------------


def _write_plan(plan_dir: Path, ids) -> None:
    plan_dir.mkdir(parents=True, exist_ok=True)
    (plan_dir / "verification_plan.json").write_text(
        json.dumps({
            "services": [{"name": "api", "port": 8652}],
            "verification_points": [
                {"id": vp_id, "title": f"point {vp_id}"} for vp_id in ids
            ],
        }),
        encoding="utf-8",
    )


def _write_report(plan_dir: Path, entries) -> None:
    plan_dir.mkdir(parents=True, exist_ok=True)
    (plan_dir / "verification_report.json").write_text(
        json.dumps({"verification_results": entries}),
        encoding="utf-8",
    )


def test_vp_ids_reads_the_plan(tmp_path: Path) -> None:
    _write_plan(tmp_path, ["VP-001", "VP-002", "VP-003"])
    assert vrb.vp_ids(tmp_path) == ["VP-001", "VP-002", "VP-003"]


def test_vp_ids_is_none_when_the_plan_file_is_missing(tmp_path: Path) -> None:
    assert vrb.vp_ids(tmp_path) is None


def test_vp_ids_is_none_when_the_plan_file_is_broken(tmp_path: Path) -> None:
    tmp_path.mkdir(parents=True, exist_ok=True)
    (tmp_path / "verification_plan.json").write_text("{not json", encoding="utf-8")
    assert vrb.vp_ids(tmp_path) is None


def test_vp_ids_is_none_when_the_file_is_not_a_vp_list(tmp_path: Path) -> None:
    """一份没有 ``verification_points`` 的文件不是 VP 清单。

    ``None``（拿不到数据）与 ``[]``（这个计划没有验证点）是两件事：前者让
    调用方回落自己的默认预算，后者让预算落到下限 4。
    """
    tmp_path.mkdir(parents=True, exist_ok=True)
    (tmp_path / "verification_plan.json").write_text("{}", encoding="utf-8")
    assert vrb.vp_ids(tmp_path) is None


def test_vp_ids_is_empty_for_a_plan_with_no_points(tmp_path: Path) -> None:
    _write_plan(tmp_path, [])
    assert vrb.vp_ids(tmp_path) == []


# ---------------------------------------------------------------------------
# 读盘：还没解决的 VP
# ---------------------------------------------------------------------------


def test_only_passed_counts_as_resolved(tmp_path: Path) -> None:
    """PASSED 之外的每一种状态都算未解决。"""
    _write_plan(tmp_path, ["VP-1", "VP-2", "VP-3", "VP-4", "VP-5"])
    _write_report(tmp_path, [
        {"id": "VP-1", "status": "PASSED"},
        {"id": "VP-2", "status": "FAILED"},
        {"id": "VP-3", "status": "PARTIAL"},
        {"id": "VP-4", "status": "DEFERRED"},
        {"id": "VP-5", "status": "SKIPPED"},
    ])
    assert vrb.unresolved_vp_ids(tmp_path) == [
        "VP-2", "VP-3", "VP-4", "VP-5",
    ]


def test_a_vp_the_report_never_judged_is_unresolved(tmp_path: Path) -> None:
    """计划里有、报告里没判定的 VP 算未解决 —— 它还没被证明通过。"""
    _write_plan(tmp_path, ["VP-1", "VP-2", "VP-3"])
    _write_report(tmp_path, [{"id": "VP-1", "status": "PASSED"}])
    assert vrb.unresolved_vp_ids(tmp_path) == ["VP-2", "VP-3"]


def test_a_missing_report_means_every_vp_is_unresolved(tmp_path: Path) -> None:
    _write_plan(tmp_path, ["VP-1", "VP-2", "VP-3"])
    assert vrb.unresolved_vp_ids(tmp_path) == ["VP-1", "VP-2", "VP-3"]


def test_a_broken_report_means_every_vp_is_unresolved(tmp_path: Path) -> None:
    tmp_path.mkdir(parents=True, exist_ok=True)
    _write_plan(tmp_path, ["VP-1", "VP-2"])
    (tmp_path / "verification_report.json").write_text("{oops", encoding="utf-8")
    assert vrb.unresolved_vp_ids(tmp_path) == ["VP-1", "VP-2"]


def test_no_plan_and_no_report_is_no_answer(tmp_path: Path) -> None:
    """两份文件都没有 → 拿不到数据（``None``），不是「零个未解决」。"""
    assert vrb.unresolved_vp_ids(tmp_path) is None


def test_a_report_only_plan_still_answers(tmp_path: Path) -> None:
    """计划清单没有、报告有 → 全集取报告的 id。"""
    _write_report(tmp_path, [
        {"id": "VP-7", "status": "PASSED"},
        {"id": "VP-8", "status": "FAILED"},
    ])
    assert vrb.unresolved_vp_ids(tmp_path) == ["VP-8"]


# ---------------------------------------------------------------------------
# 推导
# ---------------------------------------------------------------------------


def test_derived_max_rounds_uses_the_total_count(tmp_path: Path) -> None:
    _write_plan(tmp_path, [f"VP-{i:03d}" for i in range(33)])
    assert vrb.derived_max_rounds(tmp_path) == 25
    assert vrb.derived_max_rounds(tmp_path, unresolved_only=False) == 25


def test_derived_max_rounds_uses_the_unresolved_count(tmp_path: Path) -> None:
    """33 个 VP，31 个已通过 → 预算 4（不是 25）。"""
    _write_plan(tmp_path, [f"VP-{i:03d}" for i in range(33)])
    _write_report(tmp_path, [
        {"id": f"VP-{i:03d}", "status": "PASSED"} for i in range(31)
    ] + [
        {"id": "VP-031", "status": "FAILED"},
        {"id": "VP-032", "status": "DEFERRED"},
    ])
    assert vrb.derived_max_rounds(tmp_path, unresolved_only=True) == 4


def test_derived_max_rounds_is_none_without_data(tmp_path: Path) -> None:
    assert vrb.derived_max_rounds(tmp_path) is None
    assert vrb.derived_max_rounds(tmp_path, unresolved_only=True) is None
