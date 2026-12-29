"""Unit tests: the scheduler's single read model.

The panel, the LUI and the API all read **one** snapshot — the same
numbers, the same order, the same reasons.  If the panel sorted the
queue on its own, the operator would see one order while the scheduler
ran another, and the only way to tell the two apart would be to watch
plans start in the wrong order.

So the read model is assembled in exactly one place, and this file holds
down the five things that make it trustworthy:

1. **The order is the production one.**  The queue comes out sorted by
   :func:`plan_scheduler.queue.queue_key` — the function the admission
   check itself sorts by — and the positions are numbered from one.
2. **The eviction flag is the threshold.**  ``evictable`` is true
   exactly when the plan has been running for at least ``M`` seconds.
3. **The capacity flag is the count.**  ``over_capacity`` is true
   exactly when more plans hold a slot than the scheduler has slots.
4. **The shape is closed.**  The keys are fixed, the lists are lists and
   never ``null``, and every queue reason is one of the policy's own
   words.
5. **The filter decides the cards, and nothing else.**  The plans the
   scheduler's scope drops out are dropped from ``plans`` only: the
   ``fleet`` reading and the count behind ``capacity.used`` are the
   same before the filter and after it.

The tests assert **the fields the panel reads**, not the whole
document.  A whole-document golden file would break every time the
clock moved, and the clock moves all the time — the contract is the
*shape* and the *semantics*, and the shape is asserted key by key.
"""

from __future__ import annotations

import ast
import re
from datetime import datetime
from pathlib import Path

from plan_scheduler.fleet import ACTIVE_ENTRIES_LABEL, AGENT_LOAD_LABEL
from plan_scheduler.policy import REASONS
from plan_scheduler.queue import queue_key
from plan_scheduler.snapshot import build


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _queue_row(
    plan_id: str,
    seq: int,
    priority: int = 0,
    promote_order=None,
    reason: str = "waiting_for_slot",
) -> dict:
    """A queue row, shaped like the row the queue table stores."""
    return {
        "plan_id": plan_id,
        "seq": seq,
        "priority": priority,
        "promote_order": promote_order,
        "reason": reason,
    }


def _running_row(
    plan_id: str, acquired_at: float, workspace: str = "/ws"
) -> dict:
    """A running row, shaped like the row the slot table stores."""
    return {
        "plan_id": plan_id,
        "acquired_at": acquired_at,
        "workspace": workspace,
    }


def _plan_fact(
    plan_id: str,
    phase: str = "executing",
    task_count: int = 0,
    has_execution: bool = False,
    has_verification: bool = False,
) -> dict:
    """One row of the plan facts, shaped like the reader writes it.

    The four fields are the ones the scope reads: the phase, the task
    count, and the two sides the plan may hold.
    """
    return {
        "plan_id": plan_id,
        "phase": phase,
        "task_count": task_count,
        "has_execution": has_execution,
        "has_verification": has_verification,
        "started_at": None,
        "workspace": "/ws",
    }


def _fleet(plan_count: int = 4) -> dict:
    """The fleet's reading, shaped like the fleet's own projection."""
    return {
        "plan_count": plan_count,
        "ledger_used": 3,
        "capacity": 6,
        "queue": 1,
        "over_capacity": False,
        "high_load": False,
        "agent_load": 5,
        "agent_load_label": "并发任务/验证点数与轮内模型步骤（约等于子 agent 数）",
        "active_entries": plan_count,
        "active_entries_label": "活动条目数（执行与验证条目累加）",
        "stale_plans": [],
        "computed_at": "2026-11-01T10:00:00+08:00",
    }


def _state(**overrides) -> dict:
    """The state of one tick, as the engine hands it to the snapshot."""
    state = {
        "capacity": 4,
        "used": 5,
        "now": 1000.0,
        "min_runtime_seconds": 600,
        "queue": [_queue_row("p1", 1)],
        "running": [_running_row("r1", 400.0)],
    }
    state.update(overrides)
    return state


