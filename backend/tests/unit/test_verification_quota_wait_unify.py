"""2026-12-12: the verification side waits for quota the way the executor does.

Background
----------
The executor has had a complete "the provider ran out of budget" answer for a
long time: it waits out the capacity window, writes a ``waiting_for_quota``
marker, does **not** fail the task, and the plan is resumed later under the
same round (``agent._stop_reason_for_quota_wait`` +
``quota_resume.resume_execution``).

The verification side had no such answer.  Its two LLM error paths retried
three times and then raised a plain ``coding_tool.ApiError``, which
``verification_loop``'s catch-all recorded as ``post_repair_verification_crashed``
— a TERMINAL failure.  A five-hour quota window therefore read as "your plan
is broken".

The vendor's wording made it worse: the refusal said
``402 insufficient balance``, and that wording is the old "the balance is
gone, somebody has to top it up" reading.  The live quota reading says
otherwise — ``exhausted_tier='five_hour'`` with a ``resets_at`` — so the
reading is the authority and the prose is not.

What is pinned here
-------------------
1. **Fault injection** — every provider on the chain answers with a capacity
   402 and the reading says ``five_hour``: the verification round is PARKED
   as ``waiting_for_quota``, the round number and the verdicts it already
   collected are kept, and **no** crash/failed verdict is written.
2. **The classification comes from the reading** — the wait length is the
   time left on the window, and the vendor's "insufficient balance" never
   turns into ``manual_topup``.
3. **An unreadable reading** gets the conservative default cooldown and does
   NOT claim that a person has to act; the default is a configurable
   constant (``PDT_QUOTA_UNREADABLE_COOLDOWN_SEC``), not a magic number.
4. **The resume** — once the window reopens, ``quota_resume.resume_verification``
   continues the parked round **under the same round number**.
5. **The negative control** — a crash that is NOT about quota still ends the
   round as ``failed``.  The quota arm must not swallow it.
6. **The negative control for the fix itself** — with the fix's decision
   point neutralised (the agent no longer raises the typed signal), the very
   same fault injection lands on ``post_repair_verification_crashed`` again.
   That is what proves the park is load-bearing and not a coincidence.

Hermeticity
-----------
Everything lives inside ``tmp_path``: the plan directory, the state database
and the runtime snapshot.  Nothing here touches the operator's own
``state.db``, and no provider is contacted — the fault is injected at the
tool's own boundary.
"""

from __future__ import annotations

import json
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Dict, List
from unittest.mock import MagicMock

import pytest

_BACKEND_DIR = Path(__file__).resolve().parent.parent
if str(_BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(_BACKEND_DIR))

import coding_tool  # noqa: E402
import quota_resume  # noqa: E402
import server as server_mod  # noqa: E402
import verification_agent as va  # noqa: E402
import verification_loop  # noqa: E402
from capacity_wait import (  # noqa: E402
    WAIT_MANUAL_TOPUP,
    WAIT_UNKNOWN,
    WAIT_WINDOW,
    QuotaWaitExhausted,
    capacity_wait_budget_sec,
    quota_unreadable_cooldown_sec,
)
from coding_tool import ApiError  # noqa: E402
from plan_status import QUOTA_WAIT_PHASE  # noqa: E402
from provider_order import SHAPE_ROLLING, SHAPE_UNREADABLE, ProviderQuota  # noqa: E402


#: The provider the fault is injected on.
PROVIDER = "MiniMax Token Plan Huawei"

#: The refusal the provider answers with — the vendor's own wording.
#:
#: "insufficient balance" is the OLD reading ("the balance is gone, somebody
#: has to top it up").  The reading below contradicts it, and the reading
#: wins.
CAPACITY_402_TEXT = "API Error: 402 insufficient balance (1008)"

#: The plan this file parks.
PLAN_ID = "20261212-verification-quota-wait-unify"

#: The round the seeded plan is on.
ROUND_N = 2

#: The verdict the seeded round had already collected — the park must not
#: touch it (a parked round resumes with its verdicts intact).
SEEDED_VERDICTS = [{"vp_id": "VP-001", "verdict": "fail"}]

