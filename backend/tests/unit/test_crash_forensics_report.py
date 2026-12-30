"""Unit tests for the crash-forensics report primitives.

What is under test
------------------
``backend/crash_forensics.py`` is the reporting half of the answer to
"what happened to the executor?".  When the executor exits non-zero or
is killed by a signal, nothing about the death survives: the plan's
flags come back empty, ``logs/executor_*.log`` stops half way through a
sentence, and there is no traceback anywhere.  The next question --
"was it the task that was running?" -- has no answer to be had.

This module is the primitive that builds, writes and reads back the
scene of the crash.  It is deliberately inert: it is not wired to the
executor yet, it collects no environment variables, reads no
credentials and opens no ``/proc`` file.  What it does is turn facts
that are already known -- an exit code, a pid, a list of log lines --
into one JSON document with a fixed set of keys, put that document on
disk under the plan's directory, and read the newest one back.

The contract the tests pin
--------------------------
* The file name carries a UTC timestamp with microsecond resolution, so
  two crashes in the same second do not collide and the newest file is
  the newest by name.
* ``last_events`` is the raw tail of ``execution.log``.  Raw: the lines
  are the text on disk, not a re-serialised and re-normalised version of
  it -- a forensics document that paraphrases its own evidence is not
  evidence.
* An exit code becomes a signal name when the process was killed, and
  the name is ``SIGKILL`` / ``SIGTERM`` / ``SIGINT`` rather than a
  number somebody has to look up.
* The report carries exactly sixteen top-level keys.  A crash report is
  read by a human under pressure; every key that is not on the list is
  a key nobody knows the meaning of.
* Writing is off-switchable, and when it is off nothing at all is
  written -- not even the directory.

Every case below is a pure function over a temporary directory: no
server, no database, no subprocess, and no dependence on the wall clock
(the one timestamp the tests need is passed in).
"""

from __future__ import annotations

import json
from datetime import datetime, timezone
from pathlib import Path

from crash_forensics import (
    FORENSICS_ENV,
    build_crash_report,
    crash_report_path,
    derive_active_task_id,
    describe_exit,
    forensics_enabled,
    latest_crash_report,
    tail_execution_events,
    write_crash_report,
)

#: The sixteen keys a crash report is allowed to carry.  Anything else
#: in the document is a key whose meaning nobody has written down.
REPORT_KEYS = {
    "exit_code",
    "signal",
    "signal_name",
    "killed_by",
    "pid",
    "argv",
    "started_at",
    "crashed_at",
    "uptime_seconds",
    "active_task_id",
    "last_events",
    "traceback",
    "faulthandler",
    "source",
    "plan_id",
    "death_class",
}


def _write_execution_log(plan_dir: Path, lines: list[str]) -> Path:
    """Write ``lines`` to ``plan_dir/execution.log`` the way the logger does."""
    log_path = plan_dir / "execution.log"
    log_path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return log_path


def test_crash_report_path_is_utc_named(tmp_path: Path) -> None:
    """The report's name carries the crash time in UTC, to the microsecond."""
    moment = datetime(2026, 11, 8, 12, 0, 0, tzinfo=timezone.utc)

    path = crash_report_path(tmp_path, now=moment)

    assert path.name == "executor_crash_20261108T120000000000Z.json"
    assert path.parent == tmp_path / "logs"

    # A moment without a timezone is read as UTC -- the convention the
    # log writer uses -- so the name is the same one either way.
    naive = crash_report_path(tmp_path, now=datetime(2026, 11, 8, 12, 0, 0))
    assert naive.name == "executor_crash_20261108T120000000000Z.json"


def test_tail_returns_last_20_raw_lines(tmp_path: Path) -> None:
    """The tail is the last twenty non-empty lines, exactly as they are on disk."""
    lines = [f"line-{index:02d} payload" for index in range(1, 26)]
    # A line with surrounding whitespace and a line with non-ASCII text:
    # both must survive the read untouched, because the tail is evidence.
    lines[9] = "  line-10 with   spacing  "
    lines[19] = "line-20 payload 中文"
    _write_execution_log(tmp_path, lines)

    tail = tail_execution_events(tmp_path)

    assert len(tail) == 20
    assert tail[-1] == lines[24]
    assert tail == lines[5:]
    assert len(tail_execution_events(tmp_path, limit=3)) == 3


