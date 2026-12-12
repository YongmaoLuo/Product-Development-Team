"""2026-12-13 (review round 3): the quota signal's LAST six exits.

Background
----------
The first review round gave the verification side the executor's answer to
"the provider chain ran out of budget": the round is **parked** under
``waiting_for_quota``, its round number and the verdicts it already
collected are kept, and ``quota_resume.resume_verification`` continues that
round in place once the window reopens.

The second review closed the loop in seven places.  The third review found
six **corners** — branches where the park signal was swallowed or rewritten
into a verdict on its way out:

1. the re-dispatch of a blocked point turned a quota exhaustion into a
   ``FAILED`` envelope (:meth:`verification_agent.Orchestrator._dispatch_vps_again`);
2. the scene gate's ``SceneProviderUnavailable`` was not classified as a
   capacity refusal on the verification side at all — the plan generation,
   the report generation and the verification point's own dispatch all
   turned it into a minimal plan / a ``FAILED`` verdict;
3. the re-dispatch of a deferred gate layer dropped the quota inside
   ``asyncio.gather(..., return_exceptions=True)`` and still recorded the
   layer as dispatched;
4. the park moved the routing phase even when the repository **refused**
   the park (a terminal row — the operator's own stop), so the plan said
   "parked" and "stopped" at the same time and could never be resumed;
5. the hard-timeout split swallowed a quota exhaustion and answered
   "do not split", which the caller records as a ``timeout`` verdict;
6. the plan translation wrapped a quota exhaustion in
   ``TranslationError``, and the route answered 422
   ``verification_plan_translation_failed`` — a permanent judgement about a
   human-reviewed document, for a provider that was merely out of room.

Every finding here has a **negative control**: with the fix's own decision
point neutralised, the very same fault injection has to land on the old
behaviour again.  A test that cannot go red proves nothing.

Hermeticity
-----------
Everything lives inside ``tmp_path``: the plan directory, the state
database, the routing row.  The operator's own ``state.db`` is never
touched — the tests point ``PDT_STATE_DB_PATH`` at their own file.  No
provider is contacted: the fault is injected at the tool's own boundary
and at the executor's runner, which is where the product injects it.
"""

from __future__ import annotations

import asyncio
import json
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
from capacity_wait import WAIT_WINDOW, QuotaWaitExhausted  # noqa: E402
from coding_tool import SceneProviderUnavailable  # noqa: E402
from plan_status import QUOTA_WAIT_PHASE  # noqa: E402
from provider_order import SHAPE_ROLLING, ProviderQuota  # noqa: E402
from tests.fixtures.authority_harness import insert_plan_routing_row  # noqa: E402


#: The plan this file drives.
PLAN_ID = "20261213-verification-quota-wait-edges"

#: The round the seeded plan is on.
ROUND_N = 2

#: The provider the fault is injected on.
PROVIDER = "MiniMax Token Plan Huawei"

#: The scene gate's reason that means "the provider side has no room".
SCENE_GATE_CAPACITY_REASON = "all_candidates_skipped"

#: The scene gate's reason that means "the routing table approves nobody".
SCENE_GATE_CONFIG_REASON = "no_tier_match"


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _quota_signal() -> QuotaWaitExhausted:
    """The typed signal the providers' refusal becomes."""
    return QuotaWaitExhausted(
        providers=[PROVIDER], waited_sec=0.0,
        kind=WAIT_WINDOW, wait_sec=900.0,
    )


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


