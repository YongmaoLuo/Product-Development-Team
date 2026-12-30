"""2026-12-12 (review round): the quota park has to be REACHABLE in production.

Background
----------
PR #279 gave the verification side the executor's answer to "the provider
ran out of budget": the round is **parked** under ``waiting_for_quota``, its
round number and the verdicts it already collected are kept, and
``quota_resume.resume_verification`` continues that round in place once the
window reopens.

The review that followed found five places where that park could not be
reached at all.  Every one of them is a place where the typed signal
(:class:`capacity_wait.QuotaWaitExhausted`) is turned into something else
**before** the layer that parks gets to see it:

1. **The orchestrator wrote the terminal status first.**  Its catch arm
   called ``plan_state.verification_failed()`` — which writes
   ``verification_status='failed'`` — and ``failed`` is TERMINAL.  The
   repository's non-terminal write (``mark_parked``) refuses a terminal
   row, so the park that came next was a no-op and the row stayed
   ``failed`` forever.
2. **The default production executor is a child process.**  The typed
   signal died in the child, which reported ``FACT_ROUND_FAILED`` and
   exited ``1``; the parent read that as ``status='failed'`` and raised a
   plain ``RuntimeError``.  The ``isinstance`` arms that park the round
   never matched.
3. **The per-VP sub-agent turned the signal into a verdict.**  Its
   catch-all wrote ``Verdict(FAILED, infra)`` — a statement about the
   deliverable, made by a provider that had no room to say anything.
4. **The manual single-round start wrote ``failed``** instead of parking.
5. **The classification looked at one provider.**  ``current_call_provider``
   is ``None`` when the refusal came from the scene gate and a label
   nobody meters when it named a plan — so the reading was ``None`` and
   the answer was the conservative ``WAIT_UNKNOWN``, while the executor's
   chain resolution could say ``manual_topup`` or name the real window.

What is pinned here
-------------------
For each of the five: the fix, a test that walks the **production path**
(no monkeypatching of the layer under test), and a **negative control** —
with the fix's own decision point neutralised, the very same fault
injection has to land on the old behaviour again.  A test that cannot go
red proves nothing.

Hermeticity
-----------
Everything lives inside ``tmp_path``: the plan directory, the state
database and the runtime snapshot.  The operator's own ``state.db`` is
never touched — the tests point ``PDT_STATE_DB_PATH`` at their own file.
No provider is contacted: the fault is injected at the tool's own
boundary.
"""

from __future__ import annotations

import json
import os
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional

import pytest

_BACKEND_DIR = Path(__file__).resolve().parent.parent
if str(_BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(_BACKEND_DIR))

import coding_tool  # noqa: E402
import provider_routing  # noqa: E402
import server as server_mod  # noqa: E402
import verification_agent as va  # noqa: E402
import verification_loop  # noqa: E402
import verification_worker  # noqa: E402
from capacity_wait import (  # noqa: E402
    WAIT_MANUAL_TOPUP,
    WAIT_WINDOW,
    QuotaWaitExhausted,
)
from coding_tool import ApiError  # noqa: E402
from plan_status import QUOTA_WAIT_PHASE  # noqa: E402
from provider_order import SHAPE_ROLLING, ProviderQuota  # noqa: E402


#: The provider the fault is injected on.
PROVIDER = "MiniMax Token Plan Huawei"

#: The refusal the provider answers with — the vendor's own wording.
#:
#: "insufficient balance" is the OLD reading ("the balance is gone, somebody
#: has to top it up").  The reading below contradicts it, and the reading
#: wins.
CAPACITY_402_TEXT = "API Error: 402 insufficient balance (1008)"

#: The plan this file drives.
PLAN_ID = "20261212-verification-quota-wait-reachability"

#: The round the seeded plan is on.
ROUND_N = 2

#: The verdict the seeded round had already collected — the park must not
#: touch it (a parked round resumes with its verdicts intact).
SEEDED_VERDICTS = [{"vp_id": "VP-001", "verdict": "fail"}]

#: The results envelope the seeded round had already written.
SEEDED_RESULTS = {"pytest_summary": "1 failed"}


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _exhausted_window_reading(
    provider: str = PROVIDER, seconds_ahead: float = 900.0,
) -> ProviderQuota:
    """The reading of a provider whose FIVE-HOUR window ran out.

    This is the shape the product actually produced on 2026-12-12:
    ``remaining_pct=0.0``, ``exhausted=True``, ``exhausted_tier='five_hour'``
    and a ``resets_at``.  It is a WINDOW — it comes back on a timer — and it
    is emphatically NOT a balance a person has to top up.
    """
    return ProviderQuota(
        provider=provider,
        shape=SHAPE_ROLLING,
        remaining_pct=0.0,
        exhausted=True,
        exhausted_tier="five_hour",
        exhausted_resets_at=(
            datetime.now(timezone.utc) + timedelta(seconds=seconds_ahead)
        ),
    )


def _hard_cap_reading(provider: str) -> ProviderQuota:
    """The reading of a provider whose BALANCE is gone.

    A tier that is not a gated one is a balance a person has to top up:
    no timer brings it back.  This is the reading that says
    ``manual_topup`` — and it is the reading the chain has to be able to
    reach.
    """
    return ProviderQuota(
        provider=provider,
        shape=SHAPE_ROLLING,
        remaining_pct=0.0,
        exhausted=True,
        exhausted_tier="monthly",
    )


