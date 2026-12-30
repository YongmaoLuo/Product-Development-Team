"""A verification round parked for quota resumes IN PLACE — same round.

Background
----------
A round that ran out of provider capacity is **parked**, not finished.
The plan keeps the phase ``waiting_for_quota``, the ``plan_verification``
row keeps the round it was on, and the verdicts it had already
collected stay on that row.  When capacity comes back the plan is
started again — and that start has to pick the round back up: the
round number is the contract the plan's verdicts, report and repair
tasks are written against.

Two things stood in the way of that, and both are pinned here.

* ``_resolve_start_round`` — the function that answers "which round
  does this start run?" — knew exactly two interrupted states,
  ``running`` and ``loop_stopped``.  A parked row matched neither, so
  the start answered ``round + 1``: the parked round's work was
  relabelled under a round that never ran, and the round counter moved
  on without the round having finished.
* the routing CAS that moves the plan into verification listed the
  phases it accepts as sources.  ``waiting_for_quota`` was not among
  them, so a parked plan was refused with ``409 stage_mismatch``
  before the round resolution was ever reached — the "the state
  machine let it through, the API says 409 forever" shape the shared
  predicate exists to prevent.

The parked round is therefore resumed in place, exactly like a round
the operator stopped: same round number, verdicts untouched.

What it pins
------------
1. a parked row (``verification_status == "waiting_for_quota"``) whose
   round is > 0 resumes THAT round — ``(round, True)``;
2. a parked row with round 0 names no round, so there is nothing to
   resume: an ordinary fresh start at round 1 — ``(1, False)``;
3. ``waiting_for_quota`` is one of the source phases the start
   endpoint's CAS accepts, so a parked plan is not refused with
   ``stage_mismatch``;
4. every other status keeps its old answer.  The parked state is ONE
   more interrupted state, not a new vocabulary.
"""

from __future__ import annotations

import ast
import copy
import inspect
import itertools
from typing import NamedTuple

import pytest

# ``server`` has to be imported FIRST: it pulls in the routers at its
# own module scope, and reaching ``routes.verification`` directly
# trips a circular import (``ArchivedPlanError`` is still being
# defined when the router re-enters).  Same ordering the application
# itself uses, and the same ordering
# ``tests/static_gates/test_verification_resume_docs_contract.py``
# relies on.
import server as server_mod  # noqa: F401  (imported for its side effect)
from routes.verification import _resolve_start_round, start_verification


# ---------------------------------------------------------------------------
# The source-phase set the start endpoint's CAS accepts
# ---------------------------------------------------------------------------


def _start_cas_source_phases() -> frozenset:
    """The phases the start endpoint's routing CAS accepts as sources.

    Read out of the endpoint's OWN source rather than copied into this
    file: a copy would test the copy, and the copy is exactly what
    drifts when somebody edits the endpoint.

    The argument the endpoint hands to ``try_mark_phase`` is a tuple
    built by concatenation, so the union of the string constants in
    that expression is the set of phases the CAS can be handed — the
    conditional parts contribute their phase only in the situation they
    apply to.
    """
    tree = ast.parse(inspect.getsource(start_verification))
    calls = [
        node
        for node in ast.walk(tree)
        if isinstance(node, ast.Call)
        and isinstance(node.func, ast.Attribute)
        and node.func.attr == "try_mark_phase"
    ]
    assert len(calls) == 1, (
        "expected exactly one try_mark_phase call in start_verification, "
        f"found {len(calls)} — the source-phase set this file reads has "
        "to be unambiguous"
    )
    call = calls[0]
    assert len(call.args) >= 3, (
        "the routing CAS is expected to be called with (plan_id, "
        f"source_phases, new_phase); got {len(call.args)} positional "
        "arguments"
    )
    target = call.args[2]
    assert (
        isinstance(target, ast.Constant)
        and target.value == "verification_running"
    ), (
        "the CAS in start_verification is expected to move the row to "
        "'verification_running'; the call this file reads moves it to "
        f"{ast.dump(target)}"
    )
    return frozenset(
        node.value
        for node in ast.walk(call.args[1])
        if isinstance(node, ast.Constant) and isinstance(node.value, str)
    )


# ---------------------------------------------------------------------------
# The parked round resumes in place
# ---------------------------------------------------------------------------