def _seed_plan(
    db_path: Path,
    plan_dir: Path,
    project_dir: Path,
    *,
    status: str = "running",
    phase: str = "verification_running",
) -> None:
    """Seed a plan that is mid-verification: a running round, a verdict.

    The routing row sits at ``verification_running`` — the phase the start
    path CASes a round into, and the phase a parked round used to stay at
    (which is what made the round impossible to resume).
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
            replace=True,
            current_phase=phase,
            updated_at="2026-12-13T00:00:00",
        )
        conn.execute(
            "INSERT OR REPLACE INTO plan_execution (plan_id, attempt_count, "
            "project_dir, exec_status, updated_at) VALUES (?, ?, ?, ?, ?)",
            (PLAN_ID, 1, str(project_dir), "running", "2026-12-13T00:00:00"),
        )
        # Re-seeding is allowed: the terminal-state case seeds the same
        # plan twice (once running, once stopped).
        conn.execute(
            "DELETE FROM plan_verification WHERE plan_id = ?", (PLAN_ID,),
        )
        VerificationRepository(conn).insert(
            PLAN_ID,
            status,
            round=ROUND_N,
            max_rounds=3,
            verdicts=[{"vp_id": "VP-001", "verdict": "fail"}],
            results={"pytest_summary": "1 failed"},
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
        row = VerificationRepository(conn).current(plan_id)
    finally:
        conn.close()
    assert row is not None, "the plan's verification row must still be there"
    return row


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


class _SceneGateTool:
    """A tool whose dispatch is refused by the SCENE GATE.

    The scene gate refuses with :class:`coding_tool.SceneProviderUnavailable`
    when no provider the scene's tier table approves can serve the call.
    No HTTP request was ever made — so the refusal is NOT an ``ApiError``,
    which is exactly why it used to escape the verification side's quota
    classification.

    ``reason`` picks which of the two kinds of refusal this is: the
    capacity reasons ("every provider is parked or out of width") or the
    configuration ones ("the tier table approves nobody").
    """

    def __init__(
        self,
        reason: str = SCENE_GATE_CAPACITY_REASON,
        fail_on: int = 1,
    ) -> None:
        self.current_call_provider = PROVIDER
        self.scene = "verification"
        self.reason = reason
        self.fail_on = fail_on
        self.calls = 0

    def _refuse(self) -> None:
        self.calls += 1
        if self.calls < self.fail_on:
            # The calls before the refusal are served: that is how a
            # refusal is aimed at ONE phase of the round (the plan
            # generation, the verification point's dispatch, the report).
            return {"verification_points": [], "overall_status": "PASSED"}
        raise SceneProviderUnavailable(
            "no provider this scene approves can serve the call",
            scene="verification",
            reason=self.reason,
            tier="verification",
            candidates=[PROVIDER],
        )

    def query_json(self, *args: Any, **kwargs: Any) -> Any:
        return self._refuse()

    def query(self, *args: Any, **kwargs: Any) -> Any:
        return self._refuse()

    def __getattr__(self, name: str) -> Any:
        def _noop(*args: Any, **kwargs: Any) -> Any:
            return None

        return _noop


def _neutralise_the_classifier(monkeypatch) -> None:
    """Make the ONE classifier answer "not a quota exhaustion".

    :func:`coding_tool.quota_exhaustion_signal` is the single place a
    provider refusal becomes the typed signal, and every caller bottoms
    out in it — the verification agent, the verification sub-agent, the
    route that translates a reviewed plan.  Neutralising it here
    therefore removes EVERY decision point at once, which is what a
    negative control has to do: the old behaviour comes back only when
    the whole recognition is gone, not when one call site is patched.
    """
    monkeypatch.setattr(
        coding_tool, "quota_exhaustion_signal", lambda *a, **k: None,
    )


def _agent_for(plan_env, tool) -> Any:
    """The production verification agent, wired to the fault-injecting tool."""
    return va.Orchestrator(
        plan_env["plan_dir"], plan_env["project_dir"], coding_tool=tool,
    )


def _orchestrator_for(plan_env, tool, with_repo: bool = False) -> Any:
    """The production round orchestrator, wired to the fault-injecting tool."""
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


# ---------------------------------------------------------------------------
# 1. The re-dispatch of a blocked point must not turn the quota into FAILED
# ---------------------------------------------------------------------------


def test_the_rerun_dispatch_propagates_the_quota_signal(plan_env):
    """A quota exhaustion in the RE-RUN is not a FAILED verdict.

    2026-12-13 (review round 3, finding 1).  ``_dispatch_vps_again`` runs
    the round's own dispatcher over the points that were blocked.  Its
    catch-all used to build a ``{"status": "FAILED"}`` envelope for ANY
    exception — the typed quota signal included.

    That envelope is a statement about the verification point ("it did not
    pass"), made by a provider that had no room to say anything, and it
    travels into the round's results table (``_merge_rerun_results`` /
    ``_record_rerun_verdict``): the round reads as CONCLUDED and the park
    arm never fires.  A five-hour window became a FAILED verdict.

    So the signal has to leave the re-run as itself, and the re-run must
    produce NO verdict for a point it never reached.
    """
    agent = _agent_for(plan_env, _QuotaTool())
    calls: List[str] = []

    async def _runner(vp: dict) -> Dict[str, Any]:
        calls.append(str(vp.get("id")))
        raise _quota_signal()

    agent._vp_dispatch_runner = _runner
    agent._executor_vps_by_id = {
        "VP-001": {"id": "VP-001", "title": "the blocked point"},
    }

    with pytest.raises(QuotaWaitExhausted):
        agent._dispatch_vps_again(["VP-001"])

    assert calls == ["VP-001"], (
        "the re-dispatch really ran — otherwise this test proves nothing "
        f"(got {calls!r})"
    )


def test_without_the_classification_the_rerun_writes_a_failed_envelope(
    plan_env, monkeypatch,
):
    """NEGATIVE CONTROL — without the classification, the re-run writes FAILED.

    The fix's decision point is the classifier call in the re-run's
    catch-all.  Neutralise it — the classifier answers "not a quota
    exhaustion" — and the same fault injection lands on the old behaviour:
    a FAILED envelope for a point nobody ever reached.
    """
    _neutralise_the_classifier(monkeypatch)

    agent = _agent_for(plan_env, _QuotaTool())

    async def _runner(vp: dict) -> Dict[str, Any]:
        raise _quota_signal()

    agent._vp_dispatch_runner = _runner
    agent._executor_vps_by_id = {
        "VP-001": {"id": "VP-001", "title": "the blocked point"},
    }

    verdicts = agent._dispatch_vps_again(["VP-001"])

    assert verdicts["VP-001"]["status"] == "FAILED", (
        "without the classification the re-run writes the FAILED envelope "
        f"for a point the providers never reached (got {verdicts!r})"
    )


# ---------------------------------------------------------------------------
# 2. The scene gate's capacity refusal is a quota exhaustion
# ---------------------------------------------------------------------------
#
# Three arms of the verification side used to swallow the refusal:
#
# * the PLAN GENERATION's generic arm  → a minimal plan;
# * the REPORT GENERATION's generic arm → a fallback report;
# * the VERIFICATION POINT's generic arm → a FAILED verdict.
#
# They are aimed one at a time here, because they are reached in sequence:
# the FIRST arm that sees the refusal decides what the round does, and a
# test that only ever reached the first one would leave the other two
# untested.  The call map of a round with a plan on disk is:
#
#   call 1, 2 → the verification point's own dispatch (Phase 2)
#   call 3    → the report (Phase 3)
#
# and a round with NO plan on disk spends calls 1..3 on the plan
# generation (Phase 1).


def _write_disk_plan(plan_dir: Path) -> None:
    """Write the verification plan Phase 1 reuses from disk.

    With a plan on disk, Phase 1 asks the model nothing — so the first
    LLM call the round makes belongs to the verification point's own
    dispatch, and the second phase boundary is reachable.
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