def _install_reading(monkeypatch, reading: ProviderQuota) -> None:
    """Point the live quota reader at ``reading``."""
    import provider_order

    monkeypatch.setattr(
        provider_order,
        "load_provider_quota_map",
        lambda *a, **k: {reading.provider: reading},
    )


def _install_readings(monkeypatch, readings: List[ProviderQuota]) -> None:
    """Point the live quota reader at several readings at once."""
    import provider_order

    mapping = {reading.provider: reading for reading in readings}
    monkeypatch.setattr(
        provider_order,
        "load_provider_quota_map",
        lambda *a, **k: dict(mapping),
    )


def _install_chain(monkeypatch, chain: List[str]) -> None:
    """Point the SHARED chain resolver at ``chain``.

    The resolver is the one the executor uses
    (:func:`provider_routing.provider_chain_for_scene`) and the one the
    verification side uses — so stubbing it here stubs BOTH sides, which
    is what makes "the two sides agree" a testable claim.
    """
    monkeypatch.setattr(
        provider_routing, "provider_chain_for_scene", lambda scene: list(chain),
    )


def _write_plan_state(
    plan_dir: Path,
    phase: str = "executing",
    verification_round: int = 0,
    max_rounds: int = 3,
    status: str = "pending",
) -> None:
    """Bootstrap the plan's legacy state file.

    ``PlanState`` reads this file when the routing row does not exist yet,
    so it is how a plan is picked up before its first real write.
    """
    state = {
        "plan_id": plan_dir.name,
        "current_phase": phase,
        "completed_phases": ["execution"],
        "review_rounds": {"prd": 0, "arch": 0, "test": 0},
        "flags": {},
        "verification": {
            "status": status,
            "round": verification_round,
            "max_rounds": max_rounds,
            "stop_reason": None,
        },
    }
    (plan_dir / "plan_state.json").write_text(
        json.dumps(state), encoding="utf-8",
    )


def _seed_plan(db_path: Path, plan_id: str, plan_dir: Path) -> None:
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
        routing = RoutingRepository(conn)
        routing.insert(plan_id, "verification")
        # The dev-branch plan that is mid-verification: ``execution`` is
        # done, so the phase gate is open and the orchestrator's phase
        # transitions are legal.  (A plan whose gate is closed cannot
        # reach the terminal write at all, so it would not show the bug.)
        routing.write_plan_state(
            plan_id,
            phase="verification",
            completed_phases=["execution"],
            review_rounds={"prd": 0, "arch": 0, "test": 0},
            flags={},
            last_updated=None,
        )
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

    # The state database: the operator's own is never touched.
    monkeypatch.setenv("PDT_STATE_DB_PATH", str(db_path))
    monkeypatch.setattr(server_mod, "PLANS_DIR", plans_root)
    monkeypatch.setattr(
        server_mod, "_state_db_path", lambda *a, **k: str(db_path),
    )
    monkeypatch.setattr(
        server_mod, "_plan_dir", lambda pid: plans_root / pid,
    )
    _write_plan_state(plan_dir, phase="verification_running")
    _seed_plan(db_path, PLAN_ID, plan_dir)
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


def _capacity_tool(provider: str = PROVIDER) -> Any:
    """A coding tool whose every LLM call is refused with a capacity 402.

    The fault is injected at the tool's own boundary — the same place the
    product injects it — so everything above the tool is the production
    code.
    """
    class _CapacityTool:
        def __init__(self) -> None:
            self.current_call_provider = provider
            self.scene = "verification"
            self.calls = 0

        def query_json(self, *args: Any, **kwargs: Any) -> Any:
            self.calls += 1
            raise ApiError(CAPACITY_402_TEXT, status="402")

        def query(self, *args: Any, **kwargs: Any) -> Any:
            self.calls += 1
            raise ApiError(CAPACITY_402_TEXT, status="402")

        def __getattr__(self, name: str) -> Any:
            # Anything the production code asks of the tool that is not
            # part of this fault injection answers as a no-op.
            def _noop(*args: Any, **kwargs: Any) -> Any:
                return None

            return _noop

    return _CapacityTool()


# ---------------------------------------------------------------------------
# 1. The orchestrator must not write the terminal status before the park
# ---------------------------------------------------------------------------


def _orchestrator_for(plan_env, tool) -> Any:
    """The production orchestrator, wired to the fault-injecting tool."""
    from verification.orchestrator import VerificationOrchestrator

    return VerificationOrchestrator(
        plan_env["plan_dir"], plan_env["project_dir"], coding_tool=tool,
    )


def test_the_orchestrator_leaves_the_row_non_terminal_when_the_chain_runs_dry(
    plan_env, monkeypatch,
):
    """The orchestrator must NOT write ``failed`` when the chain runs dry.

    2026-12-12 (review finding 1 — BLOCKING).  The orchestrator's catch
    arm used to call ``plan_state.verification_failed()`` for EVERY
    exception, and that writes ``verification_status='failed'``.  ``failed``
    is TERMINAL: the repository's non-terminal write (``mark_parked``)
    refuses a row that already reached a terminal status, so the park that
    came next could not be written and the round was never resumed.

    So the typed signal has to be recognised BEFORE the terminal write,
    and the row has to be left non-terminal for the park.
    """
    _install_reading(monkeypatch, _exhausted_window_reading())
    tool = _capacity_tool()
    orch = _orchestrator_for(plan_env, tool)

    with pytest.raises(QuotaWaitExhausted):
        orch.start_verification_cycle(round_number=ROUND_N, resume=True)

    row = _verification_row(plan_env["db_path"], PLAN_ID)
    assert row["verification_status"] != "failed", (
        "the orchestrator wrote the terminal status before the park could "
        "write — a terminal row refuses the park, and the round is never "
        f"resumed (got {row['verification_status']!r})"
    )
    assert row["verification_status"] not in ("passed", "failed", "loop_stopped"), (
        "the row must be left NON-terminal for the park to write "
        f"(got {row['verification_status']!r})"
    )
    assert row["round"] == ROUND_N, (
        "the park must not move the round — the round resumes in place "
        f"(got {row['round']!r})"
    )
    assert row["verdicts"] == SEEDED_VERDICTS, (
        "the verdicts the round already collected must survive"
    )


