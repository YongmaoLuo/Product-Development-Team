"""The lifecycle classification — one truth for "is this plan still in play?".

What is under test
==================

``plan_lifecycle.classify`` answers a question that used to be answered
in several places at once, each with its own list of phase words:

* the scheduler's card read model decided "running" from a phase set
  that held ``executing`` and the verification phases, and let every
  other phase fall through to "waiting" — so a plan whose verification
  failed (repair work still expected) and a plan that completed (work
  over) were drawn in the same group;
* the card renderer and the operator API each kept their own list of
  "finished" phases, and the two lists disagreed about ``failed`` and
  ``verification_failed``;
* the frontend kept a third table and decided for itself which phases
  were worth showing.

This file pins the replacement: one classification, the same answer for
every caller, with a vocabulary that is checked against the state
machine's own (``plan_state.VALID_PHASES``) so a phase cannot be added
to the workflow without saying what it means for the plan's life.

The properties
==============

* every phase the state machine knows is classified **explicitly** — a
  phase that nobody classified is a bug, and
  ``test_phase_vocabulary_exhaustive`` is what makes it one;
* both sets are written out **literally**.  Deriving the active set by
  subtracting the terminal set from the vocabulary would hand every
  newly added phase a class for free, which is exactly the silence
  this module exists to end;
* an unknown phase (or an empty one, or none at all) is classified
  **terminal** and says so in the log — a plan wrongly shown as active
  asks an operator to look at a plan that ended a week ago, while a
  plan wrongly shown as terminal merely disappears from a list;
* the word is matched after stripping and lower-casing, because the
  phase reaches this module from a database column, a query string and
  a card renderer, and those three do not agree on capitalisation;
* the historical spellings map onto the phase that replaced them, so a
  row written before the migration is classified as the phase it stood
  for rather than as an unknown word.

Note on vocabulary drift
========================

The reused implementation (``sync/pdt`` @ ``55a5809``) only covered the
phases that existed when it was written.  The state machine's vocabulary
has grown since: ``import_failed``, ``archived``, ``post_processing``,
``postprocess_failed``, ``user_stopping``, ``waiting_for_quota``,
``verification_plan_review`` and ``blocked_on_framework_fix`` are all in
``VALID_PHASES`` now.  A copy of that implementation would leave those
phases unclassified — and unclassified means *terminal*, silently
dropping a running plan out of every active list.  The exhaustive test
below is what keeps the two sets honest about the vocabulary as it is
**now**, not as it was.
"""

from __future__ import annotations

import ast
import inspect
import json
import logging

import plan_lifecycle
import plan_state


#: The terminal set, spelled out.  Fixed by the specification — a
#: phase that reaches one of these is over.
_EXPECTED_TERMINAL = frozenset({
    "completed",
    "failed",
    "stopped",
    "archived",
    "import_failed",
    "verification_passed",
    "verification_loop_stopped",
    "postprocess_failed",
})

#: The active set, spelled out.  Every remaining phase of the
#: vocabulary: the plan may still move on its own.
_EXPECTED_ACTIVE = frozenset({
    # -- creation --
    "interview",
    "interview_complete",
    "prd_generation",
    "prd_review",
    "prd_refining",
    "prd_approved",
    "arch_generation",
    "arch_review",
    "arch_refining",
    "arch_approved",
    "test_generation",
    "test_review",
    "test_refining",
    "test_approved",
    "preflight_review",
    "tasks_generation",
    "verification_generation",
    # -- waiting for a start --
    "ready",
    "queued",
    # -- running --
    "executing",
    "waiting_for_quota",
    "verification_plan_review",
    "verification",
    "verification_running",
    "verify_first_pass",
    "verify_recheck",
    "verification_failed",
    "verification_repairing",
    "blocked_on_framework_fix",
    "user_stopping",
    "post_processing",
})


def _literal_elements(attribute: str) -> set:
    """Return the names assigned to ``attribute`` as a source-level literal.

    The point of this helper is structural, not behavioural: two sets
    with the same contents can be written down or computed, and only
    the written-down form keeps a newly added phase from inheriting a
    class for free.  So the test looks at the *source* of the module
    and requires the right-hand side to be a literal collection of
    strings.
    """
    tree = ast.parse(inspect.getsource(plan_lifecycle))
    for node in tree.body:
        # An annotated assignment (``X: frozenset[str] = ...``) is an
        # ``AnnAssign``; a bare one is an ``Assign``.
        if isinstance(node, ast.AnnAssign):
            targets = [node.target]
        elif isinstance(node, ast.Assign):
            targets = list(node.targets)
        else:
            continue
        for target in targets:
            if not (isinstance(target, ast.Name) and target.id == attribute):
                continue
            value = node.value
            assert isinstance(value, ast.Call), (
                f"{attribute} must be assigned a literal frozenset(...), not "
                f"{type(value).__name__} — a computed set hands every newly "
                f"added phase a class for free"
            )
            assert isinstance(value.func, ast.Name) and value.func.id == "frozenset", (
                f"{attribute} must be assigned a frozenset(...) literal; got "
                f"{ast.dump(value.func)}"
            )
            assert len(value.args) == 1 and not value.keywords, (
                f"{attribute} must take exactly one positional literal"
            )
            elements = value.args[0]
            assert isinstance(elements, (ast.Set, ast.List, ast.Tuple)), (
                f"{attribute} must be built from a literal collection of names; "
                f"got {type(elements).__name__}"
            )
            return {element.value for element in elements.elts}
    raise AssertionError(f"no module-level assignment of {attribute} was found")


