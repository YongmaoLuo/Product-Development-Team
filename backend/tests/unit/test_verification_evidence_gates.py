"""The three "do not be fooled by fake evidence" gates, driven end to end.

Why this module exists
----------------------
A repair task's ``test_command`` passed at 16:54:25 and its target
verification point was still FAILED in the 17:20 and 17:45 rounds.  The
executor log said why::

    [repair-02] task_preflight_test_command: ... PASSED
    Pre-flight test_command passed for task [repair-02]; skipping subagent invocation.

and ``plan_tasks`` agreed: ``status='completed'``, ``commit_sha=NULL``,
and no ``[task-repair-02]`` commit anywhere in ``git log --all``.  So the
repair never ran — and the termination gate counted that round as a spent
attempt, concluded "the same failure repeated three times, repairing it
made no progress", and stopped.  The premise was false.

Three gates close that shape of lie, and each has a test here:

1. **the negative control** — a repair task's ``test_command`` is run on
   the pre-repair tree before the task is dispatched.  Green means the
   command does not cover the defect, so the task is marked
   ``rejected_unverifiable`` and handed back to the repair generator
   instead of being dispatched.  Red means it reproduces the failure, so
   the task is credible.  Inconclusive (no command, no tree, a timeout,
   an environment that could not start it) means **neither** — the task
   is dispatched anyway and carries the marker, because an environment
   problem is not a statement about the task.
2. **the termination gate's self-proof** — before stopping on
   ``same_failure_repeated_after_max_attempts`` the round lists the raw
   evidence behind the count, and refuses the stop when any counted
   round was not a genuine repair.
3. **the report's contradiction label** — a repair record that says
   ``status=completed`` next to an empty ``commit_sha`` is labelled, and
   the label surfaces in the report's summary and class counts.

Every test drives the **production entry point** —
:meth:`VerificationOrchestrator.check_cycle_conditions`, or the report
write boundary — so a gate that is not wired into the live path cannot
pass here.  No network, no model: the repair generator, the verification
agent and the triage judge are doubles, and the only real side effects
are pytest's ``tmp_path`` and a throwaway git repository inside it.
"""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path
from typing import Any, Dict, List, Optional
from unittest.mock import patch

import pytest

_BACKEND_DIR = Path(__file__).resolve().parents[2]
if str(_BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(_BACKEND_DIR))

from verification.evidence_gates import (  # noqa: E402
    CONTRADICTION_COMPLETED_WITHOUT_COMMIT,
    MARKER_NEGATIVE_CONTROL_INCONCLUSIVE,
    NEGATIVE_CONTROL_GREEN,
    NEGATIVE_CONTROL_INCONCLUSIVE,
    NEGATIVE_CONTROL_RED,
    STATUS_REJECTED_UNVERIFIABLE,
)
from verification_persistence import VerificationPersistenceManager  # noqa: E402


#: The point the accident's repair task was supposed to fix.
STUCK_VP = "VP-031"

#: The points that turned red in the same round and had nothing to do
#: with the stuck one.
BYSTANDER_VPS = ["VP-005", "VP-006"]

#: The class every unclassified failure reads as.
DEFECT = "deliverable_defect"

#: The separator :func:`_decision_key_str` puts between the two halves.
_KEY_SEP = "|"


# ---------------------------------------------------------------------------
# Harness
# ---------------------------------------------------------------------------


@pytest.fixture
def state_db(tmp_path, monkeypatch):
    """Hermetic state.db — the orchestrator persists through it."""
    db = tmp_path / "state.db"
    monkeypatch.setenv("PDT_STATE_DB_PATH", str(db))
    return db


def _write_plan_state(plan_dir: Path) -> None:
    state = {
        "plan_id": plan_dir.name,
        "current_phase": "executing",
        "completed_phases": ["execution"],
        "review_rounds": {"prd": 0, "arch": 0, "test": 0},
        "flags": {},
        "verification": {
            "status": "pending",
            "round": 0,
            "max_rounds": 3,
            "stop_reason": None,
        },
    }
    (plan_dir / "plan_state.json").write_text(json.dumps(state), encoding="utf-8")


