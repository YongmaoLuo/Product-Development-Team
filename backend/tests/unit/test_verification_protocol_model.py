"""The verification protocol, stated as a model, and checked exhaustively.

What these tests are
--------------------
The 2026-12-23 content-hub incident cost a plan's round 3: the server
went down under the round, the shutdown checkpoint was written
(``kind=verification``, ``reason=server_shutdown``), and the plan came
back ``failed / post_repair_verification_crashed``.  The checkpoint was
never read.

Two facts had to line up, and each lives on the other side of a process
boundary:

* the startup scan reads the plan's row through a loader that answers
  ``None`` when the row's ``runtime_state`` blob is NULL -- so a plan
  whose row carries no runtime blob is invisible to the scan, checkpoint
  on disk or not;
* the terminal writer called the shutdown's own kill a crash, because it
  never asked whether the server was going down.

Neither defect is visible from inside one file, and neither is visible
from inside one test: the bug needs the *interleaving* (a shutdown while
a round is in flight, followed by a writer that still runs) to exist at
all.  So the protocol is stated once, as an explicit state machine
(``_verification_protocol_model.py``), and every interleaving of its
actions is explored.

Three layers of tests, in the order they matter:

1. **the correct model** -- every reachable state satisfies the
   protocol's invariants (P1 .. P5), and the key states are reachable so
   the invariants cannot hold vacuously;
2. **the mutations** -- each known defect is re-introduced as a model
   parameter, and the checker must find a counterexample for the
   invariant that defect breaks.  Without this layer the model proves
   nothing: an invariant that no mutation can break is an invariant that
   says nothing;
3. **the vocabulary** -- the model's copies of the production constants
   are pinned against the modules that own them, so the model cannot
   drift away from the code it describes.

What these tests are NOT
------------------------
They are not the conformance test.  The conformance side lives in
``test_verification_protocol_conformance.py``, where the model's own
answer is computed next to the production code's, on the same facts.
These tests assert what the protocol is -- and that the model's rules
still have teeth, by breaking each of them on purpose.
"""

from __future__ import annotations

import re
from pathlib import Path

import pytest

from . import _verification_protocol_model as vpm


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


@pytest.fixture(scope="module")
def correct_result():
    """The exploration of the correct model, once for the whole module."""
    return vpm.check_model(vpm.Model())


@pytest.fixture(scope="module")
def correct_states(correct_result):
    """Every reachable state of the correct model."""
    return list(correct_result.reachable.values())


def _find(states, predicate):
    """The first state matching ``predicate``, or ``None``."""
    for state in states:
        if predicate(state):
            return state
    return None


def _mutant(**kwargs):
    """Check the model with one parameter flipped."""
    return vpm.check_model(vpm.Model(vpm.ModelConfig(**kwargs)))


# ---------------------------------------------------------------------------
# 1. The correct model
# ---------------------------------------------------------------------------


def test_the_correct_model_breaks_no_invariant(correct_result):
    """Every reachable state satisfies P1 .. P5.

    This is the assertion the whole file exists for: the protocol, stated
    once, holds under every interleaving of its actions.
    """
    assert correct_result.violated() == [], "\n".join(
        str(violation)
        for violation in correct_result.violations.values()
    )


def test_the_exploration_is_bounded_and_not_vacuous(correct_result):
    """The exploration is finite, fast, and big enough to mean something.

    A model with three reachable states would satisfy every invariant
    trivially; a model with ten million would never finish.  The ceiling
    is the model's own (``MAX_STATES``) and the check has to stay inside
    the unit lane's budget.
    """
    assert correct_result.states > 100, (
        "the model only reached %d states -- the invariants would hold "
        "vacuously" % (correct_result.states,)
    )
    assert correct_result.states < vpm.MAX_STATES
    assert correct_result.transitions > correct_result.states
    assert correct_result.elapsed < 10.0, (
        "the exploration took %.2fs -- too slow for the unit lane"
        % (correct_result.elapsed,)
    )


