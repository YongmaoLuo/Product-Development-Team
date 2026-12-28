"""The round-start preflight at the verification loop's decision point.

What this file pins
-------------------
The round-start preflight — the branch/freshness check that says whether
the tree under verification is a tree anybody meant to verify — used to
run **inside the worker**.  By the time it answered, the loop had
already written the round number, already started the worker and
already said "this round started" (``verification_round_started``).  A
round the preflight refuses had therefore already produced a round
number, a worker and a fact about a round that never measured anything.

The check now runs at the **loop's decision point**, and the order is
load-bearing:

    lease → preflight → blocked? → (allowed) init_round → dispatch

* the **lease** is still first: two rounds doing the preflight at once
  (one merging the base, one writing a repair task) is the shape of the
  2026-10-24 incident;
* a round the preflight refuses spends **no round number**, starts **no
  worker** and writes **no** ``verification_round_started`` fact;
* an allowed round goes on in the old order: ``init_round``, then the
  worker;
* the check runs **once per round** — the round is measured in a child
  process, so a check that ran in both the loop and the executor would
  merge the base twice, and the second merge would move the tree under
  the round's own feet (the accident of 2026-12-27, defect 4);
* the **lineage** check is first and is never swallowed by the
  fail-open ``except``: "the tree is not a tree anybody meant to verify"
  is a fact about the tree, not a broken check;
* a **non**-lineage failure of the check still lets the round go on.

Hermeticity
-----------
Everything happens inside ``tmp_path``: the plan directory, the scope
record and the facts file are the test's own.  No worker is spawned —
the dispatch is stubbed — and the stub writes the very fact the real
worker writes first (``FACT_ROUND_STARTED``), so "the fact was not
emitted" is a fact about the round and not about the stub.
"""

from __future__ import annotations

import ast
import json
import sys
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Dict, List, Optional

import pytest

_BACKEND_DIR = Path(__file__).resolve().parent.parent.parent
if str(_BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(_BACKEND_DIR))

import base_drift  # noqa: E402
import server  # noqa: F401 — seeds sys.modules['server'] before the import
import verification_agent  # noqa: E402
import verification_loop as vl  # noqa: E402
import verification_worker  # noqa: E402
from base_drift import (  # noqa: E402
    STATUS_CONFLICTS,
    STATUS_NONE,
    BaseDriftReport,
)
from tests.app_source import find_def  # noqa: E402


PLAN_ID = "plan-preflight-loop-timing"


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


class _FakePersistence:
    """The persistence surfaces the preflight touches — with production's rules.

    Production's **round log** only exists between ``start_round()`` and
    the end of the round: a write into it before the round is open raises
    ``RuntimeError`` ("No log file active. Call start_round() first.").
    The fake keeps that rule, so a code path that writes into the round
    log before the round is open turns **red** here instead of quietly
    green — which is exactly how the loop's own preflight lost every one
    of its ``base_drift_*`` events in production (F2).
    """

    def __init__(self) -> None:
        #: the round log's entries (only while a round is open)
        self.events: List[Any] = []
        self.reports: List[Any] = []
        self._log_file: Optional[str] = None

    def start_round(self, round_number: int) -> str:
        self._log_file = f"verification_{round_number}.log"
        return self._log_file

    def write_verification_point_log(self, vp_id, event_type, data):
        if not self._log_file:
            raise RuntimeError(
                "No log file active. Call start_round() first."
            )
        self.events.append((vp_id, event_type, data))

    def update_report(self, report_data):
        self.reports.append(report_data)


def _audit_events(plan_dir: Path) -> List[Any]:
    """The plan's durable audit trail — the events that must not be lost.

    It does not need an open round log, so it is where an event written
    before the round starts lands (``verification_persistence``'s
    ``write_audit_event``).
    """
    path = plan_dir / "logs" / "audit_events.jsonl"
    if not path.exists():
        return []
    events = []
    for line in path.read_text(encoding="utf-8").splitlines():
        if not line.strip():
            continue
        payload = json.loads(line)
        events.append((
            payload.get("verification_point_id"),
            payload.get("event_type"),
            payload.get("data"),
        ))
    return events


def _plan_dir(tmp_path: Path) -> Path:
    """The plan's directory — the lease, the scope record and the facts
    all live inside it."""
    path = tmp_path / "plans" / PLAN_ID
    path.mkdir(parents=True, exist_ok=True)
    return path


