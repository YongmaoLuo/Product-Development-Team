"""复用预检的判定结果 → 报告里的 ``reuse_preflight`` 块。

背景（2027-01-02，token-opt-2 第 4 步）
--------------------------------------
复用预检在每轮开工时判一次「这一轮复用了上一轮的哪些结论、哪些重跑、为什么」，
判完的结果落在账本（``plan_verification.progress_state["reuse"]``）与轮次日志里 ——
但**报告自己一个字都不说**。于是「复用没生效」只能靠翻账本或轮次日志才能发现。

这个文件钉住的是**落进报告的那一块**：

  * **账本里有 → 报告里有**，数值与账本一致；
  * **账本里没有 → 报告里没有** —— 不编造，也不炸；
  * **分母为 0 → 复用率是 ``null``** —— 不是 0%；
  * **低复用要明说** —— Markdown 视图里有一行显式提示；
  * **报告自带的块不算数** —— 报告正文是 LLM 往返的产物，它可以编一个出来。

写进报告的**只有**账本那一份判断：判定在执行器那边做完了，这里只是把它抄进
报告，复用的语义（判据、派发）一个字都没改。
"""

from __future__ import annotations

import json
import sys
from pathlib import Path
from typing import Any, Dict

import pytest

_BACKEND_DIR = Path(__file__).resolve().parents[2]
if str(_BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(_BACKEND_DIR))

from state_machine.db.connection import open as open_db  # noqa: E402
from state_machine.db.schema import migrate  # noqa: E402
from state_machine.repositories.verification_repository import (  # noqa: E402
    VerificationRepository,
)
from verification_persistence import VerificationPersistenceManager  # noqa: E402
from verification_reuse_preflight import (  # noqa: E402
    build_reuse_preflight_block,
    reuse_preflight_for_round,
)
from verification_report_md import render  # noqa: E402

pytestmark = pytest.mark.unit

#: The plan this file judges.  Not a date-shaped id: the privacy scan
#: rejects those in new files.
PLAN_ID = "reuse-preflight-plan"

#: The round the plan is in.  The judgement belongs to **this** round.
ROUND_NO = 2

#: A reuse judgement, in the shape the executor emits.
JUDGEMENT: Dict[str, Any] = {
    "round": ROUND_NO,
    "prev_round": 1,
    "counts": {
        "total": 4, "reused": 1, "rerun": 3,
        "dispatched": 2, "already_concluded": 1, "deferred": 0,
    },
    "reused": ["VP-001"],
    "decisions": [
        {
            "vp_id": "VP-001", "decision": "reused",
            "reason": "reused_from_round", "reused_from_round": 1,
        },
        {
            "vp_id": "VP-002", "decision": "rerun",
            "reason": "changed_intersect", "reused_from_round": None,
        },
        {
            "vp_id": "VP-003", "decision": "rerun",
            "reason": "changed_intersect", "reused_from_round": None,
        },
        {
            "vp_id": "VP-004", "decision": "rerun",
            "reason": "no_previous_round", "reused_from_round": None,
        },
    ],
}


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _plan_dir(tmp_path: Path) -> Path:
    """The plan's directory — its **name** is the plan id the ledger keys on."""
    plan_dir = tmp_path / "plans" / PLAN_ID
    plan_dir.mkdir(parents=True, exist_ok=True)
    return plan_dir


def _state_db(tmp_path: Path, round_no: int = ROUND_NO) -> Path:
    """A state database with this plan's row in it."""
    db_path = tmp_path / "state.db"
    conn = open_db(db_path)
    try:
        migrate(conn)
        VerificationRepository(conn).insert(
            PLAN_ID, "running", round=round_no, max_rounds=3,
        )
        conn.commit()
    finally:
        conn.close()
    return db_path


def _judge(db_path: Path, payload: Dict[str, Any]) -> None:
    """Write the round's reuse judgement into the ledger."""
    repo = VerificationRepository(open_db(db_path))
    try:
        repo.update_reuse_state(PLAN_ID, dict(payload))
    finally:
        repo._conn.close()


def _write_report(plan_dir: Path, report: Dict[str, Any]) -> Dict[str, Any]:
    """Write a report through the real write path; return what landed on disk."""
    VerificationPersistenceManager(plan_dir).update_report(report)
    return json.loads(
        (plan_dir / "verification_report.json").read_text(encoding="utf-8")
    )


# ---------------------------------------------------------------------------
# 1. The ledger's judgement lands in the report
# ---------------------------------------------------------------------------


def test_the_ledger_judgement_lands_in_the_report(
    tmp_path: Path, monkeypatch,
) -> None:
    """The block is on disk, and its numbers are the ledger's."""
    plan_dir = _plan_dir(tmp_path)
    db_path = _state_db(tmp_path)
    monkeypatch.setenv("PDT_STATE_DB_PATH", str(db_path))
    _judge(db_path, JUDGEMENT)

    report = _write_report(plan_dir, {"final_verdict": "passed"})

    block = report["reuse_preflight"]
    assert block["round"] == ROUND_NO
    # 原样照抄：缺项不补，数字不改。
    assert block["counts"] == JUDGEMENT["counts"]
    # 1 / (4 - 1) = 0.333…
    assert block["reused_rate"] == 0.333
    assert block["top_reasons"] == [
        {"reason": "changed_intersect", "count": 2},
        # 条数相同的两条按**第一次出现**的先后排 —— 排序必须是确定的。
        {"reason": "reused_from_round", "count": 1},
        {"reason": "no_previous_round", "count": 1},
    ]
    assert block["low_reuse"] is True


