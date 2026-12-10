"""
Performance Baseline Tests for repository / scheduler / refiner / watchdog
=========================================================================

Four wall-clock / memory gates that pin the production performance
contract of the four auxiliary services that the autonomous-coding
executor relies on between verification rounds:

1. ``test_repo_update_status_wall_time_under_2s`` — 200 sequential
   ``TaskRepository.update_status`` calls on a 200-task ``tasks.json``
   must finish in < 2s. The repository is the single read/write path
   for ``tasks.json`` (architecture decision point 2); every status
   advance the dispatcher emits flows through it. The 2s ceiling is
   the per-round "smoke budget" the bridge UI uses to decide "is this
   round taking too long?" — a regression that turns the per-write
   critical section into O(n²) (re-reads the whole file on every
   write without the in-process lock) would blow past 2s on 200
   rows.

2. ``test_scheduler_build_layers_wall_time_under_2s`` — Kahn's
   algorithm in :func:`base_executor._build_layers` partitions a 500-
   item diamond DAG into layers in < 2s. The scheduler is invoked
   once per round by the executor; a regression that re-scans the
   in-degree map linearly per iteration (rather than per layer)
   would push the wall time past 2s on the 500-item workload.

3. ``test_refiner_resolver_wall_time_under_1s`` — the canonical
   resolver :func:`framework.task_graph.resolve` expands 40 parent
   references over a 200-task plan in < 1s. The resolver is the one
   place that reads a ``depends_on`` edge (architecture decision
   point 1: dependencies are resolved, never rewritten), and every
   scheduling round resolves every edge of every task, so its budget
   has to stay tight enough that a future plan with more parent
   references does not regress into a per-second tail.

4. ``test_watchdog_compute_progress_token_wall_time_under_1s`` —
   :func:`compute_progress_token` digests a 1000-row snapshot in
   < 1s. The watchdog re-reads ``tasks.json`` and digests the
   progress token on every poll; a regression that switches the
   digest from sha256-over-strings to something quadratic (e.g.
   nested string concatenation) would push the wall time past 1s
   on 1000 rows.

Marker isolation
----------------
All tests in this file carry the ``perf`` marker. The
``pytest.ini`` registers ``perf`` as a real marker; CI can gate
on the default suite and run the perf tests in a separate job
(or nightly) without blocking PRs. The marker does NOT remove
these tests from the default collection — the ``--strict-markers``
flag in pytest.ini just means an unknown marker is a fatal
error, not that ``perf`` is auto-skipped.

Environment
-----------
No env vars are required: the four components under test are pure
in-process Python with no I/O beyond the temporary ``tasks.json``
that the repository test writes under ``tmp_path``. The watchdog
progress-token test is also pure (no file I/O — just sha256 of
the input rows). The total wall time across all four tests is
well under 30s in the worst case.

Why a separate module
---------------------
The verification perf tests live in
``tests/perf/test_perf_verification.py``; this module covers the
other four hot-path services that did not have a perf baseline
until now. Adding a new test file (rather than appending to the
verification one) keeps the file-size noise under the pytest
``--collect-only`` budget.
"""

from __future__ import annotations

import hashlib
import json
import sys
import time
from pathlib import Path

import pytest

# Make `task_repository`, `base_executor`, `refiner`, `watchdog`
# importable when pytest is launched from either the project root
# or the ``backend/`` directory. Mirrors the pattern in
# ``tests/perf/test_perf_verification.py``.
_PROJECT_ROOT = Path(__file__).resolve().parent.parent.parent.parent
if str(_PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(_PROJECT_ROOT))

# ``backend/`` -- the shared host-load gate lives in ``backend/tests/``,
# so the backend directory has to be importable from here.
_BACKEND_DIR = Path(__file__).resolve().parents[2]
if str(_BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(_BACKEND_DIR))

from base_executor import _build_layers  # noqa: E402
from framework import task_graph  # noqa: E402
from task_repository import TaskRepository  # noqa: E402
from tests import _host_load  # noqa: E402
from watchdog import compute_progress_token  # noqa: E402


