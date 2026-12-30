"""裁决的**判定时间**（``recorded_at``）—— 失败 VP 显示「轮次 + 什么时候判的」。

背景
----
2026-12-26 操作者看着 mcode 计划（``20261023-PDT-MiniMax-Code-CLI``）的验证卡片
问：「这个 Mcode 适配总是列了 5 个失败 VP 在这里，但是现在正在跑的 VP 有 27 号、
56 号、76 号，所以我想问这个失败的 VP 展示出来的到底是陈旧的信息还是现在实打实
的信息」——「最好是咱们显示失败 VP 的时候，能够把轮次显示清楚，这样我们就可以知道
当前这个失败的 VP 是上一轮的旧结论，还是本轮的新结论」。

轮次号**答不了**这个问题：那一轮被 18:30 的 :8000 重启打断后续跑，失败结论与
正在跑的那一批**轮次号是同一个**（都是 round 1）。所以光加轮次号区分不出来 ——
还得带**判定时间**：它早于打断时刻，就说明这条结论是打断之前留下来的。

本文件钉住四件事（任务书 TDD 规格 a–d）：

  a. ``record_verdict`` 之后裁决带 ``recorded_at`` —— 非空、可被
     ``datetime.fromisoformat`` 解析、带 UTC 时区；
  b. ``append_verdict`` 的 **DB payload** 带 ``recorded_at`` —— 不是只写在内存
     字典里（重启后从 DB 水合回来的结论也要带着它）；
  c. ``/progress`` 响应里 failed 的 ``vps`` 条目带 ``verdict_round`` 与
     ``verdict_recorded_at``；
  d. ``_failed_vp_rows`` 与卡片的那一行带上轮次与时间。

外加两条**活路径**的钉住（不钉住就会「绿着但什么也没发生」）：

  * **生产路径** ``_record_result``（``BaseExecutor.run`` 走的那条）也必须盖戳 ——
    只盖 ``record_verdict`` 的话，真跑出来的每一条结论都**没有**判定时间，卡片上
    永远显示不出「16:48 判」；
  * **复用**的结论沿用**来源结论**的判定时间，不重盖 —— 复用就是「这一轮没跑，
    拿上一段的结论来」，重盖成现在就读不出它是旧结论了。

旧数据（没有 ``recorded_at`` 的结论）必须**优雅降级**：字段缺省，不报错。
"""

from __future__ import annotations

import json
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional

import pytest

# ``backend/`` 在 ``sys.path`` 上，``server`` / ``routes.verification`` /
# ``verification_executor`` 才 import 得到（与同目录其它用例同一套路）。
_BACKEND_DIR = Path(__file__).resolve().parent.parent.parent
if str(_BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(_BACKEND_DIR))

from fastapi.testclient import TestClient  # noqa: E402

from notifications import cards  # noqa: E402
from server import app  # noqa: E402
from verification_executor import (  # noqa: E402
    VERDICT_RECORDED_AT_FIELD,
    VerificationExecutor,
)


# ---------------------------------------------------------------------------
# Fixtures / helpers
# ---------------------------------------------------------------------------


@pytest.fixture
def client() -> TestClient:
    """A FastAPI TestClient bound to the real ``server.app``."""
    return TestClient(app)


def _verdict(status: str = "FAILED") -> Dict[str, Any]:
    """一条最小合法的裁决（schema: status / reasons / evidence）。"""
    return {"status": status, "reasons": ["断言失败"], "evidence": {}}


def _plan(vps: Optional[List[Dict[str, Any]]] = None) -> Dict[str, Any]:
    """一份最小的验证计划（``vps`` 是执行器读的形状）。"""
    return {
        "vps": vps
        if vps is not None
        else [{"id": "VP-003", "test_command": "pytest tests/test_x.py"}]
    }


def _make_executor(
    tmp_path: Path,
    *,
    plan: Optional[Dict[str, Any]] = None,
    plan_id: str = "verdict-recorded-at",
    verif_repo: Any = None,
) -> VerificationExecutor:
    """构造一个 ``VerificationExecutor``。"""
    plan_dir = tmp_path / "plan"
    plan_dir.mkdir(parents=True, exist_ok=True)
    return VerificationExecutor(
        verification_plan=plan if plan is not None else _plan(),
        plan_id=plan_id,
        plan_dir=plan_dir,
        sub_agent_runner=lambda vp: _verdict("PASSED"),
        verif_repo=verif_repo,
    )


