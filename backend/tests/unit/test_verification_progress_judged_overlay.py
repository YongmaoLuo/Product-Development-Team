"""进度的终态桶以「**最新最终判定**」为准（判定结论覆盖 Phase-2 原始裁决）。

背景
----
``GET /api/verification/{plan_id}/progress`` 的三个终态桶从
``plan_verification.verdicts`` 派生 —— 那是 **Phase 2 执行器**的**原始
裁决**。操作者要看的却是 **Phase 3 判定**之后的结论：判定层会把一条
FAILED 翻成 PASSED、把一条 PASSED 降成 PARTIAL、把一条 DEFERRED 说成
SKIPPED。两个来源于是漂开。

2026-12-30 现场（132 个验证点的第 1 轮）：

  * 原始裁决：PASSED 99 / FAILED 12 / DEFERRED 4 / UNKNOWN 17
    → 进度接口回答 ``completed 99 / failed 12 / pending 21``；
  * 判定之后：PASSED 103 / FAILED 5 / PARTIAL 3 / SKIPPED 4 / UNKNOWN 17
    → 正确答案应当是 ``completed 103 / failed 8 / skipped 4 / pending 17``。

判定结论不能只住在 ``verification_report.json`` 里：那份报告会被
base-drift 的空轮覆盖成 ``BLOCKED`` + 空结果，也会在新一轮开工时被
``snapshot_round_results`` + ``clear_round_results`` 清空 —— 2026-12-30
14:58 那一轮空轮就把 08:01 的判定结论整个冲掉了。所以判定结论另落一份
sidecar（``plans/{id}/verification_judged_results.json``），读侧从它取。

契约
----
  * **T1** 最新一轮已有判定结论时，三个桶 / ``counts`` / ``vps[].status``
    以判定后状态为准：PASSED → completed，FAILED / PARTIAL / BLOCKED →
    failed（PARTIAL 与 FAILED 同等 —— orchestrator 按失败种修复任务），
    SKIPPED → skipped，UNKNOWN / DEFERRED → 不进任何终态桶（留在 pending）；
  * **T2** 判定结论扛得住之后报告被覆盖（BLOCKED 空轮 / 新一轮
    snapshot+clear）—— 它不靠报告；
  * **T3** 判定尚未产生时（本轮在跑 / 判定未完成 / 降级 fallback /
    判定被拒）保持现状：verdict 表派生；
  * **T4** 新一轮不得被上一轮的判定压住 —— 轮次号前进，旧的判定立刻
    失效，新一轮回到 verdict 表派生；
  * **T5** 不是判定的就不算判定：降级报告（``_generate_minimal_report``）
    与判定合并不完整，都不写那份持久记录。
"""

from __future__ import annotations

import json
import re
import sys
from pathlib import Path
from typing import Any, Dict, List, Optional

import pytest

# ``backend/`` 在 ``sys.path`` 上，``server`` / ``routes.verification`` /
# ``verification_judged_results`` 才 import 得到（与同目录其它用例同一套路）。
_BACKEND_DIR = Path(__file__).resolve().parent.parent.parent
if str(_BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(_BACKEND_DIR))

from fastapi.testclient import TestClient  # noqa: E402

from server import app  # noqa: E402
from verification_judged_results import (  # noqa: E402
    JUDGED_RESULTS_FILENAME,
    write_judged_results,
)


# ---------------------------------------------------------------------------
# Fixtures / helpers
# ---------------------------------------------------------------------------


@pytest.fixture
def client() -> TestClient:
    """A FastAPI TestClient bound to the real ``server.app``."""
    return TestClient(app)


