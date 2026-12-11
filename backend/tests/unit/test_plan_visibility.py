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
  ``None`` rather than a third group, so a finished plan cannot be
  drawn back into the working group by a row that outlived its run;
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
    LISTING_TERMINAL_PHASES,
    TERMINAL_EXEC_STATUSES,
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