def _open_repo(plan_id: str, *, db_path: Optional[Path] = None):
    """在隔离的状态库里开一行 ``plan_verification``，交出它的仓储与连接。

    仓储借用这条连接 —— 关连接就是关仓储，所以两个一起交出去。
    """
    import server
    from state_machine.db.connection import open as open_db
    from state_machine.db.schema import migrate
    from state_machine.repositories.verification_repository import (
        VerificationRepository,
    )

    path = db_path or server._state_db_path(None)
    path.parent.mkdir(parents=True, exist_ok=True)
    conn = open_db(path)
    try:
        migrate(conn)
        repo = VerificationRepository(conn)
        repo.insert(
            plan_id,
            verification_status="running",
            progress_state={},
            verdicts=[],
        )
    except Exception:
        conn.close()
        raise
    return repo, conn


def _stored_verdicts(plan_id: str) -> List[Dict[str, Any]]:
    """把裁决表从 DB 里读回来（证明它真的落库了，不只是内存里的字典）。

    2026-12-30：裁决住在 ``plan_verdict_ledger``（一行一条裁决），
    ``plan_verification.verdicts`` 那一列从 v8 起是空的 —— 读账本。
    """
    import server
    from state_machine.db.connection import open as open_db
    from state_machine.repositories.verification_repository import (
        VerificationRepository,
    )

    conn = open_db(server._state_db_path(None))
    try:
        repo = VerificationRepository(conn)
        row = conn.execute(
            "SELECT 1 FROM plan_verification WHERE plan_id = ?",
            (plan_id,),
        ).fetchone()
        assert row is not None, "the plan_verification row must exist"
        return list(repo.verdicts(plan_id))
    finally:
        conn.close()


