"""2026-12-12 (review round 2): a parked verification round must come BACK.

Background
----------
The first review round gave the verification side the executor's answer to
"the provider chain ran out of budget": the round is **parked** under
``waiting_for_quota``, its round number and the verdicts it already
collected are kept, and ``quota_resume.resume_verification`` continues that
round in place once the window reopens.

The second review found the closed loop still open in seven places.  This
file pins the two halves of "closed loop":

* **the park is visible** — the plan's own routing phase says
  ``waiting_for_quota``, so the start path admits the plan again.  Before
  the fix the routing phase stayed ``verification_running``, which the
  start path admits only when the round that owned it is PROVABLY dead —
  so every resume answered ``409 STATE_NOT_ALLOWED``, before the window
  was even consulted, and a restart did not help because the phase is on
  disk;
* **the signal survives** — a quota exhaustion in Phase 2 leaves
  ``run_full_verification`` as the typed signal instead of being turned
  into a FAILED envelope.  A FAILED envelope is a statement about the
  product, made by a provider that had no room to say anything, and it
  made the round look CONCLUDED: the orchestrator's park arm never fired.

Every finding here has a **negative control**: with the fix's own decision
point neutralised, the very same fault injection has to land on the old
behaviour again.  A test that cannot go red proves nothing.

Hermeticity
-----------
Everything lives inside ``tmp_path``: the plan directory, the state
database, the runtime snapshot.  The operator's own ``state.db`` is never
touched — the tests point ``PDT_STATE_DB_PATH`` at their own file.  No
provider is contacted: the fault is injected at the tool's own boundary.
"""

from __future__ import annotations

import ast
import inspect
import json
import logging
import os
import sys
import textwrap
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional

import pytest

# ``server`` has to be imported FIRST: it pulls in the routers at its own
# module scope, and reaching ``routes.verification`` directly trips a
# circular import.
import server as server_mod  # noqa: E402,F401  (imported for its side effect)
import coding_tool  # noqa: E402
import provider_routing  # noqa: E402
import provider_order  # noqa: E402
import verification_agent as va  # noqa: E402
import verification_executor  # noqa: E402
import verification_loop  # noqa: E402
from capacity_wait import (  # noqa: E402
    WAIT_MANUAL_TOPUP,
    WAIT_UNKNOWN,
    WAIT_WINDOW,
    QuotaWaitExhausted,
)
from coding_tool import ApiError  # noqa: E402
from plan_status import QUOTA_WAIT_PHASE  # noqa: E402
from provider_order import SHAPE_ROLLING, ProviderQuota  # noqa: E402
from tests.fixtures.authority_harness import insert_plan_routing_row  # noqa: E402


#: The plan this file drives.
PLAN_ID = "20261212-verification-quota-wait-recovery"

#: The round the seeded plan is on.
ROUND_N = 2

#: The provider the fault is injected on.
PROVIDER = "MiniMax Token Plan Huawei"

#: The refusal the provider answers with.
CAPACITY_402_TEXT = "API Error: 402 insufficient balance (1008)"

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
    """The reading of a provider whose FIVE-HOUR window ran out."""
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


