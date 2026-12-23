"""Static checks on the core phase state machine (``backend/plan_state.py``).

Why these checks exist
----------------------
The phase tables are the product's own map of "where a plan can be and
where it can go".  Two of them are load-bearing in a way that is easy to
break and hard to notice:

* ``VERIFICATION_PHASE_TRANSITIONS["verification_passed"]`` is empty **on
  purpose**.  It is the security boundary: a passing verdict may not be
  laundered into a terminal phase by "just one more edge".  The main
  table deliberately has no ``verification_passed`` row either, so the
  boundary cannot be widened from the other side.
* the recovery path (a plan the server took down coming back to the
  queue) does **not** go through the tables at all: it uses
  ``force_set_phase``, because a plan coming *back* from a verification
  phase is not moving forward inside the verification sub-machine.  A
  check that insisted on a table edge would be checking for an edge the
  product deliberately does not have.

Every assertion here is read off the real tables rather than off an
expectation, and where the tables and the expectation disagree, the
tables win and the disagreement is reported (see
``test_the_products_terminal_phases_are_not_the_phases_without_a_forward_edge``
and ``test_the_requeue_set_reaches_two_words_the_persisted_column_cannot_carry``).

These are read-only checks: the modules are imported and their tables are
read.  Nothing here writes a phase, a row or a file.
"""

from __future__ import annotations

import inspect
import re
from collections import deque
from pathlib import Path

import pytest

import plan_state
import server
import shutdown_checkpoint
import verification_loop
from phase_vocabulary import LEGACY_READY, QUEUED, normalize_waiting_phase
from state_machine.repositories.verification_repository import (
    _VERIFICATION_STATUSES as PERSISTED_VERIFICATION_STATUSES,
)


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _edges(*tables) -> dict:
    """The union of the given transition tables.

    ``transition_to`` unions ``PHASE_TRANSITIONS`` and
    ``VERIFICATION_PHASE_TRANSITIONS`` before it looks a target up, so
    this union is the graph the product actually walks.
    """
    merged: dict = {}
    for table in tables:
        for source, targets in table.items():
            merged.setdefault(source, []).extend(targets)
    return merged


def _reachable(start: str, edges: dict) -> set:
    """Every phase reachable from ``start`` (including ``start``)."""
    seen = {start}
    queue = deque([start])
    while queue:
        current = queue.popleft()
        for target in edges.get(current, []):
            if target not in seen:
                seen.add(target)
                queue.append(target)
    return seen


@pytest.fixture(scope="module")
def edges():
    """The phase graph the product walks."""
    return _edges(
        plan_state.PHASE_TRANSITIONS,
        plan_state.VERIFICATION_PHASE_TRANSITIONS,
    )


# ---------------------------------------------------------------------------
# The vocabulary itself
# ---------------------------------------------------------------------------


def test_valid_phases_has_no_duplicates():
    """A phase listed twice is a phase whose meaning is two things."""
    phases = plan_state.VALID_PHASES
    duplicates = sorted({phase for phase in phases if phases.count(phase) > 1})
    assert not duplicates, "VALID_PHASES lists %r twice" % (duplicates,)
    assert len(phases) == len(set(phases))


def test_every_transition_edge_names_a_known_phase():
    """No edge points at a phase the vocabulary does not have.

    ``ready`` is in the vocabulary as an INPUT ALIAS (the historical name
    for ``queued``): it is a legal source and a legal target in the
    tables, and ``transition_to`` normalizes it to ``queued`` before the
    legality check -- see
    ``test_the_waiting_phase_alias_is_normalized_before_the_legality_check``.
    """
    valid = set(plan_state.VALID_PHASES)
    for name, table in (
        ("PHASE_TRANSITIONS", plan_state.PHASE_TRANSITIONS),
        ("VERIFICATION_PHASE_TRANSITIONS", plan_state.VERIFICATION_PHASE_TRANSITIONS),
        ("DEDICATED_PHASE_TRANSITIONS", plan_state.DEDICATED_PHASE_TRANSITIONS),
    ):
        for source, targets in table.items():
            assert source in valid, "%s has an unknown source %r" % (name, source)
            for target in targets:
                assert target in valid, (
                    "%s[%r] points at the unknown phase %r" % (name, source, target)
                )