def _write_plan(plan_dir: Path, *, plan_id: str, vps: List[Dict[str, Any]]) -> None:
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
) -> None:
    """Write the ``plan_verification`` row: progress_state + verdicts."""
    repo, conn = _open_repo(plan_id)
    try:
        repo.update_progress_state(
            plan_id,
            None,
            list(progress_state.get("completed_vps") or []),
            list(progress_state.get("failed_vps") or []),
            list(progress_state.get("skipped_vps") or []),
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
    return {
        "current_vp": None,
        "completed_vps": list(completed or []),
        "failed_vps": list(failed or []),
        "skipped_vps": list(skipped or []),
        "updated_at": "2026-12-26T10:00:00.000000+00:00",
    }


def _vp(vp_id: str, title: str = "some criterion") -> Dict[str, Any]:
    return {
        "id": vp_id,
        "title": title,
        "verification_method": "automated_test",
        "layer": 1,
    }


# ---------------------------------------------------------------------------
# a. ``record_verdict`` 之后裁决带 ``recorded_at``
# ---------------------------------------------------------------------------


def test_record_verdict_stamps_a_parsable_utc_timestamp(tmp_path: Path) -> None:
    """裁决带上 ``recorded_at``：非空、可解析、带 UTC 时区。"""
    ex = _make_executor(tmp_path)

    ex.record_verdict("VP-003", _verdict("FAILED"))

    stamped = ex._verdicts["VP-003"].get(VERDICT_RECORDED_AT_FIELD)
    assert stamped, "the verdict must carry a judgement time"
    parsed = datetime.fromisoformat(str(stamped))
    assert parsed.tzinfo is not None, "a naive stamp would be ambiguous"
    assert parsed.utcoffset() == timedelta(0), "the stamp is UTC"


def test_re_recording_refreshes_the_timestamp(tmp_path: Path, frozen_clock) -> None:
    """重记一条结论 = 一条**新**结论 —— 时间必须跟着刷新。

    沿用上一次的时间会让「刚被改正的结论」显示成旧结论。
    """
    ex = _make_executor(tmp_path)

    ex.record_verdict("VP-003", _verdict("FAILED"))
    first = ex._verdicts["VP-003"][VERDICT_RECORDED_AT_FIELD]

    frozen_clock.advance(2 * 60 * 60)
    ex.record_verdict("VP-003", _verdict("PASSED"))
    second = ex._verdicts["VP-003"][VERDICT_RECORDED_AT_FIELD]

    assert second != first, "a re-recorded verdict is a new verdict"
    assert datetime.fromisoformat(second) > datetime.fromisoformat(first)


def test_record_result_stamps_the_timestamp_on_the_production_path(
    tmp_path: Path,
) -> None:
    """**生产路径**（``BaseExecutor.run`` → ``_record_result``）也必须盖戳。

    只盖 ``record_verdict`` 的话，真跑出来的每一条结论都**没有**判定时间 ——
    卡片上那 5 个失败 VP 就永远显示不出「16:48 判」。
    """
    ex = _make_executor(tmp_path)

    ex._record_result("VP-003", _verdict("FAILED"))

    stamped = ex._verdicts["VP-003"].get(VERDICT_RECORDED_AT_FIELD)
    assert stamped, "the production path must stamp a judgement time"
    assert datetime.fromisoformat(str(stamped)).utcoffset() == timedelta(0)


# ---------------------------------------------------------------------------
# b. ``append_verdict`` 的 DB payload 带 ``recorded_at``
# ---------------------------------------------------------------------------


def test_append_verdict_payload_carries_the_timestamp(tmp_path: Path) -> None:
    """落库的 payload 带 ``recorded_at`` —— 不是只写在内存字典里。"""
    plan_id = "verdict-recorded-at-db"
    repo, conn = _open_repo(plan_id)
    try:
        ex = _make_executor(tmp_path, plan_id=plan_id, verif_repo=repo)

        ex.record_verdict("VP-003", _verdict("FAILED"))
    finally:
        conn.close()

    stored = _stored_verdicts(plan_id)
    assert len(stored) == 1, "one verdict was recorded"
    payload = stored[0]
    assert payload.get(VERDICT_RECORDED_AT_FIELD), (
        "the persisted payload must carry the judgement time"
    )
    assert datetime.fromisoformat(
        str(payload[VERDICT_RECORDED_AT_FIELD])
    ).utcoffset() == timedelta(0)


def test_production_path_payload_carries_the_timestamp(tmp_path: Path) -> None:
    """生产路径写进 DB 的那一条也带判定时间。"""
    plan_id = "verdict-recorded-at-db-prod"
    repo, conn = _open_repo(plan_id)
    try:
        ex = _make_executor(tmp_path, plan_id=plan_id, verif_repo=repo)

        ex._record_result("VP-003", _verdict("FAILED"))
    finally:
        conn.close()

    stored = _stored_verdicts(plan_id)
    assert len(stored) == 1, "one verdict was recorded"
    assert stored[0].get(VERDICT_RECORDED_AT_FIELD), (
        "the production path must persist the judgement time too"
    )


def test_a_reused_verdict_keeps_the_source_timestamp(tmp_path: Path) -> None:
    """复用的结论**沿用来源结论**的判定时间，不重盖。

    复用的语义是「这一轮没跑，拿上一段的结论来」—— 重盖成现在，读侧就看不出
    它是旧结论了，那这个字段反而害人不浅。
    """
    plan_id = "verdict-recorded-at-reuse"
    repo, conn = _open_repo(plan_id)
    try:
        ex = _make_executor(tmp_path, plan_id=plan_id, verif_repo=repo)
        ex.record_verdict("VP-003", _verdict("FAILED"))
        source_stamp = ex._verdicts["VP-003"][VERDICT_RECORDED_AT_FIELD]

        ex._persist_reused_verdict("VP-003", ex._verdicts["VP-003"])
    finally:
        conn.close()

    stored = _stored_verdicts(plan_id)
    reused = [v for v in stored if v.get("reused_from_round") is not None]
    assert reused, "the reused verdict must be in the ledger"
    assert reused[-1][VERDICT_RECORDED_AT_FIELD] == source_stamp


# ---------------------------------------------------------------------------
# c. ``/progress`` 的 failed ``vps`` 条目带轮次与判定时间
# ---------------------------------------------------------------------------


def test_progress_failed_vp_carries_round_and_recorded_at(
    client: TestClient,
    isolated_plans_dir,  # noqa: F841  — autouse fixture; doc reference
) -> None:
    """失败的那条 ``vps`` 带 ``verdict_round`` 与 ``verdict_recorded_at``。"""
    plan_id = "20261226-verdict-time"
    plan_dir = isolated_plans_dir / plan_id
    _write_plan(plan_dir, plan_id=plan_id, vps=[_vp("VP-A")])
    _write_row(
        plan_id,
        progress_state=_progress_state(failed=["VP-A"]),
        verdicts=[{
            "vp_id": "VP-A",
            "status": "FAILED",
            "round": 1,
            "recorded_at": "2026-12-26T08:48:03.123456+00:00",
        }],
    )

    response = client.get(f"/api/verification/{plan_id}/progress")
    assert response.status_code == 200, response.text
    payload = response.json()

    entry = next(v for v in payload["vps"] if v["id"] == "VP-A")
    assert entry["status"] == "failed"
    assert entry["verdict_round"] == 1
    assert entry["verdict_recorded_at"] == "2026-12-26T08:48:03.123456+00:00"


def test_progress_legacy_verdict_omits_the_recorded_at(
    client: TestClient,
    isolated_plans_dir,  # noqa: F841  — autouse fixture; doc reference
) -> None:
    """旧结论没有判定时间 → **缺省**（不是 ``None``），轮次照旧带出来。"""
    plan_id = "20261226-verdict-time-legacy"
    plan_dir = isolated_plans_dir / plan_id
    _write_plan(plan_dir, plan_id=plan_id, vps=[_vp("VP-A")])
    _write_row(
        plan_id,
        progress_state=_progress_state(failed=["VP-A"]),
        verdicts=[{"vp_id": "VP-A", "status": "FAILED", "round": 1}],
    )

    response = client.get(f"/api/verification/{plan_id}/progress")
    assert response.status_code == 200, response.text
    payload = response.json()

    entry = next(v for v in payload["vps"] if v["id"] == "VP-A")
    assert entry["verdict_round"] == 1
    assert "verdict_recorded_at" not in entry, (
        "a legacy verdict has no judgement time — the key must be absent, "
        "not None: an absent key means 'unknown', a None means 'no time'"
    )


def test_progress_vp_without_a_verdict_carries_neither(
    client: TestClient,
    isolated_plans_dir,  # noqa: F841  — autouse fixture; doc reference
) -> None:
    """还没判的验证点两个字段都没有。"""
    plan_id = "20261226-verdict-time-pending"
    plan_dir = isolated_plans_dir / plan_id
    _write_plan(plan_dir, plan_id=plan_id, vps=[_vp("VP-A")])
    _write_row(
        plan_id,
        progress_state=_progress_state(),
        verdicts=[],
    )

    response = client.get(f"/api/verification/{plan_id}/progress")
    assert response.status_code == 200, response.text
    payload = response.json()

    entry = next(v for v in payload["vps"] if v["id"] == "VP-A")
    assert "verdict_round" not in entry
    assert "verdict_recorded_at" not in entry


# ---------------------------------------------------------------------------
# d. ``_failed_vp_rows`` 与卡片的那一行
# ---------------------------------------------------------------------------


def test_failed_vp_rows_carry_the_round_and_the_time() -> None:
    """失败 VP 的行带上轮次与判定时间（从那一轮的 ``vps`` 索引里取）。"""
    verification = {
        "failed_vps": ["VP-2"],
        "vps": [{
            "id": "VP-2",
            "title": "端口",
            "verdict_round": 1,
            "verdict_recorded_at": "2026-12-26T08:48:03.123456+00:00",
        }],
    }

    rows = cards._failed_vp_rows(verification)

    assert len(rows) == 1
    assert rows[0]["id"] == "VP-2"
    assert rows[0]["title"] == "端口"
    assert rows[0]["round"] == 1
    assert rows[0]["recorded_at"] == "2026-12-26T08:48:03.123456+00:00"


def test_failed_vp_rows_for_a_dict_entry_consult_the_round_index() -> None:
    """``failed_vps`` 里的 dict 条目也从 ``vps`` 索引里取轮次与时间。"""
    verification = {
        "failed_vps": [{"id": "VP-3", "title": "端口"}],
        "vps": [{
            "id": "VP-3",
            "title": "端口",
            "verdict_round": 2,
            "verdict_recorded_at": "2026-12-26T08:48:03.123456+00:00",
        }],
    }

    rows = cards._failed_vp_rows(verification)

    assert rows[0]["round"] == 2
    assert rows[0]["recorded_at"] == "2026-12-26T08:48:03.123456+00:00"


def test_failed_vp_rows_omit_what_they_do_not_know() -> None:
    """旧结论没有判定时间 → 行里**没有**这个键（不是 ``None``）。"""
    rows = cards._failed_vp_rows({
        "failed_vps": ["VP-2"],
        "vps": [{"id": "VP-2", "title": "端口"}],
    })

    assert rows == [{"id": "VP-2", "title": "端口"}]


def test_failed_vp_line_shows_the_round_and_the_local_clock() -> None:
    """卡片的那一行说得出「哪一轮、什么时候判的」。"""
    stamp = "2026-12-26T08:48:03.123456+00:00"
    expected_clock = datetime.fromisoformat(stamp).astimezone().strftime("%H:%M")
    progress = {
        "failed_vps": ["VP-2"],
        "vps": [{
            "id": "VP-2",
            "title": "端口",
            "verdict_round": 1,
            "verdict_recorded_at": stamp,
        }],
    }

    text = "\n".join(
        cards._section_text_lines(cards._verification_sections(progress, True))
    )

    assert "🔴 **`VP-2`** · 端口" in text
    assert "round 1" in text
    assert f"{expected_clock} 判" in text


def test_failed_vp_line_says_nothing_extra_for_a_legacy_row() -> None:
    """旧结论（没有时间）→ 那一行**一个字不变**。"""
    progress = {
        "failed_vps": ["VP-2"],
        "vps": [{"id": "VP-2", "title": "端口"}],
    }

    text = "\n".join(
        cards._section_text_lines(cards._verification_sections(progress, True))
    )

    assert "🔴 **`VP-2`** · 端口" in text
    assert "round" not in text
    assert "判" not in text


# ---------------------------------------------------------------------------
# ``/status`` 的 ``vp_results`` 带判定时间
# ---------------------------------------------------------------------------


def test_status_vp_results_carry_the_recorded_at(
    client: TestClient,
    isolated_plans_dir,  # noqa: F841  — autouse fixture; doc reference
) -> None:
    """``/status`` 的 ``vp_results`` 每条带 ``recorded_at``（与 ``round`` 同源）。"""
    from state_machine.db.connection import open as open_db
    from state_machine.db.schema import migrate
    from state_machine.repositories.routing_repository import (
        RoutingRepository,
    )
    from verification_persistence import append_verification_result

    plan_id = "20261226-vp-results-time"
    plan_dir = isolated_plans_dir / plan_id
    plan_dir.mkdir(parents=True, exist_ok=True)
    # The /status endpoint answers "Plan not found" without a routing row.
    import server
    conn = open_db(server._state_db_path(None))
    try:
        migrate(conn)
        RoutingRepository(conn).insert(plan_id, "verification_running")
    finally:
        conn.close()
    append_verification_result(
        plan_id=plan_id,
        vp_id="VP-A",
        tree_fingerprint="fp-1",
        round_no=1,
        verdict="failed",
        source="verification_loop",
    )

    response = client.get(f"/api/verification/{plan_id}/status")
    assert response.status_code == 200, response.text
    payload = response.json()

    entry = next(v for v in payload["vp_results"] if v["vp_id"] == "VP-A")
    assert entry["recorded_at"], "the per-point result must say when it landed"
    assert datetime.fromisoformat(entry["recorded_at"]).utcoffset() is not None