def _hard_cap_reading(provider: str = PROVIDER) -> ProviderQuota:
    """The reading of a provider whose BALANCE is gone.

    A tier that is not a gated one is a balance a person has to top up:
    no timer brings it back.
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
    monkeypatch.setattr(
        provider_order,
        "load_provider_quota_map",
        lambda *a, **k: {reading.provider: reading},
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


def _seed_plan(db_path: Path, plan_dir: Path, project_dir: Path) -> None:
    """Seed a plan that is mid-verification: a running round, a verdict.

    The routing row sits at ``verification_running`` — the phase the start
    path CASes a round into, and the phase a parked round used to stay
    at (which is what made the round impossible to resume).
    """
    from state_machine.db.connection import open as open_db
    from state_machine.db.schema import migrate
    from state_machine.repositories.verification_repository import (
        VerificationRepository,
    )

    conn = open_db(str(db_path))
    try:
        migrate(conn)
        insert_plan_routing_row(
            conn,
            PLAN_ID,
            current_phase="verification_running",
            updated_at="2026-12-12T00:00:00",
        )
        conn.execute(
            "INSERT INTO plan_execution (plan_id, attempt_count, project_dir, "
            "exec_status, updated_at) VALUES (?, ?, ?, ?, ?)",
            (PLAN_ID, 1, str(project_dir), "running", "2026-12-12T00:00:00"),
        )
        VerificationRepository(conn).insert(
            PLAN_ID,
            "running",
            round=ROUND_N,
            max_rounds=3,
            verdicts=SEEDED_VERDICTS,
            results=SEEDED_RESULTS,
        )
        conn.commit()
    finally:
        conn.close()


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
        server_mod, "_state_db_path", lambda *a, **k: db_path,
    )
    monkeypatch.setattr(
        server_mod, "_plan_dir", lambda pid: plans_root / pid,
    )
    _seed_plan(db_path, plan_dir, project_dir)
    _clear_memory(PLAN_ID)

    yield {
        "plan_dir": plan_dir,
        "project_dir": project_dir,
        "db_path": db_path,
        "plans_root": plans_root,
    }

    _clear_memory(PLAN_ID)


def _seed_auto_plan(db_path: Path, plan_dir: Path, project_dir: Path) -> None:
    """Seed a plan whose EXECUTION is done and whose verification starts.

    This is the production precondition for ``POST /start`` with
    ``auto_fix=true``: the execution finished (``exec_status='completed'``)
    and the plan sits at ``executing`` — the phase the auto-loop's own
    entry CAS walks into ``verification``.

    The verification row says round 2 is in flight, so the start picks
    that round up: the round that parks is the round that resumes.
    """
    from state_machine.db.connection import open as open_db
    from state_machine.db.schema import migrate
    from state_machine.repositories.verification_repository import (
        VerificationRepository,
    )

    conn = open_db(str(db_path))
    try:
        migrate(conn)
        insert_plan_routing_row(
            conn,
            PLAN_ID,
            current_phase="executing",
            updated_at="2026-12-12T00:00:00",
        )
        conn.execute(
            "INSERT INTO plan_execution (plan_id, attempt_count, project_dir, "
            "exec_status, updated_at) VALUES (?, ?, ?, ?, ?)",
            (PLAN_ID, 1, str(project_dir), "completed", "2026-12-12T00:00:00"),
        )
        VerificationRepository(conn).insert(
            PLAN_ID,
            "running",
            round=ROUND_N,
            max_rounds=3,
            verdicts=SEEDED_VERDICTS,
            results=SEEDED_RESULTS,
        )
        conn.commit()
    finally:
        conn.close()


@pytest.fixture
def auto_plan_env(tmp_path, monkeypatch):
    """A plan at the start of an AUTO verification round, in its own tree."""
    plans_root = tmp_path / "plans"
    plans_root.mkdir()
    db_path = tmp_path / "state.db"
    plan_dir = plans_root / PLAN_ID
    plan_dir.mkdir()
    project_dir = tmp_path / "project"
    project_dir.mkdir()

    monkeypatch.setenv("PDT_STATE_DB_PATH", str(db_path))
    monkeypatch.setattr(server_mod, "PLANS_DIR", plans_root)
    monkeypatch.setattr(
        server_mod, "_state_db_path", lambda *a, **k: db_path,
    )
    monkeypatch.setattr(
        server_mod, "_plan_dir", lambda pid: plans_root / pid,
    )
    _seed_auto_plan(db_path, plan_dir, project_dir)
    _clear_memory(PLAN_ID)

    yield {
        "plan_dir": plan_dir,
        "project_dir": project_dir,
        "db_path": db_path,
        "plans_root": plans_root,
    }

    _clear_memory(PLAN_ID)


def _clear_memory(plan_id: str) -> None:
    """Forget every in-memory trace of this plan — the "restart"."""
    server_mod._verification_state.pop(plan_id, None)
    server_mod._verification_legacy_state.pop(plan_id, None)
    server_mod._verification_locks.pop(plan_id, None)
    server_mod._verification_handles.pop(plan_id, None)
    try:
        server_mod._release_verification_connection(plan_id)
    except Exception:  # noqa: BLE001 — a plan without a connection is fine
        pass


def _routing_phase(db_path: Path, plan_id: str = PLAN_ID) -> str:
    """The phase this plan carries ON DISK (``plan_routing``)."""
    from state_machine.db.connection import open as open_db

    conn = open_db(str(db_path))
    try:
        cur = conn.execute(
            "SELECT current_phase FROM plan_routing WHERE plan_id = ?",
            (plan_id,),
        )
        row = cur.fetchone()
        return "" if row is None else str(row[0])
    finally:
        conn.close()


def _verification_row(db_path: Path, plan_id: str = PLAN_ID) -> Dict[str, Any]:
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


def _refusal_code(answer: Any) -> str:
    """The error code the start path's refusal envelope carries.

    The envelope is the authority's own: ``{"error": {"code", ...}}``.
    Reading the CODE is what says WHICH gate refused — the phase
    (``STATE_NOT_ALLOWED``) or the executor (``EXECUTOR_RUNNING``) — and
    a bare 409 says neither.
    """
    raw = getattr(answer, "body", answer)
    if isinstance(raw, (bytes, bytearray)):
        raw = bytes(raw).decode("utf-8", "replace")
    if not isinstance(raw, str):
        return ""
    try:
        envelope = json.loads(raw)
    except (TypeError, ValueError):
        return ""
    if not isinstance(envelope, dict):
        return ""
    error = envelope.get("error")
    if not isinstance(error, dict):
        return ""
    return str(error.get("code") or "")


def _quota_signal() -> QuotaWaitExhausted:
    """The typed signal the providers' refusal becomes."""
    return QuotaWaitExhausted(
        providers=[PROVIDER], waited_sec=0.0,
        kind=WAIT_WINDOW, wait_sec=900.0,
    )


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
# 1. The park moves the routing phase, so the round can be resumed
# ---------------------------------------------------------------------------


def test_the_park_moves_the_routing_phase_into_the_resumable_one(plan_env):
    """A parked round is parked in the phase the resume admits.

    2026-12-12 (review round 2, finding 1 — BLOCKING).  The park wrote
    the ``plan_verification`` row and the side-channel snapshot, but the
    plan's OWN routing phase stayed ``verification_running``.  The start
    path admits a plan whose routing phase is ``waiting_for_quota`` and
    refuses everything else — and ``verification_running`` is admitted
    only when the round that owned it is PROVABLY gone.  So the parked
    round could never be resumed: every resume answered 409
    ``STATE_NOT_ALLOWED``, before the window was even consulted, and a
    restart did not help because the phase is on disk.
    """
    verification_loop._park_round_for_quota_exhaustion(
        PLAN_ID, ROUND_N, _quota_signal(),
    )

    assert _routing_phase(plan_env["db_path"]) == QUOTA_WAIT_PHASE, (
        "the parked round's routing phase is what the start path reads — a "
        "phase that is not ``waiting_for_quota`` is a plan nobody can "
        f"start again (got {_routing_phase(plan_env['db_path'])!r})"
    )

    row = _verification_row(plan_env["db_path"])
    assert row["verification_status"] == QUOTA_WAIT_PHASE, (
        f"the row must be parked too (got {row['verification_status']!r})"
    )
    assert row["round"] == ROUND_N, (
        "the park must not move the round — the round resumes in place "
        f"(got {row['round']!r})"
    )
    assert row["verdicts"] == SEEDED_VERDICTS, (
        "the verdicts the round already collected must survive the park"
    )


def test_the_start_path_admits_the_parked_round_and_resumes_it_in_place(
    plan_env, monkeypatch,
):
    """The parked round is admitted again, and it resumes AS ITSELF.

    This walks the production start path
    (:func:`routes.verification.start_verification`) — the same one a
    human's ``POST /start`` reaches and the same one
    ``quota_resume.resume_verification`` calls.  The round the start
    resolves is the parked round: same number, not the next one.
    """
    from routes import verification as routes_verification

    # The round itself does not run here: the question this test asks is
    # whether the start path ADMITS the parked plan and which round it
    # picks up.  The auto-loop is stubbed so no worker is spawned.
    monkeypatch.setattr(
        routes_verification,
        "_run_auto_loop_with_crash_persistence",
        lambda *args, **kwargs: None,
    )

    verification_loop._park_round_for_quota_exhaustion(
        PLAN_ID, ROUND_N, _quota_signal(),
    )

    answer = routes_verification.start_verification(PLAN_ID, None)

    status = getattr(answer, "status_code", 200)
    assert status < 400, (
        "the start path refused the parked plan "
        f"(status={status!r}, body={getattr(answer, 'body', answer)!r}) — "
        "the parked round can never be resumed that way"
    )
    assert answer["round"] == ROUND_N, (
        "the parked round must resume IN PLACE — the round it was on, not "
        f"the next one (got {answer.get('round')!r})"
    )
    assert answer["resumed"] is True, (
        "the start must say it is a resume of the parked round (got "
        f"{answer.get('resumed')!r})"
    )