#: The route module that hands the panel the document the builder writes.
_ROUTE_MODULE = Path(__file__).resolve().parents[3] / "routes" / "scheduler.py"

#: The module that writes the read model down — where the key set lives.
_SNAPSHOT_MODULE = (
    Path(__file__).resolve().parents[3] / "plan_scheduler" / "snapshot.py"
)


def _route_module_docstring() -> str:
    """The route module's own docstring, read from its source.

    Read from the source rather than imported, so the test asks a
    question about the **words** the module says and not about the
    module's behaviour — importing it would drag the whole routing
    layer into a unit test about the read model's shape.
    """
    tree = ast.parse(_ROUTE_MODULE.read_text(encoding="utf-8"))
    return ast.get_docstring(tree) or ""


def _snapshot_module_docstring() -> str:
    """The read model's own module docstring, read from its source.

    Read from the source for the same reason the route module's is read
    from the source: the question is about the **words** the module
    says, not about its behaviour.
    """
    tree = ast.parse(_SNAPSHOT_MODULE.read_text(encoding="utf-8"))
    return ast.get_docstring(tree) or ""


#: The route module keeps a copy of the key list in its own words.  The
#: copy is read as the paragraph it is, because the copy is **frozen**
#: — the published OpenAPI description is pinned by a baseline
#: fingerprint, so the wording cannot move with the model.
_ROUTE_KEY_SECTION = re.compile(
    r"^The \w+ keys\n-+\n(.*?)(?:\n[ \t]*\n|\Z)",
    re.MULTILINE | re.DOTALL,
)


def _route_module_keys() -> set:
    """The keys the route module's own copy of the list names."""
    match = _ROUTE_KEY_SECTION.search(_route_module_docstring())

    assert match is not None, (
        "the scheduler route module no longer names the read model's keys"
    )

    return set(re.findall(r"``([a-z_]+)``", match.group(1)))


# ---------------------------------------------------------------------------
# 1. The order is the production one
# ---------------------------------------------------------------------------


def test_queue_sorted_by_production_key() -> None:
    """The queue comes out in the order the production comparator gives.

    The comparison is against :func:`queue_key` itself — the function
    the admission check sorts by — and not against a copy of it written
    out here: a copy would keep passing after the real comparator
    changed, which is exactly the divergence this snapshot exists to
    prevent.
    """
    rows = [
        _queue_row("third", 3),
        _queue_row("promoted", 9, promote_order=-1),
        _queue_row("first", 1),
        _queue_row("second", 2, priority=1),
    ]

    result = build(_state(queue=rows))

    expected = [row["seq"] for row in sorted(rows, key=queue_key)]
    assert [item["seq"] for item in result["queue"]] == expected
    # The promoted plan runs first, and the untouched queue behind it
    # is a plain FIFO.
    assert expected == [9, 1, 3, 2]


def test_positions_are_numbered_from_one() -> None:
    """The position of a queued plan is its place in the line, counting from one."""
    rows = [_queue_row("c", 3), _queue_row("a", 1), _queue_row("b", 2)]

    result = build(_state(queue=rows))

    assert [item["position"] for item in result["queue"]] == [1, 2, 3]


def test_queue_length_counts_the_queue() -> None:
    """The queue's length is the number of plans waiting for a slot."""
    result = build(_state(queue=[_queue_row("a", 1), _queue_row("b", 2)]))

    assert result["queue_length"] == 2
    assert result["queue_length"] == len(result["queue"])


# ---------------------------------------------------------------------------
# 2. The eviction flag is the threshold
# ---------------------------------------------------------------------------


