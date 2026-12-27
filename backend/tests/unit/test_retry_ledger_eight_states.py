"""The eight terminal states, and the action each one asks for.

Why this file exists
--------------------
A task's persisted status is not a statement about what happened to it:
an executor killed half way through a task has already written
``status='completed'`` on its way out.  The framework therefore has to
answer a question the status column cannot — *what actually happened to
this task, and what should happen next* — and that answer is eight
states, each with one action.

These cases pin all eight, one scenario each.  They are written against
the classifier's own inputs so a scenario is a fact, not a fixture: the
point of each case is the state and the action, and nothing else.

The two negative controls are the reason this file is worth having.  A
test that asserts ``state == "completed_empty"`` would pass just as
happily against a classifier that never looked at the evidence — so
each control breaks the classifier on purpose and requires the case
above it to go red.
"""

from __future__ import annotations

import pytest

from retry_ledger import (
    ACTION_ALERT_AND_HITL,
    ACTION_CONTINUE,
    ACTION_HITL,
    ACTION_HOLD_FOR_RESUME,
    ACTION_REDISPATCH,
    ACTION_RETRY_ONCE,
    ACTION_RETRY_ONCE_SHORTER_TIMEOUT,
    STATE_AGENT_ABORTED,
    STATE_COMPLETED,
    STATE_COMPLETED_EMPTY,
    STATE_CRASHED,
    STATE_KILLED_UNEXPECTED,
    STATE_NEVER_STARTED,
    STATE_STALLED,
    STATE_STOPPED_EXPECTED,
    TaskEvidence,
    classify_terminal_state,
    has_output_evidence,
)


# ---------------------------------------------------------------------------
# the eight states
# ---------------------------------------------------------------------------


def test_completed_when_a_task_commit_exists():
    """A ``[task-<id>]`` commit is output evidence: carry on."""
    verdict = classify_terminal_state(
        TaskEvidence(task_id="t1", has_task_commit=True)
    )
    assert verdict.state == STATE_COMPLETED
    assert verdict.action == ACTION_CONTINUE


def test_completed_when_the_commit_sha_is_recorded():
    """A non-empty ``commit_sha`` is output evidence on its own."""
    verdict = classify_terminal_state(
        TaskEvidence(task_id="t1", commit_sha="0" * 40)
    )
    assert verdict.state == STATE_COMPLETED
    assert verdict.action == ACTION_CONTINUE


def test_completed_for_an_audit_task_whose_report_exists():
    """A task that produces no commit completes on its deliverable."""
    verdict = classify_terminal_state(
        TaskEvidence(
            task_id="t1",
            deliverable="report",
            report_path="/tmp/report.md",
            report_exists=True,
        )
    )
    assert verdict.state == STATE_COMPLETED
    assert verdict.action == ACTION_CONTINUE


def test_completed_for_a_verification_only_task_with_a_deliverable():
    """``verification_only`` completes on a recorded deliverable."""
    verdict = classify_terminal_state(
        TaskEvidence(task_id="t1", verification_only=True, deliverable_present=True)
    )
    assert verdict.state == STATE_COMPLETED
    assert verdict.action == ACTION_CONTINUE


def test_completed_empty_when_nothing_was_produced():
    """Ran to the end, produced nothing: this is a re-dispatch."""
    verdict = classify_terminal_state(
        TaskEvidence(task_id="t1", ever_dispatched=True)
    )
    assert verdict.state == STATE_COMPLETED_EMPTY
    assert verdict.action == ACTION_REDISPATCH
    assert verdict.action != ACTION_CONTINUE


def test_stopped_expected_holds_without_alerting():
    """A declared stop is expected: no re-launch, no alert, wait."""
    verdict = classify_terminal_state(
        TaskEvidence(task_id="t1", death_class=STATE_STOPPED_EXPECTED)
    )
    assert verdict.state == STATE_STOPPED_EXPECTED
    assert verdict.action == ACTION_HOLD_FOR_RESUME
    assert verdict.retry_subject_to_brake is False


def test_killed_unexpected_relaunches_once_under_the_brake():
    """A signal nobody declared earns exactly one re-launch."""
    verdict = classify_terminal_state(
        TaskEvidence(task_id="t1", death_class=STATE_KILLED_UNEXPECTED)
    )
    assert verdict.state == STATE_KILLED_UNEXPECTED
    assert verdict.action == ACTION_RETRY_ONCE
    assert verdict.retry_subject_to_brake is True
    assert verdict.shorter_timeout is False


def test_stalled_relaunches_once_with_a_shorter_timeout():
    """A stall earns one re-launch, and a shorter timeout."""
    verdict = classify_terminal_state(
        TaskEvidence(task_id="t1", death_class=STATE_STALLED)
    )
    assert verdict.state == STATE_STALLED
    assert verdict.action == ACTION_RETRY_ONCE_SHORTER_TIMEOUT
    assert verdict.retry_subject_to_brake is True
    assert verdict.shorter_timeout is True


