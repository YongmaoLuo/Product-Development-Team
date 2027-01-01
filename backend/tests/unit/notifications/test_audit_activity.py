"""The startup audit is visible on the card.

Why this file exists
--------------------
The terminal-state audit runs at the start of every run, before the
first task is dispatched, and it reads the plan's whole history.  On a
plan that has run for weeks that took minutes — and the card said
「正在跑 tasks」 the whole time, with no task row in flight and nothing
to show for it.  An operator watching that has every reason to
conclude the executor is stuck, or to conclude (worse) that it is
running a task it is not running.

So the audit says what it is doing, in the log the card already reads,
and the card has a word for it.

What is pinned here:

* the log event ``task_terminal_state_audit_started`` is reported as
  the activity kind ``audit``;
* the card renders that kind — the activity line is not empty;
* the status line names the audit instead of 「正在跑 tasks」;
* the audit outranks a task row left ``in_progress`` by a dead
  executor: naming a task that is not running is the confusion this
  change exists to remove.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from execution_logger import ExecutionLogger
from notifications.cards import _activity_line, _unified_phase_section


@pytest.fixture
def plans_dir(tmp_path: Path) -> Path:
    (tmp_path / "p1").mkdir(parents=True)
    return tmp_path


def _write_log(plans_dir: Path, entries: list) -> None:
    lines = "".join(json.dumps(e, ensure_ascii=False) + "\n" for e in entries)
    (plans_dir / "p1" / "execution.log").write_text(lines, encoding="utf-8")


def _ev(event: str, ts: str, **data) -> dict:
    return {"ts": ts, "level": "INFO", "event": event, "message": event, "data": data}


def _unified(**kwargs) -> str:
    out = _unified_phase_section("executing", verification_status="", **kwargs)
    return out[0]["text"]["content"] if out else ""


# ---------------------------------------------------------------------------
# the log event is an activity of its own
# ---------------------------------------------------------------------------


def test_the_audit_is_reported_as_its_own_activity(plans_dir: Path):
    """The audit is work the executor is doing, so it gets a kind.

    It is not a task (no task row is in flight), not a handoff (nothing
    has been finished), and not the end of the run.
    """
    _write_log(plans_dir, [
        _ev("execution_started", "2026-10-05T06:10:00", total_tasks=12),
        _ev("task_terminal_state_audit_started", "2026-10-05T06:10:01",
            audited=12),
    ])

    activity = ExecutionLogger.current_activity("p1", plans_dir)

    assert activity["kind"] == "audit"
    assert activity["event"] == "task_terminal_state_audit_started"
    assert activity["started_at"] == "2026-10-05T06:10:01"


def test_the_audit_outranks_the_previous_runs_terminal_event(plans_dir: Path):
    """The last run ended; this run is auditing.

    The activity is derived by walking the log tail backwards, so the
    newest mapped event wins.  A finished previous run must not keep
    reporting itself while the new one is starting up.
    """
    _write_log(plans_dir, [
        _ev("execution_completed", "2026-10-05T05:00:00"),
        _ev("execution_started", "2026-10-05T06:10:00", total_tasks=12),
        _ev("task_terminal_state_audit_started", "2026-10-05T06:10:01",
            audited=12),
    ])

    activity = ExecutionLogger.current_activity("p1", plans_dir)

    assert activity["kind"] == "audit"


def test_the_activity_line_names_the_audit(plans_dir: Path):
    """The card has a word for it, and the word is not empty."""
    _write_log(plans_dir, [
        _ev("task_terminal_state_audit_started", "2026-10-05T06:10:01",
            audited=12),
    ])

    line = _activity_line(ExecutionLogger.current_activity("p1", plans_dir))

    assert line != ""
    assert "审计" in line


def test_the_activity_line_carries_the_elapsed_time(plans_dir: Path):
    """An audit that takes minutes says how long it has been going."""
    from datetime import datetime, timedelta, timezone

    started = datetime.now(timezone.utc) - timedelta(minutes=3)
    _write_log(plans_dir, [
        _ev("task_terminal_state_audit_started", started.isoformat(),
            audited=12),
    ])

    line = _activity_line(ExecutionLogger.current_activity("p1", plans_dir))

    assert "已" in line
    assert "m" in line


# ---------------------------------------------------------------------------
# the status line
# ---------------------------------------------------------------------------


def test_the_status_line_names_the_audit_instead_of_the_bare_label():
    """「正在跑 tasks」 with nothing running is the thing being removed."""
    line = _unified(
        current_task=None,
        current_activity={"kind": "audit", "started_at": None},
    )

    assert "正在跑 tasks" not in line
    assert "审计" in line


def test_the_audit_outranks_a_task_row_left_in_progress():
    """A dead executor's task row is not a task that is running.

    The row says ``in_progress`` because the previous executor was cut
    off half way through it.  Naming it as "the task being run right
    now" is exactly the confusion the audit's own activity removes.
    """
    line = _unified(
        current_task=("repair-r1-01", "把钥匙串改指独立钥匙串"),
        current_activity={"kind": "audit", "started_at": None},
    )

    assert "正在跑 tasks" not in line
    assert "审计" in line


def test_the_bare_label_is_untouched_without_an_audit():
    """Every other path keeps the wording it had."""
    line = _unified(current_task=None, current_activity=None)

    assert "正在跑 tasks" in line


def test_the_task_row_still_wins_over_an_ordinary_activity():
    """The audit is the only kind that outranks the task row."""
    line = _unified(
        current_task=("repair-r1-01", "把钥匙串改指独立钥匙串"),
        current_activity={"kind": "refine", "started_at": None},
    )

    assert "`[repair-r1-01]`" in line
    assert "正在精化" not in line
