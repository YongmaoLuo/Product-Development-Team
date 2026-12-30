"""The ``retry_more`` answer reaches the ledger (2026-12-30).

What happened
=============

The infra terminal question offers three ways out
(``verification.repair_coverage.INFRA_TERMINAL_OPTIONS``): try the point
again (``retry_more``), stop asking about it (``skip_this_vp``), leave it
for now (``defer``).  ``retry_more`` is also the option the question
falls back to when nobody answers.

That answer used to go **nowhere**.  The options and the default were
written down in one module and read in no other: nothing looked at the
settled decisions, so the cross-round ledger stayed exhausted, the next
round marked the same points again, asked the same questions again and
got the same default again.  The plan asked a question whose answer it
had already been given, round after round.

What this file pins
===================

* a settled ``retry_more`` for this round gives that point its budget
  back — the ledger's attempts are gone, the point is not exhausted,
  and its provider exclusion set is empty;
* a ``defaulted`` decision (the clock fell back to the default on a
  human's behalf) counts exactly like an answered one;
* ``skip_this_vp`` and ``defer`` leave the ledger alone — they are
  answers about the *question*, not about the budget;
* a decision left behind by an **earlier attempt that shared the round
  number** does not clear a fresh ledger;
* nothing in this path can take a round down: a broken ledger, a
  decision store that cannot be read, and a plan directory that has gone
  away are all survivable.
"""

from __future__ import annotations

import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Optional

import pytest

_BACKEND_DIR = Path(__file__).resolve().parent.parent.parent
if str(_BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(_BACKEND_DIR))

import server  # noqa: E402,F401  (the loop imports it)
import verification_loop  # noqa: E402
from hitl.models import DecisionRequest  # noqa: E402
from hitl.service import answer_decision, create_decision, expire_due  # noqa: E402
from verification.infra_retry import LEDGER_FILENAME, InfraRetryLedger  # noqa: E402


#: The round the questions in this file belong to.
ROUND = 3

#: The point the questions are about.
VP_ID = "VP-006"

#: When this round started — **local** time, because the round's log file
#: name carries a local stamp.
ROUND_START = datetime(2026, 12, 30, 17, 0, 0)

#: The three options the infra terminal question offers.
INFRA_TERMINAL_OPTIONS = ("retry_more", "skip_this_vp", "defer")


# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------


@pytest.fixture(autouse=True)
def state_db(tmp_path, monkeypatch):
    """Point plan-state persistence at a hermetic per-test SQLite file."""
    db = tmp_path / "state.db"
    monkeypatch.setenv("PDT_STATE_DB_PATH", str(db))
    return db


@pytest.fixture
def plan_dir(tmp_path) -> Path:
    """A plan directory that carries this round's own log file."""
    directory = tmp_path / "plans" / "test-plan"
    (directory / "logs").mkdir(parents=True)
    _write_round_log(directory, ROUND, ROUND_START)
    return directory


def _write_round_log(plan_dir: Path, round_number: int, when: datetime) -> Path:
    """The round's own log file — the anchor for "this round started"."""
    logs = plan_dir / "logs"
    logs.mkdir(parents=True, exist_ok=True)
    stamp = when.strftime("%Y%m%d_%H%M%S")
    path = logs / "verification_{0}_{1}.log".format(round_number, stamp)
    path.write_text('{"event": "round_start"}\n', encoding="utf-8")
    return path


def _utc_of(local_moment: datetime) -> datetime:
    """The same moment, as the aware UTC a decision is stamped with."""
    return local_moment.astimezone(timezone.utc)


def _ask(
    plan_dir: Path,
    *,
    answer: Optional[str] = None,
    default: bool = False,
    created_at: Optional[datetime] = None,
    round_number: int = ROUND,
    vp_id: str = VP_ID,
    failure_class: str = "infra",
    source: str = "verification",
) -> str:
    """Ask the infra terminal question and settle it the way it was asked.

    ``answer`` settles it with a human's answer; ``default`` lets the
    clock fall back to the question's own default option.
    """
    request = DecisionRequest(
        plan_id=plan_dir.name,
        source=source,
        vp_id=vp_id,
        failure_class=failure_class,
        round=round_number,
        question="the environment never let {0} be judged".format(vp_id),
        options=list(INFRA_TERMINAL_OPTIONS),
        default_option="retry_more",
        mode="auto",
        timeout_sec=1800,
    )
    created = created_at or (_utc_of(ROUND_START) + timedelta(minutes=5))
    decision = create_decision(
        request, plan_dir, now=created, settle_unrouted=False,
    )
    if answer is not None:
        status, code = answer_decision(
            decision.decision_id, answer, plan_id=plan_dir.name,
        )
        assert status == "answered", (status, code)
    elif default:
        moved = expire_due(created + timedelta(seconds=1801))
        assert moved == 1, moved
    return decision.decision_id


