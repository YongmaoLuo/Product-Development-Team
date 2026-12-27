"""Unit tests: the scheduler's card rows.

The scheduler page used to be three tables — the plans that are
running, the ones that are waiting, and the ones that are over.  The
cards are **one** ordered list with a group field, so there is one row
shape, one card template and one read behind all of it.

A folded card shows four things: the plan's name, what the plan is
doing, how long it has been running, and whether it occupies capacity.
The four come out of **one** read.  A card whose phase was read a
moment before its runtime would show two moments at once, and nothing
on the page would say so.

What this file holds down:

1. **The row's shape is closed.**  The keys are exactly the eight the
   contract declares — one more key is a decision, not an accident.
2. **The runtime is the plan clock.**  The slot clock restarts from
   zero whenever the scheduler restarts; a card that showed it would
   tell the operator a plan that has been working for half an hour has
   just started.
3. **"Never ran" is a state of its own.**  It is the dash, and it is
   not the number zero — zero is a legal reading of "started less than
   a second ago".
4. **The groups come out in their order.**  Running first, waiting
   second — and a plan that is over is not on the page at all.
"""

from __future__ import annotations

from datetime import datetime, timezone

from plan_scheduler.snapshot import build


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


#: The moment every state in this file is read at — 2026-11-01 10:00:30
#: in the zone the stamps below carry.
NOW = datetime.fromisoformat("2026-11-01T10:00:30+08:00").timestamp()

#: The moment the plan in the runtime test started — half an hour and
#: thirty seconds before :data:`NOW`.
PLAN_STARTED_AT = "2026-11-01T09:30:00+08:00"


def _fact(
    plan_id: str,
    phase: str = "executing",
    task_count: int = 2,
    has_execution: bool = False,
    has_verification: bool = False,
    started_at=None,
    **extra,
) -> dict:
    """One row of the plan facts, shaped like the reader writes it."""
    row = {
        "plan_id": plan_id,
        "phase": phase,
        "task_count": task_count,
        "has_execution": has_execution,
        "has_verification": has_verification,
        "started_at": started_at,
        "workspace": "/ws",
    }
    row.update(extra)
    return row


def _state(plan_facts=None, running=None, **overrides) -> dict:
    """The state of one tick, as the engine hands it to the snapshot."""
    state = {
        "capacity": 4,
        "used": 0,
        "now": NOW,
        "min_runtime_seconds": 600,
        "queue": [],
        "running": running or [],
        "plan_facts": plan_facts if plan_facts is not None else [],
    }
    state.update(overrides)
    return state


def _cards(plan_facts, running=None):
    """The card rows the snapshot produces for these facts."""
    return build(_state(plan_facts=plan_facts, running=running))["plans"]


# ---------------------------------------------------------------------------
# 1. The row's shape is closed
# ---------------------------------------------------------------------------


def test_card_row_keys_exact() -> None:
    """A card row carries exactly the eight keys the contract declares.

    A field that appears without being declared is a field the panel
    cannot render; a field that is declared and never filled is a
    field the consumer has to special-case.  The key set is therefore
    pinned key by key — the whole point of the card is that every card
    is drawn from the same template.
    """
    cards = _cards([_fact("p", has_execution=True, started_at=PLAN_STARTED_AT)])

    assert len(cards) == 1
    assert set(cards[0]) == {
        "plan_id",
        "plan_name",
        "span",
        "phase",
        "label",
        "runtime",
        "capacity",
        "lifecycle",
    }, sorted(cards[0])
    # The two blocks are the shared view's own: the runtime is the
    # plan clock's three fields, the capacity is the two words the
    # detail panel uses for the same fact.
    assert set(cards[0]["runtime"]) == {"elapsed_sec", "label", "has_run"}
    assert set(cards[0]["capacity"]) == {"occupied", "label"}


def test_card_carries_the_phase_and_its_label() -> None:
    """The phase travels as the machine value, with its label beside it.

    The value is the routing layer's own word and it is passed on as it
    is — the card may be branched on.  The label comes from the one
    table, so the card and the detail panel cannot call the same phase
    two different things.

    A phase nobody knows is **not** on the page: the vocabulary may
    grow a word this reader has not heard of, and a word nobody
    classified is classified as terminal — so the plan is not in play
    and gets no card.  The label that word would have read as is the
    fallback of the one label table, and that table is tested on its
    own.
    """
    cards = _cards(
        [
            _fact(
                "known", phase="verification_running", has_verification=True
            ),
            _fact("unknown", phase="a_phase_nobody_knows"),
        ]
    )
    by_id = {card["plan_id"]: card for card in cards}

    assert by_id["known"]["phase"] == "verification_running"
    assert by_id["known"]["label"] == "验证中"
    assert "unknown" not in by_id, sorted(by_id)


def test_card_name_falls_back_to_the_plan_id() -> None:
    """A card names its plan; a card with no name cannot be picked out.

    The facts carry no title today, so the name is the plan's own id.
    A row that does carry one passes it on — the name is read off the
    row and from nowhere else, because a name read from somewhere else
    would be a second read of the same plan.
    """
    cards = _cards(
        [
            _fact("p-one"),
            _fact("p-two", plan_name="服务就绪检查"),
        ]
    )
    by_id = {card["plan_id"]: card for card in cards}

    assert by_id["p-one"]["plan_name"] == "p-one"
    assert by_id["p-two"]["plan_name"] == "服务就绪检查"


