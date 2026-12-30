"""The verdict ledger on the HTTP surface — the same answer, twice.

2026-12-30: the verdict history moved from one JSON column per plan
(``plan_verification.verdicts``) into ``plan_verdict_ledger``, one row
per verdict.  The **contract** of the endpoints did not move: the card
still has to be told which VPs passed, which failed, and why.

These tests pin that contract across the move by building the SAME
verdicts twice — once in the legacy column, once in the ledger — and
asking the same endpoint both times:

  * ``GET /api/verification/{id}/progress`` must answer **identically**
    (the buckets, the counts, the per-VP status and the failure
    reason);
  * ``GET /api/plan/{id}/status`` must answer identically too;
  * a reset must empty the ledger, not just the column.

The two databases are built with the **current** schema version on
purpose: a legacy column that is still populated on a current database
is exactly the case the fallback exists for, and a database that was
still on v7 would be backfilled by ``migrate()`` before the endpoint
ever read it (which would test the backfill, not the fallback).
"""

from __future__ import annotations

import json
import sys
from pathlib import Path
from typing import Any, Dict, List

import pytest

# ``backend/`` 在 ``sys.path`` 上，``server`` / ``routes.verification``
# 才 import 得到（与同目录其它用例同一套路）。
_BACKEND_DIR = Path(__file__).resolve().parents[2]
if str(_BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(_BACKEND_DIR))

from fastapi.testclient import TestClient  # noqa: E402

import server  # noqa: E402
from state_machine.db.connection import open as open_db  # noqa: E402
from state_machine.db.schema import migrate  # noqa: E402
from state_machine.repositories.verification_repository import (  # noqa: E402
    VerificationRepository,
)


_PLAN_ID = "20261230-verdict-ledger"

#: 同一批裁决。``VP-003`` 失败两次（跨轮），``VP-001`` 通过，
#: ``VP-002`` 被跳过 —— 桶、计数与失败原因都由它们派生。
_VERDICTS: List[Dict[str, Any]] = [
    {
        "vp_id": "VP-001", "status": "PASSED", "round": 1,
        "reasons": ["ok"], "evidence": {"pytest": "1 passed"},
    },
    {
        "vp_id": "VP-002", "status": "SKIPPED", "round": 1,
        "reasons": ["not applicable"], "evidence": {},
    },
    {
        "vp_id": "VP-003", "status": "FAILED", "round": 1,
        "reasons": ["判据不成立"], "evidence": {"pytest": "1 failed"},
        "actual_result": "expected 1 passed but got 0",
    },
    {
        "vp_id": "VP-003", "status": "FAILED", "round": 2,
        "reasons": ["还是不行"], "evidence": {"pytest": "1 failed"},
        "actual_result": "expected 1 passed but got 0",
    },
]

_VPS = [
    {"id": "VP-001", "title": "判据一"},
    {"id": "VP-002", "title": "判据二"},
    {"id": "VP-003", "title": "判据三"},
]


@pytest.fixture
def client() -> TestClient:
    return TestClient(server.app)


