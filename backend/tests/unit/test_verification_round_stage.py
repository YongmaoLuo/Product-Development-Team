"""Where the verification round is — and how a stuck round becomes visible.

The 2026-12-17 incident: a verification round's worker exited at 13:48:44,
the progress view was last written at 14:00:45, and the next state change
came at 15:07:16.  For **66.5 minutes** there was no database write, no
log line, no ledger event and no file change — and the watchdog said
nothing, *by design*: the parent's waiter claim told it that the parent
was waiting for this round, and the ending belongs to the parent.

So the question these cases answer is: **when it happens again, will the
system say where it is stuck?**

What is pinned here:

  * the sidecar's contract — the record's shape, and that it is written
    atomically (a temp file in the same directory, then ``os.replace``);
  * that the round's own steps are marked **in order**, so a reader can
    tell which step the round never came back from;
  * that a verdict applied one at a time refreshes the clock **per
    verdict** — otherwise a stall on the third verdict of ten looks like
    a slow loop instead of a stuck verdict;
  * that the stall check warns, dumps **every** thread's stack next to
    the plan, and says the same stall only once;
  * that the heartbeat tick runs the check, and that a failing check
    cannot take the tick down;
  * that a stage that is *supposed* to wait for a human is never called
    stuck.

Every case that asserts on the round's marks goes through the production
entry point (``routes.verification.run_verification_round_in_child``) or
the production tick (``server.HeartbeatMonitor._tick``) — a case that
called the mark helper directly would be green whether or not the
production path was wired to it.
"""

from __future__ import annotations

import os
import time
from pathlib import Path
from typing import Any, Dict, List, Tuple
from unittest.mock import Mock

import pytest

import server
import verification_round_stage
from routes import verification as routes_verification


PLAN_ID = "plan-stage-visibility"


#: The stages the round marks, **in order**.
#:
#: The order is the contract: a reader that sees ``worker_exited`` but no
#: ``exit_recorded`` knows the round died between the two.  The list is
#: asserted exactly, so removing any single mark from the production path
#: turns this file red.
ROUND_STAGES: List[str] = [
    "spawned",
    "waiting_worker_exit",
    "worker_exited",
    "exit_recorded",
    "pumping_facts",
    "facts_pumped",
    "releasing_sandbox",
    "sandbox_released",
    "handle_cleared",
    "round_returned",
    "claim_released",
]


#: The stages ``_apply_verification_facts`` marks, in order.
#:
#: ``applying_verdicts`` appears **four** times on purpose: once before
#: the loop (with the total) and once after **each** of the three
#: verdicts (with the index).  The per-verdict mark is what makes a
#: stall on the third verdict of ten look like a stuck verdict instead of
#: a slow loop.
APPLY_STAGES: List[str] = [
    "applying_verdicts",
    "applying_verdicts",
    "applying_verdicts",
    "applying_verdicts",
    "verdicts_applied",
    "applying_progress",
    "progress_applied",
    "applying_results",
    "results_applied",
    "facts_closed",
]


@pytest.fixture(autouse=True)
def _clean_registry():
    """The stage registry is process-wide; every case starts empty.

    The server's own in-memory round tables are snapshotted too: the
    loop case drives ``_run_auto_verification_loop_inner``, which
    registers a running round in ``server._verification_legacy_state``.
    A round left registered as "running" is state a later case in the
    same pytest process would inherit — and the heartbeat sweep would
    then walk it.
    """
    with verification_round_stage._LOCK:
        verification_round_stage._ACTIVE.clear()
        verification_round_stage._REPORTED.clear()
    legacy = dict(getattr(server, "_verification_legacy_state", {}))
    handles = dict(getattr(server, "_verification_state", {}))
    yield
    with verification_round_stage._LOCK:
        verification_round_stage._ACTIVE.clear()
        verification_round_stage._REPORTED.clear()
    server._verification_legacy_state.clear()
    server._verification_legacy_state.update(legacy)
    server._verification_state.clear()
    server._verification_state.update(handles)