# =============================================================================
# Module-level markers
# =============================================================================

# All tests in this file are perf tests. pytestmark applies the
# marker in one place so individual tests don't have to decorate
# themselves. CI can opt in / out by selecting the marker.
pytestmark = pytest.mark.perf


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
# Helpers
# =============================================================================


def _make_tasks_envelope(n_rows: int) -> dict:
    """Build a synthetic ``tasks.json`` envelope with ``n_rows`` rows.

    Each row carries the minimum fields
    :class:`TaskRepository` writes through (``status``,
    ``commit_sha``) plus an ``id`` and an optional ``depends_on``
    (the refiner test reuses this envelope after appending extra
    ref-bearing rows).
    """
    return {
        "requirement": "perf-baseline",
        "stop_reason": None,
        "reason_detail": None,
        "tasks": [
            {
                "id": str(i),
                "title": f"task {i}",
                "description": f"perf baseline task {i}",
                "test_command": "echo perf",
                "status": "pending",
                "commit_sha": "",
                "attempt": 0,
                "depends_on": [],
            }
            for i in range(n_rows)
        ],
    }


def _write_envelope(tasks_file: Path, envelope: dict) -> None:
    """Atomically write ``envelope`` as JSON to ``tasks_file``."""
    tasks_file.write_text(
        json.dumps(envelope, indent=2, ensure_ascii=False),
        encoding="utf-8",
    )


def _make_diamond_layers(n: int) -> list[dict]:
    """Build a diamond DAG: ``0 -> 1..n -> n+1``.

    The result is a 3-layer shape::

        layer[0] : [{id: "0"}]
        layer[1] : [{id: "1"}, ..., {id: "n"}]
        layer[2] : [{id: "n+1"}]

    Used by the scheduler test to assert Kahn's algorithm completes
    in O(n + e) rather than O(n²).
    """
    items: list[dict] = [{"id": "0", "depends_on": []}]
    for i in range(1, n + 1):
        items.append({"id": str(i), "depends_on": ["0"]})
    items.append({"id": str(n + 1), "depends_on": [str(i) for i in range(1, n + 1)]})
    return items


# =============================================================================
# 1. TaskRepository.update_status — wall time < 2s for 200 updates
# =============================================================================


