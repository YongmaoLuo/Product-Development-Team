"""``GET /api/scheduler/state`` — a failure review that has gone stale.

What is pinned here
-------------------
A failure review is a question about a plan that **failed**.  The plan
may leave that state: it is restarted, it is verified again, it
finishes, it enters the finishing stage.  The question is then about a
state the plan is no longer in, and it must not keep a row on the
operator's panel.

Three things are pinned, and each of them is a way the panel can lie:

1. **A stale review is not in 「等待中」** (``test_a_finished_plan_is_not_waiting``).
   The plan's phase left the failure phases, so the row is gone.
2. **A stale review is not in 「待你审核」 either** (the same test, and
   ``test_the_two_panels_agree_on_the_failure_reviews``).  The two
   panels are two views of **one** question, so they are filtered by
   **one** rule — the same
   :func:`failure_review.failure_review_stale_plans` call.  Two panels
   that judged staleness separately would drift, and the operator would
   see the same review on one and not on the other.
3. **A stale review is retired, not merely hidden**
   (``test_a_stale_review_is_settled_as_unroutable``).  Hiding the row
   would leave the question ``pending`` in the store: still open, still
   answerable, still holding the plan's schedule behind it.
   ``unroutable`` says what it says — the asker no longer waits, the
   question was not answered, and it can no longer be answered
   (``paused`` would: a paused question is still an open one).

Two decisions are pinned deliberately:

* **A plan whose phase cannot be read keeps its review**
  (``test_an_unreadable_phase_keeps_the_review``).  Unknown means the
  routing row is not there or the database cannot be opened, and the
  doubt resolves towards keeping the question: a review nobody needed
  is one row on a panel, while a review thrown away because the
  database was busy is a failure nobody was told about.  This is the
  same rule :func:`failure_review.is_terminal_failure` applies on the
  other side of the same question.
* **Retiring is idempotent** (``test_retiring_a_stale_review_twice_is_one_event``).
  The panel polls this endpoint every few seconds, so the same stale
  review is seen again and again; the second pass must not write a
  second audit event.

Hermeticity
-----------
Both the plans root and the state database are redirected into the
test's own ``tmp_path``.  The real ``.pdt/state.db`` is never opened,
and the real ``plans/`` tree is never written to.
"""

from __future__ import annotations

import json
import sys
from pathlib import Path
from typing import Any, Dict, List, Optional

import pytest
from fastapi.testclient import TestClient

_BACKEND_DIR = Path(__file__).resolve().parents[3]
if str(_BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(_BACKEND_DIR))

import server  # noqa: E402
from config_paths import resolve_state_db_path  # noqa: E402
from failure_review import (  # noqa: E402
    FAILURE_REVIEW_FILENAME,
    FAILURE_REVIEW_SOURCE,
    FAILURE_TERMINAL_PHASES,
    announce_failure,
)
from hitl.store import HitlStore  # noqa: E402
from postprocess.progress import PROGRESS_FILENAME  # noqa: E402

client = TestClient(server.app)

#: The endpoint under test.
STATE_PATH = "/api/scheduler/state"

#: The kind of wait a failure review is.
FAILURE_REVIEW = "failure_review"

#: The plan whose failure is announced.
PLAN_ID = "20261210-UI-visibility-contra-2"


# ---------------------------------------------------------------------------
# The fixtures
# ---------------------------------------------------------------------------


