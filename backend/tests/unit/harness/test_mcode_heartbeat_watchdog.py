"""The activity heartbeat: one notion of liveness, whichever CLI ran.

What this pins
--------------

A dispatch had exactly one liveness signal: a line on the child's
standard output.  That signal belongs to one backend.  The other one
has no hooks, so it never writes the *hook activity log* — and a
watchdog built around that file would have had nothing to watch on a
run that produced no such file at all.  "The activity log does not
exist" must never mean "this run is never judged stuck".

So the heartbeat is defined as an *observable behaviour* rather than as
a particular file: a run is alive while something it produced says so.
What produced it is named — the hook activity log, the stream events,
or ``evidence_missing`` when the run produced nothing at all — and the
name is carried into the execution log so that a reader can tell what
the verdict was based on.

Three properties are pinned here:

1. **The source is evidence, not a backend name.**  A run that produced
   hook activity reports the hook activity log; a run that produced
   stream events reports the stream events; a run that produced neither
   says ``evidence_missing`` — explicitly, never by omission.
2. **A missing source never means "never judged stuck".**  The silence
   is counted from the run's start when no heartbeat ever arrived, so a
   run that produced nothing at all is judged stuck after the threshold
   like any other run.
3. **The watchdog still fires the policy it always fired.**  A run that
   goes silent for longer than the cap is killed and reported as a hard
   timeout, whether its silence was measured against the hook log, the
   stream, or against nothing at all.

Both paths the brief asks for are simulated below: the silent timeout
(a run that stops saying anything) and the advancing heartbeat (a run
that keeps saying something).

The names are looked up on the module rather than imported by name, so
a missing constant is a *failure* of the case that wants it and not a
collection error of the whole file.
"""

from __future__ import annotations

import json
import sys
import threading
import time
from pathlib import Path

import pytest

#: The backend package root — ``<repo>/backend``.
_BACKEND_DIR = Path(__file__).resolve().parents[3]

if str(_BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(_BACKEND_DIR))

import coding_tool  # noqa: E402
from harness import runner as harness_runner  # noqa: E402

pytestmark = pytest.mark.unit


# ---------------------------------------------------------------------------
# The stand-ins
# ---------------------------------------------------------------------------


class _StubTool:
    """The smallest tool the runner's watch needs.

    The runner talks to the tool for exactly three things while it
    watches a child: the line it read (so the sub-agent watchdog can
    see it), the execution log it writes to, and the shutdown it
    performs.  Only the first two matter here.
    """

    def __init__(self) -> None:
        self.logger = None
        self.lines = []

    def _note_output_line(self, line: str, when: float) -> None:
        self.lines.append((line, when))


class _FakeStdout:
    """The child's standard output, as a pipe that is never read."""

    def __init__(self) -> None:
        self.closed = False

    def close(self) -> None:
        self.closed = True

    def __iter__(self):
        return iter(())


class _FakeProcess:
    """A child stand-in for the watcher's kill path.

    ``pid`` is ``None`` on purpose: the group-kill helper refuses a pid
    that is not a real one, so nothing in this test can signal a
    process that happens to exist on the machine.
    """

    def __init__(self) -> None:
        self.pid = None
        self.stdout = _FakeStdout()
        self.killed = False

    def kill(self) -> None:
        self.killed = True

    def wait(self, timeout=None) -> int:
        return 0


class _RecordingLogger:
    """An execution log that keeps what it was told."""

    def __init__(self) -> None:
        self.entries = []

    def info(self, event, message, **kwargs):
        self.entries.append({"event": event, "message": message, **kwargs})

    def warning(self, event, message, **kwargs):
        self.entries.append({"event": event, "message": message, **kwargs})

    def error(self, event, message, **kwargs):
        self.entries.append({"event": event, "message": message, **kwargs})


def _make_runner(total_sec=1, idle_sec=0, activity_log_path=None):
    """A dispatch runner with the watch but no child behind it."""
    return coding_tool._DispatchRunner(
        tool=_StubTool(),
        harness=None,
        idle_sec=idle_sec,
        total_sec=total_sec,
        plan_id=None,
        scene=None,
        activity_log_path=activity_log_path,
    )