def _report(vp_ids: List[str]) -> Dict[str, Any]:
    return {
        "overall_status": "FAILED",
        "verification_results": [
            {"id": vp_id, "status": "FAILED", "title": vp_id} for vp_id in vp_ids
        ],
        "requirement_deviations": [],
    }


def _failed_vps(vp_ids: List[str]) -> List[Dict[str, Any]]:
    return [
        {"id": vp_id, "title": vp_id, "priority": "high"} for vp_id in vp_ids
    ]


def _contents(vp_ids: List[str], test_command: str) -> List[Dict[str, Any]]:
    """One repair content row per point, all sharing one ``test_command``."""
    return [
        {
            "failed_vp_id": vp_id,
            "title": f"repair {vp_id}",
            "description": "rework the deliverable",
            "acceptance_criteria": "the point passes",
            "files_to_modify": ["backend/thing.py"],
            "test_command": test_command,
        }
        for vp_id in vp_ids
    ]


class _Generator:
    """A repair generator double that records what it was asked."""

    def __init__(self, contents: List[Dict[str, Any]]) -> None:
        self.contents = list(contents)
        self.calls: List[Dict[str, Any]] = []

    def generate_repair_contents(self, failed_vps, round_number, **kwargs):
        self.calls.append(
            {"failed_vps": list(failed_vps), "round_number": round_number,
             "kwargs": kwargs}
        )
        return list(self.contents)


def _run_round(
    tmp_path: Path,
    vp_ids: List[str],
    test_command: str,
    *,
    round_number: int = 1,
    generator: Optional[_Generator] = None,
    prepare=None,
    after_start=None,
):
    """Drive one failed round through ``check_cycle_conditions``.

    Returns ``(result, orchestrator, generator)``.
    """
    from verification import VerificationOrchestrator

    plan_dir = tmp_path / "plans" / "test-plan"
    plan_dir.mkdir(parents=True, exist_ok=True)
    project_dir = tmp_path / "projects" / "test-project"
    project_dir.mkdir(parents=True, exist_ok=True)
    _write_plan_state(plan_dir)

    report = _report(vp_ids)
    gen = generator or _Generator(_contents(vp_ids, test_command))

    with patch(
        "verification.verification_report_reader.extract_failed_vps_with_paths",
        return_value=_failed_vps(vp_ids),
    ), patch("verification.orchestrator.VerificationAgent"), \
         patch("verification.orchestrator.RepairTaskGenerator"):
        orch = VerificationOrchestrator(plan_dir, project_dir, object())
        orch.verification_agent.run_full_verification.return_value = report
        orch.repair_generator = gen
        orch.start_verification_cycle(round_number=round_number)
        if after_start is not None:
            after_start(orch, plan_dir, project_dir)
        result = orch.check_cycle_conditions(report, round_number=round_number)
    return result, orch, gen


def _task_vp_ids(result: Dict[str, Any]) -> List[str]:
    return sorted(
        str(task.get("failed_vp_id") or "")
        for task in result.get("repair_tasks") or []
    )


def _record_for(result: Dict[str, Any], vp_id: str) -> Dict[str, Any]:
    for record in result.get("negative_control_records") or []:
        if record.get("vp_id") == vp_id and not record.get("regenerated"):
            return record
    raise AssertionError(
        f"no negative-control record for {vp_id}: "
        f"{result.get('negative_control_records')!r}"
    )


def _write_plan_task(
    plan_id: str, task_id: str, vp_id: str, round_number: int,
    *, status: str, commit_sha: Optional[str],
) -> None:
    """Write one ``plan_tasks`` row the way the executor's own write does."""
    from state_machine.db.connection import open as open_db
    from state_machine.db.schema import migrate
    from state_machine.repositories.plan_task_repository import PlanTaskRepository

    conn = open_db(_state_db_path())
    try:
        migrate(conn)
        repo = PlanTaskRepository(conn)
        repo.add_task(plan_id, {
            "id": task_id,
            "title": f"repair {vp_id}",
            "description": "rework the deliverable",
            "files_to_modify": ["backend/thing.py"],
            "failed_vp_id": vp_id,
            "round": round_number,
        })
        fields: Dict[str, Any] = {"status": status}
        if commit_sha is not None:
            fields["commit_sha"] = commit_sha
        repo.update_task(plan_id, task_id, fields)
    finally:
        conn.close()