def test_the_parked_round_is_resumed_after_the_process_state_is_gone(
    plan_env, monkeypatch,
):
    """A restart does not lose the parked round.

    The phase is on disk, so a restarted process reads the same answer a
    running one does.  The in-memory trace of the round is gone after the
    restart — and the resume still works.
    """
    from routes import verification as routes_verification

    monkeypatch.setattr(
        routes_verification,
        "_run_auto_loop_with_crash_persistence",
        lambda *args, **kwargs: None,
    )

    verification_loop._park_round_for_quota_exhaustion(
        PLAN_ID, ROUND_N, _quota_signal(),
    )

    # The restart: every in-memory trace of the round is gone.
    _clear_memory(PLAN_ID)

    answer = routes_verification.start_verification(PLAN_ID, None)

    status = getattr(answer, "status_code", 200)
    assert status < 400, (
        "a parked plan must be resumable after a restart — the phase is on "
        f"disk (status={status!r}, body={getattr(answer, 'body', answer)!r})"
    )
    assert answer["round"] == ROUND_N, (
        "the resumed round is the parked one (got "
        f"{answer.get('round')!r})"
    )


def test_the_resume_sweep_reaches_the_start_path(plan_env, monkeypatch):
    """The sweep finds the parked plan and resumes it.

    ``quota_resume`` is the product's own revival path: it reads the
    parked rows, asks whether the window is open, and starts the plan
    again through the very same start route.  Both halves are production
    code here — only the window's reading is a fixture.
    """
    import quota_resume
    from routes import verification as routes_verification

    monkeypatch.setattr(
        routes_verification,
        "_run_auto_loop_with_crash_persistence",
        lambda *args, **kwargs: None,
    )

    verification_loop._park_round_for_quota_exhaustion(
        PLAN_ID, ROUND_N, _quota_signal(),
    )

    row = _verification_row(plan_env["db_path"])
    parked = quota_resume.select_parked_plans(verification_rows=[row])
    assert parked, (
        "the sweep must find the parked round — the row is the fact it "
        f"reads (row={row!r})"
    )

    assert quota_resume.resume_verification(parked[0]) is True, (
        "the resume must be admitted — the parked round is the plan's own "
        "business and can be started again once the capacity is back"
    )


def test_without_the_phase_move_the_start_path_refuses_the_parked_round(
    plan_env, monkeypatch,
):
    """NEGATIVE CONTROL — with the phase move neutralised, the start 409s.

    The fix's ONE decision point on this path is the park's
    ``_move_plan_to_quota_wait`` call.  Neutralise it and the routing
    phase stays ``verification_running`` — which the start path admits
    only for a round that is provably dead — so the parked plan is
    refused with ``409 STATE_NOT_ALLOWED``, forever.
    """
    from routes import verification as routes_verification

    monkeypatch.setattr(
        routes_verification,
        "_run_auto_loop_with_crash_persistence",
        lambda *args, **kwargs: None,
    )
    monkeypatch.setattr(
        verification_loop,
        "_move_plan_to_quota_wait",
        lambda *args, **kwargs: False,
    )

    verification_loop._park_round_for_quota_exhaustion(
        PLAN_ID, ROUND_N, _quota_signal(),
    )
    assert _routing_phase(plan_env["db_path"]) == "verification_running", (
        "the negative control only means something while the phase really "
        "stays where it was"
    )

    answer = routes_verification.start_verification(PLAN_ID, None)

    status = getattr(answer, "status_code", None)
    assert status == 409, (
        "without the phase move the parked plan is refused — that is the "
        f"behaviour the fix replaced (status={status!r})"
    )


# ---------------------------------------------------------------------------
# 2. Phase 2: the typed signal leaves the round as itself
# ---------------------------------------------------------------------------


def _write_disk_plan(plan_dir: Path) -> None:
    """Write the verification plan Phase 1 reuses from disk.

    Phase 1 does not have to ask the model: a plan that is already on
    disk is reused as it is.  That is what makes the Phase-2 test a
    Phase-2 test — the plan generation SUCCEEDS, and the quota lands on
    the verification point's own dispatch.
    """
    plan = {
        "verification_points": [
            {
                "id": "VP-001",
                "title": "the plan's own smoke check",
                "related_prd_criteria": "the plan runs",
                "verification_method": "code_review",
                "expected_result": "no blocking finding",
                "related_files": ["README.md"],
                "files_to_modify": [],
                "priority": "high",
                "source_task_ids": [],
            },
        ],
    }
    (plan_dir / "verification_plan.json").write_text(
        json.dumps(plan), encoding="utf-8",
    )


class _QuotaTool:
    """A tool whose dispatch raises the typed signal.

    This is what the real coding tool does when the whole provider chain
    is out of budget: it raises :class:`capacity_wait.QuotaWaitExhausted`
    itself, so the signal is born at the tool's boundary — the place the
    product raises it, and the place the fault is injected here.
    """

    def __init__(self) -> None:
        self.current_call_provider = PROVIDER
        self.scene = "verification"
        self.calls = 0

    def query_json(self, *args: Any, **kwargs: Any) -> Any:
        self.calls += 1
        raise _quota_signal()

    def query(self, *args: Any, **kwargs: Any) -> Any:
        self.calls += 1
        raise _quota_signal()

    def __getattr__(self, name: str) -> Any:
        def _noop(*args: Any, **kwargs: Any) -> Any:
            return None

        return _noop


def _orchestrator_for(plan_env, tool, with_repo: bool = False) -> Any:
    """The production orchestrator, wired to the fault-injecting tool."""
    from verification.orchestrator import VerificationOrchestrator

    verif_repo = None
    if with_repo:
        from state_machine.db.connection import open as open_db
        from state_machine.repositories.verification_repository import (
            VerificationRepository,
        )

        verif_repo = VerificationRepository(open_db(str(plan_env["db_path"])))

    return VerificationOrchestrator(
        plan_env["plan_dir"], plan_env["project_dir"], coding_tool=tool,
        verif_repo=verif_repo,
    )


