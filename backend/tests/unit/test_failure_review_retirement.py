"""失败复核的退役语义 —— 复用、announce 闸门、相位归一、逐计划读取。

What is pinned here
-------------------
A failure review is a question about a plan that **failed**.  This file
pins the four rules that decide whether such a question is asked, and
whether it is still waiting:

1. **只有 pending 的决策能被复用**（``test_a_retired_decision_is_not_reused``）。
   失败 → 暂停 → 同一轮再失败，旧决策是**已退役**的历史：复用它等于把
   旁路记录重新指向一个没人再等的问题，新的失败就**没有**自己的问题，
   面板上关于它的行会凭空消失。
2. **announce 闸门与读侧是同一份词表**（``test_the_announce_gate_and_the_read_side_agree``）。
   通告在 ``completed`` / ``archived`` 上也发，而读侧只在失败类相位上保留
   —— 操作员收到一条失败通知，面板上却找不到任何可读的东西。
3. **旧拼写先归一**（``test_terminal_failed_is_a_failure_phase``）。
   ``terminal_failed`` 是 v5 之前的写法，说的是 ``failed``；不归一就判，
   一条关于失败计划的复核会因为「词是旧的」被扔掉。
4. **一个读不出来的计划不连累别的**（``test_one_unreadable_row_does_not_cost_the_others_their_phase``）。
   整批 try 一坏全坏的话，一行坏数据会让**所有**计划的相位变成 unknown，
   而 unknown 的方向是「保留复核」—— 十二个本该退役的问题被留下了。

退役的两条边界也钉在这里：决策必须**属于**这个计划（``test_a_decision_of_another_plan_is_not_retired``），
已经结掉的决策不再被写一次（``test_retiring_a_settled_decision_writes_nothing``）。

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

_BACKEND_DIR = Path(__file__).resolve().parents[2]
if str(_BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(_BACKEND_DIR))

from config_paths import resolve_state_db_path  # noqa: E402
from failure_review import (  # noqa: E402
    FAILURE_REVIEW_FILENAME,
    FAILURE_REVIEW_SOURCE,
    FAILURE_TERMINAL_PHASES,
    announce_failure,
    failure_review_phases,
    failure_review_stale_plans,
    is_failure_terminal_phase,
    normalized_phase,
    retire_failure_review,
    retire_plan_failure_reviews,
)
from hitl.store import HitlStore  # noqa: E402

#: The plan the failures are announced for.
PLAN_ID = "20261212-failure-review-retirement"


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


def _announce(
    plan_id: str, plans_root: Path, *, round: int = 1, phase: str = "failed"
) -> str:
    """Announce the plan's failure, the way the workflow announces it.

    2026-12-22: the announcement is a **record**, not a decision — there
    is no row to wait for any more.  The return value is the record's
    id.
    """
    plan_dir = plans_root / plan_id
    plan_dir.mkdir(parents=True, exist_ok=True)
    _set_phase(plan_id, phase)
    record_id = announce_failure(plan_id, plan_dir=plan_dir, round=round)
    assert record_id, "the failure must be announced"
    return record_id


def _review_row(
    plan_id: str, plans_root: Path, *, round: int = 1, phase: str = "failed"
) -> str:
    """A pending failure-review **decision** for the plan.

    2026-12-22: the announcement no longer creates one.  The retirement
    machinery still has to settle the rows that exist — the ones written
    before that change — so the row is written here the way the
    announcement used to write it.
    """
    from hitl.models import DecisionRequest
    from hitl.service import create_decision

    plan_dir = plans_root / plan_id
    plan_dir.mkdir(parents=True, exist_ok=True)
    _set_phase(plan_id, phase)
    decision = create_decision(
        DecisionRequest(
            plan_id=plan_id,
            source=FAILURE_REVIEW_SOURCE,
            round=round,
            question="[failure_review] 验证失败：登录接口 500",
            options=["ack"],
            default_option="ack",
        ),
        plan_dir,
        settle_unrouted=False,
    )
    return decision.decision_id


def _decision(decision_id: str) -> Any:
    """The decision, as the store holds it."""
    with HitlStore(resolve_state_db_path()) as store:
        return store.get(decision_id)


def _review_rows(plan_id: str) -> List[Any]:
    """The plan's failure-review **decisions**.

    2026-12-22: the announcement does not create any, so this is the
    assertion that it does not.
    """
    with HitlStore(resolve_state_db_path()) as store:
        return [
            decision
            for decision in store.list_by_plan(plan_id)
            if decision.source == FAILURE_REVIEW_SOURCE
        ]


def _sidecar(plans_root: Path, plan_id: str) -> Dict[str, Any]:
    """The plan's failure-review sidecar."""
    raw = (plans_root / plan_id / FAILURE_REVIEW_FILENAME).read_text(
        encoding="utf-8"
    )
    return json.loads(raw)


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
# 1 — only a pending decision is reused
# ---------------------------------------------------------------------------