def test_the_scene_gate_refusal_in_the_plan_generation_is_not_a_minimal_plan(
    plan_env, monkeypatch,
):
    """The refusal in the PLAN GENERATION parks the round.

    2026-12-13 (review round 3, finding 2).  ``quota_exhaustion_signal``
    was only consulted in the two ``except ApiError`` arms.  The scene
    gate refuses with :class:`coding_tool.SceneProviderUnavailable` — no
    HTTP request was ever made, so it is not an ``ApiError`` — and it used
    to land in the generic arm, where it became a **minimal plan**: "we
    checked and there is nothing to check", said by a provider that had
    no room to say anything.

    The two CAPACITY reasons (``all_candidates_skipped`` /
    ``no_capacity``) say the same fact as a capacity ``ApiError`` does, so
    the round must PARK on them.

    This is the PRODUCTION entry: the round itself, and the fault is
    injected at the tool's own boundary.
    """
    _install_reading(monkeypatch, _exhausted_window_reading())
    _install_chain(monkeypatch, [PROVIDER])

    tool = _SceneGateTool()
    orch = _orchestrator_for(plan_env, tool, with_repo=True)

    with pytest.raises(QuotaWaitExhausted):
        orch.start_verification_cycle(round_number=ROUND_N, resume=True)

    assert tool.calls == 1, (
        "the refusal must be classified on the FIRST attempt — a retry "
        "budget spent on a prompt nobody can serve is a retry budget "
        f"burned (the tool was asked {tool.calls} times)"
    )

    plan_file = plan_env["plan_dir"] / "verification_plan.json"
    assert not plan_file.exists(), (
        "a minimal plan was written — that is the old behaviour: a plan "
        "that says nothing about why, standing in for 'come back later'"
    )
    report_file = plan_env["plan_dir"] / "verification_report.json"
    assert not report_file.exists(), (
        "the round carried on into Phase 3 — the refusal was swallowed by "
        "the plan generation"
    )

    row = _verification_row(plan_env["db_path"])
    assert row["verification_status"] not in ("failed", "passed", "loop_stopped"), (
        "a quota exhaustion must not write a terminal verdict on the row "
        f"(got {row['verification_status']!r})"
    )


def test_the_scene_gate_refusal_at_the_verification_point_lands_no_failed_verdict(
    plan_env, monkeypatch,
):
    """The refusal at the VERIFICATION POINT lands no FAILED verdict.

    The second arm of the finding: the verification point's own dispatch
    raises the scene gate's refusal, and the generic arm used to turn it
    into a FAILED verdict — a claim about the verification point, made by
    a provider that had no room to say anything, written into the round's
    results table.  The round then read as CONCLUDED and the park arm
    never fired.
    """
    _install_reading(monkeypatch, _exhausted_window_reading())
    _install_chain(monkeypatch, [PROVIDER])
    _write_disk_plan(plan_env["plan_dir"])

    tool = _SceneGateTool(fail_on=1)
    orch = _orchestrator_for(plan_env, tool, with_repo=True)

    with pytest.raises(QuotaWaitExhausted):
        orch.start_verification_cycle(round_number=ROUND_N, resume=True)

    row = _verification_row(plan_env["db_path"])
    envelope = row.get("execution_results") or {}
    statuses = [
        str(item.get("status") or "")
        for item in (envelope.get("execution_results") or [])
        if isinstance(item, dict)
    ] if isinstance(envelope, dict) else []
    assert "FAILED" not in statuses, (
        "the refusal at the verification point landed a FAILED verdict — a "
        "statement about the point, made by a provider that had no room "
        f"to say anything (statuses={statuses!r})"
    )