#: One line of the mcode stream, in the shape the CLI writes it.
_MCODE_STREAM_LINE = json.dumps(
    {"type": "item.started", "item": {"type": "agent_message", "text": "working"}}
)


# ---------------------------------------------------------------------------
# The vocabulary
# ---------------------------------------------------------------------------


def test_the_heartbeat_names_its_sources_without_naming_a_backend():
    """The vocabulary is a list of sources, not a list of CLIs."""
    assert harness_runner.HEARTBEAT_SOURCE_STREAM_EVENTS == "stream_events"
    assert (
        harness_runner.HEARTBEAT_SOURCE_HOOK_ACTIVITY_LOG == "hook_activity_log"
    )
    assert harness_runner.HEARTBEAT_EVIDENCE_MISSING == "evidence_missing"


def test_the_activity_log_is_named_by_the_environment_key_that_carries_it():
    """The hook activity log is found through the child's own environment."""
    assert harness_runner.ACTIVITY_LOG_ENV_KEY == "PDT_SUBAGENT_LOG_FILE"


# ---------------------------------------------------------------------------
# The tracker
# ---------------------------------------------------------------------------


def test_a_run_that_produced_nothing_is_judged_stuck_not_never_stuck():
    """The verdict does not depend on a source existing.

    This is the failure the brief names: an activity log that does not
    exist must not turn into a run that is never judged stuck.  The
    silence is counted from the run's start, so the run is judged
    exactly as late as it would be if a source existed and had gone
    quiet.
    """
    heartbeat = harness_runner.ActivityHeartbeat(
        threshold_sec=10.0, started_at=100.0
    )

    assert heartbeat.source() == harness_runner.HEARTBEAT_EVIDENCE_MISSING
    assert heartbeat.state(now=100.0) == harness_runner.HEARTBEAT_STATE_ALIVE
    assert heartbeat.state(now=111.0) == harness_runner.HEARTBEAT_STATE_STUCK


def test_the_missing_evidence_is_reported_as_such():
    """The report says the evidence is missing — it does not stay silent."""
    heartbeat = harness_runner.ActivityHeartbeat(
        threshold_sec=10.0, started_at=100.0
    )

    report = heartbeat.report(now=100.0)

    assert report["heartbeat_source"] == harness_runner.HEARTBEAT_EVIDENCE_MISSING
    assert report["heartbeat_state"] == harness_runner.HEARTBEAT_STATE_ALIVE
    assert report["heartbeat_silent_sec"] == 0.0
    assert report["heartbeat_sources_seen"] == []


def test_the_stream_events_are_a_heartbeat_source():
    """A run whose only evidence is its stream reports the stream."""
    heartbeat = harness_runner.ActivityHeartbeat(
        threshold_sec=10.0, started_at=100.0
    )

    heartbeat.observe_stream(at=105.0)

    assert heartbeat.source() == harness_runner.HEARTBEAT_SOURCE_STREAM_EVENTS
    assert heartbeat.last_source == harness_runner.HEARTBEAT_SOURCE_STREAM_EVENTS
    assert heartbeat.state(now=110.0) == harness_runner.HEARTBEAT_STATE_ALIVE


def test_the_hook_activity_log_is_a_heartbeat_source():
    """A run whose evidence is the hook activity log reports that log."""
    heartbeat = harness_runner.ActivityHeartbeat(
        threshold_sec=10.0, started_at=100.0
    )

    heartbeat.observe(
        harness_runner.HEARTBEAT_SOURCE_HOOK_ACTIVITY_LOG, at=105.0
    )

    assert heartbeat.source() == harness_runner.HEARTBEAT_SOURCE_HOOK_ACTIVITY_LOG
    assert heartbeat.state(now=110.0) == harness_runner.HEARTBEAT_STATE_ALIVE


