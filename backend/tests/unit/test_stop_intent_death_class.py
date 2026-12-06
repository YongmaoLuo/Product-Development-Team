"""A signal death must be classifiable: was this stop meant, or not?

What this file pins
-------------------
A crash report could always say *how* an executor ended -- ``SIGTERM``,
``killed_by='signal'`` -- and could never say whether anybody meant it.
``source`` is not the answer: it names who wrote the report, not who sent
the signal.  So an operator's stop and a ``kill`` typed at a shell wrote
byte-identical reports.

:mod:`stop_intent` is the ledger that closes that gap, and these cases
pin the four things that make it trustworthy:

* **a batch is consumed per pid, never whole.**  One stop takes down
  dozens of processes.  If the first crash consumed the whole batch, the
  other dozens would read as unexpected kills for a stop the framework
  performed itself.  ``test_batch_is_consumed_per_pid_not_whole`` is
  that case, and it is the one that matters most.
* **an undeclared signal death is unexpected.**  Including a pid that is
  not in the batch at all, a plan with no ledger, and a ledger that is
  not JSON.
* **the declaring batch's reason decides stall vs. stop.**
* **a death that was not a signal is a crash**, not a stop.

Every case is a pure function over a temporary directory: no server, no
subprocess, no signal is ever sent.
"""

from __future__ import annotations

import json
import time
from pathlib import Path

import pytest

import stop_intent
from stop_intent import (
    DEATH_CRASHED,
    DEATH_KILLED_UNEXPECTED,
    DEATH_STALLED,
    DEATH_STOPPED_EXPECTED,
    classify_executor_death,
    consume_stop_batch,
    declare_stop_batch,
    stop_intent_path,
)


def _signal_death(plan_dir: Path, pid: int) -> str:
    """Classify ``pid`` as a process that died of ``SIGTERM``."""
    return classify_executor_death(
        plan_dir, pid,
        signal=15, exit_code=None, has_traceback=False, killed_by="signal",
    )


# ---------------------------------------------------------------------------
# 1. the batch is consumed per pid, never whole
# ---------------------------------------------------------------------------


def test_batch_is_consumed_per_pid_not_whole(tmp_path: Path) -> None:
    """A sibling that dies after the first crash is still an expected stop.

    One stop signals 101, 102 and 103 together.  101 crashes first and
    consumes its own declaration.  102 and 103 die afterwards, and they
    must still find their own declarations: a batch that is deleted --
    or marked consumed -- by the first consumer would turn a stop the
    framework performed into two "killed behind our back" reports.
    """
    batch_id = declare_stop_batch(
        tmp_path, [101, 102, 103],
        reason="operator_stop",
        requested_by="api:/api/execution/{id}/stop",
    )

    assert _signal_death(tmp_path, 101) == DEATH_STOPPED_EXPECTED

    # The siblings are still expected stops -- this is the whole point of
    # batching, and it is asserted before the shape of the file so that a
    # regression shows as the misjudgement it causes rather than as a
    # bookkeeping difference.
    assert _signal_death(tmp_path, 102) == DEATH_STOPPED_EXPECTED
    assert _signal_death(tmp_path, 103) == DEATH_STOPPED_EXPECTED

    # The batch is still on disk, and each pid consumed exactly once.
    document = json.loads(stop_intent_path(tmp_path).read_text(encoding="utf-8"))
    assert len(document["batches"]) == 1, "the batch was deleted by a consumer"
    assert document["batches"][0]["pids"] == {
        "101": True, "102": True, "103": True,
    }

    document = json.loads(stop_intent_path(tmp_path).read_text(encoding="utf-8"))
    assert document["batches"][0]["pids"] == {
        "101": True, "102": True, "103": True,
    }

    # Consuming twice is not a second hit: one death, one declaration.
    assert consume_stop_batch(tmp_path, batch_id, 101) is False
    assert consume_stop_batch(tmp_path, "no-such-batch", 101) is False


# ---------------------------------------------------------------------------
# 2. a pid the batch does not name
# ---------------------------------------------------------------------------