# ---------------------------------------------------------------------------
# 2. The runtime is the plan clock
# ---------------------------------------------------------------------------


def test_runtime_uses_plan_clock_not_slot_clock() -> None:
    """The card's runtime is the plan's own clock, never the slot's.

    The slot clock — the time since the scheduler took the plan's slot
    — starts again from zero whenever the scheduler restarts.  A card
    that showed it would tell the operator that a plan which has been
    working for half an hour has just started, and nothing on the page
    would say otherwise.

    So the state here carries **both** clocks: a slot that was taken
    this very moment (zero seconds) and a plan that started half an
    hour ago (1830 seconds).  The card has to show the second one.
    """
    cards = _cards(
        [
            _fact(
                "p",
                phase="verification_running",
                has_verification=True,
                started_at=PLAN_STARTED_AT,
            )
        ],
        running=[
            {
                # The slot was taken at this very moment: the slot
                # clock reads zero.
                "plan_id": "p",
                "acquired_at": NOW,
                "elapsed_sec": 0,
                "started_at": PLAN_STARTED_AT,
                "phase": "verification_running",
            }
        ],
    )

    runtime = cards[0]["runtime"]
    assert runtime["has_run"] is True
    assert runtime["elapsed_sec"] == 1830, runtime
    assert runtime["label"] == "30 分 30 秒", runtime


def test_runtime_is_read_from_the_plan_own_start() -> None:
    """The plan clock is the plan's own start, not the slot's stamp.

    The ledger's row carries the plan's start for the plans it holds —
    the very same stamp the facts carry — so a plan that is working
    reads its age even when the facts row does not repeat it.
    """
    cards = _cards(
        [_fact("p", phase="executing", has_execution=True)],
        running=[
            {
                "plan_id": "p",
                "acquired_at": NOW,
                "elapsed_sec": 0,
                "started_at": PLAN_STARTED_AT,
                "phase": "executing",
            }
        ],
    )

    runtime = cards[0]["runtime"]
    assert runtime["has_run"] is True
    assert runtime["elapsed_sec"] == 1830, runtime


def test_never_run_label_is_dash() -> None:
    """A plan that never ran has no elapsed time, and says so.

    ``has_run`` is answered by the **presence** of the plan clock, not
    by the value of a duration: zero is a legal reading of "started
    less than a second ago", and a sentinel that collides with a real
    reading is a sentinel that makes consumers guess.  So the elapsed
    time of a plan that never ran is ``None`` and its label is the
    dash — not "0 秒".
    """
    cards = _cards([_fact("p", phase="queued")])

    runtime = cards[0]["runtime"]
    assert runtime["has_run"] is False
    assert runtime["elapsed_sec"] is None
    assert runtime["label"] == "—", runtime


def test_runtime_of_a_plan_that_just_started_is_zero() -> None:
    """A plan that started a moment ago reads zero — and has run.

    Zero and "never ran" are two different facts, and the card tells
    them apart: the second one is the dash.
    """
    just_started = datetime.fromtimestamp(NOW, tz=timezone.utc).isoformat()
    cards = _cards([_fact("p", has_execution=True, started_at=just_started)])

    runtime = cards[0]["runtime"]
    assert runtime["has_run"] is True
    assert runtime["elapsed_sec"] == 0, runtime


# ---------------------------------------------------------------------------
# 3. The groups come out in their order
# ---------------------------------------------------------------------------


def test_span_grouping_and_order() -> None:
    """The cards come out grouped: working first, waiting second.

    The three tables the page used to have are groups of **one** list
    now, and the order is the order the operator reads them in.  A
    plan that is over **and done** is not drawn at all — unless it
    finished recently, which is the finished group's business: a
    finished plan keeps its execution row, and a row that outlives the
    run must not put the card back into the working group — nor give
    it a group of its own.
    """
    cards = _cards(
        [
            _fact("over", phase="completed", has_execution=True),
            _fact("waiting", phase="queued"),
            _fact("working", phase="executing", has_execution=True),
        ]
    )

    assert [card["span"] for card in cards] == [
        "running",
        "queued",
    ]
    assert [card["plan_id"] for card in cards] == [
        "working",
        "waiting",
    ]


def test_the_attention_group_comes_last() -> None:
    """The plans that need the operator are drawn after the ones that are working.

    A plan that needs a decision is read after the plans that are
    getting on with the work — but it is drawn at all, because a plan
    nobody can see is a plan nobody can deal with.
    """
    cards = _cards(
        [
            _fact("died", phase="stopped", has_execution=True),
            _fact("working", phase="executing", has_execution=True),
            _fact("waiting", phase="queued"),
        ]
    )

    assert [card["span"] for card in cards] == [
        "running",
        "queued",
        "attention",
    ]
    assert [card["plan_id"] for card in cards] == [
        "working",
        "waiting",
        "died",
    ]


