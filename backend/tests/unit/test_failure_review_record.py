"""failure_review 的失败通告：一条**记录** + 同轮幂等 + 绝不抛异常。

2026-12-22（操作员判定）：失败复盘**不再**是一条要人回答 ACK 的 HITL 决策。

旧行为建一条只有 ``ack`` 一个选项、``strict``、没有期限的待答决策：它不需要
人做任何事，却让面板上多出一条「⏳ HITL 决策待处理 … 选项 1) ack」，把计划
的调度一直挡在 ``hitl_pending`` 后面 —— 而且回答它还会把一个已经失败的
计划重新排队（回答走的是「非终局决策一律 resume」那条路，而失败复盘不在
``terminal_decision_session.json`` 里）。

所以通告现在只写**记录**：库里没有待答决策，面板上没有「待你审核」的行，
没有那条推送消息，也没有答案可给。

What this pins
--------------
1. **一条记录，不是一条决策。** 计划终态失败时，:func:`announce_failure` 写
   一份 ``failure_review.json``，**不**在 ``plan_decisions`` 里建行。
2. **同 plan 同轮幂等。** 连续两次调用返回同一个 ``record_id``、同一条记录
   —— 失败通告会被重复触发，不能刷屏。
3. **绝不外抛。** 通告失败时返回 ``None``，异常不外泄：失败通告是旁路，
   不能把主流程带崩。
4. **旁路记录。** 通告同时落一份 ``failure_review.json``，
   :func:`read_review` 读回它 —— 只读端点与计划详情页读的是它，不查库。
5. **没有人要回答。** 没有决策行，于是没有答案可给、没有期限可到期、也没有
   「回答之后把失败的计划重新排队」那条副作用链。

Test command::

    pytest backend/tests/unit/test_failure_review_record.py -v
"""

from __future__ import annotations

from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, Iterator, List

import pytest

import failure_review
from config_paths import resolve_state_db_path
from failure_review import (
    FAILURE_REVIEW_FILENAME,
    FAILURE_REVIEW_SOURCE,
    announce_failure,
    build_question,
    read_review,
)
from hitl.models import DecisionMode, DecisionRequest, DecisionStatus
from hitl.service import answer_decision, create_decision, expire_due
from hitl.store import HitlStore

#: The plan the failure is announced for.
PLAN_ID = "p1"


# ---------------------------------------------------------------------------
# Fixtures and helpers
# ---------------------------------------------------------------------------


@pytest.fixture
def plan_dir(isolated_plans_dir) -> Path:
    """A plan directory with nothing in it — no report, no repair tasks."""
    path = Path(isolated_plans_dir) / PLAN_ID
    path.mkdir(parents=True, exist_ok=True)
    return path


@pytest.fixture
def store() -> Iterator[HitlStore]:
    """A store on the per-test database."""
    opened = HitlStore(resolve_state_db_path())
    try:
        yield opened
    finally:
        opened.close()


def _review_decisions(store: HitlStore) -> List[Any]:
    """The plan's failure-review decisions, oldest first."""
    return [
        decision
        for decision in store.list_by_plan(PLAN_ID)
        if decision.source == FAILURE_REVIEW_SOURCE
    ]


def _control_request(source: str = "control_test") -> DecisionRequest:
    """An ordinary question — one that *is* allowed to fall back."""
    return DecisionRequest(
        plan_id=PLAN_ID,
        source=source,
        question="[control] 一个普通问题",
        options=["ack"],
        default_option="ack",
    )


# ---------------------------------------------------------------------------
# 1. A record, not a decision
# ---------------------------------------------------------------------------


def test_the_announcement_writes_a_record_and_no_decision(
    plan_dir: Path, store: HitlStore
) -> None:
    """终态失败 → 一条记录，库里**没有**决策行。

    2026-12-22：这条通告以前建的是一条只有 ``ack`` 一个选项的待答决策。
    它不需要人做任何事，却占着面板上的一个位置、把计划的调度挡在
    ``hitl_pending`` 后面，并且可以被回答 —— 回答它会把一个已经失败的
    计划重新排队。现在它只是一条记录。
    """
    record_id = announce_failure(PLAN_ID, plan_dir=plan_dir, round=2)

    assert record_id, "announce_failure must report the record it wrote"
    assert _review_decisions(store) == [], (
        "the failure review must not be a decision any more — there is "
        "nothing for a human to answer"
    )

    review = read_review(plan_dir)
    assert review is not None
    assert review["record_id"] == record_id
    # An empty decision id is what says: there is no question here.
    assert review["decision_id"] == ""
    assert review["round"] == 2


def test_the_record_is_not_answerable(plan_dir: Path, store: HitlStore) -> None:
    """记录没有答案可给 —— 也就没有「回答之后重新排队」那条副作用链。

    回答一条**非终局**决策会走 ``_submit_resume``，把计划重新排队；失败
    复盘不在 ``terminal_decision_session.json`` 里，所以它当年走的就是
    那条路。库里没有决策行，这条链就没有起点。
    """
    record_id = announce_failure(PLAN_ID, plan_dir=plan_dir, round=1)

    status, code = answer_decision(record_id, "ack", store=store)

    assert (status, code) == ("not_found", 404), (
        "the failure review must not be answerable — there is no decision"
    )


