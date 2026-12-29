"""The reuse judgement on the parent side — from the fact to the card.

Background (2026-12-22)
-----------------------
The worker computes the cross-round reuse judgement and says it as a
**fact**.  The parent is the authority: it applies the fact to the
plan's state, and the progress endpoint and the Feishu card read it
from there.

What this file pins:

* **the pump applies the judgement** — the fact becomes
  ``progress_state["reuse"]``;
* **the live progress view does not erase it** — the progress view and
  the judgement share one column, and a live progress write must not
  wipe the other writer's key;
* **a judgement on its own is enough** — the column is then non-empty,
  so ``/progress`` answers instead of saying "not started";
* **the endpoint serves it** — ``/progress`` carries the judgement;
* **the card shows it** — and a card with no judgement looks exactly as
  it did before.
"""

from __future__ import annotations

import sys
from pathlib import Path
from typing import Any, Dict, List

import pytest

_BACKEND_DIR = Path(__file__).resolve().parents[2]
if str(_BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(_BACKEND_DIR))

import server as server_mod  # noqa: E402,F401  (imported for its side effect)
import executor_facts  # noqa: E402
import verification_worker as worker  # noqa: E402
from notifications.cards import _verification_sections  # noqa: E402
from routes import verification as routes_verification  # noqa: E402
from state_machine.db.connection import open as open_db  # noqa: E402
from state_machine.db.schema import migrate  # noqa: E402
from state_machine.repositories.verification_repository import (  # noqa: E402
    VerificationRepository,
)

pytestmark = pytest.mark.unit

#: The plan this file judges.  Not a date-shaped id: the privacy scan
#: rejects those in new files.
PLAN_ID = "reuse-state-plan"

#: A judgement, in the shape the worker emits.
JUDGEMENT: Dict[str, Any] = {
    "round": 2,
    "prev_round": 1,
    # ``dispatched`` = 这一轮**真的会被派发**的条数；``already_concluded``
    # = 本轮**已经有结论、不派发**的条数（2026-12-26）。
    "counts": {
        "total": 3, "reused": 1, "rerun": 2,
        "dispatched": 1, "already_concluded": 1,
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
    ],
}


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _state_db(tmp_path: Path) -> Path:
    """The state database this test's plan lives in."""
    db_path = tmp_path / "state.db"
    conn = open_db(db_path)
    try:
        migrate(conn)
        repo = VerificationRepository(conn)
        repo.insert(PLAN_ID, "running", round=2, max_rounds=3)
        conn.commit()
    finally:
        conn.close()
    return db_path


def _repo(db_path: Path) -> VerificationRepository:
    """A repository on its own connection."""
    return VerificationRepository(open_db(db_path))


def _plan_dir(tmp_path: Path) -> Path:
    plan_dir = tmp_path / "plans" / PLAN_ID
    plan_dir.mkdir(parents=True, exist_ok=True)
    return plan_dir


def _emit_reuse_fact(plan_dir: Path, seq: int = 1) -> None:
    """The worker's reuse judgement, written as a fact."""
    emitter = executor_facts.FactEmitter(plan_dir, epoch=1, seq_start=seq - 1)
    emitter.emit({
        "kind": worker.FACT_REUSE_JUDGED,
        "plan_id": PLAN_ID,
        "reuse": dict(JUDGEMENT),
    })


def _open_state(monkeypatch: Any, db_path: Path) -> None:
    """Point the route's state opener at this test's database."""
    from state_machine.repositories.routing_repository import (  # noqa: PLC0415
        RoutingRepository,
    )

    def _open():
        conn = open_db(db_path)
        return conn, RoutingRepository(conn), VerificationRepository(conn)

    monkeypatch.setattr(
        routes_verification._server, "_open_verification_state", _open,
    )


# ---------------------------------------------------------------------------
# 1. The pump applies the judgement
# ---------------------------------------------------------------------------


def test_the_pump_applies_the_reuse_judgement(tmp_path: Path, monkeypatch) -> None:
    """The fact becomes the plan's state."""
    plan_dir = _plan_dir(tmp_path)
    db_path = _state_db(tmp_path)
    _open_state(monkeypatch, db_path)
    _emit_reuse_fact(plan_dir)

    applied, last_seq, _report = routes_verification.pump_verification_facts(
        PLAN_ID, plan_dir, after_seq=0,
    )

    assert applied == 1
    assert last_seq == 1

    repo = _repo(db_path)
    try:
        row = repo.current(PLAN_ID)
        assert row is not None
        reuse = (row["progress_state"] or {}).get("reuse")
        assert isinstance(reuse, dict), (
            f"the judgement must land in the plan's state — got {row!r}"
        )
        assert reuse["counts"]["reused"] == 1
        assert reuse["decisions"][0]["vp_id"] == "VP-001"
    finally:
        repo._conn.close()


