"""Regression: one round scans the tree ONCE (2026-12-22).

Background
----------
A verification round dispatches its verification points with
``max_parallel=0`` — one event loop, every VP of the layer at once.
Each VP's dispatch closure opened with::

    await asyncio.to_thread(check_binary_freshness, self.project_dir, ...)

and on a pure-Python tree that check is a **pure Python loop**: one
``git ls-files -z -- *.py`` and then a ``stat`` plus a ``*.pyc`` glob
per file (2461 ``.py`` files in this repository).  The GIL binds it, so
N threads running the *same* sweep do not run N times faster — they
fight over it::

    1 thread   2.8s
    2 threads  5.8s
    4 threads 15.6s
    8 threads  148s
   22 threads >280s (timeout)

Measured on this repository with 61 VPs, the round's first log line
("📋 正在编排本轮验证点") was followed by **698 seconds** of silence
before the first ``binary_freshness_pass``.  That silence was the
fan-out fighting over the GIL, not a slow disk.

``_BinaryRebuildCoordinator`` already single-flighted the *rebuild*; the
*check* was still per-VP.  ``_FreshnessCheckCoordinator`` is the check's
single-flight: within one round, one project is scanned once and every
caller receives the SAME ``FreshnessReport`` object.

What is pinned here
-------------------
1. **One scan per round.** N concurrent callers share one scan and one
   report object (``is``, not ``==``).

2. **The round-start preflight's scan is the scan the VPs reuse.** The
   preflight looks before the plan is generated; the VPs must not scan
   the tree a second time.

3. **A successful rebuild costs ONE shared re-scan.** The rebuild
   invalidates the round's verdict; the re-scan that follows is shared
   by every VP the way the first one was — not one re-scan per VP.

4. **A failed rebuild costs no re-scan.** The tree did not change, so
   the verdict stands and every VP is still BLOCKED.

5. **Round boundaries.** ``clear()`` starts a new round's scans; without
   it the round reuses what it already scanned.

6. **A raising scan does not become a storm.** The scan raises, every
   VP takes the existing "warn and continue" path, and the scan is not
   repeated.

7. **``invalidate`` is idempotent.** N VPs each invalidating after one
   rebuild cost ONE re-scan, not N.

The tests that talk about a *round* drive the real executor path —
``_build_verification_executor`` → ``VerificationExecutor.run(max_parallel=0)``
→ ``BaseExecutor._execute_one_item`` → ``sub_agent_runner``.  Nothing
calls the dispatch closure directly, because calling it directly would
not produce the concurrency these assertions are about.
"""

from __future__ import annotations

import asyncio
import json
import sys
import threading
import time
from pathlib import Path
from typing import Any, Dict, List

import pytest


_BACKEND_DIR = Path(__file__).resolve().parent.parent.parent
if str(_BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(_BACKEND_DIR))


#: VPs per layer.  The incident had 61; the contract is "N -> 1" for
#: any N, and a handful is enough to make the fan-out visible while
#: keeping the suite fast.
VP_COUNT = 5


def _write_checkpoints(plan_dir: Path, vp_id: str) -> None:
    """The artifact an e2e leg writes before it reports PASSED.

    ``e2e`` really checks its evidence (``verification_evidence``),
    so a PASSED without ``checkpoints.json`` would be re-judged FAILED.
    """
    directory = Path(plan_dir) / "vp_artifacts" / str(vp_id)
    directory.mkdir(parents=True, exist_ok=True)
    (directory / "checkpoints.json").write_text(
        json.dumps({"checkpoints": [
            {"selector": "#status", "expected": "green",
             "actual": "green", "passed": True},
        ]}), encoding="utf-8",
    )


def _with_artifact(agent, inner):
    """Wrap a stubbed leg so it writes the artifact it would have written."""
    async def _wrapped(vp):
        _write_checkpoints(agent.plan_dir, str(vp.get("id")))
        return await inner(vp)
    return _wrapped


def _make_agent(tmp_path: Path):
    from verification_agent import Orchestrator

    plan_dir = tmp_path / "plan"
    project_dir = tmp_path / "project"
    plan_dir.mkdir(exist_ok=True)
    project_dir.mkdir(exist_ok=True)
    return Orchestrator(
        plan_dir=plan_dir,
        project_dir=project_dir,
        coding_tool=None,
    )