def test_the_scene_gate_refusal_at_the_report_produces_no_report(
    plan_env, monkeypatch,
):
    """The refusal at the REPORT produces no report.

    The third arm: the report generation's generic arm used to turn the
    refusal into a **fallback report** — "we looked and there was nothing
    to look at", on disk, where a reader takes it for the round's
    conclusion.
    """
    _install_reading(monkeypatch, _exhausted_window_reading())
    _install_chain(monkeypatch, [PROVIDER])
    _write_disk_plan(plan_env["plan_dir"])

    tool = _SceneGateTool(fail_on=3)
    orch = _orchestrator_for(plan_env, tool, with_repo=True)

    with pytest.raises(QuotaWaitExhausted):
        orch.start_verification_cycle(round_number=ROUND_N, resume=True)

    report_file = plan_env["plan_dir"] / "verification_report.json"
    assert not report_file.exists(), (
        "a fallback report was written — the round says it looked and "
        "found nothing, and it is said by a provider that had no room to "
        "say anything"
    )


def test_the_scene_gate_refusal_in_the_self_heal_lands_no_failed_verdict(
    plan_env, monkeypatch,
):
    """The refusal in the SELF-HEAL lands no FAILED verdict either.

    The sub-agent has TWO arms that used to recognise the typed signal by
    its type alone: the one that runs an attempt, and the one that runs
    the self-heal retry.  The self-heal arm is reached when the first
    attempt came back unusable — so the tool serves that call and refuses
    the SECOND one, which is the self-heal's.

    The same rule applies there: a capacity refusal is not a verdict, and
    the retry must not spend its budget on a prompt nobody can serve.
    """
    _install_reading(monkeypatch, _exhausted_window_reading())
    _install_chain(monkeypatch, [PROVIDER])
    _write_disk_plan(plan_env["plan_dir"])

    # The first call is SERVED (with an answer the audit cannot use, so
    # the self-heal runs); the second one is refused.
    tool = _SceneGateTool(fail_on=2)
    orch = _orchestrator_for(plan_env, tool, with_repo=True)

    with pytest.raises(QuotaWaitExhausted):
        orch.start_verification_cycle(round_number=ROUND_N, resume=True)

    row = _verification_row(plan_env["db_path"])
    envelope = row.get("execution_results") or {}
    statuses = [
        str(item.get("status") or "")
        for item in (envelope.get("execution_results") or [])
        if isinstance(item, dict)
    ] if isinstance(envelope, dict) else []
    assert "FAILED" not in statuses, (
        "the refusal in the self-heal landed a FAILED verdict — a "
        "statement about the point, made by a provider that had no room "
        f"to say anything (statuses={statuses!r})"
    )


def test_a_scene_gate_configuration_refusal_is_not_a_wait(plan_env, monkeypatch):
    """The CONFIGURATION reason is not a wait — it keeps its old handling.

    ``no_tier_match`` means "the tier table approves nobody".  Waiting
    cannot heal that, so it must NOT become a park: it keeps the minimal
    plan the generic arm has always produced.
    """
    _install_reading(monkeypatch, _exhausted_window_reading())
    _install_chain(monkeypatch, [PROVIDER])

    tool = _SceneGateTool(reason=SCENE_GATE_CONFIG_REASON)
    orch = _orchestrator_for(plan_env, tool, with_repo=True)

    report = orch.start_verification_cycle(round_number=ROUND_N, resume=True)

    assert report is not None, (
        "a configuration refusal is not a wait — the round concludes"
    )
    assert tool.calls, "the round really asked the model"


def test_without_the_classification_the_scene_gate_refusal_writes_a_report(
    plan_env, monkeypatch,
):
    """NEGATIVE CONTROL — without the classification, the round concludes.

    The fix's decision point is the classifier call.  Neutralise it — the
    classifier answers "not a quota exhaustion" — and the same fault
    injection lands on the old behaviour: the refusal is swallowed, the
    round carries on, and it concludes with a report.
    """
    _install_reading(monkeypatch, _exhausted_window_reading())
    _install_chain(monkeypatch, [PROVIDER])

    _neutralise_the_classifier(monkeypatch)

    tool = _SceneGateTool()
    orch = _orchestrator_for(plan_env, tool, with_repo=True)

    report = orch.start_verification_cycle(round_number=ROUND_N, resume=True)

    assert report is not None, (
        "without the classification the round CONCLUDES — the refusal was "
        "swallowed"
    )
    report_file = plan_env["plan_dir"] / "verification_report.json"
    assert report_file.exists(), (
        "without the classification the refusal is swallowed and the round "
        "CONCLUDES with a report — 'we looked and there was nothing to "
        "look at', said by a provider that had no room to say anything"
    )