#: The results envelope the seeded round had already written.
SEEDED_RESULTS = {"pytest_summary": "1 failed"}

#: The terminal reason the verification side used to write when the round's
#: LLM call blew up.  The park must replace it.
OLD_CRASH_REASON = "post_repair_verification_crashed"

#: The round the post-repair callback is on when it re-enters
#: verification.  It is the round AFTER the one that scheduled the repair:
#: the executor finished round N, so the verification that follows it is
#: round N+1.  The park keeps whatever round the callback was running — it
#: neither invents one nor resets it.
REENTERED_ROUND_N = ROUND_N + 1


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _exhausted_window_reading(seconds_ahead: float = 900.0) -> ProviderQuota:
    """The reading of a provider whose FIVE-HOUR window ran out.

    This is the shape the product actually produced on 2026-12-12:
    ``remaining_pct=0.0``, ``exhausted=True``, ``exhausted_tier='five_hour'``
    and a ``resets_at``.  It is a WINDOW — it comes back on a timer — and
    it is emphatically NOT a balance a person has to top up.
    """
    return ProviderQuota(
        provider=PROVIDER,
        shape=SHAPE_ROLLING,
        remaining_pct=0.0,
        exhausted=True,
        exhausted_tier="five_hour",
        exhausted_resets_at=(
            datetime.now(timezone.utc) + timedelta(seconds=seconds_ahead)
        ),
    )


def _unreadable_reading() -> ProviderQuota:
    """A reading that could not be read at all."""
    return ProviderQuota(
        provider=PROVIDER,
        shape=SHAPE_UNREADABLE,
        remaining_pct=None,
        exhausted=False,
        unreadable=True,
    )


def _seed_plan(db_path: Path, plan_id: str) -> None:
    """Seed a plan that is mid-verification: a running round, a verdict."""
    from state_machine.db.connection import open as open_db
    from state_machine.db.schema import migrate
    from state_machine.repositories.routing_repository import RoutingRepository
    from state_machine.repositories.verification_repository import (
        VerificationRepository,
    )

    conn = open_db(str(db_path))
    try:
        migrate(conn)
        RoutingRepository(conn).insert(plan_id, "verification_running")
        VerificationRepository(conn).insert(
            plan_id,
            "running",
            round=ROUND_N,
            max_rounds=3,
            verdicts=SEEDED_VERDICTS,
            results=SEEDED_RESULTS,
        )
    finally:
        conn.close()


def _verification_row(db_path: Path, plan_id: str) -> Dict[str, Any]:
    """The plan's own verification row, as the database sees it."""
    from state_machine.db.connection import open as open_db
    from state_machine.repositories.verification_repository import (
        VerificationRepository,
    )

    conn = open_db(str(db_path))
    try:
        repo = VerificationRepository(conn)
        row = repo.current(plan_id)
        # 裁决账本搬到 ``plan_verdict_ledger`` 之后，这一列不再存历史；
        # 断言要看的是"这一轮收过的裁决"，所以从账本取回完整历史。
        if row is not None:
            row["verdicts"] = repo.verdicts(plan_id)
    finally:
        conn.close()
    assert row is not None, "the plan's verification row must still be there"
    return row


@pytest.fixture
def plan_env(tmp_path, monkeypatch):
    """A plan that is mid-verification, inside the test's own tree."""
    plans_root = tmp_path / "plans"
    plans_root.mkdir()
    db_path = tmp_path / "state.db"
    plan_dir = plans_root / PLAN_ID
    plan_dir.mkdir()
    project_dir = tmp_path / "project"
    project_dir.mkdir()
    monkeypatch.setattr(server_mod, "PLANS_DIR", plans_root)
    monkeypatch.setattr(
        server_mod, "_state_db_path", lambda *a, **k: str(db_path),
    )
    monkeypatch.setattr(
        server_mod, "_plan_dir", lambda pid: plans_root / pid,
    )
    _seed_plan(db_path, PLAN_ID)
    server_mod._verification_state.pop(PLAN_ID, None)
    server_mod._verification_legacy_state.pop(PLAN_ID, None)
    server_mod._verification_locks.pop(PLAN_ID, None)

    yield {
        "plan_dir": plan_dir,
        "project_dir": project_dir,
        "db_path": db_path,
        "plans_root": plans_root,
    }

    server_mod._verification_state.pop(PLAN_ID, None)
    server_mod._verification_legacy_state.pop(PLAN_ID, None)
    server_mod._verification_locks.pop(PLAN_ID, None)


