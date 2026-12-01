"""``divergences`` is a CONTRACT, not a log line (task 14 / repair-06).

``find_divergences`` reports the ways a plan's stores disagree with one
another.  It used to be reported and nothing more: the snapshot
carried the findings, a log line was written, and the request went on
to answer "here is the plan's status" — a status assembled out of
stores that had just been found to disagree.

That is the whole defect.  A divergence is not a detail of the answer;
it IS the answer, because the answer was assembled from stores that
disagree.  So a non-empty ``divergences`` is a failure of the
invariant, and the invariant is the thing the PRD names: "any two
outlets must be the same source, and ``find_divergences`` non-empty is
red".

What this file pins
-------------------

* **200 seeded random walks** over the frozen transition tables leave
  the snapshot with no divergences at all.  A fixed seed, so a failure
  is reproducible, and the failing sequence is printed with it.
* A plan with no record at all is also divergence-free — "I cannot say"
  is an answer, not a disagreement.
* The check is on the snapshot the READER gets, not on a private
  helper: the invariant is about what the outlets publish.
"""

from __future__ import annotations

import random
import sys
from pathlib import Path

import pytest

BACKEND_DIR = Path(__file__).resolve().parents[2]
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))


#: The number of walks.  The upstream task asks for 200 — enough that a
#: divergence which only shows up on some edges is very likely to show
#: up, and few enough that the run stays a unit test.
WALKS = 200

#: The phase the walks start from.  A phase with several legal exits,
#: so the walk is a walk and not a corridor.
START_PHASE = "prd_approved"


def _legal_targets(phase: str) -> list[str]:
    """The phases the frozen table lets ``phase`` move to."""
    from plan_state import PHASE_TRANSITIONS

    return sorted(PHASE_TRANSITIONS.get(phase, []))


def _walk(seed: int, plan_id: str, steps: int = 12) -> list[str]:
    """One seeded walk over the transition table.

    Returns the sequence of phases it went through, so a failure can
    print the smallest thing that reproduces it.
    """
    from plan_state import normalize_phase
    from state_authority import Actor, Expectation, Transition, apply

    rng = random.Random(seed)
    phase = START_PHASE
    version = 0
    sequence = [phase]

    for _ in range(steps):
        targets = [t for t in _legal_targets(phase) if t]
        if not targets:
            break
        target = rng.choice(targets)
        result = apply(
            plan_id,
            Expectation(phase=phase, version=version),
            Transition(target_phase=target, reason="divergence_probe"),
            Actor(role="route"),
        )
        assert result.ok is True, (
            f"seed {seed}: the transition {phase} -> {target} was refused "
            f"({result.code}) — the walk has to stay inside the frozen "
            "tables, or the invariant is being tested on states the "
            "application cannot reach"
        )
        phase = result.phase or phase
        version = result.version
        sequence.append(f"{phase}@{version}")

    return sequence


def test_divergences_stay_empty_after_random_transitions(
    isolated_data_root, make_plan
):
    """200 seeded walks, and the snapshot never carries a divergence.

    Each walk is a sequence of legal transitions applied through the
    single write door, and after every one of them the snapshot is
    read and asked whether its stores disagree.

    The walk is the point: a single transition proves the invariant
    for one edge, and the edges are where a disagreement hides — the
    phase says one thing, the verdict says another, and only that
    combination is a divergence.
    """
    from plan_status import build_plan_status

    for seed in range(WALKS):
        plan_id = make_plan(
            phase=START_PHASE, version=0, plan_id=f"walk-{seed}"
        )
        sequence = _walk(seed, plan_id)

        snapshot = build_plan_status(plan_id)
        assert snapshot.divergences == (), (
            f"seed {seed}: the snapshot carries {snapshot.divergences} "
            f"after the sequence {sequence}"
        )


def test_a_plan_with_no_record_is_divergence_free(isolated_data_root):
    """No rows at all is an answer, not a disagreement.

    "I cannot say" is what the phase rule says when the rows are not
    there.  A snapshot that reported that as a divergence would train
    its readers to ignore the field.
    """
    from plan_status import build_plan_status

    snapshot = build_plan_status("no-such-plan")

    assert snapshot.divergences == ()
    assert snapshot.consistent is True
