"""ProgressView — one progress view, two consumers, one set of strings.

Why this file exists
====================

The Feishu card and the scheduler page render the *same* plan from the
*same* raw ``PlanStatus``, and they still disagree: the card formats
its own counts and labels, the page formats its own, and a third
answer waits in the browser's ``renderTaskCountsStrip``.  Both sides
share the *data*; they do not share the *wording* — which is the same
disease ``plan_status.py`` was written to cure for the plan snapshot
itself ("one plan, one status"), one level up.

The cure is not "be careful on both sides".  It is to have the server
format once, and to have every consumer render those strings.
``build_progress_view`` is that formatter, and this file pins it.

What is pinned here
-------------------

* the sentence the task counts render as;
* that the runtime comes from the **plan clock** (continuous across a
  scheduler restart) and never from the **slot clock** (which a restart
  resets to zero, so a plan running for half an hour would look like it
  had just started);
* that "never executed" is a state of its own — ``has_run=False``,
  ``elapsed_sec=None``, ``label="—"`` — and not a zero duration;
* that the builder reads no clock, so two consumers that read the same
  snapshot cannot drift apart;
* that an unknown phase keeps its raw code and gets the fallback label;
* that a payload missing fields degrades instead of raising.
"""

from __future__ import annotations

import json
import time

import plan_status
from plan_status import PlanStatus

#: A pinned "now" — the clock is an argument, so the tests never need a
#: real one.
NOW = 1_700_000_000.0


def _status(**overrides) -> PlanStatus:
    """A status snapshot with only the fields these tests care about."""
    base = {
        "plan_id": "plan-progress-view",
        "phase": "executing",
        "phase_source": "routing",
    }
    base.update(overrides)
    return PlanStatus(**base)


def _view(status=None, progress=None, now=NOW):
    """Build a view.  Defaults to a plain executing plan, no progress."""
    return plan_status.build_progress_view(
        status if status is not None else _status(),
        progress if progress is not None else {},
        now=now,
    )


def test_summary_label_format():
    """The five counts render as one sentence, not as five numbers.

    ``3/8 完成，1 个进行中`` is what the card and the page both show;
    a consumer that re-counts the tasks itself is the bug this view
    exists to prevent.
    """
    view = _view(progress={"tasks": {"total": 8, "completed": 3, "running": 1}})

    assert view.tasks.total == 8
    assert view.tasks.completed == 3
    assert view.tasks.running == 1
    assert view.tasks.failed == 0
    assert view.tasks.pending == 0
    assert view.tasks.summary_label == "3/8 完成，1 个进行中"


def test_runtime_uses_plan_clock():
    """The runtime comes from the plan clock, not from the slot clock.

    The slot clock (``elapsed_sec``) restarts from zero whenever the
    scheduler restarts; the plan clock is counted from
    ``plan_execution.started_at`` and survives it.  A card that shows
    the slot clock tells the operator that a plan which has been running
    for half an hour just started — so the slot clock is present here
    as a decoy and must lose.
    """
    view = _view(progress={"started_at": NOW - 1830, "elapsed_sec": 0})

    assert view.runtime.has_run is True
    assert view.runtime.elapsed_sec == 1830
    assert view.runtime.label == "30 分 30 秒"


def test_never_run_is_dash_and_none():
    """Never executed is its own state, not a duration of zero.

    ``0`` is a legal duration ("just started, less than a second"), so
    it cannot double as the sentinel for "never ran" — hence the
    separate ``has_run`` flag, and hence ``elapsed_sec`` is ``None``
    rather than ``0``.
    """
    view = _view(progress={})

    assert view.runtime.has_run is False
    assert view.runtime.elapsed_sec is None
    assert view.runtime.label == "—"

    # The serialized form must keep both: ``None`` must not become 0
    # and the flag must not become a truthy string.
    serialized = view.to_dict()["runtime"]
    assert serialized["elapsed_sec"] is None
    assert serialized["has_run"] is False


def test_pure_does_not_read_clock(monkeypatch):
    """The builder must not read the clock — the caller injects it.

    If the builder called ``time.time()`` itself, two consumers that
    render the same snapshot a millisecond apart would report two
    different durations, and "same snapshot, same answer" would be a
    coincidence rather than a property.

    ``datetime.datetime`` is an immutable C type, so its ``now`` cannot
    be replaced on the class; what gets replaced is the builder's own
    reference to it, with a class that has no ``now`` at all — so a
    builder that reached for the clock through either door would fail
    here.
    """
    class _NoClock:
        """A datetime that cannot be read as a clock.

        Only ``now`` exists, and it blows up.  A builder that reached
        for the clock through either door fails here; a builder that
        only parses timestamps never notices.
        """

        @classmethod
        def now(cls, tz=None):
            raise RuntimeError("the builder must not read the clock")

    def boom(*args, **kwargs):
        raise RuntimeError("the builder must not read the clock")

    monkeypatch.setattr(time, "time", boom)
    monkeypatch.setattr(plan_status, "datetime", _NoClock)

    view = _view(
        progress={
            "started_at": NOW - 1830,
            "tasks": {"total": 8, "completed": 3, "running": 1},
        }
    )

    assert view.runtime.elapsed_sec == 1830
    assert view.runtime.label == "30 分 30 秒"
    assert view.tasks.summary_label == "3/8 完成，1 个进行中"