def test_repo_update_status_wall_time_under_2s(tmp_path):
    """200 sequential ``TaskRepository.update_status`` calls on a
    200-row ``tasks.json`` must finish in < 2s.

    The repository is the single read/write path for ``tasks.json``
    (architecture decision point 2). Every status advance the
    dispatcher emits flows through it. The 2s ceiling is the
    per-round "smoke budget" the bridge UI uses to decide "is this
    round taking too long?" — a regression that turns the per-write
    critical section into O(n²) (re-reads the whole file on every
    write without the in-process lock) would blow past 2s on 200
    rows.

    Concretely:

      * Each update reads ``tasks.json`` (200 rows) under
        :attr:`TaskRepository._lock`, mutates one row, and writes
        the envelope back via tempfile + ``os.replace``.
      * Wall time budget: 200 × 10ms = 2s. A real regression that
        loses the lock or re-reads the file O(n) times per write
        would push the wall time past 30s on this workload.
    """

    _skip_if_host_too_busy()

    n_rows = 200
    tasks_file = tmp_path / "tasks.json"
    _write_envelope(tasks_file, _make_tasks_envelope(n_rows))
    repo = TaskRepository(tasks_file)

    start = time.monotonic()
    for i in range(n_rows):
        expected_version = repo.get_version(str(i))
        repo.update_status(
            task_id=str(i),
            fields={"status": "in_progress", "attempt": 1},
            expected_version=expected_version,
        )
    wall_time = time.monotonic() - start

    # 1. Every row landed in the right state.
    # 2026-09-13 port (task #3.8): runtime state no longer writes
    # through to tasks.json — ``TaskRepository.update_status`` is a
    # legacy shim forwarding to ``PlanTaskRepository.update_task``
    # (SQLite ``plan_tasks`` rows, hermetic DB via PDT_STATE_DB_PATH).
    # The on-disk envelope stays static-only; assert on the DB rows.
    import os
    from state_machine.db.connection import open as _open_db
    from state_machine.repositories.plan_task_repository import (
        PlanTaskRepository,
    )

    # 2026-09-23: this used to fall back to the repository's own
    # ``state.db`` when ``PDT_STATE_DB_PATH`` was unset, and on
    # 2026-09-13 that fallback ran: 200 ``plan_tasks`` rows were
    # written into the operator's live database under a plan id taken
    # from pytest's ``tmp_path``. A test must never reach the live
    # database, so the fallback is gone and a missing redirect is a
    # failure rather than a silent promotion to production.
    # ``state_machine.db.connection.open`` now refuses the real path
    # under pytest as well, so this assert is the loud first line of a
    # defence that has a second one behind it.
    db_env = os.environ.get("PDT_STATE_DB_PATH")
    assert db_env, (
        "PDT_STATE_DB_PATH is not set — this test would have written to the "
        "operator's real state.db. It is set by tests/conftest.py; if you are "
        "running this file outside that tree, point it at a throwaway file."
    )
    conn = _open_db(db_env)
    try:
        rows = PlanTaskRepository(conn).load_all(tasks_file.parent.name)
    finally:
        conn.close()
    statuses = [row.get("status") for row in rows.values()]
    assert len(statuses) == n_rows, (
        f"expected {n_rows} plan_tasks rows, got {len(statuses)}"
    )
    assert all(s == "in_progress" for s in statuses), (
        f"expected all 200 rows to be in_progress, "
        f"got {statuses[:10]}..."
    )

    # 2. Wall time is the perf smoke budget.
    assert wall_time < 2.0, (
        f"expected 200 sequential update_status calls to finish in < 2s, "
        f"got {wall_time:.2f}s — the repository is doing O(n) work per "
        f"write (should be O(1) per write thanks to the in-process lock)"
    )


# =============================================================================
# 2. base_executor._build_layers — wall time < 2s for a 500-row diamond
# =============================================================================


def test_scheduler_build_layers_wall_time_under_2s():
    """Kahn's algorithm partitions a 500-row diamond DAG in < 2s.

    The scheduler is invoked once per round by the executor; a
    regression that re-scans the in-degree map linearly per
    iteration (rather than per layer) would push the wall time
    past 2s on the 500-row workload.

    The diamond shape is the worst-case input for a naive
    implementation: layer 2 has a single downstream that depends
    on every item in layer 1, so the per-layer work is O(n) and the
    total work is O(n + e) ≈ O(n²) on a naive implementation. A
    correct implementation that only scans the reverse map once
    per emitted layer finishes in O(n + e) ≈ O(n) wall time on
    this workload.
    """

    _skip_if_host_too_busy()

    n = 500
    items = _make_diamond_layers(n)

    start = time.monotonic()
    layers = _build_layers(items)
    wall_time = time.monotonic() - start

    # 1. The diamond produced exactly 3 layers.
    assert len(layers) == 3, (
        f"expected 3 layers for a diamond DAG, got {len(layers)}"
    )

    # 2. The roots are layer 0, the middle is layer 1, the
    # collector is layer 2.
    assert len(layers[0]) == 1, (
        f"expected 1 root, got {len(layers[0])}"
    )
    assert len(layers[1]) == n, (
        f"expected {n} middle items, got {len(layers[1])}"
    )
    assert len(layers[2]) == 1, (
        f"expected 1 collector, got {len(layers[2])}"
    )

    # 3. Wall time is the perf smoke budget.
    assert wall_time < 2.0, (
        f"expected _build_layers(500-row diamond) to finish in < 2s, "
        f"got {wall_time:.2f}s — Kahn's algorithm is doing O(n²) work "
        f"(should be O(n + e) ≈ O(n) on this diamond shape)"
    )