def test_every_phase_has_a_row_except_the_import_refusal():
    """Every phase the product can be in has somewhere to go.

    ``import_failed`` is the one exception, and it is a deliberate one:
    it is the refusal of the import lane, it is neither ``queued`` (the
    scheduler must never pick it up) nor terminal (an operator has to be
    able to see it), and it has no row at all.
    """
    edges = _edges(
        plan_state.PHASE_TRANSITIONS,
        plan_state.VERIFICATION_PHASE_TRANSITIONS,
    )
    without_a_row = sorted(
        phase
        for phase in plan_state.VALID_PHASES
        if phase not in edges
    )
    assert without_a_row == ["import_failed"], (
        "phases without a row in the transition tables changed: %r"
        % (without_a_row,)
    )


# ---------------------------------------------------------------------------
# The security boundary
# ---------------------------------------------------------------------------


def test_verification_passed_has_no_forward_edge_in_any_table():
    """The frozen security boundary.

    ``verification_passed`` is where a passing verdict lands.  It has an
    EMPTY row in the verification table and NO row in the main table, so
    there is no edge out of it in either direction of the tables.  A
    passing verdict may not be laundered into a terminal phase, and the
    boundary is what makes that measurable.
    """
    assert plan_state.VERIFICATION_PHASE_TRANSITIONS["verification_passed"] == []
    assert "verification_passed" not in plan_state.PHASE_TRANSITIONS
    assert "verification_passed" not in plan_state.DEDICATED_PHASE_TRANSITIONS


def test_the_only_phases_without_a_forward_edge_are_the_boundary_and_the_refusal(edges):
    """Exactly two phases have no way out: the security boundary and the
    import refusal.

    Everything else has at least one edge, so no plan is stranded in a
    phase nothing can move it out of.
    """
    valid = set(plan_state.VALID_PHASES)
    sinks = sorted(phase for phase in valid if not edges.get(phase))
    assert sinks == ["import_failed", "verification_passed"], (
        "the set of phases without a forward edge changed: %r" % (sinks,)
    )


# ---------------------------------------------------------------------------
# Terminal phases -- and the finding about what "terminal" means here
# ---------------------------------------------------------------------------


def test_the_products_terminal_phases_are_the_ones_it_declares():
    """The product's declared terminal set."""
    assert plan_state.TERMINAL_PHASES == {
        "archived",
        "completed",
        "failed",
        "stopped",
    }


def test_the_products_terminal_phases_are_not_the_phases_without_a_forward_edge(edges):
    """FINDING (2026-12-23): "terminal" and "has no forward edge" are two
    different sets in this product.

    ``TERMINAL_PHASES`` -- the set the product DECLARES terminal -- is
    ``{completed, failed, stopped, archived}``, and every one of them has
    an out-edge: a stopped plan can be started again, a failed plan can
    be retried, an archived plan can be un-archived, a completed plan can
    still enter the verification sub-machine.  Those edges are restart
    edges, and they are deliberate.

    The set of phases with NO forward edge is ``{import_failed,
    verification_passed}`` -- which contains none of the declared
    terminals.

    So the two questions have to be asked separately: "may this plan be
    started again?" (the declared terminal set) and "can this phase
    move anywhere?" (the sink set).  This test pins both, so that a
    change to either one is noticed.
    """
    declared = plan_state.TERMINAL_PHASES
    sinks = {
        phase
        for phase in plan_state.VALID_PHASES
        if not edges.get(phase)
    }
    assert sinks.isdisjoint(declared), (
        "a declared terminal phase lost its restart edges: %r" % (
            sorted(sinks & declared),
        )
    )
    assert declared.isdisjoint(sinks)
    # Every declared terminal can in fact be started again.
    for phase in sorted(declared):
        assert edges.get(phase), (
            "%r is declared terminal but has no way out any more" % (phase,)
        )


# ---------------------------------------------------------------------------
# Reachability
# ---------------------------------------------------------------------------