def test_parked_round_resumes_same_round():
    """A parked round is resumed in place — same round, not round + 1.

    The round was interrupted by capacity, not finished: the row is
    still on it and its verdicts are still on the row.  Opening
    "round 3" here would relabel round 2's work under a round that
    never ran, and would leave the plan's own round counter pointing
    at work that does not exist.
    """
    assert _resolve_start_round(
        {"round": 2, "verification_status": "waiting_for_quota"}, None,
    ) == (2, True)


def test_parked_row_with_zero_round_starts_fresh():
    """Round 0 names no round, so there is nothing to resume.

    The parked state says "this round is unfinished", but round 0 says
    which one is unknown.  Without a round to pick up, the start is an
    ordinary fresh start — and it must NOT claim to be a resume of a
    round that does not exist.
    """
    assert _resolve_start_round(
        {"round": 0, "verification_status": "waiting_for_quota"}, None,
    ) == (1, False)


def test_parked_phase_is_a_valid_start_source():
    """``waiting_for_quota`` is a phase the start endpoint accepts.

    The round resolution is only reached if the routing CAS lets the
    start through at all.  A parked plan whose phase is missing from
    the source set is refused with ``409 stage_mismatch`` before the
    round is ever resolved — so the parked round could never be
    resumed, however the round resolution answered.
    """
    assert "waiting_for_quota" in _start_cas_source_phases()


def test_parked_phase_is_accepted_by_the_real_routing_cas(tmp_path):
    """The accepted phase is a phase a row can actually hold.

    A source-phase list naming a phase no routing row can carry would
    pass the "is it in the list" check and still refuse every parked
    plan.  So the list this file reads is handed to the real
    ``try_mark_phase``: a row seeded at ``waiting_for_quota`` has to
    survive the CAS and land on ``verification_running``.
    """
    from state_machine.db.connection import open as open_db
    from state_machine.db.schema import migrate
    from state_machine.repositories.routing_repository import RoutingRepository

    conn = open_db(tmp_path / "state.db")
    try:
        migrate(conn)
        repo = RoutingRepository(conn)
        repo.insert("plan-parked", "waiting_for_quota")

        assert repo.try_mark_phase(
            "plan-parked",
            tuple(_start_cas_source_phases()),
            "verification_running",
        ) is True

        row = repo.find("plan-parked")
        assert row is not None
        assert row["current_phase"] == "verification_running"
    finally:
        conn.close()


def test_the_source_phase_set_only_grew_by_the_parked_phase():
    """The parked phases were ADDED — no other source phase was lost.

    The gate is the list of phases the start accepts.  Adding one is
    safe; rewriting the list is not — a phase that drops out of it
    stops being re-enterable, and the plan behind it can never be
    started again.  So the whole previous set has to survive, and the
    parked phases have to be the only things that joined it.

    Two conditional entries are expected to have joined it:
    ``waiting_for_quota`` — a round parked for provider capacity — and
    ``queued``, the phase the scheduler leaves a requeued plan on, which
    is where an interrupted verification round sits when it is resumed
    through the scheduler rather than by hand.
    """
    phases = _start_cas_source_phases()
    previous = {
        "executing",
        "verification",
        "verification_failed",
        "verification_loop_stopped",
        "verification_passed",
        "completed",
        "failed",
        "stopped",
        "verification_repairing",
        # The two conditional entries, counted at their unconditional
        # value: the endpoint adds them when the situation applies.
        "verification_running",
        "verification_plan_review",
    }

    assert previous <= phases, (
        "the start endpoint's source phases lost a phase: "
        f"{sorted(previous - phases)}"
    )
    assert phases - previous == {"waiting_for_quota", "queued", "archived"}, (
        "the start endpoint's source phases grew by more than the "
        "parked phases: "
        f"{sorted(phases - previous)} (2026-12-24: ``archived`` joins "
        "``completed`` as a closed phase reachable only behind "
        "``reopen_completed=true``)"
    )


def test_the_auto_loop_path_still_advances_past_a_parked_row():
    """The auto-loop path is not touched by the parked state.

    ``_plan_next_round`` answers "which round comes after a round that
    really finished", and it is reached only once a round is done — so
    a row that still looks interrupted must not make it reuse the
    round number.  The parked state belongs to the ``/start`` path
    alone: if it leaked into this one, the loop would start skipping
    round numbers.
    """
    from verification_loop import _plan_next_round

    assert _plan_next_round(
        {"round": 2, "max_rounds": 3, "verification_status": "waiting_for_quota"},
    ) == (3, 3, False)