def test_the_checker_fails_loudly_instead_of_hanging():
    """Past its ceiling the checker raises; it never hangs.

    A model that cannot be explored is a model whose invariants have not
    been proven anything, so the ceiling is a failure, not a truncation.
    """
    with pytest.raises(vpm.StateSpaceExplosion):
        vpm.check_model(vpm.Model(), max_states=5)


# ---------------------------------------------------------------------------
# 1a. Reachability -- the invariants must not hold vacuously
# ---------------------------------------------------------------------------


def test_a_shutdown_with_a_round_in_flight_is_reachable(correct_states):
    """The server can go down while a round is running.

    This is the situation the whole protocol is about, so it has to be
    reachable: an invariant about it that cannot be exercised proves
    nothing.
    """
    state = _find(
        correct_states,
        lambda s: s.shutdown_flag
        and s.checkpoint is not None
        and s.checkpoint.kind == vpm.VERIFICATION_CHECKPOINT_KIND
        and s.checkpoint.reason == vpm.SHUTDOWN_STOP_REASON,
    )
    assert state is not None, "no reachable state has a shutdown under a running round"


def test_the_crash_terminal_is_reachable(correct_states):
    """A worker that really dies still reaches the crash terminal."""
    state = _find(correct_states, lambda s: s.has_crash_terminal)
    assert state is not None, "the crash terminal is not reachable at all"
    assert state.phase == vpm.CRASH_TERMINAL_PHASE
    assert state.stop_reason == vpm.CRASH_TERMINAL_STOP_REASON


def test_a_genuine_crash_reaches_the_crash_terminal(correct_result):
    """P3, as a reachability fact: the crash terminal is reachable by a
    crash that was NOT caused by the shutdown.

    Without this, "the shutdown never writes the crash terminal" would be
    a way to lose every genuine failure.
    """
    crash_states = [
        state
        for state in correct_result.reachable.values()
        if state.has_crash_terminal
    ]
    assert crash_states, "no reachable state carries the crash terminal"
    # A genuine crash is one that happened while the server was NOT going
    # down: the worker's exit was a crash, not the shutdown's kill.
    genuine = [
        state
        for state in crash_states
        if not state.shutdown_flag
    ]
    assert genuine, (
        "every reachable crash terminal was written while the server was "
        "going down -- a genuine crash is not reachable"
    )


def test_the_requeue_after_a_fresh_checkpoint_is_reachable(correct_states):
    """A fresh shutdown checkpoint really does put the plan back in the
    queue.

    This is the shape of the 2026-12-23 incident turned right: the
    checkpoint is on disk, the round was in flight, and the plan comes
    back as ``queued`` instead of as a terminal.
    """
    state = _find(
        correct_states,
        lambda s: s.boot_state in (vpm.BOOT_SCANNED, vpm.BOOT_RECONCILED)
        and s.phase == "queued"
        and s.checkpoint_is_verification_shutdown
        and s.checkpoint_is_fresh
        and s.verification_status in vpm.SHUTDOWN_REQUEUE_STATUSES,
    )
    assert state is not None, (
        "no reachable state has a plan requeued from a fresh shutdown checkpoint"
    )


def test_the_operator_stop_is_reachable_and_is_not_a_crash(correct_states):
    """A round somebody stopped on purpose reaches an interrupted outcome."""
    state = _find(
        correct_states,
        lambda s: s.stop_reason == vpm.OPERATOR_CANCEL_STOP_REASON,
    )
    assert state is not None, "the operator stop is not reachable"
    assert state.has_crash_terminal is False
    assert state.verification_status == "loop_stopped"