def test_the_plan_is_not_held_by_a_pending_decision(
    plan_dir: Path, store: HitlStore
) -> None:
    """失败的计划不再被一条待答决策挡住调度。

    调度准入读的是 ``plan_decisions.status='pending'``；失败复盘不再往
    那张表里写行，于是这条闸门松开。
    """
    announce_failure(PLAN_ID, plan_dir=plan_dir, round=1)

    pending = [
        decision
        for decision in store.list_by_plan(PLAN_ID)
        if decision.status == DecisionStatus.PENDING.value
    ]
    assert pending == [], pending


# ---------------------------------------------------------------------------
# 2. Idempotence
# ---------------------------------------------------------------------------


def test_same_plan_same_round_is_idempotent(plan_dir: Path, store: HitlStore) -> None:
    """同一 plan 同一轮再通告一次 → 同一个 id，同一条记录。

    失败通告会被重复触发（重试、轮询、第二次收尾）。重复触发只能写同一条
    记录，不能再问一遍。
    """
    first = announce_failure(PLAN_ID, plan_dir=plan_dir, round=1)
    created_at = read_review(plan_dir)["created_at"]
    second = announce_failure(PLAN_ID, plan_dir=plan_dir, round=1)

    assert first is not None
    assert second == first
    assert read_review(plan_dir)["created_at"] == created_at, (
        "the same round is one record — its stamp must not move"
    )
    assert _review_decisions(store) == []


def test_another_round_gets_its_own_record(plan_dir: Path, store: HitlStore) -> None:
    """换一轮 → 另一条记录：幂等的键是 (plan, round)，不是 plan。"""
    first = announce_failure(PLAN_ID, plan_dir=plan_dir, round=1)
    second = announce_failure(PLAN_ID, plan_dir=plan_dir, round=2)

    assert first is not None
    assert second is not None
    assert second != first
    assert read_review(plan_dir)["round"] == 2
    assert _review_decisions(store) == []


# ---------------------------------------------------------------------------
# 3. Never raises
# ---------------------------------------------------------------------------