def test_the_quota_exhaustion_parks_the_row_through_the_real_dispatch(
    plan_env, monkeypatch,
):
    """The whole production path: dispatch → orchestrator → park.

    2026-12-12 (review finding 1 — BLOCKING).  This walks the REAL
    dispatch — :func:`verification_loop._dispatch_verification_round` is
    **not** replaced — so the real orchestrator runs, the real agent
    runs, the real classifier runs, and the real park writes.

    The row must end up ``waiting_for_quota`` with its round number and
    the verdicts it already collected intact.
    """
    _install_reading(monkeypatch, _exhausted_window_reading())

    # The tool the re-entered round is built with.  The fault is
    # injected at the tool's boundary — the production code above it is
    # untouched.
    monkeypatch.setattr(
        server_mod, "create_coding_tool", lambda *a, **k: _capacity_tool(),
    )

    terminal: List[Any] = []
    monkeypatch.setattr(
        server_mod,
        "_record_verification_terminal",
        lambda *args, **kwargs: terminal.append((args, kwargs)),
    )

    callback = verification_loop._make_repair_on_complete(
        PLAN_ID, plan_env["project_dir"],
    )
    callback(0)

    reasons = [args[2] for args, _ in terminal if len(args) > 2]
    assert "post_repair_verification_crashed" not in reasons, (
        "a quota exhaustion must not be recorded as a crash — that verdict "
        f"is what turned a five-hour window into a failed plan ({reasons!r})"
    )

    row = _verification_row(plan_env["db_path"], PLAN_ID)
    assert row["verification_status"] == QUOTA_WAIT_PHASE, (
        "the round must be parked under the same word the execution side "
        f"parks under (got {row['verification_status']!r})"
    )
    assert row["verdicts"] == SEEDED_VERDICTS, (
        "the verdicts the round already collected must survive the park"
    )


def test_without_the_orchestrator_arm_the_row_is_terminal_and_the_park_is_refused(
    plan_env, monkeypatch,
):
    """NEGATIVE CONTROL — with the fix neutralised, the row goes terminal.

    The fix's ONE decision point is the orchestrator's
    ``except QuotaWaitExhausted`` arm.  Neutralise it — the raised signal
    is no longer an instance of the class the arm names — and the generic
    arm runs again: ``plan_state.verification_failed()`` writes the
    terminal status, and the park that follows is REFUSED because the
    row is already terminal.

    This is what proves the arm is load-bearing: without it, the row is
    ``failed`` and the round is never resumed.
    """
    _install_reading(monkeypatch, _exhausted_window_reading())

    class _NeverMatches(Exception):
        """Nothing is an instance of this — the arm cannot match."""

    import verification.orchestrator as orchestrator_module

    monkeypatch.setattr(
        orchestrator_module, "QuotaWaitExhausted", _NeverMatches,
    )

    tool = _capacity_tool()
    orch = _orchestrator_for(plan_env, tool)

    with pytest.raises(Exception):
        orch.start_verification_cycle(round_number=ROUND_N, resume=True)

    row = _verification_row(plan_env["db_path"], PLAN_ID)
    assert row["verification_status"] == "failed", (
        "without the fix's arm the orchestrator writes the terminal status "
        "again — that is the behaviour the fix replaced "
        f"(got {row['verification_status']!r})"
    )

    # And the park is refused on a terminal row: the row stays ``failed``.
    verification_loop._park_round_for_quota_exhaustion(
        PLAN_ID, ROUND_N,
        QuotaWaitExhausted(providers=[PROVIDER], kind=WAIT_WINDOW),
    )
    after = _verification_row(plan_env["db_path"], PLAN_ID)
    assert after["verification_status"] == "failed", (
        "a terminal row refuses the park — that is exactly why the "
        "orchestrator must not write the terminal status first "
        f"(got {after['verification_status']!r})"
    )


# ---------------------------------------------------------------------------
# 2. The typed signal has to cross the worker subprocess boundary
# ---------------------------------------------------------------------------


#: The module the child process imports to raise the typed signal.
#:
#: The worker resolves a runner by NAME, and the name may be
#: ``"package.module:callable"`` — the shape a test uses to hand the
#: worker a round that says exactly what it says.  The module lives in
#: the test's own tree and is put on the child's ``PYTHONPATH``, so the
#: child really is a separate process running the production worker.
_QUOTA_RUNNER_MODULE = '''\
"""A round that runs out of provider budget — the child's own answer."""

from capacity_wait import QuotaWaitExhausted


def run(context):
    raise QuotaWaitExhausted(
        providers=["MiniMax Token Plan Huawei"],
        waited_sec=0.0,
        kind="window",
        wait_sec=123.0,
    )
'''