def test_no_zombie_in_flight_survives_the_boot(correct_states):
    """P4, as a reachability fact: the zombie shape does not occur.

    The scan either restores the round's in-memory record or requeues the
    plan -- there is no third outcome in which a plan claims to be
    running and nothing is running it.

    The premise is the scan's own: a ``running`` row is only the scan's
    business when the scan has something to rebuild the round FROM -- the
    plan's runtime state, or the shutdown checkpoint that proves the
    round was interrupted.  A ``running`` row with neither is a stale
    row, and the production scan leaves it alone on purpose.
    """
    zombies = [
        state
        for state in correct_states
        if state.boot_state in (vpm.BOOT_SCANNED, vpm.BOOT_RECONCILED)
        and state.phase == "verification_running"
        and state.verification_status == "running"
        and not state.memory_state_rebuilt
        and (
            state.runtime_state_present
            or (
                state.checkpoint_is_verification_shutdown
                and state.checkpoint_is_fresh
            )
        )
    ]
    assert not zombies, (
        "a zombie in-flight plan survived the boot: %r" % (zombies[0],)
    )


def _requeues(model, states):
    """Every ``(before, after)`` pair in which the startup scan moved a
    plan into the queue.

    The pair is the *transition*, so it says what the scan did and not
    merely what the world looks like afterwards.
    """
    pairs = []
    for state in states:
        for action, successor in model.successors(state):
            if (
                action == "boot_recover_scan"
                and successor.phase == "queued"
                and state.phase != "queued"
            ):
                pairs.append((state, successor))
    return pairs


def test_only_a_fresh_verification_shutdown_checkpoint_requeues_the_plan(
    correct_states,
):
    """The scan requeues on exactly one kind of evidence.

    A checkpoint is evidence about a verification round only when all
    three of its facts hold: it is the verification's own checkpoint, the
    reason is the server's, and it is fresh (written during this run).
    Anything else -- a stale checkpoint, an execution's checkpoint, a
    person-requested stop's checkpoint -- is not evidence, and the plan
    stays where it is.
    """
    model = vpm.Model()
    requeues = _requeues(model, correct_states)
    assert requeues, "the startup scan never requeued anything"

    for before, _after in requeues:
        assert before.checkpoint_is_verification_shutdown, (
            "the scan requeued a plan on a checkpoint that is not a "
            "verification's own: %r" % (before,)
        )
        assert before.checkpoint_is_fresh, (
            "the scan requeued a plan on a STALE checkpoint: %r" % (before,)
        )
        assert before.verification_status in vpm.SHUTDOWN_REQUEUE_STATUSES, (
            "the scan requeued a plan whose status %r is not one the "
            "protocol requeues" % (before.verification_status,)
        )


def test_a_stale_checkpoint_does_not_requeue(correct_states):
    """A checkpoint from an earlier run is not evidence about this one.

    Freshness is the comparison ``paused_at >= run_started_at``; a
    checkpoint that fails it has to leave the plan alone.
    """
    stale = [
        state
        for state in correct_states
        if state.checkpoint is not None and not state.checkpoint_is_fresh
    ]
    assert stale, "no reachable state carries a stale checkpoint"
    for before, _after in _requeues(vpm.Model(), correct_states):
        assert before.checkpoint_is_fresh, (
            "a stale checkpoint requeued the plan: %r" % (before,)
        )


def test_a_checkpoint_of_another_kind_does_not_requeue(correct_states):
    """An execution checkpoint is not evidence about a verification."""
    other_kind = [
        state
        for state in correct_states
        if state.checkpoint is not None
        and state.checkpoint.kind == vpm.EXECUTION_CHECKPOINT_KIND
    ]
    assert other_kind, "no reachable state carries an execution checkpoint"
    for before, _after in _requeues(vpm.Model(), correct_states):
        assert before.checkpoint.kind == vpm.VERIFICATION_CHECKPOINT_KIND, (
            "an execution checkpoint requeued a verification plan: %r" % (before,)
        )


def test_a_checkpoint_with_another_reason_does_not_requeue(correct_states):
    """A person-requested stop's checkpoint is not the server's evidence."""
    other_reason = [
        state
        for state in correct_states
        if state.checkpoint is not None
        and state.checkpoint.reason == vpm.USER_REQUESTED_STOP_REASON
    ]
    assert other_reason, "no reachable state carries a user-requested checkpoint"
    for before, _after in _requeues(vpm.Model(), correct_states):
        assert before.checkpoint.reason == vpm.SHUTDOWN_STOP_REASON, (
            "a checkpoint that is not the server's requeued the plan: %r" % (before,)
        )