# ---------------------------------------------------------------------------
# 3. The deferred gate layer's dispatch must not drop the quota
# ---------------------------------------------------------------------------


def _gate_vp(vp_id: str, method: str = "automated_test", **extra) -> Dict[str, Any]:
    """A verification point (the executor's schema)."""
    vp = {
        "id": vp_id,
        "method": method,
        "title": f"vp {vp_id}",
        "expected_result": "通过",
        "test_command": f"pytest tests/{vp_id}.py",
    }
    vp.update(extra)
    return vp


def _gate_plan(*vps: Dict[str, Any]) -> Dict[str, Any]:
    return {"vps": list(vps)}


def _gate_executor(plan: Dict[str, Any], tmp_path: Path, runner) -> Any:
    """A production executor with the given runner.

    The runner is the seam the product itself injects the fault at: the
    executor hands every verification point to it.
    """
    plan_dir = tmp_path / "plan"
    plan_dir.mkdir(parents=True, exist_ok=True)
    return verification_executor.VerificationExecutor(
        verification_plan=plan,
        plan_id=PLAN_ID,
        plan_dir=plan_dir,
        sub_agent_runner=runner,
        verif_repo=None,
        round_no=1,
    )


def _deferred_entries(executor) -> List[Dict[str, Any]]:
    """This round's DEFERRED ledger entries."""
    return [
        dict(verdict)
        for verdict in executor._current_round_bucket().values()
        if isinstance(verdict, dict)
        and str(verdict.get("status") or "") == "DEFERRED"
    ]


def test_the_deferred_gate_dispatch_propagates_the_quota_signal(tmp_path):
    """A quota exhaustion in a DEFERRED layer's dispatch is not swallowed.

    2026-12-13 (review round 3, finding 3).  The re-dispatch of a
    deferred gate layer gathers with ``return_exceptions=True`` — which
    puts every exception into the RESULT LIST instead of raising it.  The
    list was not even looked at, so a quota exhaustion was dropped there
    and the layer went on to be recorded as dispatched: the report then
    carried a DEFERRED layer that had never run, and the round judged
    FAILED.

    So the quota signal has to leave the dispatch, and the layer must stay
    "not run".
    """
    plan = _gate_plan(
        _gate_vp("VP-001"),
        _gate_vp(
            "VP-GATE", verification_phase=2, phase_order=1, title="全量 Nightly CI",
        ),
    )

    async def _first_runner(vp: Dict[str, Any]) -> Dict[str, Any]:
        if vp["id"] == "VP-001":
            return {
                "status": "BLOCKED",
                "reasons": ["VP-001 stub"],
                "evidence": {},
            }
        return {"status": "PASSED", "reasons": ["stub"], "evidence": {}}

    first = _gate_executor(plan, tmp_path, _first_runner)
    asyncio.run(first.run(max_parallel=1))
    assert first._verdicts["VP-GATE"]["status"] == "DEFERRED", (
        "the gate layer must be deferred for this test to mean anything"
    )

    # The executor is rebuilt (a resume / a new process): the in-memory
    # table of deferred layers is gone, the LEDGER still carries the
    # DEFERRED entry.  The blocker turns green, so the layer is due.
    gate_calls: List[str] = []

    async def _quota_runner(vp: Dict[str, Any]) -> Dict[str, Any]:
        gate_calls.append(str(vp["id"]))
        raise _quota_signal()

    second = _gate_executor(plan, tmp_path, _quota_runner)
    second.record_verdict(
        "VP-001",
        {"status": "PASSED", "reasons": ["重试通过"], "evidence": {}},
    )

    with pytest.raises(QuotaWaitExhausted):
        asyncio.run(second.rerun_deferred_gate_layers())

    assert "VP-GATE" in gate_calls, (
        "the layer really was dispatched (otherwise this proves nothing) — "
        f"got {gate_calls!r}"
    )
    assert second._verdicts["VP-GATE"]["status"] == "DEFERRED", (
        "the layer did not run — it must stay DEFERRED, not be recorded as "
        f"dispatched (got {second._verdicts['VP-GATE']['status']!r})"
    )
    reasons = " ".join(
        str(r) for r in (second._verdicts["VP-GATE"].get("reasons") or [])
    )
    assert "本轮未及派发" not in reasons, (
        "the layer's reason must not say the dispatch did not happen — the "
        "layer was never dispatched, so the round's own reason (the "
        "precondition is gone, it is still due) must stand (got "
        f"{reasons!r})"
    )