def _agent(tmp_path: Path, plan_dir: Path, real_persistence: bool = False):
    """An agent carrying only the attributes the preflight reads.

    Built with ``__new__`` on purpose: the preflight must not depend on
    a fully constructed agent, and every attribute it touches is read
    defensively.

    ``real_persistence`` gives the agent the **real** persistence
    manager, so the report the blocked round writes lands on disk the
    way it lands in production (the fake only records it in a list).
    """
    agent = verification_agent.Orchestrator.__new__(
        verification_agent.Orchestrator
    )
    agent.project_dir = tmp_path
    agent.plan_dir = plan_dir
    if real_persistence:
        from verification_persistence import VerificationPersistenceManager

        agent.persistence = VerificationPersistenceManager(plan_dir)
    else:
        agent.persistence = _FakePersistence()
    agent._current_round = 1
    agent._current_round_instance = 0
    agent._last_base_drift_report = None
    agent._base_drift_sync_skipped_this_round = False
    return agent


def _report(status: str, **over) -> BaseDriftReport:
    """A base-drift report in the given status."""
    payload = {
        "status": status,
        "base_ref": "origin/main",
        "base_sha": "abc1234",
        "behind": 2,
        "ahead": 0,
        "conflict_files": [{"path": "app.py", "conflict_blocks": 1}],
        "mode": "report",
    }
    payload.update(over)
    return BaseDriftReport(**payload)


def _lineage_blocked_report() -> Dict[str, Any]:
    """The report a round blocked by the lineage check carries."""
    return {
        "overall_status": "BLOCKED",
        "verification_results": [],
        "requirement_deviations": [],
        "summary": "the tree under verification is not derived from the base",
        "stop_reason": "lineage_unrelated_history",
        "lineage_conflicts": {
            "reason": "unrelated_history",
            "head_sha": "deadbee",
            "base_ref": "origin/main",
            "merge_base": None,
        },
        "execution_profile": {"mode": "lineage_blocked"},
    }


class _Orchestrator:
    """The orchestrator the loop dispatches a round through.

    It carries the agent under it (that is where the preflight runs) and
    it records the calls the dispatch makes on it.
    """

    def __init__(self, agent) -> None:
        self.verification_agent = agent
        self.calls: List[Dict[str, Any]] = []

    def start_verification_cycle(self, **kwargs):
        self.calls.append(kwargs)
        return {"overall_status": "PASSED", "verification_results": []}


class _Ledger:
    """The order the round's steps happened in."""

    def __init__(self) -> None:
        self.calls: List[str] = []

    def record(self, name: str) -> None:
        self.calls.append(name)


def _wire(
    tmp_path: Path, monkeypatch, ledger: _Ledger, *,
    merge_status: str = STATUS_NONE,
    merge_raises: bool = False,
    lineage_blocked: bool = False,
    real_persistence: bool = False,
) -> tuple:
    """Wire the round's seams so the test can watch them.

    Returns ``(agent, orchestrator, plan_dir, merge_calls)``.
    """
    plan_dir = _plan_dir(tmp_path)
    agent = _agent(tmp_path, plan_dir, real_persistence=real_persistence)
    orch = _Orchestrator(agent)

    # The lineage check — the first thing the preflight asks.
    def _lineage():
        ledger.record("lineage")
        if lineage_blocked:
            return _lineage_blocked_report()
        return None

    agent._check_round_lineage = _lineage

    # The base-drift check — the one that merges.
    merge_calls: List[Any] = []

    def _merge(*args, **kwargs):
        ledger.record("merge")
        merge_calls.append((args, kwargs))
        if merge_raises:
            raise RuntimeError("the base-drift check broke")
        return _report(merge_status)

    monkeypatch.setattr(base_drift, "check_and_merge_base", _merge)

    # The repair task the conflict becomes — the preflight does not
    # write to the database itself.
    monkeypatch.setattr(
        verification_agent, "persist_conflict_repair_task",
        lambda *a, **k: True,
    )

    # The lease: the loop takes it before the preflight.
    real_acquire = vl._acquire_verification_round_lease

    def _acquire(plan_dir, **kwargs):
        ledger.record("lease")
        return real_acquire(plan_dir, **kwargs)

    monkeypatch.setattr(vl, "_acquire_verification_round_lease", _acquire)

    # The round number: ``init_round`` is the only thing that spends it.
    class _VerifState:
        def __init__(self) -> None:
            self.rounds: List[Any] = []

        def init_round(self, plan_id, round_n, max_rounds):
            ledger.record("init_round")
            self.rounds.append((plan_id, round_n, max_rounds))

    state = _VerifState()
    monkeypatch.setattr(
        server, "_open_verification_state",
        lambda: (None, None, state),
    )

    # The worker: the dispatch starts it, and the worker writes
    # ``FACT_ROUND_STARTED`` before it does anything else.
    monkeypatch.setattr(vl, "_round_delegation_allowed", lambda plan_dir: True)

    def _dispatch_in_child(plan_id, plan_dir, orch_, round_number, **kwargs):
        ledger.record("dispatch")
        _emit_round_started(plan_dir, round_number)
        return {"overall_status": "PASSED", "verification_results": []}

    monkeypatch.setattr(vl, "_dispatch_round_in_child", _dispatch_in_child)

    return agent, orch, plan_dir, merge_calls, state


