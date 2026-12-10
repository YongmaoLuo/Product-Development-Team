"""Bounded micro-benchmarks for the resolver and the refiner's post-processing.

What this pins
--------------
Two pieces of the dependency-graph convergence sit on the hot path of every
refinement round, and both are pure enough to be measured:

  1. :func:`framework.task_graph.resolve` — the one prefix-aware resolver.
     Every ``depends_on`` entry of every task goes through it, so its cost
     is paid once per edge, per round.
  2. the refiner's model-free post-processing — ``_merge_refiner_delta``,
     ``_finalize_candidate`` and ``_fold_serialization`` — the three steps
     that turn the model's reply into the list the plan ends up with.  No
     model is involved here: the reply is given, so what is measured is the
     work the plan pays on every round, whatever the model said.

Why budgets at all
------------------
Both are candidates for the failure mode that is hardest to notice: a pure
function that quietly turns into O(n²) as the plan grows.  The symptom is
not a crash — it is a plan that stopped finishing, and it arrives long
after the change that caused it.  A budget is the alarm.

The budgets are deliberately generous
-------------------------------------
Every ceiling below is orders of magnitude above what the work actually
costs on this tree (milliseconds against budgets of hundreds of
milliseconds), because a wall-clock assertion on a shared runner measures
the runner as much as the code.  The budgets exist to catch a shape change
— "this used to be linear and now it is quadratic" — not to catch a
machine that is busy.

What is deliberately NOT asserted
---------------------------------
* **No absolute-value comparison.**  Nothing here compares a measured
  duration against a recorded one, because a recorded duration is a
  statement about the machine that recorded it.  Every timing assertion
  is of the form "elapsed < a generous ceiling".
* **No printing.**  The measurements are asserted, not reported: this file
  prints nothing, so the lane log carries verdicts rather than numbers.
* **No timestamped parameterisation.**  A ``parametrize`` whose ids come
  from the clock makes two xdist workers that import the module in
  different seconds collect different case ids, and xdist then aborts the
  whole run with "Different tests were collected between gw2 and gw14".
  There is no ``parametrize`` in this file at all, so the hazard cannot
  arise.

The three cases
---------------
P1  10 000 resolutions of one dependency against a fixed 49-id plan stay
    under 0.5 s.
P2  one post-processing round over 49 rows stays under 200 ms.
P3  1 000 repetitions produce identical results every time — the round
    keeps no state, and the fold happens once.

Serial by construction
----------------------
Every test in this file carries the ``perf`` marker.  CI runs the ``perf``
marker in the serial lane (``-m "time_sensitive or perf"``, no ``-n 8``):
a wall-clock assertion measured beside seven other workers is a
measurement of the workers, not of the code.  The default lanes exclude
``perf`` explicitly (``not e2e and not integration and not time_sensitive
and not perf``), which is what keeps these cases out of the parallel
shards.  The two timed cases additionally skip themselves when they detect
that they are running under xdist: that is not a claim that xdist is
always wrong for a wall-clock assertion, it is the refusal to produce a
number that does not mean what it says.
"""

from __future__ import annotations

import copy
import os
import sys
import time
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional

import pytest

# Make the backend modules importable when pytest is launched from the
# project root or from ``backend/``.  The repository root is needed as
# well: ``framework/__init__.py`` pulls in modules that import
# ``backend.framework.prompts`` by their package path.
BACKEND_DIR = Path(__file__).resolve().parents[2]
REPO_ROOT = BACKEND_DIR.parent
for _entry in (BACKEND_DIR, REPO_ROOT):
    if str(_entry) not in sys.path:
        sys.path.insert(0, str(_entry))

from framework.task_graph import resolve  # noqa: E402
from refiner import TaskRefiner  # noqa: E402
from tests import _host_load  # noqa: E402

# All tests in this file are perf tests.  ``pytestmark`` applies the
# marker in one place so the individual tests do not have to decorate
# themselves; see the module docstring for why the marker is the whole of
# the serial-lane contract.
pytestmark = pytest.mark.perf


# =============================================================================
# The serial-run guard
# =============================================================================

#: ``PYTEST_XDIST_WORKER`` is set by pytest-xdist in every worker and is
#: absent when the run is not distributed.
_XDIST_WORKER = os.environ.get("PYTEST_XDIST_WORKER") or ""

requires_serial = pytest.mark.skipif(
    bool(_XDIST_WORKER),
    reason=(
        "a wall-clock budget measured beside other xdist workers is a "
        f"measurement of the workers; this run is distributed ({_XDIST_WORKER})"
    ),
)