def test_phase_2_quota_leaves_the_round_as_the_typed_signal(plan_env):
    """Phase 2's quota exhaustion is not turned into a FAILED envelope.

    2026-12-12 (review round 2, findings 2 and 7 — BLOCKING).  Phase 1
    succeeds here: the plan is on disk and is reused, so the round really
    reaches Phase 2, and the verification point's own dispatch is the one
    that runs out of budget.

    The old behaviour: ``run_full_verification`` caught the signal,
    wrote every verification point FAILED and persisted the envelope as
    ``plan_verification.execution_results``.  The round then carried on
    into Phase 3 and reported ``overall_status = FAILED`` — a statement
    about the product that the providers never had room to make — and
    the orchestrator's park arm never fired, because the round looked
    CONCLUDED.

    The signal has to leave the round as itself, so the round above can
    park on it.
    """
    _write_disk_plan(plan_env["plan_dir"])

    orch = _orchestrator_for(plan_env, _QuotaTool(), with_repo=True)

    with pytest.raises(QuotaWaitExhausted):
        orch.start_verification_cycle(round_number=ROUND_N, resume=True)

    row = _verification_row(plan_env["db_path"])
    assert row["verification_status"] not in (
        "failed", "passed", "loop_stopped",
    ), (
        "a quota exhaustion must not write a terminal verdict on the row — "
        f"the row is where the park writes (got {row['verification_status']!r})"
    )
    assert not row.get("execution_results"), (
        "the FAILED envelope must not be written for a round that ran out "
        "of budget — it is a statement about the product, made by a "
        f"provider that had no room to say anything (got "
        f"{row.get('execution_results')!r})"
    )
    assert not (plan_env["plan_dir"] / "verification_report.json").exists(), (
        "the round produced NO verdict — a report on disk is a verdict, and "
        "the providers had no room to make one"
    )

    # And the park is REACHABLE from where Phase 2 left the round: the
    # production park writes the row and moves the phase, and a round
    # that ends with the typed signal in its hands is exactly the round
    # the park is for.
    verification_loop._park_round_for_quota_exhaustion(
        PLAN_ID, ROUND_N, _quota_signal(),
    )
    parked = _verification_row(plan_env["db_path"])
    assert parked["verification_status"] == QUOTA_WAIT_PHASE, (
        "the park must be reachable from where Phase 2 left the round — the "
        "row is where the park writes (got "
        f"{parked['verification_status']!r})"
    )
    assert _routing_phase(plan_env["db_path"]) == QUOTA_WAIT_PHASE, (
        "the parked round must also move the routing phase — a row that "
        "says parked while the phase says otherwise is a round nobody can "
        f"resume (got {_routing_phase(plan_env['db_path'])!r})"
    )


def test_without_the_arm_the_round_writes_the_failed_envelope(plan_env):
    """NEGATIVE CONTROL — without the arm, the round reports FAILED.

    The fix's decision point is the ``except QuotaWaitExhausted`` arm in
    ``run_full_verification``.  Neutralise it — the raised signal is no
    longer an instance of the class the arm names — and the generic arm
    runs again: the FAILED envelope is built and persisted, and the round
    concludes instead of parking.

    2026-12-13 (review round 3).  The recognition is no longer ONE arm
    whose name can be neutralised by patching a type: the shared
    classifier (:func:`coding_tool.quota_exhaustion_signal`) now answers
    in more arms — it recognises the scene gate's
    ``SceneProviderUnavailable`` (whose two capacity reasons say the same
    fact as a capacity ``ApiError``) and it passes the typed signal
    through unchanged.  So the classifier is neutralised as well.

    The control's CLAIM is unchanged — "without the quota recognition,
    the round writes the FAILED envelope" — and it is now STRONGER: it
    removes EVERY decision point instead of one.  Its assertions are
    byte-for-byte the ones below; only the neutralisation grew.
    """
    _write_disk_plan(plan_env["plan_dir"])

    class _NeverMatches(Exception):
        """Nothing is an instance of this — the arm cannot match."""

    import verification_agent as verification_agent_module

    original = verification_agent_module.QuotaWaitExhausted
    verification_agent_module.QuotaWaitExhausted = _NeverMatches
    original_signal = (
        verification_agent_module.Orchestrator._quota_exhaustion_signal
    )
    verification_agent_module.Orchestrator._quota_exhaustion_signal = (
        lambda self, exc: None
    )
    try:
        orch = _orchestrator_for(plan_env, _QuotaTool(), with_repo=True)

        report = orch.start_verification_cycle(
            round_number=ROUND_N, resume=True,
        )
    finally:
        verification_agent_module.QuotaWaitExhausted = original
        verification_agent_module.Orchestrator._quota_exhaustion_signal = (
            original_signal
        )

    assert report is not None, (
        "without the arm the round CONCLUDES — the signal was swallowed and "
        "the round carries on into Phase 3"
    )
    status = str(
        report.get("overall_status") or report.get("status") or ""
    ).upper()
    assert "FAILED" in status, (
        "without the arm the round reports FAILED — a statement about the "
        f"product that the providers never had room to make (got {status!r})"
    )
    row = _verification_row(plan_env["db_path"])
    envelope = row.get("execution_results") or {}
    statuses = [
        str(item.get("status") or "")
        for item in (envelope.get("execution_results") or [])
        if isinstance(item, dict)
    ] if isinstance(envelope, dict) else []
    assert "FAILED" in statuses, (
        "without the arm the FAILED envelope is written and persisted — "
        f"that is the behaviour the fix replaced (statuses={statuses!r})"
    )


# ---------------------------------------------------------------------------
# 3. The reap's quota branch cleans up after itself
# ---------------------------------------------------------------------------


def test_the_quota_reap_clears_the_handle_and_releases_the_connection(
    plan_env, monkeypatch,
):
    """A parked round leaves no handle and no open connection behind.

    2026-12-12 (review round 2, finding 3).  The quota branch returned
    BEFORE the cleanup every other exit path does, and the two things it
    left behind were not harmless:

    * the **handle** — the watchdog tips every 30 seconds, and a handle
      whose child process is gone made it enter the reap AGAIN.  The
      second reap pumped the facts from the START, so the round's
      verdicts were applied again and again;
    * the **connection** — the plan's long-lived state.db connection was
      never released on this path, and every parked round leaked one.
    """
    from routes import verification as routes_verification
    import verification_worker as worker_mod

    class _FinishedProcess:
        """A child process that is gone — the reap's reason to run."""

        def poll(self) -> int:
            return worker_mod.EXIT_QUOTA_WAIT

    class _Handle:
        def __init__(self) -> None:
            self.process = _FinishedProcess()
            self.pid = 4242

    handle = _Handle()
    server_mod._verification_handles[str(PLAN_ID)] = handle
    server_mod._verification_state[str(PLAN_ID)] = {
        "process": handle.process, "pid": 4242,
    }

    pumped: List[Any] = []
    real_pump = routes_verification.pump_verification_facts

    def _spy_pump(*args: Any, **kwargs: Any) -> Any:
        pumped.append((args, kwargs))
        return real_pump(*args, **kwargs)

    monkeypatch.setattr(
        routes_verification, "pump_verification_facts", _spy_pump,
    )

    outcome = routes_verification.reap_verification_round(
        PLAN_ID, server_mod._verification_state.get(str(PLAN_ID)),
    )

    assert outcome is not None, (
        "the reap must conclude the round — the child's exit status is the "
        "fact"
    )
    assert outcome.get("status") == "quota_exhausted", (
        "the round parked, it did not fail (got "
        f"{outcome.get('status')!r})"
    )
    assert server_mod._verification_worker_handle(PLAN_ID) is None, (
        "the parked round's handle must go away — a handle whose child is "
        "gone makes the watchdog reap the same round again"
    )

    # The second tip: nothing is reaped, so nothing is pumped again.
    second = routes_verification.reap_verification_round(
        PLAN_ID, server_mod._verification_state.get(str(PLAN_ID)),
    )
    assert second is None, (
        "the second tip must find no round to reap — the handle is gone "
        f"(got {second!r})"
    )
    assert len(pumped) == 1, (
        "the facts must be pumped exactly once — a second pump replays the "
        f"round's verdicts from the start (pumped={len(pumped)})"
    )