def _state_db_path() -> Path:
    import os

    return Path(os.environ["PDT_STATE_DB_PATH"])


def _git_repo_with_task_commit(project_dir: Path, task_id: str) -> None:
    """A throwaway repository whose history carries ``[task-<id>]``."""
    subprocess.run(
        ["git", "init", "-q"], cwd=str(project_dir), check=True,
    )
    subprocess.run(
        ["git", "config", "user.email", "gate@example.invalid"],
        cwd=str(project_dir), check=True,
    )
    subprocess.run(
        ["git", "config", "user.name", "gate"], cwd=str(project_dir), check=True,
    )
    (project_dir / "thing.py").write_text("value = 1\n", encoding="utf-8")
    subprocess.run(["git", "add", "-A"], cwd=str(project_dir), check=True)
    subprocess.run(
        ["git", "commit", "-q", "-m", f"[task-{task_id}] repair the thing"],
        cwd=str(project_dir), check=True,
    )


def _force_stuck(orch, vp_id: str, counts: int = 2) -> None:
    """Put ``vp_id``'s same-cause count one round short of the cap.

    ``check_cycle_conditions`` bumps a key that failed in the previous
    round, so a count of ``cap - 1`` reaches the cap on this round.
    """
    orch._previous_failed_keys = {(vp_id, DEFECT)}
    orch._same_failure_counts = {f"{vp_id}{_KEY_SEP}{DEFECT}": counts}


def _stub_triage_stop(orch) -> None:
    """A triage verdict that says "stop" — no model call."""
    orch.classify_cycle = lambda key, report, round_number: {
        "should_stop": True,
        "stop_reason": {
            "reason": "criterion_defect_without_replacement",
            "vp_id": key[0],
            "failure_class": key[1],
            "triage_rationale": "the criterion is broken and nobody said what it should be",
        },
        "reason": "criterion_defect_without_replacement",
        "void_counter": False,
    }


# ---------------------------------------------------------------------------
# 1. The negative control refuses a task whose command was already green
# ---------------------------------------------------------------------------


def test_a_command_that_is_green_before_the_repair_is_not_dispatched(
    tmp_path, state_db,
):
    """A repair task whose ``test_command`` already passes is refused.

    This is the accident: the executor's pre-flight ran the command,
    found it green, skipped the subagent and marked the task
    ``completed`` with no commit.  Dispatching such a task is how a loop
    concludes "we repaired this three times" over a repair that never
    ran.

    The gate runs the command **on the pre-repair tree** and refuses the
    task when it is green: ``rejected_unverifiable``, not dispatched,
    and handed back to the repair generator with the reason.
    """
    result, _orch, gen = _run_round(
        tmp_path, [STUCK_VP], "exit 0",
    )

    record = _record_for(result, STUCK_VP)
    assert record["verdict"] == NEGATIVE_CONTROL_GREEN, record
    assert record["exit_code"] == 0, record
    assert record["status"] == STATUS_REJECTED_UNVERIFIABLE, record
    assert record.get("dispatched") is not True, record
    assert "修复前就是绿的" in record["rejection_reason"], record
    # …and the task is not in the list the executor will run.
    assert STUCK_VP not in _task_vp_ids(result), result["repair_tasks"]
    # The rejection went back to the generator, with the reason on the
    # channel it already reads.
    assert len(gen.calls) >= 2, gen.calls
    feedback = gen.calls[-1]["kwargs"].get("previous_failure_feedback") or {}
    assert STUCK_VP in feedback, feedback
    assert "负控拦下" in feedback[STUCK_VP][0]["actual_result"], feedback


def test_removing_the_negative_control_step_dispatches_the_unverifiable_task(
    tmp_path, state_db,
):
    """The negative control for test 1.

    With the gate bypassed, the very same round dispatches the task
    whose command was already green — which is what makes test 1's
    assertion a statement about the gate rather than about the fixture.

    The bypass is installed on the **instance** the round is about to
    run, not on the class.  A class-level patch is not reliable here:
    another test in this suite reloads ``verification.orchestrator``,
    after which the class reachable through the package and the class
    reachable through the submodule are two different objects, and a
    patch on one of them silently misses the other.  An instance
    attribute cannot miss.
    """
    def _bypass(orch, plan_dir, project_dir):
        orch._apply_negative_control = (
            lambda tasks, round_number, **kwargs: (list(tasks), [])
        )

    result, _orch, _gen = _run_round(
        tmp_path, [STUCK_VP], "exit 0", after_start=_bypass,
    )

    assert STUCK_VP in _task_vp_ids(result), (
        "with the gate removed the green-before-repair task must still be "
        f"dispatched; it was not: {result['repair_tasks']!r}"
    )
    assert result.get("negative_control_records") == [], result


