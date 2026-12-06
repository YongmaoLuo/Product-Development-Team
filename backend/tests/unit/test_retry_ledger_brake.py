"""The brake on re-launching a killed task.

Why this file exists
--------------------
Re-launching an unexpectedly killed task is right once.  Doing it in a
loop is how a plan burns a day, so the brake has five parts and each one
closes a way round the others:

* the window is measured from the **first** kill of a run, not from the
  re-launch — otherwise "killed, re-launched, ran for 40 minutes, killed
  again" would look like a fresh first kill every time;
* the count is per ``task_id`` — another task's kill spends nothing here;
* the count is **consecutive** — a success in between starts it again;
* the count is **on disk** — every executor is a new process, so a
  counter in memory resets exactly when it matters;
* there is an **absolute cap of three** — the window alone lets a task
  that dies every 31 minutes re-launch forever.

Every case below pins one of those, and the cross-process case pins the
fourth by reading the ledger from a *subprocess*: asserting that the
file exists proves nothing about whether a new process would read it.
"""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

import pytest

from retry_ledger import (
    ACTION_ALERT_AND_HITL,
    ACTION_RETRY_ONCE,
    ACTION_RETRY_ONCE_SHORTER_TIMEOUT,
    BRAKE_ABSOLUTE_CAP,
    BRAKE_FIRST_KILL,
    BRAKE_NOT_APPLICABLE,
    BRAKE_WINDOW,
    RETRY_ABSOLUTE_CAP,
    RETRY_WINDOW_SECONDS,
    STATE_CRASHED,
    STATE_KILLED_UNEXPECTED,
    STATE_STALLED,
    STATE_STOPPED_EXPECTED,
    TaskEvidence,
    apply_retry_brake,
    classify_terminal_state,
    note_hitl_answered,
    note_task_success,
    read_task_entry,
    record_executor_kill,
    retry_ledger_path,
)

_BACKEND = Path(__file__).resolve().parents[2]


def _killed_verdict(task_id="t1", death_class=STATE_KILLED_UNEXPECTED):
    return classify_terminal_state(
        TaskEvidence(task_id=task_id, death_class=death_class)
    )


# ---------------------------------------------------------------------------
# one kill re-launches
# ---------------------------------------------------------------------------


def test_the_first_unexpected_kill_relaunches(tmp_path):
    decision = record_executor_kill(tmp_path, "t1", killed_at=1000.0)
    assert decision.retry is True
    assert decision.brake == BRAKE_FIRST_KILL
    assert decision.consecutive_kills == 1
    assert decision.action == ACTION_RETRY_ONCE
    assert decision.alert is False
    assert decision.hitl_required is False


def test_the_first_stall_relaunches_with_a_shorter_timeout(tmp_path):
    decision = record_executor_kill(
        tmp_path, "t1", state=STATE_STALLED, killed_at=1000.0,
        shorter_timeout=True,
    )
    assert decision.retry is True
    assert decision.action == ACTION_RETRY_ONCE_SHORTER_TIMEOUT
    assert decision.shorter_timeout is True


# ---------------------------------------------------------------------------
# the window, anchored at the first kill
# ---------------------------------------------------------------------------


def test_a_second_kill_inside_the_window_does_not_relaunch(tmp_path):
    first = record_executor_kill(tmp_path, "t1", killed_at=1000.0)
    assert first.retry is True

    second = record_executor_kill(
        tmp_path, "t1", killed_at=1000.0 + RETRY_WINDOW_SECONDS - 1
    )
    assert second.retry is False
    assert second.brake == BRAKE_WINDOW
    assert second.action == ACTION_ALERT_AND_HITL
    assert second.alert is True
    assert second.hitl_required is True


def test_a_second_kill_outside_the_window_relaunches(tmp_path):
    record_executor_kill(tmp_path, "t1", killed_at=1000.0)
    second = record_executor_kill(
        tmp_path, "t1", killed_at=1000.0 + RETRY_WINDOW_SECONDS + 1
    )
    assert second.retry is True
    assert second.brake == BRAKE_FIRST_KILL
    assert second.consecutive_kills == 2


def test_the_window_is_anchored_at_the_first_kill_not_the_relaunch(tmp_path):
    """A re-launch that ran for 40 minutes must not reset the clock.

    Kill at t=0, re-launch, run for 40 minutes, kill again.  Measured
    from the re-launch this would look like a fresh first kill and the
    brake would never trip.  Measured from the first kill it is 2400s
    out, so the window does not trip — and the *cap* is what stops the
    third one.
    """
    record_executor_kill(tmp_path, "t1", killed_at=0.0)
    second = record_executor_kill(tmp_path, "t1", killed_at=2400.0)
    assert second.retry is True, "40 minutes after the first kill is outside the window"

    entry = read_task_entry(tmp_path, "t1")
    assert entry["first_killed_at"] == 0.0, (
        "the run's clock must stay anchored at the first kill; a "
        "re-launch that ran for 40 minutes must not move it"
    )


# ---------------------------------------------------------------------------
# per task id
# ---------------------------------------------------------------------------


def test_another_tasks_kill_does_not_spend_this_tasks_allowance(tmp_path):
    record_executor_kill(tmp_path, "t1", killed_at=1000.0)
    record_executor_kill(tmp_path, "other", killed_at=1010.0)

    entry = read_task_entry(tmp_path, "t1")
    assert entry["consecutive_kills"] == 1

    decision = record_executor_kill(tmp_path, "t1", killed_at=1020.0)
    assert decision.consecutive_kills == 2
    assert decision.brake == BRAKE_WINDOW


# ---------------------------------------------------------------------------
# consecutive, not cumulative
# ---------------------------------------------------------------------------