def test_without_the_cleanup_the_watchdog_reaps_the_same_round_again(
    plan_env, monkeypatch,
):
    """NEGATIVE CONTROL — without the cleanup, the handle survives.

    The fix's ONE decision point is the quota branch's cleanup.  Neutralise
    it and the handle stays: the next watchdog tip finds it, the round is
    reaped a second time, and the facts are pumped again — the verdict
    count grows with every tick.
    """
    from routes import verification as routes_verification
    import verification_worker as worker_mod

    class _FinishedProcess:
        def poll(self) -> int:
            return worker_mod.EXIT_QUOTA_WAIT

    class _Handle:
        def __init__(self) -> None:
            self.process = _FinishedProcess()
            self.pid = 4242

    handle = _Handle()
    server_mod._verification_handles[str(PLAN_ID)] = handle
    server_mod._verification_state[str(PLAN_ID)] = {
        "process": handle.process, "pid": 4242,
    }

    monkeypatch.setattr(
        server_mod,
        "_clear_verification_handle",
        lambda *args, **kwargs: None,
    )

    routes_verification.reap_verification_round(
        PLAN_ID, server_mod._verification_state.get(str(PLAN_ID)),
    )

    assert server_mod._verification_worker_handle(PLAN_ID) is not None, (
        "without the cleanup the handle survives — that is the behaviour "
        "the fix replaced"
    )


# ---------------------------------------------------------------------------
# 4. The chain's answer is all-or-nothing
# ---------------------------------------------------------------------------


def test_a_chain_with_one_unknown_member_is_not_a_manual_topup():
    """A member nobody can meter is an unknown, not a hard cap.

    2026-12-12 (review round 2, finding 4).  The chain ``[A, B]`` with A
    at a hard cap and B without a reading used to answer A's
    ``manual_topup`` — while the executor's own rule
    (:func:`coding_tool._raise_if_all_blocked_are_manual_topup`) requires
    EVERY member to be a hard cap before it claims one.  The two sides
    disagreed about the same chain, and the disagreement was the
    expensive one: a claim that a person has to buy credits, made on a
    reading the product does not have.
    """
    quota_map = {PROVIDER: _hard_cap_reading(PROVIDER)}
    exc = ApiError(CAPACITY_402_TEXT, status="402")

    wait = coding_tool._chain_quota_wait(
        [PROVIDER, "A Provider Nobody Meters"], quota_map, exc,
    )

    assert wait.kind != WAIT_MANUAL_TOPUP, (
        "a chain with a member whose reading is missing must not answer "
        f"manual_topup (got {wait.kind!r})"
    )

    # The two sides must agree about the same chain.
    raised = False
    try:
        coding_tool._raise_if_all_blocked_are_manual_topup(
            [PROVIDER, "A Provider Nobody Meters"], quota_map,
            scene="execution",
        )
    except QuotaWaitExhausted:
        raised = True
    assert not raised, (
        "the executor does not escalate this chain — so the chain's own "
        "answer must not claim a hard cap either"
    )


def test_a_chain_of_hard_caps_is_still_a_manual_topup():
    """Every member at a hard cap IS a manual top-up — the rule, unchanged."""
    quota_map = {
        "A": _hard_cap_reading("A"),
        "B": _hard_cap_reading("B"),
    }
    exc = ApiError(CAPACITY_402_TEXT, status="402")

    wait = coding_tool._chain_quota_wait(["A", "B"], quota_map, exc)

    assert wait.kind == WAIT_MANUAL_TOPUP, (
        "the all-or-nothing rule must not have become a never rule (got "
        f"{wait.kind!r})"
    )


# ---------------------------------------------------------------------------
# 5. The production path's quota arm is the load-bearing one
# ---------------------------------------------------------------------------


def _exceptions_of(source: str, func_name: str) -> List[str]:
    """The exception types the named function catches."""
    tree = ast.parse(textwrap.dedent(source))
    for node in ast.walk(tree):
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and (
            node.name == func_name
        ):
            caught: List[str] = []
            for child in ast.walk(node):
                if isinstance(child, ast.ExceptHandler) and child.type is not None:
                    caught.append(ast.unparse(child.type))
            return caught
    raise AssertionError(f"{func_name} not found")


def test_the_production_quota_arm_is_the_one_that_carries_the_signal():
    """The arm that re-raises the quota signal is on the production path.

    2026-12-12 (review round 2, finding 5).  ``verification_executor``'s
    ``_run_single_vp`` used to carry a quota arm — and it was DEAD CODE:
    the production path goes through the ``_item_runner`` closure, which
    calls the sub-agent runner directly.  A reader who trusted the arm
    would believe the signal was handled at that layer, and it was not.

    The load-bearing arms are ``verification_agent``'s
    ``_run_single_vp_async`` (the VP layer) and ``base_executor``'s item
    layer and gather (the round layer).  This pins all three, and pins
    the dead arm's absence.
    """
    agent_caught = _exceptions_of(
        inspect.getsource(va.Orchestrator._run_single_vp_async),
        "_run_single_vp_async",
    )
    assert any("QuotaWaitExhausted" in name for name in agent_caught), (
        "the VP layer must re-raise the typed quota signal — it is the "
        f"arm the production path depends on (caught={agent_caught!r})"
    )

    executor_caught = _exceptions_of(
        inspect.getsource(verification_executor.VerificationExecutor._run_single_vp),
        "_run_single_vp",
    )
    assert not any("QuotaWaitExhausted" in name for name in executor_caught), (
        "the executor's own per-VP method is NOT on the production path — "
        "an arm there is dead code that reads like a safety net "
        f"(caught={executor_caught!r})"
    )

    base_source = Path(__file__).resolve().parent.parent.parent / "base_executor.py"
    base_caught = _exceptions_of(
        base_source.read_text(encoding="utf-8"), "_execute_one_item",
    )
    assert any("QuotaWaitExhausted" in name for name in base_caught), (
        "the item layer must re-raise the typed quota signal (caught="
        f"{base_caught!r})"
    )