# ---------------------------------------------------------------------------
# 2. The negative control does not hurt a credible task
# ---------------------------------------------------------------------------


def test_a_command_that_is_red_before_the_repair_is_dispatched(
    tmp_path, state_db,
):
    """A command that fails on the pre-repair tree reproduces the failure.

    It is exactly what the task claims to verify, so the task is
    dispatched exactly as it would have been without the gate.
    """
    result, _orch, gen = _run_round(tmp_path, [STUCK_VP], "exit 1")

    record = _record_for(result, STUCK_VP)
    assert record["verdict"] == NEGATIVE_CONTROL_RED, record
    assert record["exit_code"] == 1, record
    assert record.get("dispatched") is True, record
    assert "contradiction" not in record, record
    assert STUCK_VP in _task_vp_ids(result), result["repair_tasks"]
    # A credible task is not handed back for regeneration.
    assert len(gen.calls) == 1, gen.calls


def test_an_ordinary_task_with_no_failed_vp_is_not_judged(tmp_path, state_db):
    """The control only runs on repair tasks.

    A row with no ``failed_vp_id`` is not a repair, so it is dispatched
    untouched and gets no record — the gate must not start judging work
    it was never about.
    """
    from verification import VerificationOrchestrator

    plan_dir = tmp_path / "plans" / "test-plan"
    plan_dir.mkdir(parents=True, exist_ok=True)
    project_dir = tmp_path / "projects" / "test-project"
    project_dir.mkdir(parents=True, exist_ok=True)

    tasks = [
        {"id": "plain-01", "test_command": "exit 0", "failed_vp_id": ""},
        {"id": "repair-01", "test_command": "exit 0", "failed_vp_id": STUCK_VP},
    ]
    orch = VerificationOrchestrator.__new__(VerificationOrchestrator)
    orch.plan_dir = plan_dir
    orch.project_dir = project_dir

    kept, records = VerificationOrchestrator._apply_negative_control(
        orch, tasks, 1,
    )

    assert [task["id"] for task in kept] == ["plain-01"], kept
    assert [record["task_id"] for record in records] == ["repair-01"], records


# ---------------------------------------------------------------------------
# 3. An inconclusive control dispatches anyway, marked
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "command,why",
    [
        ("definitely-not-a-command-on-this-host", "the command does not exist"),
        ("", "the task has no test_command at all"),
    ],
)
def test_an_inconclusive_control_dispatches_the_task_marked(
    tmp_path, state_db, command, why,
):
    """An environment that cannot answer is **not** a verdict.

    The command never got to run, so it neither reproduced nor cleared
    the failure.  Swallowing the task over that would be a worse bug
    than the one the gate closes, so the task is dispatched and carries
    ``negative_control_inconclusive``.
    """
    result, _orch, _gen = _run_round(tmp_path, [STUCK_VP], command)

    record = _record_for(result, STUCK_VP)
    assert record["verdict"] == NEGATIVE_CONTROL_INCONCLUSIVE, (
        f"{why}: {record}"
    )
    assert record.get("marker") == MARKER_NEGATIVE_CONTROL_INCONCLUSIVE, record
    assert record.get("dispatched") is True, record
    assert STUCK_VP in _task_vp_ids(result), result["repair_tasks"]
    dispatched = [
        task for task in result["repair_tasks"]
        if str(task.get("failed_vp_id")) == STUCK_VP
    ]
    assert dispatched and dispatched[0].get(
        MARKER_NEGATIVE_CONTROL_INCONCLUSIVE
    ) is True, result["repair_tasks"]