def _agent_for(plan_dir: Path, project_dir: Path, tool: Any) -> Any:
    """A ``VerificationAgent`` wired to a stand-in coding tool.

    Only the tool is a stand-in: the agent itself, the LLM call and the
    error handling around it are the production ones.
    """
    return va.VerificationAgent(
        plan_dir=plan_dir,
        project_dir=project_dir,
        coding_tool=tool,
    )


def _capacity_tool() -> MagicMock:
    """A coding tool whose every LLM call is refused with a capacity 402."""
    tool = MagicMock()
    tool.current_call_provider = PROVIDER
    tool.query_json.side_effect = ApiError(CAPACITY_402_TEXT, status="402")
    return tool


def _quota_map(reading: ProviderQuota) -> Dict[str, ProviderQuota]:
    return {reading.provider: reading}


def _install_reading(monkeypatch, reading: ProviderQuota) -> None:
    """Point the live quota reader at ``reading``."""
    import provider_order

    monkeypatch.setattr(
        provider_order,
        "load_provider_quota_map",
        lambda *a, **k: _quota_map(reading),
    )


def _real_signal(reading: ProviderQuota) -> QuotaWaitExhausted:
    """The signal the production classifier produces for the fault.

    It is built by the SHARED classifier
    (:func:`coding_tool.quota_exhaustion_signal`) from the real refusal and
    the real reading — not hand-written — so the test cannot drift away
    from what the product actually raises.
    """
    signal = coding_tool.quota_exhaustion_signal(
        ApiError(CAPACITY_402_TEXT, status="402"),
        providers=[PROVIDER],
        quota_map=_quota_map(reading),
    )
    assert signal is not None, (
        "the shared classifier must recognise a capacity 402 as a quota "
        "exhaustion — this is the signal the round parks on"
    )
    return signal


# ---------------------------------------------------------------------------
# 1. The agent turns the refusal into the typed signal
# ---------------------------------------------------------------------------


def test_agent_raises_the_typed_signal_instead_of_retrying(
    plan_env, monkeypatch,
):
    """A capacity refusal is a SIGNAL, not three attempts and a plain error.

    The agent used to spend its whole retry budget on a prompt nobody can
    serve and then raise a plain ``ApiError`` — which the caller could not
    tell apart from "the model refused the request".  The typed signal says
    "the chain is out of budget" and carries the kind of wait and its
    length.
    """
    reading = _exhausted_window_reading(seconds_ahead=900.0)
    _install_reading(monkeypatch, reading)
    tool = _capacity_tool()
    agent = _agent_for(plan_env["plan_dir"], plan_env["project_dir"], tool)

    with pytest.raises(QuotaWaitExhausted) as excinfo:
        agent.generate_verification_report(
            execution_results={"verification_points": [], "execution_results": []},
        )

    signal = excinfo.value
    assert signal.kind == WAIT_WINDOW, (
        "the reading says a five-hour window ran out — that is a window, "
        f"not something else (kind={signal.kind!r})"
    )
    assert signal.needs_manual_topup is False, (
        "the vendor's 'insufficient balance' must NOT decide the kind — "
        "the reading says a window, and a window comes back by itself"
    )
    assert 0 < signal.wait_sec <= 900.0, (
        "the wait length is the time left on the window the reading names "
        f"(got {signal.wait_sec!r})"
    )
    assert tool.query_json.call_count == 1, (
        "a chain that is out of budget must not spend the retry budget on "
        f"a prompt nobody can serve (calls={tool.query_json.call_count})"
    )