def test_a_judgement_on_its_own_makes_the_state_non_empty(
    tmp_path: Path, monkeypatch,
) -> None:
    """A reuse-only judgement still leaves a non-empty column.

    The progress endpoint answers "404 verification not started" when
    the column is empty.  A round that has judged — even a round that
    has done nothing else yet — has **started**.
    """
    plan_dir = _plan_dir(tmp_path)
    db_path = _state_db(tmp_path)
    _open_state(monkeypatch, db_path)
    _emit_reuse_fact(plan_dir)

    routes_verification.pump_verification_facts(PLAN_ID, plan_dir, after_seq=0)

    repo = _repo(db_path)
    try:
        row = repo.current(PLAN_ID)
        progress = row["progress_state"]
        assert isinstance(progress, dict) and progress, (
            f"the state must not be empty — got {progress!r}"
        )
        assert set(progress) == {"reuse"}, (
            "a judgement on its own writes exactly the judgement — got "
            f"{progress!r}"
        )
    finally:
        repo._conn.close()


# ---------------------------------------------------------------------------
# 2. The live progress view does not erase the judgement
# ---------------------------------------------------------------------------


def test_the_progress_view_keeps_the_judgement(tmp_path: Path) -> None:
    """A live progress write must not wipe the other writer's key.

    The column has two writers: the progress view and the judgement.
    A writer that replaced the whole blob would erase the other one's
    key — and the operator would lose the judgement the moment the
    first verification point finished.
    """
    db_path = _state_db(tmp_path)
    repo = _repo(db_path)
    try:
        repo.update_reuse_state(PLAN_ID, dict(JUDGEMENT))
        repo.update_progress_state(
            PLAN_ID, "VP-002", ["VP-001"], [], [],
        )
        row = repo.current(PLAN_ID)
        progress = row["progress_state"]
        assert progress["reuse"]["counts"]["reused"] == 1, (
            f"the judgement must survive a progress write — got {progress!r}"
        )
        assert progress["completed_vps"] == ["VP-001"]
        assert progress["current_vp"] == "VP-002"
    finally:
        repo._conn.close()


def test_the_progress_view_writes_all_four_fields(tmp_path: Path) -> None:
    """The merge did not lose the progress view's own fields."""
    db_path = _state_db(tmp_path)
    repo = _repo(db_path)
    try:
        repo.update_progress_state(
            PLAN_ID, "VP-002", ["VP-001"], ["VP-003"], ["VP-004"],
        )
        row = repo.current(PLAN_ID)
        progress = row["progress_state"]
        assert progress["current_vp"] == "VP-002"
        assert progress["completed_vps"] == ["VP-001"]
        assert progress["failed_vps"] == ["VP-003"]
        assert progress["skipped_vps"] == ["VP-004"]
        assert progress["updated_at"]
    finally:
        repo._conn.close()


# ---------------------------------------------------------------------------
# 3. The endpoint serves it
# ---------------------------------------------------------------------------


def test_the_progress_endpoint_serves_the_judgement(
    tmp_path: Path, monkeypatch,
) -> None:
    """``/progress`` carries the judgement — and answers instead of 404."""
    plan_dir = _plan_dir(tmp_path)
    db_path = _state_db(tmp_path)
    _open_state(monkeypatch, db_path)
    monkeypatch.setattr(server_mod, "_state_db_path", lambda *a, **k: db_path)
    monkeypatch.setattr(server_mod, "_plan_dir", lambda plan_id: plan_dir)
    _emit_reuse_fact(plan_dir)
    routes_verification.pump_verification_facts(PLAN_ID, plan_dir, after_seq=0)

    payload = routes_verification._build_verification_progress(PLAN_ID)

    assert payload["reuse"] is not None, (
        f"the endpoint must carry the judgement — got {payload!r}"
    )
    assert payload["reuse"]["counts"]["reused"] == 1
    assert payload["reuse"]["decisions"][0]["reason"] == "reused_from_round"


def test_the_progress_endpoint_carries_no_judgement_as_none(
    tmp_path: Path, monkeypatch,
) -> None:
    """No judgement → the key is there and says so.

    A missing key and a ``None`` are different answers; the card reads
    the key, so it must always be there.
    """
    plan_dir = _plan_dir(tmp_path)
    db_path = _state_db(tmp_path)
    _open_state(monkeypatch, db_path)
    monkeypatch.setattr(server_mod, "_state_db_path", lambda *a, **k: db_path)
    monkeypatch.setattr(server_mod, "_plan_dir", lambda plan_id: plan_dir)

    repo = _repo(db_path)
    try:
        repo.update_progress_state(PLAN_ID, None, [], [], [])
    finally:
        repo._conn.close()

    payload = routes_verification._build_verification_progress(PLAN_ID)

    assert "reuse" in payload
    assert payload["reuse"] is None


# ---------------------------------------------------------------------------
# 4. The card shows it
# ---------------------------------------------------------------------------