def test_every_phase_that_can_move_can_still_reach_a_terminal_phase(edges):
    """From every live phase, a declared terminal phase is still
    reachable.

    The two sinks are excluded: ``verification_passed`` is the frozen
    boundary (it leaves the sub-machine by an explicit, forced write, not
    by an edge) and ``import_failed`` is the refusal (it is a place a
    plan is left, on purpose).
    """
    unreachable = []
    for phase in sorted(plan_state.VALID_PHASES):
        if not edges.get(phase):
            continue
        reachable = _reachable(phase, edges)
        if not (reachable & plan_state.TERMINAL_PHASES):
            unreachable.append((phase, sorted(reachable)))
    assert not unreachable, (
        "phases that cannot reach a terminal phase any more: %r" % (unreachable,)
    )


def test_the_verification_phases_can_come_back_to_the_queue(edges):
    """The phases the recovery path has to move can reach ``queued``.

    The tables carry the way back (through the repair / stop / user-stop
    edges); the recovery path itself additionally uses ``force_set_phase``
    -- see the next test.  Both are true, and both are needed: the
    recovery path cannot rely on a forward edge, because a plan coming
    back from a verification phase is not moving forward inside it.
    """
    for phase in (
        "verification_running",
        "verification_failed",
        "verification_repairing",
        "verification_loop_stopped",
    ):
        assert "queued" in _reachable(phase, edges), (
            "%r cannot reach 'queued' through the transition tables" % (phase,)
        )
        assert "stopped" in _reachable(phase, edges), (
            "%r cannot reach 'stopped' through the transition tables" % (phase,)
        )


def test_the_recovery_path_writes_the_queue_with_force_set_phase():
    """The recovery path does not go through the tables -- it forces the
    phase.

    ``verification_loop._requeue_shutdown_interrupted_verification`` is
    what puts a plan the server took down back into the queue, and it
    calls ``force_set_phase("queued")``.  The reason is in the function's
    own docstring: the transition tables do not know about that edge (the
    plan is coming BACK from a verification phase) and a plan that crashed
    mid-round has to be recoverable at all.
    """
    source = inspect.getsource(
        verification_loop._requeue_shutdown_interrupted_verification
    )
    assert "force_set_phase" in source, (
        "the verification recovery no longer forces the phase -- it must "
        "not depend on a transition edge that the tables do not have"
    )
    assert re.search(r'force_set_phase\(\s*["\']queued["\']', source), (
        "the verification recovery forces a phase other than 'queued'"
    )
    assert hasattr(plan_state.PlanState, "force_set_phase")


# ---------------------------------------------------------------------------
# The waiting-phase alias
# ---------------------------------------------------------------------------


def test_the_waiting_phase_alias_is_normalized_before_the_legality_check():
    """``ready`` is the historical name for ``queued``.

    It stays in ``VALID_PHASES`` because old rows still carry it, and
    ``transition_to`` normalizes it to ``queued`` BEFORE it looks the
    target up in the tables -- otherwise a legal transition would be
    refused as an illegal one.
    """
    assert LEGACY_READY in plan_state.VALID_PHASES
    assert QUEUED in plan_state.VALID_PHASES
    assert normalize_waiting_phase(LEGACY_READY) == (QUEUED, True)
    assert normalize_waiting_phase(QUEUED) == (QUEUED, False)

    source = inspect.getsource(plan_state.PlanState.transition_to)
    assert "normalize_waiting_phase" in source, (
        "transition_to no longer normalizes the waiting-phase alias"
    )
    normalization = source.index("normalize_waiting_phase")
    legality = source.find("self._transition_to(")
    assert normalization < legality, (
        "the alias has to be normalized before the legality check"
    )


def test_the_dedicated_edges_are_not_reachable_through_the_generic_entry():
    """The dedicated table's edges are the ones only a dedicated entry
    point may take.

    ``DEDICATED_PHASE_TRANSITIONS`` is deliberately outside the two
    tables ``transition_to`` unions, so the generic entry point cannot
    take them.
    """
    dedicated = plan_state.DEDICATED_PHASE_TRANSITIONS
    assert dedicated == {"prd_review": ["tasks_generation"]}
    for source, targets in dedicated.items():
        for target in targets:
            assert target not in plan_state.VERIFICATION_PHASE_TRANSITIONS.get(
                source, []
            ), (
                "the dedicated edge %r -> %r leaked into the table the "
                "generic entry point reads" % (source, target)
            )


# ---------------------------------------------------------------------------
# The verification status vocabulary
# ---------------------------------------------------------------------------