def _emit_round_started(plan_dir: Path, round_number: int) -> None:
    """Write the fact the real worker writes first.

    The worker announces the round before it measures anything
    (``verification_worker._run_round_and_report``); the stub writes the
    same fact through the same emitter, so "the fact was not emitted" is
    a fact about the round.
    """
    from executor_facts import FactEmitter

    emitter = FactEmitter(plan_dir, epoch=1, seq_start=0)
    emitter.emit({
        "kind": verification_worker.FACT_ROUND_STARTED,
        "plan_id": PLAN_ID,
        "round": round_number,
        "token": "token",
    })


def _round_started_facts(plan_dir: Path) -> List[Dict[str, Any]]:
    """The ``verification_round_started`` facts in the plan's fact file."""
    path = plan_dir / "executor_facts.jsonl"
    if not path.exists():
        return []
    facts = []
    for line in path.read_text(encoding="utf-8").splitlines():
        if not line.strip():
            continue
        payload = json.loads(line)
        if payload.get("kind") == verification_worker.FACT_ROUND_STARTED:
            facts.append(payload)
    return facts


class _PlanReached(Exception):
    """The round got as far as generating its verification plan.

    The preflight sits **before** the plan, so a round that raises here
    has already run the check — and has not measured anything.  That is
    exactly the window this file looks at.
    """


def _round_instance(plan_dir: Path) -> int:
    """The instance the round was given."""
    from verification_round_scope import load_round_instances

    instances = load_round_instances(plan_dir)
    return max(instances) if instances else 0


def _drive_the_round(agent) -> None:
    """Take the agent as far as the plan — and no further.

    The round's own bookkeeping (clearing the verdict cache, opening the
    round, resetting the per-round caches) is not what this file tests;
    it is stubbed so the test can look at the one thing that is: the
    check that runs before the plan.
    """
    agent._clear_verification_state_files = lambda: None
    agent.start_verification_round = (
        lambda round_number, round_instance=0: None
    )
    agent._freshness_cache = SimpleNamespace(clear=lambda: None)
    agent._rebuild_coordinator = SimpleNamespace(clear=lambda: None)
    agent._freshness_coordinator = SimpleNamespace(clear=lambda: None)
    agent._record_round_scope = lambda *a, **k: None
    # The binary-freshness gate sits between the base-drift gate and the
    # plan; it is a different gate with a different verdict, and it is
    # not what this file is about.
    agent._run_binary_freshness_round_preflight = lambda: None

    def _plan(*args, **kwargs):
        raise _PlanReached()

    agent.generate_verification_plan = _plan


# ---------------------------------------------------------------------------
# 1. The blocked path: no round number, no worker, no fact
# ---------------------------------------------------------------------------


def test_a_blocked_round_spends_no_round_number_and_starts_no_worker(
    tmp_path: Path, monkeypatch,
):
    """The round the preflight refuses never begins.

    Three things a refused round must not leave behind: a spent round
    number, a running worker, and a ``verification_round_started`` fact.
    The fact is the loudest of the three — it says "this round started"
    about a round that dispatched no verification point at all.
    """
    ledger = _Ledger()
    agent, orch, plan_dir, merge_calls, state = _wire(
        tmp_path, monkeypatch, ledger, merge_status=STATUS_CONFLICTS,
    )

    report, conflict = vl._dispatch_verification_round(
        PLAN_ID, plan_dir, orch, 1, resume=False, init_round=True,
    )

    assert conflict is None, conflict
    assert report is not None, "the blocked report must not be thrown away"
    assert state.rounds == [], (
        f"a refused round must not spend a round number; it wrote "
        f"{state.rounds!r}"
    )
    assert orch.calls == [], (
        f"a refused round must not start the worker; it called {orch.calls!r}"
    )
    assert _round_started_facts(plan_dir) == [], (
        "a refused round must not write a verification_round_started fact"
    )
    assert ledger.calls == ["lease", "lineage", "merge"], ledger.calls