def test_a_control_that_times_out_is_inconclusive_not_green(
    tmp_path, state_db,
):
    """A timeout is ``inconclusive`` — never ``green``.

    ``green`` refuses the task; a slow machine must not be able to
    refuse a repair.  The timeout is shortened on the instance, for the
    same reason as above: a class-level patch can land on a class object
    the round never uses, and a ``sleep 30`` that quietly ran to
    completion would come back ``green`` and prove nothing.
    """
    def _shrink(orch, plan_dir, project_dir):
        orch._NEGATIVE_CONTROL_TIMEOUT_SEC = 0.2

    result, _orch, _gen = _run_round(
        tmp_path, [STUCK_VP], "sleep 30", after_start=_shrink,
    )

    record = _record_for(result, STUCK_VP)
    assert record["verdict"] == NEGATIVE_CONTROL_INCONCLUSIVE, record
    assert STUCK_VP in _task_vp_ids(result), result["repair_tasks"]


def test_the_control_records_the_dirty_tree_and_does_not_touch_it(
    tmp_path, state_db,
):
    """A half-finished repair in the tree is recorded, never tidied up.

    The control measures the tree the repair round will actually see.
    Stashing or cleaning first would measure a different one — and the
    operator's uncommitted work is not this gate's to throw away.
    """
    def _dirty(orch, plan_dir, project_dir):
        _git_repo_with_task_commit(project_dir, "seed")
        (project_dir / "half_done.py").write_text("value = 2\n", encoding="utf-8")

    result, _orch, _gen = _run_round(
        tmp_path, [STUCK_VP], "exit 1", after_start=_dirty,
    )

    record = _record_for(result, STUCK_VP)
    assert record["uncommitted_changes"] == 1, record
    # …and the file is still there.
    project_dir = tmp_path / "projects" / "test-project"
    assert (project_dir / "half_done.py").exists()


# ---------------------------------------------------------------------------
# 4. The termination gate must prove its own premise
# ---------------------------------------------------------------------------


def test_a_round_that_never_repaired_refuses_the_termination(
    tmp_path, state_db,
):
    """``commit_sha`` empty + ``status=completed`` ⇒ the repair never ran.

    The counter says "this failure repeated three times".  The evidence
    says the round it is counting produced a task that was marked
    completed without a commit — the shape a passing pre-flight leaves
    behind.  So the round must **not** stop on
    ``same_failure_repeated_after_max_attempts``, and must not hand back
    an empty repair list.
    """
    def _prepare(orch, plan_dir, project_dir):
        _force_stuck(orch, STUCK_VP)
        orch._failure_history = {STUCK_VP: [{"round": 1}, {"round": 2}]}
        _write_plan_task(
            plan_dir.name, "repair-02", STUCK_VP, 1,
            status="completed", commit_sha=None,
        )
        _stub_triage_stop(orch)

    result, _orch, _gen = _run_round(
        tmp_path, [STUCK_VP, *BYSTANDER_VPS], "exit 1",
        round_number=3, after_start=_prepare,
    )

    assert result["should_stop"] is False, result
    assert result["status"] != "loop_stopped", result
    stop_reason = result.get("stop_reason")
    assert "same_failure_repeated_after_max_attempts" not in str(stop_reason), (
        stop_reason
    )
    assert result["repair_tasks"], (
        "the round must keep repairing; an empty list is the bug"
    )
    # The evidence the counter was counting is on the payload, and it
    # says why the stop was refused.
    evidence = result["stuck_evidence"]
    assert evidence, result
    item = evidence[0]
    assert set(item) >= {
        "round", "vp_id", "repair_task_id", "task_status",
        "commit_sha", "end_reason",
    }, item
    assert item["vp_id"] == STUCK_VP, item
    assert item["repair_task_id"] == "repair-02", item
    assert item["task_status"] == "completed", item
    assert item["commit_sha"] == "", item
    assert item["genuine"] is False, item
    assert result["stuck_evidence_genuine"] is False, result
    assert "repair-02" in result["stuck_evidence_refusal_reason"], result