def test_a_success_in_between_clears_the_count(tmp_path):
    record_executor_kill(tmp_path, "t1", killed_at=1000.0)
    note_task_success(tmp_path, "t1")

    entry = read_task_entry(tmp_path, "t1")
    assert entry["consecutive_kills"] == 0
    assert entry["first_killed_at"] is None

    # The next kill is a fresh first kill: inside the old window or not,
    # the run it belongs to started at this kill.
    decision = record_executor_kill(tmp_path, "t1", killed_at=1010.0)
    assert decision.retry is True
    assert decision.brake == BRAKE_FIRST_KILL
    assert decision.consecutive_kills == 1


def test_two_kills_with_a_success_between_them_are_two_incidents(tmp_path):
    """The cap must not be reachable by accumulating across successes."""
    for start in (0.0, 100.0, 200.0):
        record_executor_kill(tmp_path, "t1", killed_at=start)
        note_task_success(tmp_path, "t1")

    decision = record_executor_kill(tmp_path, "t1", killed_at=300.0)
    assert decision.retry is True
    assert decision.consecutive_kills == 1
    assert decision.brake == BRAKE_FIRST_KILL


# ---------------------------------------------------------------------------
# the absolute cap
# ---------------------------------------------------------------------------


def test_three_consecutive_kills_trip_the_absolute_cap(tmp_path):
    """Even with every gap wider than the window."""
    gap = RETRY_WINDOW_SECONDS + 60
    first = record_executor_kill(tmp_path, "t1", killed_at=0.0)
    second = record_executor_kill(tmp_path, "t1", killed_at=gap)
    third = record_executor_kill(tmp_path, "t1", killed_at=2 * gap)

    assert first.retry is True
    assert second.retry is True, "a 31-minute gap is outside the window"
    assert third.retry is False
    assert third.brake == BRAKE_ABSOLUTE_CAP
    assert third.consecutive_kills == RETRY_ABSOLUTE_CAP
    assert third.alert is True
    assert third.hitl_required is True


# ---------------------------------------------------------------------------
# an answered decision clears the count
# ---------------------------------------------------------------------------


def test_an_answered_decision_clears_the_count(tmp_path):
    record_executor_kill(tmp_path, "t1", killed_at=1000.0)
    record_executor_kill(tmp_path, "t1", killed_at=1100.0)
    assert read_task_entry(tmp_path, "t1")["consecutive_kills"] == 2

    note_hitl_answered(tmp_path, "t1", decision_id="dec-1")

    entry = read_task_entry(tmp_path, "t1")
    assert entry["consecutive_kills"] == 0
    assert entry["first_killed_at"] is None
    assert entry["hitl_decision_id"] == "dec-1"

    decision = record_executor_kill(tmp_path, "t1", killed_at=1200.0)
    assert decision.retry is True
    assert decision.consecutive_kills == 1


# ---------------------------------------------------------------------------
# the count survives a new process
# ---------------------------------------------------------------------------


def test_the_count_survives_a_new_process(tmp_path):
    """A new executor must read the count, not start from zero.

    The assertion is made **in a subprocess**: checking that the file
    exists would pass against a ledger no new process could read.
    """
    record_executor_kill(tmp_path, "t1", killed_at=1000.0)
    record_executor_kill(tmp_path, "t1", killed_at=1100.0)

    script = (
        "import json, sys; sys.path.insert(0, %r);"
        "from retry_ledger import read_task_entry, record_executor_kill;"
        "entry = read_task_entry(%r, 't1');"
        "decision = record_executor_kill(%r, 't1', killed_at=1200.0);"
        "print(json.dumps({'consecutive': entry['consecutive_kills'],"
        " 'first': entry['first_killed_at'],"
        " 'retry': decision.retry, 'brake': decision.brake}))"
    ) % (str(_BACKEND), str(tmp_path), str(tmp_path))

    completed = subprocess.run(
        [sys.executable, "-c", script],
        capture_output=True, text=True, check=False,
    )
    assert completed.returncode == 0, completed.stderr
    payload = json.loads(completed.stdout.strip().splitlines()[-1])

    assert payload["consecutive"] == 2, "the new process must see both kills"
    assert payload["first"] == 1000.0
    assert payload["retry"] is False, "the window brake must trip in the new process"
    assert payload["brake"] == BRAKE_WINDOW


# ---------------------------------------------------------------------------
# only the two re-launching states reach the brake
# ---------------------------------------------------------------------------


def test_a_declared_stop_does_not_reach_the_brake(tmp_path):
    verdict = classify_terminal_state(
        TaskEvidence(task_id="t1", death_class=STATE_STOPPED_EXPECTED)
    )
    decision = apply_retry_brake(tmp_path, verdict)
    assert decision.brake == BRAKE_NOT_APPLICABLE
    assert decision.retry is False
    assert decision.alert is False
    assert read_task_entry(tmp_path, "t1")["consecutive_kills"] == 0


def test_a_crash_does_not_reach_the_brake_and_asks_a_human(tmp_path):
    verdict = classify_terminal_state(
        TaskEvidence(task_id="t1", death_class=STATE_CRASHED)
    )
    decision = apply_retry_brake(tmp_path, verdict)
    assert decision.brake == BRAKE_NOT_APPLICABLE
    assert decision.retry is False
    assert decision.hitl_required is True
    assert read_task_entry(tmp_path, "t1")["consecutive_kills"] == 0


def test_apply_retry_brake_records_the_kill_for_a_killed_task(tmp_path):
    decision = apply_retry_brake(tmp_path, _killed_verdict(), now=1000.0)
    assert decision.retry is True
    assert decision.consecutive_kills == 1
    assert retry_ledger_path(tmp_path).is_file()