def test_the_blocked_report_is_the_existing_structure(
    tmp_path: Path, monkeypatch,
):
    """The report is the one the round has always produced.

    The check moved; the conclusion did not.  A reader that already
    knows how to read a base-drift-blocked round must not have to learn
    a new shape because the check moved.
    """
    ledger = _Ledger()
    agent, orch, plan_dir, merge_calls, state = _wire(
        tmp_path, monkeypatch, ledger, merge_status=STATUS_CONFLICTS,
    )

    report, _conflict = vl._dispatch_verification_round(
        PLAN_ID, plan_dir, orch, 1, resume=False, init_round=True,
    )

    assert report["overall_status"] == "BLOCKED"
    assert report["stop_reason"] == "base_drift_conflicts"
    assert report["execution_profile"]["mode"] == "base_drift_blocked"
    assert report["verification_results"] == []
    assert report["base_drift_conflicts"]["status"] == "conflicts"


def test_the_blocked_report_is_recognised_by_the_loop(
    tmp_path: Path, monkeypatch,
):
    """The loop's own reader recognises the report the preflight wrote.

    ``_base_drift_blocked_report`` is how the loop finds a
    base-drift-blocked round; if the preflight's report were shaped
    differently the loop would hand it to the judgment phase and read
    "no verdict" as a failure.
    """
    ledger = _Ledger()
    agent, orch, plan_dir, merge_calls, state = _wire(
        tmp_path, monkeypatch, ledger, merge_status=STATUS_CONFLICTS,
    )

    report, _conflict = vl._dispatch_verification_round(
        PLAN_ID, plan_dir, orch, 1, resume=False, init_round=True,
    )

    blocked = vl._base_drift_blocked_report(report)
    assert blocked is not None, (
        "the loop does not recognise the report the preflight wrote"
    )
    assert blocked["status"] == "conflicts"


# ---------------------------------------------------------------------------
# 2. The allowed path
# ---------------------------------------------------------------------------


def test_an_allowed_round_writes_the_number_and_starts_the_worker(
    tmp_path: Path, monkeypatch,
):
    """The allowed path keeps the old order.

    lease → preflight → init_round → dispatch, and the worker announces
    the round exactly once.
    """
    ledger = _Ledger()
    agent, orch, plan_dir, merge_calls, state = _wire(
        tmp_path, monkeypatch, ledger,
    )

    report, conflict = vl._dispatch_verification_round(
        PLAN_ID, plan_dir, orch, 1, resume=False, init_round=True,
    )

    assert conflict is None, conflict
    assert report is not None
    assert ledger.calls == ["lease", "lineage", "merge", "init_round",
                            "dispatch"], ledger.calls
    assert state.rounds == [(PLAN_ID, 1, 0)], state.rounds
    facts = _round_started_facts(plan_dir)
    assert len(facts) == 1, facts


def test_the_round_number_is_written_after_the_preflight(
    tmp_path: Path, monkeypatch,
):
    """``init_round`` is the only thing that spends a round number.

    So it has to sit **after** the preflight: a round the preflight
    refuses must not cost the plan one of its rounds.
    """
    ledger = _Ledger()
    agent, orch, plan_dir, merge_calls, state = _wire(
        tmp_path, monkeypatch, ledger,
    )

    vl._dispatch_verification_round(
        PLAN_ID, plan_dir, orch, 1, resume=False, init_round=True,
    )

    order = ledger.calls
    assert "init_round" in order, order
    assert order.index("merge") < order.index("init_round"), order


# ---------------------------------------------------------------------------
# 3. The lease comes first
# ---------------------------------------------------------------------------


def test_the_lease_is_held_while_the_preflight_runs(
    tmp_path: Path, monkeypatch,
):
    """The lease is taken before the preflight, not after it.

    The preflight merges the base and writes a repair task.  Two rounds
    doing that at once is the shape of the 2026-10-24 incident, so the
    lease has to be in place before the check runs — and it has to still
    be in place while it runs.
    """
    ledger = _Ledger()
    plan_dir = _plan_dir(tmp_path)
    agent = _agent(tmp_path, plan_dir)
    orch = _Orchestrator(agent)
    seen: Dict[str, bool] = {}

    agent._check_round_lineage = lambda: None

    def _merge(*args, **kwargs):
        seen["lock_there"] = vl._VERIFICATION_ROUND_LOCK_FILENAME and (
            plan_dir / vl._VERIFICATION_ROUND_LOCK_FILENAME
        ).exists()
        ledger.record("merge")
        return _report(STATUS_NONE)

    monkeypatch.setattr(base_drift, "check_and_merge_base", _merge)
    monkeypatch.setattr(vl, "_round_delegation_allowed", lambda d: True)
    monkeypatch.setattr(
        vl, "_dispatch_round_in_child",
        lambda *a, **k: {"overall_status": "PASSED", "verification_results": []},
    )

    vl._dispatch_verification_round(
        PLAN_ID, plan_dir, orch, 1, resume=False, init_round=True,
    )

    assert seen.get("lock_there") is True, (
        "the preflight ran without the lease being held"
    )