def _book_exhausted_budget(plan_dir: Path, vp_id: str = VP_ID) -> InfraRetryLedger:
    """Spend the point's whole cross-round budget."""
    ledger = InfraRetryLedger(plan_dir)
    for round_number in (1, 2, 3):
        ledger.record_attempt(
            vp_id, round_number, provider="vendor-a-pro",
            reason_code="coding_tool_call_failed",
        )
    assert ledger.is_exhausted(vp_id) is True
    return ledger


def _apply(plan_dir: Path, round_number: int = ROUND):
    """The production helper, called the way the loop calls it."""
    return verification_loop._apply_infra_retry_more_answers(
        plan_dir.name, plan_dir, round_number,
    )


# ---------------------------------------------------------------------------
# 1. 答案落到账本上
# ---------------------------------------------------------------------------


def test_a_settled_retry_more_gives_the_budget_back(plan_dir):
    """人回答了「再试一轮」→ 这个点的预算回到账本里。

    这是这个接线存在的全部理由：``retry_more`` 的意思是「这个点再来
    一次」，而在账本上「再来一次」就是把预算还回去。
    """
    ledger = _book_exhausted_budget(plan_dir)
    _ask(plan_dir, answer="retry_more")

    assert _apply(plan_dir) == [VP_ID]

    assert ledger.attempts(VP_ID) == []
    assert ledger.is_exhausted(VP_ID) is False
    assert ledger.excluded_providers(VP_ID) == []


def test_a_defaulted_retry_more_gives_the_budget_back(plan_dir):
    """没人回答、时钟落到默认答案 → 同样算一个答案。

    现场就是这样：三个问题三十分钟没人答，全部落到 ``retry_more``，
    然后账本一动不动，下一轮原样再来一遍。
    """
    ledger = _book_exhausted_budget(plan_dir)
    _ask(plan_dir, default=True)

    assert _apply(plan_dir) == [VP_ID]

    assert ledger.attempts(VP_ID) == []
    assert ledger.is_exhausted(VP_ID) is False


def test_only_the_named_point_is_cleared(plan_dir):
    """一个点拿到预算，不连累另一个点 —— 账本是按 VP 记的。"""
    ledger = _book_exhausted_budget(plan_dir, "VP-006")
    ledger.record_attempt("VP-007", 1, provider="vendor-b-pro")
    ledger.record_attempt("VP-007", 2, provider="vendor-b-pro")
    ledger.record_attempt("VP-007", 3, provider="vendor-b-pro")
    _ask(plan_dir, answer="retry_more")

    assert _apply(plan_dir) == [VP_ID]

    assert ledger.attempts("VP-006") == []
    assert len(ledger.attempts("VP-007")) == 3
    assert ledger.is_exhausted("VP-007") is True


# ---------------------------------------------------------------------------
# 2. 别的答案不动账本
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("answer", ["skip_this_vp", "defer"])
def test_the_other_answers_leave_the_ledger_alone(plan_dir, answer):
    """``skip_this_vp`` 与 ``defer`` 不动账本。

    这两个答案是关于**问题**的（别再问这个点 / 暂且搁置），不是关于
    预算的。预算是账本自己的事，只有「再试一轮」才动它。
    """
    ledger = _book_exhausted_budget(plan_dir)
    _ask(plan_dir, answer=answer)

    assert _apply(plan_dir) == []

    assert len(ledger.attempts(VP_ID)) == 3
    assert ledger.is_exhausted(VP_ID) is True


def test_a_pending_question_does_not_clear_the_ledger(plan_dir):
    """还没人回答的问题不动账本 —— 答案还没有。"""
    ledger = _book_exhausted_budget(plan_dir)
    _ask(plan_dir)

    assert _apply(plan_dir) == []

    assert len(ledger.attempts(VP_ID)) == 3
    assert ledger.is_exhausted(VP_ID) is True