def test_iso_start_is_read_without_the_datetime_class(monkeypatch):
    """A naive ISO stamp is read as local time, without ``datetime``.

    The execution route writes ``datetime.now().isoformat()`` — a
    naive stamp in the machine's own zone — so the builder has to read
    one.  It reads it without the class that also carries the clock,
    because a builder whose parsing depends on the clock-carrying
    class is one replaced-class away from reading the clock.
    """
    class _NoClock:
        """A datetime with no clock in it at all."""

        @classmethod
        def now(cls, tz=None):
            raise RuntimeError("the builder must not read the clock")

    monkeypatch.setattr(plan_status, "datetime", _NoClock)

    started = time.strptime("2026-11-14T22:30:00", "%Y-%m-%dT%H:%M:%S")
    now = time.mktime(started) + 1830

    view = _view(progress={"started_at": "2026-11-14T22:30:00"}, now=now)

    assert view.runtime.has_run is True
    assert view.runtime.elapsed_sec == 1830
    assert view.runtime.label == "30 分 30 秒"


def test_unknown_phase_code_preserved():
    """An unknown phase keeps its raw code and gets the fallback label.

    The label comes from the one table (``plan_state.phase_label``); the
    raw code is kept because the programmatic readers still branch on
    it, and a code that is quietly replaced by a label is a phase that
    can no longer be compared.
    """
    view = _view(status=_status(phase="no_such_phase"))

    assert view.phase.code == "no_such_phase"
    assert view.phase.label == "未知阶段"
    assert view.to_dict()["phase"] == {"code": "no_such_phase", "label": "未知阶段"}


def test_missing_progress_does_not_raise():
    """A payload that carries nothing still produces a view.

    A status read must degrade, not fail: the plan is there, the
    progress sub-payload is not, and the reader still gets zero counts
    and empty lists instead of an exception.
    """
    view = _view(progress={})

    assert view.tasks.total == 0
    assert view.tasks.completed == 0
    assert view.tasks.running == 0
    assert view.tasks.failed == 0
    assert view.tasks.pending == 0
    assert list(view.in_progress_tasks) == []
    assert list(view.recent_activity) == []
    assert view.runtime.has_run is False
    assert view.runtime.elapsed_sec is None
    assert view.capacity.occupied is False
    assert view.capacity.label == "未占用"


def test_runtime_accepts_explicit_plan_clock():
    """A payload that carries the plan clock's duration is read as-is.

    The snapshot path knows the plan clock's *origin*; the scheduler
    path knows its *duration*.  Both are the plan clock, and both must
    survive a scheduler restart, so both are accepted.
    """
    view = _view(progress={"running_sec": 1830, "elapsed_sec": 0})

    assert view.runtime.has_run is True
    assert view.runtime.elapsed_sec == 1830
    assert view.runtime.label == "30 分 30 秒"


def test_same_input_same_now_is_byte_equal():
    """Same snapshot + same ``now`` → byte-identical output.

    This is the property the injected clock exists for: two consumers
    reading the same snapshot must produce the same bytes.
    """
    progress = {
        "tasks": {"total": 8, "completed": 3, "running": 1},
        "started_at": NOW - 1830,
        "recent_activity": [{"at": NOW - 60, "text": "完成 A"}],
    }

    first = json.dumps(_view(progress=progress).to_dict(), ensure_ascii=False)
    second = json.dumps(_view(progress=progress).to_dict(), ensure_ascii=False)

    assert first == second


def test_verification_and_capacity_labels():
    """The verification round and the capacity occupancy are formatted."""
    view = _view(status=_status(verification_round=2), progress={"occupied": True})

    assert view.verification.round == 2
    assert view.verification.label == "第 2 轮验证"
    assert view.capacity.occupied is True
    assert view.capacity.label == "占用"


def test_in_progress_tasks_are_formatted():
    """A running task carries a formatted duration, never raw seconds."""
    view = _view(
        progress={
            "in_progress_tasks": [
                {"task_id": "t-1", "title": "写实现", "started_at": NOW - 90},
                {"task_id": "t-2", "title": "补测试", "elapsed_sec": 5},
            ],
        }
    )

    assert [t.task_id for t in view.in_progress_tasks] == ["t-1", "t-2"]
    assert [t.title for t in view.in_progress_tasks] == ["写实现", "补测试"]
    assert view.in_progress_tasks[0].elapsed_label == "1 分 30 秒"
    assert view.in_progress_tasks[1].elapsed_label == "5 秒"
    # The formatted string is the whole contract — no raw seconds leak.
    assert set(view.in_progress_tasks[0].to_dict()) == {
        "task_id",
        "title",
        "elapsed_label",
    }


def test_recent_activity_is_newest_first_and_capped():
    """Recent activity is newest-first and capped at the view's limit."""
    rows = [
        {"at": NOW - 300, "text": "完成 A"},
        {"at": NOW - 100, "text": "完成 B"},
        {"at": NOW - 200, "text": "完成 C"},
    ]
    view = _view(progress={"recent_activity": rows})

    assert [a.text for a in view.recent_activity] == ["完成 B", "完成 C", "完成 A"]

    over_limit = [
        {"at": NOW - (10 * i), "text": f"第 {i} 步"} for i in range(plan_status.RECENT_ACTIVITY_LIMIT + 3)
    ]
    capped = _view(progress={"recent_activity": over_limit})

    assert len(capped.recent_activity) == plan_status.RECENT_ACTIVITY_LIMIT
    # Newest first, so the newest rows are the ones that survive.
    assert capped.recent_activity[0].text == "第 0 步"