# =============================================================================
# The host-load gate
# =============================================================================
#
# A wall-clock budget measured on a host that is already carrying someone
# else's work is a measurement of the machine, not of the code under test.
# The question "is this host too loaded to measure on?" is therefore asked
# before the budget is asserted -- and it is asked the same way everywhere,
# because a decision that is made twice is a decision that drifts.
#
# The decision lives in one place: ``backend/tests/_host_load.py``.  One
# limit, one message format, one place to change them.  On CI the gate
# stands down: a hosted runner's load is not the runner's own doing, and a
# lane that quietly skipped would report green while asserting nothing.


def _skip_if_host_too_busy() -> None:
    """Skip this case when the host is too loaded to measure a budget on.

    The budget itself is not weakened: it is asserted at exactly the value
    it always had, wherever the host is measurable.
    """
    reason = _host_load.skip_reason()
    if reason is not None:
        pytest.skip(reason)


# =============================================================================
# The plan this file measures against
# =============================================================================

#: The ids of the plan under measurement: ``"1".."49"``, 49 of them.
#:
#: The set is fixed rather than derived from a fixture so that the two
#: timed cases measure the same shape every time they run, and so that
#: the number the budgets are stated against is visible in one place.
TASK_IDS = frozenset(str(index) for index in range(1, 50))

#: The dependency P1 resolves: an id that exists and was not superseded,
#: so the resolver decides it by itself.
RESOLVED_DEP_ID = "15"

#: The id of the row the post-processing round changes.
ROUND_TASK_ID = "49"

#: The timestamp the plan's rows carry.  The model's reply does not know
#: it, and ``_finalize_candidate`` puts it back — a write that the timed
#: round really performs.
UPDATED_TIME = "2026-12-10T00:00:00Z"


# =============================================================================
# The budgets
# =============================================================================

#: How many resolutions P1 performs.
RESOLVE_CALLS = 10_000

#: The ceiling for those resolutions, in seconds.
RESOLVE_BUDGET_SECONDS = 0.5

#: The ceiling for one post-processing round over the 49 rows, in seconds.
PIPELINE_BUDGET_SECONDS = 0.2

#: How many times P3 repeats the round.
REPEAT_COUNT = 1_000

#: How many times each timed measurement is repeated; the fastest wins.
#:
#: The fastest run is the one that met the least interference from the
#: rest of the machine; taking the minimum removes scheduler noise without
#: flattering the code, because the code still has to do the whole job
#: once.  The whole set costs well under a second.
MEASURE_REPEATS = 5


# =============================================================================
# The synthetic plan
# =============================================================================


def _task_rows() -> List[Dict[str, Any]]:
    """The 49 rows of the plan: a chain, each row waiting for the one before.

    The shape is the one a plan really has — every row carries a title, a
    status, a timestamp and at least one dependency — because the timed
    round reads all of them.
    """
    rows: List[Dict[str, Any]] = []
    for index in range(1, 50):
        rows.append(
            {
                "id": str(index),
                "title": f"task {index}",
                "status": "pending",
                "depends_on": [str(index - 1)] if index > 1 else [],
                "updated_time": UPDATED_TIME,
            }
        )
    return rows


def _reply_rows() -> List[Dict[str, Any]]:
    """The model's reply: a delta — one row came back, reworded.

    The delta shape is the one that costs: the merge walks the whole list
    and deep-copies the rows the round did not touch.  A full-table echo
    would short-circuit before any of that work.
    """
    return [
        {
            "id": ROUND_TASK_ID,
            "title": f"task {ROUND_TASK_ID}, reworded",
            "status": "pending",
            "depends_on": [str(int(ROUND_TASK_ID) - 1)],
        }
    ]


def _post_process(
    refiner: TaskRefiner,
    plan: Optional[List[Dict[str, Any]]] = None,
) -> List[Dict[str, Any]]:
    """One model-free post-processing round over the 49 rows.

    The three steps are the ones ``refine()`` runs, in the order it runs
    them: the reply is merged back into the full list, the candidate is
    finalized (the metadata the model does not know is put back), and the
    audit's serialization patch is folded onto the final list.

    The necessity is empty, so the fold has no patch to write — the
    empty patch is the identity, and the round's cost is the merge and
    the finalize.  The fold's own write path is pinned by
    ``backend/tests/test_refiner_fold_once.py``; what this file measures
    is that having it in the round does not cost anything unbounded.

    Args:
        refiner: The refiner whose steps are measured.
        plan: The plan the round is run on.  Defaults to a fresh copy of
            the 49 rows; a caller that wants to watch the plan for
            writes passes its own.

    Returns:
        The list the round ends up with.
    """
    old_tasks = _task_rows() if plan is None else plan
    returned = _reply_rows()
    merged = refiner._merge_refiner_delta(old_tasks, returned, ROUND_TASK_ID)
    finalized = refiner._finalize_candidate(old_tasks, merged, ROUND_TASK_ID)
    folded_ids = {str(row["id"]) for row in returned}
    return TaskRefiner._fold_serialization(finalized, {}, folded_ids)