def test_the_lease_is_held_when_the_check_itself_breaks(
    tmp_path: Path, monkeypatch,
):
    """A check that breaks is still a check that ran under the lease.

    The fail-open rule ("a broken check never blocks") is about the
    **verdict**, not about the lease: the lease is taken first either
    way, so a second round cannot slip in while the first one is
    checking.
    """
    ledger = _Ledger()
    plan_dir = _plan_dir(tmp_path)
    agent = _agent(tmp_path, plan_dir)
    orch = _Orchestrator(agent)
    seen: Dict[str, bool] = {}

    agent._check_round_lineage = lambda: None

    def _merge(*args, **kwargs):
        seen["lock_there"] = (
            plan_dir / vl._VERIFICATION_ROUND_LOCK_FILENAME
        ).exists()
        raise RuntimeError("the base-drift check broke")

    monkeypatch.setattr(base_drift, "check_and_merge_base", _merge)
    monkeypatch.setattr(vl, "_round_delegation_allowed", lambda d: True)
    monkeypatch.setattr(
        vl, "_dispatch_round_in_child",
        lambda *a, **k: {"overall_status": "PASSED", "verification_results": []},
    )

    report, conflict = vl._dispatch_verification_round(
        PLAN_ID, plan_dir, orch, 1, resume=False, init_round=True,
    )

    assert seen.get("lock_there") is True, (
        "the check ran without the lease being held"
    )
    assert conflict is None, conflict
    assert report is not None, "a broken check must not block the round"


# ---------------------------------------------------------------------------
# 4. The lineage check comes first and blocks
# ---------------------------------------------------------------------------


def test_a_lineage_block_never_reaches_the_merge(
    tmp_path: Path, monkeypatch,
):
    """The tree that is not a tree anybody meant to verify stops the round
    before anything is merged."""
    ledger = _Ledger()
    agent, orch, plan_dir, merge_calls, state = _wire(
        tmp_path, monkeypatch, ledger, lineage_blocked=True,
    )

    report, conflict = vl._dispatch_verification_round(
        PLAN_ID, plan_dir, orch, 1, resume=False, init_round=True,
    )

    assert conflict is None, conflict
    assert merge_calls == [], (
        f"the lineage block must stop the round before the merge; the "
        f"merge ran {len(merge_calls)} time(s)"
    )
    assert ledger.calls == ["lease", "lineage"], ledger.calls
    assert state.rounds == [], state.rounds
    assert report["stop_reason"] == "lineage_unrelated_history"
    assert report["execution_profile"]["mode"] == "lineage_blocked"
    assert report["overall_status"] == "BLOCKED"


def test_the_lineage_check_is_not_swallowed_by_the_fail_open(
    tmp_path: Path, monkeypatch,
):
    """A broken **check** lets the round go on; a wrong **tree** does not.

    The two are different facts.  A check that raises is a broken check
    (fail open, the round continues); a tree that does not descend from
    the base is a fact about the tree, and it blocks.
    """
    ledger = _Ledger()
    agent, orch, plan_dir, merge_calls, state = _wire(
        tmp_path, monkeypatch, ledger, merge_raises=True,
    )

    report, conflict = vl._dispatch_verification_round(
        PLAN_ID, plan_dir, orch, 1, resume=False, init_round=True,
    )

    assert conflict is None, conflict
    assert report is not None, "a broken check must not block the round"
    assert state.rounds == [(PLAN_ID, 1, 0)], state.rounds


# ---------------------------------------------------------------------------
# 5. The check runs once per round
# ---------------------------------------------------------------------------


def test_the_check_runs_once_across_the_loop_and_the_executor(
    tmp_path: Path, monkeypatch,
):
    """The loop's decision point and the executor's entry run it once.

    The round is measured in a child process: the loop checks the branch
    in the parent, and the executor's own entry would otherwise check it
    again in the child.  Two checks mean two merges, and the second
    merge moves the tree under the round's own feet — the accident of
    2026-12-27, defect 4.

    The executor's side is entered the way production enters it — the
    round's own entry, ``run_full_verification`` — not by calling the
    check's method directly: a test that calls the method proves the
    method works, not that the round is wired to it.
    """
    ledger = _Ledger()
    agent, orch, plan_dir, merge_calls, state = _wire(
        tmp_path, monkeypatch, ledger,
    )

    vl._dispatch_verification_round(
        PLAN_ID, plan_dir, orch, 1, resume=False, init_round=True,
    )
    assert len(merge_calls) == 1, merge_calls

    # The round's own entry — the executor's side, from production.
    instance = _round_instance(plan_dir)
    _drive_the_round(agent)
    with pytest.raises(_PlanReached):
        agent.run_full_verification(1, round_instance=instance)

    assert len(merge_calls) == 1, (
        f"the check ran {len(merge_calls)} time(s) for one round: the "
        f"loop's decision point and the executor's entry must not both "
        f"run it"
    )