def test_span_of_a_plan_is_read_from_its_phase() -> None:
    """Each group says what it is: working, waiting, or needing a decision.

    A plan that holds a side — an execution row or a verification row —
    is working, and so is a plan whose phase says it is executing.  A
    plan that holds nothing is waiting.  A plan that is over **and
    done** is not a card at all: the page draws the groups the server
    sends, and a finished plan is in none of them.

    A plan that is over but **not done** — a failed one — is drawn in
    the attention group: the operator has to be able to see the plan
    that died.
    """
    cards = _cards(
        [
            _fact("executes", phase="executing"),
            _fact(
                "verifies",
                phase="verification_running",
                has_verification=True,
            ),
            _fact("waits", phase="queued"),
            _fact("is_over", phase="completed"),
            _fact("died", phase="failed"),
        ]
    )
    spans = {card["plan_id"]: card["span"] for card in cards}

    assert spans["executes"] == "running"
    assert spans["verifies"] == "running"
    assert spans["waits"] == "queued"
    assert "is_over" not in spans, sorted(spans)
    assert spans["died"] == "attention", spans


def test_capacity_says_whether_the_plan_holds_a_slot() -> None:
    """The card says whether the plan holds capacity, in the shared words.

    A plan holds capacity when it **holds compute right now** — when it
    is one of the plans the capacity ledger counts, which is the very set
    the number beside the cards is counted from.  The flag and the number
    are read out of one set, so they cannot disagree.

    The two plans below are the two halves of the difference: one is in
    the set and carries no row of its own, the other carries an
    execution row and is not in the set.  The rows outlive the work they
    were written for, and the set is what says whether the work is
    running.

    The two words are the ones the detail panel uses for the same fact, so
    the same plan is not described two ways on the same screen.
    """
    cards = build(
        _state(
            plan_facts=[
                _fact("working", phase="executing"),
                _fact("stopped", phase="stopped", has_execution=True),
            ],
            live_plan_ids=["working"],
        )
    )["plans"]
    by_id = {card["plan_id"]: card for card in cards}

    assert by_id["working"]["capacity"] == {"occupied": True, "label": "占用"}
    assert by_id["stopped"]["capacity"] == {
        "occupied": False,
        "label": "未占用",
    }, by_id["stopped"]


def test_a_plan_that_holds_nothing_says_it_holds_nothing() -> None:
    """A stopped plan holds no slot, even with its rows still there.

    The rows outlive the work they were written for: a stopped plan keeps
    its execution row and a stopped round keeps its verification row.  A
    card that read "this plan has a row" said 「占用」 about a slot the
    plan does not hold — beside the number that says the machine is idle.

    The capacity ledger counts the plans that hold compute right now, and
    a plan that is not among them holds nothing.
    """
    cards = build(
        _state(
            plan_facts=[
                _fact(
                    "p-paused",
                    phase="verification",
                    has_verification=True,
                    verification_running=False,
                ),
                _fact("p-failed", phase="failed", has_execution=True),
            ],
            live_plan_ids=[],
        )
    )["plans"]
    by_id = {card["plan_id"]: card for card in cards}

    assert by_id["p-paused"]["capacity"] == {
        "occupied": False,
        "label": "未占用",
    }, by_id["p-paused"]
    assert by_id["p-failed"]["capacity"] == {
        "occupied": False,
        "label": "未占用",
    }, by_id["p-failed"]


def test_a_state_without_the_live_set_falls_back_to_the_running_line() -> None:
    """A state written before the live plan set existed still answers.

    The capacity number itself falls back to the running line when the
    state carries no live plan set, so the card falls back to it too: the
    flag and the number are the same reading in every state.

    And the fallback is the running line, not the rows: a plan that
    carries an execution row and is not on that line holds nothing.
    """
    cards = build(
        _state(
            plan_facts=[
                _fact("busy", phase="executing", has_execution=True),
                _fact("free", phase="queued"),
                _fact("not-running", phase="stopped", has_execution=True),
            ],
            running=[{"plan_id": "busy"}],
        )
    )["plans"]
    by_id = {card["plan_id"]: card for card in cards}

    assert by_id["busy"]["capacity"] == {"occupied": True, "label": "占用"}
    assert by_id["free"]["capacity"] == {"occupied": False, "label": "未占用"}
    assert by_id["not-running"]["capacity"] == {
        "occupied": False,
        "label": "未占用",
    }, by_id["not-running"]


# ---------------------------------------------------------------------------
# 4. An empty scheduler still answers
# ---------------------------------------------------------------------------


def test_empty_state_returns_empty_plans() -> None:
    """A state that carries no facts produces no cards — and no error.

    The panel polls the read model every few seconds whether or not
    anything is running, so "nothing to show" is an answer the read
    model has to be able to give.
    """
    result = build({})

    assert result["plans"] == []


def test_a_state_without_facts_carries_no_cards() -> None:
    """A state that does not carry the facts at all still builds.

    The facts travel on the state the panel's request reads; a state
    written before they existed is a normal thing to read.
    """
    result = build({"now": NOW, "capacity": 4, "used": 0})

    assert result["plans"] == []