def test_the_requeue_statuses_cover_every_in_flight_status():
    """The scan has to cover the statuses the writer writes checkpoints
    for.

    The writer stamps a checkpoint for every plan whose verification
    status is one of the three in-flight words; if the reader did not
    cover the same three, the checkpoints for the other two would never
    be consumed.
    """
    in_flight = set(server._VERIFICATION_IN_FLIGHT_STATUSES)
    requeue = set(verification_loop._VERIFICATION_SHUTDOWN_REQUEUE_STATUSES)
    assert in_flight <= requeue, (
        "the requeue set does not cover the in-flight statuses: %r"
        % (sorted(in_flight - requeue),)
    )
    assert "failed" in requeue, (
        "the requeue set has to cover the 'failed' row a second writer "
        "left behind when the shutdown interrupted the round"
    )


def test_the_two_modules_agree_on_the_in_flight_statuses():
    """``shutdown_checkpoint`` keeps its own copy of the in-flight list.

    The copy has to stay identical to the one the server writes with: a
    status the checkpoint module does not recognise is a plan whose
    checkpoint would say "running" about something that is not.
    """
    assert (
        shutdown_checkpoint._VERIFICATION_IN_FLIGHT_STATUSES
        == server._VERIFICATION_IN_FLIGHT_STATUSES
    )


def test_the_two_modules_agree_on_the_shutdown_reason():
    """One word for "the server went down"."""
    assert shutdown_checkpoint.SHUTDOWN_STOP_REASON == server.SHUTDOWN_STOP_REASON
    assert shutdown_checkpoint.SHUTDOWN_STOP_REASON == "server_shutdown"


def test_the_shutdown_reason_is_a_reason_a_checkpoint_may_carry():
    """``pause_state`` keeps the checkpoint reasons closed, and the
    shutdown's word has to be in the interruption set -- a reason that is
    in neither set is read as an interruption, and the static gate that
    pins the vocabulary closed fails."""
    assert (
        shutdown_checkpoint.SHUTDOWN_STOP_REASON
        in __import__("pause_state").INTERRUPTION_REASONS
    )


def test_the_checkpoint_kind_is_the_same_string_on_both_sides():
    """The writer writes ``kind="verification"`` and the reader asks for
    ``kind="verification"``.

    A verification checkpoint must not wash an execution clean, and an
    execution checkpoint must not answer for a verification.
    """
    reader = Path(verification_loop.__file__).read_text(encoding="utf-8")
    assert re.search(r'kind="verification"', reader), (
        "the startup scan no longer asks for a verification checkpoint"
    )
    writer = Path(shutdown_checkpoint.__file__).read_text(encoding="utf-8")
    assert re.search(r'"execution"', writer)
    assert re.search(r'"verification"', writer)


def test_the_requeue_set_reaches_two_words_the_persisted_column_cannot_carry():
    """FINDING (2026-12-23): two members of the requeue set are not in
    the vocabulary the persisted column accepts.

    ``verification_loop._VERIFICATION_SHUTDOWN_REQUEUE_STATUSES`` covers
    ``running`` / ``repairing`` / ``rerunning`` / ``failed``.  The
    repository enforces a CLOSED vocabulary on the column
    (``_VERIFICATION_STATUSES``), and that vocabulary does not contain
    ``repairing`` or ``rerunning``.

    So at boot -- where the status is read off the ROW -- those two
    members can never match: only ``running`` and ``failed`` are
    reachable.  The other two are live only in the in-memory record,
    which is where the shutdown checkpoint writer reads them from.

    The assertion pins the disagreement exactly, so the finding cannot
    rot unnoticed: it fails the moment either side moves.
    """
    requeue = set(verification_loop._VERIFICATION_SHUTDOWN_REQUEUE_STATUSES)
    persisted = set(PERSISTED_VERIFICATION_STATUSES)
    assert requeue - persisted == {"repairing", "rerunning"}, (
        "the gap between the requeue set and the persisted vocabulary "
        "changed: %r" % (sorted(requeue - persisted),)
    )
    assert persisted - requeue == {
        "loop_stopped",
        "not_started",
        "passed",
        "pending",
        "verifying",
        "waiting_for_quota",
    }