@pytest.fixture
def plan_dir(tmp_path: Path) -> Path:
    """A plan directory."""
    directory = tmp_path / "plans" / PLAN_ID
    directory.mkdir(parents=True)
    return directory


@pytest.fixture
def project_dir(tmp_path: Path) -> Path:
    """The project directory next to the plan."""
    project = tmp_path / "project"
    project.mkdir()
    return project


def _spy_on_marks(monkeypatch) -> List[Tuple[str, Dict[str, Any]]]:
    """Record every ``mark_stage`` call — and still let it do its work.

    The spy delegates to the real function, so the sidecar is written and
    the registry is updated exactly as production does it.  The cases
    below therefore assert on what the production path really did, not on
    a mock's idea of it.
    """
    calls: List[Tuple[str, Dict[str, Any]]] = []
    real = verification_round_stage.mark_stage

    def spy(plan_dir, plan_id, stage, clear=False, **details):
        calls.append((str(stage), dict(details)))
        return real(plan_dir, plan_id, stage, clear=clear, **details)

    monkeypatch.setattr(verification_round_stage, "mark_stage", spy)
    return calls


def _stub_the_round(monkeypatch, exit_code: int = 0) -> None:
    """Make the round's children and bookkeeping harmless.

    The round's own steps are NOT stubbed — only the things around them
    (the child process, the fact pump, the database).  What the round
    marks is what is under test.
    """
    handle = Mock()
    handle.pid = 4242

    monkeypatch.setattr(
        routes_verification, "spawn_verification_worker",
        lambda *a, **k: handle,
    )
    monkeypatch.setattr(
        routes_verification, "wait_verification_worker",
        lambda handle, budget_seconds=None: exit_code,
    )
    monkeypatch.setattr(
        routes_verification, "pump_verification_facts",
        lambda plan_id, directory, after_seq=0: (3, 7, {"report": {"ok": True}}),
    )
    monkeypatch.setattr(
        routes_verification, "_release_worker_sandbox", lambda handle: None,
    )

    import executor_runtime

    monkeypatch.setattr(
        executor_runtime, "wait_and_record", lambda handle: None,
    )

    monkeypatch.setattr(server, "_claim_verification_round", lambda plan_id: None)
    monkeypatch.setattr(
        server, "_release_verification_round", lambda plan_id: None,
    )
    monkeypatch.setattr(
        server, "_clear_verification_handle", lambda plan_id: None,
    )


# ---------------------------------------------------------------------------
# The sidecar's own contract
# ---------------------------------------------------------------------------


def test_the_mark_writes_the_record_the_contract_names(plan_dir: Path) -> None:
    """The sidecar carries exactly the six keys the contract names.

    A reader that has to guess which key holds the stage is a reader
    that cannot answer the question in an incident.
    """
    verification_round_stage.mark_stage(
        plan_dir, PLAN_ID, "waiting_worker_exit", worker_pid=99,
    )

    record = verification_round_stage.read_stage(plan_dir)

    assert record is not None, "the mark must leave a readable record"
    assert set(record) == {
        "plan_id", "stage", "since", "at", "pid", "details",
    }, f"the record's keys drifted: {sorted(record)}"
    assert record["plan_id"] == PLAN_ID
    assert record["stage"] == "waiting_worker_exit"
    assert record["details"] == {"worker_pid": 99}
    assert record["pid"] == os.getpid()
    assert isinstance(record["since"], float)
    assert record["at"].endswith("+00:00")


def test_the_mark_leaves_no_temporary_file_behind(plan_dir: Path) -> None:
    """The atomic write must not litter the plan directory.

    The write goes to a temporary file in the same directory and is then
    renamed; a reader that lists the plan directory must not find the
    scratch file afterwards.
    """
    verification_round_stage.mark_stage(plan_dir, PLAN_ID, "spawned")

    leftovers = [
        path.name for path in plan_dir.iterdir()
        if path.name != verification_round_stage.STAGE_FILENAME
    ]
    assert leftovers == [], f"the plan directory grew scratch files: {leftovers}"