# =============================================================================
# 3. framework.task_graph.resolve — wall time < 1s for 200 tasks / 40 parent refs
# =============================================================================


def test_refiner_resolver_wall_time_under_1s():
    """The canonical resolver expands 40 parent references over a
    200-task plan in < 1s.

    The resolver is the one place that reads a ``depends_on`` edge:
    architecture decision point 1 says dependencies are resolved,
    never rewritten, so the parent/child id equivalence lives in
    exactly one function. Every scheduling round resolves every edge
    of every task, so the resolver sits on the hot path of every
    round; its budget has to stay tight enough that a future plan
    with more parent references does not regress into a per-second
    tail.

    Test fixture shape (no real LLM call):

      * a 200-task plan: 40 breakdown children (5 split parents x 8
        children each) plus 160 surviving tasks with ids ``s0..0``
        through ``s0..159``;
      * the 5 split parents (``P1`` … ``P5``) are rows that were
        replaced by their children, so they are **not** ids of the
        plan any more;
      * 40 of the surviving tasks carry ``depends_on: ["Pi"]`` —
        the parent references the resolver has to expand to the
        parent's children.
    """

    _skip_if_host_too_busy()

    n_tasks = 200
    n_parents = 5
    children_per_parent = 8
    n_parent_refs = 40

    # The breakdown children that replaced the split parents.
    children_by_parent: dict[str, list[str]] = {}
    child_ids: list[str] = []
    for parent_idx in range(n_parents):
        parent_id = f"P{parent_idx + 1}"
        children_by_parent[parent_id] = [
            f"{parent_id}-{child_idx + 1}"
            for child_idx in range(children_per_parent)
        ]
        child_ids.extend(children_by_parent[parent_id])

    # The surviving tasks fill the rest of the plan.
    surviving_ids = [
        f"s0..{i}" for i in range(n_tasks - len(child_ids))
    ]

    # 40 of the surviving tasks still name a split parent. We cycle
    # through the parents so each parent is named 8 times.
    parent_ids = list(children_by_parent.keys())
    depends_on_by_task: dict[str, list[str]] = {}
    for i in range(n_parent_refs):
        depends_on_by_task[surviving_ids[i]] = [
            parent_ids[i % len(parent_ids)]
        ]
    # The parent references the plan still carries, in task order.
    parent_refs: list[str] = [
        deps[0] for deps in depends_on_by_task.values()
    ]

    # Every id of the plan — the parents are gone, only their
    # children decide their work.
    ids = frozenset(child_ids) | frozenset(surviving_ids)

    # 0. The fixture is the shape the budget is about: a 200-task
    #    plan carrying 40 parent references.
    assert len(ids) == n_tasks, (
        f"expected a {n_tasks}-task plan, got {len(ids)} ids"
    )
    assert len(depends_on_by_task) == n_parent_refs, (
        f"expected {n_parent_refs} parent references, got "
        f"{len(depends_on_by_task)}"
    )

    # The resolver itself: one call per parent reference.
    start = time.perf_counter()
    resolved = [task_graph.resolve(p, ids, set()) for p in parent_refs]
    wall_time = time.perf_counter() - start

    # 1. Every parent reference resolved to the parent's children.
    #    Without this the budget would be measuring nothing: a
    #    resolver that answered "dangling" for every reference would
    #    be fast and green.
    for parent_id, outcome in zip(parent_refs, resolved):
        assert not isinstance(outcome, task_graph.Dangling), (
            f"parent reference {parent_id} did not resolve: {outcome!r}"
        )
        assert outcome.outcome == "ok", (
            f"parent reference {parent_id} resolved to outcome "
            f"{outcome.outcome!r}, expected 'ok'"
        )
        assert outcome.existing_ids == frozenset(children_by_parent[parent_id]), (
            f"parent reference {parent_id} resolved to "
            f"{sorted(outcome.existing_ids)}, expected exactly its breakdown "
            f"children {sorted(children_by_parent[parent_id])}"
        )
        assert parent_id not in outcome.existing_ids, (
            f"parent reference {parent_id} resolved to itself; the parent row "
            f"was replaced by its children"
        )

    # 2. No resolved id is outside the plan — the resolver never
    #    invents an id.
    decided = frozenset().union(*(r.existing_ids for r in resolved))
    assert decided <= ids, (
        f"resolver returned ids that are not in the plan: "
        f"{sorted(decided - ids)}"
    )

    # 3. Wall time is the perf smoke budget.
    assert wall_time < 1.0, (
        f"expected task_graph.resolve(200 tasks, 40 parent refs) "
        f"to finish in < 1s, got {wall_time:.2f}s — the resolver is "
        f"doing O(n²) work (should be O(ids + children) per call)"
    )