def test_a_pid_outside_the_batch_is_an_unexpected_kill(tmp_path: Path) -> None:
    """A signal death nobody declared is a kill from outside the framework."""
    declare_stop_batch(
        tmp_path, [101], reason="operator_stop", requested_by="api",
    )

    assert _signal_death(tmp_path, 555) == DEATH_KILLED_UNEXPECTED

    # The declaration that did exist is untouched by the stranger.
    document = json.loads(stop_intent_path(tmp_path).read_text(encoding="utf-8"))
    assert document["batches"][0]["pids"] == {"101": False}


# ---------------------------------------------------------------------------
# 3. a stall is its own class
# ---------------------------------------------------------------------------


def test_a_stalled_batch_classifies_as_stalled(tmp_path: Path) -> None:
    """The watchdog's own reason makes the death a stall, not a stop."""
    declare_stop_batch(
        tmp_path, [202], reason="stalled", requested_by="watchdog",
    )

    assert _signal_death(tmp_path, 202) == DEATH_STALLED

    # The same pid under an operator's stop is an expected stop instead:
    # the reason is the only thing that separates the two classes.
    other = tmp_path / "other"
    other.mkdir()
    declare_stop_batch(
        other, [202], reason="operator_stop", requested_by="api",
    )
    assert _signal_death(other, 202) == DEATH_STOPPED_EXPECTED


# ---------------------------------------------------------------------------
# 4. not a signal
# ---------------------------------------------------------------------------


def test_a_non_signal_death_is_a_crash(tmp_path: Path) -> None:
    """A non-zero exit and a traceback are crashes, whatever the ledger says."""
    declare_stop_batch(
        tmp_path, [303], reason="operator_stop", requested_by="api",
    )

    assert classify_executor_death(
        tmp_path, 303,
        signal=None, exit_code=1, has_traceback=False, killed_by="exit_code",
    ) == DEATH_CRASHED

    assert classify_executor_death(
        tmp_path, 303,
        signal=None, exit_code=None, has_traceback=True, killed_by="exception",
    ) == DEATH_CRASHED

    # The declaration was not consumed: nobody signalled this process, so
    # nothing used it up.
    document = json.loads(stop_intent_path(tmp_path).read_text(encoding="utf-8"))
    assert document["batches"][0]["pids"] == {"303": False}


# ---------------------------------------------------------------------------
# 5. no ledger, or a broken one
# ---------------------------------------------------------------------------


def test_a_missing_or_broken_ledger_is_an_unexpected_kill(tmp_path: Path) -> None:
    """No ledger, or one that is not JSON, answers "unexpected" and never raises."""
    # No ledger at all.
    assert _signal_death(tmp_path, 404) == DEATH_KILLED_UNEXPECTED

    # A ledger that is not JSON.
    stop_intent_path(tmp_path).write_text("{not json", encoding="utf-8")
    assert _signal_death(tmp_path, 404) == DEATH_KILLED_UNEXPECTED

    # JSON that is not the expected shape.
    stop_intent_path(tmp_path).write_text(json.dumps([1, 2, 3]), encoding="utf-8")
    assert _signal_death(tmp_path, 404) == DEATH_KILLED_UNEXPECTED

    # A batch whose pids are not pids declares nothing.
    stop_intent_path(tmp_path).write_text(
        json.dumps({
            "version": 1,
            "batches": [{
                "batch_id": "b1", "reason": "operator_stop",
                "requested_by": "api", "declared_at": time.time(),
                "pids": {"not-a-pid": False, "-1": False},
            }],
        }),
        encoding="utf-8",
    )
    assert _signal_death(tmp_path, 404) == DEATH_KILLED_UNEXPECTED


# ---------------------------------------------------------------------------
# 6. declaring must never break the sender
# ---------------------------------------------------------------------------