# ---------------------------------------------------------------------------
# 2. The mutations -- the model has to have teeth
# ---------------------------------------------------------------------------


def test_the_mutation_that_gates_the_recovery_scan_on_the_runtime_state_breaks_p1():
    """D1: the scan may only read rows that carry a runtime blob.

    This is the 2026-12-23 incident, reproduced in the model: the
    checkpoint is on disk and the plan is invisible, because the loader
    the scan reads through answers ``None`` for a row whose
    ``runtime_state`` is NULL -- which is what the normal flow leaves
    behind.
    """
    result = _mutant(recovery_reads_requiring_runtime_state=True)
    assert "P1" in result.violated(), (
        "the model did not notice that the scan cannot see a plan whose "
        "row carries no runtime blob"
    )
    trace = result.trace_for("P1")
    assert "boot_recover_scan" in trace
    assert "quota_park" not in trace, (
        "the counterexample went through a quota park, which is the one "
        "writer that DOES fill the runtime blob -- the incident's flow "
        "does not park: %r" % (trace,)
    )


def test_the_same_mutation_also_leaves_a_zombie_in_flight():
    """D1 leaves a plan that claims to be running and is not.

    The scan could neither requeue it nor rebuild its in-memory record,
    so the plan sits at ``verification_running`` for ever -- the plan the
    recovery scan was written for.
    """
    result = _mutant(recovery_reads_requiring_runtime_state=True)
    assert "P4" in result.violated()


def test_the_mutation_that_takes_the_shutdown_out_of_the_crash_writer_breaks_p2():
    """D2: the terminal writer never asks whether the server is going down.

    The shutdown's own kill is then written out as a crash, which is
    exactly what the incident's ``failed / post_repair_verification_crashed``
    was.
    """
    result = _mutant(crash_writer_checks_shutdown=False)
    assert "P2" in result.violated(), (
        "the model did not notice a writer that calls the shutdown's kill "
        "a crash"
    )
    trace = result.trace_for("P2")
    assert trace[-1] == "crash_verdict_writer"
    assert "shutdown_begin" in trace
    assert "worker_exit_after_shutdown" in trace


def test_the_mutation_that_routes_the_writers_evidence_through_the_runtime_blob_breaks_p2():
    """D2b: the writer asks the right question through a reader that
    cannot answer it.

    This is the incident's second half: the writer wants the run's start
    stamp, reads it through the loader that needs a runtime blob, gets
    nothing, and concludes "no proof" -- so it writes the crash terminal.
    The writer's question is right; its evidence is not readable.
    """
    result = _mutant(writer_evidence_requires_runtime_state=True)
    assert "P2" in result.violated(), (
        "the model did not notice a writer whose evidence cannot be read "
        "for a plan without a runtime blob"
    )
    trace = result.trace_for("P2")
    assert trace[-1] == "crash_verdict_writer"
    assert "quota_park" not in trace, (
        "the counterexample went through a quota park -- the incident's "
        "plan never parked: %r" % (trace,)
    )


def test_the_mutation_that_drops_failed_from_the_requeue_set_breaks_p1():
    """The requeue set must cover the ``failed`` row a second writer left
    behind.

    A writer that was racing the shutdown stamped ``failed`` over a round
    the shutdown had already interrupted (2026-11-13, VP-027).  The
    checkpoint still proves the round was interrupted, so the plan goes
    back to the queue instead of staying failed.
    """
    result = _mutant(
        recovery_requeue_statuses=frozenset({"running"})
    )
    assert "P1" in result.violated(), (
        "the model did not notice a scan that leaves a 'failed' plan "
        "failed"
    )
    trace = result.trace_for("P1")
    assert "verdict_failed" in trace
    assert trace[-1] == "boot_recover_scan"