def test_without_the_marker_the_check_runs_twice(
    tmp_path: Path, monkeypatch,
):
    """The **negative control** for the "exactly once" property.

    Take the marker away and the check runs twice.  That is what makes
    the assertion above a fact about the marker and not a fact about a
    stub that happens to count one call.
    """
    ledger = _Ledger()
    agent, orch, plan_dir, merge_calls, state = _wire(
        tmp_path, monkeypatch, ledger,
    )

    vl._dispatch_verification_round(
        PLAN_ID, plan_dir, orch, 1, resume=False, init_round=True,
    )
    assert len(merge_calls) == 1, merge_calls

    # Take the marker away: the round's scope record no longer says the
    # preflight ran.
    scope_path = plan_dir / "verification_round_scope.json"
    document = json.loads(scope_path.read_text(encoding="utf-8"))
    for record in document.get("instances", {}).values():
        record.pop(verification_agent.ROUND_PREFLIGHT_MARKER_KEY, None)
    scope_path.write_text(json.dumps(document), encoding="utf-8")

    instance = _round_instance(plan_dir)
    _drive_the_round(agent)
    with pytest.raises(_PlanReached):
        agent.run_full_verification(1, round_instance=instance)

    assert len(merge_calls) == 2, (
        f"without the marker the check ran {len(merge_calls)} time(s); "
        f"the negative control expects 2"
    )


def test_the_executor_entry_still_has_exactly_one_call_site():
    """The call-site gate: one ``self._run_base_drift_preflight`` node.

    The gate counts the nodes inside ``run_full_verification`` and
    requires exactly one — the preflight sits once per round, between
    the round's reset and the plan.  The check's **implementation** moved
    into the shared entry; the call site did not move with it.
    """
    found = find_def("run_full_verification")
    calls = [
        node for node in ast.walk(found.node) if isinstance(node, ast.Call)
    ]
    preflight = [
        c for c in calls
        if _dotted(c.func) == "self._run_base_drift_preflight"
    ]
    assert len(preflight) == 1, [_dotted(c.func) for c in calls]


def _dotted(node) -> str:
    """``self.foo.bar`` for the call target of a call expression."""
    parts = []
    while isinstance(node, ast.Attribute):
        parts.append(node.attr)
        node = node.value
    if isinstance(node, ast.Name):
        parts.append(node.id)
    return ".".join(reversed(parts))


# ---------------------------------------------------------------------------
# 6. The resumed instance does not merge
# ---------------------------------------------------------------------------


def test_a_resumed_instance_does_not_merge_and_says_so(
    tmp_path: Path, monkeypatch,
):
    """A round that continues an interrupted one keeps the tree it picked.

    Merging the base in at the start would move the tree under the round
    (one round, two trees), so the check does not sync — and it says so,
    because a log that cannot answer "did the check run?" cannot answer
    "was it on purpose?".

    The event lands in the plan's **durable audit trail**: the check runs
    at the loop's decision point, where the round's own log does not
    exist yet (the child opens it when the round starts).  That is the
    whole point of the trail — it does not need an open round log.
    """
    ledger = _Ledger()
    agent, orch, plan_dir, merge_calls, state = _wire(
        tmp_path, monkeypatch, ledger,
    )

    # The instance has already run: its scope record carries its own
    # commit — that is the only reliable answer to "is this round a
    # continuation?".
    from verification_round_scope import record_round_scope

    record_round_scope(plan_dir, 1, instance=1, head_sha="post-merge-head")

    report, conflict = vl._dispatch_verification_round(
        PLAN_ID, plan_dir, orch, 1, resume=True, continue_instance=True,
        init_round=True,
    )

    assert conflict is None, conflict
    assert merge_calls == [], (
        f"a resumed round must not merge the base; it merged "
        f"{len(merge_calls)} time(s)"
    )
    events = _audit_events(plan_dir)
    assert any(
        event_type == "base_drift_deferred" for _vp, event_type, _data in events
    ), (
        f"the deferred check did not say so; the plan's audit trail holds "
        f"{events!r}"
    )
    assert report is not None


# ---------------------------------------------------------------------------
# 7. The loop's decision point is reachable on its own
# ---------------------------------------------------------------------------