# =============================================================================
# 4. watchdog.compute_progress_token — wall time < 1s for 1000 rows
# =============================================================================


def test_watchdog_compute_progress_token_wall_time_under_1s():
    """``compute_progress_token`` digests a 1000-row snapshot in < 1s.

    The watchdog re-reads ``tasks.json`` and digests the progress
    token on every poll; a regression that switches the digest
    from sha256-over-strings to something quadratic (e.g. nested
    string concatenation) would push the wall time past 1s on
    1000 rows.

    Sanity contract:

      * The token is deterministic — the same rows produce the
        same hash.
      * The token is order-independent — re-ordering the rows
        produces the same hash (the function sorts the per-row
        strings before joining them).
      * A progress-bearing change (different ``status``) flips the
        hash.
    """

    _skip_if_host_too_busy()

    n_rows = 1000
    rows: list[dict] = [
        {"id": str(i), "status": "pending", "commit_sha": ""}
        for i in range(n_rows)
    ]

    start = time.monotonic()
    first_token = compute_progress_token(rows)
    elapsed_first = time.monotonic() - start

    # Warm-up run: the first call pays for any module-import work
    # in the sha256 initialisation. We measure the second call to
    # pin the steady-state perf.
    start = time.monotonic()
    second_token = compute_progress_token(rows)
    wall_time = time.monotonic() - start

    # 1. Determinism — same input yields the same hash.
    assert first_token == second_token, (
        f"compute_progress_token is not deterministic: "
        f"{first_token!r} != {second_token!r}"
    )

    # 2. Order independence — shuffling the rows yields the same
    #    hash. The function sorts by row-string before joining.
    reversed_rows = list(reversed(rows))
    reversed_token = compute_progress_token(reversed_rows)
    assert second_token == reversed_token, (
        f"compute_progress_token is order-dependent: "
        f"{second_token!r} != {reversed_token!r}"
    )

    # 3. Progress sensitivity — flipping one row's status changes
    #    the hash. (This is the watchdog's bug-4 anchor.)
    progress_rows = list(rows)
    progress_rows[0] = {"id": "0", "status": "completed", "commit_sha": ""}
    progress_token = compute_progress_token(progress_rows)
    assert second_token != progress_token, (
        f"compute_progress_token did not change when row 0's status "
        f"changed: {second_token!r} == {progress_token!r}; the watchdog "
        f"would not be able to tell the dead loop from real progress"
    )

    # 4. Token shape — sha256 hex digest is 64 hex chars.
    assert len(second_token) == 64, (
        f"expected a 64-char hex sha256 digest, got {len(second_token)} "
        f"chars: {second_token!r}"
    )
    int(second_token, 16)  # raises if not hex; we'll let it raise

    # 5. Wall time is the perf smoke budget.
    assert wall_time < 1.0, (
        f"expected compute_progress_token(1000 rows) to finish in < 1s, "
        f"got {wall_time:.2f}s (warmup was {elapsed_first:.2f}s) — the "
        f"digest is doing O(n²) work (should be O(n))"
    )