def test_without_the_check_the_deferred_gate_layer_is_recorded_as_dispatched(
    tmp_path, monkeypatch,
):
    """NEGATIVE CONTROL — without the check, the layer is "dispatched".

    The fix's decision point is the ``isinstance`` test on the gathered
    result.  Neutralise it — the class the test names is one nothing is an
    instance of — and the same fault injection lands on the old behaviour:
    the layer is recorded as dispatched and the round carries on.
    """
    class _NeverMatches(Exception):
        """Nothing is an instance of this — the check cannot match."""

    plan = _gate_plan(
        _gate_vp("VP-001"),
        _gate_vp(
            "VP-GATE", verification_phase=2, phase_order=1, title="全量 Nightly CI",
        ),
    )

    async def _first_runner(vp: Dict[str, Any]) -> Dict[str, Any]:
        if vp["id"] == "VP-001":
            return {
                "status": "BLOCKED",
                "reasons": ["VP-001 stub"],
                "evidence": {},
            }
        return {"status": "PASSED", "reasons": ["stub"], "evidence": {}}

    first = _gate_executor(plan, tmp_path, _first_runner)
    asyncio.run(first.run(max_parallel=1))

    async def _quota_runner(vp: Dict[str, Any]) -> Dict[str, Any]:
        raise _quota_signal()

    second = _gate_executor(plan, tmp_path, _quota_runner)
    second.record_verdict(
        "VP-001",
        {"status": "PASSED", "reasons": ["重试通过"], "evidence": {}},
    )

    original = verification_executor.QuotaWaitExhausted
    verification_executor.QuotaWaitExhausted = _NeverMatches
    try:
        dispatched = asyncio.run(second.rerun_deferred_gate_layers())
    finally:
        verification_executor.QuotaWaitExhausted = original

    assert "VP-GATE" in dispatched, (
        "without the check the layer is recorded as dispatched — that is "
        f"the behaviour the fix replaced (got {dispatched!r})"
    )


# ---------------------------------------------------------------------------
# 4. The park moves the routing phase only when the row really parked
# ---------------------------------------------------------------------------


def test_a_refused_park_leaves_the_routing_phase_alone(plan_env, caplog):
    """A terminal row keeps its status — the phase does not move.

    2026-12-13 (review round 3, finding 4).  The repository's
    ``mark_parked`` refuses a row that already reached a terminal status
    (``loop_stopped`` — the operator's own stop) and says so only in a log
    line.  The park then moved the routing phase into
    ``waiting_for_quota`` ANYWAY, so the plan said two things at once: the
    row said "stopped", the phase said "waiting for quota".

    And the plan could never be resumed: the resume path only looks at
    rows that are parked (``quota_resume.select_parked_plans`` filters the
    terminal rows out), while the phase promised a resume that could not
    come.

    So a refused park writes NOTHING: not the phase, not the in-memory
    state, not the snapshot.
    """
    # The operator's own stop already ended this round.
    _seed_plan(
        plan_env["db_path"],
        plan_env["plan_dir"],
        plan_env["project_dir"],
        status="loop_stopped",
    )

    with caplog.at_level("WARNING"):
        verification_loop._park_round_for_quota_exhaustion(
            PLAN_ID, ROUND_N, _quota_signal(),
        )

    row = _verification_row(plan_env["db_path"])
    assert row["verification_status"] == "loop_stopped", (
        "the operator's terminal status must survive the quota exit (got "
        f"{row['verification_status']!r})"
    )
    assert _routing_phase(plan_env["db_path"]) == "verification_running", (
        "the routing phase must NOT move into waiting_for_quota — the row "
        "is not parked, so the phase must not promise a resume that the "
        "resume path will never pick up (got "
        f"{_routing_phase(plan_env['db_path'])!r})"
    )
    assert "NOT parked" in caplog.text, (
        "the refusal must be written down — a park that silently did not "
        f"happen is a park nobody can see (log: {caplog.text!r})"
    )


def test_a_park_that_landed_still_moves_the_routing_phase(plan_env):
    """The ordinary park still moves the phase — the fix is not a blanket.

    The control for the test above: a row that is NOT terminal parks, and
    the phase moves with it, exactly as the second review required (a
    parked round whose phase did not move could never be resumed).
    """
    verification_loop._park_round_for_quota_exhaustion(
        PLAN_ID, ROUND_N, _quota_signal(),
    )

    row = _verification_row(plan_env["db_path"])
    assert row["verification_status"] == QUOTA_WAIT_PHASE, (
        f"the row must be parked (got {row['verification_status']!r})"
    )
    assert _routing_phase(plan_env["db_path"]) == QUOTA_WAIT_PHASE, (
        "a parked round must move the routing phase too — without it the "
        "parked round is a round nobody can resume (got "
        f"{_routing_phase(plan_env['db_path'])!r})"
    )


# ---------------------------------------------------------------------------
# 5. The hard-timeout split must not swallow the quota
# ---------------------------------------------------------------------------


