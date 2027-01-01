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

import inspect
import json
import math
from pathlib import Path

import pytest

import verification_round_budget as vrb
# ``server`` first: ``verification_loop`` imports it, and ``server`` imports
# back — importing the inner one first trips that cycle.
import server  # noqa: E402
import verification_loop as vl  # noqa: E402
import round_process_ledger  # noqa: E402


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


# ---------------------------------------------------------------------------
# 自动验证入口：预算的解析（2027-01-01）
#
# 生产上最主要的自动验证入口是 ``routes/execution.py`` 里的
# ``_server._run_auto_verification_loop(plan_id, plan_dir, project_dir,
# tool=req.tool)`` —— 它**不带**预算。旧契约下这个入口落进
# ``max_rounds = server.DEFAULT_MAX_VERIFICATION_ROUNDS``（固定 4），而 4 只
# 覆盖 44% 的历史 plan。所以这条入口必须自己推导预算。
# ---------------------------------------------------------------------------


@pytest.fixture(autouse=True)
def _clean_ledger():
    """The round ledger is process-wide state — one test must not lend its
    round to the next one."""
    round_process_ledger.reset_for_tests()
    yield
    round_process_ledger.reset_for_tests()


def test_the_resolver_derives_the_budget_from_the_vp_count(tmp_path: Path) -> None:
    """33 个验证点 → 25 轮。"""
    _write_plan(tmp_path, [f"VP-{i:03d}" for i in range(33)])
    assert vl._resolve_verification_max_rounds("plan-33", tmp_path, None) == 25


def test_the_resolver_falls_back_to_the_default_without_a_plan(
    tmp_path: Path,
) -> None:
    """读不到验证点 → 回落 ``DEFAULT_MAX_VERIFICATION_ROUNDS``（4）。"""
    assert vl._resolve_verification_max_rounds(
        "plan-empty", tmp_path, None,
    ) == server.DEFAULT_MAX_VERIFICATION_ROUNDS
    assert server.DEFAULT_MAX_VERIFICATION_ROUNDS == 4


def test_the_resolver_keeps_an_explicit_budget(tmp_path: Path) -> None:
    """调用者明说的预算照用 —— 推导只发生在「没人说预算」的时候。"""
    _write_plan(tmp_path, [f"VP-{i:03d}" for i in range(33)])
    assert vl._resolve_verification_max_rounds("plan-33", tmp_path, 7) == 7


@pytest.mark.parametrize("func_name", [
    "_run_auto_verification_loop",
    "_run_auto_verification_loop_inner",
])
def test_the_auto_loop_names_no_budget_by_default(func_name: str) -> None:
    """两个入口的 ``max_rounds`` 默认值必须是 ``None``。

    旧契约的默认值是 ``server.DEFAULT_MAX_VERIFICATION_ROUNDS``（4），
    于是自动入口永远拿固定 4 跑。默认值改了，这条锁就红了。
    """
    default = inspect.signature(
        getattr(server, func_name)
    ).parameters["max_rounds"].default
    assert default is None, (
        f"{func_name} 的 max_rounds 默认值必须是 None（没人说预算），"
        f"现在是 {default!r} —— 自动入口会永远拿固定预算跑"
    )


def test_the_auto_entry_hands_the_derived_budget_to_the_loop(
    tmp_path: Path, monkeypatch,
) -> None:
    """生产入口走一遍：推导出来的预算必须真的到达循环本体。

    ``routes/execution.py`` 的自动入口调的是
    ``_server._run_auto_verification_loop(plan_id, plan_dir, project_dir,
    tool=...)`` —— 不带预算。这里从那个入口进去，断言循环本体收到的是
    推导出来的 25，而不是固定的 4。
    """
    plan_id = "20270101-vp-33"
    plan_dir = tmp_path / "plans" / plan_id
    plan_dir.mkdir(parents=True, exist_ok=True)
    _write_plan(plan_dir, [f"VP-{i:03d}" for i in range(33)])

    seen: dict = {}

    def fake_inner(plan_id_, plan_dir_, project_dir_, **kwargs):
        seen["max_rounds"] = kwargs.get("max_rounds")
        return None

    monkeypatch.setattr(server, "_run_auto_verification_loop_inner", fake_inner)
    monkeypatch.setattr(
        server, "_reap_managed_services", lambda *a, **k: None,
    )

    outcome = vl._run_auto_verification_loop(plan_id, plan_dir, tmp_path)

    assert outcome.refused is False, (
        f"这一轮被拒绝了：{outcome!r} —— 那就没有预算可言"
    )
    assert seen["max_rounds"] == 25, (
        f"自动入口没有把推导出来的预算交给循环：{seen['max_rounds']!r}"
    )


def test_the_auto_entry_falls_back_without_a_plan(tmp_path: Path, monkeypatch) -> None:
    """没有验证点清单 → 自动入口回落固定 4，而不是没有预算。"""
    plan_id = "20270101-vp-none"
    plan_dir = tmp_path / "plans" / plan_id
    plan_dir.mkdir(parents=True, exist_ok=True)

    seen: dict = {}

    def fake_inner(plan_id_, plan_dir_, project_dir_, **kwargs):
        seen["max_rounds"] = kwargs.get("max_rounds")
        return None

    monkeypatch.setattr(server, "_run_auto_verification_loop_inner", fake_inner)
    monkeypatch.setattr(
        server, "_reap_managed_services", lambda *a, **k: None,
    )

    vl._run_auto_verification_loop(plan_id, plan_dir, tmp_path)

    assert seen["max_rounds"] == server.DEFAULT_MAX_VERIFICATION_ROUNDS, (
        f"没有 VP 清单时自动入口拿到的是 {seen['max_rounds']!r}"
    )