def test_the_mutation_that_leaves_the_verification_side_without_a_checkpoint_breaks_p2():
    """The shutdown's sweep has to cover the VERIFICATION side.

    ``server._begin_shutdown`` marks the verification record per plan, and
    the checkpoint sweep leaves that plan the checkpoint on disk.  The
    checkpoint is the DURABLE evidence the terminal writer reads: without
    it the writer has no proof that the shutdown took the round down, and
    the round the shutdown killed is written out as a crash.
    """
    result = _mutant(shutdown_writes_verification_checkpoint=False)
    assert "P2" in result.violated(), (
        "the model did not notice that the writer has no durable proof "
        "that the shutdown took this plan down"
    )
    trace = result.trace_for("P2")
    assert "shutdown_begin" in trace


def test_the_mutation_that_ignores_the_operator_cancel_breaks_p5():
    """An operator stop is not a crash.

    A round somebody stopped on purpose was interrupted, not broken.
    """
    result = _mutant(crash_writer_checks_operator_cancel=False)
    assert "P5" in result.violated(), (
        "the model did not notice a writer that calls an operator's stop "
        "a crash"
    )
    trace = result.trace_for("P5")
    assert "operator_stop" in trace
    assert trace[-1] == "crash_verdict_writer"


def test_the_mutation_that_swallows_a_genuine_crash_breaks_p3():
    """P3's own mutation: a writer that refuses every terminal.

    This is the way a fix "goes too far": the shutdown handling swallows
    the crashes as well, and a plan whose worker really died never says
    anything again.  The protocol has to keep the genuine crash a crash.
    """
    result = _mutant(crash_writer_suppresses_genuine_crashes=True)
    assert "P3" in result.violated(), (
        "the model did not notice a writer that swallows the genuine "
        "crashes too"
    )
    trace = result.trace_for("P3")
    assert trace[-1] == "crash_verdict_writer"


def test_every_invariant_has_a_mutation_that_breaks_it():
    """Each invariant is broken by at least one known defect.

    An invariant that no mutation can break is an invariant that says
    nothing -- this is the assertion that keeps the other ones honest.
    """
    broken: set = set()
    for kwargs in (
        {"recovery_reads_requiring_runtime_state": True},
        {"crash_writer_checks_shutdown": False},
        {"writer_evidence_requires_runtime_state": True},
        {"recovery_requeue_statuses": frozenset({"running"})},
        {"shutdown_writes_verification_checkpoint": False},
        {"crash_writer_checks_operator_cancel": False},
        {"crash_writer_suppresses_genuine_crashes": True},
    ):
        broken.update(_mutant(**kwargs).violated())
    assert broken == {"P1", "P2", "P3", "P4", "P5"}, (
        "these mutations broke %r -- every invariant needs a mutation "
        "that breaks it, or it says nothing" % (sorted(broken),)
    )


# ---------------------------------------------------------------------------
# 3. The vocabulary -- the model must not drift from the code
# ---------------------------------------------------------------------------


def test_the_models_phases_are_real_phases():
    """Every phase the model speaks is a phase the product has."""
    import plan_state

    unknown = vpm.PHASES - set(plan_state.VALID_PHASES)
    assert not unknown, "the model uses phases the product does not have: %r" % (
        sorted(unknown),
    )


def test_the_models_in_flight_statuses_are_the_products_in_flight_statuses():
    """The in-flight words the model and the shutdown agree on."""
    import server
    import shutdown_checkpoint

    assert vpm.IN_FLIGHT_STATUSES == set(server._VERIFICATION_IN_FLIGHT_STATUSES)
    assert vpm.IN_FLIGHT_STATUSES == set(
        shutdown_checkpoint._VERIFICATION_IN_FLIGHT_STATUSES
    )


def test_the_models_requeue_statuses_are_the_products_requeue_statuses():
    """The statuses the startup scan requeues."""
    import verification_loop

    assert vpm.SHUTDOWN_REQUEUE_STATUSES == set(
        verification_loop._VERIFICATION_SHUTDOWN_REQUEUE_STATUSES
    )