def test_evictable_matches_threshold() -> None:
    """A plan is evictable exactly when it has run for at least ``M``.

    One second short of the threshold is not evictable; exactly at the
    threshold it is.  The rule is ``>=`` and not ``>``: the protection
    is ``M`` seconds long, and a rule that was off by one either voided
    the protection or stalled the scheduler for good.
    """
    running = [
        _running_row("young", 401.0),
        _running_row("old", 400.0),
    ]

    result = build(_state(now=1000.0, min_runtime_seconds=600, running=running))

    flags = {item["plan_id"]: item["evictable"] for item in result["running"]}
    assert flags == {"young": False, "old": True}


def test_evictable_follows_the_reported_elapsed() -> None:
    """The flag is the threshold applied to the elapsed time the panel is shown.

    The panel reads ``elapsed_sec`` and the flag beside it; the two must
    agree, or the operator is told a plan is evictable while the number
    next to it says otherwise.
    """
    running = [_running_row("r1", 400.0)]

    result = build(_state(now=1000.0, min_runtime_seconds=600, running=running))

    entry = result["running"][0]
    assert entry["elapsed_sec"] == 600
    assert entry["evictable"] == (entry["elapsed_sec"] >= 600)


def test_elapsed_is_measured_from_the_state_clock() -> None:
    """The elapsed time is measured against the moment the state carries.

    The state's ``now`` is the tick's moment, and the runtime is
    measured against it — not against the wall clock, which would make
    the number jump between two reads of the same state.
    """
    running = [_running_row("r1", 400.0)]

    result = build(_state(now=1000.0, running=running))

    assert result["running"][0]["elapsed_sec"] == 600


# ---------------------------------------------------------------------------
# 3. The capacity flag is the count
# ---------------------------------------------------------------------------


def test_over_capacity_matches_used() -> None:
    """More plans than slots is over capacity; exactly as many is not.

    The two are the same statement read twice: ``over_capacity`` is
    true exactly when ``used`` is greater than the total.  A snapshot
    that said otherwise would show the operator a normal-looking
    scheduler while the ledger was already over its limit.
    """
    over = build(_state(capacity=4, used=5))
    exact = build(_state(capacity=4, used=4))
    under = build(_state(capacity=4, used=3))

    assert over["over_capacity"] is True
    assert exact["over_capacity"] is False
    assert under["over_capacity"] is False


def test_capacity_reports_total_and_used() -> None:
    """The capacity block says how many slots there are and how many are taken.

    It says where the number came from as well: a capacity that was
    overridden is not the same thing as a capacity that came from the
    configuration, and the panel has to be able to tell them apart.
    """
    result = build(_state(capacity=4, used=5))

    assert result["capacity"] == {
        "total": 4,
        "used": 5,
        "source": "config",
        "queue": 1,
    }


# ---------------------------------------------------------------------------
# 4. The shape is closed
# ---------------------------------------------------------------------------


def test_empty_lists_not_null() -> None:
    """Nothing queued and nothing running is two empty lists, not two nulls.

    ``null`` would be a second answer to "how many are waiting" — the
    panel would have to decide what an absent list means, and the LUI
    would have to decide it a second time.
    """
    result = build(_state(queue=[], running=[]))

    assert result["queue"] == []
    assert result["running"] == []
    assert result["queue_length"] == 0
    assert isinstance(result["queue"], list)
    assert isinstance(result["running"], list)