def _card_text(elements: List[Dict[str, Any]]) -> str:
    """Every line of text the card would render."""
    parts: List[str] = []
    for element in elements:
        text = element.get("text")
        if isinstance(text, dict):
            parts.append(str(text.get("content") or ""))
    return "\n".join(parts)


def test_the_card_shows_the_judgement() -> None:
    """The card says how many points were reused and how many run again."""
    elements = _verification_sections(
        {
            "verification_round": 2,
            "max_rounds": 3,
            "verification_status": "running",
            "reuse": dict(JUDGEMENT),
        },
        is_terminal=False,
    )

    text = _card_text(elements)
    assert "复用判断" in text, (
        f"the card must show the judgement — got {text!r}"
    )
    assert "复用 1 条" in text
    assert "本轮派发 1 条" in text
    assert "本轮已判 1 条" in text
    assert "共 3 个 VP" in text
    # 2026-12-26: 「本轮待派发」说的是「**没复用**」，不是「要派发」——
    # 那句会把「本轮已经判过、不用再跑」的也算进去。
    assert "本轮待派发" not in text, (
        f"the card must not call the unused count a dispatch count — got "
        f"{text!r}"
    )


def test_a_judgement_without_dispatched_falls_back_to_the_old_sentence() -> None:
    """An old payload — one with no ``dispatched`` — still renders.

    The judgement landed in the ledger before ``dispatched`` existed; those
    rows are still in the database, and the card must not render a blank
    line for them.
    """
    old_judgement = {
        "round": 2,
        "prev_round": 1,
        "counts": {"total": 3, "reused": 1, "rerun": 2},
        "reused": ["VP-001"],
        "decisions": [],
    }
    elements = _verification_sections(
        {
            "verification_round": 2,
            "max_rounds": 3,
            "verification_status": "running",
            "reuse": old_judgement,
        },
        is_terminal=False,
    )

    text = _card_text(elements)
    assert "复用判断" in text, (
        f"the card must still show the judgement — got {text!r}"
    )
    assert "复用 1 条" in text
    assert "本轮待派发 2 条" in text
    assert "共 3 个 VP" in text
    assert "本轮派发" not in text


def test_the_card_shows_the_four_numbers_of_the_new_judgement() -> None:
    """新账本的那一行说**四个**数：复用 / 派发 / 已判 / 延后。

    2026-12-29：延后的那些（``DEFERRED``）既不是「派发」（这一轮真没跑）
    也不是「已判」（这一轮还没跑）—— 单列成第四个数，这一行的四个数才
    加得齐总数，读的人才分得清「哪几条这轮真跑了」。

    「已判」那一格数的是**本轮已经有结论、不再派发**的那些：全新一轮里
    那是**做成**的那些，恢复同一轮（同一实例）里那是本轮**已经判过**的
    那些 —— 绿的红的一样。2026-12-29 之前这一格叫「本轮已做成」，数的是
    **做成**的（#386 的口径）；恢复同一轮不再重跑本轮判过的红结论，于是
    词跟着数走。
    """
    judgement = {
        "round": 2,
        "prev_round": 1,
        "counts": {
            "total": 129, "reused": 0, "rerun": 129,
            "dispatched": 5, "already_concluded": 120, "deferred": 4,
        },
        "reused": [],
        "decisions": [],
    }
    elements = _verification_sections(
        {
            "verification_round": 2,
            "max_rounds": 3,
            "verification_status": "running",
            "reuse": judgement,
        },
        is_terminal=False,
    )

    text = _card_text(elements)
    assert "复用 0 条" in text
    assert "本轮派发 5 条" in text
    assert "本轮已判 120 条" in text
    assert "本轮延后 4 条" in text
    assert "共 129 个 VP" in text
    # 旧的措辞不再出现 —— 它数的是「做成」的那些，与现在的口径不是一回事。
    assert "本轮已做成" not in text, (
        f"the old wording counts the finished, not the judged — got {text!r}"
    )


def test_a_card_without_a_judgement_is_unchanged() -> None:
    """No judgement → the card looks exactly as it did before."""
    progress = {
        "verification_round": 2,
        "max_rounds": 3,
        "verification_status": "running",
    }
    with_judgement = dict(progress)
    with_judgement["reuse"] = None

    assert _verification_sections(progress, is_terminal=False) == (
        _verification_sections(with_judgement, is_terminal=False)
    )
    assert "复用判断" not in _card_text(
        _verification_sections(progress, is_terminal=False)
    )


def test_a_judgement_without_counts_renders_nothing() -> None:
    """A judgement that carries no counts says nothing.

    Half a judgement is not an answer; the card must not render a line
    of zeroes.
    """
    elements = _verification_sections(
        {
            "verification_round": 2,
            "max_rounds": 3,
            "verification_status": "running",
            "reuse": {"round": 2, "decisions": []},
        },
        is_terminal=False,
    )

    assert "复用判断" not in _card_text(elements)