# ---------------------------------------------------------------------------
# Everything else keeps its old answer
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "status,expected",
    [
        # A terminal round really finished: the next round is the next one.
        ("failed", (3, False)),
        ("passed", (3, False)),
        # An interrupted round is resumed in place — unchanged.
        ("loop_stopped", (2, True)),
        # The operator's stop is carried by the pause CHECKPOINT, not by
        # the row's status; the row's answer stays what it always was.
        ("user_stopped", (3, False)),
    ],
)
def test_terminal_statuses_keep_old_semantics(status, expected):
    """One more interrupted state, not a new vocabulary.

    The parked state joins ``running`` and ``loop_stopped`` as a third
    way of saying "this round was cut short".  Every other status
    answers exactly what it answered before: a finished round advances,
    an interrupted one resumes, and a user stop keeps being carried by
    the checkpoint (see the checkpoint cases below).
    """
    assert _resolve_start_round(
        {"round": 2, "verification_status": status}, None,
    ) == expected


def test_checkpoint_still_wins_over_a_parked_row():
    """The row's round wins over the checkpoint's — unchanged.

    The DB row is the authority on which round was in flight; the
    checkpoint is the fallback for a row that was never written.  A
    parked row does not change that order.
    """
    assert _resolve_start_round(
        {"round": 2, "verification_status": "waiting_for_quota"},
        {"verification_round": 5},
    ) == (2, True)


def test_checkpoint_alone_still_resumes_its_round():
    """No row, but a checkpoint: the checkpoint names the round."""
    assert _resolve_start_round(
        None, {"verification_round": 5},
    ) == (5, True)


def test_resuming_a_parked_row_keeps_the_round_verdicts(tmp_path):
    """The round number does not move AND the verdicts are not reset.

    R2 has two halves, and the second one is easy to lose: the round
    number is what ``_resolve_start_round`` decides, while the
    verdicts are what the start's ``init_round`` writes over.  A
    resume that keeps the number but wipes the verdicts would relabel
    the round as empty work — the plan would report a round it never
    ran.

    So both halves are pinned here on the real repository: park a row
    that already carries a verdict, resolve the round, re-open THAT
    round, and look at what the row holds afterwards.
    """
    from state_machine.db.connection import open as open_db
    from state_machine.db.schema import migrate
    from state_machine.repositories.verification_repository import (
        VerificationRepository,
    )

    conn = open_db(tmp_path / "state.db")
    try:
        migrate(conn)
        repo = VerificationRepository(conn)
        repo.insert(
            "plan-parked",
            verification_status="running",
            round=2,
            max_rounds=3,
            verdicts=[{"vp_id": "VP-001", "verdict": "fail"}],
        )
        repo.mark_parked("plan-parked")

        parked = repo.current("plan-parked")
        assert parked is not None
        assert parked["verification_status"] == "waiting_for_quota"

        # The start resolves the parked round to itself ...
        next_round, resumed = _resolve_start_round(parked, None)
        assert (next_round, resumed) == (2, True)

        # ... and re-opens THAT round.
        repo.init_round("plan-parked", round_n=next_round, max_rounds=3)

        after = repo.current("plan-parked")
        assert after is not None
        assert after["round"] == 2
        # 2026-12-30: 裁决账本搬到 ``plan_verdict_ledger`` 之后，这一列
        # 不再存历史；这一轮收过的裁决走 ``repo.verdicts()``。
        assert repo.verdicts("plan-parked") == [
            {"vp_id": "VP-001", "verdict": "fail"}
        ]
    finally:
        conn.close()