def _write_plan(
    plan_dir: Path,
    *,
    plan_id: str,
    vps: List[Dict[str, Any]],
) -> None:
    """Write the plan's ``verification_plan.json`` (the VP universe)."""
    plan_dir.mkdir(parents=True, exist_ok=True)
    (plan_dir / "verification_plan.json").write_text(
        json.dumps(
            {"plan_id": plan_id, "verification_points": vps},
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )


def _write_row(
    plan_id: str,
    *,
    progress_state: Dict[str, Any],
    verdicts: Optional[List[Dict[str, Any]]] = None,
    round_no: int = 1,
) -> None:
    """Write the ``plan_verification`` row: progress_state + verdicts + round."""
    import server
    from state_machine.db.connection import open as open_db
    from state_machine.db.schema import migrate
    from state_machine.repositories.verification_repository import (
        VerificationRepository,
    )

    db_path = server._state_db_path(None)
    db_path.parent.mkdir(parents=True, exist_ok=True)
    conn = open_db(db_path)
    try:
        migrate(conn)
        repo = VerificationRepository(conn)
        repo.insert(
            plan_id,
            verification_status="running",
            progress_state=progress_state,
            verdicts=[],
            round=round_no,
        )
        for verdict in verdicts or []:
            repo.append_verdict(plan_id, verdict)
    finally:
        conn.close()


def _progress_state(
    *,
    completed: Optional[List[str]] = None,
    failed: Optional[List[str]] = None,
    skipped: Optional[List[str]] = None,
) -> Dict[str, Any]:
    """A ``progress_state`` payload (the three cached index lists)."""
    return {
        "current_vp": None,
        "completed_vps": list(completed or []),
        "failed_vps": list(failed or []),
        "skipped_vps": list(skipped or []),
        "updated_at": "2026-12-30T08:01:00.000000Z",
    }


def _vp(vp_id: str, title: str = "some criterion") -> Dict[str, Any]:
    return {
        "id": vp_id,
        "title": title,
        "verification_method": "automated_test",
        "layer": 1,
    }


def _get_progress(client: TestClient, plan_id: str) -> Dict[str, Any]:
    response = client.get(f"/api/verification/{plan_id}/progress")
    assert response.status_code == 200, response.text
    return response.json()


def _write_judged(
    plan_dir: Path,
    *,
    round_no: int,
    results: List[Dict[str, Any]],
    written_at: str = "2026-12-30T08:01:00+00:00",
) -> Path:
    """Write the judged-results sidecar (through the production writer)."""
    assert write_judged_results(
        plan_dir,
        round_number=round_no,
        results=results,
        written_at=written_at,
    )
    return plan_dir / JUDGED_RESULTS_FILENAME


def _write_blocked_report(plan_dir: Path) -> None:
    """Overwrite the report the way a base-drift **empty round** does."""
    (plan_dir / "verification_report.json").write_text(
        json.dumps(
            {
                "overall_status": "BLOCKED",
                "verification_results": [],
                "requirement_deviations": [],
                "summary": "base drift conflicts",
                "stop_reason": "base_drift_conflicts",
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )


# ---------------------------------------------------------------------------
# The production-shaped fixture: 138 points, 6 retired → 132 on display.
# ---------------------------------------------------------------------------

#: The display set's ids, in order (132 of them).
DISPLAY_IDS = ["VP-{:03d}".format(index) for index in range(1, 133)]

#: The raw verdicts, exactly as the production row holds them:
#: PASSED 99 / FAILED 12 / DEFERRED 4 / UNKNOWN 17.
RAW_PASSED = DISPLAY_IDS[0:99]
RAW_FAILED = DISPLAY_IDS[99:111]
RAW_DEFERRED = DISPLAY_IDS[111:115]
RAW_UNKNOWN = DISPLAY_IDS[115:132]

#: The judged conclusion: PASSED 103 / FAILED 5 / PARTIAL 3 / SKIPPED 4 /
#: UNKNOWN 17 — five of the raw failures flipped, two demoted, one raw
#: PASSED demoted, and the four deferred ones called skipped.
JUDGED_PASSED = DISPLAY_IDS[0:98] + RAW_FAILED[0:5]
JUDGED_FAILED = RAW_FAILED[5:10]
JUDGED_PARTIAL = [DISPLAY_IDS[98]] + RAW_FAILED[10:12]
JUDGED_SKIPPED = RAW_DEFERRED
JUDGED_UNKNOWN = RAW_UNKNOWN


def _raw_verdicts() -> List[Dict[str, Any]]:
    """The raw verdict table (Phase 2's own words)."""
    entries: List[Dict[str, Any]] = []
    for vp_id in RAW_PASSED:
        entries.append({"vp_id": vp_id, "status": "PASSED"})
    for vp_id in RAW_FAILED:
        entries.append({
            "vp_id": vp_id, "status": "FAILED", "reasons": ["断言失败"],
        })
    for vp_id in RAW_DEFERRED:
        entries.append({"vp_id": vp_id, "status": "DEFERRED"})
    for vp_id in RAW_UNKNOWN:
        entries.append({"vp_id": vp_id, "status": "UNKNOWN"})
    return entries


def _judged_entries() -> List[Dict[str, Any]]:
    """The judged conclusion (Phase 3's words), with reasons on the failures."""
    entries: List[Dict[str, Any]] = []
    for vp_id in JUDGED_PASSED:
        entries.append({"id": vp_id, "status": "PASSED"})
    for vp_id in JUDGED_FAILED:
        entries.append({
            "id": vp_id,
            "status": "FAILED",
            "actual_result": "判定层说这条没过：{}".format(vp_id),
        })
    for vp_id in JUDGED_PARTIAL:
        entries.append({
            "id": vp_id,
            "status": "PARTIAL",
            "actual_result": "判定层说这条只过了一半：{}".format(vp_id),
        })
    for vp_id in JUDGED_SKIPPED:
        entries.append({"id": vp_id, "status": "SKIPPED"})
    for vp_id in JUDGED_UNKNOWN:
        entries.append({"id": vp_id, "status": "UNKNOWN"})
    return entries


def _production_plan(plan_dir: Path, plan_id: str) -> None:
    """The plan as production has it: 138 points, 6 of them retired."""
    vps = [_vp(vp_id) for vp_id in DISPLAY_IDS]
    vps += [
        {**_vp("VP-{:03d}".format(index)), "obsolete": True}
        for index in range(133, 139)
    ]
    _write_plan(plan_dir, plan_id=plan_id, vps=vps)


# ---------------------------------------------------------------------------
# T1 — the judged conclusion wins over the raw verdicts
# ---------------------------------------------------------------------------


def test_judged_conclusion_replaces_the_raw_verdicts(
    client: TestClient,
    isolated_plans_dir,  # noqa: F841  — autouse fixture; doc reference
) -> None:
    """T1：最新一轮的判定结论说了算。

    生产现场那 132 个验证点：原始裁决说 99 过 / 12 败 / 4 延后 / 17 未知，
    判定之后是 103 过 / 5 败 / 3 部分 / 4 跳过 / 17 未知。进度接口必须
    回答**判定之后**的那一份。
    """
    plan_id = "20261230-judged-overlay"
    plan_dir = isolated_plans_dir / plan_id
    _production_plan(plan_dir, plan_id)
    _write_row(
        plan_id,
        progress_state=_progress_state(),
        verdicts=_raw_verdicts(),
        round_no=1,
    )
    _write_judged(plan_dir, round_no=1, results=_judged_entries())

    payload = _get_progress(client, plan_id)
    counts = payload["counts"]

    assert counts["total"] == 132
    assert counts["completed"] == 103
    assert counts["failed"] == 8          # 5 FAILED + 3 PARTIAL
    assert counts["skipped"] == 4
    assert counts["pending"] == 17        # the 17 UNKNOWN
    assert counts["in_progress"] == 0

    # The buckets carry exactly the judged set.
    assert set(payload["completed_vps"]) == set(JUDGED_PASSED)
    assert set(payload["failed_vps"]) == set(JUDGED_FAILED) | set(JUDGED_PARTIAL)
    assert set(payload["skipped_vps"]) == set(JUDGED_SKIPPED)
    assert set(payload["pending_vps"]) == set(JUDGED_UNKNOWN)

    # And the five flipped failures are **not** failures any more.
    for vp_id in RAW_FAILED[0:5]:
        assert vp_id not in payload["failed_vps"]
        assert vp_id in payload["completed_vps"]
    # The two demoted ones are failures (PARTIAL counts as failed).
    for vp_id in RAW_FAILED[10:12]:
        assert vp_id in payload["failed_vps"]
    # The demoted PASSED is a failure too.
    assert DISPLAY_IDS[98] in payload["failed_vps"]


def test_every_vp_entry_carries_the_judged_status(
    client: TestClient,
    isolated_plans_dir,  # noqa: F841  — autouse fixture; doc reference
) -> None:
    """T1：``vps[].status`` 与桶同源 —— 判定说完成就是完成。"""
    plan_id = "20261230-judged-status"
    plan_dir = isolated_plans_dir / plan_id
    _write_plan(
        plan_dir,
        plan_id=plan_id,
        vps=[_vp("VP-A"), _vp("VP-B"), _vp("VP-C")],
    )
    _write_row(
        plan_id,
        progress_state=_progress_state(),
        verdicts=[
            {"vp_id": "VP-A", "status": "PASSED"},
            {"vp_id": "VP-B", "status": "FAILED"},
            {"vp_id": "VP-C", "status": "PASSED"},
        ],
        round_no=1,
    )
    _write_judged(
        plan_dir,
        round_no=1,
        results=[
            {"id": "VP-A", "status": "PASSED"},
            {"id": "VP-B", "status": "PASSED"},     # 翻案
            {"id": "VP-C", "status": "PARTIAL"},    # 降级
        ],
    )

    payload = _get_progress(client, plan_id)
    statuses = {entry["id"]: entry["status"] for entry in payload["vps"]}

    assert statuses == {
        "VP-A": "completed",
        "VP-B": "completed",
        "VP-C": "failed",
    }


def test_judged_unknown_and_deferred_stay_pending(
    client: TestClient,
    isolated_plans_dir,  # noqa: F841  — autouse fixture; doc reference
) -> None:
    """T1：判定说「没验出结论」的，不进任何终态桶。

    UNKNOWN / DEFERRED 既不是成功也不是失败 —— 折算成失败会凭空生产一条
    修复任务，折算成成功会把没验过的东西记成「验证通过」。
    """
    plan_id = "20261230-judged-pending"
    plan_dir = isolated_plans_dir / plan_id
    _write_plan(
        plan_dir,
        plan_id=plan_id,
        vps=[_vp("VP-U"), _vp("VP-D")],
    )
    _write_row(
        plan_id,
        progress_state=_progress_state(),
        verdicts=[
            {"vp_id": "VP-U", "status": "PASSED"},
            {"vp_id": "VP-D", "status": "PASSED"},
        ],
        round_no=1,
    )
    _write_judged(
        plan_dir,
        round_no=1,
        results=[
            {"id": "VP-U", "status": "UNKNOWN"},
            {"id": "VP-D", "status": "DEFERRED"},
        ],
    )

    payload = _get_progress(client, plan_id)

    assert payload["pending_vps"] == ["VP-U", "VP-D"]
    assert payload["completed_vps"] == []
    assert payload["failed_vps"] == []
    assert payload["skipped_vps"] == []
    assert payload["counts"]["pending"] == 2


def test_judged_blocked_counts_as_failed(
    client: TestClient,
    isolated_plans_dir,  # noqa: F841  — autouse fixture; doc reference
) -> None:
    """T1：判定说 BLOCKED 的也在失败桶里（验不下去也得有人去修）。"""
    plan_id = "20261230-judged-blocked"
    plan_dir = isolated_plans_dir / plan_id
    _write_plan(plan_dir, plan_id=plan_id, vps=[_vp("VP-B")])
    _write_row(
        plan_id,
        progress_state=_progress_state(),
        verdicts=[{"vp_id": "VP-B", "status": "PASSED"}],
        round_no=1,
    )
    _write_judged(
        plan_dir,
        round_no=1,
        results=[{"id": "VP-B", "status": "BLOCKED"}],
    )

    payload = _get_progress(client, plan_id)

    assert payload["failed_vps"] == ["VP-B"]
    assert payload["counts"]["failed"] == 1


def test_the_failure_reason_comes_from_the_judgment(
    client: TestClient,
    isolated_plans_dir,  # noqa: F841  — autouse fixture; doc reference
) -> None:
    """失败原因与失败桶**同源**：判定给了原因就用判定的。

    2026-10-23 起就有的规矩：原因必须与桶来自同一份结论，否则卡片上
    会出现「桶说失败、原因说通过」的组合。
    """
    plan_id = "20261230-judged-reason"
    plan_dir = isolated_plans_dir / plan_id
    _write_plan(plan_dir, plan_id=plan_id, vps=[_vp("VP-F")])
    _write_row(
        plan_id,
        progress_state=_progress_state(),
        verdicts=[{
            "vp_id": "VP-F",
            "status": "FAILED",
            "reasons": ["执行器的原始理由"],
        }],
        round_no=1,
    )
    _write_judged(
        plan_dir,
        round_no=1,
        results=[{
            "id": "VP-F",
            "status": "FAILED",
            "actual_result": "判定层的理由",
        }],
    )

    payload = _get_progress(client, plan_id)
    entry = next(v for v in payload["vps"] if v["id"] == "VP-F")

    assert entry["actual_result"] == "判定层的理由"


def test_the_judgment_carries_its_own_round_and_time(
    client: TestClient,
    isolated_plans_dir,  # noqa: F841  — autouse fixture; doc reference
) -> None:
    """判定自己的轮次与判定时间另起字段，原始裁决的两个字段一个字不改。

    ``verdict_round`` / ``verdict_recorded_at`` 说的是**原始裁决**；判定
    覆盖之后，显示出来的结论是判定给的 —— 它的轮次与时间是另外两个字段。
    """
    plan_id = "20261230-judged-stamps"
    plan_dir = isolated_plans_dir / plan_id
    _write_plan(plan_dir, plan_id=plan_id, vps=[_vp("VP-S")])
    _write_row(
        plan_id,
        progress_state=_progress_state(),
        verdicts=[{
            "vp_id": "VP-S",
            "status": "FAILED",
            "round": 1,
            "recorded_at": "2026-12-30T06:50:00+00:00",
        }],
        round_no=1,
    )
    _write_judged(
        plan_dir,
        round_no=1,
        results=[{"id": "VP-S", "status": "FAILED"}],
        written_at="2026-12-30T08:01:00+00:00",
    )

    payload = _get_progress(client, plan_id)
    entry = next(v for v in payload["vps"] if v["id"] == "VP-S")

    # The raw verdict's own stamps are untouched.
    assert entry["verdict_round"] == 1
    assert entry["verdict_recorded_at"] == "2026-12-30T06:50:00+00:00"
    # The judgment's stamps are additive.
    assert entry["judgment_round"] == 1
    assert entry["judgment_recorded_at"] == "2026-12-30T08:01:00+00:00"


def test_a_judged_id_outside_the_plan_never_enters_a_bucket(
    client: TestClient,
    isolated_plans_dir,  # noqa: F841  — autouse fixture; doc reference
) -> None:
    """判定说到一个计划里没有的 id —— 它不许进任何桶。

    否则 ``counts.completed`` 会超过 ``counts.total``（进度条的分子比
    分母还大）。
    """
    plan_id = "20261230-judged-ghost"
    plan_dir = isolated_plans_dir / plan_id
    _write_plan(plan_dir, plan_id=plan_id, vps=[_vp("VP-A")])
    _write_row(
        plan_id,
        progress_state=_progress_state(),
        verdicts=[{"vp_id": "VP-A", "status": "PASSED"}],
        round_no=1,
    )
    _write_judged(
        plan_dir,
        round_no=1,
        results=[
            {"id": "VP-A", "status": "PASSED"},
            {"id": "VP-GHOST", "status": "FAILED"},
        ],
    )

    payload = _get_progress(client, plan_id)

    assert "VP-GHOST" not in payload["completed_vps"]
    assert "VP-GHOST" not in payload["failed_vps"]
    assert "VP-GHOST" not in payload["skipped_vps"]
    assert "VP-GHOST" not in payload["pending_vps"]
    assert payload["counts"]["total"] == 1
    assert payload["counts"]["completed"] == 1
    assert payload["counts"]["failed"] == 0


def test_a_vp_the_judgment_did_not_mention_keeps_its_verdict(
    client: TestClient,
    isolated_plans_dir,  # noqa: F841  — autouse fixture; doc reference
) -> None:
    """判定没提到的验证点，裁决表仍然是它唯一的证据。

    判定不是万能的：它判的是这一轮的结果，裁决表判的是这一轮跑过的
    验证点。判定没提到的那一条，桶必须还是裁决派生的那一个。
    """
    plan_id = "20261230-judged-partial-cover"
    plan_dir = isolated_plans_dir / plan_id
    _write_plan(
        plan_dir,
        plan_id=plan_id,
        vps=[_vp("VP-A"), _vp("VP-B")],
    )
    _write_row(
        plan_id,
        progress_state=_progress_state(),
        verdicts=[
            {"vp_id": "VP-A", "status": "PASSED"},
            {"vp_id": "VP-B", "status": "FAILED"},
        ],
        round_no=1,
    )
    # The judgment only speaks about VP-A.
    _write_judged(
        plan_dir,
        round_no=1,
        results=[{"id": "VP-A", "status": "PASSED"}],
    )

    payload = _get_progress(client, plan_id)

    assert payload["completed_vps"] == ["VP-A"]
    assert payload["failed_vps"] == ["VP-B"]
    assert payload["counts"]["failed"] == 1


# ---------------------------------------------------------------------------
# T2 — the judgment survives the report being overwritten
# ---------------------------------------------------------------------------


def test_the_judgment_survives_a_blocked_empty_round(
    client: TestClient,
    isolated_plans_dir,  # noqa: F841  — autouse fixture; doc reference
) -> None:
    """T2：报告被 base-drift 的空轮覆盖成 BLOCKED，判定结论还在。

    2026-12-30 14:58 的现场就是这样：那一轮什么都没测，报告被写成
    ``BLOCKED`` + 空结果，08:01 的判定结论随之「消失」。判定结论不靠
    报告，所以它不消失。
    """
    plan_id = "20261230-judged-survives"
    plan_dir = isolated_plans_dir / plan_id
    _write_plan(
        plan_dir,
        plan_id=plan_id,
        vps=[_vp("VP-A"), _vp("VP-B")],
    )
    _write_row(
        plan_id,
        progress_state=_progress_state(),
        verdicts=[
            {"vp_id": "VP-A", "status": "PASSED"},
            {"vp_id": "VP-B", "status": "FAILED"},
        ],
        round_no=1,
    )
    _write_judged(
        plan_dir,
        round_no=1,
        results=[
            {"id": "VP-A", "status": "PASSED"},
            {"id": "VP-B", "status": "PASSED"},
        ],
    )

    # The empty round overwrites the report.
    _write_blocked_report(plan_dir)

    payload = _get_progress(client, plan_id)

    assert payload["completed_vps"] == ["VP-A", "VP-B"]
    assert payload["failed_vps"] == []
    assert payload["counts"]["failed"] == 0


# ---------------------------------------------------------------------------
# T3 — no judgment yet → the status quo
# ---------------------------------------------------------------------------


def test_without_a_judgment_the_verdicts_still_answer(
    client: TestClient,
    isolated_plans_dir,  # noqa: F841  — autouse fixture; doc reference
) -> None:
    """T3：没有判定 → 保持现状（verdict 表派生）。"""
    plan_id = "20261230-no-judgment"
    plan_dir = isolated_plans_dir / plan_id
    _production_plan(plan_dir, plan_id)
    _write_row(
        plan_id,
        progress_state=_progress_state(),
        verdicts=_raw_verdicts(),
        round_no=1,
    )

    payload = _get_progress(client, plan_id)
    counts = payload["counts"]

    assert counts["total"] == 132
    assert counts["completed"] == 99
    assert counts["failed"] == 12
    assert counts["skipped"] == 0
    assert counts["pending"] == 21      # 17 UNKNOWN + 4 DEFERRED


def test_a_corrupt_sidecar_leaves_the_verdicts_in_charge(
    client: TestClient,
    isolated_plans_dir,  # noqa: F841  — autouse fixture; doc reference
) -> None:
    """T3：sidecar 坏了 → 读不出来就是「没有判定」，不是「判定为空」。"""
    plan_id = "20261230-corrupt-sidecar"
    plan_dir = isolated_plans_dir / plan_id
    _write_plan(plan_dir, plan_id=plan_id, vps=[_vp("VP-A")])
    _write_row(
        plan_id,
        progress_state=_progress_state(),
        verdicts=[{"vp_id": "VP-A", "status": "FAILED"}],
        round_no=1,
    )
    plan_dir.mkdir(parents=True, exist_ok=True)
    (plan_dir / JUDGED_RESULTS_FILENAME).write_text("{not json", encoding="utf-8")

    payload = _get_progress(client, plan_id)

    assert payload["failed_vps"] == ["VP-A"]
    assert payload["counts"]["failed"] == 1


# ---------------------------------------------------------------------------
# T4 — a new round is not pressed down by the previous round's judgment
# ---------------------------------------------------------------------------


def test_a_new_round_goes_back_to_the_verdicts(
    client: TestClient,
    isolated_plans_dir,  # noqa: F841  — autouse fixture; doc reference
) -> None:
    """T4：轮次号前进 → 上一轮的判定立刻失效。

    新一轮刚开始时，它的进度必须由它自己的裁决说话 —— 上一轮的判定
    （12 个失败）不能压住它。
    """
    plan_id = "20261230-new-round"
    plan_dir = isolated_plans_dir / plan_id
    _write_plan(
        plan_dir,
        plan_id=plan_id,
        vps=[_vp("VP-A"), _vp("VP-B")],
    )
    _write_row(
        plan_id,
        progress_state=_progress_state(),
        verdicts=[
            {"vp_id": "VP-A", "status": "PASSED"},
            {"vp_id": "VP-B", "status": "FAILED"},
        ],
        round_no=1,
    )
    _write_judged(
        plan_dir,
        round_no=1,
        results=[
            {"id": "VP-A", "status": "PASSED"},
            {"id": "VP-B", "status": "PASSED"},
        ],
    )

    # The new round starts: the round number moves on.
    import server
    from state_machine.db.connection import open as open_db
    from state_machine.repositories.verification_repository import (
        VerificationRepository,
    )

    conn = open_db(server._state_db_path(None))
    try:
        VerificationRepository(conn).init_round(
            plan_id, round_n=2, max_rounds=4,
        )
    finally:
        conn.close()

    payload = _get_progress(client, plan_id)

    assert payload["failed_vps"] == ["VP-B"]
    assert payload["completed_vps"] == ["VP-A"]
    assert payload["counts"]["failed"] == 1


def test_a_blocked_round_keeps_the_judgment_in_charge(
    client: TestClient,
    isolated_plans_dir,  # noqa: F841  — autouse fixture; doc reference
) -> None:
    """T4 的另一半：被拦下的一轮**没有**花掉轮次号。

    base-drift 拦下的那一轮什么都没测（它被 release 掉，轮次号退了回去），
    所以上一轮的判定仍然是「最近一次的最终判定」—— 它不因为后面来了一
    轮空轮而失效。
    """
    plan_id = "20261230-blocked-round"
    plan_dir = isolated_plans_dir / plan_id
    _write_plan(
        plan_dir,
        plan_id=plan_id,
        vps=[_vp("VP-A"), _vp("VP-B")],
    )
    _write_row(
        plan_id,
        progress_state=_progress_state(),
        verdicts=[
            {"vp_id": "VP-A", "status": "PASSED"},
            {"vp_id": "VP-B", "status": "FAILED"},
        ],
        round_no=1,
    )
    _write_judged(
        plan_dir,
        round_no=1,
        results=[
            {"id": "VP-A", "status": "PASSED"},
            {"id": "VP-B", "status": "PASSED"},   # 翻案
        ],
    )

    # The blocked round wrote its empty report; the round number did not
    # move (the round was released).
    _write_blocked_report(plan_dir)

    payload = _get_progress(client, plan_id)

    assert payload["completed_vps"] == ["VP-A", "VP-B"]
    assert payload["failed_vps"] == []
    assert payload["counts"]["failed"] == 0


# ---------------------------------------------------------------------------
# T5 — only a real judgment is a judgment
# ---------------------------------------------------------------------------


def _make_agent(tmp_path: Path, tool: Any):
    """An orchestrator over throwaway plan/project directories."""
    from verification_agent import Orchestrator

    plan_dir = tmp_path / "plan"
    project_dir = tmp_path / "project"
    plan_dir.mkdir(parents=True, exist_ok=True)
    project_dir.mkdir(parents=True, exist_ok=True)
    agent = Orchestrator(
        plan_dir=plan_dir,
        project_dir=project_dir,
        coding_tool=tool,
    )
    agent._current_round = 1
    agent._current_round_instance = 22
    return agent


def _envelope(count: int = 3) -> Dict[str, Any]:
    """A round envelope with ``count`` PASSED execution results."""
    results = [
        {
            "id": "VP-{:03d}".format(index),
            "status": "PASSED",
            "actual_result": "result {}".format(index),
            "evidence": "log line",
        }
        for index in range(1, count + 1)
    ]
    return {
        "verification_points": [
            {
                "id": result["id"],
                "title": "t",
                "related_prd_criteria": "c",
                "verification_method": "m",
                "priority": "P0",
                "expected_result": "e",
            }
            for result in results
        ],
        "execution_results": results,
    }


class _AnsweringTool:
    """A coding tool that answers a judgment chunk with one verdict per id."""

    def __init__(self, status: str = "PASSED") -> None:
        self.status = status

    def query_json(
        self,
        prompt: Optional[str] = None,
        system_instruction: Optional[str] = None,
        **kwargs: Any,
    ) -> Dict[str, Any]:
        # The prompt carries the results under one heading; the ids are
        # the ``### VP-xxx:`` headings inside it.  Only that section
        # counts — the plan section repeats them.
        results = (prompt or "").split("## 执行结果")[-1]
        ids: List[str] = re.findall(r"^### (VP-\d+):", results, flags=re.M)
        return {
            "verification_results": [
                {
                    "id": vp_id,
                    "status": self.status,
                    "actual_result": "判定层给出的结果 {}".format(vp_id),
                    "evidence": "log line",
                }
                for vp_id in ids
            ]
        }


def test_a_real_judgment_is_written_down(tmp_path: Path) -> None:
    """T5 的正面：真判定落盘，并记着它属于哪一轮。"""
    agent = _make_agent(tmp_path, _AnsweringTool())

    agent.generate_verification_report(_envelope(3))

    sidecar = tmp_path / "plan" / JUDGED_RESULTS_FILENAME
    assert sidecar.is_file(), "the judged results were not written down"
    document = json.loads(sidecar.read_text(encoding="utf-8"))
    assert document["round"] == 1
    assert document["instance"] == 22
    assert {entry["id"] for entry in document["results"]} == {
        "VP-001", "VP-002", "VP-003",
    }
    assert all(
        entry["status"] == "PASSED" for entry in document["results"]
    ), document


def test_the_degraded_report_is_not_a_judgment(tmp_path: Path) -> None:
    """T5：降级报告（``_generate_minimal_report``）不是判定结论。

    降级报告是**执行器自己的**结果 —— 判定层整个没答上来。把它当成
    「最终结论」写进持久记录，就是拿一份没判过的东西冒充判定。
    """
    agent = _make_agent(tmp_path, _AnsweringTool())

    agent._persist_fallback_report(_envelope(3))

    assert not (tmp_path / "plan" / JUDGED_RESULTS_FILENAME).exists()


def test_an_incomplete_judgment_merge_is_not_a_judgment(tmp_path: Path) -> None:
    """T5：判定合并不完整 → 这一轮没有最终结论。"""
    agent = _make_agent(tmp_path, _AnsweringTool())

    written = agent._persist_judged_results({
        "overall_status": "FAILED",
        "verification_results": [
            {"id": "VP-001", "status": "FAILED"},
        ],
        "judgment_merge": {
            "merge_result": "incomplete",
            "expected_count": 3,
            "actual_count": 1,
        },
    })

    assert written is False
    assert not (tmp_path / "plan" / JUDGED_RESULTS_FILENAME).exists()


def test_a_blocked_report_is_not_a_judgment(tmp_path: Path) -> None:
    """T5：BLOCKED 的报告不是判定结论。"""
    agent = _make_agent(tmp_path, _AnsweringTool())

    written = agent._persist_judged_results({
        "overall_status": "BLOCKED",
        "verification_results": [],
    })

    assert written is False
    assert not (tmp_path / "plan" / JUDGED_RESULTS_FILENAME).exists()


def test_an_empty_judgment_is_not_a_judgment(tmp_path: Path) -> None:
    """T5：空判定不是判定。"""
    agent = _make_agent(tmp_path, _AnsweringTool())

    written = agent._persist_judged_results({
        "overall_status": "PASSED",
        "verification_results": [],
    })

    assert written is False
    assert not (tmp_path / "plan" / JUDGED_RESULTS_FILENAME).exists()


# ---------------------------------------------------------------------------
# The mapping itself (T1's table)
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "status,bucket",
    [
        ("PASSED", "completed_vps"),
        ("FAILED", "failed_vps"),
        ("PARTIAL", "failed_vps"),
        ("BLOCKED", "failed_vps"),
        ("SKIPPED", "skipped_vps"),
        ("UNKNOWN", None),
        ("DEFERRED", None),
        ("INCONCLUSIVE", None),
    ],
)
def test_the_judged_status_to_bucket_mapping(status: str, bucket: Any) -> None:
    """判定状态 → 终态桶（PARTIAL 与 FAILED 同等）。"""
    from verification_judged_results import bucket_for_judged_status

    assert bucket_for_judged_status(status) == bucket


def test_an_unknown_judged_status_does_not_bucket() -> None:
    """看不懂的状态不进任何桶 —— 看不懂的结论折算成失败比不进桶更糟。"""
    from verification_judged_results import bucket_for_judged_status

    assert bucket_for_judged_status("SORT-OF-PASSED") is None
    assert bucket_for_judged_status(None) is None
    assert bucket_for_judged_status(42) is None
