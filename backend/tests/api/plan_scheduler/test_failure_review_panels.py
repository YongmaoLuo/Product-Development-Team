"""两个面板对**同一个**失败复核说的必须是同一句话。

What is pinned here
-------------------
「等待中」与「待你审核」是同一个问题的两个视图。四件事被钉住：

1. **退役的问题不在「待你审核」里**（``test_a_retired_review_is_not_in_the_review_queue``）。
   ``list_open_decisions`` 把 ``paused`` 也算作 open —— 于是计划回到
   failed 之后，旧的那条（已退役）与新的一条（pending）同时出现在队列里，
   两个面板不一致；回答旧的那条还会恢复一个已经不是当前问题的计划。
2. **稳态轮询是只读的**（``test_a_steady_poll_writes_nothing``）。
   每次轮询都对已退役的决策重复 ``mark_unroutable``，而 ``mark_unroutable`` 走
   ``BEGIN IMMEDIATE``：N 个旧复核 = 每 5 秒 2N 次写锁。
3. **一次请求只读一次相位**（``test_the_phases_are_read_once_per_request``）。
   两个面板各读一次相位，就可能看到同一个计划的两个不同相位 —— 一个
   面板上有、另一个面板上没有。
4. **旁路记录里的决策必须属于这个计划**（``test_a_copied_sidecar_does_not_retire_another_plans_question``）。
   旁路记录是可以被复制的；复制的那一份会让退役的动作落到**别的**计划的
   问题上。

Hermeticity
-----------
Both the plans root and the state database are redirected into the
test's own ``tmp_path``.  The real ``.pdt/state.db`` is never opened,
and the real ``plans/`` tree is never written to.
"""

from __future__ import annotations

import json
import shutil
import sys
from pathlib import Path
from typing import Any, Dict, List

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
PLAN_ID = "20261212-panels-consistent"

#: The other plan — the one a copied sidecar is planted in.
OTHER_PLAN_ID = "20261212-panels-copied"


# ---------------------------------------------------------------------------
# The fixtures
# ---------------------------------------------------------------------------


