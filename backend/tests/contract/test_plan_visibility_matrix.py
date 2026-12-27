"""The visibility decision matrix — every phase, and the combinations.

What is under test
==================

``backend/plan_visibility.py`` is the single control point: it decides
whether a plan is listed in the sidebar, which scheduler group it is
drawn in, and which contract the detail page renders it under.  Its
three answers used to be three separate questions answered in three
separate places, and the places disagreed in ways nobody could see.

This file checks the **table** of those answers — the rows in
``plan_visibility_matrix.py`` — against the control point itself.  The
table is what makes the control point reviewable: a rule that nobody
wrote down is a rule nobody can check, and the three historical
regressions (an archived plan with a verification row, an
``import_failed`` plan with a card, an evicted plan hidden from the
listing) were all combinations that no row stated.

The properties
==============

* **the table is not empty** — a table with no rows decides nothing and
  passes every comparison;
* **every row agrees with the control point** — the three expected
  values are what the functions actually answer, compared by type as
  well as by value;
* **every phase in the vocabulary is covered** — the phase vocabulary
  is ``plan_state.VALID_PHASES``, and a phase nobody wrote a row for is
  a phase nobody decided about.  A phase added to the vocabulary
  without a row turns this red;
* **the two blind spots are explicit rows** — ``archived`` carrying a
  verification row, and ``import_failed``;
* **a plan that is not listed is not drawn as work** — no row expects a
  hidden plan to have a scheduler card beside the working ones; there
  are **two** exceptions, both for plans the operator has to be able to
  see: the **attention** group (the plans that did not finish
  successfully and that the operator has to deal with) and the
  **finished** group (the plans that finished successfully and recently,
  which the operator has to be able to remember).

Note on why this is a table and not a pile of test functions
============================================================

The rows are the decisions.  A test function per decision would grow a
name, a comment and a copy of the facts for every row, and the
connection between "the phase vocabulary" and "the decisions" would be
a convention rather than a check.  Here the vocabulary is compared
against the table directly, so the gap is a failure and not a reading.

Note on why this runs in milliseconds
=====================================

The three functions are pure: they read the facts they are handed and
answer.  Nothing here opens a database, starts a browser or waits for
a clock, because the question is "what does the control point decide",
not "what does the screen look like" — the latter is the DOM contract
tests' job.
"""

from __future__ import annotations

import sys
from pathlib import Path

import pytest

# The backend package root, so ``plan_visibility`` and ``plan_state``
# import the same way whether the run starts in ``backend/`` (where the
# CI lanes run pytest) or in the repository root.
_BACKEND_DIR = Path(__file__).resolve().parents[2]
if str(_BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(_BACKEND_DIR))

# This directory, so the matrix module that sits next to this file is
# importable by its own name under every pytest import mode.
_CONTRACT_DIR = Path(__file__).resolve().parent
if str(_CONTRACT_DIR) not in sys.path:
    sys.path.insert(0, str(_CONTRACT_DIR))

from plan_state import VALID_PHASES  # noqa: E402
from plan_visibility import (  # noqa: E402
    ATTENTION_PHASES,
    FINISHED_PHASE,
    VERIFICATION_STAGE_PHASES,
    PlanFacts,
    detail_contract,
    scheduler_span,
    sidebar_visible,
)
from plan_visibility_matrix import COVERED_PHASES, DECISIONS  # noqa: E402


#: The detail contracts the control point can answer.
_DETAIL_CONTRACTS = frozenset({"live", "history", "none"})


def _facts(row: dict) -> PlanFacts:
    """The facts a row decides on, as the value the control point takes."""
    return PlanFacts(**row["facts"])


def _row_by_id(row_id: str) -> dict:
    """The row with this id, or ``None``."""
    for row in DECISIONS:
        if row["id"] == row_id:
            return row
    return None


# ---------------------------------------------------------------------------
# The table
# ---------------------------------------------------------------------------


def test_the_matrix_is_not_empty():
    """A table with no rows decides nothing, and passes every comparison.

    Every other assertion in this file is a comparison against the
    table, so an empty table would make the file green while pinning
    nothing at all.  This is the assertion that gives the rest of them
    their meaning.
    """
    assert DECISIONS, "the visibility matrix has no rows"