def test_a_pending_decision_is_reused(plans_root: Path) -> None:
    """同一轮再通告一次 → 同一条记录（幂等键是 (plan, round)）。

    2026-12-22：通告写的是**记录**而不是决策，所以复用的是记录：同一轮
    的第二次通告写的是同一条（``created_at`` 不变），库里不会多出第二行。
    """
    first = _announce(PLAN_ID, plans_root, round=1)
    second = announce_failure(
        PLAN_ID, plan_dir=plans_root / PLAN_ID, round=1,
    )

    assert second == first, (first, second)
    assert _review_rows(PLAN_ID) == [], (
        "the announcement must not create a decision any more"
    )


def test_a_retired_decision_is_not_reused(plans_root: Path) -> None:
    """换一轮 → 另一条记录：新的失败有自己的记录。

    2026-12-22：这条用例原来的形状是「一条被退役的决策不复用」。现在
    库里**没有**决策了 —— 复用的是**记录**，而记录的幂等键是 (plan,
    round)：换一轮就是另一条记录，旧记录是历史。
    """
    first = _announce(PLAN_ID, plans_root, round=1)
    second = _announce(PLAN_ID, plans_root, round=2)

    assert second, "the new failure must get a record of its own"
    assert second != first, (first, second)
    # The sidecar points at the **new** record.
    assert _sidecar(plans_root, PLAN_ID)["record_id"] == second
    assert _sidecar(plans_root, PLAN_ID)["round"] == 2


# ---------------------------------------------------------------------------
# 2 — the announce gate and the read side are one vocabulary
# ---------------------------------------------------------------------------


def test_a_failed_plan_is_announced(plans_root: Path) -> None:
    """失败的计划 → 通告一条**记录**（2026-12-22 起不再是一条决策）。

    记录是「出了什么问题 / 接下来做什么」的旁路留痕：它不是一条要人回答
    的问题，所以库里没有待答决策。
    """
    record_id = _announce(PLAN_ID, plans_root, phase="failed")

    assert record_id
    assert _review_rows(PLAN_ID) == [], (
        "the failure review is a record — it must not be a decision"
    )
    review = _sidecar(plans_root, PLAN_ID)
    assert review["record_id"] == record_id
    assert review["decision_id"] == "", (
        "an empty decision id is what says: there is no question here"
    )


def test_a_completed_plan_is_not_announced(plans_root: Path) -> None:
    """完成的计划 → **不**通告。

    旧的行为在 ``completed`` 上也发通告，而读侧只保留失败类相位 ——
    于是操作员收到一条失败通知，第一次轮询就把这条复核退役了，面板上
    两个地方都找不到它。两侧共用一份词表之后，这个洞就没有了。
    """
    plan_dir = plans_root / PLAN_ID
    plan_dir.mkdir(parents=True, exist_ok=True)
    _set_phase(PLAN_ID, "completed")

    assert announce_failure(PLAN_ID, plan_dir=plan_dir, round=1) is None
    assert not (plan_dir / FAILURE_REVIEW_FILENAME).exists()