def _worker_config(plan_dir: Path, plan_id: str = PLAN_ID) -> Any:
    """The configuration a parent would hand the worker."""
    return verification_worker.WorkerConfig.from_env({
        verification_worker.ENV_PLAN_ID: plan_id,
        verification_worker.ENV_EPOCH: "1",
        verification_worker.ENV_TOKEN: "token-reachability",
        verification_worker.ENV_PLAN_DIR: str(plan_dir),
        verification_worker.ENV_ROUND: str(ROUND_N),
        verification_worker.ENV_SEQ_START: "0",
    })


def test_the_worker_answers_a_quota_exhaustion_with_its_own_exit_code_and_fact(
    tmp_path,
):
    """The worker's OWN exit says "the chain ran dry", not "the round died".

    2026-12-12 (review finding 2 — BLOCKING).  The default production
    executor is a child process, and the typed signal died in it: the
    worker reported ``FACT_ROUND_FAILED`` and exited ``1``, the parent
    read that as ``status='failed'``, and the ``isinstance`` arms that
    park the round never matched.

    So the ending crosses the boundary as its OWN exit code and its OWN
    fact — carrying the kind of the wait and how long the window says is
    coming.
    """
    import executor_facts

    plan_dir = tmp_path / "plans" / PLAN_ID
    plan_dir.mkdir(parents=True)
    config = _worker_config(plan_dir)

    def _run_out_of_budget(context: Any) -> Dict[str, Any]:
        raise QuotaWaitExhausted(
            providers=[PROVIDER], waited_sec=0.0,
            kind=WAIT_WINDOW, wait_sec=123.0,
        )

    exit_code = verification_worker.run_worker(config, _run_out_of_budget)

    assert exit_code == verification_worker.EXIT_QUOTA_WAIT, (
        "the worker must answer a quota exhaustion with its own exit code "
        f"— a generic failure code is what the parent reads as a crash "
        f"(got {exit_code!r}, expected "
        f"{verification_worker.EXIT_QUOTA_WAIT!r})"
    )
    assert exit_code != verification_worker.EXIT_ROUND_ERROR, (
        "the quota exit code must be its own — sharing the generic failure "
        "code is what made the parent write a crash verdict"
    )

    rows = list(executor_facts.read_facts(plan_dir))
    kinds = [str(row.get("kind") or "") for row in rows]
    assert verification_worker.FACT_ROUND_QUOTA_EXHAUSTED in kinds, (
        "the child's ending must be its own fact — the parent reads the "
        f"kind of the wait from it (kinds={kinds!r})"
    )
    assert verification_worker.FACT_ROUND_FAILED not in kinds, (
        "a quota exhaustion is not a failed round — it must not be written "
        f"as one (kinds={kinds!r})"
    )

    payload = next(
        row for row in rows
        if str(row.get("kind") or "")
        == verification_worker.FACT_ROUND_QUOTA_EXHAUSTED
    )
    assert payload.get("wait_kind") == WAIT_WINDOW, (
        "the fact carries the kind of the wait — the parent parks with the "
        f"child's own answer (got {payload.get('wait_kind')!r})"
    )
    assert float(payload.get("wait_sec") or 0.0) == pytest.approx(123.0), (
        "the fact carries how long the window says is coming (got "
        f"{payload.get('wait_sec')!r})"
    )
    assert list(payload.get("providers") or []) == [PROVIDER], (
        "the fact names the providers the chain ran out of (got "
        f"{payload.get('providers')!r})"
    )


def test_the_parent_reads_the_child_quota_exit_as_the_typed_signal(
    tmp_path, monkeypatch,
):
    """A REAL child process: the parent turns its exit into the signal.

    2026-12-12 (review finding 2 — BLOCKING).  This spawns the real
    worker as a real child process (the runner is resolved by name, so
    the child imports it and runs it), and the parent is the production
    :func:`routes.verification.run_verification_round_in_child` followed
    by the production
    :func:`verification_loop._dispatch_round_in_child`.

    The parent's answer has to be the typed signal — so the ``isinstance``
    arms that park the round match.
    """
    from routes import verification as routes_verification

    runner_dir = tmp_path / "runner"
    runner_dir.mkdir()
    (runner_dir / "quota_probe_runner.py").write_text(
        _QUOTA_RUNNER_MODULE, encoding="utf-8",
    )
    monkeypatch.setenv(
        "PYTHONPATH",
        os.pathsep.join([
            str(runner_dir),
            os.environ.get("PYTHONPATH", ""),
        ]),
    )

    plans_root = tmp_path / "plans"
    plan_dir = plans_root / PLAN_ID
    plan_dir.mkdir(parents=True)
    project_dir = tmp_path / "project"
    project_dir.mkdir()

    outcome = routes_verification.run_verification_round_in_child(
        PLAN_ID, plan_dir, project_dir,
        round_number=ROUND_N,
        token="token-reachability",
        epoch=1,
        runner="quota_probe_runner:run",
    )

    assert outcome.get("status") == "quota_exhausted", (
        "the parent must read the child's quota exit as a quota "
        f"exhaustion, not as a failed round (got {outcome.get('status')!r})"
    )
    quota = outcome.get("quota_exhaustion") or {}
    assert quota.get("wait_kind") == WAIT_WINDOW, (
        "the parent reads the kind of the wait off the child's fact (got "
        f"{quota.get('wait_kind')!r})"
    )
    assert float(quota.get("wait_sec") or 0.0) == pytest.approx(123.0), (
        "the parent reads the wait length off the child's fact (got "
        f"{quota.get('wait_sec')!r})"
    )

    # And the dispatch — the layer that has to recognise the signal —
    # raises the typed signal, not a plain RuntimeError.
    class _Orch:
        plan_state = None

    with pytest.raises(QuotaWaitExhausted) as excinfo:
        verification_loop._dispatch_round_in_child(
            PLAN_ID, plan_dir, _Orch(), ROUND_N,
            resume=True, force=False,
            project_dir=project_dir, tool_type=None,
            round_token="token-reachability",
            runner="quota_probe_runner:run",
        )
    signal = excinfo.value
    assert signal.kind == WAIT_WINDOW, (
        "the dispatch must rebuild the child's own answer — the kind of "
        f"the wait (got {signal.kind!r})"
    )
    assert signal.wait_sec == pytest.approx(123.0), (
        "the dispatch must rebuild the child's own answer — the length of "
        f"the wait (got {signal.wait_sec!r})"
    )