def test_the_hard_timeout_split_propagates_the_quota_signal(plan_env):
    """A quota exhaustion in the SPLIT is not "do not split".

    2026-12-13 (review round 3, finding 5).  The split's catch-all
    returned ``None``, and ``None`` means "the model declined" — so the
    caller recorded a ``timeout`` verdict: a statement about the
    verification point, made by a provider that had no room to say
    anything, and the round carried on.

    The typed signal has to leave the split as itself.
    """
    import verification_split_llm

    agent = _agent_for(plan_env, _QuotaTool())

    async def _refuse(*args: Any, **kwargs: Any) -> Any:
        raise _quota_signal()

    original = verification_split_llm.LLMVPSplitDecision.should_split
    verification_split_llm.LLMVPSplitDecision.should_split = staticmethod(
        _refuse,
    )
    try:
        with pytest.raises(QuotaWaitExhausted):
            asyncio.run(
                agent._llm_split_vp_on_hard_timeout(
                    {"id": "VP-001"},
                    coding_tool.HardTimeoutError(3600, 3600.0),
                )
            )
    finally:
        verification_split_llm.LLMVPSplitDecision.should_split = original


def test_without_the_classification_the_split_answers_do_not_split(
    plan_env, monkeypatch,
):
    """NEGATIVE CONTROL — without the classification, the split says "no".

    The fix's decision point is the classifier call in the split's
    catch-all.  Neutralise it and the same fault injection lands on the
    old behaviour: ``None``, which the caller records as a timeout
    verdict.
    """
    import verification_split_llm

    _neutralise_the_classifier(monkeypatch)

    agent = _agent_for(plan_env, _QuotaTool())

    async def _refuse(*args: Any, **kwargs: Any) -> Any:
        raise _quota_signal()

    original = verification_split_llm.LLMVPSplitDecision.should_split
    verification_split_llm.LLMVPSplitDecision.should_split = staticmethod(
        _refuse,
    )
    try:
        result = asyncio.run(
            agent._llm_split_vp_on_hard_timeout(
                {"id": "VP-001"},
                coding_tool.HardTimeoutError(3600, 3600.0),
            )
        )
    finally:
        verification_split_llm.LLMVPSplitDecision.should_split = original

    assert result is None, (
        "without the classification the split answers 'do not split' — "
        f"that is the behaviour the fix replaced (got {result!r})"
    )


# ---------------------------------------------------------------------------
# 6. The plan translation must not answer 422 for a quota exhaustion
# ---------------------------------------------------------------------------


def _seed_route_plan(db_path: Path, plan_dir: Path) -> None:
    """Seed the plan a ``/start`` admits.

    A development-branch plan at ``executing`` — the phase the start path
    takes a round from — with the execution already finished.  It has a
    task list, so the plan is on the dev branch: the start path's prelude
    then does the PLAN PREPARATION (translate + equivalence gate) and
    nothing else.
    """
    from state_machine.db.connection import open as open_db
    from state_machine.db.schema import migrate

    (plan_dir / "tasks.json").write_text(
        '{"tasks": []}', encoding="utf-8",
    )
    project_dir = plan_dir / "project"
    project_dir.mkdir(exist_ok=True)

    conn = open_db(str(db_path))
    try:
        migrate(conn)
        insert_plan_routing_row(
            conn,
            PLAN_ID,
            replace=True,
            current_phase="executing",
            updated_at="2026-12-13T00:00:00",
        )
        conn.execute(
            "INSERT OR REPLACE INTO plan_execution (plan_id, attempt_count, "
            "project_dir, exec_status, updated_at) VALUES (?, ?, ?, ?, ?)",
            (PLAN_ID, 1, str(project_dir), "completed", "2026-12-13T00:00:00"),
        )
        conn.commit()
    finally:
        conn.close()


@pytest.fixture
def route_plan_env(tmp_path, monkeypatch):
    """A plan the start path admits, with a reviewed plan document.

    The plan document is there and the machine plan is NOT: that is the
    state in which the start path has to TRANSLATE, which is the step this
    section is about.
    """
    from plan_artifacts import PLAN_DOC_FILENAME
    from tests.fixtures.verification_mode import CANONICAL_PLAN_DOC

    plans_root = tmp_path / "plans"
    plans_root.mkdir()
    plan_dir = plans_root / PLAN_ID
    plan_dir.mkdir()
    db_path = tmp_path / "state.db"

    monkeypatch.setenv("PDT_STATE_DB_PATH", str(db_path))
    monkeypatch.setattr(server_mod, "PLANS_DIR", plans_root)
    monkeypatch.setattr(
        server_mod, "_state_db_path", lambda *a, **k: db_path,
    )
    monkeypatch.setattr(
        server_mod, "_plan_dir", lambda pid: plans_root / pid,
    )
    _seed_route_plan(db_path, plan_dir)
    (plan_dir / PLAN_DOC_FILENAME).write_bytes(
        CANONICAL_PLAN_DOC.encode("utf-8"),
    )

    yield {
        "plan_dir": plan_dir,
        "db_path": db_path,
        "plans_root": plans_root,
    }

    _clear_memory(PLAN_ID)