def _write_plan(plans_root: Path) -> Path:
    """The plan's ``verification_plan.json`` — the VP universe."""
    plan_dir = plans_root / _PLAN_ID
    plan_dir.mkdir(parents=True, exist_ok=True)
    (plan_dir / "verification_plan.json").write_text(
        json.dumps(
            {"plan_id": _PLAN_ID, "verification_points": _VPS},
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )
    return plan_dir


def _progress_state() -> Dict[str, Any]:
    return {
        "current_vp": None,
        "completed_vps": ["VP-001"],
        "failed_vps": [],
        "skipped_vps": ["VP-002"],
        "updated_at": "2026-12-30T00:00:00.000000Z",
    }


def _legacy_db(path: Path) -> Path:
    """A database whose verdicts are still in the legacy **column**.

    The column is written directly (that is what a row written before
    the migration looks like), and the recorded version is already the
    current one — so ``migrate()`` does not backfill it away and the
    endpoint has to answer from the column itself.
    """
    conn = open_db(path)
    migrate(conn)
    repo = VerificationRepository(conn)
    repo.insert(
        _PLAN_ID,
        verification_status="running",
        round=2,
        max_rounds=3,
        progress_state=_progress_state(),
        verdicts=list(_VERDICTS),
    )
    conn.close()
    return path


def _ledger_db(path: Path) -> Path:
    """A database whose verdicts are in the **ledger**."""
    conn = open_db(path)
    migrate(conn)
    repo = VerificationRepository(conn)
    repo.insert(
        _PLAN_ID,
        verification_status="running",
        round=2,
        max_rounds=3,
        progress_state=_progress_state(),
        verdicts=[],
    )
    for verdict in _VERDICTS:
        repo.append_verdict(_PLAN_ID, dict(verdict))
    conn.close()
    return path


def _world(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, *, ledger: bool,
) -> Path:
    """Point the server at one of the two worlds and return its database.

    Two knobs have to move together, and the suite's own hermetic
    fixture is the reason: ``server._state_db_path`` is patched per
    test (the routes read the database through it), while every other
    module resolves the path from ``PDT_STATE_DB_PATH``.  Patching only
    one of them would give the test two databases at once.
    """
    _write_plan(tmp_path / "plans")

    db_path = tmp_path / ("ledger.db" if ledger else "legacy.db")
    if ledger:
        _ledger_db(db_path)
    else:
        _legacy_db(db_path)
    monkeypatch.setattr(
        server, "_state_db_path", lambda request=None: db_path,
    )
    monkeypatch.setenv("PDT_STATE_DB_PATH", str(db_path))
    return db_path


def _progress(client: TestClient) -> Dict[str, Any]:
    response = client.get(f"/api/verification/{_PLAN_ID}/progress")
    assert response.status_code == 200, response.text
    return response.json()


#: The fields the card reads.  Everything else in the payload is about
#: the plan's surroundings (the report, the repair tasks, the pending
#: decisions) and is the same in both worlds by construction.
_CARD_FIELDS = (
    "counts",
    "completed_vps",
    "failed_vps",
    "skipped_vps",
    "pending_vps",
    "vps",
    "verification_status",
    "verification_round",
)


def _card_view(payload: Dict[str, Any]) -> Dict[str, Any]:
    return {key: payload.get(key) for key in _CARD_FIELDS}


def test_progress_answers_identically_for_the_column_and_the_ledger(
    client: TestClient, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """同一批裁决，放在旧列里与放在账本里，端点给出同一个答案。

    The control reading is not a formality: the legacy payload is read
    first and it must NOT be empty (a plan whose verdicts vanished would
    answer "nothing judged yet" on both worlds and the comparison would
    prove nothing).
    """
    _world(tmp_path, monkeypatch, ledger=False)
    legacy_payload = _progress(client)

    _world(tmp_path, monkeypatch, ledger=True)
    ledger_payload = _progress(client)

    # 非空对照：旧列那一侧真的读出了裁决。
    assert legacy_payload["counts"]["failed"] == 1, legacy_payload["counts"]
    assert legacy_payload["counts"]["completed"] == 1, legacy_payload["counts"]
    assert legacy_payload["counts"]["skipped"] == 1, legacy_payload["counts"]

    assert _card_view(ledger_payload) == _card_view(legacy_payload)

    # The failure reason travels with the verdict (2026-10-23: the
    # verdict table is the primary source, the report only a fallback).
    failed = [
        entry for entry in ledger_payload["vps"]
        if entry.get("id") == "VP-003"
    ]
    assert failed, ledger_payload["vps"]
    assert failed[0]["actual_result"] == "expected 1 passed but got 0"
    # The evidence is a dict on the wire, so the tail is its JSON text
    # (``_stringify_evidence``) — the same shape the card has always
    # rendered.
    assert failed[0]["evidence_tail"] == '{"pytest": "1 failed"}'


def test_plan_status_answers_identically_for_the_column_and_the_ledger(
    client: TestClient, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """``/api/plan/{id}/status`` 不受这次拆分影响 —— 两边同一个答案。"""
    _world(tmp_path, monkeypatch, ledger=False)
    legacy = client.get(f"/api/plan/{_PLAN_ID}/status")

    _world(tmp_path, monkeypatch, ledger=True)
    ledger = client.get(f"/api/plan/{_PLAN_ID}/status")

    assert ledger.status_code == legacy.status_code, (
        ledger.text, legacy.text,
    )
    assert _without_volatile(ledger.json()) == _without_volatile(legacy.json())


#: The keys that hold a wall-clock reading.  Two calls a moment apart
#: differ on them — and on nothing else.
_VOLATILE_KEYS = ("last_updated", "generated_at")


def _without_volatile(payload: Any) -> Any:
    """The payload without its wall-clock readings."""
    if isinstance(payload, dict):
        return {
            key: _without_volatile(value)
            for key, value in payload.items()
            if key not in _VOLATILE_KEYS
        }
    if isinstance(payload, list):
        return [_without_volatile(item) for item in payload]
    return payload


def test_a_reset_empties_the_ledger(
    tmp_path: Path,
) -> None:
    """重置之后账本里一条裁决都不剩。

    账本与那一列是同一份事实的两个家 —— 清掉一个就得清掉另一个，
    否则重置之后的桶又会从旧裁决里派生出来。
    """
    from routes.verification import _clear_runtime_state_keeping_release_ledger

    db_path = _ledger_db(tmp_path / "state.db")
    conn = open_db(db_path)
    try:
        before = conn.execute(
            "SELECT count(*) FROM plan_verdict_ledger WHERE plan_id = ?",
            (_PLAN_ID,),
        ).fetchone()[0]
        assert before == len(_VERDICTS), before

        _clear_runtime_state_keeping_release_ledger(
            conn, _PLAN_ID, "2026-12-30T00:00:00",
        )

        after = conn.execute(
            "SELECT count(*) FROM plan_verdict_ledger WHERE plan_id = ?",
            (_PLAN_ID,),
        ).fetchone()[0]
        assert after == 0, after
        legacy = conn.execute(
            "SELECT verdicts FROM plan_verification WHERE plan_id = ?",
            (_PLAN_ID,),
        ).fetchone()[0]
        assert legacy is None, legacy
    finally:
        conn.close()


def test_the_openapi_snapshot_is_unchanged() -> None:
    """契约没有变 —— 对外的 OpenAPI 形状还是原来那份。

    快照与它的指纹由 ``backend/tests/api/test_openapi_unchanged.py``
    拥有；这里再跑一次那道比对，是为了把「这次拆分没有动 HTTP 契约」
    这句话钉在**账本**这一侧：账本换了存储，响应不许跟着变。
    """
    from tests.api import test_openapi_unchanged as snapshot

    snapshot.test_openapi_matches_snapshot()