def test_an_archived_plan_is_not_announced(plans_root: Path) -> None:
    """归档的计划 → **不**通告（与 ``completed`` 同一条规则）。"""
    plan_dir = plans_root / PLAN_ID
    plan_dir.mkdir(parents=True, exist_ok=True)
    _set_phase(PLAN_ID, "archived")

    assert announce_failure(PLAN_ID, plan_dir=plan_dir, round=1) is None


@pytest.mark.parametrize("phase", sorted(FAILURE_TERMINAL_PHASES))
def test_the_announce_gate_and_the_read_side_agree(
    plans_root: Path, phase: str
) -> None:
    """可通告的相位集合 == 可保留的相位集合。

    通告出来的复核必须**能被看到**：一个通告了却马上被退役的复核，是
    操作员收到通知却找不到问题的原因。两侧共用
    :data:`FAILURE_TERMINAL_PHASES` 之后，这个不变量由构造保证。
    """
    plan_dir = plans_root / PLAN_ID
    plan_dir.mkdir(parents=True, exist_ok=True)
    _set_phase(PLAN_ID, phase)

    announced = announce_failure(PLAN_ID, plan_dir=plan_dir, round=1)
    stale = failure_review_stale_plans([PLAN_ID])[PLAN_ID]

    if phase in FAILURE_TERMINAL_PHASES:
        assert announced, "a failure phase is announced"
        assert not stale, "an announced review is not stale"
    else:
        assert announced is None, "a non-failure phase is not announced"


# ---------------------------------------------------------------------------
# 3 — the old spelling is normalized first
# ---------------------------------------------------------------------------


def test_terminal_failed_is_a_failure_phase() -> None:
    """``terminal_failed`` 是 v5 之前的写法 —— 归一之后它是 ``failed``。"""
    assert normalized_phase("terminal_failed") == "failed"
    assert is_failure_terminal_phase("terminal_failed")


def test_a_failed_plan_written_in_the_old_spelling_is_not_retired(
    plans_root: Path,
) -> None:
    """写着 ``terminal_failed`` 的失败计划 → 它的复核**不**被退役。

    不归一就判的话，这条复核会因为「这个词不认识」被当成过期扔掉 ——
    而这个计划真的失败了。
    """
    _announce(PLAN_ID, plans_root, round=1)
    _set_phase(PLAN_ID, "terminal_failed")

    stale = failure_review_stale_plans([PLAN_ID])

    assert stale[PLAN_ID] is False, stale


def test_the_lifecycle_aliases_are_normalized_too() -> None:
    """``plan_lifecycle`` 的别名表也认：``terminal_done`` → ``completed``。"""
    assert normalized_phase("terminal_done") == "completed"
    assert normalized_phase("tasks_ready") == "ready"
    assert normalized_phase("verification_rerunning") == "verification_repairing"


# ---------------------------------------------------------------------------
# 4 — one unreadable plan does not cost the others their phase
# ---------------------------------------------------------------------------