def test_the_markdown_view_shows_the_section(
    tmp_path: Path, monkeypatch,
) -> None:
    """The derived view says it too — counts, rate and the reasons."""
    plan_dir = _plan_dir(tmp_path)
    db_path = _state_db(tmp_path)
    monkeypatch.setenv("PDT_STATE_DB_PATH", str(db_path))
    _judge(db_path, JUDGEMENT)

    _write_report(plan_dir, {"final_verdict": "passed"})
    markdown = (plan_dir / "verification-report.md").read_text(encoding="utf-8")

    assert "## 复用预检" in markdown
    assert "共 4 个 VP" in markdown
    assert "复用 1 条" in markdown
    assert "复用率：33.3%" in markdown
    assert "changed_intersect × 2" in markdown
    # 低复用要**明说** —— 读者不必去翻账本才知道这一轮 token 花在哪儿了。
    assert "复用率低于 50%" in markdown


# ---------------------------------------------------------------------------
# 2. The edge cases of the rate
# ---------------------------------------------------------------------------


def test_the_reuse_rate_is_null_when_the_denominator_is_zero() -> None:
    """``already_concluded == total`` → 分母为 0 → 复用率是 ``null``。

    不是 0%：那一条也没复用是真的，**这一轮没有需要处理的验证点**是另一
    件事 —— 写成 0% 就是在说一件没发生的事。
    """
    block = build_reuse_preflight_block({
        "round": 1,
        "counts": {
            "total": 4, "reused": 0, "rerun": 4,
            "dispatched": 0, "already_concluded": 4, "deferred": 0,
        },
        "decisions": [],
    })

    assert block is not None
    assert block["reused_rate"] is None
    # 分母为 0 时「低复用」是无从说起的 —— 那里没有要复用的东西。
    assert block["low_reuse"] is False


def test_a_missing_count_leaves_the_rate_unknown() -> None:
    """计数不全 → 复用率算不出来（``null``），不拿 0 凑。

    一个补出来的分母会算出一个**看着像真的**复用率：读者分不出它是猜的。
    """
    block = build_reuse_preflight_block({
        "round": 1,
        # 旧账本没有 ``already_concluded`` 那一项。
        "counts": {"total": 4, "reused": 1, "rerun": 3},
        "decisions": [],
    })

    assert block is not None
    assert block["reused_rate"] is None
    assert block["counts"] == {"total": 4, "reused": 1, "rerun": 3}


def test_low_reuse_is_false_above_the_threshold() -> None:
    """复用率过半 → 不算低复用。"""
    block = build_reuse_preflight_block({
        "round": 1,
        "counts": {
            "total": 10, "reused": 8, "rerun": 2,
            "dispatched": 2, "already_concluded": 0, "deferred": 0,
        },
        "decisions": [],
    })

    assert block is not None
    assert block["reused_rate"] == 0.8
    assert block["low_reuse"] is False


def test_a_judgement_without_decisions_has_no_reasons() -> None:
    """没有判断明细 → 理由是空数组，不是一堆空理由。"""
    block = build_reuse_preflight_block({
        "round": 1,
        "counts": {"total": 2, "reused": 1, "already_concluded": 0},
        "decisions": [],
    })

    assert block is not None
    assert block["top_reasons"] == []


# ---------------------------------------------------------------------------
# 3. No judgement → no block
# ---------------------------------------------------------------------------


def test_the_block_follows_the_ledger_not_the_write_path(
    tmp_path: Path, monkeypatch,
) -> None:
    """没有账本 → 报告里没有这一块；同一套写路径，账本里有判断时就有。

    「不可得时不编造」：一个凭空补出来的 0 会让读者以为「这一轮一条都没复用」，
    而真相是「不知道」。

    这一块的有无**只**由账本说了算 —— 写路径自己不造它。所以这里两头都断言：
    没有判断时没有块，账本里有判断时块就在（差别在账本，不在写路径）。
    """
    plan_dir = _plan_dir(tmp_path)
    monkeypatch.setenv(
        "PDT_STATE_DB_PATH", str(tmp_path / "there-is-no-state.db"),
    )

    without = _write_report(plan_dir, {"final_verdict": "passed"})

    assert "reuse_preflight" not in without
    markdown = (plan_dir / "verification-report.md").read_text(encoding="utf-8")
    assert "复用预检" not in markdown

    # 同一个写路径，账本里有判断了 → 块出现。
    db_path = _state_db(tmp_path)
    monkeypatch.setenv("PDT_STATE_DB_PATH", str(db_path))
    _judge(db_path, JUDGEMENT)

    with_judgement = _write_report(plan_dir, {"final_verdict": "passed"})
    assert with_judgement["reuse_preflight"]["round"] == ROUND_NO