def test_a_preflight_skipped_round_refuses_the_termination(
    tmp_path, state_db,
):
    """The executor's own log names the skipped task — the stop is refused.

    ``status=completed`` with a commit is not the only way a repair can
    turn out not to have happened: the log line
    ``Pre-flight test_command passed for task [repair-02]`` says the
    subagent was never invoked, whatever the row says afterwards.
    """
    def _prepare(orch, plan_dir, project_dir):
        _force_stuck(orch, STUCK_VP)
        orch._failure_history = {STUCK_VP: [{"round": 1}]}
        _write_plan_task(
            plan_dir.name, "repair-02", STUCK_VP, 1,
            status="completed", commit_sha=None,
        )
        logs = plan_dir / "logs"
        logs.mkdir(parents=True, exist_ok=True)
        (logs / "executor_20261206_005421.log").write_text(
            "[repair-02] task_preflight_test_command: ... PASSED\n"
            "Pre-flight test_command passed for task [repair-02]; "
            "skipping subagent invocation.\n",
            encoding="utf-8",
        )
        _stub_triage_stop(orch)

    result, _orch, _gen = _run_round(
        tmp_path, [STUCK_VP], "exit 1", round_number=3, after_start=_prepare,
    )

    assert result["should_stop"] is False, result
    assert result["stuck_evidence"][0]["end_reason"] == "preflight_skipped", (
        result["stuck_evidence"]
    )
    assert result["repair_tasks"], result


def test_removing_the_self_proof_stops_on_the_false_premise(
    tmp_path, state_db,
):
    """The negative control for test 4.

    With the genuineness check forced to "genuine", the very same round
    stops on ``same_failure_repeated_after_max_attempts`` and gives the
    capped point no repair at all — the accident's own behaviour.
    """
    def _prepare(orch, plan_dir, project_dir):
        # Instance-level, for the reason given in the gate-1 control.
        orch._stuck_evidence_is_genuine = lambda evidence: True
        _force_stuck(orch, STUCK_VP)
        orch._failure_history = {STUCK_VP: [{"round": 1}]}
        _write_plan_task(
            plan_dir.name, "repair-02", STUCK_VP, 1,
            status="completed", commit_sha=None,
        )
        _stub_triage_stop(orch)

    result, _orch, _gen = _run_round(
        tmp_path, [STUCK_VP, *BYSTANDER_VPS], "exit 1",
        round_number=3, after_start=_prepare,
    )

    assert result["should_stop"] is True, result
    assert "same_failure_repeated_after_max_attempts" in str(
        result.get("stop_reason")
    ), result.get("stop_reason")
    # The point the round was about gets no repair at all — the false
    # premise is acted on.  (The bystanders are frozen-only-too under the
    # old whole-round clear; the narrowed scope is what test 5 pins.)
    assert STUCK_VP not in _task_vp_ids(result), result["repair_tasks"]
    assert result["stuck_evidence_genuine"] is True, result


# ---------------------------------------------------------------------------
# 5. Only the points that reached the cap are frozen
# ---------------------------------------------------------------------------


def test_only_the_capped_points_are_frozen(tmp_path, state_db):
    """One stuck point must not clear the whole round.

    The accident's round had four failures: the stuck one, and three
    that had just turned red for the first time after passing the round
    before.  ``repair_tasks: []`` gave **all four** zero repair tasks.
    Only the capped point is frozen; the rest are repaired as usual.
    """
    def _prepare(orch, plan_dir, project_dir):
        _force_stuck(orch, STUCK_VP)
        orch._failure_history = {STUCK_VP: [{"round": 1}]}
        _write_plan_task(
            plan_dir.name, "repair-02", STUCK_VP, 1,
            status="completed", commit_sha="c0ffee1",
        )
        _git_repo_with_task_commit(project_dir, "repair-02")
        _stub_triage_stop(orch)

    result, _orch, _gen = _run_round(
        tmp_path, [STUCK_VP, *BYSTANDER_VPS], "exit 1",
        round_number=3, after_start=_prepare,
    )

    # The verdict stands for the capped point…
    assert result["should_stop"] is True, result
    assert "same_failure_repeated_after_max_attempts" in str(
        result.get("stop_reason")
    ), result.get("stop_reason")
    assert result["frozen_vp_ids"] == [STUCK_VP], result
    # …and it is the only one frozen.
    dispatched = _task_vp_ids(result)
    assert dispatched == sorted(BYSTANDER_VPS), result["repair_tasks"]
    assert STUCK_VP not in dispatched, result["repair_tasks"]
    # The evidence travelled with the terminal verdict.
    assert result["stuck_evidence"], result
    assert result["stuck_evidence"][0]["end_reason"] == "committed", result
    assert result["stuck_evidence_genuine"] is True, result