def test_without_the_worker_arm_the_child_looks_like_a_crash(
    tmp_path, monkeypatch,
):
    """NEGATIVE CONTROL — without the worker's arm, the child is a crash.

    The fix's ONE decision point on the worker side is the
    ``except QuotaWaitExhausted`` arm.  Neutralise it and the child's
    ending is the generic failure: exit code ``1``,
    ``FACT_ROUND_FAILED``, and the parent reads ``status='failed'`` —
    which is the behaviour the fix replaced.
    """
    import executor_facts
    from routes import verification as routes_verification

    class _NeverMatches(Exception):
        """Nothing is an instance of this — the arm cannot match."""

    monkeypatch.setattr(
        verification_worker, "QuotaWaitExhausted", _NeverMatches,
    )

    plan_dir = tmp_path / "plans" / PLAN_ID
    plan_dir.mkdir(parents=True)
    config = _worker_config(plan_dir)

    def _run_out_of_budget(context: Any) -> Dict[str, Any]:
        raise QuotaWaitExhausted(
            providers=[PROVIDER], waited_sec=0.0,
            kind=WAIT_WINDOW, wait_sec=123.0,
        )

    exit_code = verification_worker.run_worker(config, _run_out_of_budget)

    assert exit_code == verification_worker.EXIT_ROUND_ERROR, (
        "without the fix's arm the worker answers a quota exhaustion with "
        "the generic failure code — that is what the parent reads as a "
        f"crash (got {exit_code!r})"
    )
    rows = list(executor_facts.read_facts(plan_dir))
    kinds = [str(row.get("kind") or "") for row in rows]
    assert verification_worker.FACT_ROUND_FAILED in kinds, (
        "without the fix's arm the ending is written as a failed round "
        f"(kinds={kinds!r})"
    )
    assert verification_worker.FACT_ROUND_QUOTA_EXHAUSTED not in kinds, (
        f"without the fix's arm there is no quota fact (kinds={kinds!r})"
    )


# ---------------------------------------------------------------------------
# 3. The per-VP sub-agent must not turn the signal into a verdict
# ---------------------------------------------------------------------------


def _vp_node() -> Dict[str, Any]:
    """A verification point the LLM path judges (not the mechanical one)."""
    return {
        "id": "VP-001",
        "title": "the module exposes its public API",
        "verification_method": "code_review",
        "expected_result": "the public API is reachable",
    }


class _QuotaTool:
    """A coding tool whose every dispatch says the chain ran dry."""

    def __init__(self) -> None:
        self.current_call_provider = PROVIDER
        self.scene = "verification"
        self.calls = 0

    def query_json(self, prompt=None, system_instruction=None, timeout=None,
                   **kwargs: Any) -> Any:
        self.calls += 1
        raise QuotaWaitExhausted(
            providers=[PROVIDER], waited_sec=0.0,
            kind=WAIT_WINDOW, wait_sec=123.0,
        )

    def __getattr__(self, name: str) -> Any:
        def _noop(*args: Any, **kwargs: Any) -> Any:
            return None

        return _noop


@pytest.mark.asyncio
async def test_the_per_vp_sub_agent_propagates_the_quota_signal(tmp_path):
    """The VP layer must NOT answer the signal with a verdict.

    2026-12-12 (review finding 3 — HIGH).  The per-VP attempt's
    catch-all turned the typed signal into ``Verdict(FAILED, infra)``:
    a statement about the DELIVERABLE, made by a provider that had no
    room to say anything about it.  The round-level park cannot see a
    verdict it has to recognise, so the round "failed" for a five-hour
    window.

    So the signal leaves the VP layer unchanged.
    """
    from verification_subagent import VerificationSubAgent

    sub = VerificationSubAgent(method="code_review", max_retries=2)
    tool = _QuotaTool()

    with pytest.raises(QuotaWaitExhausted) as excinfo:
        await sub.run(
            vp_node=_vp_node(),
            coding_tool=tool,
            log_dir=tmp_path,
            project_dir=None,
            plan_id=PLAN_ID,
            plan_dir=tmp_path,
        )

    signal = excinfo.value
    assert signal.kind == WAIT_WINDOW, (
        "the signal must reach the round as itself — with the kind of the "
        f"wait (got {signal.kind!r})"
    )
    assert signal.wait_sec == pytest.approx(123.0), (
        "the signal must reach the round with the length of the wait (got "
        f"{signal.wait_sec!r})"
    )
    assert tool.calls == 1, (
        "a chain that is out of budget must not spend the attempt budget "
        f"on a prompt nobody can serve (calls={tool.calls})"
    )