def test_a_mark_never_raises_on_an_unwritable_plan_directory(tmp_path) -> None:
    """A sidecar that cannot be written must not stop the round.

    The plan directory does not exist; the mark must swallow that and
    the caller must never learn about it.
    """
    missing = tmp_path / "no-such-plan"

    verification_round_stage.mark_stage(missing, PLAN_ID, "spawned")

    assert verification_round_stage.read_stage(missing) is None


def test_read_stage_answers_none_for_a_broken_sidecar(plan_dir: Path) -> None:
    """A half-written or non-JSON sidecar is "nobody can say"."""
    (plan_dir / verification_round_stage.STAGE_FILENAME).write_text(
        "{not json", encoding="utf-8",
    )

    assert verification_round_stage.read_stage(plan_dir) is None


def test_clear_stage_forgets_the_round_but_leaves_the_evidence(
    plan_dir: Path,
) -> None:
    """The registry entry goes; the sidecar stays.

    The sidecar is the last evidence of where the round was when it
    ended — an operator reading the plan directory afterwards needs it.
    """
    verification_round_stage.mark_stage(plan_dir, PLAN_ID, "claim_released")
    verification_round_stage.clear_stage(PLAN_ID)

    assert PLAN_ID not in verification_round_stage.active_stages(), (
        "the round is over: it must not stay in the live registry"
    )
    record = verification_round_stage.read_stage(plan_dir)
    assert record is not None, "the sidecar must stay as the last evidence"
    assert record["stage"] == "claim_released"


# ---------------------------------------------------------------------------
# The stall check
# ---------------------------------------------------------------------------


def test_a_stuck_stage_is_reported_and_the_stacks_are_dumped(
    plan_dir: Path, caplog,
) -> None:
    """A stage that has not moved is warned about — and dumped.

    The dump is the point of the whole exercise: the stage says WHICH
    step is stuck, the dump says WHERE the thread is.
    """
    verification_round_stage.mark_stage(
        plan_dir, PLAN_ID, "applying_verdicts", index=3, total=10,
    )
    # The stage is pinned to a fixed epoch and the check is given the
    # matching "now", so the age is exact.  A wall clock that steps
    # backwards (NTP correction) would otherwise decide whether this
    # case passes — and the case is about the stall check, not about
    # the clock.
    since = 1_000_000.0
    with verification_round_stage._LOCK:
        verification_round_stage._ACTIVE[PLAN_ID]["since"] = since
    now = since + verification_round_stage.STAGE_STALL_SECONDS + 1

    with caplog.at_level("WARNING", logger=verification_round_stage.logger.name):
        stalled = verification_round_stage.check_stalled_rounds(now=now)

    assert len(stalled) == 1, f"the stuck round must be reported: {stalled!r}"
    assert stalled[0]["stage"] == "applying_verdicts"
    assert stalled[0]["details"] == {"index": 3, "total": 10}

    assert any(
        "[verification_watchdog] round stage stuck" in record.message
        and PLAN_ID in record.message
        for record in caplog.records
    ), f"the warning must name the plan: {[r.message for r in caplog.records]}"

    dumps = list((plan_dir / "logs").glob("verification_stage_stuck_*.txt"))
    assert len(dumps) == 1, f"exactly one dump must be written: {dumps!r}"
    body = dumps[0].read_text(encoding="utf-8")
    assert "applying_verdicts" in body, "the dump must carry the stage record"
    assert "Current thread" in body, (
        "the dump must carry the thread stacks, not only the header"
    )