def test_vendor_wording_alone_never_claims_a_manual_topup(
    plan_env, monkeypatch,
):
    """With NO reading at all, the refusal is still not a hard cap.

    The old wording ("insufficient balance") was the product's way of
    saying "somebody has to top the balance up".  The reading is the
    authority, and no reading says nothing — so the answer is the
    conservative default and NOBODY is paged.
    """
    _install_reading(monkeypatch, ProviderQuota(provider=PROVIDER))
    tool = _capacity_tool()
    agent = _agent_for(plan_env["plan_dir"], plan_env["project_dir"], tool)

    with pytest.raises(QuotaWaitExhausted) as excinfo:
        agent.generate_verification_report(
            execution_results={"verification_points": [], "execution_results": []},
        )

    signal = excinfo.value
    assert signal.needs_manual_topup is False, (
        "a refusal with no reading must never claim that a person has to "
        "act — 'we cannot tell' is not 'somebody has to top it up'"
    )
    assert signal.kind == WAIT_UNKNOWN, (
        f"expected the unknown kind, got {signal.kind!r}"
    )


def test_unreadable_reading_uses_the_conservative_default(
    plan_env, monkeypatch,
):
    """An unreadable reading gets the CONSERVATIVE default, not a guess.

    The default is a configurable constant
    (``PDT_QUOTA_UNREADABLE_COOLDOWN_SEC``) and it is the same figure the
    rest of the quota machinery waits by default — not a magic number
    spelled out at the call site.
    """
    _install_reading(monkeypatch, _unreadable_reading())
    tool = _capacity_tool()
    agent = _agent_for(plan_env["plan_dir"], plan_env["project_dir"], tool)

    with pytest.raises(QuotaWaitExhausted) as excinfo:
        agent.generate_verification_report(
            execution_results={"verification_points": [], "execution_results": []},
        )

    signal = excinfo.value
    assert signal.kind == WAIT_UNKNOWN, (
        f"an unreadable reading is not a verdict (kind={signal.kind!r})"
    )
    assert signal.needs_manual_topup is False, (
        "an unreadable reading must not page anybody"
    )
    assert signal.wait_sec == pytest.approx(
        quota_unreadable_cooldown_sec(), abs=0.5,
    ), (
        "the unreadable reading waits the conservative default "
        f"(expected {quota_unreadable_cooldown_sec()!r}, "
        f"got {signal.wait_sec!r})"
    )


def test_the_unreadable_default_is_configurable(monkeypatch):
    """The conservative default is a KNOB, and the knob is obeyed."""
    monkeypatch.setenv("PDT_QUOTA_UNREADABLE_COOLDOWN_SEC", "42")
    assert quota_unreadable_cooldown_sec() == pytest.approx(42.0)


def test_the_unreadable_default_defaults_to_the_capacity_default():
    """With no knob set, the default IS the capacity machinery's default."""
    assert quota_unreadable_cooldown_sec() == pytest.approx(
        capacity_wait_budget_sec(), abs=0.5,
    )


# ---------------------------------------------------------------------------
# 2. The round is PARKED, not crashed
# ---------------------------------------------------------------------------


def _write_round_number(
    db_path: Path, plan_id: str, round_n: int, max_rounds: int,
) -> None:
    """Write the round number the way the dispatch writes it.

    2026-12-28（P7/F4）：轮次号由**派发**在预检放行之后写 —— 与主 loop 同
    一条路。真派发写完这一行才去跑那一轮，于是被停驻的那一轮带的是**它自
    己**的轮次号。这个替身要站住这一边。
    """
    from state_machine.db.connection import open as open_db
    from state_machine.repositories.verification_repository import (
        VerificationRepository,
    )

    conn = open_db(str(db_path))
    try:
        VerificationRepository(conn).init_round(
            plan_id, round_n=round_n, max_rounds=max_rounds,
        )
    finally:
        conn.close()