# ---------------------------------------------------------------------------
# The admission set and the CAS set are the SAME set
# ---------------------------------------------------------------------------
#
# The start endpoint has TWO gates, and they have to agree:
#
#   * the ADMISSION — ``state_authority.admit_stage(...,
#     allowed_source_phases=_source_phases)`` — decides whether the
#     start may happen at all;
#   * the CAS — ``routing.try_mark_phase(plan_id, <the same set>,
#     "verification_running")`` — is the version-checked write that
#     actually moves the row.
#
# Handed different sets, the plan is admitted for a phase the CAS then
# refuses (a 409 that reads like a race), or refused for a phase the
# CAS would have moved.  The endpoint keeps the two in step by hand,
# and the guard below is what says so.
#
# Both sides are read out of the endpoint's OWN source.  A copy in this
# file would be a second list to drift — which is precisely the failure
# this guard exists to catch.  So this file holds NO list of phases:
# every phase it ever names, it reads from the endpoint.
#
# The order of the two sets is part of the contract as well.  The CAS's
# set is spelled out as one expression, so a reordering there is a
# drift even though both sets would still hold the same phases.

_START_SOURCE = inspect.getsource(start_verification)

# How many conditionals the endpoint's two source-phase sets consult.
# The NAMES are read out of the source; only the COUNT is stated here,
# because the count is the contract ("every combination of them has to
# be equal on both sides").
# 2026-12-24: the fifth conditional is ``_reopen_completed`` — the
# closed phases ``completed`` / ``archived`` join both source sets only
# when the request explicitly opts in (see ``tests/unit/
# test_terminal_plan_guards.py``).
_EXPECTED_CONDITIONAL_COUNT = 5

# A phase name that exists nowhere in the endpoint.  It is only ever
# used to build the negative control below — a synthetic marker, not a
# copy of anything the endpoint holds.
_SYNTHETIC_PHASE = "synthetic_phase_that_is_in_no_source_set"


class _Sides(NamedTuple):
    """The two source-phase sets, read out of the endpoint's source.

    ``chain_assignments`` are the assignments that build the set the
    admission is handed; ``cas_argument`` is the expression the CAS is
    handed; ``flags`` are the conditionals both sides consult.
    """

    chain_name: str
    chain_assignments: tuple
    cas_argument: ast.AST
    flags: tuple


def _start_function(tree):
    """The endpoint's own function node, out of a parsed source."""
    for node in ast.walk(tree):
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            if node.name == "start_verification":
                return node
    raise AssertionError(
        "start_verification was not found in the parsed source — this "
        "reader reads the endpoint's own source, so the endpoint has to "
        "be in it"
    )


def _calls_to(func, attr):
    """Every call to ``<something>.<attr>`` inside ``func``, in source order."""
    return sorted(
        (
            node
            for node in ast.walk(func)
            if isinstance(node, ast.Call)
            and isinstance(node.func, ast.Attribute)
            and node.func.attr == attr
        ),
        key=lambda node: node.lineno,
    )


def _conditional_flags(nodes):
    """The names of the conditionals a set of phase expressions consult.

    Ordered by where they appear in the source, so the list is stable.
    """
    found = []
    for node in nodes:
        for inner in ast.walk(node):
            if isinstance(inner, ast.IfExp):
                assert isinstance(inner.test, ast.Name), (
                    "a conditional source phase is expected to be guarded "
                    f"by a name, got {ast.dump(inner.test)}"
                )
                if not any(inner is other for other in found):
                    found.append(inner)
    found.sort(key=lambda node: (node.lineno, node.col_offset))
    names = []
    for inner in found:
        if inner.test.id not in names:
            names.append(inner.test.id)
    return names


def _phase_expression(node, flags):
    """Evaluate a source-phase expression under a set of flag values.

    Three shapes are understood, and they are the three shapes the
    endpoint uses: a tuple of phase names, a concatenation of two phase
    tuples, and a conditional that contributes one phase or none.  A
    shape this reader does not understand is a shape it must refuse to
    guess about — so it fails loudly rather than reading a set that is
    not there.
    """
    if isinstance(node, ast.Tuple):
        phases = []
        for element in node.elts:
            assert (
                isinstance(element, ast.Constant)
                and isinstance(element.value, str)
            ), f"expected a tuple of phase names, got {ast.dump(element)}"
            phases.append(element.value)
        return tuple(phases)
    if isinstance(node, ast.BinOp) and isinstance(node.op, ast.Add):
        return (
            _phase_expression(node.left, flags)
            + _phase_expression(node.right, flags)
        )
    if isinstance(node, ast.IfExp):
        assert isinstance(node.test, ast.Name), (
            "a conditional source phase is expected to be guarded by a "
            f"name, got {ast.dump(node.test)}"
        )
        branch = node.body if flags.get(node.test.id, False) else node.orelse
        return _phase_expression(branch, flags)
    raise AssertionError(
        "this reader does not understand the shape of a source-phase "
        f"expression: {ast.dump(node)}"
    )