def test_a_decision_about_another_round_does_not_clear(plan_dir):
    """别的轮次的问题不动这一轮的账本。"""
    ledger = _book_exhausted_budget(plan_dir)
    _ask(plan_dir, answer="retry_more", round_number=ROUND + 1)

    assert _apply(plan_dir) == []

    assert len(ledger.attempts(VP_ID)) == 3


def test_a_decision_that_is_not_about_infra_does_not_clear(plan_dir):
    """不是环境失败的问题不动 infra 的账本。"""
    ledger = _book_exhausted_budget(plan_dir)
    _ask(plan_dir, answer="retry_more", failure_class="deliverable_defect")

    assert _apply(plan_dir) == []

    assert len(ledger.attempts(VP_ID)) == 3


def test_a_decision_from_another_source_does_not_clear(plan_dir):
    """不是验证侧提的问题不动验证侧的账本。"""
    ledger = _book_exhausted_budget(plan_dir)
    _ask(plan_dir, answer="retry_more", source="postprocess_approval")

    assert _apply(plan_dir) == []

    assert len(ledger.attempts(VP_ID)) == 3


# ---------------------------------------------------------------------------
# 3. 上一次尝试留下的决策不清账本
# ---------------------------------------------------------------------------


def test_a_stale_decision_from_an_earlier_attempt_does_not_clear(plan_dir):
    """上一次尝试（同号轮次）留下的决策不清这一轮的账本。

    轮次号不是身份：它可以被交还、可以被重用，所以同一个轮次号可能
    对应两次不同的尝试。判据是**时刻** —— 决策写在这一轮开工之前，
    它就是上一次尝试的，不该动这一轮的账本。
    """
    ledger = _book_exhausted_budget(plan_dir)
    _ask(
        plan_dir,
        answer="retry_more",
        created_at=_utc_of(ROUND_START) - timedelta(days=1),
    )

    assert _apply(plan_dir) == []

    assert len(ledger.attempts(VP_ID)) == 3
    assert ledger.is_exhausted(VP_ID) is True


def test_the_newest_round_log_is_the_anchor(plan_dir):
    """同一个轮次号的旧日志不参与判断 —— 最新的一份才是这一次的。

    轮次号被重用时，目录里可能留着上一次尝试的日志文件。锚点取**最新**
    的那一份。
    """
    _write_round_log(plan_dir, ROUND, ROUND_START - timedelta(days=1))
    ledger = _book_exhausted_budget(plan_dir)
    _ask(
        plan_dir,
        answer="retry_more",
        created_at=_utc_of(ROUND_START) + timedelta(minutes=5),
    )

    assert _apply(plan_dir) == [VP_ID]
    assert ledger.attempts(VP_ID) == []


# ---------------------------------------------------------------------------
# 4. 坏东西不许把一轮带下水
# ---------------------------------------------------------------------------


def test_a_broken_ledger_does_not_raise(plan_dir):
    """账本坏了 → 不抛，账本当成空的。"""
    (plan_dir / LEDGER_FILENAME).write_text("{ not json", encoding="utf-8")
    _ask(plan_dir, answer="retry_more")

    assert _apply(plan_dir) == []


def test_a_missing_ledger_does_not_raise(plan_dir):
    """账本还不存在 → 不抛。"""
    _ask(plan_dir, answer="retry_more")

    assert _apply(plan_dir) == []


def test_a_decision_store_that_cannot_be_read_does_not_raise(plan_dir, monkeypatch):
    """决策读不出来 → 不抛，这一轮照常走。"""

    def _explode(*args: Any, **kwargs: Any):
        raise OSError("the decision store is gone")

    monkeypatch.setattr(
        verification_loop, "list_decisions", _explode,
    )

    assert _apply(plan_dir) == []


def test_a_round_without_its_own_log_does_not_raise(plan_dir):
    """这一轮没有留下自己的日志 → 锚点拿不到 → 保守：不还预算。

    拿不到「这一轮什么时候开始」的时候，唯一安全的做法是不动账本：
    猜一个时刻会让一次比对悄悄变成另一种比对。
    """
    for path in (plan_dir / "logs").glob("verification_*.log"):
        path.unlink()
    ledger = _book_exhausted_budget(plan_dir)
    _ask(plan_dir, answer="retry_more")

    assert _apply(plan_dir) == []

    assert len(ledger.attempts(VP_ID)) == 3
    assert ledger.is_exhausted(VP_ID) is True