@pytest.mark.asyncio
async def test_without_the_sub_agent_arm_the_signal_becomes_a_verdict(
    tmp_path, monkeypatch,
):
    """NEGATIVE CONTROL — without the VP layer's arm, it becomes a verdict.

    The fix's decision points on the VP side are the two ``isinstance``
    arms (the attempt's catch-all and the self-heal loop's catch-all).
    Neutralise them — the raised signal is no longer an instance of the
    class they name — and the attempt's catch-all writes the verdict
    again: ``FAILED`` with the ``infra`` failure class.

    2026-12-13 (review round 3): the recognition is no longer ONE kind of
    decision point.  The scene gate's ``SceneProviderUnavailable`` says
    the same fact ("the provider side has no room") and is not the typed
    signal, so the arms now ALSO ask the shared classifier — which
    passes the typed signal through unchanged and so covers both shapes.
    The classifier is therefore neutralised as well.

    The control's CLAIM is unchanged — "without the recognition, the
    signal becomes a verdict" — and it is now STRONGER: it removes EVERY
    decision point instead of one kind.  Its assertions are the ones
    below, unchanged.
    """
    import verification_subagent as subagent_module
    from verification_subagent import VerificationSubAgent

    class _NeverMatches(Exception):
        """Nothing is an instance of this — the arm cannot match."""

    monkeypatch.setattr(
        subagent_module, "QuotaWaitExhausted", _NeverMatches,
    )
    # The ONE classifier: every caller bottoms out in it.
    monkeypatch.setattr(
        coding_tool, "quota_exhaustion_signal", lambda *a, **k: None,
    )

    sub = VerificationSubAgent(method="code_review", max_retries=1)
    tool = _QuotaTool()

    verdict = await sub.run(
        vp_node=_vp_node(),
        coding_tool=tool,
        log_dir=tmp_path,
        project_dir=None,
        plan_id=PLAN_ID,
        plan_dir=tmp_path,
    )

    assert verdict.verdict == "FAILED", (
        "without the fix's arms the quota exhaustion becomes a FAILED "
        f"verdict — that is the behaviour the fix replaced (got "
        f"{verdict.verdict!r})"
    )
    assert verdict.failure_class == "infra", (
        "the old behaviour classified the quota exhaustion as an infra "
        f"failure of the deliverable (got {verdict.failure_class!r})"
    )


# ---------------------------------------------------------------------------
# 4. The manual single-round start must park, not fail
# ---------------------------------------------------------------------------


def test_the_manual_single_round_start_parks_the_round(plan_env, monkeypatch):
    """``POST /api/verification/{id}/start`` with ``auto_fix=False``.

    2026-12-12 (review finding 4 — MEDIUM).  The single-round path's
    catch chain ended in a generic ``except Exception`` that wrote
    ``verification_status='failed'``: a terminal verdict on a round that
    only ran out of budget.

    The route must PARK instead — the same helper the auto-loop parks
    with, so the row, the side-channel snapshot and the in-memory facts
    all say the same thing.
    """
    from routes import verification as routes_verification

    _install_reading(monkeypatch, _exhausted_window_reading())

    # The tool the round is built with.  The fault is injected at the
    # tool's boundary; the route, the orchestrator, the agent and the
    # classifier are the production ones.
    monkeypatch.setattr(
        server_mod, "create_coding_tool", lambda *a, **k: _capacity_tool(),
    )
    monkeypatch.setattr(
        server_mod, "_get_project_dir", lambda pid: plan_env["project_dir"],
    )

    request = server_mod.StartVerificationRequest(auto_fix=False)
    result = routes_verification.start_verification(PLAN_ID, request)
    assert not isinstance(result, dict) or result.get("status") != "failed", (
        f"the start must not answer a failed round (got {result!r})"
    )

    _wait_for_the_round_to_settle(plan_env)

    row = _verification_row(plan_env["db_path"], PLAN_ID)
    assert row["verification_status"] == QUOTA_WAIT_PHASE, (
        "the single-round path must park the round under the same word the "
        f"execution side parks under (got {row['verification_status']!r})"
    )
    record = server_mod._verification_legacy_state.get(PLAN_ID) or {}
    assert record.get("verification_status") == QUOTA_WAIT_PHASE, (
        "the round's own record must say the same thing the row does "
        f"(got {record.get('verification_status')!r})"
    )
    assert row["verdicts"] == SEEDED_VERDICTS, (
        "the verdicts the round already collected must survive the park"
    )


def _wait_for_the_round_to_settle(plan_env, timeout: float = 30.0) -> None:
    """Wait for the route's background thread to finish its round.

    The single-round path runs the round in a thread, so the assertion
    has to wait for the TERMINAL condition — the round's own record —
    rather than read it the instant the request returned.
    """
    import time

    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        record = server_mod._verification_legacy_state.get(PLAN_ID) or {}
        if str(record.get("verification_status") or "") in (
            QUOTA_WAIT_PHASE, "failed", "passed", "loop_stopped",
        ):
            return
        time.sleep(0.05)
    record = server_mod._verification_legacy_state.get(PLAN_ID) or {}
    raise AssertionError(
        "the round did not settle within "
        f"{timeout}s — its status is "
        f"{record.get('verification_status')!r}"
    )