def test_key_set_is_closed() -> None:
    """The snapshot carries exactly the keys the contract declares.

    A field that appears without being declared is a field the panel
    cannot render and the LUI cannot rely on; the key set is closed so
    that adding one is a decision rather than an accident.

    The document carries **thirteen** keys now: the six it always carried,
    the ``plans`` — one card row per plan the scheduler's scope keeps —
    the ``counts`` — the population those cards are a view of, counted
    before the view filters anything out — the ``fleet`` — the reading
    the panel draws its numbers from — the
    ``waiting`` — the finishing stage's waits, one row per wait, with
    the question and the time left on it — the ``parked`` — the
    plans stopped for want of provider capacity, which hold no slot and
    are in no line, so the two lists above could never name them — the
    ``stopping`` — the commands the scheduler has accepted and not
    answered yet, so a plan on its way to a stop is visible before it
    is stopped — and the ``framework_fixes`` — the framework-fix lane's
    own plans, which are in no ordinary line either.

    The phase is one of the row's keys — what the plan is doing, in the
    routing layer's own words — and it is a key of **both** rows and of
    neither of the document's thirteen keys.

    Each of the keys that came after the first six was added on
    purpose: a plan parked for quota holds no slot and is in no line, a
    plan on its way to a stop is not stopped yet, a repair of the
    framework itself is in the lane's own column, and the cards and the
    fleet's reading are what the panel draws.  The set is compared
    **exactly** and not as a subset: a subset assertion would let the
    next key in without anybody deciding to add it.
    """
    result = build(_state())

    assert set(result) == {
        "capacity",
        "queue_length",
        "over_capacity",
        "queue",
        "running",
        "plans",
        "counts",
        "fleet",
        "waiting",
        "parked",
        "stopping",
        "framework_fixes",
        "generated_at",
    }
    assert set(result["capacity"]) == {"total", "used", "source", "queue"}
    assert set(result["queue"][0]) == {
        "position",
        "plan_id",
        "seq",
        "priority",
        "promote_order",
        "due",
        "reason",
        "phase",
    }
    assert set(result["running"][0]) == {
        "plan_id",
        "acquired_at",
        "elapsed_sec",
        "running_sec",
        "started_at",
        "evictable",
        "workspace",
        "priority",
        "phase",
    }


def test_route_module_names_the_keys_the_read_model_carries() -> None:
    """The keys the read model carries are named where it is written down.

    The read model's own module is where the key set is written down —
    the route module says so itself ("the list lives in
    :func:`plan_scheduler.snapshot.build`") — so that is the list this
    test reads: a key the builder emits and that module does not name
    is a key the model cannot be read to have promised.

    The route module keeps a copy of the list in its own words, and
    that copy is **frozen**: the published OpenAPI description is
    pinned by a baseline fingerprint, so the wording cannot move with
    the model.  The copy may therefore lag behind the model — it does,
    by the key the model has gained since — but it may not contradict
    it: a key the copy names and the model has stopped carrying is a
    promise the panel would keep and the document would break.
    """
    model = _snapshot_module_docstring()

    missing = [key for key in build(_state()) if f"``{key}``" not in model]

    assert missing == [], (
        "the read model does not name these keys: " + ", ".join(missing)
    )

    stale = [key for key in _route_module_keys() if key not in build(_state())]

    assert stale == [], (
        "the scheduler route module names keys the read model does not "
        "carry: " + ", ".join(sorted(stale))
    )


def test_reason_comes_from_the_closed_vocabulary() -> None:
    """Every reason the panel renders is one of the policy's own words.

    The panel maps a reason to a piece of text and the LUI reports it;
    neither may show a word the scheduler never decided on.  A reason
    the policy does not know falls back to a word it does know, so the
    panel is never handed a label it cannot draw.
    """
    rows = [
        _queue_row("known", 1, reason="workspace_busy"),
        _queue_row("unknown", 2, reason="not_a_real_reason"),
    ]

    result = build(_state(queue=rows))

    reasons = [item["reason"] for item in result["queue"]]
    assert all(reason in REASONS for reason in reasons)
    # The reason the policy decided is the reason the panel is shown.
    assert result["queue"][0]["reason"] == "workspace_busy"


def test_generated_at_is_a_utc_stamp() -> None:
    """The moment the snapshot was made is written the way the database writes it."""
    result = build(_state())

    stamp = result["generated_at"]
    assert stamp.endswith("Z")
    parsed = datetime.fromisoformat(stamp.replace("Z", "+00:00"))
    assert parsed.tzinfo is not None