def test_the_decision_point_returns_the_blocked_report(
    tmp_path: Path, monkeypatch,
):
    """The decision point is a function of its own.

    It answers one question — may this round start? — and it answers it
    with the report the round would have been stopped by.

    The round's instance is allocated **first**, exactly as the dispatch
    does it: the instance is the round's identity, and the marker that
    tells the child "the check already ran" lives in that instance's
    record.
    """
    ledger = _Ledger()
    agent, orch, plan_dir, merge_calls, state = _wire(
        tmp_path, monkeypatch, ledger, merge_status=STATUS_CONFLICTS,
    )

    from verification_round_scope import allocate_round_instance

    instance = allocate_round_instance(plan_dir, 1, resume=False)

    blocked = vl._run_round_preflight(orch, plan_dir, instance, 1)

    assert blocked is not None, "the decision point let a conflicting round go"
    assert blocked["stop_reason"] == "base_drift_conflicts"
    assert blocked["overall_status"] == "BLOCKED"


def test_an_orchestrator_without_an_agent_dispatches_as_before(
    tmp_path: Path, monkeypatch,
):
    """A test double with no agent under it has no check to run.

    The decision point must not turn a round that used to be dispatched
    into a round that is not.
    """
    ledger = _Ledger()
    plan_dir = _plan_dir(tmp_path)
    monkeypatch.setattr(vl, "_round_delegation_allowed", lambda d: True)

    def _dispatch(*args, **kwargs):
        ledger.record("dispatch")
        return {"overall_status": "PASSED", "verification_results": []}

    monkeypatch.setattr(vl, "_dispatch_round_in_child", _dispatch)

    class _Bare:
        def start_verification_cycle(self, **kwargs):
            ledger.record("cycle")
            return {"overall_status": "PASSED", "verification_results": []}

    report, conflict = vl._dispatch_verification_round(
        PLAN_ID, plan_dir, _Bare(), 1, resume=False,
    )

    assert conflict is None, conflict
    assert report is not None
    assert ledger.calls == ["dispatch"], ledger.calls


# ---------------------------------------------------------------------------
# 8. The blocked report reaches the file the readers read (F1)
# ---------------------------------------------------------------------------


def test_a_blocked_round_writes_the_report_file(
    tmp_path: Path, monkeypatch,
):
    """The blocked report is on disk — not only in the round's memory.

    The executor's own path writes it (``persistence.update_report``)
    before it returns: "a BLOCKED round that nobody can read is a round
    that looks like it never happened".  The check moved to the loop's
    decision point, so the loop's side owes the same write — without it
    ``plan_dir/verification_report.json`` keeps the **previous** round's
    content, and the failure review (``failure_review.load_sources``)
    reads exactly that file.
    """
    ledger = _Ledger()
    agent, orch, plan_dir, merge_calls, state = _wire(
        tmp_path, monkeypatch, ledger, merge_status=STATUS_CONFLICTS,
        real_persistence=True,
    )

    report, conflict = vl._dispatch_verification_round(
        PLAN_ID, plan_dir, orch, 1, resume=False, init_round=True,
    )

    assert conflict is None, conflict
    assert report is not None
    report_file = plan_dir / "verification_report.json"
    assert report_file.exists(), (
        "the blocked round wrote no report file — the report the operator "
        "reads is still the previous round's"
    )
    written = json.loads(report_file.read_text(encoding="utf-8"))
    assert written["overall_status"] == "BLOCKED", written.get(
        "overall_status"
    )
    assert written["stop_reason"] == "base_drift_conflicts", written.get(
        "stop_reason"
    )
    # The Markdown view is written from the same report.
    assert (plan_dir / "verification-report.md").exists(), (
        "the blocked round wrote the JSON but not its Markdown view"
    )


# ---------------------------------------------------------------------------
# 9. The loop's side says what the check did (F2)
# ---------------------------------------------------------------------------


def test_the_loop_side_preflight_says_what_it_did(
    tmp_path: Path, monkeypatch,
):
    """Every outcome of the check writes an event — on the loop's side too.

    The check runs at the loop's decision point, where the round's own
    log does not exist yet (the child opens it when the round starts).
    So the event goes to the plan's **durable audit trail**, which needs
    no open round log.  Before that, every ``base_drift_*`` event of
    the main path was dropped on the floor — and a log that cannot
    answer "did the check run?" cannot answer "was it on purpose?".
    """
    ledger = _Ledger()
    agent, orch, plan_dir, merge_calls, state = _wire(
        tmp_path, monkeypatch, ledger,
    )

    vl._dispatch_verification_round(
        PLAN_ID, plan_dir, orch, 1, resume=False, init_round=True,
    )

    events = _audit_events(plan_dir)
    assert any(
        event_type == "base_drift_none" for _vp, event_type, _data in events
    ), (
        f"the loop's preflight said nothing about what it did; the plan's "
        f"audit trail holds {events!r}"
    )