def _layer_plan(n: int = VP_COUNT) -> Dict[str, Any]:
    """``n`` VPs with no ``depends_on`` edge -> all in layer 0, so
    ``BaseExecutor.run`` launches them through ONE ``asyncio.gather``
    on ONE event loop. That is the exact topology of the incident."""
    return {
        "verification_points": [
            {
                "id": f"VP-{i:03d}", "title": f"vp {i}",
                "verification_method": "e2e",
                "test_command": "pytest -q",
                "expected_result": "exit 0",
                "priority": 1, "related_prd_criteria": [],
            }
            for i in range(1, n + 1)
        ],
    }


def _freshness(stale: bool, tag: str = "test"):
    """A real :class:`FreshnessReport`, so the production code under test
    reads the same attributes it reads for real.  ``kind`` is always
    ``KIND_RUST_PYTHON`` — the rebuild key is built from it."""
    from binary_freshness import FreshnessReport, KIND_RUST_PYTHON

    if stale:
        return FreshnessReport(
            kind=KIND_RUST_PYTHON, status="FAILED",
            detail=f"{tag}: .so older than .rs",
            evidence=f"{tag}: mtime mismatch",
            rebuild_command="cargo build --release",
            binary_path="native_ext/target/release/lib.so",
            newest_source_mtime=2.0, binary_mtime=1.0,
        )
    return FreshnessReport(
        kind=KIND_RUST_PYTHON, status="PASSED",
        detail=f"{tag}: fresh",
        evidence=f"{tag}: mtime ok",
        rebuild_command="cargo build --release",
        binary_path="native_ext/target/release/lib.so",
        newest_source_mtime=1.0, binary_mtime=2.0,
    )


def _rebuild_result(success: bool):
    from binary_rebuild_agent import RebuildResult

    return RebuildResult(
        success=success,
        diagnostics="test: stubbed rebuild agent",
        commands_run=["cargo build --release"],
        agent_used=True,
        post_check_passed=success,
    )


class _ScanCounter:
    """The stub that stands in for the real scan.

    Counts the calls and hands back a FRESH report object per call, so
    a test can ask "did the tree really get scanned again?" — and, with
    ``stale_first``, model a tree that is stale until a rebuild has run.
    """

    def __init__(self, *, stale_first: bool = False) -> None:
        self.stale_first = stale_first
        self.lock = threading.Lock()
        self.calls = 0
        self.reports: List[Any] = []
        self.rebuilt = False

    def __call__(self, *a: Any, **k: Any):
        with self.lock:
            self.calls += 1
            index = self.calls
            stale = self.stale_first and index == 1 and not self.rebuilt
            report = _freshness(stale=stale, tag=f"scan#{index}")
            self.reports.append(report)
            return report

    def mark_rebuilt(self) -> None:
        self.rebuilt = True

    @property
    def count(self) -> int:
        return self.calls


def _install(agent, monkeypatch, scan: _ScanCounter, events=None) -> List[tuple]:
    """Stub the two seam functions and capture the audit events."""
    captured: List[tuple] = events if events is not None else []
    monkeypatch.setattr(
        "verification_agent.check_binary_freshness", scan,
    )
    monkeypatch.setattr(
        "binary_rebuild_agent.attempt_intelligent_rebuild",
        lambda *a, **k: _rebuild_result(success=False),
    )
    monkeypatch.setattr(
        agent.persistence, "write_verification_point_log",
        lambda vp_id, event_type, data: captured.append((vp_id, event_type)),
    )
    return captured


def _downstream_pass_through(agent, monkeypatch) -> List[str]:
    """Stub the post-freshness work; record which VPs got there."""
    reached: List[str] = []

    async def fake_run_single_vp(vp: Dict[str, Any]):
        reached.append(str(vp.get("id", "?")))
        return {
            "status": "PASSED", "reasons": [],
            "actual_result": "test: downstream stub",
            "evidence": {},
        }

    monkeypatch.setattr(
        agent, "_run_single_vp_async",
        _with_artifact(agent, fake_run_single_vp),
    )
    return reached


def _run_round(agent, plan: Dict[str, Any]) -> Dict[str, Any]:
    """The real executor path — no direct calls into the closure."""
    executor = agent._build_verification_executor(plan)
    asyncio.run(executor.run(max_parallel=0))
    return {v["vp_id"]: v for v in executor.collect_verdicts()}


# ---------------------------------------------------------------------------
# 1. One scan per round — the coordinator's own contract
# ---------------------------------------------------------------------------