def test_a_plan_without_a_ledger_row_has_no_block(
    tmp_path: Path, monkeypatch,
) -> None:
    """账本里有这个计划、但这一轮还没判 → 也没有这一块。

    「还没判」与「判了但不是这一轮」是两件事，说的都是「这一轮没有可报的
    判定」—— 报告里就不该有这一块。判了之后同一套写路径就把它写出来。
    """
    plan_dir = _plan_dir(tmp_path)
    db_path = _state_db(tmp_path)
    monkeypatch.setenv("PDT_STATE_DB_PATH", str(db_path))

    without = _write_report(plan_dir, {"final_verdict": "passed"})

    assert "reuse_preflight" not in without

    _judge(db_path, JUDGEMENT)

    with_judgement = _write_report(plan_dir, {"final_verdict": "passed"})
    assert with_judgement["reuse_preflight"]["round"] == ROUND_NO


def test_a_judgement_from_another_round_is_not_this_rounds(
    tmp_path: Path, monkeypatch,
) -> None:
    """上一轮的判断不是这一轮的判断。

    账本里那份判断**写一次就留着**，下一轮判完才被换掉 —— 所以「账本里有
    判断」不等于「账本里有**这一轮**的判断」。把它报成这一轮的，报告就说
    了一件假话（读侧早有同一道闸：``routes.verification.
    _reuse_for_current_round``）。
    """
    plan_dir = _plan_dir(tmp_path)
    db_path = _state_db(tmp_path, round_no=3)
    monkeypatch.setenv("PDT_STATE_DB_PATH", str(db_path))
    _judge(db_path, {**JUDGEMENT, "round": 2})

    report = _write_report(plan_dir, {"final_verdict": "passed"})

    assert "reuse_preflight" not in report, (
        f"上一轮的判断不能当这一轮的报 — got {report.get('reuse_preflight')!r}"
    )

    # 计划走到第 2 轮了 → 那份判断**就是**这一轮的 → 块出现。
    repo = VerificationRepository(open_db(db_path))
    try:
        repo.set_state(PLAN_ID, round_n=2)
    finally:
        repo._conn.close()

    report = _write_report(plan_dir, {"final_verdict": "passed"})
    assert report["reuse_preflight"]["round"] == 2


def test_a_block_in_the_report_itself_is_not_taken_as_the_judgement(
    tmp_path: Path, monkeypatch,
) -> None:
    """报告正文里自带的块不算数。

    报告正文是 LLM 往返的产物 —— 它可以编一个 ``reuse_preflight`` 出来，
    而读者分不出真假。所以落盘时一律以账本为准：账本没有就不写（报告自带
    的那个也删掉）。
    """
    plan_dir = _plan_dir(tmp_path)
    monkeypatch.setenv(
        "PDT_STATE_DB_PATH", str(tmp_path / "there-is-no-state.db"),
    )

    report = _write_report(plan_dir, {
        "final_verdict": "passed",
        "reuse_preflight": {
            "round": 9,
            "counts": {"total": 100, "reused": 100},
            "reused_rate": 1.0,
            "top_reasons": [],
            "low_reuse": False,
        },
    })

    assert "reuse_preflight" not in report, (
        f"账本没有判断时，报告自带的块也不该落盘 — got "
        f"{report.get('reuse_preflight')!r}"
    )


# ---------------------------------------------------------------------------
# 4. The round attribution, on its own
# ---------------------------------------------------------------------------


def test_a_judgement_without_a_round_belongs_to_nobody() -> None:
    """判断里没有轮次 → 归不到任何一轮 → 不算数。"""
    assert reuse_preflight_for_round({"counts": {"total": 1}}, 2) is None


def test_the_round_attribution_accepts_the_same_round() -> None:
    """同一轮 → 那份判断就是这一轮的。"""
    payload = {"round": 2, "counts": {"total": 1}}
    assert reuse_preflight_for_round(payload, 2) == payload


# ---------------------------------------------------------------------------
# 5. The renderer, on its own
# ---------------------------------------------------------------------------


def test_the_renderer_shows_no_section_without_a_block() -> None:
    """没有块 → 没有这一节（旧报告逐字节不变）。"""
    markdown = render({"final_verdict": "passed"})

    assert "复用预检" not in markdown


def test_the_renderer_says_the_rate_cannot_be_computed() -> None:
    """算不出来就说算不出来 —— 不写成 0%。"""
    markdown = render({
        "final_verdict": "passed",
        "reuse_preflight": {
            "round": 1,
            "counts": {
                "total": 4, "reused": 0,
                "already_concluded": 4, "dispatched": 0,
            },
            "reused_rate": None,
            "top_reasons": [],
            "low_reuse": False,
        },
    })

    assert "## 复用预检" in markdown
    assert "复用率：无法计算" in markdown
    assert "复用率低于 50%" not in markdown