def test_the_hook_activity_log_is_the_reported_source_when_both_spoke():
    """The hook log is the source a run is credited with when it has one.

    The stream events are the *equivalent* source for a run whose agent
    has no hooks.  A run that has both is credited with the hook log,
    because that is the log its own tooling writes.
    """
    heartbeat = harness_runner.ActivityHeartbeat(
        threshold_sec=10.0, started_at=100.0
    )

    heartbeat.observe_stream(at=100.0)
    heartbeat.observe(
        harness_runner.HEARTBEAT_SOURCE_HOOK_ACTIVITY_LOG, at=105.0
    )

    assert heartbeat.source() == harness_runner.HEARTBEAT_SOURCE_HOOK_ACTIVITY_LOG
    assert set(heartbeat.sources) == {
        harness_runner.HEARTBEAT_SOURCE_STREAM_EVENTS,
        harness_runner.HEARTBEAT_SOURCE_HOOK_ACTIVITY_LOG,
    }


def test_a_heartbeat_that_keeps_arriving_keeps_the_run_alive():
    """The advancing path: the run is alive as long as it keeps saying so."""
    heartbeat = harness_runner.ActivityHeartbeat(
        threshold_sec=10.0, started_at=100.0
    )

    for tick in range(10):
        now = 100.0 + tick * 5.0
        heartbeat.observe_stream(at=now)
        assert heartbeat.state(now=now + 9.0) == harness_runner.HEARTBEAT_STATE_ALIVE

    assert heartbeat.state(now=100.0 + 9 * 5.0 + 9.0) == (
        harness_runner.HEARTBEAT_STATE_ALIVE
    )


def test_a_heartbeat_that_stops_arriving_lets_the_run_be_judged_stuck():
    """The silent path: once the heartbeats stop, the silence is counted."""
    heartbeat = harness_runner.ActivityHeartbeat(
        threshold_sec=10.0, started_at=100.0
    )
    heartbeat.observe_stream(at=100.0)

    assert heartbeat.state(now=109.0) == harness_runner.HEARTBEAT_STATE_ALIVE
    assert heartbeat.state(now=111.0) == harness_runner.HEARTBEAT_STATE_STUCK


# ---------------------------------------------------------------------------
# The dispatch's watch
# ---------------------------------------------------------------------------


def test_a_line_of_the_child_stream_is_a_heartbeat():
    """The stream events reach the heartbeat through the reader."""
    runner = _make_runner(total_sec=60)

    runner.note_line(_MCODE_STREAM_LINE)

    assert runner.heartbeat.source() == harness_runner.HEARTBEAT_SOURCE_STREAM_EVENTS
    assert runner.heartbeat.state() == harness_runner.HEARTBEAT_STATE_ALIVE


def test_the_watchdog_judges_a_silent_child_stuck():
    """No heartbeat at all: the silence is counted from the run's start."""
    runner = _make_runner(total_sec=1)

    assert runner._watchdog_silence(started_at=100.0, now=102.0) == 2.0
    assert runner._watchdog_silence(started_at=100.0, now=102.0) > runner.total_sec


def test_the_watchdog_leaves_a_child_alone_while_its_heartbeat_advances():
    """The advancing path, seen by the watchdog: it never judges it stuck."""
    runner = _make_runner(total_sec=1)

    for tick in range(20):
        now = 100.0 + tick * 0.5
        runner.heartbeat.observe_stream(at=now)
        silence = runner._watchdog_silence(started_at=100.0, now=now)
        assert silence <= runner.total_sec, (
            f"the watchdog judged a run that was still beating stuck "
            f"after {silence:.1f}s of silence"
        )

    assert runner.total_triggered is False


def test_the_activity_log_advances_the_heartbeat(tmp_path):
    """The hook activity log is read as a heartbeat, and only when it grows.

    An empty file is not evidence of anything: the log is created when
    the dispatch starts, so a file that exists but has nothing in it
    must not keep a dead run alive.
    """
    log = tmp_path / "activity.log"
    runner = _make_runner(total_sec=60, activity_log_path=str(log))

    runner.poll_activity_log()
    assert runner.heartbeat.source() == harness_runner.HEARTBEAT_EVIDENCE_MISSING

    log.write_text('{"phase":"PRE","tool":"Bash"}\n', encoding="utf-8")
    runner.poll_activity_log()

    assert runner.heartbeat.source() == (
        harness_runner.HEARTBEAT_SOURCE_HOOK_ACTIVITY_LOG
    )
    assert runner.heartbeat.state() == harness_runner.HEARTBEAT_STATE_ALIVE