def test_the_item_runner_does_not_go_through_the_dead_method():
    """The production dispatch does not call the dead per-VP method.

    The closure in ``VerificationExecutor.__init__`` is what
    ``BaseExecutor.run`` drives; it calls the sub-agent runner directly.
    That is WHY the quota arm in ``_run_single_vp`` was dead.
    """
    tree = ast.parse(textwrap.dedent(
        inspect.getsource(verification_executor.VerificationExecutor.__init__)
    ))
    called = {
        node.func.attr
        for node in ast.walk(tree)
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute)
    } | {
        node.func.id
        for node in ast.walk(tree)
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Name)
    }
    assert "sub_agent_runner" in called, (
        "the item runner closure must call the sub-agent runner directly "
        f"(called={sorted(called)!r})"
    )
    assert "_run_single_vp" not in called, (
        "the production dispatch must not go through the dead per-VP "
        "method — that is what made its quota arm dead code "
        f"(called={sorted(called)!r})"
    )


# ---------------------------------------------------------------------------
# 6. A parked round ends: its services go away
# ---------------------------------------------------------------------------


def test_the_auto_loop_parks_the_round_and_reaps_its_services(
    auto_plan_env, monkeypatch,
):
    """The AUTO path parks the round and ends it — the way the repair does.

    2026-12-12 (review round 2, finding 6 — the auto-loop half).  The
    finding names the auto-loop's OWN catch arm
    (:func:`verification_loop._run_auto_verification_loop_inner`), and
    the repair path's arm was the one under test.  The two are separate
    arms with separate decisions, so the auto-loop's was untested: a
    park that only the repair path performs is a park the production
    default (``POST /start`` with ``auto_fix=true``) never reaches.

    What the arm has to do, all of it observable:

    * the round is PARKED — the row says ``waiting_for_quota`` and the
      plan's OWN routing phase moves with it, so the resume is admitted;
    * the round is OVER — the services the round started are reaped
      instead of staying resident for the whole quota window;
    * the round is RESUMABLE — the start path admits the parked plan
      and picks the SAME round back up.

    The whole production path is walked: the route, the auto-loop, the
    dispatch, the orchestrator, the agent.  The fault is injected at the
    tool's own boundary — the same place the product injects it — so
    everything above the tool is production code.
    """
    from routes import verification as routes_verification

    _install_reading(monkeypatch, _exhausted_window_reading())
    monkeypatch.setattr(
        server_mod, "create_coding_tool", lambda *a, **k: _capacity_tool(),
    )
    monkeypatch.setattr(
        server_mod, "_get_project_dir", lambda pid: auto_plan_env["project_dir"],
    )

    reaped: List[Any] = []
    monkeypatch.setattr(
        server_mod,
        "_reap_managed_services",
        lambda *args, **kwargs: reaped.append((args, kwargs)),
    )

    request = server_mod.StartVerificationRequest(auto_fix=True)
    result = routes_verification.start_verification(PLAN_ID, request)
    assert not isinstance(result, dict) or result.get("status") != "failed", (
        f"the start must not answer a failed round (got {result!r})"
    )

    _wait_for_the_round_to_settle(auto_plan_env)

    row = _verification_row(auto_plan_env["db_path"])
    assert row["verification_status"] == QUOTA_WAIT_PHASE, (
        "the auto-loop's own catch arm must PARK the round — a generic "
        "failure here is a statement about the product that the providers "
        f"never had room to make (got {row['verification_status']!r})"
    )
    assert _routing_phase(auto_plan_env["db_path"]) == QUOTA_WAIT_PHASE, (
        "the auto-loop's park must move the routing phase too — without it "
        "the parked round is a round nobody can resume "
        f"(got {_routing_phase(auto_plan_env['db_path'])!r})"
    )
    assert reaped, (
        "a parked round is over — the services it started have no user for "
        "the whole quota window, and the resume brings its own"
    )

    # And the parked round is resumable: the start path admits it and
    # picks the SAME round back up.
    answer = routes_verification.start_verification(PLAN_ID, None)
    status = getattr(answer, "status_code", 200)
    assert status < 400, (
        "the auto-loop's parked round must be resumable ("
        f"status={status!r}, body={getattr(answer, 'body', answer)!r})"
    )
    assert answer["round"] == ROUND_N, (
        "the parked round must resume IN PLACE (got "
        f"{answer.get('round')!r})"
    )


def test_the_parked_round_is_still_resumable_when_its_teardown_lingers(
    auto_plan_env, monkeypatch,
):
    """NEGATIVE CONTROL — a slow teardown must not make the round unresumable.

    2026-12-14 (VP-027).  The case above asserts that a parked round is
    resumable, but it WAITED for the parked STATUS — and that status is
    published while the round is still winding down.  The round's own
    end sequence (close the ledger, release the owner, REAP the
    services) runs AFTER the publication, and the round's thread dies
    only after all of that.

    So a wait that reads the published status can hand the plan back to
    the start path while the round still holds it, and the start path
    answers ``409 EXECUTOR_RUNNING`` for a plan whose round is still
    running.  That is the shard-level failure CI run 49159436763
    recorded in unit-02.

    This case pins that interleaving DETERMINISTICALLY instead of
    leaving it to the scheduler: the round's own teardown — the reap of
    the services the round started — is given a bounded linger, so the
    round is still ALIVE after it has published the parked status.  A
    wait that reads the published status resumes the plan while the
    round still holds it and is refused; a wait that reads the round's
    TERMINAL condition waits the teardown out, and the resume is
    admitted and picks the same round back up.
    """
    import time

    from routes import verification as routes_verification

    _install_reading(monkeypatch, _exhausted_window_reading())
    monkeypatch.setattr(
        server_mod, "create_coding_tool", lambda *a, **k: _capacity_tool(),
    )
    monkeypatch.setattr(
        server_mod, "_get_project_dir", lambda pid: auto_plan_env["project_dir"],
    )

    reaped: List[Any] = []

    def _lingering_reap(*args: Any, **kwargs: Any) -> None:
        # The round's OWN teardown, and it runs INSIDE the round's
        # thread, right after the round published its parked status: for
        # the length of this sleep the round is still alive and still
        # holds the plan.
        time.sleep(1.0)
        reaped.append((args, kwargs))

    monkeypatch.setattr(
        server_mod, "_reap_managed_services", _lingering_reap,
    )

    request = server_mod.StartVerificationRequest(auto_fix=True)
    routes_verification.start_verification(PLAN_ID, request)

    _wait_for_the_round_to_settle(auto_plan_env)

    row = _verification_row(auto_plan_env["db_path"])
    assert row["verification_status"] == QUOTA_WAIT_PHASE, (
        "the negative control only means something while the round really "
        "parks (got "
        f"{row['verification_status']!r})"
    )

    # The parked round is resumable EVEN SO: the start path admits it
    # and picks the SAME round back up.
    answer = routes_verification.start_verification(PLAN_ID, None)
    status = getattr(answer, "status_code", 200)
    assert status < 400, (
        "the auto-loop's parked round must be resumable even while its "
        "teardown is still running ("
        f"status={status!r}, body={getattr(answer, 'body', answer)!r})"
    )
    assert answer["round"] == ROUND_N, (
        "the parked round must resume IN PLACE (got "
        f"{answer.get('round')!r})"
    )