def test_without_the_route_arm_the_single_round_writes_failed(plan_env, monkeypatch):
    """NEGATIVE CONTROL — without the route's arm, the round is failed.

    The fix's ONE decision point on the route is the
    ``except QuotaWaitExhausted`` arm.  Neutralise it and the generic
    arm runs again: ``verification_status='failed'``, the terminal
    verdict the fix replaced.
    """
    from routes import verification as routes_verification

    _install_reading(monkeypatch, _exhausted_window_reading())

    class _NeverMatches(Exception):
        """Nothing is an instance of this — the arm cannot match."""

    monkeypatch.setattr(
        routes_verification, "QuotaWaitExhausted", _NeverMatches,
    )
    monkeypatch.setattr(
        server_mod, "create_coding_tool", lambda *a, **k: _capacity_tool(),
    )
    monkeypatch.setattr(
        server_mod, "_get_project_dir", lambda pid: plan_env["project_dir"],
    )

    request = server_mod.StartVerificationRequest(auto_fix=False)
    routes_verification.start_verification(PLAN_ID, request)

    _wait_for_the_round_to_settle(plan_env)

    record = server_mod._verification_legacy_state.get(PLAN_ID) or {}
    assert record.get("verification_status") == "failed", (
        "without the fix's arm the route records the terminal status "
        f"again — that is the behaviour the fix replaced (got "
        f"{record.get('verification_status')!r})"
    )
    row = _verification_row(plan_env["db_path"], PLAN_ID)
    assert row["verification_status"] != QUOTA_WAIT_PHASE, (
        "without the fix's arm the round is not parked — it is failed "
        f"(got {row['verification_status']!r})"
    )


# ---------------------------------------------------------------------------
# 5. The wait is classified from the CHAIN, not from one provider
# ---------------------------------------------------------------------------


def _agent_for(plan_env, tool) -> Any:
    """A ``VerificationAgent`` wired to the stand-in coding tool."""
    return va.VerificationAgent(
        plan_dir=plan_env["plan_dir"],
        project_dir=plan_env["project_dir"],
        coding_tool=tool,
    )


def test_the_wait_is_classified_from_the_chain_when_no_provider_is_named(
    plan_env, monkeypatch,
):
    """``current_call_provider`` is ``None`` — the chain still answers.

    2026-12-12 (review finding 5 — MEDIUM).  The refusal came from the
    scene gate, so no single provider is named — and the old classifier
    read the reading of that one (missing) name and answered the
    conservative ``WAIT_UNKNOWN``.

    The chain is what says what actually ran out: here a five-hour
    window on the first member of the scene's chain.
    """
    _install_chain(monkeypatch, ["Vendor A", "Vendor B"])
    _install_readings(monkeypatch, [
        _exhausted_window_reading(provider="Vendor A", seconds_ahead=900.0),
    ])

    tool = _capacity_tool()
    tool.current_call_provider = None
    agent = _agent_for(plan_env, tool)

    signal = agent._quota_exhaustion_signal(
        ApiError(CAPACITY_402_TEXT, status="402"),
    )
    assert signal is not None, (
        "the refusal is a capacity refusal — the classifier must answer"
    )
    assert signal.kind == WAIT_WINDOW, (
        "the chain names a five-hour window — the answer is that window, "
        f"not the conservative unknown (got {signal.kind!r})"
    )
    assert 0 < signal.wait_sec <= 900.0, (
        "the wait length is the time left on the window the reading names "
        f"(got {signal.wait_sec!r})"
    )
    assert signal.needs_manual_topup is False, (
        "a window comes back by itself — nobody has to top anything up"
    )
    assert "Vendor A" in signal.providers, (
        "the signal names the chain the scene routes to (got "
        f"{signal.providers!r})"
    )


def test_a_chain_that_is_entirely_at_a_hard_cap_says_manual_topup(
    plan_env, monkeypatch,
):
    """Both sides must answer the same question the same way.

    2026-12-12 (review finding 5 — MEDIUM).  Every member of the
    chain is at a hard cap: the fleet is out of budget and a person has
    to put it back.

    The executor already answers that
    (:func:`coding_tool._raise_if_all_blocked_are_manual_topup`), and
    the verification side has to answer it the SAME way — one fleet, one
    question, one answer.
    """
    import coding_tool as ct

    _install_chain(monkeypatch, ["Vendor A", "Vendor B"])
    _install_readings(monkeypatch, [
        _hard_cap_reading("Vendor A"),
        _hard_cap_reading("Vendor B"),
    ])

    tool = _capacity_tool()
    tool.current_call_provider = None
    agent = _agent_for(plan_env, tool)

    signal = agent._quota_exhaustion_signal(
        ApiError(CAPACITY_402_TEXT, status="402"),
    )
    assert signal is not None, (
        "the refusal is a capacity refusal — the classifier must answer"
    )
    assert signal.kind == WAIT_MANUAL_TOPUP, (
        "every member of the chain is at a hard cap — the answer is "
        f"manual_topup (got {signal.kind!r})"
    )
    assert signal.needs_manual_topup is True, (
        "a hard cap on the WHOLE chain is the one answer that says a "
        "person has to act"
    )

    # The executor's own answer to the same refusal, from the same
    # reading: the two sides must not disagree.
    with pytest.raises(QuotaWaitExhausted) as excinfo:
        ct._raise_if_all_blocked_are_manual_topup(
            ["Vendor A", "Vendor B"],
            {"Vendor A": _hard_cap_reading("Vendor A"),
             "Vendor B": _hard_cap_reading("Vendor B")},
            scene="verification",
        )
    assert excinfo.value.needs_manual_topup is True, (
        "the executor answers the same refusal the same way — the two "
        "sides must not drift apart"
    )


