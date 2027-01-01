"""The visibility control point — one answer for the three surfaces.

What is under test
==================

Whether a plan appears in the **sidebar**, in the **scheduler** page, and
in the **detail** page used to be three separate questions, answered in
three separate places:

* the listing asked ``routes/plans.py``'s ``_plan_is_terminal``;
* the scheduler's card read model asked ``snapshot.py``'s ``_card_span``;
* the frontend kept its own table.

Each of them was defensible on its own and they disagreed in ways that
were not: a plan that had been **archived** but still carried a
verification row was hidden by the scheduler and shown by the sidebar;
a plan the fast lane had **failed to import** was given a card; a plan
that the scheduler had **evicted** — stopped, and put back in the queue
to wait for its next turn — was hidden from the sidebar by a rule that
read the run's verdict without reading why the run ended.

This file pins the replacement: ``plan_visibility`` is the only place
that answers those questions, and every answer is a pure function of
the facts it is handed.

The properties
==============

* **archived and import_failed are hidden unconditionally** — before the
  verification row is even looked at. A verification loop does not
  resurrect a plan an operator put away;
* **an evicted plan stays visible** — the run is over, the plan is not:
  it gave way to another plan and is waiting for its next turn. The
  stop reason says which of the two meanings a stopped run has;
* **the exception is narrow** — it needs the phase to be ``queued``, the
  run to have been *stopped* (not failed), and the reason to say
  ``evicted:``;
* **a plan with no span has no span at all** — the scheduler answers
  ``None`` rather than a group of its own, so a finished plan cannot
  be drawn back into the working group by a row that outlived its run;
* **a plan that did not finish successfully is drawn** — the failed,
  stopped, verification-gave-up and post-process-failed phases are
  drawn in the attention group, because the operator is the one who
  has to deal with them;
* **the detail page's contract follows the span** — live while the plan
  is in play, history once it is not, and ``none`` when there is no
  plan at all.

Note on why these are pure functions
====================================

The three surfaces are read at three different moments (a listing, a
scheduler poll, a detail request), and they are read by three different
processes' worth of code. A shared control point only holds if the
answer does not depend on when it is asked — so the facts are passed in
as a value, and the answer is a function of that value alone.
"""

from plan_visibility import (
    ATTENTION_PHASES,
    AUTO_REPAIR_PHASES,
    LISTING_TERMINAL_PHASES,
    SPAN_ATTENTION,
    SPAN_RUNNING,
    TERMINAL_EXEC_STATUSES,
    VERIFICATION_STAGE_PHASES,
    WORKFLOW_TERMINAL_PHASES,
    PlanFacts,
    detail_contract,
    scheduler_span,
    sidebar_visible,
)


def test_archived_with_verification_stays_hidden():
    """An archived plan is hidden even when it carries a verification row.

    The verification row used to be the one thing that could bring an
    archived plan back into the sidebar. It cannot: a plan an operator
    put away is not in play, whatever is still recorded about it.
    """
    facts = PlanFacts(phase='archived', has_verification=True, exec_status='stopped')

    assert sidebar_visible(facts) is False
    assert scheduler_span(facts) is None


def test_import_failed_never_gets_a_span():
    """A plan the fast lane refused is not in play, and gets no card.

    ``import_failed`` means the material never became a runnable plan.
    An execution row can still be attached to it (the run that tried to
    import it), and that row used to be enough to draw a card.
    """
    facts = PlanFacts(phase='import_failed', has_execution=True)

    assert scheduler_span(facts) is None


def test_evicted_queued_plan_stays_visible():
    """A stopped run is not always a dead plan.

    An eviction stops the run and puts the plan **back in the queue** to
    wait for its next turn. The phase says ``queued`` and the execution
    row says ``stopped``; the stop reason is what says which of the two
    meanings is the right one.
    """
    evicted = PlanFacts(phase='queued', exec_status='stopped', stop_reason='evicted:u')

    assert sidebar_visible(evicted) is True

    # The exception is narrow: it needs the ``evicted:`` reason. A run
    # that was stopped for any other reason really is over.
    operator_stopped = PlanFacts(
        phase='queued', exec_status='stopped', stop_reason='operator'
    )

    assert sidebar_visible(operator_stopped) is False


def test_executing_is_running_and_ready_is_queued():
    """A plan that is executing is working; a plan waiting for a start is not.

    A plan in ``ready`` holds no side and runs nothing, so it waits;
    a plan in ``executing`` is doing the work, so it works — even before
    its execution row is written.
    """
    assert scheduler_span(PlanFacts(phase='executing')) == 'running'
    assert scheduler_span(PlanFacts(phase='ready')) == 'queued'