def test_tail_missing_log_is_empty(tmp_path: Path) -> None:
    """A plan with no execution log yields no events, not an error."""
    assert tail_execution_events(tmp_path) == []

    # A log that is there but says nothing is the same answer.
    (tmp_path / "execution.log").write_text("", encoding="utf-8")
    assert tail_execution_events(tmp_path) == []
    (tmp_path / "execution.log").write_text("   \n\n", encoding="utf-8")
    assert tail_execution_events(tmp_path) == []

    # A limit that asks for nothing, and a limit that is not a number,
    # are both answered with nothing rather than with an error.
    assert tail_execution_events(tmp_path, limit=0) == []
    assert tail_execution_events(tmp_path, limit="not a number") == []


def test_describe_exit_maps_signal() -> None:
    """A negative return code is a signal, and the signal has a name."""
    assert describe_exit(-9) == {
        "exit_code": None,
        "signal": 9,
        "signal_name": "SIGKILL",
        "killed_by": "signal",
    }

    # A signal number the platform does not know keeps its number and
    # is named "SIG<n>"; it does not raise.
    assert describe_exit(-999)["signal_name"] == "SIG999"


def test_describe_exit_names_signal_15() -> None:
    """SIGTERM is named, not numbered."""
    described = describe_exit(-15)

    assert described["signal"] == 15
    assert described["signal_name"] == "SIGTERM"
    assert described["killed_by"] == "signal"


def test_describe_exit_names_signal_2() -> None:
    """SIGINT is named, not numbered."""
    described = describe_exit(-2)

    assert described["signal"] == 2
    assert described["signal_name"] == "SIGINT"
    assert described["killed_by"] == "signal"


def test_describe_exit_maps_positive_code() -> None:
    """A positive return code is an exit code, and no signal at all."""
    assert describe_exit(7) == {
        "exit_code": 7,
        "signal": None,
        "signal_name": None,
        "killed_by": "exit_code",
    }

    # The clean exit is the other end of the same family: an exit code
    # of zero, and no signal and no way of dying.
    assert describe_exit(0) == {
        "exit_code": 0,
        "signal": None,
        "signal_name": None,
        "killed_by": None,
    }

    # A return code the parent never learned is neither of them.
    assert describe_exit(None) == {
        "exit_code": None,
        "signal": None,
        "signal_name": None,
        "killed_by": None,
    }


#: The moment the 2026-12-27 executor run started.  Taken from the
#: crash report that run wrote, so the shapes below are the ones the
#: incident actually had.
STARTED_AT = "2026-12-27T10:52:49.551340+00:00"


def _event(event: str, task_id: str, ts: str) -> str:
    """One execution-log line, the way the logger writes it."""
    return json.dumps({"ts": ts, "event": event, "task_id": task_id})


def test_the_incident_shape_attributes_no_task() -> None:
    """A previous run's task lines are not this run's task.

    The 2026-12-27 incident, exactly: the tail held the previous
    process's ``task_started`` and ``task_completed`` for
    ``repair-152-2``, both stamped before this process started, and
    nothing after.  The report named that task anyway, and the
    terminal-state audit blamed a task that had finished twenty
    minutes earlier -- so the plan sat in ``hitl_pending`` for three
    days.

    The answer here is ``None``: no task of this process was running,
    because this process never started one.
    """
    events = [
        _event("task_started", "repair-152-2", "2026-12-27T10:33:46.900000"),
        _event("task_completed", "repair-152-2", "2026-12-27T10:33:47.044347"),
        json.dumps({
            "ts": "2026-12-27T10:52:06.961714",
            "level": "INFO",
            "event": "coding_query_progress",
            "message": "[CODING_QUERY_PROGRESS]",
        }),
    ]

    assert derive_active_task_id(events, started_at=STARTED_AT) is None


def test_a_task_this_process_started_is_the_active_task() -> None:
    """A start with no completion is the task that was running."""
    events = [
        _event("task_started", "repair-152-3", "2026-12-27T10:53:01.100000"),
        _event("task_progress", "repair-152-3", "2026-12-27T10:53:09.200000"),
    ]

    assert (
        derive_active_task_id(events, started_at=STARTED_AT) == "repair-152-3"
    )