def test_declaring_into_an_unwritable_directory_does_not_raise(
    tmp_path: Path,
) -> None:
    """A ledger that cannot be written is a warning, not a failed kill.

    The caller is on its way to signalling processes; a declaration that
    raised would stand between the operator and the stop they asked for.
    """
    blocked = tmp_path / "blocked"
    blocked.mkdir()
    # A file where the ledger's parent directory belongs.
    (blocked / "stop_intent.json").write_text("{}", encoding="utf-8")
    target = blocked / "stop_intent.json" / "nested"

    batch_id = declare_stop_batch(
        target, [505], reason="operator_stop", requested_by="api",
    )

    assert isinstance(batch_id, str) and batch_id
    # Nothing was written, so the death reads as unexpected — the safe side.
    assert _signal_death(target, 505) == DEATH_KILLED_UNEXPECTED


# ---------------------------------------------------------------------------
# 7. two batches of one plan
# ---------------------------------------------------------------------------


def test_two_batches_of_one_plan_are_both_kept_and_judged_apart(
    tmp_path: Path,
) -> None:
    """A second stop does not overwrite the first, and each pid gets its own."""
    first = declare_stop_batch(
        tmp_path, [601], reason="operator_stop", requested_by="api",
    )
    second = declare_stop_batch(
        tmp_path, [602], reason="stalled", requested_by="watchdog",
    )

    assert first != second

    document = json.loads(stop_intent_path(tmp_path).read_text(encoding="utf-8"))
    assert [batch["batch_id"] for batch in document["batches"]] == [first, second]

    # Each pid is judged by its own batch's reason.
    assert _signal_death(tmp_path, 601) == DEATH_STOPPED_EXPECTED
    assert _signal_death(tmp_path, 602) == DEATH_STALLED

    # A pid declared by neither batch is still unexpected.
    assert _signal_death(tmp_path, 603) == DEATH_KILLED_UNEXPECTED


# ---------------------------------------------------------------------------
# pruning
# ---------------------------------------------------------------------------


def test_pruning_keeps_a_batch_that_still_has_an_unconsumed_pid(
    tmp_path: Path,
) -> None:
    """Age alone never deletes evidence that has not been read yet."""
    stale = time.time() - stop_intent.BATCH_RETENTION_SECONDS - 60
    stop_intent_path(tmp_path).write_text(
        json.dumps({
            "version": 1,
            "batches": [
                {
                    "batch_id": "old-unconsumed", "reason": "operator_stop",
                    "requested_by": "api", "declared_at": stale,
                    "pids": {"701": False},
                },
                {
                    "batch_id": "old-consumed", "reason": "operator_stop",
                    "requested_by": "api", "declared_at": stale,
                    "pids": {"702": True},
                },
            ],
        }),
        encoding="utf-8",
    )

    # A new declaration triggers the prune.
    declare_stop_batch(tmp_path, [703], reason="operator_stop", requested_by="api")

    document = json.loads(stop_intent_path(tmp_path).read_text(encoding="utf-8"))
    kept = {batch["batch_id"] for batch in document["batches"]}
    assert "old-unconsumed" in kept, "an unconsumed batch was pruned"
    assert "old-consumed" not in kept, "a fully-consumed stale batch survived"
    assert _signal_death(tmp_path, 701) == DEATH_STOPPED_EXPECTED


# ---------------------------------------------------------------------------
# the report carries the class
# ---------------------------------------------------------------------------


def test_the_crash_report_carries_the_death_class(tmp_path: Path) -> None:
    """``death_class`` is derived from the ledger and written into the report."""
    from crash_forensics import build_crash_report, latest_crash_report, write_crash_report

    declare_stop_batch(
        tmp_path, [808], reason="operator_stop", requested_by="api",
    )

    report = build_crash_report(
        plan_dir=tmp_path, plan_id="p1", pid=808, source="parent",
        killed_by="signal", signal=15, signal_name="SIGTERM",
    )
    assert report["death_class"] == DEATH_STOPPED_EXPECTED

    path = write_crash_report(tmp_path, report)
    assert path is not None
    assert latest_crash_report(tmp_path)["death_class"] == DEATH_STOPPED_EXPECTED

    # A report with no plan directory says nothing rather than guessing.
    assert build_crash_report(pid=808, killed_by="signal")["death_class"] is None