def test_the_attention_phases_get_the_attention_span():
    """A plan that did not finish successfully is drawn in the attention group.

    A plan that failed, that was stopped, that gave up its verification
    round or that could not finish its post-processing is not in play
    any more — it will not run again by itself.  But the operator is the
    one who has to deal with it, and a plan that vanishes the moment it
    dies is a plan nobody can act on.

    So the scheduler page draws it, in a group of its own, and the
    listing (the sidebar) still hides it: the sidebar is the list of
    work to do, and the scheduler page is where the operator looks for
    the work that needs a decision.
    """
    for phase in ('failed', 'stopped', 'verification_loop_stopped', 'postprocess_failed'):
        facts = PlanFacts(phase=phase)

        assert scheduler_span(facts) == 'attention', phase
        # The card the operator opens has to open onto something.
        assert detail_contract(facts) == 'live', phase


def test_the_attention_span_is_the_one_the_control_point_names():
    """The group has one name, and it is the control point's.

    The page draws the group the server names, and the server names
    this one ``attention``: it is the group for the plans that need
    the operator, and the word says what the group is for.
    """
    assert SPAN_ATTENTION == 'attention'
    assert ATTENTION_PHASES == frozenset({
        'failed', 'stopped', 'verification_loop_stopped', 'postprocess_failed',
    })


def test_a_plan_that_is_put_away_is_not_drawn_even_when_it_needs_attention():
    """The archived flag wins over the attention group.

    A plan the operator has already put away is not in play whatever
    else is recorded about it — including the fact that it died.  The
    flag is read first, and the flag wins.
    """
    facts = PlanFacts(phase='stopped', archived_flag=True)

    assert scheduler_span(facts) is None


def test_the_plans_that_are_over_and_done_are_not_drawn():
    """A plan that is over **and** done gets no card at all.

    ``completed``, ``archived`` and ``import_failed`` are the three
    answers of a plan nobody has to do anything about: it either
    finished, or it was put away on purpose, or it never became a
    plan.  None of them is drawn — not in the attention group either.

    The ``completed`` case here is the one with **no completion time**:
    the finished group is drawn from the moment the plan finished, and
    a plan whose completion time nobody knows cannot be shown to have
    finished recently.  A plan that finished recently is drawn in the
    finished group instead — see
    ``backend/tests/contract/plan_visibility_matrix.py``.
    """
    for phase in ('completed', 'archived', 'import_failed'):
        facts = PlanFacts(phase=phase, has_execution=True)

        assert scheduler_span(facts) is None, phase
        assert detail_contract(facts) == 'history', phase


def test_detail_contract_for_each_span():
    """The detail page's contract is the plan's span, read one step further."""
    assert detail_contract(PlanFacts(phase='executing')) == 'live'
    assert detail_contract(PlanFacts(phase='archived')) == 'history'
    assert detail_contract(PlanFacts(phase='')) == 'none'


def test_non_string_execution_facts_normalise_to_empty():
    """A missing verdict is no verdict.

    ``exec_status`` and ``stop_reason`` arrive from a database column
    that may hold anything; a non-string is not a verdict, so it is
    normalised to the empty word rather than compared as ``None``.
    """
    facts = PlanFacts(phase='executing', exec_status=None, stop_reason=None)

    assert facts.exec_status == ''
    assert facts.stop_reason == ''
    assert sidebar_visible(facts) is True
    assert scheduler_span(facts) == 'running'


def test_the_terminal_sets_are_written_out():
    """The vocabularies are literal, so a reader can check them by eye.

    They are written out rather than derived, because deriving the
    terminal set from the valid one would hand every newly added phase a
    class for free — which is the silence this control point exists to
    end.
    """
    assert WORKFLOW_TERMINAL_PHASES == frozenset({
        'completed', 'verification_passed', 'verification_failed',
    })
    assert TERMINAL_EXEC_STATUSES == frozenset({'failed', 'stopped'})
    assert 'archived' in LISTING_TERMINAL_PHASES
    assert 'verification_failed' in LISTING_TERMINAL_PHASES


# ---------------------------------------------------------------------------
# A plan whose verification round is over
# ---------------------------------------------------------------------------


def test_a_paused_verification_round_is_not_working():
    """A plan parked in the verification stage is drawn in the attention group.

    The operator stopped the round, and the stop path parks the plan back
    at ``verification`` — the phase it can be resumed from.  That phase is
    an **active** one, so the phase alone cannot say the plan is over, and
    the card used to be drawn in the working group: a plan nobody is
    working on, holding no slot, drawn as work in progress.

    The round's own state says the round is over, and that is the answer
    the control point asks for.
    """
    facts = PlanFacts(
        phase='verification',
        has_verification=True,
        verification_running=False,
    )

    assert scheduler_span(facts) == SPAN_ATTENTION
    # The card the operator opens has to open onto something.
    assert detail_contract(facts) == 'live'