def test_concurrent_checks_share_one_scan_and_one_report(
    tmp_path: Path, monkeypatch,
) -> None:
    """N concurrent checks -> ONE scan, and the SAME report object.

    The identity assertion is the load-bearing one: a count of 1 would
    also be satisfied by a coordinator that scanned once and handed each
    caller a *copy*.  ``is`` says the object itself was shared.
    """
    from verification_agent import _FreshnessCheckCoordinator

    agent = _make_agent(tmp_path)
    scan = _ScanCounter()
    monkeypatch.setattr(
        "verification_agent.check_binary_freshness", scan,
    )
    coordinator = _FreshnessCheckCoordinator()

    async def drive() -> List[Any]:
        return await asyncio.gather(*[
            coordinator.check(agent.project_dir) for _ in range(VP_COUNT)
        ])

    reports = asyncio.run(drive())

    assert scan.count == 1, (
        f"{VP_COUNT} concurrent checks must share ONE scan; the scan ran "
        f"{scan.count}×"
    )
    assert all(r is reports[0] for r in reports), (
        f"every caller must receive the SAME report object; got "
        f"{[id(r) for r in reports]}"
    )


# ---------------------------------------------------------------------------
# 2. The round-start preflight's scan is the scan the VPs reuse
# ---------------------------------------------------------------------------

def test_the_preflight_scan_is_the_scan_the_vps_reuse(
    tmp_path: Path, monkeypatch,
) -> None:
    """The preflight looks before the plan is generated; the VPs must
    not look again.

    The preflight's arm is the synchronous one (``check_sync``) — it
    runs before the round's event loop exists — and the VPs' arm is the
    asynchronous one.  Both write the same table, which is the whole
    point: the scan the preflight already paid for is the scan the
    VPs reuse.
    """
    agent = _make_agent(tmp_path)
    scan = _ScanCounter()
    _install(agent, monkeypatch, scan)
    _downstream_pass_through(agent, monkeypatch)

    # --- the round-start preflight (the production path) --------------
    blocked = agent._run_binary_freshness_round_preflight()
    assert blocked is None, (
        f"a fresh tree must let the round go on; got {blocked!r}"
    )
    assert scan.count == 1, (
        f"the preflight must scan exactly once; it scanned {scan.count}×"
    )

    # --- the VPs of the same round ------------------------------------
    verdicts = _run_round(agent, _layer_plan())

    assert scan.count == 1, (
        f"the VPs must REUSE the preflight's scan — the tree was already "
        f"scanned this round; the scan ran {scan.count}× for one round"
    )
    assert all(v["status"] == "PASSED" for v in verdicts.values()), (
        f"every VP must PASS on a fresh tree; got "
        f"{ {v: r['status'] for v, r in verdicts.items()} }"
    )


# ---------------------------------------------------------------------------
# 3. A successful rebuild costs ONE shared re-scan
# ---------------------------------------------------------------------------

def test_a_successful_rebuild_costs_one_shared_rescan(
    tmp_path: Path, monkeypatch,
) -> None:
    """Stale -> rebuild -> fresh: the re-scan is shared by every VP.

    The count is the whole point: **two** real scans for the round (the
    first look and the post-rebuild re-scan), not one per VP.
    """
    agent = _make_agent(tmp_path)
    scan = _ScanCounter(stale_first=True)
    events = _install(agent, monkeypatch, scan)

    def succeeding_rebuild(*a: Any, **k: Any):
        scan.mark_rebuilt()
        return _rebuild_result(success=True)

    monkeypatch.setattr(
        "binary_rebuild_agent.attempt_intelligent_rebuild",
        succeeding_rebuild,
    )
    reached = _downstream_pass_through(agent, monkeypatch)

    verdicts = _run_round(agent, _layer_plan())

    assert scan.count == 2, (
        f"the round must scan the tree TWICE — once before the rebuild and "
        f"once after it — not once per VP; it scanned {scan.count}× for "
        f"{VP_COUNT} VPs"
    )
    assert len(reached) == VP_COUNT, (
        f"every VP must reach its downstream sub-agent on the fresh tree; "
        f"only {len(reached)} reached it. reached={reached}"
    )
    assert all(v["status"] == "PASSED" for v in verdicts.values()), (
        f"every VP must PASS after the rebuild; got "
        f"{ {v: r['status'] for v, r in verdicts.items()} }"
    )
    # The evidence stays per VP even though the scan is shared.
    passed = [vp for vp, kind in events if kind == "binary_freshness_pass"]
    assert len(passed) == VP_COUNT, (
        f"each VP must log its own binary_freshness_pass; got {events}"
    )


# ---------------------------------------------------------------------------
# 4. A failed rebuild costs no re-scan
# ---------------------------------------------------------------------------