def test_the_translation_route_answers_wait_not_422(route_plan_env, monkeypatch):
    """A quota exhaustion in the TRANSLATION is a wait, not a 422.

    2026-12-13 (review round 3, finding 6).  The translation wrapped the
    provider's refusal in ``TranslationError``, and the route answered
    422 ``verification_plan_translation_failed`` — a permanent judgement
    about a HUMAN-REVIEWED document, sending the operator to look for a
    defect in a plan that has none.  The truth is "the model cannot be
    reached right now".

    So the refusal travels out as itself, and the route answers "wait":
    the plan is parked in ``waiting_for_quota`` and the caller is told to
    come back.
    """
    from routes import verification as routes_verification

    plan_dir = route_plan_env["plan_dir"]
    _install_reading(monkeypatch, _exhausted_window_reading())
    _install_chain(monkeypatch, [PROVIDER])

    tool = _QuotaTool()
    monkeypatch.setattr(
        server_mod, "create_coding_tool", lambda *a, **k: tool,
    )

    answer = routes_verification.start_verification(PLAN_ID, None)

    status = getattr(answer, "status_code", 200)
    assert status != 422, (
        "a quota exhaustion must not be answered with 422 — that says the "
        "reviewed plan cannot be translated, which is not what happened "
        f"(status={status!r}, body={getattr(answer, 'body', answer)!r})"
    )
    body = getattr(answer, "body", answer)
    if isinstance(body, bytes):
        body = body.decode("utf-8")
    if isinstance(body, str):
        body = json.loads(body)
    assert body.get("error") == "verification_waiting_for_quota", (
        f"the answer must say 'wait', not 'broken' (got {body!r})"
    )
    assert tool.calls, "the translator really asked the model"


def test_the_translation_route_answers_wait_for_the_scene_gate_refusal(
    route_plan_env, monkeypatch,
):
    """The scene gate's CAPACITY refusal is a wait too — same route.

    The refusal the scene gate raises is not an ``ApiError`` and not the
    typed signal; it is a routing refusal whose two capacity reasons mean
    "the provider side has no room right now".  The route must reach the
    same verdict — wait — through the same answer.
    """
    from routes import verification as routes_verification

    plan_dir = route_plan_env["plan_dir"]
    _install_reading(monkeypatch, _exhausted_window_reading())
    _install_chain(monkeypatch, [PROVIDER])

    tool = _SceneGateTool()
    monkeypatch.setattr(
        server_mod, "create_coding_tool", lambda *a, **k: tool,
    )

    answer = routes_verification.start_verification(PLAN_ID, None)

    status = getattr(answer, "status_code", 200)
    assert status != 422, (
        "the scene gate's capacity refusal must not be answered with 422 "
        f"(status={status!r}, body={getattr(answer, 'body', answer)!r})"
    )
    body = getattr(answer, "body", answer)
    if isinstance(body, bytes):
        body = body.decode("utf-8")
    if isinstance(body, str):
        body = json.loads(body)
    assert body.get("error") == "verification_waiting_for_quota", (
        f"the answer must say 'wait', not 'broken' (got {body!r})"
    )


def test_without_the_passthrough_the_translation_route_answers_422(
    route_plan_env, monkeypatch,
):
    """NEGATIVE CONTROL — without the pass-through, the route answers 422.

    The fix's decision point is the translator's pass-through: the quota
    types leave ``_call_tool`` as themselves.  Neutralise it — the
    translator wraps the refusal again — and the same fault injection
    lands on the old behaviour: 422
    ``verification_plan_translation_failed``.
    """
    from routes import verification as routes_verification
    import verification_plan_translator

    plan_dir = route_plan_env["plan_dir"]

    tool = _QuotaTool()
    monkeypatch.setattr(
        server_mod, "create_coding_tool", lambda *a, **k: tool,
    )

    # The old behaviour: the translator wraps the refusal again.
    def _old_call_tool(tool_: Any, prompt: str, system_instruction: str) -> Any:
        try:
            return tool_.query_json(
                prompt=prompt,
                system_instruction=system_instruction,
                timeout=300,
            )
        except Exception as exc:  # noqa: BLE001 — the old catch-all
            raise verification_plan_translator.TranslationError(
                f"调用模型失败：{exc}"
            ) from exc

    monkeypatch.setattr(
        verification_plan_translator, "_call_tool", _old_call_tool,
    )

    answer = routes_verification.start_verification(PLAN_ID, None)

    status = getattr(answer, "status_code", 200)
    assert status == 422, (
        "without the pass-through the route answers 422 — that is the "
        f"behaviour the fix replaced (status={status!r})"
    )