def test_without_the_chain_the_classification_falls_back_to_the_unknown(
    plan_env, monkeypatch,
):
    """NEGATIVE CONTROL — without the chain, the answer is the unknown.

    The fix's ONE decision point is the chain resolution: the agent
    resolved the scene's chain and read the readings of its members.
    Neutralise it — the chain resolves to nobody — and the classifier
    is back to the single name it used to read, which is no name at all
    here, and the conservative ``WAIT_UNKNOWN`` is the answer again.
    """
    _install_chain(monkeypatch, [])
    _install_readings(monkeypatch, [
        _exhausted_window_reading(provider="Vendor A", seconds_ahead=900.0),
    ])

    tool = _capacity_tool()
    tool.current_call_provider = None
    agent = _agent_for(plan_env, tool)

    signal = agent._quota_exhaustion_signal(
        ApiError(CAPACITY_402_TEXT, status="402"),
    )
    assert signal is not None
    assert signal.kind == "unknown", (
        "without the chain the classification is the conservative unknown "
        f"— that is the behaviour the fix replaced (got {signal.kind!r})"
    )


# ---------------------------------------------------------------------------
# The readings cross the process boundary
# ---------------------------------------------------------------------------
#
# 2026-12-19.  The child cannot raise an exception in the parent, so it
# says so with a FACT, and the parent rebuilds the signal from that fact.
# The readings are the part of the answer that says WHICH provider was
# dry — so a rebuild that dropped them would park the round with the
# evidence gone, and the park line would say "the chain ran dry" with
# nothing behind it.


_QUOTA_RUNNER_MODULE_WITH_READINGS = '''\
"""A round that runs out of provider budget — and says what it saw."""

from capacity_wait import QuotaWaitExhausted


def run(context):
    raise QuotaWaitExhausted(
        providers=["MiniMax Token Plan Huawei", "MiniMax Token Plan Apple"],
        waited_sec=0.0,
        kind="window",
        wait_sec=123.0,
        readings=[
            {
                "provider": "MiniMax Token Plan Huawei",
                "exhausted": True,
                "remaining_pct": 0.0,
                "exhausted_tier": "five_hour",
                "resets_at": "2026-12-19T09:30:00+00:00",
                "unreadable": False,
            },
            {
                "provider": "MiniMax Token Plan Apple",
                "exhausted": True,
                "remaining_pct": 0.0,
                "exhausted_tier": "five_hour",
                "resets_at": "2026-12-19T09:30:00+00:00",
                "unreadable": False,
            },
        ],
    )
'''


def test_the_readings_cross_the_process_boundary(tmp_path, monkeypatch):
    """The parent's signal carries the child's readings.

    Driven through a REAL child process and the production
    :func:`verification_loop._dispatch_round_in_child`, so the whole
    chain is exercised: the child writes the fact, the parent reads it,
    and the parent rebuilds the typed signal the park arms catch.

    The readings are the answer to "was the OTHER provider empty too?" —
    a question only the child's meter could answer, and one that is
    gone for good once the child exits.
    """
    from routes import verification as routes_verification

    runner_dir = tmp_path / "runner"
    runner_dir.mkdir()
    (runner_dir / "quota_readings_runner.py").write_text(
        _QUOTA_RUNNER_MODULE_WITH_READINGS, encoding="utf-8",
    )
    monkeypatch.setenv(
        "PYTHONPATH",
        os.pathsep.join([
            str(runner_dir),
            os.environ.get("PYTHONPATH", ""),
        ]),
    )

    plans_root = tmp_path / "plans"
    plan_dir = plans_root / PLAN_ID
    plan_dir.mkdir(parents=True)
    project_dir = tmp_path / "project"
    project_dir.mkdir()

    outcome = routes_verification.run_verification_round_in_child(
        PLAN_ID, plan_dir, project_dir,
        round_number=ROUND_N,
        token="token-readings",
        epoch=1,
        runner="quota_readings_runner:run",
    )

    quota = outcome.get("quota_exhaustion") or {}
    assert len(list(quota.get("readings") or [])) == 2, (
        "the child's fact must carry the readings — they are the child's "
        "own answer and the child is gone afterwards (got "
        f"{quota.get('readings')!r})"
    )

    class _Orch:
        plan_state = None

    with pytest.raises(QuotaWaitExhausted) as excinfo:
        verification_loop._dispatch_round_in_child(
            PLAN_ID, plan_dir, _Orch(), ROUND_N,
            resume=True, force=False,
            project_dir=project_dir, tool_type=None,
            round_token="token-readings",
            runner="quota_readings_runner:run",
        )
    signal = excinfo.value
    readings = list(signal.readings or [])
    assert len(readings) == 2, (
        "the parent's rebuilt signal must carry the readings too — a "
        "rebuild that dropped them parks the round with the evidence "
        f"gone (got {signal.readings!r})"
    )
    assert readings[0]["provider"] == "MiniMax Token Plan Huawei"
    assert readings[0]["exhausted_tier"] == "five_hour"