@pytest.fixture()
def plans_root(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """A plans root and a state database that belong to this test."""
    plans = tmp_path / "plans"
    plans.mkdir()
    monkeypatch.setenv("PDT_PLANS_DIR", str(plans))
    monkeypatch.setenv("PDT_STATE_DB_PATH", str(tmp_path / "state.db"))
    return plans


def _set_phase(plan_id: str, phase: str) -> None:
    """Move the plan to ``phase`` — the way the workflow moves it."""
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
    longer creates a pending HITL row.  The panel and retirement
    machinery still has to settle the rows that exist (the ones written
    before that change), so the row is planted here and the sidecar is
    pointed at it.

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


def _announce(
    plan_id: str, plans_root: Path, *, round: int = 1, phase: str = "failed"
) -> str:
    """Announce the plan's failure, the way the workflow announces it.

    2026-12-22: the announcement is a **record**, not a decision — it no
    longer creates a pending HITL row.  The tests in this file pin the
    machinery that settles the rows that already exist, so the row is
    planted here the way the announcement used to write it.
    """
    plan_dir = plans_root / plan_id
    plan_dir.mkdir(parents=True, exist_ok=True)
    (plan_dir / PROGRESS_FILENAME).write_text(
        json.dumps({"spec_sha256": "", "started_at": "", "items": {}}),
        encoding="utf-8",
    )
    _set_phase(plan_id, phase)
    record_id = announce_failure(plan_id, plan_dir=plan_dir, round=round)
    assert record_id, "the failure must be announced"
    # The announcement wrote to the state database, so the cached read
    # model is stale.  In production the announcement goes through a
    # route, and the route drops the cached read model; here the
    # announcement is called directly, so the drop is done here.
    server.invalidate_scheduler_state_cache()
    return _legacy_review_row(plan_id, plan_dir, round=round)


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


def _review_rows(body: Dict[str, Any], plan_id: str = PLAN_ID) -> List[Dict[str, Any]]:
    """The 「待你审核」 rows about this plan's failure review."""
    return [
        row
        for row in (body.get("review_queue") or {}).get("hitl") or []
        if row.get("plan_id") == plan_id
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
# 1 — a retired review is not in the review queue
# ---------------------------------------------------------------------------


def test_a_retired_review_is_not_in_the_review_queue(
    plans_root: Path,
) -> None:
    """round1 退役、round2 新问题 → 队列里只有 round2 那条。

    旧的行为：``list_open_decisions`` 含 ``paused``，于是旧的那条（已退役）
    与新的一条（pending）同时出现在「待你审核」里；两个面板不一致，回答
    旧的那条还会恢复一个已经不是当前问题的计划。
    """
    first = _announce(PLAN_ID, plans_root, round=1)

    # The plan leaves the failure phases → the first review is retired.
    _set_phase(PLAN_ID, "completed")
    _state()
    assert _decision(first).status == "unroutable"

    # The plan fails again, in the same round.
    second = _announce(PLAN_ID, plans_root, round=1)
    assert second != first, (first, second)

    body = _state()

    review = _review_rows(body)
    assert len(review) == 1, body.get("review_queue")
    assert review[0]["item_id"] == second, review[0]

    waiting = _waiting_rows(body)
    assert len(waiting) == 1, body.get("waiting")
    assert waiting[0]["item_id"] == second, waiting[0]


def test_a_retired_review_is_not_listed_in_the_waiting_rows(
    plans_root: Path,
) -> None:
    """退役的复核不在「等待中」里 —— 那边本来就只列 pending。"""
    first = _announce(PLAN_ID, plans_root, round=1)
    _set_phase(PLAN_ID, "completed")

    body = _state()

    assert _waiting_rows(body) == [], body.get("waiting")
    assert _review_rows(body) == [], body.get("review_queue")
    assert _decision(first).status == "unroutable"


# ---------------------------------------------------------------------------
# 2 — a steady poll writes nothing
# ---------------------------------------------------------------------------


def test_a_steady_poll_writes_nothing(plans_root: Path) -> None:
    """稳态轮询是**只读**的。

    ``mark_unroutable`` 走 ``BEGIN IMMEDIATE``：每次空跑都拿一次写锁。N 个
    已退役的复核 = 每 5 秒 2N 次写锁。所以候选集先过滤到 pending，
    结算之前再判一次状态。
    """
    decision_id = _announce(PLAN_ID, plans_root, round=1)

    _state()
    _state()
    _state()

    assert _decision(decision_id).status == "pending"
    settled_events = [
        line
        for line in _audit_lines(plans_root, PLAN_ID)
        if line.get("event") == "unroutable"
    ]
    assert settled_events == [], settled_events


def test_a_poll_of_a_retired_review_writes_nothing(plans_root: Path) -> None:
    """已经退役的复核被轮询到 → 不再写一次。

    退役的那一条已经不在「等待中」里了，但它还在 store 里；每次轮询都
    对它 ``mark_unroutable`` 一次，就是每次轮询拿一次写锁。
    """
    decision_id = _announce(PLAN_ID, plans_root, round=1)
    _set_phase(PLAN_ID, "completed")
    _state()
    assert _decision(decision_id).status == "unroutable"

    _state()
    _state()

    settled_events = [
        line
        for line in _audit_lines(plans_root, PLAN_ID)
        if line.get("event") == "unroutable"
    ]
    assert len(settled_events) == 1, settled_events


# ---------------------------------------------------------------------------
# 3 — the phases are read once per request
# ---------------------------------------------------------------------------


def test_the_phases_are_read_once_per_request(
    plans_root: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """一次请求只读一次相位 —— 两个面板拿到**同一份**相位。

    这里的假读手每次调用都换一个答案：第一次说 ``failed``，第二次说
    ``completed``。两个面板各读一次的话，它们就会对同一个问题给出不同
    的答案 —— 一个面板上有，另一个面板上没有。
    """
    import failure_review

    _announce(PLAN_ID, plans_root, round=1)

    calls: List[List[str]] = []

    def _reader(plan_ids):
        calls.append(list(plan_ids))
        phase = "failed" if len(calls) == 1 else "completed"
        return {plan_id: phase for plan_id in plan_ids}

    monkeypatch.setattr(failure_review, "_routing_phases", _reader)

    body = _state()

    assert len(calls) == 1, calls
    waiting_ids = {row["item_id"] for row in _waiting_rows(body)}
    review_ids = {row["item_id"] for row in _review_rows(body)}
    assert waiting_ids == review_ids, (waiting_ids, review_ids)
    assert waiting_ids, body.get("waiting")


def test_the_two_panels_never_contradict_each_other(
    plans_root: Path,
) -> None:
    """同一次响应里，两个面板对失败复核说的是同一句话。"""
    _announce(PLAN_ID, plans_root, round=1)

    body = _state()

    waiting_ids = {row["item_id"] for row in _waiting_rows(body)}
    review_ids = {row["item_id"] for row in _review_rows(body)}
    assert waiting_ids == review_ids, (waiting_ids, review_ids)


# ---------------------------------------------------------------------------
# 4 — the sidecar's decision must belong to the plan
# ---------------------------------------------------------------------------


def test_a_copied_sidecar_does_not_retire_another_plans_question(
    plans_root: Path,
) -> None:
    """复制过来的旁路记录 → **不**退役别的计划的问题。

    读侧是通过旁路记录找到决策的。旁路记录是可以被复制的：复制的那一
    份指向的是**别的**计划的问题，而退役的动作会照着它落下 —— 别人的
    问题被替操作员结掉了。
    """
    decision_id = _announce(PLAN_ID, plans_root, round=1)

    # The copy: the same record, planted in another plan's directory.
    other_dir = plans_root / OTHER_PLAN_ID
    other_dir.mkdir(parents=True, exist_ok=True)
    shutil.copyfile(
        plans_root / PLAN_ID / FAILURE_REVIEW_FILENAME,
        other_dir / FAILURE_REVIEW_FILENAME,
    )
    # The other plan has left the failure phases, so the read side tries
    # to retire what the copied record names.
    _set_phase(OTHER_PLAN_ID, "completed")
    # The plan the decision really belongs to is still failing.
    _set_phase(PLAN_ID, "failed")

    _state()

    assert _decision(decision_id).status == "pending", (
        "another plan's question must not be retired by a copied record"
    )


def test_a_copied_sidecar_does_not_retire_the_question_it_names(
    plans_root: Path,
) -> None:
    """被复制的记录指向谁的决策，就**不**动谁的决策。"""
    decision_id = _announce(PLAN_ID, plans_root, round=1)
    other_dir = plans_root / OTHER_PLAN_ID
    other_dir.mkdir(parents=True, exist_ok=True)
    shutil.copyfile(
        plans_root / PLAN_ID / FAILURE_REVIEW_FILENAME,
        other_dir / FAILURE_REVIEW_FILENAME,
    )
    _set_phase(OTHER_PLAN_ID, "completed")

    _state()

    assert _decision(decision_id).status == "pending"


# ---------------------------------------------------------------------------
# 5 — the docstring says what the function returns
# ---------------------------------------------------------------------------


def test_the_drop_helper_docstring_says_what_it_returns() -> None:
    """``_drop_stale_failure_reviews`` 的 docstring 必须说清它返回什么。

    旧的第一句写的是「那些计划离开了失败相位的失败复核决策」—— 那正是
    它**丢掉**的那一批，而不是它返回的那一批。照着字面读文档的人，会
    以为一个空列表才是它该给的东西。
    """
    from routes import scheduler

    doc = scheduler._drop_stale_failure_reviews.__doc__ or ""
    assert "Returns" in doc, doc
    assert "The failure-review decisions whose plan left the failure phases" not in doc, (
        "the docstring describes the rows that are dropped, not the ones "
        "that are returned"
    )


# ---------------------------------------------------------------------------
# 6 — a retired question is not settled again
# ---------------------------------------------------------------------------


def test_a_poll_of_a_retired_review_does_not_settle_it_again(
    plans_root: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """轮到一个**已经退役**的复核 → 不再 settle 一次。

    ``mark_unroutable`` 走 ``BEGIN IMMEDIATE``：每次空跑都拿一次写锁。N 个
    已退役的复核 = 每 5 秒 2N 次写锁。所以候选集先过滤到 pending，
    结算之前再判一次状态。

    旧的这用例打的是 ``mark_paused`` —— 而代码调的是 ``mark_unroutable``，
    于是 ``calls == []`` **永远**成立，断言什么都没钉住。守卫生效时它见
    ``test_the_settle_guard_is_not_vacuous``：那条用例让轮询真的去结算一次。
    """
    from hitl import store as store_module

    decision_id = _announce(PLAN_ID, plans_root, round=1)
    _set_phase(PLAN_ID, "completed")
    _state()
    assert _decision(decision_id).status == "unroutable"

    calls: List[str] = []
    original = store_module.HitlStore.mark_unroutable

    def _counting(self, decision_id, note=""):
        calls.append(decision_id)
        return original(self, decision_id, note=note)

    monkeypatch.setattr(store_module.HitlStore, "mark_unroutable", _counting)

    _state()
    _state()

    assert calls == [], calls


# ---------------------------------------------------------------------------
# 7 — the two panels show the same set
# ---------------------------------------------------------------------------


def _open_failure_review(plan_id: str, decision_id: str) -> str:
    """Open a second failure-review question about the same plan.

    This is the **orphan**: a question the plan asked that the sidecar
    does not name — the announcement wrote the sidecar for another
    question.  It is a real question (it is pending, it holds the
    plan's schedule shut), so it must be somewhere the operator can see
    it — and it must be somewhere the operator can **answer** it.
    """
    from hitl.models import Decision
    from hitl.store import HitlStore

    with HitlStore(resolve_state_db_path()) as store:
        store.insert(
            Decision(
                decision_id=decision_id,
                plan_id=plan_id,
                source=FAILURE_REVIEW_SOURCE,
                task_id=None,
                question="Task [t1] ended in state 'crashed'. What should happen to it?",
                options=["ack"],
                default_option="ack",
                status="pending",
                created_at="2026-12-12T04:00:00",
                updated_at="2026-12-12T04:00:00",
            )
        )
    return decision_id


def test_the_two_panels_show_the_same_questions(
    plans_root: Path,
) -> None:
    """一条计划两条 pending 复核（孤儿 + 当前）→ 两个面板给**同一个**集合。

    旧的行为：「等待中」只列旁路记录指的那一条，「待你审核」列全部 open 的
    失败复核决策 —— 于是孤立的 pending 只出现在一个面板上。操作员在一个面板
    上看见的问题，在另一个面板上不见了；而孤立的一条还挡着计划的调度。
    """
    current = _announce(PLAN_ID, plans_root, round=1)
    orphan = _open_failure_review(PLAN_ID, "orphan-decision")

    body = _state()

    waiting_ids = {row["item_id"] for row in _waiting_rows(body)}
    review_ids = {row["item_id"] for row in _review_rows(body)}

    assert waiting_ids == review_ids, (waiting_ids, review_ids)
    # The orphan is a question too: it is on both panels, not on one.
    assert waiting_ids == {current, orphan}, waiting_ids


def test_an_orphan_review_is_not_hidden_from_the_operator(
    plans_root: Path,
) -> None:
    """孤立的 pending 复核在两个面板上都看得见。

    它挡着计划的调度（``hitl_pending``），所以操作员必须能在面板上找到它、
    回答它 —— 藏在「待你审核」而不出现在「等待中」，就是让人以为没有问题。
    """
    _announce(PLAN_ID, plans_root, round=1)
    orphan = _open_failure_review(PLAN_ID, "orphan-decision")

    body = _state()

    assert orphan in {row["item_id"] for row in _waiting_rows(body)}, body.get("waiting")
    assert orphan in {row["item_id"] for row in _review_rows(body)}, body.get("review_queue")


# ---------------------------------------------------------------------------
# 8 — a copied sidecar does not put an unanswerable row on the panel
# ---------------------------------------------------------------------------


def test_a_copied_sidecar_puts_no_row_on_the_other_plan(
    plans_root: Path,
) -> None:
    """复制过来的旁路记录 → **别的**计划的面板上没有那一行。

    那一行答不了：决策属于 A，从 B 的面板上按下去，B 不认。而且它永远
    走不出去：它不属于 B，所以它对 B 来说既不会「陈旧」也不会被退役 ——
    于是一行不可回答的东西永远占着 B 的等待面板。
    """
    decision_id = _announce(PLAN_ID, plans_root, round=1)

    other_dir = plans_root / OTHER_PLAN_ID
    other_dir.mkdir(parents=True, exist_ok=True)
    shutil.copyfile(
        plans_root / PLAN_ID / FAILURE_REVIEW_FILENAME,
        other_dir / FAILURE_REVIEW_FILENAME,
    )
    _set_phase(OTHER_PLAN_ID, "failed")

    body = _state()

    other_waiting = [
        row
        for row in _waiting_rows(body)
        if row.get("plan_id") == OTHER_PLAN_ID
    ]
    assert other_waiting == [], other_waiting

    other_review = [
        row
        for row in (body.get("review_queue") or {}).get("hitl") or []
        if row.get("plan_id") == OTHER_PLAN_ID
    ]
    assert other_review == [], other_review

    # The plan the question really belongs to still shows it.
    assert decision_id in {row["item_id"] for row in _waiting_rows(body)}, body.get("waiting")


# ---------------------------------------------------------------------------
# 9 — the "nothing was settled again" guard is not vacuous
# ---------------------------------------------------------------------------


def test_the_settle_guard_is_not_vacuous(
    plans_root: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """这条断言不是空转的：让轮询真的去结算 → 它就会叫。

    旧的那条用例打的是 ``mark_paused``，而代码调的是 ``mark_unroutable`` ——
    ``calls == []`` 于是**永远**成立，断言什么都没钉住。这条用例把打桩打在
    真正被调用的那个方法上，并让轮询真的去结算一次：守卫生效时它红，
    守卫生效时它绿。
    """
    from hitl import store as store_module
    from routes import scheduler

    decision_id = _announce(PLAN_ID, plans_root, round=1)

    calls: List[str] = []
    original = store_module.HitlStore.mark_unroutable

    def _counting(self, decision_id, note=""):
        calls.append(decision_id)
        return original(self, decision_id, note=note)

    monkeypatch.setattr(store_module.HitlStore, "mark_unroutable", _counting)
    # The question reads as stale, so the poll settles it — the write the
    # guard is about.
    monkeypatch.setattr(
        scheduler,
        "failure_review_state",
        lambda *args, **kwargs: scheduler.REVIEW_STALE,
    )

    _state()

    assert calls == [decision_id], calls