def test_a_failed_rebuild_costs_no_rescan(
    tmp_path: Path, monkeypatch,
) -> None:
    """The tree did not change, so the verdict stands: no re-scan, and
    every VP is still BLOCKED.

    The old per-VP behaviour was N scans and N BLOCKED verdicts; the
    shared behaviour is ONE scan and N BLOCKED verdicts — the verdicts
    are the same, the work is not.
    """
    agent = _make_agent(tmp_path)
    scan = _ScanCounter(stale_first=True)
    _install(agent, monkeypatch, scan)
    reached = _downstream_pass_through(agent, monkeypatch)

    verdicts = _run_round(agent, _layer_plan())

    assert scan.count == 1, (
        f"a failed rebuild must not cost a re-scan; the scan ran "
        f"{scan.count}×"
    )
    assert all(v["status"] == "BLOCKED" for v in verdicts.values()), (
        f"a binary that stayed stale must BLOCK every VP; got "
        f"{ {v: r['status'] for v, r in verdicts.items()} }"
    )
    assert reached == [], (
        f"no VP may proceed to the downstream sub-agent on a stale binary; "
        f"got {reached}"
    )


# ---------------------------------------------------------------------------
# 5. Round boundaries
# ---------------------------------------------------------------------------

def test_clear_starts_a_new_round_and_without_it_the_scan_is_reused(
    tmp_path: Path, monkeypatch,
) -> None:
    """``clear()`` is what makes the next round scan again.

    The negative half is in the same test: without the clear, the
    second round's check reuses the first round's scan — which is what
    proves the sharing is the coordinator's doing and not the stub's.
    """
    from verification_agent import _FreshnessCheckCoordinator

    agent = _make_agent(tmp_path)
    scan = _ScanCounter()
    monkeypatch.setattr(
        "verification_agent.check_binary_freshness", scan,
    )
    coordinator = _FreshnessCheckCoordinator()

    async def drive() -> Any:
        return await coordinator.check(agent.project_dir)

    first = asyncio.run(drive())
    assert scan.count == 1, f"the first check must scan; it ran {scan.count}×"

    # Without a clear, the same generation's verdict is reused.
    again = asyncio.run(drive())
    assert again is first, (
        "without a clear the coordinator must hand back the SAME report "
        "object — a fresh object would mean it scanned again"
    )
    assert scan.count == 1, (
        f"the second check must not scan again; the scan ran {scan.count}×"
    )

    # A new round: the coordinator forgets, and the next check scans.
    coordinator.clear()
    fresh = asyncio.run(drive())
    assert scan.count == 2, (
        f"a cleared coordinator must scan again; the scan ran {scan.count}×"
    )
    assert fresh is not first, (
        "the new round's report must be a new object — the old one "
        "described the previous round's tree"
    )


# ---------------------------------------------------------------------------
# 6. A raising scan does not become a storm
# ---------------------------------------------------------------------------

def test_a_raising_scan_warns_and_continues(
    tmp_path: Path, monkeypatch, caplog,
) -> None:
    """The scan raises: every VP warns and proceeds, and the scan is not
    repeated.

    The per-VP ``try/except`` around the freshness path is the reason a
    broken check never blocks a round — and the shared scan must not
    turn one broken scan into a round that never starts.
    """
    agent = _make_agent(tmp_path)
    scan = _ScanCounter()

    def exploding_scan(*a: Any, **k: Any):
        scan.calls += 1
        raise RuntimeError("test: the scan exploded")

    monkeypatch.setattr(
        "verification_agent.check_binary_freshness", exploding_scan,
    )
    monkeypatch.setattr(
        "binary_rebuild_agent.attempt_intelligent_rebuild",
        lambda *a, **k: _rebuild_result(success=False),
    )
    monkeypatch.setattr(
        agent.persistence, "write_verification_point_log",
        lambda vp_id, event_type, data: None,
    )
    reached = _downstream_pass_through(agent, monkeypatch)

    with caplog.at_level("WARNING", logger="verification_agent"):
        verdicts = _run_round(agent, _layer_plan())

    assert scan.calls == 1, (
        f"a scan that raised must not be repeated per VP; it ran "
        f"{scan.calls}×"
    )
    assert len(reached) == VP_COUNT, (
        f"every VP must carry on after the freshness error; only "
        f"{len(reached)} reached its sub-agent. reached={reached}"
    )
    assert all(v["status"] == "PASSED" for v in verdicts.values()), (
        f"a broken freshness check must not block the VPs; got "
        f"{ {v: r['status'] for v, r in verdicts.items()} }"
    )
    warnings = [
        r.getMessage() for r in caplog.records
        if "binary freshness check errored" in r.getMessage()
    ]
    assert len(warnings) == VP_COUNT, (
        f"every VP must log its own warning about the broken check; got "
        f"{warnings}"
    )