def test_every_row_is_well_formed():
    """A row states an id, the facts it decides on, and the three answers.

    The facts' keys are the field names of :class:`PlanFacts`, so a
    row cannot carry a fact the control point does not know, and the
    answers are compared by type: ``False`` is not ``0`` and ``None``
    is not ``""``.
    """
    seen: set[str] = set()

    for row in DECISIONS:
        assert set(row) == {"id", "facts", "sidebar", "span", "detail"}, row["id"]

        assert isinstance(row["id"], str) and row["id"], row["id"]
        assert row["id"] not in seen, f"duplicate row id: {row['id']}"
        seen.add(row["id"])

        assert set(row["facts"]) <= set(PlanFacts.__dataclass_fields__), row["id"]

        assert isinstance(row["sidebar"], bool), row["id"]
        assert row["span"] is None or isinstance(row["span"], str), row["id"]
        assert row["detail"] in _DETAIL_CONTRACTS, row["id"]


@pytest.mark.parametrize("row", DECISIONS, ids=[row["id"] for row in DECISIONS])
def test_every_row_matches_the_control_point(row):
    """Each row's three answers are what the control point actually says.

    This is the whole point of the table: the expectations are written
    out, and the functions are asked.  A change to any rule in
    ``plan_visibility`` turns the row that rule decides red.
    """
    facts = _facts(row)

    assert sidebar_visible(facts) is row["sidebar"], row["id"]
    assert scheduler_span(facts) == row["span"], row["id"]
    assert detail_contract(facts) == row["detail"], row["id"]


def test_matrix_covers_every_phase():
    """Every phase in the vocabulary is decided by some row.

    The vocabulary is ``plan_state.VALID_PHASES``.  A phase that is
    added to it and not to the table is a phase nobody decided about —
    and the failure it causes is invisible, because the control point
    classifies an unknown phase as terminal and a terminal phase simply
    does not appear.  So the gap is checked here, against the
    vocabulary itself, rather than left to a reader.
    """
    assert COVERED_PHASES == set(VALID_PHASES)

    for phase in VALID_PHASES:
        assert any(row["facts"].get("phase") == phase for row in DECISIONS), phase


# ---------------------------------------------------------------------------
# The blind spots
# ---------------------------------------------------------------------------


def test_archived_with_verification_is_hidden():
    """An archived plan is hidden even when it carries a verification row.

    The verification row used to be the one thing that could bring an
    archived plan back into the sidebar: the listing read "has a
    verification row" and stopped there, while the scheduler read the
    archived phase and hid the card.  Two surfaces, two questions, one
    plan.

    The row is spelled out rather than left to the general coverage
    rule, because this combination is the one that used to leak.
    """
    row = _row_by_id("archived-with-verification")

    assert row is not None, "the matrix has no archived-with-verification row"
    assert row["facts"]["phase"] == "archived"
    assert row["facts"]["has_verification"] is True
    assert row["sidebar"] is False
    assert row["span"] is None

    facts = _facts(row)
    assert sidebar_visible(facts) is False
    assert scheduler_span(facts) is None
    assert detail_contract(facts) == "history"


def test_import_failed_has_no_span():
    """A plan the fast lane refused is not in play, and gets no card.

    ``import_failed`` means the material never became a runnable plan.
    An execution row can still be attached to it — the run that tried to
    import it — and that row used to be enough to draw a card, and the
    phase was in no terminal set, so the listing showed it too.
    """
    rows = [row for row in DECISIONS if row["facts"].get("phase") == "import_failed"]

    assert rows, "the matrix has no import_failed row"

    for row in rows:
        assert row["span"] is None, row["id"]
        assert scheduler_span(_facts(row)) is None, row["id"]


# ---------------------------------------------------------------------------
# The rules the table obeys
# ---------------------------------------------------------------------------