def _fastest_seconds(work: Callable[[], Any]) -> float:
    """Run ``work`` a few times and return the fastest run's duration.

    :param work: The call to measure.  It must do the whole job — the
        point of the measurement is what the production code does, not a
        partial slice of it.
    :return: The fastest run's duration, in seconds.
    """
    best: Optional[float] = None
    for _ in range(MEASURE_REPEATS):
        start = time.perf_counter()
        work()
        elapsed = time.perf_counter() - start
        if best is None or elapsed < best:
            best = elapsed
    assert best is not None  # MEASURE_REPEATS is at least 1
    return best


# =============================================================================
# 1. the resolver
# =============================================================================


@requires_serial
def test_p1_ten_thousand_resolves_under_half_second():
    """10 000 resolutions of one dependency stay under half a second.

    The resolver is called once per dependency edge, per round, so its
    per-call cost is paid by every plan that has a dependency graph.
    """
    _skip_if_host_too_busy()

    def resolve_ten_thousand() -> None:
        for _ in range(RESOLVE_CALLS):
            resolve(RESOLVED_DEP_ID, TASK_IDS, set())

    elapsed = _fastest_seconds(resolve_ten_thousand)

    assert elapsed < RESOLVE_BUDGET_SECONDS, (
        f"{RESOLVE_CALLS} resolutions against {len(TASK_IDS)} ids took "
        f"{elapsed:.3f} s (budget {RESOLVE_BUDGET_SECONDS} s)"
    )


# =============================================================================
# 2. the model-free post-processing round
# =============================================================================


@requires_serial
def test_p2_post_pipeline_under_200ms():
    """One post-processing round over 49 rows stays under 200 ms.

    The round is the refiner's own work — merge, finalize, fold — with the
    model's reply already in hand.  It runs on every round of every plan,
    so its cost is a cost the plan pays whether or not the model was
    helpful.
    """
    _skip_if_host_too_busy()

    refiner = TaskRefiner(coding_tool=None)

    elapsed = _fastest_seconds(lambda: _post_process(refiner))

    assert elapsed < PIPELINE_BUDGET_SECONDS, (
        f"one post-processing round over {len(TASK_IDS)} rows took "
        f"{elapsed * 1000.0:.1f} ms "
        f"(budget {PIPELINE_BUDGET_SECONDS * 1000.0:.0f} ms)"
    )


# =============================================================================
# 3. the round keeps no state
# =============================================================================


def test_p3_thousand_repeats_are_identical():
    """1 000 repetitions produce identical results every time.

    The fold happens once, on the final list: a round that carried state
    over would compose its own writes — the audit's patch landing twice,
    or a second copy of the dependency graph.  So the same plan, put
    through the same round a thousand times, has to come out the same
    thousand times, and the plan it was given has to come out untouched.
    """
    refiner = TaskRefiner(coding_tool=None)

    first = _post_process(refiner)
    for repeat in range(1, REPEAT_COUNT):
        again = _post_process(refiner)
        assert again == first, (
            f"repetition {repeat + 1} of the post-processing differs from the "
            "first one — the round carries state it must not carry"
        )

    # The resolver is pure in the same way: the same question gets the
    # same answer, every time.
    first_resolution = resolve(RESOLVED_DEP_ID, TASK_IDS, set())
    for repeat in range(1, REPEAT_COUNT):
        assert resolve(RESOLVED_DEP_ID, TASK_IDS, set()) == first_resolution, (
            f"repetition {repeat + 1} of the resolver differs from the first "
            "one — the resolver is not pure"
        )

    # And the plan the round was given is not written to: the round's
    # output is a new list, and the input list is still the input — down
    # to the dependency lists inside it.
    plan = _task_rows()
    before = copy.deepcopy(plan)
    _post_process(refiner, plan)
    assert plan == before, "the round wrote on the plan it was given"