# ---------------------------------------------------------------------------
# 7. invalidate is idempotent
# ---------------------------------------------------------------------------

def test_invalidate_is_idempotent_and_costs_one_rescan(
    tmp_path: Path, monkeypatch,
) -> None:
    """N invalidations + N concurrent checks -> ONE re-scan.

    This is the shape the round actually has: after one successful
    rebuild, every VP invalidates the verdict and every VP asks again.
    If each invalidation counted, the round would pay N re-scans.
    """
    from verification_agent import _FreshnessCheckCoordinator

    agent = _make_agent(tmp_path)
    scan = _ScanCounter()
    monkeypatch.setattr(
        "verification_agent.check_binary_freshness", scan,
    )
    coordinator = _FreshnessCheckCoordinator()

    async def drive() -> List[Any]:
        return await asyncio.gather(*[
            coordinator.check(agent.project_dir) for _ in range(VP_COUNT)
        ])

    asyncio.run(drive())
    assert scan.count == 1, f"the first round of checks scanned {scan.count}×"

    for _ in range(VP_COUNT):
        coordinator.invalidate(agent.project_dir)

    reports = asyncio.run(drive())

    assert scan.count == 2, (
        f"the invalidations must cost ONE re-scan, not one each; the scan "
        f"ran {scan.count}×"
    )
    assert all(r is reports[0] for r in reports), (
        f"every caller must receive the SAME re-scan report; got "
        f"{[id(r) for r in reports]}"
    )


# ---------------------------------------------------------------------------
# The production path really is the one under test
# ---------------------------------------------------------------------------

def test_bypassing_the_coordinator_restores_the_fanout(
    tmp_path: Path, monkeypatch,
) -> None:
    """NEGATIVE CONTROL for the tests above.

    Replaces the coordinator's two arms with plain pass-throughs —
    literally the pre-2026-12-22 code path, where every VP called
    ``check_binary_freshness`` for itself.  The scan count must climb
    back to N.  If it stayed at 1, the tests above would be measuring
    something other than the coordinator.
    """
    from verification_agent import _FreshnessCheckCoordinator
    import verification_agent

    agent = _make_agent(tmp_path)
    scan = _ScanCounter()
    _install(agent, monkeypatch, scan)
    _downstream_pass_through(agent, monkeypatch)

    # The scan is resolved through the module attribute at CALL time —
    # exactly how the production code resolves it — so the monkeypatched
    # stub is the one these pass-throughs run.
    async def check(self, project_dir, *, cache=None, expected_module_paths=None):
        if expected_module_paths is None:
            return verification_agent.check_binary_freshness(
                project_dir, cache=cache,
            )
        return verification_agent.check_binary_freshness(
            project_dir, cache=cache,
            expected_module_paths=expected_module_paths,
        )

    def check_sync(self, project_dir, *, cache=None,
                  expected_module_paths=None, force=False):
        if expected_module_paths is None:
            return verification_agent.check_binary_freshness(
                project_dir, cache=cache,
            )
        return verification_agent.check_binary_freshness(
            project_dir, cache=cache,
            expected_module_paths=expected_module_paths,
        )

    monkeypatch.setattr(
        "verification_agent._FreshnessCheckCoordinator.check", check,
    )
    monkeypatch.setattr(
        "verification_agent._FreshnessCheckCoordinator.check_sync", check_sync,
    )

    _run_round(agent, _layer_plan())

    assert scan.count >= VP_COUNT, (
        f"bypassing the coordinator must restore the per-VP fan-out, but "
        f"the scan still ran {scan.count}× for {VP_COUNT} VPs — the "
        f"coordinator was not what collapsed it"
    )


def test_the_vp_arm_asks_the_coordinator_not_the_scan_directly(
    tmp_path: Path, monkeypatch,
) -> None:
    """The dispatch closure reaches the scan THROUGH the coordinator.

    Read out of the source, because the assertions above would all stay
    green if some other path called ``check_binary_freshness`` directly:
    the coordinator is what makes the scan shared, so the VP arm has to
    go through it.
    """
    import inspect

    from verification_agent import Orchestrator

    src = inspect.getsource(Orchestrator._build_verification_executor)
    assert "_freshness_coordinator.check(" in src, (
        "the VP arm must ask the coordinator for the round's verdict"
    )
    assert "check_binary_freshness(" not in src, (
        "the VP arm must not scan the tree itself any more — it must go "
        "through the coordinator, or the scan is per VP again"
    )