def test_never_raises_when_the_announcement_fails(
    plan_dir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """通告失败 → 返回 None，异常不外泄。

    失败通告是**旁路**：主流程已经到终态了，通告失败绝不能把终态
    写入变成一次崩溃。
    """

    def boom(*args: Any, **kwargs: Any) -> Any:
        raise RuntimeError("the artefacts cannot be read")

    monkeypatch.setattr(failure_review, "load_sources", boom)

    result = announce_failure(PLAN_ID, plan_dir=plan_dir, round=1)

    assert result is None


# ---------------------------------------------------------------------------
# 4. The sidecar
# ---------------------------------------------------------------------------


def test_sidecar_written_for_read_review(plan_dir: Path) -> None:
    """通告落一份 failure_review.json，read_review 读回它。"""
    record_id = announce_failure(PLAN_ID, plan_dir=plan_dir, round=1)

    review = read_review(plan_dir)

    assert review is not None
    assert review["record_id"] == record_id
    assert review["problem"], "the sidecar must name what went wrong"
    assert review["suggestion"], "the sidecar must name what to do about it"
    assert review["created_at"], "the sidecar must say when it was written"
    assert review["plan_id"] == PLAN_ID
    assert review["round"] == 1
    assert review["question"].startswith("[failure_review] ")


def test_sidecar_file_is_named_failure_review_json(plan_dir: Path) -> None:
    """旁路记录的文件名是发布出去的常量。"""
    announce_failure(PLAN_ID, plan_dir=plan_dir, round=1)

    assert FAILURE_REVIEW_FILENAME == "failure_review.json"
    assert (plan_dir / FAILURE_REVIEW_FILENAME).exists()


def test_plan_dir_defaults_to_the_plans_root(
    isolated_plans_dir, monkeypatch: pytest.MonkeyPatch
) -> None:
    """不传 plan_dir → 用 ``resolve_plans_dir() / plan_id``。

    计划根目录只有**一个**解析器（``config_paths.resolve_plans_dir``），
    这里读的就是它 —— 旁路记录不能落到别处去。
    """
    monkeypatch.setattr(
        failure_review, "resolve_plans_dir", lambda: Path(isolated_plans_dir)
    )

    record_id = announce_failure(PLAN_ID, round=1)

    assert record_id
    assert (
        Path(isolated_plans_dir) / PLAN_ID / FAILURE_REVIEW_FILENAME
    ).exists()


def test_sidecar_write_failure_still_returns_the_record_id(
    plan_dir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """旁路记录写不下去 → 只记日志，record_id 照样返回。

    记录写不进去不该把「通告过了」这件事也吞掉。
    """

    def boom(*args: Any, **kwargs: Any) -> Any:
        raise OSError("the disk is full")

    monkeypatch.setattr(failure_review, "atomic_write_json", boom)

    record_id = announce_failure(PLAN_ID, plan_dir=plan_dir, round=1)

    assert record_id
    assert not (plan_dir / FAILURE_REVIEW_FILENAME).exists()


def test_read_review_returns_none_without_a_sidecar(plan_dir: Path) -> None:
    """没有旁路记录 → None（不是一个空 dict）。"""
    assert read_review(plan_dir) is None


def test_read_review_returns_none_when_the_sidecar_is_broken(plan_dir: Path) -> None:
    """旁路记录损坏 → None：只读端点不能因为坏 JSON 崩掉。"""
    (plan_dir / FAILURE_REVIEW_FILENAME).write_text("{not json", encoding="utf-8")

    assert read_review(plan_dir) is None


def test_read_review_returns_none_when_a_field_is_missing(plan_dir: Path) -> None:
    """旁路记录缺字段 → None。"""
    (plan_dir / FAILURE_REVIEW_FILENAME).write_text(
        '{"decision_id": "ab12", "problem": "坏了"}', encoding="utf-8"
    )

    assert read_review(plan_dir) is None


# ---------------------------------------------------------------------------
# The question
# ---------------------------------------------------------------------------


def test_build_question_prefixes_the_kind_and_appends_the_suggestion() -> None:
    """问题文本 = '[failure_review] ' + problem '\\n建议：' + suggestion。

    schema 里没有 ``kind`` 字段，所以「这是一条失败通告」只能靠前缀
    标注；``kind`` 本身由决策的 ``source`` 字段承载。
    """
    assert build_question("验证失败：登录接口 500", "建议修复：修复登录接口") == (
        "[failure_review] 验证失败：登录接口 500\n建议：建议修复：修复登录接口"
    )


# ---------------------------------------------------------------------------
# 5. Nothing waits, nothing is settled on the clock
# ---------------------------------------------------------------------------


def test_the_clock_has_nothing_to_settle(
    plan_dir: Path, store: HitlStore
) -> None:
    """两小时后扫过期：失败复盘没有任何东西可结算。

    这是本轮要修的那条回归的另一半：决策按计划的默认配置建成 ``auto`` +
    1800 秒，于是 30 分钟后 ``expire_due`` 把它结算成 ``defaulted``
    （``answered_by`` 为空、答案是 ``ack``）—— 系统替操作者回答了一个
    要求人工确认的问题，等待行也就没了。

    **负控在同一个用例里。** 同一个 ``plan_dir`` 上直接建一条普通 auto
    决策（带 ``default_option``），同一条扫描必须仍然把它结算成
    ``defaulted``。否则「失败通告没有被结算」可能只是因为扫描根本没跑
    或者被短路了。
    """
    record_id = announce_failure(PLAN_ID, plan_dir=plan_dir, round=1)
    created = datetime.fromisoformat(read_review(plan_dir)["created_at"])

    moved = expire_due(now=created + timedelta(hours=2), store=store)

    assert moved == 0, "the sweep settled a decision nobody had answered"
    assert read_review(plan_dir)["record_id"] == record_id
    assert _review_decisions(store) == []

    # 负控：同一条扫描机，跑得动。
    control = create_decision(
        _control_request(),
        plan_dir,
        store=store,
        settle_unrouted=False,
    )

    moved = expire_due(now=created + timedelta(hours=4), store=store)

    assert moved == 1, "the sweep stopped settling anything"
    control_row = store.get(control.decision_id)
    assert control_row is not None
    assert control_row.status == DecisionStatus.DEFAULTED.value, control_row.status
    assert _review_decisions(store) == [], (
        "the sweep touched the failure review"
    )


def test_require_answer_is_opt_in(plan_dir: Path, store: HitlStore) -> None:
    """其余调用方不受影响：普通决策仍然是 auto + 计划配置的 timeout。

    ``require_answer`` 是显式 opt-in：不传它的调用方看到的和以前
    逐字一样 —— 计划的配置仍然决定 mode 与 timeout。
    """
    decision = create_decision(
        _control_request(),
        plan_dir,
        store=store,
        settle_unrouted=False,
    )

    assert decision.mode == DecisionMode.AUTO.value, decision.mode
    assert decision.timeout_sec == 1800, decision.timeout_sec
    assert decision.deadline_at is not None, decision.deadline_at


def test_require_answer_overrides_the_plan_configuration(
    plan_dir: Path, store: HitlStore
) -> None:
    """``require_answer=True`` → strict + 没有 deadline。

    哪怕计划的配置写着 ``auto`` / 1800：这道题等的是一个人，不是一个
    兜底答案。
    """
    decision = create_decision(
        _control_request("require_answer_test"),
        plan_dir,
        store=store,
        settle_unrouted=False,
        require_answer=True,
    )

    assert decision.mode == DecisionMode.STRICT.value, decision.mode
    assert decision.timeout_sec is None, decision.timeout_sec
    assert decision.deadline_at is None, decision.deadline_at