def test_a_task_this_process_finished_is_not_the_active_task() -> None:
    """A start followed by a completion is a task that is over."""
    events = [
        _event("task_started", "repair-152-3", "2026-12-27T10:53:01.100000"),
        _event("task_completed", "repair-152-3", "2026-12-27T10:54:11.200000"),
    ]

    assert derive_active_task_id(events, started_at=STARTED_AT) is None


def test_a_failed_task_is_not_the_active_task() -> None:
    """A failure ends a task the same way a completion does."""
    events = [
        _event("task_started", "repair-152-3", "2026-12-27T10:53:01.100000"),
        _event("task_failed", "repair-152-3", "2026-12-27T10:54:11.200000"),
    ]

    assert derive_active_task_id(events, started_at=STARTED_AT) is None


def test_only_a_start_names_the_active_task() -> None:
    """A progress line is not a start.

    The old contract read the newest line that *named* a task; this one
    reads the newest line that *started* one.
    """
    events = [
        _event("task_started", "repair-152-3", "2026-12-27T10:53:01.100000"),
        _event("task_progress", "repair-152-4", "2026-12-27T10:53:09.200000"),
    ]

    assert (
        derive_active_task_id(events, started_at=STARTED_AT) == "repair-152-3"
    )


def test_without_a_started_at_no_task_is_attributed() -> None:
    """No moment to measure from means no task.

    Without ``started_at`` the log cannot say which of its lines belong
    to this process, so no line can be attributed to it.  "I cannot
    prove this" is the answer; a guess is not.
    """
    events = [
        _event("task_started", "repair-152-3", "2026-12-27T10:53:01.100000"),
    ]

    assert derive_active_task_id(events) is None
    assert derive_active_task_id(events, started_at=None) is None
    assert derive_active_task_id(events, started_at="not a timestamp") is None


def test_lines_without_a_readable_stamp_are_skipped() -> None:
    """A line nobody can place in time is not evidence about this run."""
    events = [
        json.dumps({"event": "task_started", "task_id": "3-1"}),
        _event("task_started", "3-2", "not a timestamp"),
        _event("task_started", "3-3", "2026-12-27T10:53:01.100000"),
    ]

    assert derive_active_task_id(events, started_at=STARTED_AT) == "3-3"


def test_lines_that_are_not_task_records_are_skipped() -> None:
    """A line that is not JSON, or names no task, is stepped over."""
    events = [
        "not json at all",
        "   ",
        json.dumps([1, 2]),
        json.dumps({"event": "x"}),
        json.dumps({"ts": "2026-12-27T10:53:01.100000", "event": "x"}),
    ]

    assert derive_active_task_id(events, started_at=STARTED_AT) is None


def test_a_task_id_that_is_not_a_string_is_still_a_task() -> None:
    """A task id is a task, whatever type the logger wrote."""
    events = [
        json.dumps({
            "ts": "2026-12-27T10:53:01.100000",
            "event": "task_started",
            "task_id": 7,
        }),
    ]

    assert derive_active_task_id(events, started_at=STARTED_AT) == "7"


def test_nothing_to_read_is_not_an_answer() -> None:
    """No lines, no answer."""
    assert derive_active_task_id([], started_at=STARTED_AT) is None
    assert derive_active_task_id(None, started_at=STARTED_AT) is None
    assert derive_active_task_id([{"task_id": "6-1"}], started_at=STARTED_AT) is None


def test_report_keys_are_whitelisted(tmp_path: Path) -> None:
    """The report carries the sixteen whitelisted keys and nothing else."""
    report = build_crash_report(plan_dir=tmp_path, source="parent", plan_id="p1")

    assert set(report) == REPORT_KEYS

    # The same holds with no fields at all, and a field that is not on
    # the whitelist does not become a key of its own.
    assert set(build_crash_report()) == REPORT_KEYS
    assert set(build_crash_report(credential="secret")) == REPORT_KEYS

    # A field the caller states is the field the report carries; the
    # derivation only fills in what was not stated.
    stated = build_crash_report(
        last_events=[json.dumps({"task_id": "5-1"})],
        active_task_id="5-1",
        source="parent",
        plan_id="p1",
        pid=1234,
        argv=["cli.py"],
    )
    assert stated["last_events"] == [json.dumps({"task_id": "5-1"})]
    assert stated["active_task_id"] == "5-1"
    assert (stated["pid"], stated["argv"], stated["source"], stated["plan_id"]) == (
        1234,
        ["cli.py"],
        "parent",
        "p1",
    )
    # An events field that is not a list of lines is not events.
    assert build_crash_report(last_events=None)["last_events"] == []