def test_without_the_phase_move_the_auto_parked_round_is_refused(
    auto_plan_env, monkeypatch,
):
    """NEGATIVE CONTROL — without the phase move, the auto-park 409s.

    The fix's ONE decision point on this path is the park's
    ``_move_plan_to_quota_wait`` call.  Neutralise it and the routing
    phase stays where the round left it (``verification_running``), so
    the start path refuses the parked plan — which is the behaviour the
    fix replaced.
    """
    from routes import verification as routes_verification

    _install_reading(monkeypatch, _exhausted_window_reading())
    monkeypatch.setattr(
        server_mod, "create_coding_tool", lambda *a, **k: _capacity_tool(),
    )
    monkeypatch.setattr(
        server_mod, "_get_project_dir", lambda pid: auto_plan_env["project_dir"],
    )
    monkeypatch.setattr(
        verification_loop,
        "_move_plan_to_quota_wait",
        lambda *args, **kwargs: False,
    )

    request = server_mod.StartVerificationRequest(auto_fix=True)
    routes_verification.start_verification(PLAN_ID, request)

    _wait_for_the_round_to_settle(auto_plan_env)

    row = _verification_row(auto_plan_env["db_path"])
    assert row["verification_status"] == QUOTA_WAIT_PHASE, (
        "the negative control only means something while the round really "
        "parks (got "
        f"{row['verification_status']!r})"
    )
    assert _routing_phase(auto_plan_env["db_path"]) != QUOTA_WAIT_PHASE, (
        "the negative control only means something while the phase really "
        f"stays where it was (got {_routing_phase(auto_plan_env['db_path'])!r})"
    )

    answer = routes_verification.start_verification(PLAN_ID, None)
    status = getattr(answer, "status_code", None)
    assert status == 409, (
        "without the phase move the parked plan is refused — that is the "
        f"behaviour the fix replaced (status={status!r})"
    )
    # The refusal must come from the PHASE, not from the executor.  The
    # wait above waited for the round's END, so nothing is running any
    # more and the only thing left to refuse the start is the routing
    # phase the fix was supposed to move.  A bare 409 cannot say which
    # gate refused — and under the OLD wait (which read the published
    # status) the round was still alive, so the 409 could have been
    # ``EXECUTOR_RUNNING`` for the wrong reason.
    assert _refusal_code(answer) == "STATE_NOT_ALLOWED", (
        "the refusal must be the phase's — the round is over, so the "
        "executor cannot be what refused the start (got "
        f"{_refusal_code(answer)!r})"
    )


#: The statuses that mean the round has reached an ENDING of its own.
_SETTLED_STATUSES = (
    QUOTA_WAIT_PHASE, "failed", "passed", "loop_stopped",
)


def _wait_for_the_round_to_settle(plan_env, timeout: float = 30.0) -> None:
    """Wait for the round's TERMINAL condition — not for a published status.

    The auto path runs the round in a thread, so the assertion has to
    wait for the round to be OVER rather than read it the instant the
    request returned.

    2026-12-14 (VP-027).  The round PUBLISHES its parked status while
    it is still winding down: the status is written first, and only
    then does the round close its ledger, release its owner and REAP
    its services — and only after all of that does its thread die.

    So the parked status is a fact about the MIDDLE of the round, not
    about its end.  A wait that reads it can hand the plan back to the
    start path while the round still holds the plan, and the start
    path answers ``409 EXECUTOR_RUNNING`` for a plan whose round is
    still running.  That is the shard-level failure CI run 49159436763
    recorded in unit-02 — the same shape as the one in
    ``test_execution_status_stopping.py`` ("the finalize clears it after
    the reap and the requeue, so the assertion lost the race under CI
    load").

    The terminal condition is therefore the ONE the start path itself
    reads — the facts that decide whether the plan is still occupied:

    * ``_verification_process_is_alive`` — the round's own handle;
    * ``_verification_start_in_progress`` — a start being served here;
    * the plan's round lease — a lease held by ANOTHER process.

    A lease of THIS process never blocks (its holder is us — see
    ``routes/verification._round_lease_state``), so the third fact
    normally holds by itself; it is read anyway, because a lease
    another process holds is a round this process cannot see.

    A wait that times out has to say WHICH fact was still true: "the
    status never settled" and "the round's thread is still alive" are
    different failures, and a reader who cannot tell them apart
    cannot tell which one to fix.
    """
    import time

    from routes.verification import _round_lease_state

    deadline = time.monotonic() + timeout
    facts: Dict[str, Any] = {}
    while time.monotonic() < deadline:
        record = server_mod._verification_legacy_state.get(PLAN_ID) or {}
        status = str(record.get("verification_status") or "")
        alive = bool(server_mod._verification_process_is_alive(PLAN_ID))
        starting = bool(server_mod._verification_start_in_progress(PLAN_ID))
        lease = _round_lease_state(server_mod._plan_dir(PLAN_ID))
        blocking = bool(lease.get("blocking"))
        facts = {
            "status": status,
            "the round's handle is alive": alive,
            "a start is being served here": starting,
            "the round lease is blocking": blocking,
        }
        if (
            status in _SETTLED_STATUSES
            and not alive
            and not starting
            and not blocking
        ):
            return
        time.sleep(0.05)
    raise AssertionError(
        f"the round did not settle within {timeout}s — "
        f"a settled status is one of {sorted(_SETTLED_STATUSES)!r}, and "
        f"the facts the start path reads are {facts!r}"
    )