# ---------------------------------------------------------------------------
# 6. The report labels the contradiction
# ---------------------------------------------------------------------------


def test_a_completed_row_with_no_commit_is_labelled():
    """``status=completed`` + empty ``commit_sha`` ⇒ ``contradiction``.

    The record keeps mirroring the database verbatim — the row's own
    claim is the evidence — and only gains the label.
    """
    record = VerificationPersistenceManager._repair_record(
        STUCK_VP, "repair-02",
        {"status": "completed", "commit_sha": "", "title": "repair"},
    )

    assert record["contradiction"] == CONTRADICTION_COMPLETED_WITHOUT_COMMIT
    # The status is **not** rewritten: the claim stays readable.
    assert record["status"] == "completed", record
    assert record["commit_sha"] == "", record


@pytest.mark.parametrize(
    "status,commit_sha",
    [
        ("completed", "c0ffee1"),
        ("pending", ""),
        ("failed", ""),
        ("", ""),
    ],
)
def test_a_healthy_row_carries_no_contradiction(status, commit_sha):
    """The label only appears on the contradicted shape."""
    record = VerificationPersistenceManager._repair_record(
        STUCK_VP, "repair-03",
        {"status": status, "commit_sha": commit_sha, "title": "repair"},
    )

    assert "contradiction" not in record, record


def test_the_contradiction_surfaces_in_the_summary_and_the_counts(
    tmp_path, state_db,
):
    """A contradicted record must not be readable past.

    Left on the row alone it is invisible to anyone reading the
    report's summary or its class counts — which is where a reader looks
    first.  The row here is the accident's own: ``completed``, no commit.
    """
    plan_dir = tmp_path / "plans" / "test-plan"
    plan_dir.mkdir(parents=True, exist_ok=True)
    _write_plan_task(
        plan_dir.name, "repair-02", STUCK_VP, 1,
        status="completed", commit_sha=None,
    )

    report = {
        "overall_status": "FAILED",
        "summary": "两个验证点未通过。",
        "failure_class_counts": {
            "infra": 0,
            "deliverable_defect": 1,
            "criterion_defect": 0,
            "out_of_scope": 0,
        },
        "confirmed_defects": [{"vp_id": STUCK_VP, "repair_task_id": "repair-02"}],
        "verification_results": [],
    }

    VerificationPersistenceManager(plan_dir).update_report(report)

    on_disk = json.loads(
        (plan_dir / "verification_report.json").read_text(encoding="utf-8")
    )
    assert on_disk["repair_records"][0]["contradiction"] == (
        CONTRADICTION_COMPLETED_WITHOUT_COMMIT
    )
    assert on_disk["repair_contradiction_count"] == 1, on_disk
    assert on_disk["failure_class_counts"]["repair_contradiction"] == 1, on_disk
    assert "completed with no commit_sha" in on_disk["summary"], on_disk["summary"]


def test_a_clean_report_keeps_its_four_class_keys(tmp_path):
    """No contradiction ⇒ the class-counts table does not change shape.

    A reader's table must not grow a column on every report; the key is
    added only when there is something to say.
    """
    report = {
        "overall_status": "PASSED",
        "summary": "全部通过。",
        "failure_class_counts": {
            "infra": 0,
            "deliverable_defect": 0,
            "criterion_defect": 0,
            "out_of_scope": 0,
        },
        "confirmed_defects": [],
        "verification_results": [],
    }

    VerificationPersistenceManager(tmp_path).update_report(report)

    on_disk = json.loads(
        (tmp_path / "verification_report.json").read_text(encoding="utf-8")
    )
    assert on_disk["failure_class_counts"] == {
        "infra": 0,
        "deliverable_defect": 0,
        "criterion_defect": 0,
        "out_of_scope": 0,
    }, on_disk["failure_class_counts"]
    assert on_disk["repair_contradiction_count"] == 0, on_disk
    assert on_disk["summary"] == "全部通过。", on_disk["summary"]