# ---------------------------------------------------------------------------
# The two sets
# ---------------------------------------------------------------------------


def test_phase_vocabulary_exhaustive():
    """Every phase the state machine knows is classified exactly once.

    A phase in neither set would be classified terminal by default, and
    a phase in both would have no answer at all.  Either way the plan
    disappears from the active lists without anybody deciding that, so
    the vocabulary and the two sets have to agree — completely.
    """
    active = plan_lifecycle.ACTIVE_PHASES
    terminal = plan_lifecycle.TERMINAL_PHASES
    vocabulary = set(plan_state.VALID_PHASES)

    assert active.isdisjoint(terminal), (
        "a phase cannot be active and terminal at once; both sets hold "
        f"{sorted(active & terminal)}"
    )

    unmapped = sorted(vocabulary - (active | terminal))
    assert not unmapped, (
        f"these phases have no lifecycle class: {unmapped} — a phase without "
        f"a class is terminal by default, which silently drops it out of "
        f"every active list"
    )

    extra = sorted((active | terminal) - vocabulary)
    assert not extra, (
        f"these phases are classified but the state machine does not know "
        f"them: {extra}"
    )

    # The vocabulary is 39 phases as of this writing; the number is
    # pinned so that a phase added to the workflow cannot slip in
    # without the classification being revisited.
    assert len(vocabulary) == 39, (
        f"the phase vocabulary holds {len(vocabulary)} phases, expected 39: "
        f"{sorted(vocabulary)}"
    )

    # And the two sets are the ones the specification fixes.
    assert terminal == _EXPECTED_TERMINAL, (
        f"the terminal set must be exactly {sorted(_EXPECTED_TERMINAL)}; got "
        f"{sorted(terminal)}"
    )
    assert active == _EXPECTED_ACTIVE, (
        f"the active set must be exactly {sorted(_EXPECTED_ACTIVE)}; got "
        f"{sorted(active)}"
    )


def test_both_sets_are_written_out_not_derived():
    """The sets are literals in the source, not computed from the vocabulary.

    ``frozenset(VALID_PHASES) - TERMINAL_PHASES`` would always cover the
    vocabulary, so the exhaustive test above would pass — while every
    newly added phase would silently inherit the "everything that is not
    terminal is active" rule.  That rule is the silent inheritance this
    module is meant to end, so the *shape* of the source is pinned too.
    """
    assert _literal_elements("TERMINAL_PHASES") == set(_EXPECTED_TERMINAL)
    assert _literal_elements("ACTIVE_PHASES") == set(_EXPECTED_ACTIVE)


def test_archived_and_import_failed_are_terminal():
    """The two phases the reused implementation never covered are terminal.

    ``archived`` means "we put this away, do not run it again"; a failed
    import means the fast lane refused the material and the plan will
    not become runnable on its own.  Neither moves without an operator,
    so both are terminal — and both were absent from the implementation
    this module replaces.
    """
    assert plan_lifecycle.classify("archived") is plan_lifecycle.LifecycleClass.TERMINAL
    assert plan_lifecycle.classify("import_failed") is plan_lifecycle.LifecycleClass.TERMINAL

    assert "archived" in plan_lifecycle.TERMINAL_PHASES
    assert "import_failed" in plan_lifecycle.TERMINAL_PHASES


def test_running_phases_are_active():
    """A phase whose plan may still move on its own is active."""
    for phase in (
        "executing",
        "ready",
        "queued",
        "verification",
        "verification_running",
        "verification_failed",
        "verification_repairing",
        "waiting_for_quota",
        "user_stopping",
        "post_processing",
        "blocked_on_framework_fix",
    ):
        assert plan_lifecycle.classify(phase) is plan_lifecycle.LifecycleClass.ACTIVE, (
            f"{phase!r} is a phase whose plan is still in play"
        )
        assert plan_lifecycle.is_active(phase) is True