def test_the_same_stall_is_reported_only_once(plan_dir: Path, caplog) -> None:
    """The heartbeat ticks every thirty seconds; a stuck round does not move.

    Without the once-only rule the same dump would be rewritten over and
    over and the first one would be buried.
    """
    verification_round_stage.mark_stage(plan_dir, PLAN_ID, "check_cycle_conditions")
    since = 1_000_000.0
    with verification_round_stage._LOCK:
        verification_round_stage._ACTIVE[PLAN_ID]["since"] = since
    now = since + verification_round_stage.STAGE_STALL_SECONDS + 1

    with caplog.at_level("WARNING", logger=verification_round_stage.logger.name):
        first = verification_round_stage.check_stalled_rounds(now=now)
        second = verification_round_stage.check_stalled_rounds(now=now)

    assert len(first) == 1, "the first check must report the stall"
    assert second == [], "the second check must not repeat itself"
    dumps = list((plan_dir / "logs").glob("verification_stage_stuck_*.txt"))
    assert len(dumps) == 1, f"the dump must not be rewritten: {dumps!r}"


def test_a_fresh_stage_is_not_a_stall(plan_dir: Path) -> None:
    """A stage that was just entered is not stuck."""
    verification_round_stage.mark_stage(plan_dir, PLAN_ID, "spawned")

    assert verification_round_stage.check_stalled_rounds() == []


def test_a_stage_that_waits_for_a_human_is_not_a_stall(plan_dir: Path) -> None:
    """``waiting_open_decisions`` is the round asking a person a question.

    That wait can last hours; it is not a stall, and warning about it
    every thirty seconds would train the reader to ignore the warning.
    """
    verification_round_stage.mark_stage(
        plan_dir, PLAN_ID, "waiting_open_decisions",
    )
    since = 1_000_000.0
    with verification_round_stage._LOCK:
        verification_round_stage._ACTIVE[PLAN_ID]["since"] = since
    now = since + (verification_round_stage.STAGE_STALL_SECONDS * 10)

    assert verification_round_stage.check_stalled_rounds(now=now) == [], (
        "waiting for a human must never be reported as a stall"
    )


def test_the_stall_threshold_can_be_overridden_by_the_environment(
    monkeypatch,
) -> None:
    """The threshold is an operational knob, read on every call."""
    monkeypatch.setenv("PDT_VERIFICATION_STAGE_STALL_SECONDS", "42")
    assert verification_round_stage.stall_threshold() == 42.0

    monkeypatch.setenv("PDT_VERIFICATION_STAGE_STALL_SECONDS", "not a number")
    assert verification_round_stage.stall_threshold() == (
        verification_round_stage.STAGE_STALL_SECONDS
    ), "a malformed override must fall back to the default"


# ---------------------------------------------------------------------------
# The production path: the round's own steps
# ---------------------------------------------------------------------------


def test_the_round_marks_every_step_in_order(
    plan_dir: Path, monkeypatch,
) -> None:
    """The round says where it is, step by step, in order.

    This goes through the production entry point
    (``routes.verification.run_verification_round_in_child``) — a case
    that called the mark helper directly would be green whether or not
    the round was wired to it.
    """
    _stub_the_round(monkeypatch)
    marks = _spy_on_marks(monkeypatch)

    outcome = routes_verification.run_verification_round_in_child(
        PLAN_ID, plan_dir, plan_dir.parent,
        round_number=1, token="tok", epoch=3,
    )

    assert outcome.get("status") == "round_finished", (
        f"the stubbed round must still answer: {outcome!r}"
    )
    assert [stage for stage, _ in marks] == ROUND_STAGES, (
        "the round's stages must be marked in this order; got "
        f"{[stage for stage, _ in marks]!r}"
    )


def test_the_round_leaves_its_last_stage_on_disk(plan_dir: Path, monkeypatch) -> None:
    """After the round, the sidecar says where the round ended.

    The record is the evidence an operator reads after the fact — the
    round's last word on where it was.
    """
    _stub_the_round(monkeypatch)

    routes_verification.run_verification_round_in_child(
        PLAN_ID, plan_dir, plan_dir.parent,
        round_number=1, token="tok", epoch=3,
    )

    record = verification_round_stage.read_stage(plan_dir)
    assert record is not None, "the round must leave its last stage behind"
    assert record["stage"] == "claim_released"