def test_a_state_with_nothing_in_it_still_builds() -> None:
    """A state that says nothing at all still produces a readable snapshot.

    The panel must not get an error because the scheduler had nothing
    to say: an empty scheduler is a normal thing to look at.

    The document keeps the shape a busy one has: the ``plans`` are an
    empty list — never a missing key — and the ``fleet`` is a
    **complete reading** with the numbers at zero, built out of the
    state's own numbers.  An empty block would leave the caller
    deciding what an absent number means, and a caller that guesses is
    a caller that lies: an idle scheduler would look like a broken one.
    """
    result = build({})

    assert result["queue"] == []
    assert result["running"] == []
    assert result["waiting"] == []
    assert result["queue_length"] == 0
    assert result["over_capacity"] is False
    assert result["plans"] == []
    assert result["fleet"]["plan_count"] == 0, result["fleet"]
    assert result["fleet"]["agent_load"] == 0, result["fleet"]
    assert result["fleet"]["active_entries"] == 0, result["fleet"]
    assert result["fleet"]["ledger_used"] == 0, result["fleet"]
    assert result["fleet"]["stale_plans"] == [], result["fleet"]
    assert result["fleet"]["over_capacity"] is False, result["fleet"]
    assert result["fleet"]["high_load"] is False, result["fleet"]
    assert result["fleet"]["computed_at"], result["fleet"]
    assert result["capacity"]["used"] == 0
    # Nothing is parked either, and that too is an empty list.
    assert result["parked"] == []
    # And nothing is stopping, for the same reason.
    assert result["stopping"] == []
    # And the framework-fix lane has nothing of its own, for the same
    # reason: an empty list, not a missing key.
    assert result["framework_fixes"] == []
    assert result["counts"] == {
        "total": 0,
        "active": 0,
        "terminal": 0,
        "by_phase": {},
    }
    assert set(result) == {
        "capacity",
        "queue_length",
        "over_capacity",
        "queue",
        "running",
        "plans",
        "counts",
        "fleet",
        "waiting",
        "parked",
        "stopping",
        "framework_fixes",
        "generated_at",
    }


# ---------------------------------------------------------------------------
# 5. The filter decides the cards, and nothing else
# ---------------------------------------------------------------------------


def test_filters_residuals_but_keeps_task_bearing_plan() -> None:
    """The leftovers drop out; the plans that did something stay.

    Six rows of the leftover shape — a plan in a creation phase with no
    task, no execution and no verification — and four real plans.  Only
    the four real ones come back as cards.

    The one that carries the weight is the **task-bearing** plan: it is
    still in a creation phase, so the phase alone would drop it, and it
    has generated tasks, so it is a plan the scheduler may be about to
    pick up.  A filter that could not tell it from a leftover would
    hide a real plan, and a hidden real plan is worse than an extra
    card.
    """
    leftovers = [
        _plan_fact(f"leftover-{index}", phase="interview")
        for index in range(6)
    ]
    real = [
        # A creation phase with tasks: visible because the tasks are
        # there, not because of the phase.
        _plan_fact("p-tasks", phase="interview", task_count=3),
        # A creation phase with an execution behind it.
        _plan_fact("p-execution", phase="interview", has_execution=True),
        # A creation phase with a verification behind it.
        _plan_fact("p-verification", phase="interview", has_verification=True),
        # A phase outside the creation set: visible with no facts at all.
        _plan_fact("p-queued", phase="queued"),
    ]

    result = build(_state(plan_facts=leftovers + real, fleet=_fleet(4)))

    assert len(result["plans"]) == 4, result["plans"]
    assert {card["plan_id"] for card in result["plans"]} == {
        "p-tasks",
        "p-execution",
        "p-verification",
        "p-queued",
    }