def test_the_round_log_is_not_open_before_the_round_starts(
    tmp_path: Path, monkeypatch,
):
    """The fake keeps production's rule: no round log before the round.

    This is the guard that makes the test above a fact about the
    production shape rather than about a fake that records everything:
    a write into the round log before the round is open raises, exactly
    as it raises in production.
    """
    ledger = _Ledger()
    agent, orch, plan_dir, merge_calls, state = _wire(
        tmp_path, monkeypatch, ledger,
    )

    with pytest.raises(RuntimeError):
        agent.persistence.write_verification_point_log(
            "VP-001", "pytest_output", {},
        )


# ---------------------------------------------------------------------------
# 10. The check runs at most once, even when the marker cannot be written
#     (F3)
# ---------------------------------------------------------------------------


def test_a_round_without_an_instance_leaves_the_check_to_the_child(
    tmp_path: Path, monkeypatch,
):
    """No instance → no marker → the child would run the check again.

    The marker is the only thing that tells the child "the check already
    ran".  Without an instance there is nowhere to write it, so this
    side must not run the check: the executor's own entry runs it, once,
    the way it ran before the check moved here.
    """
    ledger = _Ledger()
    agent, orch, plan_dir, merge_calls, state = _wire(
        tmp_path, monkeypatch, ledger,
    )

    import verification_round_scope

    def _no_instance(*args, **kwargs):
        raise RuntimeError("the scope document could not be written")

    monkeypatch.setattr(
        verification_round_scope, "allocate_round_instance", _no_instance,
    )

    report, conflict = vl._dispatch_verification_round(
        PLAN_ID, plan_dir, orch, 1, resume=False, init_round=True,
    )

    assert conflict is None, conflict
    assert merge_calls == [], (
        f"the loop ran a check it could not mark; it ran "
        f"{len(merge_calls)} time(s)"
    )
    assert state.rounds == [(PLAN_ID, 1, 0)], state.rounds


def test_a_marker_that_cannot_be_written_leaves_the_check_to_the_child(
    tmp_path: Path, monkeypatch,
):
    """The check runs at most once per round — marker or no marker.

    A marker that cannot be written is the one case where the loop
    cannot say "the check already ran" — so it must not run the check:
    the executor's own entry runs it, once.  Two runs mean two merges,
    and the second merge moves the tree under the round's own feet
    (2026-12-27, defect 4).
    """
    ledger = _Ledger()
    agent, orch, plan_dir, merge_calls, state = _wire(
        tmp_path, monkeypatch, ledger,
    )

    monkeypatch.setattr(
        verification_agent, "mark_round_preflight_done",
        lambda *args, **kwargs: False,
    )

    vl._dispatch_verification_round(
        PLAN_ID, plan_dir, orch, 1, resume=False, init_round=True,
    )
    assert merge_calls == [], (
        "the loop ran a check it could not mark — the child will run it "
        "again, and the base gets merged twice"
    )

    # The child's own entry — the check runs there, exactly once.
    instance = _round_instance(plan_dir)
    _drive_the_round(agent)
    with pytest.raises(_PlanReached):
        agent.run_full_verification(1, round_instance=instance)

    assert len(merge_calls) == 1, (
        f"the check ran {len(merge_calls)} time(s) for one round; it must "
        f"run exactly once"
    )


def test_a_blocked_round_leaves_no_marker_behind(
    tmp_path: Path, monkeypatch,
):
    """A refused round leaves no "the check already ran" behind.

    The marker says: the check ran, and the round may go on.  A round
    the check refused never went on — and a marker left behind would
    tell a later round that continues the same instance that the check
    had already run, so that round would skip it — including the
    **lineage** check, the one that says "this tree is not a tree
    anybody meant to verify".
    """
    ledger = _Ledger()
    agent, orch, plan_dir, merge_calls, state = _wire(
        tmp_path, monkeypatch, ledger, merge_status=STATUS_CONFLICTS,
    )

    vl._dispatch_verification_round(
        PLAN_ID, plan_dir, orch, 1, resume=False, init_round=True,
    )

    document = json.loads(
        (plan_dir / "verification_round_scope.json").read_text(
            encoding="utf-8"
        )
    )
    markers = [
        record.get(verification_agent.ROUND_PREFLIGHT_MARKER_KEY)
        for record in document.get("instances", {}).values()
    ]
    assert not any(markers), (
        f"a refused round left a marker behind: {markers!r}"
    )