def test_the_round_leaves_the_live_registry_after_it_ends(
    plan_dir: Path, monkeypatch,
) -> None:
    """A round that ended must not sit in the live registry.

    Otherwise the last stage's age keeps growing and the watchdog warns
    about a round that finished normally.
    """
    _stub_the_round(monkeypatch)

    routes_verification.run_verification_round_in_child(
        PLAN_ID, plan_dir, plan_dir.parent,
        round_number=1, token="tok", epoch=3,
    )

    assert PLAN_ID not in verification_round_stage.active_stages()


def test_the_round_marks_the_worker_budget_exhaustion(
    plan_dir: Path, monkeypatch,
) -> None:
    """The "the child said nothing yet" exit is marked too.

    This is the path where the child is still running and the parent
    gives up waiting: it is a normal exit, but it is an exit, and the
    stage record has to show which one it was.
    """
    _stub_the_round(monkeypatch, exit_code=None)
    marks = _spy_on_marks(monkeypatch)

    outcome = routes_verification.run_verification_round_in_child(
        PLAN_ID, plan_dir, plan_dir.parent,
        round_number=1, token="tok", epoch=3,
    )

    assert outcome.get("status") == "running", f"got {outcome!r}"
    stages = [stage for stage, _ in marks]
    assert "worker_budget_exhausted" in stages, (
        f"the budget-exhausted exit must be marked: {stages!r}"
    )
    assert stages.index("worker_exited") < stages.index("worker_budget_exhausted")


def test_every_verdict_refreshes_the_stall_clock(
    plan_dir: Path, monkeypatch,
) -> None:
    """The per-verdict mark is what makes a stuck verdict visible.

    A stall on the third verdict of ten looks like a slow loop unless the
    clock is refreshed after each verdict — then the age belongs to the
    verdict, not to the loop.
    """
    verification = Mock()
    conn = Mock()
    monkeypatch.setattr(
        server, "_open_verification_state",
        lambda: (conn, Mock(), verification),
    )
    marks = _spy_on_marks(monkeypatch)

    routes_verification._apply_verification_facts(
        PLAN_ID,
        verdicts=[{"vp_id": "VP-1"}, {"vp_id": "VP-2"}, {"vp_id": "VP-3"}],
        progress={"current_vp": "VP-3"},
        results={"ok": True},
        plan_dir=plan_dir,
    )

    stages = [stage for stage, _ in marks]
    assert stages == APPLY_STAGES, (
        f"the fact-application steps must be marked in this order: {stages!r}"
    )
    indexed = [
        details for stage, details in marks
        if stage == "applying_verdicts" and "index" in details
    ]
    assert [entry["index"] for entry in indexed] == [1, 2, 3], (
        f"each verdict must be marked with its index: {indexed!r}"
    )
    assert all(entry["total"] == 3 for entry in indexed), (
        f"each verdict must be marked with the total: {indexed!r}"
    )