def _read_sides(tree):
    """Read BOTH source-phase sets out of the endpoint's own source.

    Nothing here is a list of phases: the base tuple and every
    conditional come from the parsed source, and the two sides are
    compared by evaluating them against the same flag values.
    """
    func = _start_function(tree)

    # --- the CAS side -------------------------------------------------
    cas_calls = _calls_to(func, "try_mark_phase")
    assert len(cas_calls) == 1, (
        "expected exactly one try_mark_phase call in start_verification, "
        f"found {len(cas_calls)} — the CAS's source-phase set has to be "
        "unambiguous for this guard to read it"
    )
    cas_call = cas_calls[0]
    assert len(cas_call.args) >= 3, (
        "the routing CAS is expected to be called with (plan_id, "
        f"source_phases, new_phase); got {len(cas_call.args)} positional "
        "arguments"
    )
    target = cas_call.args[2]
    assert (
        isinstance(target, ast.Constant)
        and target.value == "verification_running"
    ), (
        "the CAS in start_verification is expected to move the row to "
        "'verification_running'; the call this file reads moves it to "
        f"{ast.dump(target)}"
    )

    # --- the admission side -------------------------------------------
    admission_calls = _calls_to(func, "admit_stage")
    assert len(admission_calls) >= 2, (
        "the start endpoint is expected to admit through at least two "
        f"admit_stage call sites, found {len(admission_calls)}"
    )
    handed = []
    for call in admission_calls:
        keywords = {keyword.arg: keyword.value for keyword in call.keywords}
        assert "allowed_source_phases" in keywords, (
            "an admit_stage call site does not hand over "
            "allowed_source_phases at all"
        )
        handed.append(keywords["allowed_source_phases"])
    for value in handed:
        assert isinstance(value, ast.Name), (
            "the admission is expected to hand over the NAME of the "
            "source-phase chain, not an inline expression: "
            f"{ast.dump(value)}"
        )
    for value in handed[1:]:
        assert value.id == handed[0].id, (
            "every admit_stage call site has to hand over the SAME "
            "source-phase chain; one of them hands over "
            f"{value.id!r} instead of {handed[0].id!r}"
        )
    chain_name = handed[0].id

    chain_assignments = tuple(
        sorted(
            (
                node
                for node in ast.walk(func)
                if isinstance(node, ast.Assign)
                and len(node.targets) == 1
                and isinstance(node.targets[0], ast.Name)
                and node.targets[0].id == chain_name
            ),
            key=lambda node: node.lineno,
        )
    )
    assert len(chain_assignments) >= 2, (
        f"the source-phase chain {chain_name!r} is expected to be a base "
        "tuple plus at least one conditional append; found "
        f"{len(chain_assignments)} assignments to it"
    )

    # --- the conditionals the two sides consult ------------------------
    admission_flags = _conditional_flags(chain_assignments[1:])
    cas_flags = _conditional_flags((cas_call.args[1],))
    assert set(admission_flags) == set(cas_flags), (
        "the admission and the CAS consult different conditionals: "
        f"{sorted(set(admission_flags) ^ set(cas_flags))}"
    )
    flags = tuple(admission_flags)
    assert len(flags) == _EXPECTED_CONDITIONAL_COUNT, (
        "the endpoint's source-phase sets are expected to consult "
        f"{_EXPECTED_CONDITIONAL_COUNT} conditionals, found "
        f"{len(flags)}: {list(flags)}"
    )

    return _Sides(
        chain_name=chain_name,
        chain_assignments=chain_assignments,
        cas_argument=cas_call.args[1],
        flags=flags,
    )


def _admission_phases(sides, flags):
    """The source-phase set the admission is handed, under ``flags``."""
    chain = sides.chain_assignments
    phases = _phase_expression(chain[0].value, flags)
    for assignment in chain[1:]:
        value = assignment.value
        assert isinstance(value, ast.BinOp) and isinstance(value.op, ast.Add), (
            "the source-phase chain is expected to append with '+', got "
            f"{ast.dump(value)}"
        )
        assert (
            isinstance(value.left, ast.Name)
            and value.left.id == sides.chain_name
        ), (
            "the source-phase chain is expected to append to itself, got "
            f"{ast.dump(value.left)}"
        )
        phases = phases + _phase_expression(value.right, flags)
    return phases