def test_a_parked_round_reaps_the_services_it_started(plan_env, monkeypatch):
    """A parked round is over — the services it started are reaped.

    2026-12-12 (review round 2, finding 6).  A parked round is a round
    that ENDED: it is waiting for the window, not working.  The repair
    path's park left the round instance's exit reading "not terminal", so
    the services the instance had started stayed up for the whole quota
    window — a plan whose dev servers keep running with nobody using
    them, for hours.
    """
    _install_reading(monkeypatch, _exhausted_window_reading())
    monkeypatch.setattr(
        server_mod, "create_coding_tool", lambda *a, **k: _capacity_tool(),
    )

    reaped: List[Any] = []
    monkeypatch.setattr(
        server_mod,
        "_reap_managed_services",
        lambda *args, **kwargs: reaped.append((args, kwargs)),
    )

    callback = verification_loop._make_repair_on_complete(
        PLAN_ID, plan_env["project_dir"],
    )
    callback(0)

    assert reaped, (
        "a parked round must end terminal — the services it started have "
        "no user for the whole quota window, and the resume brings its own"
    )


def test_without_the_terminal_end_the_services_stay(plan_env, monkeypatch):
    """NEGATIVE CONTROL — without the terminal end, nothing is reaped.

    The fix's ONE decision point is the ``_instance_terminal = True`` the
    park arms set.  Neutralise it and the instance's exit reads "a
    hand-off", so the services stay up.
    """
    _install_reading(monkeypatch, _exhausted_window_reading())
    monkeypatch.setattr(
        server_mod, "create_coding_tool", lambda *a, **k: _capacity_tool(),
    )

    reaped: List[Any] = []
    monkeypatch.setattr(
        server_mod,
        "_reap_managed_services",
        lambda *args, **kwargs: reaped.append((args, kwargs)),
    )
    monkeypatch.setattr(
        verification_loop,
        "_end_round_instance",
        lambda *args, **kwargs: None,
    )

    callback = verification_loop._make_repair_on_complete(
        PLAN_ID, plan_env["project_dir"],
    )
    callback(0)

    assert not reaped, (
        "without the terminal end the services are never reaped — that is "
        f"the behaviour the fix replaced (reaped={reaped!r})"
    )


# ---------------------------------------------------------------------------
# 7. The child's own exit code crosses the process boundary
# ---------------------------------------------------------------------------


def test_the_worker_answers_a_quota_exhaustion_with_its_own_exit_code(
    tmp_path,
):
    """The worker's OWN exit says "the chain ran dry", not "the round died".

    The production executor is a child process, and the typed signal has
    to cross that boundary as the worker's own exit code and its own
    fact — the parent's ``isinstance`` arms park the round on it.
    """
    import executor_facts
    import verification_worker as worker_mod

    plan_dir = tmp_path / "plans" / PLAN_ID
    plan_dir.mkdir(parents=True)
    config = worker_mod.WorkerConfig.from_env({
        worker_mod.ENV_PLAN_ID: PLAN_ID,
        worker_mod.ENV_EPOCH: "1",
        worker_mod.ENV_TOKEN: "token-recovery",
        worker_mod.ENV_PLAN_DIR: str(plan_dir),
        worker_mod.ENV_ROUND: str(ROUND_N),
        worker_mod.ENV_SEQ_START: "0",
    })

    def _run_out_of_budget(context: Any) -> Dict[str, Any]:
        raise _quota_signal()

    exit_code = worker_mod.run_worker(config, _run_out_of_budget)

    assert exit_code == worker_mod.EXIT_QUOTA_WAIT, (
        "the worker must answer a quota exhaustion with its own exit code "
        f"— a generic failure code is what the parent reads as a crash "
        f"(got {exit_code!r})"
    )
    rows = list(executor_facts.read_facts(plan_dir))
    kinds = [str(row.get("kind") or "") for row in rows]
    assert worker_mod.FACT_ROUND_QUOTA_EXHAUSTED in kinds, (
        f"the child's ending must be its own fact (kinds={kinds!r})"
    )
    assert worker_mod.FACT_ROUND_FAILED not in kinds, (
        f"a quota exhaustion is not a failed round (kinds={kinds!r})"
    )


# ---------------------------------------------------------------------------
# The park line says WHO was empty
# ---------------------------------------------------------------------------


def test_the_park_line_carries_each_providers_reading(plan_env, caplog):
    """The park line says what each provider's meter said.

    2026-12-19.  The park line named the providers and the length of
    the wait, and that was all: an operator reading it hours later could
    not tell whether the provider that had just hit the wall was the
    only one that was empty.  The rows travel with the line now.

    The line is read from the LOG — the place an operator actually
    looks — so the assertion is on the line, not on a return value.
    """
    signal = QuotaWaitExhausted(
        providers=["MiniMax Token Plan Apple", "MiniMax Token Plan Huawei"],
        waited_sec=0.0,
        kind=WAIT_WINDOW,
        wait_sec=6203.0,
        readings=[
            {
                "provider": "MiniMax Token Plan Apple",
                "exhausted": True,
                "remaining_pct": 0.0,
                "exhausted_tier": "five_hour",
                "resets_at": "2026-12-19T09:30:00+00:00",
                "unreadable": False,
            },
            {
                "provider": "MiniMax Token Plan Huawei",
                "exhausted": True,
                "remaining_pct": 0.0,
                "exhausted_tier": "five_hour",
                "resets_at": "2026-12-19T09:30:00+00:00",
                "unreadable": False,
            },
        ],
    )

    with caplog.at_level(logging.WARNING, logger="server"):
        verification_loop._park_round_for_quota_exhaustion(
            PLAN_ID, ROUND_N, signal,
        )

    lines = [
        record.getMessage() for record in caplog.records
        if "[verification_quota_wait]" in record.getMessage()
    ]
    assert lines, (
        "the park line must be written (got "
        f"{[r.getMessage() for r in caplog.records]!r})"
    )
    line = lines[0]
    assert "readings=" in line, (
        f"the park line must carry the readings (got {line!r})"
    )
    assert "MiniMax Token Plan Apple" in line, (
        f"the readings must name the providers (got {line!r})"
    )
    assert "five_hour" in line, (
        f"the readings must carry the tier that tripped (got {line!r})"
    )