def test_unknown_phase_is_terminal():
    """An unrecognised word is terminal — and the unknown is loud.

    The direction is chosen by what a mistake costs: a plan wrongly
    called active asks an operator to look at a plan that ended a week
    ago; a plan wrongly called terminal merely disappears from a list.
    So an unknown word is treated as "over" until somebody says
    otherwise — and the warning is the reminder to say otherwise.
    """
    assert plan_lifecycle.classify("not_a_phase") is plan_lifecycle.LifecycleClass.TERMINAL
    assert plan_lifecycle.classify(None) is plan_lifecycle.LifecycleClass.TERMINAL
    assert plan_lifecycle.classify("") is plan_lifecycle.LifecycleClass.TERMINAL
    assert plan_lifecycle.classify("   ") is plan_lifecycle.LifecycleClass.TERMINAL
    assert plan_lifecycle.is_active("not_a_phase") is False


def test_unknown_phase_logs_one_warning(caplog):
    """The unknown is logged once per call, and a known phase is quiet."""
    with caplog.at_level(logging.WARNING, logger="plan_lifecycle"):
        assert plan_lifecycle.classify("not_a_phase") is plan_lifecycle.LifecycleClass.TERMINAL

    warnings = [
        record
        for record in caplog.records
        if record.name == "plan_lifecycle" and record.levelno == logging.WARNING
    ]
    assert len(warnings) == 1, (
        f"an unknown phase must log exactly one warning, got {len(warnings)}"
    )
    assert "not_a_phase" in warnings[0].getMessage()

    caplog.clear()
    with caplog.at_level(logging.WARNING, logger="plan_lifecycle"):
        assert plan_lifecycle.classify("executing") is plan_lifecycle.LifecycleClass.ACTIVE
    assert not [
        record
        for record in caplog.records
        if record.name == "plan_lifecycle" and record.levelno == logging.WARNING
    ], "a known phase must not log a warning"


# ---------------------------------------------------------------------------
# Normalisation
# ---------------------------------------------------------------------------


def test_phase_is_matched_after_stripping_and_lowercasing():
    """The word is matched after ``strip().lower()``.

    The phase reaches this module from a database column, a query
    string and a card renderer, and those three do not agree on
    capitalisation or on surrounding whitespace.
    """
    assert plan_lifecycle.classify("  EXECUTING  ") is plan_lifecycle.LifecycleClass.ACTIVE
    assert plan_lifecycle.classify("Completed") is plan_lifecycle.LifecycleClass.TERMINAL
    assert plan_lifecycle.classify("\tqueued\n") is plan_lifecycle.LifecycleClass.ACTIVE
    assert plan_lifecycle.classify(" Import_Failed ") is plan_lifecycle.LifecycleClass.TERMINAL


def test_historical_spellings_map_onto_the_phase_that_replaced_them():
    """A pre-migration spelling is the phase it stood for, not an unknown."""
    assert plan_lifecycle.classify("tasks_ready") is plan_lifecycle.LifecycleClass.ACTIVE
    assert plan_lifecycle.classify("tasks_queued") is plan_lifecycle.LifecycleClass.ACTIVE
    assert plan_lifecycle.classify("verification_idle") is plan_lifecycle.LifecycleClass.ACTIVE
    assert plan_lifecycle.classify("terminal_done") is plan_lifecycle.LifecycleClass.TERMINAL
    assert plan_lifecycle.classify("terminal_failed") is plan_lifecycle.LifecycleClass.TERMINAL


def test_historical_spelling_is_not_logged_as_unknown(caplog):
    """A recognised alias is quiet — it is a known word, not an unknown one."""
    with caplog.at_level(logging.WARNING, logger="plan_lifecycle"):
        plan_lifecycle.classify("tasks_ready")
    assert not [
        record
        for record in caplog.records
        if record.name == "plan_lifecycle" and record.levelno == logging.WARNING
    ], "a recognised historical spelling must not be logged as unknown"


# ---------------------------------------------------------------------------
# The enum
# ---------------------------------------------------------------------------


def test_enum_serialises_as_string():
    """The class is a ``str`` enum, so it travels in JSON unchanged.

    The scheduler's read model hands it to the frontend, and a separate
    serialisation step for one enum is a place for the two to disagree.
    """
    lifecycle = plan_lifecycle.LifecycleClass

    assert lifecycle.ACTIVE.value == "active"
    assert lifecycle.TERMINAL.value == "terminal"

    assert isinstance(lifecycle.ACTIVE, str)
    assert lifecycle.ACTIVE == "active"
    assert lifecycle.TERMINAL == "terminal"

    assert json.dumps({"class": lifecycle.ACTIVE}) == '{"class": "active"}'
    assert json.dumps([lifecycle.TERMINAL]) == '["terminal"]'