def _cas_phases(sides, flags):
    """The source-phase set the routing CAS is handed, under ``flags``."""
    return _phase_expression(sides.cas_argument, flags)


def _phases_agree(admission, cas):
    """Do the two sides name the same phases, in the same order?

    The order is part of the contract: the CAS's set is spelled out as
    one expression, so a reordering there is a drift even though both
    sets would still hold the same phases.
    """
    if set(admission) != set(cas):
        return False
    return list(admission) == list(cas)


def _flag_combination(index, flags):
    """The ``index``-th combination of the endpoint's conditionals."""
    combinations = list(itertools.product((False, True), repeat=len(flags)))
    return dict(zip(flags, combinations[index % len(combinations)]))


def _combination_id(index):
    """A readable id for a combination — the conditionals that are on."""
    try:
        sides = _read_sides(ast.parse(_START_SOURCE))
    except Exception:  # noqa: BLE001 — an id must never break collection
        return str(index)
    flags = _flag_combination(index, sides.flags)
    on = [name.lstrip("_") for name, value in flags.items() if value]
    return "-".join(on) if on else "none"


def test_the_cas_hands_over_one_set_and_moves_to_verification_running():
    """The CAS this guard reads is the one the endpoint actually makes.

    One call site, and it moves the row to ``verification_running`` —
    the phase the admission admits towards.  A second call site, or a
    CAS that moved the row somewhere else, would leave this file
    reading a set that is not the one that decides anything.
    """
    func = _start_function(ast.parse(_START_SOURCE))
    calls = _calls_to(func, "try_mark_phase")
    assert len(calls) == 1, (
        "expected exactly one try_mark_phase call in start_verification, "
        f"found {len(calls)} — the CAS's source-phase set has to be "
        "unambiguous for this guard to read it"
    )
    call = calls[0]
    assert len(call.args) >= 3, (
        "the routing CAS is expected to be called with (plan_id, "
        f"source_phases, new_phase); got {len(call.args)} positional "
        "arguments"
    )
    target = call.args[2]
    assert (
        isinstance(target, ast.Constant)
        and target.value == "verification_running"
    ), (
        "the CAS in start_verification is expected to move the row to "
        "'verification_running'; the call this file reads moves it to "
        f"{ast.dump(target)}"
    )


def test_every_admission_call_site_hands_over_the_same_source_phase_chain():
    """Both admission call sites hand over one and the same chain.

    The start admits twice: once for a plan that already has a routing
    row, and once more for a plan that only had the legacy state file
    and had a row created for it.  If one of the two handed over a
    different set, the second attempt would admit a plan the first
    refused — and this guard would be reading a chain that nobody is
    actually given.
    """
    func = _start_function(ast.parse(_START_SOURCE))
    calls = _calls_to(func, "admit_stage")
    assert len(calls) >= 2, (
        "the start endpoint is expected to admit through at least two "
        f"admit_stage call sites, found {len(calls)}"
    )

    handed = []
    for call in calls:
        keywords = {keyword.arg: keyword.value for keyword in call.keywords}
        assert "allowed_source_phases" in keywords
        handed.append(keywords["allowed_source_phases"])

    for value in handed:
        assert isinstance(value, ast.Name), (
            "an admission call site hands over an inline expression "
            "instead of the source-phase chain: "
            f"{ast.dump(value)}"
        )
    assert len({value.id for value in handed}) == 1, (
        "the admission call sites hand over different source-phase "
        "chains: "
        f"{sorted({value.id for value in handed})}"
    )