def _run_post_repair_callback(plan_env, monkeypatch, signal) -> MagicMock:
    """Drive the post-repair callback with the round raising ``signal``.

    The callback is the production entry
    (:func:`verification_loop._make_repair_on_complete`); only the round
    DISPATCH is replaced, by the failure the fault injection produces.
    """
    terminal = MagicMock()
    monkeypatch.setattr(
        server_mod, "_record_verification_terminal", terminal,
    )

    def _boom(
        _pid: str, _plan_dir: Path, _orch: Any, round_number: int,
        init_round: bool = False, max_rounds: int = 0, **_kwargs: Any,
    ):
        if init_round:
            _write_round_number(
                plan_env["db_path"], PLAN_ID, round_number, max_rounds,
            )
        raise signal

    monkeypatch.setattr(
        verification_loop, "_dispatch_verification_round", _boom,
    )

    callback = verification_loop._make_repair_on_complete(
        PLAN_ID, plan_env["project_dir"],
    )
    callback(0)
    return terminal


def test_quota_exhaustion_parks_the_verification_round(plan_env, monkeypatch):
    """The fault injection PARKS the round — it does not fail it.

    Every provider on the chain refused with a capacity 402 and the
    reading says the five-hour window ran out.  The round must be parked
    under ``waiting_for_quota`` — the same word the execution side parks
    under — with its round number and the verdicts it already collected
    intact, and with NO crash verdict written.
    """
    reading = _exhausted_window_reading(seconds_ahead=900.0)
    signal = _real_signal(reading)

    terminal = _run_post_repair_callback(plan_env, monkeypatch, signal)

    crash_calls = [
        call for call in terminal.call_args_list
        if OLD_CRASH_REASON in call.args
    ]
    assert crash_calls == [], (
        "a quota exhaustion must not be recorded as a crash — that is the "
        f"verdict that turned a five-hour window into a failed plan "
        f"({terminal.call_args_list!r})"
    )

    row = _verification_row(plan_env["db_path"], PLAN_ID)
    assert row["verification_status"] == QUOTA_WAIT_PHASE, (
        "the round must be parked under the same word the execution side "
        f"parks under (got {row['verification_status']!r})"
    )
    assert row["verification_stop_reason"] == QUOTA_WAIT_PHASE
    assert row["round"] == REENTERED_ROUND_N, (
        "the park must not move the round — the round the callback was "
        f"running resumes in place (expected {REENTERED_ROUND_N!r}, "
        f"got {row['round']!r})"
    )
    assert row["verdicts"] == SEEDED_VERDICTS, (
        "the verdicts the round already collected must survive the park"
    )

    snapshot = json.loads(
        (plan_env["plan_dir"] / ".verification_runtime.json").read_text(
            encoding="utf-8",
        )
    )
    assert snapshot["verification_status"] == QUOTA_WAIT_PHASE
    assert snapshot["ended_at"] is None, (
        "a parked round is not over — it must not carry an end time"
    )


def test_a_real_crash_is_still_a_failure(plan_env, monkeypatch):
    """The quota arm must not swallow a crash that is NOT about quota.

    This is the negative control of the whole change: a round whose
    LLM call blew up for a reason that has nothing to do with the
    provider's budget still ends as ``failed``, exactly as before.
    """
    terminal = MagicMock()
    monkeypatch.setattr(
        server_mod, "_record_verification_terminal", terminal,
    )

    def _boom(*args, **kwargs):
        raise RuntimeError("the judgment call blew up for no quota reason")

    monkeypatch.setattr(
        verification_loop, "_dispatch_verification_round", _boom,
    )

    callback = verification_loop._make_repair_on_complete(
        PLAN_ID, plan_env["project_dir"],
    )
    callback(0)

    assert terminal.call_count >= 1, (
        "a genuine crash must still write a terminal verdict "
        f"(calls={terminal.call_args_list!r})"
    )
    reasons = [
        call.args[2] for call in terminal.call_args_list if len(call.args) > 2
    ]
    assert OLD_CRASH_REASON in reasons, (
        "the genuine crash must keep its own reason — the quota arm may "
        f"not take it over (reasons={reasons!r})"
    )

    row = _verification_row(plan_env["db_path"], PLAN_ID)
    assert row["verification_status"] != QUOTA_WAIT_PHASE, (
        "a crash that is not about quota must not park the round"
    )