def test_a_verdict_mark_refreshes_the_stall_clock(
    plan_dir: Path, monkeypatch,
) -> None:
    """The per-verdict mark restarts the stall clock.

    This is the property the stall check reads: a stage that has not
    been re-marked is a stage the round never came back from — so a
    stage that HAS just been re-marked must not be reported, however
    long the previous stage sat there.

    The case is stated that way on purpose.  The naive form ("the
    timestamp must be larger than the one before") is a statement about
    the **wall clock**, not about the stall check: ``time.time()`` is
    not monotonic, and an NTP correction that steps the clock back a
    few dozen milliseconds would decide whether the case passes.
    """
    verification = Mock()
    conn = Mock()
    monkeypatch.setattr(
        server, "_open_verification_state",
        lambda: (conn, Mock(), verification),
    )
    marks = _spy_on_marks(monkeypatch)

    # A stage that has been sitting there for longer than the threshold.
    verification_round_stage.mark_stage(plan_dir, PLAN_ID, "applying_verdicts")
    stale = 1_000_000.0
    with verification_round_stage._LOCK:
        verification_round_stage._ACTIVE[PLAN_ID]["since"] = stale

    routes_verification._apply_verification_facts(
        PLAN_ID, verdicts=[{"vp_id": "VP-1"}], plan_dir=plan_dir,
    )

    # The re-mark made the stage fresh again: the stall check no longer
    # sees a stuck stage ...
    assert verification_round_stage.check_stalled_rounds() == [], (
        "the per-verdict mark must restart the stall clock"
    )
    # ... and the record says which verdict it is on.  (The registry
    # holds the LATEST stage only, so the indexed mark is read off the
    # recorded calls rather than off the registry.)
    indexed = [
        details for stage, details in marks
        if stage == "applying_verdicts" and "index" in details
    ]
    assert [entry["index"] for entry in indexed] == [1], (
        f"the per-verdict mark must carry the verdict's index: {indexed!r}"
    )
    record = verification_round_stage.active_stages()[PLAN_ID]
    assert record["since"] != stale, (
        f"the record must have been refreshed: {record!r}"
    )


# ---------------------------------------------------------------------------
# The production path: the heartbeat tick
# ---------------------------------------------------------------------------


def test_the_heartbeat_tick_checks_for_stalled_rounds(
    plan_dir: Path, monkeypatch, caplog,
) -> None:
    """The tick is what asks "is a round stuck?" every thirty seconds.

    The check is reached through the production tick
    (``server.HeartbeatMonitor._tick``) — a case that called
    ``check_stalled_rounds`` directly would be green whether or not the
    tick was wired to it.
    """
    monkeypatch.setattr(server.HeartbeatMonitor, "_check_once", lambda self: None)
    monkeypatch.setattr(server.HeartbeatMonitor, "_expire_hitl_decisions",
                        lambda self: None)
    import quota_resume

    monkeypatch.setattr(quota_resume, "run_resume_sweep", lambda: None)
    monkeypatch.setenv("PDT_VERIFICATION_STAGE_STALL_SECONDS", "0.001")

    verification_round_stage.mark_stage(
        plan_dir, PLAN_ID, "waiting_worker_exit",
    )
    time.sleep(0.05)

    with caplog.at_level("WARNING", logger=verification_round_stage.logger.name):
        server.HeartbeatMonitor(interval=30)._tick()

    dumps = list((plan_dir / "logs").glob("verification_stage_stuck_*.txt"))
    assert len(dumps) == 1, (
        "the tick must dump the stacks of a stuck round; got "
        f"{[str(path) for path in dumps]!r}"
    )
    assert any(
        "[verification_watchdog] round stage stuck" in record.message
        for record in caplog.records
    ), f"the tick must warn: {[r.message for r in caplog.records]}"


def test_a_failing_stall_check_cannot_take_the_tick_down(monkeypatch) -> None:
    """The check runs on every tick; a broken check must not stop it.

    The tick is the thing that runs every thirty seconds whether or not
    a plan is in flight — a monitor that died on its first failure would
    leave every later check undone, silently.
    """
    monkeypatch.setattr(server.HeartbeatMonitor, "_check_once", lambda self: None)
    monkeypatch.setattr(server.HeartbeatMonitor, "_expire_hitl_decisions",
                        lambda self: None)
    import quota_resume

    monkeypatch.setattr(quota_resume, "run_resume_sweep", lambda: None)

    def boom():
        raise RuntimeError("the stall check exploded")

    monkeypatch.setattr(
        verification_round_stage, "check_stalled_rounds", boom,
    )

    server.HeartbeatMonitor(interval=30)._tick()