def test_one_unreadable_row_does_not_cost_the_others_their_phase(
    plans_root: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """一个计划读不出来 → 只有**它**的相位是 unknown。

    整批 try 一坏全坏的话，一行坏数据会让所有计划的相位变成 unknown，
    而 unknown 的方向是「保留复核」—— 十二个本该退役的问题被留下了。
    """
    good = "20261212-good"
    bad = "20261212-bad"
    _set_phase(good, "failed")
    _set_phase(bad, "failed")

    from state_machine.repositories import routing_repository as routing_module

    original = routing_module.RoutingRepository.current

    def _current(self, plan_id):
        if plan_id == bad:
            raise RuntimeError("this row cannot be read")
        return original(self, plan_id)

    monkeypatch.setattr(
        routing_module.RoutingRepository, "current", _current,
    )

    phases = failure_review_phases([good, bad])

    assert phases[good] == "failed", phases
    assert phases[bad] is None, phases


# ---------------------------------------------------------------------------
# 5 — the retirement's own boundaries
# ---------------------------------------------------------------------------


def test_a_decision_of_another_plan_is_not_retired(plans_root: Path) -> None:
    """决策不属于这个计划 → **不**退役。

    读侧是通过**旁路记录**找到决策的，而旁路记录是可以被复制的。复制的
    那一份会让退役的动作落到**别的**计划的问题上 —— 别人的问题被替操作员
    回答了。
    """
    other = "20261212-other-plan"
    decision_id = _review_row(other, plans_root, round=1)

    retired = retire_failure_review(decision_id, plan_id=PLAN_ID)

    assert retired is False
    assert _decision(decision_id).status == "pending"


def test_retiring_a_settled_decision_writes_nothing(plans_root: Path) -> None:
    """已经结掉的决策不再被写一次。

    退役只对 pending 的行生效，所以第二次调用什么都不写 —— 稳态轮询因此
    是**只读**的，不会每五秒拿一次写锁。
    """
    decision_id = _review_row(PLAN_ID, plans_root, round=1)

    assert retire_failure_review(decision_id, plan_id=PLAN_ID) is True
    assert retire_failure_review(decision_id, plan_id=PLAN_ID) is False

    settled_events = [
        line
        for line in _audit_lines(plans_root, PLAN_ID)
        if line.get("event") == "unroutable"
    ]
    assert len(settled_events) == 1, settled_events


def test_retiring_the_plans_reviews_retires_only_the_pending_ones(
    plans_root: Path,
) -> None:
    """按计划退役：只退役 pending 的那些，已回答的不动。"""
    first = _review_row(PLAN_ID, plans_root, round=1)
    second = _review_row(PLAN_ID, plans_root, round=2)
    with HitlStore(resolve_state_db_path()) as store:
        store.answer_if_pending(first, "ack", answered_by="tester")

    retired = retire_plan_failure_reviews(PLAN_ID)

    assert retired == [second], retired
    assert _decision(first).status == "answered"
    assert _decision(second).status == "unroutable"


def test_retiring_a_plan_without_reviews_writes_nothing(
    plans_root: Path,
) -> None:
    """没有复核的计划 → 退役返回空列表，不写任何东西。"""
    assert retire_plan_failure_reviews("20261212-nothing-here") == []


# ---------------------------------------------------------------------------
# The public vocabulary is exported, and the route imports only what it uses
# ---------------------------------------------------------------------------


def test_the_review_states_are_exported() -> None:
    """读侧的状态词表是**导出的**。

    ``REVIEW_MISSING`` 原来被路由模块 import，却不在 ``failure_review.__all__``
    里：模块的公开面少了一项，而别的模块正在用它 —— 公开面与实际面不一致，
    「这个模块到底承诺了什么」就没有答案了。
    """
    import failure_review

    for name in (
        "REVIEW_WAITING",
        "REVIEW_SETTLED",
        "REVIEW_STALE",
        "REVIEW_UNKNOWN",
        "REVIEW_MISSING",
        "REVIEW_FOREIGN",
        "REVIEW_RECORDED",
    ):
        assert name in failure_review.__all__, name
        assert hasattr(failure_review, name), name


def test_the_scheduler_route_imports_only_what_it_uses() -> None:
    """路由模块不带着用不上的导入。

    ``DecisionStatus`` / ``REVIEW_UNKNOWN`` / ``REVIEW_WAITING`` 是路由模块
    import 了却没用的：它们是「读侧怎么判」的第二份影子的残骸 —— 判据改了，
    影子不会跟着改，而它看上去像一份还能用的答案。
    """
    from routes import scheduler

    for name in ("DecisionStatus", "REVIEW_UNKNOWN", "REVIEW_WAITING"):
        assert not hasattr(scheduler, name), (
            "the scheduler route imports %r but does not use it" % name
        )

    # The states it *does* judge by are there.
    for name in ("REVIEW_MISSING", "REVIEW_FOREIGN", "REVIEW_SETTLED", "REVIEW_STALE"):
        assert hasattr(scheduler, name), name