@pytest.fixture()
def plans_root(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """A plans root and a state database that belong to this test.

    Both are redirected through the two resolvers the production code
    reads, so nothing here can reach the operator's own tree or
    database.
    """
    plans = tmp_path / "plans"
    plans.mkdir()
    monkeypatch.setenv("PDT_PLANS_DIR", str(plans))
    monkeypatch.setenv("PDT_STATE_DB_PATH", str(tmp_path / "state.db"))
    return plans


def _set_phase(plan_id: str, phase: str) -> None:
    """Move the plan to ``phase`` — the way the workflow moves it.

    The routing row is the one authority for a plan's phase, so the
    phase is written there and nowhere else.
    """
    from state_machine.db.connection import open as open_db
    from state_machine.db.schema import migrate
    from state_machine.repositories.routing_repository import RoutingRepository

    conn = open_db(resolve_state_db_path())
    try:
        migrate(conn)
        RoutingRepository(conn).write_plan_state(
            plan_id,
            phase=phase,
            completed_phases=[],
            review_rounds={},
            flags={},
            last_updated=None,
        )
    finally:
        conn.close()


def _legacy_review_row(plan_id: str, plan_dir: Path, *, round: int = 1) -> str:
    """A pending failure-review **decision**, the way the announcement used to write it.

    2026-12-22: the announcement is a **record**, not a decision — it no
    longer creates a pending HITL row.  The retirement machinery still
    has to settle the rows that exist (the ones written before that
    change), so the row is planted here and the sidecar is pointed at it.

    The sidecar is rewritten with the row's own ``created_at``, because
    the row is what the panel shows and the two must say the same thing.
    """
    from hitl.models import DecisionRequest
    from hitl.service import create_decision

    sidecar = plan_dir / FAILURE_REVIEW_FILENAME
    record = json.loads(sidecar.read_text(encoding="utf-8"))
    decision = create_decision(
        DecisionRequest(
            plan_id=plan_id,
            source=FAILURE_REVIEW_SOURCE,
            round=round,
            question=str(record.get("question") or ""),
            options=["ack"],
            default_option="ack",
        ),
        plan_dir,
        settle_unrouted=False,
    )
    record["decision_id"] = decision.decision_id
    record["created_at"] = decision.created_at
    sidecar.write_text(json.dumps(record, ensure_ascii=False), encoding="utf-8")
    return decision.decision_id


def _announce(plan_id: str, plans_root: Path) -> str:
    """Announce the plan's failure, the way the workflow announces it.

    The announcement is the production path: it writes the sidecar
    behind.  A sidecar the test wrote by hand would not prove anything
    about the real thing.

    2026-12-22: the announcement no longer creates the decision — the
    failure review is a **record**.  The row this file's tests settle is
    planted the way the announcement used to write it, because that is
    what the rows that already exist look like.
    """
    plan_dir = plans_root / plan_id
    plan_dir.mkdir(parents=True, exist_ok=True)
    (plan_dir / PROGRESS_FILENAME).write_text(
        json.dumps({"spec_sha256": "", "started_at": "", "items": {}}),
        encoding="utf-8",
    )
    # The plan is in a failure phase, so the announcement is allowed:
    # the rule that decides it is the one the workflow asks.
    _set_phase(plan_id, "failed")
    record_id = announce_failure(plan_id, plan_dir=plan_dir, round=1)
    assert record_id, "the failure must be announced"
    return _legacy_review_row(plan_id, plan_dir, round=1)


def _state() -> Dict[str, Any]:
    """The read model, as the panel reads it."""
    response = client.get(STATE_PATH)
    assert response.status_code == 200, response.text
    return response.json()


def _waiting_rows(body: Dict[str, Any]) -> List[Dict[str, Any]]:
    """The read model's failure-review rows."""
    return [
        row
        for row in body.get("waiting") or []
        if isinstance(row, dict) and row.get("wait_type") == FAILURE_REVIEW
    ]


def _review_rows(body: Dict[str, Any]) -> List[Dict[str, Any]]:
    """The 「待你审核」 rows about this plan's failure review."""
    return [
        row
        for row in (body.get("review_queue") or {}).get("hitl") or []
        if row.get("plan_id") == PLAN_ID
    ]


def _decision(decision_id: str) -> Any:
    """The decision, as the store holds it."""
    with HitlStore(resolve_state_db_path()) as store:
        return store.get(decision_id)


def _audit_lines(plans_root: Path, plan_id: str) -> List[Dict[str, Any]]:
    """The plan's HITL audit mirror, one dict per line."""
    path = plans_root / plan_id / "hitl_decisions.jsonl"
    if not path.is_file():
        return []
    return [
        json.loads(line)
        for line in path.read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]


# ---------------------------------------------------------------------------
# 1 — a plan that left the failure phases is not waiting any more
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "phase",
    ["completed", "verification_running", "post_processing", "postprocess_failed"],
)
def test_a_finished_plan_is_not_waiting(
    plans_root: Path, phase: str
) -> None:
    """计划离开失败终态 → 两个面板都不再显示这条失败复核。

    这条复核问的是「这个失败怎么办」，而计划已经不在失败里了 —— 问题
    描述的是一个计划**已经不在的状态**。两个面板是同一个问题的两个
    视图，所以两个都不该显示它。
    """
    decision_id = _announce(PLAN_ID, plans_root)
    _set_phase(PLAN_ID, phase)

    body = _state()

    assert _waiting_rows(body) == [], body.get("waiting")
    assert _review_rows(body) == [], body.get("review_queue")


def test_a_still_failing_plan_is_still_waiting(plans_root: Path) -> None:
    """计划还停在失败终态 → 复核仍然在两个面板上。

    过滤只能滤掉**过期**的复核：一条还在问「这个失败怎么办」的复核，
    问题还有效，就还得有人来答。
    """
    decision_id = _announce(PLAN_ID, plans_root)
    _set_phase(PLAN_ID, "failed")

    body = _state()

    waiting = _waiting_rows(body)
    assert len(waiting) == 1, body.get("waiting")
    assert waiting[0]["item_id"] == decision_id, waiting[0]

    review = _review_rows(body)
    assert len(review) == 1, body.get("review_queue")
    assert review[0]["item_id"] == decision_id, review[0]