def test_the_stage_marks_change_nothing_about_the_round(
    plan_dir: Path, monkeypatch,
) -> None:
    """The round's answer is the same with the marks as without them.

    The stage record is a witness: it must not decide, and it must not
    change what the round reports.
    """
    _stub_the_round(monkeypatch)
    marks = _spy_on_marks(monkeypatch)

    outcome = routes_verification.run_verification_round_in_child(
        PLAN_ID, plan_dir, plan_dir.parent,
        round_number=1, token="tok", epoch=3,
    )

    assert outcome == {
        "status": "round_finished",
        "report": {"ok": True},
        "exit_code": 0,
        "facts_applied": 3,
        "last_seq": 7,
        "quota_exhaustion": None,
    }, f"the round's answer must not change: {outcome!r}"
    assert marks, "the round must still have marked its steps"


# ---------------------------------------------------------------------------
# The production path: the loop's post-dispatch segment
# ---------------------------------------------------------------------------


def _stub_the_auto_loop(monkeypatch, project_dir: Path) -> None:
    """Make the auto-loop's surroundings harmless.

    The loop's **body** — the dispatch and the judgment — is NOT stubbed
    away: the stage marks under test are in it.  What is stubbed is the
    world around it (the database, the orchestrator's own machinery, the
    round's dispatch), so the loop reaches the post-dispatch segment and
    stops there.
    """
    import verification_loop

    class _FakePlanState:
        def __init__(self, directory):
            self.directory = directory

        def ensure_row(self):
            return None

        def set_verification_max_rounds(self, rounds):
            return None

    class _FakeOrchestrator:
        def __init__(self, *args, **kwargs):
            self.plan_state = None

        def check_cycle_conditions(self, report, round_number=None):
            return {"status": "passed", "repair_tasks": []}

    def _no_state():
        raise RuntimeError("no state database in this case")

    monkeypatch.setattr(server, "PlanState", _FakePlanState)
    monkeypatch.setattr(server, "_legacy_round_record", lambda plan_id: None)
    monkeypatch.setattr(server, "create_coding_tool", lambda *a, **k: Mock())
    monkeypatch.setattr(server, "_open_verification_state", _no_state)
    monkeypatch.setattr(server, "VerificationOrchestrator", _FakeOrchestrator)
    monkeypatch.setattr(
        server, "_record_verification_terminal", lambda *a, **k: None,
    )
    monkeypatch.setattr(
        verification_loop, "_dispatch_verification_round",
        lambda *a, **k: ({"verification_results": [], "rounds": []}, None),
    )
    monkeypatch.setattr(
        verification_loop, "_service_preflight_blocked_report", lambda report: None,
    )
    monkeypatch.setattr(
        verification_loop, "_binary_freshness_blocked_report", lambda report: None,
    )
    monkeypatch.setattr(
        verification_loop, "_base_drift_blocked_report", lambda report: None,
    )
    monkeypatch.setattr(
        verification_loop, "_record_dispatch_bindings", lambda *a, **k: None,
    )
    monkeypatch.setattr(
        verification_loop, "_wait_for_open_verification_decisions",
        lambda *a, **k: None,
    )
    monkeypatch.setattr(
        verification_loop, "_reconcile_failure_history", lambda plan_id: {},
    )
    monkeypatch.setattr(
        verification_loop, "_close_round_in_ledger", lambda *a, **k: None,
    )
    monkeypatch.setattr(
        verification_loop, "_get_pending_repair_tasks", lambda *a, **k: [],
    )
    monkeypatch.setattr(
        verification_loop, "_round_failed_vp_ids", lambda *a, **k: [],
    )