def test_the_attribution_reads_further_back_than_the_report_tail(
    tmp_path: Path,
) -> None:
    """The report's own tail is twenty lines; the attribution reads further.

    A real task may have started more than twenty events before the
    crash.  A tail that no longer reaches the ``task_started`` line
    cannot name the task at all, so the attribution reads a wider
    window of the log -- while the report keeps its twenty-line
    contract, because a report is read by a person under pressure.
    """
    lines = [
        _event("task_started", "repair-152-3", "2026-12-27T10:53:01.100000")
    ]
    lines += [
        json.dumps({
            "ts": f"2026-12-27T10:53:{second:02d}.000000",
            "event": "coding_query_progress",
            "message": "still working",
        })
        for second in range(2, 42)
    ]
    (tmp_path / "execution.log").write_text(
        "\n".join(lines) + "\n", encoding="utf-8"
    )

    report = build_crash_report(
        plan_dir=tmp_path,
        started_at=STARTED_AT,
        source="parent",
        plan_id="p1",
    )

    assert report["active_task_id"] == "repair-152-3", (
        "the attribution only read the twenty-line tail, which no longer "
        "reaches the task_started line"
    )
    # The report's own tail keeps its twenty-line contract.
    assert len(report["last_events"]) == 20


def test_write_creates_logs_dir_and_roundtrips(tmp_path: Path, monkeypatch) -> None:
    """Writing makes the directory, lands the file, and reads back equal."""
    # The switch is off-switchable, so the environment is made explicit
    # here: with the variable absent, writing is on.
    monkeypatch.delenv(FORENSICS_ENV, raising=False)
    report = build_crash_report(source="parent", plan_id="p1", exit_code=1)

    path = write_crash_report(tmp_path, report)

    assert path is not None
    assert path.exists()
    assert path.parent == tmp_path / "logs"
    assert latest_crash_report(tmp_path) == report

    # A report that cannot be written is a missing report, not a second
    # failure: the write answers None and raises nothing.
    blocked = tmp_path / "blocked"
    blocked.mkdir()
    (blocked / "logs").write_text("a file where a directory belongs", encoding="utf-8")
    assert write_crash_report(blocked, report) is None

    # The newest report is the one read back; a report that cannot be
    # parsed is skipped rather than hiding the one before it.  A plan of
    # its own, so the report written above does not take part.
    newest_dir = tmp_path / "newest"
    logs = newest_dir / "logs"
    logs.mkdir(parents=True)
    older = logs / "executor_crash_20260101T000000000000Z.json"
    newer = logs / "executor_crash_20260102T000000000000Z.json"
    older.write_text(json.dumps({"n": 1}), encoding="utf-8")
    newer.write_text(json.dumps({"n": 2}), encoding="utf-8")
    assert latest_crash_report(newest_dir) == {"n": 2}
    newer.write_text("{not json", encoding="utf-8")
    assert latest_crash_report(newest_dir) == {"n": 1}
    older.write_text("{not json", encoding="utf-8")
    assert latest_crash_report(newest_dir) is None
    assert latest_crash_report(tmp_path / "no-such-plan") is None


def test_disabled_env_writes_nothing(tmp_path: Path, monkeypatch) -> None:
    """With the switch off, nothing is written -- not even the directory."""
    for value in ("0", "false", "off"):
        monkeypatch.setenv(FORENSICS_ENV, value)
        report = build_crash_report(source="parent", plan_id="p1")

        assert forensics_enabled() is False, value
        assert write_crash_report(tmp_path, report) is None, value
        assert list(tmp_path.rglob("*")) == [], value