@pytest.mark.parametrize("phase", sorted(FAILURE_TERMINAL_PHASES))
def test_every_failure_terminal_phase_still_waits(
    plans_root: Path, phase: str
) -> None:
    """失败类终态的每一个相位都算数。

    这三个词就是「失败」的三个说法 —— 少一个，就有一个失败的计划
    的复核被当成过期的扔掉。
    """
    _announce(PLAN_ID, plans_root)
    _set_phase(PLAN_ID, phase)

    body = _state()

    assert len(_waiting_rows(body)) == 1, body.get("waiting")


# ---------------------------------------------------------------------------
# 2 — a stale review is retired, not merely hidden
# ---------------------------------------------------------------------------


def test_a_stale_review_is_settled_as_unroutable(plans_root: Path) -> None:
    """过期的复核被 settle 成 unroutable，而不是只是不显示。

    只是不显示是不够的：库里那条决策还是 pending，还是能答，还在等着
    —— 提问方已经不等了。``unroutable`` 说的正是这件事：问题没被回答，
    也没人再等它，而且它**不可回答**（``paused`` 是 open 的：它挡着调度
    闸门，而且可以被回答，回答之后还会把计划重新排队）。
    """
    decision_id = _announce(PLAN_ID, plans_root)
    _set_phase(PLAN_ID, "completed")

    assert _decision(decision_id).status == "pending"

    _state()

    settled = _decision(decision_id)
    assert settled.status == "unroutable", settled
    # Nobody answered it: a settled question carries no answer and no answerer.
    assert settled.answer is None, settled
    assert settled.answered_by is None, settled


def test_a_still_failing_review_is_not_settled(plans_root: Path) -> None:
    """还没过期的复核不会被 settle —— 过滤不是「清空等待列表」。

    把一条还在等的复核 settle 掉，就等于替操作员回答了它。
    """
    decision_id = _announce(PLAN_ID, plans_root)
    _set_phase(PLAN_ID, "failed")

    _state()

    assert _decision(decision_id).status == "pending"


def test_retiring_a_stale_review_twice_is_one_event(plans_root: Path) -> None:
    """重复 settle 幂等：面板每几秒轮询一次，不能每轮写一条审计。

    ``mark_unroutable`` 只对 open 的行生效，所以第二次调用会发现这条
    决策已经 settle 了，什么都不写。
    """
    decision_id = _announce(PLAN_ID, plans_root)
    _set_phase(PLAN_ID, "completed")

    _state()
    _state()
    _state()

    settled_events = [
        line
        for line in _audit_lines(plans_root, PLAN_ID)
        if line.get("event") == "unroutable"
    ]
    assert len(settled_events) == 1, settled_events
    assert _decision(decision_id).status == "unroutable"


# ---------------------------------------------------------------------------
# 3 — the two panels are one judgement
# ---------------------------------------------------------------------------


def test_the_two_panels_agree_on_the_failure_reviews(
    plans_root: Path,
) -> None:
    """「等待中」与「待你审核」里的失败复核是同一批。

    两个面板是同一个问题的两个视图。它们各判一次，就会有一次漂移 ——
    操作员在一个面板上看见、另一个面板上看不见，那比两个都看不见更糟。
    """
    decision_id = _announce(PLAN_ID, plans_root)
    _set_phase(PLAN_ID, "completed")

    body = _state()

    waiting_ids = {row["item_id"] for row in _waiting_rows(body)}
    review_ids = {row["item_id"] for row in _review_rows(body)}
    assert waiting_ids == review_ids, (waiting_ids, review_ids)
    assert decision_id not in waiting_ids


def test_an_unreadable_phase_keeps_the_review(plans_root: Path) -> None:
    """相位读不出来 → 复核保留，不 settle。

    读不出来意味着「不知道」，而不是「不在失败里」。往「保留」的方向
    解决：多出来的一条复核只是面板上多一行，而因为数据库忙就扔掉的
    复核，是一次没人被告知的失败。
    """
    decision_id = _announce(PLAN_ID, plans_root)
    # The routing row is gone: the phase cannot be read any more.
    from state_machine.db.connection import open as open_db
    from state_machine.repositories.routing_repository import RoutingRepository

    conn = open_db(resolve_state_db_path())
    try:
        RoutingRepository(conn).delete(PLAN_ID)
    finally:
        conn.close()

    body = _state()

    assert len(_waiting_rows(body)) == 1, body.get("waiting")
    assert _decision(decision_id).status == "pending"