def test_capacity_used_equals_fleet_plan_count() -> None:
    """``capacity.used`` is the fleet's plan count, not another count.

    The two appear side by side in one document, so a consumer that
    read one and a consumer that read the other would be told two
    different numbers.  The value is **assigned** from the fleet's
    ``plan_count`` — the state's own ``used`` is not consulted once the
    fleet reading is there, which is what makes the two agree by
    construction rather than by coincidence.
    """
    result = build(_state(used=99, fleet=_fleet(4)))

    assert result["fleet"]["plan_count"] == 4
    assert result["capacity"]["used"] == 4, result["capacity"]


def test_fleet_unaffected_by_filter() -> None:
    """The filter decides the cards; it decides nothing else.

    The fleet reading is the same document whether every plan is shown
    or none of them is, and the count behind ``capacity.used`` moves
    with it.  A filter that counted as it went would say "3 used" on a
    page that shows no plan, and the panel would have no way of telling
    that the number had moved.
    """
    fleet = _fleet(4)
    shown = build(
        _state(
            plan_facts=[
                _plan_fact("p-one", phase="executing", has_execution=True),
                _plan_fact("p-two", phase="queued"),
            ],
            fleet=fleet,
        )
    )
    hidden = build(
        _state(
            plan_facts=[
                _plan_fact("leftover-one", phase="interview"),
                _plan_fact("leftover-two", phase="interview"),
            ],
            fleet=fleet,
        )
    )

    assert len(shown["plans"]) == 2, shown["plans"]
    assert hidden["plans"] == []
    # The fleet is passed on value by value — every field of it, not
    # only the count.
    assert hidden["fleet"] == shown["fleet"], (
        hidden["fleet"],
        shown["fleet"],
    )
    assert hidden["fleet"] == fleet
    assert hidden["capacity"]["used"] == shown["capacity"]["used"] == 4


def test_a_partial_fleet_is_completed_from_the_states_own_numbers() -> None:
    """A state that carries half a reading answers with all of it.

    The fleet's reading is passed on value by value — but a reading
    that is **half** there is not a reading.  A state written by an
    older engine, or by a caller that built one field at a time, can
    carry a fleet that names the plan count and nothing else; handing
    that on unchanged would leave the panel reading fields that are
    not there, and a panel that has to decide what an absent number
    means is a panel that guesses.

    So the reading is completed from the numbers the state does carry:
    the count of working plans is the count of working plans, the two
    numbers that ride along with it stand at that same count (the
    lower bound the fleet module documents — a working plan holds at
    least one entry), and the two units are the fleet module's own
    words, never a second copy of them.
    """
    result = build(_state(used=3, fleet={"plan_count": 3}))

    fleet = result["fleet"]
    assert fleet["plan_count"] == 3, fleet
    assert fleet["agent_load"] == 3, fleet
    assert fleet["active_entries"] == 3, fleet
    assert fleet["agent_load_label"] == AGENT_LOAD_LABEL, fleet
    assert fleet["active_entries_label"] == ACTIVE_ENTRIES_LABEL, fleet
    assert fleet["ledger_used"] == 0, fleet
    assert fleet["stale_plans"] == [], fleet
    assert fleet["over_capacity"] is False, fleet
    assert fleet["high_load"] is False, fleet
    assert fleet["computed_at"], fleet
    # The two numbers the document carries beside the reading are the
    # reading's own: one document, one answer to "how many are
    # waiting" and one answer to "how many slots are there".
    assert fleet["capacity"] == result["capacity"]["total"], fleet
    assert fleet["queue"] == result["queue_length"], fleet


def test_a_state_without_facts_carries_no_plans() -> None:
    """A state that carries no facts carries no cards.

    The facts travel on the state the panel's request reads, and a
    state written before they existed is a normal thing to read: the
    panel must get an empty list, not an error.
    """
    result = build(_state(fleet=_fleet(0)))

    assert result["plans"] == []
    assert result["fleet"]["plan_count"] == 0
    assert result["capacity"]["used"] == 0