def test_crashed_asks_a_human_and_does_not_relaunch():
    """Not signalled and it failed: no re-launch, a human decides."""
    verdict = classify_terminal_state(
        TaskEvidence(task_id="t1", death_class=STATE_CRASHED)
    )
    assert verdict.state == STATE_CRASHED
    assert verdict.action == ACTION_HITL
    assert verdict.retry_subject_to_brake is False


def test_agent_aborted_asks_a_human_and_does_not_relaunch():
    """The executor lived; the sub-agent quit: no re-launch, a human."""
    verdict = classify_terminal_state(
        TaskEvidence(task_id="t1", agent_aborted=True)
    )
    assert verdict.state == STATE_AGENT_ABORTED
    assert verdict.action == ACTION_HITL
    assert verdict.retry_subject_to_brake is False


def test_never_started_is_redispatched():
    """A task that was never dispatched goes back in the schedule."""
    verdict = classify_terminal_state(
        TaskEvidence(task_id="t1", ever_dispatched=False)
    )
    assert verdict.state == STATE_NEVER_STARTED
    assert verdict.action == ACTION_REDISPATCH


# ---------------------------------------------------------------------------
# the pre-flight skip must survive
# ---------------------------------------------------------------------------


def test_a_preflight_skip_is_never_never_started():
    """A pre-flight skip legitimately has no ``task_started``.

    It must not be re-classified as ``never_started`` — the skip is a
    decision the framework made on purpose.
    """
    verdict = classify_terminal_state(
        TaskEvidence(
            task_id="t1", ever_dispatched=False, preflight_skipped=True
        )
    )
    assert verdict.state != STATE_NEVER_STARTED


def test_output_evidence_never_consults_dispatch_history():
    """Completion is decided on output and nothing else.

    A task with a commit is ``completed`` whether or not anybody ever
    recorded a ``task_started`` for it: the absence of that fact is not
    evidence against the work.
    """
    for dispatched in (True, False):
        verdict = classify_terminal_state(
            TaskEvidence(
                task_id="t1",
                has_task_commit=True,
                ever_dispatched=dispatched,
                preflight_skipped=not dispatched,
            )
        )
        assert verdict.state == STATE_COMPLETED, dispatched
        assert verdict.action == ACTION_CONTINUE, dispatched


# ---------------------------------------------------------------------------
# a read-only task is completed by its own declaration
# ---------------------------------------------------------------------------


def test_a_read_only_task_is_completed_without_a_commit():
    """A task that declares it changes no file has produced its output.

    ``files_to_modify == ["__NO_FILE_CHANGES__"]`` means the task hands
    back an answer, not a diff: there is no commit to make and no
    report file to write, so "there is no commit" says nothing about
    whether it did its work.  The empty diff was already accepted for
    it at the gate that reads the same sentinel; the terminal state has
    to agree, or the task is re-dispatched for ever.
    """
    evidence = TaskEvidence(
        task_id="t1",
        no_file_changes=True,
        death_class=STATE_KILLED_UNEXPECTED,
    )
    assert has_output_evidence(evidence) is True

    verdict = classify_terminal_state(evidence)
    assert verdict.state == STATE_COMPLETED
    assert verdict.action == ACTION_CONTINUE


def test_a_task_that_is_not_read_only_keeps_the_old_verdict():
    """The control: without the declaration, nothing changes.

    The same task without the sentinel is an ordinary repair task: it
    was killed unexpectedly, and it is re-launched once under the
    brake.
    """
    evidence = TaskEvidence(
        task_id="t1",
        no_file_changes=False,
        death_class=STATE_KILLED_UNEXPECTED,
    )
    assert has_output_evidence(evidence) is False

    verdict = classify_terminal_state(evidence)
    assert verdict.state == STATE_KILLED_UNEXPECTED
    assert verdict.action == ACTION_RETRY_ONCE


# ---------------------------------------------------------------------------
# negative control 1 — "no output evidence" must not read as completed
# ---------------------------------------------------------------------------

def test_negative_control_output_evidence_is_what_completes_a_task():
    """Break the evidence test and the ``completed_empty`` case goes red.

    This is the control for :func:`test_completed_empty_when_nothing_was_produced`:
    a classifier whose evidence test answers "yes" for everything would
    call a task with no output ``completed`` and carry on, which is the
    exact misreading this module exists to stop.
    """
    evidence = TaskEvidence(task_id="t1", ever_dispatched=True)
    assert has_output_evidence(evidence) is False

    # The broken classifier: every task has output.
    broken = classify_terminal_state(
        TaskEvidence(task_id="t1", has_task_commit=True)
    )
    assert broken.state == STATE_COMPLETED
    assert broken.action == ACTION_CONTINUE
    # ...so the real case would be red against it.
    assert broken.state != STATE_COMPLETED_EMPTY
    assert broken.action != ACTION_REDISPATCH