def test_a_running_verification_round_is_still_working():
    """A round that is running is working, whatever the phase says.

    The phase is only the narrowing: it says which plans the round's own
    state is asked about.  A round that says it is running, and whose
    heartbeat is fresh, is working — and the card is drawn in the working
    group, as it always was.
    """
    facts = PlanFacts(
        phase='verification',
        has_verification=True,
        verification_running=True,
    )

    assert scheduler_span(facts) == SPAN_RUNNING


def test_a_plan_being_repaired_is_still_working():
    """A round that failed into the repair half of the loop is working.

    The loop does not stop when a round fails: it goes back to work by
    itself, generates the repair tasks and hands the plan on to
    ``executing`` to run them.  The round's own status cannot say that —
    ``failed`` is a terminal status — so for the whole length of the
    repair the round read as over, and the card was drawn in the
    attention group, red, while the loop was still working on the plan.

    The phase is what says the loop is carrying on, so the card is drawn
    in the working group.
    """
    facts = PlanFacts(
        phase='verification_repairing',
        has_verification=True,
        verification_running=False,
    )

    assert scheduler_span(facts) == SPAN_RUNNING
    # The card the operator opens has to open onto something.
    assert detail_contract(facts) == 'live'


def test_a_stopped_repair_is_not_working():
    """A repair the operator stopped is work that stopped.

    The stop path parks the plan back at ``verification_repairing`` — the
    phase it came from — and writes the loop's row as stopped.  That
    loop will not carry on by itself, so the plan is drawn in the
    attention group, beside the plans that need the operator.

    This is the contrast the rule above is about: the two plans differ
    in one fact, and the one that is known to be stopped is the one that
    moves.
    """
    facts = PlanFacts(
        phase='verification_repairing',
        has_verification=True,
        verification_running=False,
        verification_stopped=True,
    )

    assert scheduler_span(facts) == SPAN_ATTENTION
    # The card the operator opens has to open onto something.
    assert detail_contract(facts) == 'live'


def test_an_unknown_verification_state_changes_nothing():
    """A round nobody can read about leaves the plan where it was.

    No verification row, a status that is neither in flight nor over, a
    row written before the fact existed: all of them say nothing about
    the round, and a plan nobody can read about is grouped the way it was
    before the fact existed.

    The plan beside it is the contrast: the two differ in one fact, and
    the one that is known to be over is the one that moves.
    """
    for facts in (
        PlanFacts(phase='verification', has_verification=True),
        PlanFacts(
            phase='verification',
            has_verification=True,
            verification_running=None,
        ),
    ):
        assert scheduler_span(facts) == SPAN_RUNNING, facts

    known = PlanFacts(
        phase='verification',
        has_verification=True,
        verification_running=False,
    )
    assert scheduler_span(known) == SPAN_ATTENTION, known


def test_an_over_round_does_not_move_a_plan_out_of_execution():
    """A plan that is executing is working, whatever its old round says.

    The rule is about the **verification stage**: a plan carrying a
    verification row from an earlier round is not in it, and a plan that
    is executing holds its slot.
    """
    facts = PlanFacts(
        phase='executing',
        has_execution=True,
        has_verification=True,
        verification_running=False,
    )

    assert scheduler_span(facts) == SPAN_RUNNING


def test_the_failed_phase_is_still_the_attention_group():
    """The phases that were attention are attention.

    The new rule does not move them: a plan whose phase says it failed
    was already drawn beside the plans that need the operator.
    """
    for phase in ('failed', 'stopped', 'verification_loop_stopped',
                  'postprocess_failed'):
        facts = PlanFacts(phase=phase)

        assert scheduler_span(facts) == SPAN_ATTENTION, phase


def test_the_verification_stage_phases_are_written_out():
    """The narrowing set is literal, so a reader can check it by eye.

    It is the phases of the verification sub-machine — the round running,
    the round over, the round waiting to be repaired — and it is written
    out rather than derived, because a derived set would hand every newly
    added phase a place in the rule for free.
    """
    assert VERIFICATION_STAGE_PHASES == frozenset({
        'verification',
        'verification_running',
        'verify_first_pass',
        'verify_recheck',
        'verification_failed',
        'verification_repairing',
    })


def test_the_auto_repair_phases_are_written_out():
    """The set of phases the loop repairs in is literal, so a reader can
    check it by eye.

    It is the repair half of the verification loop — the phase the loop
    goes back to work in after a round is judged failed — and it is
    written out rather than derived, because a derived set would hand
    every newly added phase a place in the rule for free.

    ``verification_failed`` is deliberately **not** in it: that phase is
    listing-terminal (the sidebar hides it) and it lives for the tick
    the verdict lands in, so there is nothing in it that keeps running.
    """
    assert AUTO_REPAIR_PHASES == frozenset({'verification_repairing'})