@pytest.mark.parametrize(
    "combination",
    range(2 ** _EXPECTED_CONDITIONAL_COUNT),
    ids=_combination_id,
)
def test_the_admission_and_the_cas_are_handed_the_same_source_phases(
    combination,
):
    """The two gates of the start endpoint agree, in every situation.

    The admission asks "may a start begin from this phase?" and the CAS
    asks "may the row move from this phase?".  They are two gates in
    front of the same start, so the phase list they are handed has to
    be the same list — for every combination of the conditionals the
    endpoint consults, not just for the common one.

    Both sides are read out of the endpoint's own source, so this test
    compares the endpoint with ITSELF: it can only go red when the
    endpoint's two sides have drifted apart.
    """
    sides = _read_sides(ast.parse(_START_SOURCE))
    flags = _flag_combination(combination, sides.flags)

    admission = _admission_phases(sides, flags)
    cas = _cas_phases(sides, flags)

    assert _phases_agree(admission, cas), (
        "the admission and the routing CAS were handed different "
        f"source-phase sets for {flags}: "
        f"admission={list(admission)} cas={list(cas)}"
    )


def _source_without_admission_phase(tree, phase):
    """A copy of the endpoint's source with ``phase`` dropped from the
    admission side.

    The CAS side is left alone — that is the point: the copy is what a
    one-sided edit would look like.
    """
    mutated = copy.deepcopy(tree)
    sides = _read_sides(mutated)
    for assignment in sides.chain_assignments[1:]:
        conditional = assignment.value.right
        if not isinstance(conditional, ast.IfExp):
            continue
        body = conditional.body
        if not isinstance(body, ast.Tuple):
            continue
        kept = [
            element
            for element in body.elts
            if not (
                isinstance(element, ast.Constant) and element.value == phase
            )
        ]
        if len(kept) != len(body.elts):
            conditional.body = ast.Tuple(elts=kept, ctx=ast.Load())
            return ast.unparse(mutated)
    raise AssertionError(
        f"the admission side does not contribute {phase!r} — the negative "
        "control could not be built"
    )


def _source_with_extra_admission_phase(tree, phase):
    """A copy of the endpoint's source with one phase ADDED to the
    admission side."""
    mutated = copy.deepcopy(tree)
    sides = _read_sides(mutated)
    base = sides.chain_assignments[0].value
    assert isinstance(base, ast.Tuple), (
        "the source-phase chain is expected to start with a tuple, got "
        f"{ast.dump(base)}"
    )
    base.elts.append(ast.Constant(value=phase))
    return ast.unparse(mutated)


def test_the_guard_catches_an_admission_side_that_lost_a_phase():
    """The guard is not vacuous: it goes red when the admission drifts.

    A source copy whose admission side no longer contributes one of the
    phases — the drift this guard exists to catch — has to be judged
    UNEQUAL by the very same decision the guard above makes.  Without
    this, a guard that compared nothing would still read green.
    """
    original = _read_sides(ast.parse(_START_SOURCE))
    flags = {name: True for name in original.flags}
    assert _phases_agree(
        _admission_phases(original, flags), _cas_phases(original, flags)
    ), "the endpoint's two sides do not agree to begin with"

    mutated = _read_sides(
        ast.parse(_source_without_admission_phase(
            ast.parse(_START_SOURCE), "queued",
        ))
    )
    admission = _admission_phases(mutated, flags)
    cas = _cas_phases(mutated, flags)

    assert not _phases_agree(admission, cas), (
        "the guard did not notice that the admission side lost 'queued' "
        "— the guard is blind to admission-side drift"
    )
    assert "queued" in cas
    assert "queued" not in admission


def test_the_guard_catches_an_admission_side_that_gained_a_phase():
    """The guard also goes red when the admission gains a phase.

    The other direction of the drift: a phase the CAS does not accept
    sneaks into the admission, so the plan is admitted for a phase the
    CAS then refuses.  Same decision function, opposite direction.
    """
    original = _read_sides(ast.parse(_START_SOURCE))
    flags = {name: True for name in original.flags}
    assert _phases_agree(
        _admission_phases(original, flags), _cas_phases(original, flags)
    ), "the endpoint's two sides do not agree to begin with"

    mutated = _read_sides(
        ast.parse(_source_with_extra_admission_phase(
            ast.parse(_START_SOURCE), _SYNTHETIC_PHASE,
        ))
    )
    admission = _admission_phases(mutated, flags)
    cas = _cas_phases(mutated, flags)

    assert not _phases_agree(admission, cas), (
        "the guard did not notice that the admission side gained "
        f"{_SYNTHETIC_PHASE!r} — the guard is blind to admission-side "
        "drift"
    )
    assert _SYNTHETIC_PHASE in admission
    assert _SYNTHETIC_PHASE not in cas