def test_the_park_is_what_the_fix_buys(plan_env, monkeypatch):
    """NEGATIVE CONTROL — with the fix neutralised, the crash verdict returns.

    The fix has ONE decision point on the agent side: the refusal is
    turned into the typed signal.  Neutralise it (the agent raises the
    plain ``ApiError`` again) and the very same fault injection must land
    on ``post_repair_verification_crashed`` — the behaviour the fix
    replaced.

    This is what makes the park load-bearing: without the typed signal
    there is nothing for the loop to recognise, and the crash verdict is
    back.
    """
    reading = _exhausted_window_reading(seconds_ahead=900.0)
    _install_reading(monkeypatch, reading)

    # The fix's decision point, switched off: the agent no longer raises
    # the typed signal, so the plain ApiError travels up as it used to.
    monkeypatch.setattr(
        va.VerificationAgent,
        "_quota_exhaustion_signal",
        lambda self, exc: None,
    )

    terminal = MagicMock()
    monkeypatch.setattr(
        server_mod, "_record_verification_terminal", terminal,
    )

    def _boom(*args, **kwargs):
        raise ApiError(CAPACITY_402_TEXT, status="402")

    monkeypatch.setattr(
        verification_loop, "_dispatch_verification_round", _boom,
    )

    callback = verification_loop._make_repair_on_complete(
        PLAN_ID, plan_env["project_dir"],
    )
    callback(0)

    reasons = [
        call.args[2] for call in terminal.call_args_list if len(call.args) > 2
    ]
    assert OLD_CRASH_REASON in reasons, (
        "without the typed signal the crash verdict is back — that is the "
        "behaviour the fix replaced, and it is what proves the park is "
        f"load-bearing (reasons={reasons!r})"
    )

    row = _verification_row(plan_env["db_path"], PLAN_ID)
    assert row["verification_status"] != QUOTA_WAIT_PHASE, (
        "without the typed signal the round is not parked — it is crashed"
    )


# ---------------------------------------------------------------------------
# 3. The resume continues the same round
# ---------------------------------------------------------------------------


def test_the_parked_round_resumes_under_the_same_round(plan_env, monkeypatch):
    """Once the window reopens, the SAME round is continued.

    The park is not a verdict and the round is not over: the resume picks
    it up in place, under its own number, with the verdicts it already
    collected.  A resume that started a NEW round would throw the work
    away.
    """
    reading = _exhausted_window_reading(seconds_ahead=900.0)
    signal = _real_signal(reading)
    _run_post_repair_callback(plan_env, monkeypatch, signal)

    row = _verification_row(plan_env["db_path"], PLAN_ID)

    # The window reopens: the reading now says the provider has budget.
    reopened = ProviderQuota(
        provider=PROVIDER,
        shape=SHAPE_ROLLING,
        remaining_pct=80.0,
        exhausted=False,
    )
    assert quota_resume.quota_recovered(_quota_map(reopened)) is True, (
        "an open window is a recovery — that is what the sweep asks"
    )

    # The parked plan is selected WITH ITS ROUND.
    parked = quota_resume.select_parked_plans(verification_rows=[row])
    assert len(parked) == 1, (
        f"the parked plan must be selectable (got {parked!r})"
    )
    plan = parked[0]
    assert plan.kind == quota_resume.KIND_VERIFICATION
    assert plan.round == REENTERED_ROUND_N, (
        "the parked plan carries the round it stopped at — the resume "
        f"continues THAT round (got {plan.round!r})"
    )

    started: List[str] = []

    def _starter(plan_id: str):
        started.append(plan_id)
        return {"status": "started"}

    assert quota_resume.resume_verification(plan, starter=_starter) is True
    assert started == [PLAN_ID], (
        f"the resume must start the parked plan exactly once (got {started!r})"
    )

    # The round is still the same round — the resume did not roll it.
    after = _verification_row(plan_env["db_path"], PLAN_ID)
    assert after["round"] == REENTERED_ROUND_N, (
        "the resume continues the round in place — it does not start a new "
        f"one (got {after['round']!r})"
    )
    assert after["verdicts"] == SEEDED_VERDICTS, (
        "the verdicts the parked round collected must survive the resume"
    )