def test_an_activity_log_that_does_not_exist_is_not_a_heartbeat(tmp_path):
    """A run whose agent has no hooks simply has no such log."""
    missing = tmp_path / "never-written.log"
    runner = _make_runner(total_sec=60, activity_log_path=str(missing))

    runner.poll_activity_log()

    assert runner.heartbeat.source() == harness_runner.HEARTBEAT_EVIDENCE_MISSING


def test_the_watchdog_kills_a_child_that_went_silent(monkeypatch):
    """The silent path, end to end: the existing policy fires.

    The policy is the one that was always there — the child is killed
    and the dispatch is told the run was a hard timeout.  What this
    pins is that the heartbeat's silence is what the policy reads.

    The group-kill is recorded rather than performed: the stand-in has
    no real pid, and the one thing this test must not do is signal a
    process that happens to exist on the machine.
    """
    runner = _make_runner(total_sec=1)
    process = _FakeProcess()
    killed = []
    monkeypatch.setattr(
        coding_tool,
        "kill_process_group",
        lambda proc, **kwargs: killed.append(proc),
    )

    thread = threading.Thread(
        target=runner._total_timer, args=(process,), daemon=True
    )
    thread.start()
    try:
        deadline = time.monotonic() + 20.0
        while time.monotonic() < deadline and not runner.total_triggered:
            time.sleep(0.02)
    finally:
        runner.total_fired.set()

    assert runner.total_triggered is True, (
        "a child that said nothing for longer than the cap was not killed"
    )
    assert killed == [process], "the watcher did not kill the silent child"
    assert process.stdout.closed is True, (
        "the watcher did not close the silent child's output"
    )


# ---------------------------------------------------------------------------
# The execution log
# ---------------------------------------------------------------------------


def test_the_execution_log_annotates_the_heartbeat_source():
    """The run's heartbeat source is written into the execution log."""
    logger = _RecordingLogger()
    report = {
        "heartbeat_source": harness_runner.HEARTBEAT_SOURCE_HOOK_ACTIVITY_LOG,
        "heartbeat_state": harness_runner.HEARTBEAT_STATE_ALIVE,
        "heartbeat_silent_sec": 1.5,
    }

    written = coding_tool.log_heartbeat_source(logger, report)

    assert written is True
    assert len(logger.entries) == 1
    entry = logger.entries[0]
    assert entry["event"] == harness_runner.HEARTBEAT_LOG_EVENT
    assert entry["data"]["heartbeat_source"] == (
        harness_runner.HEARTBEAT_SOURCE_HOOK_ACTIVITY_LOG
    )
    assert entry["data"]["heartbeat_state"] == harness_runner.HEARTBEAT_STATE_ALIVE


def test_a_run_with_no_report_is_logged_as_missing_evidence():
    """No report at all is still an answer: the evidence is missing."""
    logger = _RecordingLogger()

    written = coding_tool.log_heartbeat_source(logger, None)

    assert written is True
    assert logger.entries[0]["data"]["heartbeat_source"] == (
        harness_runner.HEARTBEAT_EVIDENCE_MISSING
    )


def test_a_logger_that_is_not_there_costs_nothing():
    """A run without an execution log has nowhere to write, and loses nothing."""
    assert coding_tool.log_heartbeat_source(None, {"heartbeat_source": "x"}) is False


def test_the_task_scoped_annotation_names_the_task():
    """The task's own row of the execution log carries the source too."""
    logger = _RecordingLogger()
    report = {
        "heartbeat_source": harness_runner.HEARTBEAT_SOURCE_STREAM_EVENTS,
        "heartbeat_state": harness_runner.HEARTBEAT_STATE_STUCK,
    }

    coding_tool.log_heartbeat_source(
        logger, report, task_id="task-7", event="task_heartbeat_source"
    )

    entry = logger.entries[0]
    assert entry["event"] == "task_heartbeat_source"
    assert entry["task_id"] == "task-7"
    assert entry["data"]["heartbeat_source"] == (
        harness_runner.HEARTBEAT_SOURCE_STREAM_EVENTS
    )