def test_the_models_shutdown_reason_is_the_products_shutdown_reason():
    """One word for "the server went down", on both sides."""
    import server
    import shutdown_checkpoint

    assert vpm.SHUTDOWN_STOP_REASON == shutdown_checkpoint.SHUTDOWN_STOP_REASON
    assert vpm.SHUTDOWN_STOP_REASON == server.SHUTDOWN_STOP_REASON


def test_the_models_statuses_are_the_products_statuses():
    """The model's status vocabulary IS the product's closed vocabulary.

    The repository enforces a CLOSED vocabulary on the persisted column
    (``_VERIFICATION_STATUSES``), and the model speaks it word for word.
    That is what keeps the model from naming a status the row could not
    carry -- and what retired the legacy in-flight words
    (``repairing`` / ``rerunning``), which are in no vocabulary the
    column accepts.
    """
    from state_machine.repositories.verification_repository import (
        _VERIFICATION_STATUSES,
    )

    assert vpm.VERIFICATION_STATUSES == set(_VERIFICATION_STATUSES), (
        "the model and the product disagree about the status vocabulary: "
        "%r" % (sorted(
            vpm.VERIFICATION_STATUSES ^ set(_VERIFICATION_STATUSES),
        ),)
    )


def test_the_models_requeue_set_covers_every_in_flight_status():
    """The scan has to cover the statuses the writer writes checkpoints
    for -- otherwise the checkpoints for the other one is never
    consumed."""
    assert vpm.IN_FLIGHT_STATUSES <= vpm.SHUTDOWN_REQUEUE_STATUSES
    assert "failed" in vpm.SHUTDOWN_REQUEUE_STATUSES


def test_the_checkpoint_kind_is_the_same_string_on_both_sides():
    """The writer writes ``kind="verification"`` and the reader asks for
    ``kind="verification"``.

    A verification checkpoint must not wash an execution clean, and an
    execution checkpoint must not answer for a verification.
    """
    import verification_loop

    reader = Path(verification_loop.__file__).read_text(encoding="utf-8")
    assert re.search(r'kind="verification"', reader), (
        "the startup scan no longer asks for a verification checkpoint"
    )

    import shutdown_checkpoint

    writer = Path(shutdown_checkpoint.__file__).read_text(encoding="utf-8")
    assert re.search(r'"execution"', writer)
    assert re.search(r'"verification"', writer)


def test_the_crash_terminal_is_the_pair_the_writer_writes():
    """``failed`` + ``post_repair_verification_crashed`` is what the
    production writer writes, so it is what the model refuses to let a
    shutdown produce."""
    import verification_loop

    source = Path(verification_loop.__file__).read_text(encoding="utf-8")
    assert re.search(
        r'"failed"\s*,\s*"post_repair_verification_crashed"', source
    ), "the production writer no longer writes that terminal pair"
    assert vpm.CRASH_TERMINAL_STOP_REASON == "post_repair_verification_crashed"
    assert vpm.CRASH_TERMINAL_PHASE == "failed"


def test_the_two_requeue_vocabularies_agree_about_every_word():
    """The requeue set says only words the persisted column can carry.

    ``verification_loop._VERIFICATION_SHUTDOWN_REQUEUE_STATUSES`` covers
    ``running`` / ``failed``.  The repository enforces a CLOSED vocabulary
    on the column (``_VERIFICATION_STATUSES``), and every member of the
    requeue set is one of its words -- so at boot, where the status is
    read off the ROW, every member of the set can actually match.

    The legacy in-flight words (``repairing`` / ``rerunning``) used to sit
    in the set and could never match a row: they are gone from both
    sides now.
    """
    import verification_loop
    from state_machine.repositories.verification_repository import (
        _VERIFICATION_STATUSES,
    )

    requeue = set(verification_loop._VERIFICATION_SHUTDOWN_REQUEUE_STATUSES)
    persisted = set(_VERIFICATION_STATUSES)
    assert requeue == {"running", "failed"}, (
        "the requeue set is not the set the production code uses: %r"
        % (sorted(requeue),)
    )
    assert requeue <= persisted, (
        "the requeue set names words the persisted vocabulary does not "
        "carry: %r" % (sorted(requeue - persisted),)
    )