def test_no_row_expects_a_hidden_plan_to_have_a_card():
    """A plan that is not listed is not drawn **as work**.

    The table never carries a row that expects ``sidebar`` to be
    ``False`` while ``span`` says ``running`` or ``queued``: a plan
    that is not in play is not drawn beside the plans that are, and a
    row that said otherwise would be asking the control point for two
    different answers to the same question.

    There are **two** exceptions, and they are exceptions for
    different reasons.  The first is the attention group.  A plan that
    did not finish successfully — a failed or a stopped one — is drawn
    there even though the listing no longer offers it as work: the
    operator is the one who has to deal with it, and a plan that
    vanishes the moment it dies is a plan nobody can act on.

    The second is the finished group.  A plan that finished
    successfully and recently is drawn there even though the listing
    hides it: the operator has to be able to remember what just worked.
    Neither exception is a plan drawn **as work** — both are drawn
    beside the working ones, and both are plans the operator has to be
    able to see.
    """
    for row in DECISIONS:
        if row["sidebar"] is False and row["span"] in ("attention", "finished"):
            continue
        assert not (
            row["sidebar"] is False and row["span"] is not None
        ), f"{row['id']} expects a hidden plan to have a card: {row['span']!r}"


def test_the_attention_rows_are_the_ones_that_need_the_operator():
    """Every attention row is a plan that did not finish successfully.

    The group is not a drawer for plans nobody thought about: it is
    the group for the plans that failed, that were stopped, that gave
    up their verification round or that could not finish their
    post-processing — the four phases of
    ``plan_visibility.ATTENTION_PHASES`` — and for the plans that are
    parked in the verification stage with their round over, which is the
    same situation seen from the verification side.

    Every one of those phases has a row, so the group cannot quietly
    lose a phase: a phase nobody wrote a row for is a phase nobody
    decided about.  And the only other way into the group is the
    verification stage, so the group cannot quietly become a drawer for
    plans nobody thought about either.
    """
    attention_rows = [row for row in DECISIONS if row["span"] == "attention"]

    assert attention_rows, "the matrix has no attention row at all"

    covered = {row["facts"]["phase"] for row in attention_rows}

    missing = set(ATTENTION_PHASES) - covered
    assert not missing, (
        f"the attention rows cover {sorted(covered)!r}, and "
        f"{sorted(missing)!r} of them are missing. The group is for the "
        "plans that did not finish successfully, and every one of them "
        "has to be on the table."
    )

    extra = covered - set(ATTENTION_PHASES)
    assert extra <= set(VERIFICATION_STAGE_PHASES), (
        f"the attention rows carry {sorted(extra)!r}, which are neither "
        "the phases that say a plan did not finish successfully nor the "
        "phases of the verification stage. The group is not a drawer for "
        "plans nobody thought about."
    )


def test_a_stopped_verification_round_is_in_the_attention_group():
    """The plan the operator stopped is on the table, and it is in the group.

    A round that was stopped by hand is over, and a plan whose round is
    over will not start another one by itself — so it belongs with the
    plans that need the operator, not with the plans that are working.
    """
    rows = [
        row
        for row in DECISIONS
        if row["facts"].get("phase") == "verification"
        and row["facts"].get("verification_running") is False
    ]

    assert rows, "the matrix has no row for a stopped verification round"

    for row in rows:
        assert row["span"] == "attention", row["id"]


def test_the_finished_rows_are_the_plans_that_finished():
    """Every finished row is a plan that finished successfully.

    The group is not a drawer for plans nobody thought about: it is the
    group for the plans that **completed** — the one phase
    ``plan_visibility.FINISHED_PHASE`` names — and every row in it says
    so.  A row in the group that is about some other phase would be a
    plan the operator cannot clear and cannot act on.
    """
    finished_rows = [row for row in DECISIONS if row["span"] == "finished"]

    assert finished_rows, "the matrix has no finished row at all"

    covered = {row["facts"]["phase"] for row in finished_rows}

    assert covered == {FINISHED_PHASE}, (
        f"the finished rows cover {sorted(covered)!r}, not "
        f"{[FINISHED_PHASE]!r}. The group is for the plans that finished "
        "successfully, and nothing else."
    )