def test_the_loop_marks_its_post_dispatch_steps(
    plan_dir: Path, project_dir: Path, monkeypatch,
) -> None:
    """The judgment segment says where it is too.

    The round's own marks answer "where is the round stuck"; these answer
    "the round came back and the judgment never finished".  Both halves
    were blind on 2026-12-17.
    """
    import verification_loop

    _stub_the_auto_loop(monkeypatch, project_dir)
    marks = _spy_on_marks(monkeypatch)

    verification_loop._run_auto_verification_loop_inner(
        PLAN_ID, plan_dir, project_dir, max_rounds=1,
    )

    stages = [stage for stage, _ in marks]
    for expected in (
        "post_dispatch_checks",
        "waiting_open_decisions",
        "open_decisions_settled",
        "reconciling_failure_history",
        "failure_history_reconciled",
        "check_cycle_conditions",
        "cycle_conditions_judged",
    ):
        assert expected in stages, (
            f"the loop must mark {expected!r}; got {stages!r}"
        )
    assert stages.index("post_dispatch_checks") < stages.index("waiting_open_decisions")
    assert stages.index("waiting_open_decisions") < stages.index("open_decisions_settled")
    assert stages.index("failure_history_reconciled") < stages.index("check_cycle_conditions")
    assert stages.index("check_cycle_conditions") < stages.index("cycle_conditions_judged")


def test_the_loop_forgets_its_stage_when_it_is_done(
    plan_dir: Path, project_dir: Path, monkeypatch,
) -> None:
    """A loop that ended must not stay in the live registry.

    Otherwise the last stage's age keeps growing and the watchdog warns
    about a plan that finished normally — a false alarm on every plan.
    """
    import verification_loop

    _stub_the_auto_loop(monkeypatch, project_dir)
    marks = _spy_on_marks(monkeypatch)

    verification_loop._run_auto_verification_loop_inner(
        PLAN_ID, plan_dir, project_dir, max_rounds=1,
    )

    stages = [stage for stage, _ in marks]
    assert "cycle_conditions_judged" in stages, (
        f"the loop must have reached the judgment: {stages!r}"
    )
    assert PLAN_ID not in verification_round_stage.active_stages(), (
        "the finished loop must leave the live registry"
    )


def test_the_pump_forwards_the_plan_directory_to_the_writer(
    plan_dir: Path, monkeypatch,
) -> None:
    """The fact pump hands the plan directory down to the writer.

    ``pump_verification_facts`` is what the round calls; the marks live
    in ``_apply_verification_facts``, which only knows where to write
    the sidecar if the pump passes the directory down.  Without this
    case the forwarding would be untested, and the verdict marks would
    silently never happen.
    """
    import executor_facts
    import verification_worker as worker

    monkeypatch.setattr(
        executor_facts, "read_facts",
        lambda directory: [
            {
                "seq": 1,
                "kind": worker.FACT_VERDICT_APPENDED,
                "verdict": {"vp_id": "VP-1", "status": "PASSED"},
            },
        ],
    )
    verification = Mock()
    conn = Mock()
    monkeypatch.setattr(
        server, "_open_verification_state",
        lambda: (conn, Mock(), verification),
    )
    marks = _spy_on_marks(monkeypatch)

    applied, last_seq, _report = routes_verification.pump_verification_facts(
        PLAN_ID, plan_dir, after_seq=0,
    )

    assert applied == 1 and last_seq == 1
    stages = [stage for stage, _ in marks]
    assert "applying_verdicts" in stages, (
        f"the pump must reach the writer, which marks the verdicts: {stages!r}"
    )
    record = verification_round_stage.read_stage(plan_dir)
    assert record is not None, "the sidecar must have been written"


def test_a_clear_mark_drops_the_live_stage_and_the_sidecar(
    plan_dir: Path,
) -> None:
    """``clear=True`` means the live stage is over.

    The plan leaves the registry and the sidecar goes — the two together
    say "there is no stage in flight any more", which is what a round
    that was torn down looks like.
    """
    verification_round_stage.mark_stage(plan_dir, PLAN_ID, "spawned")

    verification_round_stage.mark_stage(
        plan_dir, PLAN_ID, "spawned", clear=True,
    )

    assert PLAN_ID not in verification_round_stage.active_stages(), (
        "a cleared stage must not stay in the live registry"
    )
    assert verification_round_stage.read_stage(plan_dir) is None, (
        "a cleared stage must not leave a sidecar behind"
    )
