"""
TDD tests for the new ``GET /api/verification/{plan_id}/progress`` endpoint.

Background
----------
The dashboard (and the Feishu bridge in particular) needs
VP-granularity + layer-granularity verification state. The
existing ``/api/verification/{plan_id}/status`` endpoint only
returns the per-cycle summary (``verification_status`` /
``verification_round`` / ``results``), so the bridge has been
falling back to a coarse "is it running?" view.

The new ``/progress`` endpoint reads the executor's on-disk
progress state file (``verification_progress_state.json``, written
on every ``vp_status_changed`` event) and returns:

  * ``current_vp`` — the VP currently in flight, with its title /
    layer / start timestamp (start is recovered from the JSON-lines
    log file).
  * ``completed_vps`` / ``failed_vps`` / ``skipped_vps`` /
    ``pending_vps`` — the four VP index lists.
  * ``current_layer`` + ``layer_summaries`` — the per-layer rollup
    (total / completed / failed / skipped).
  * ``counts`` — the dashboard-friendly rollup: ``in_progress`` is
    exactly 1 if and only if ``current_vp`` is set, the other
    counts are the lengths of the index lists.

Boundary conditions pinned by the three tests below:

  1. ``test_progress_returns_schema`` — the response is the
     documented schema when the executor has written a complete
     progress state file (round 1, mid-flight on VP-002). This is
     the happy path the Feishu bridge will hit on every poll.
  2. ``test_progress_404_when_no_state`` — 404 when the progress
     file is missing. The dashboard uses 404 to decide whether to
     fall back to ``/status``.
  3. ``test_progress_counts_match_lists`` — ``counts`` are derived
     from the index lists (not a stale snapshot), and
     ``in_progress`` is exactly 1 iff ``current_vp`` is set.

The tests are pure unit tests: they use FastAPI's ``TestClient``
against the real ``server.app`` instance and write real
``verification_progress_state.json`` + ``verification_plan.json``
files under the per-test ``tmp_path`` (the
``isolated_plans_dir`` autouse fixture in ``tests/conftest.py``
already redirects ``PLANS_DIR`` to ``tmp_path / "plans"``).
"""

import json
import os
import sys
from pathlib import Path
from typing import Any, Dict, List, Optional

import pytest

# Ensure ``backend/`` is on ``sys.path`` so ``import server`` works
# regardless of which test runner entry point is used. Mirrors the
# pattern in ``test_verification_executor.py``.
_BACKEND_DIR = Path(__file__).resolve().parent.parent.parent
if str(_BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(_BACKEND_DIR))


from fastapi.testclient import TestClient  # noqa: E402

from server import app  # noqa: E402


# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------


@pytest.fixture
def client(tmp_path: Path) -> TestClient:
    """A FastAPI TestClient bound to the real ``server.app``.

    The ``isolated_plans_dir`` autouse fixture in
    ``tests/conftest.py`` already redirects ``PLANS_DIR`` to a
    per-test ``tmp_path / "plans"`` so the tests don't leak state
    onto the developer's real plans directory.

    The /progress endpoint reads from the state-machine SQLite row
    (plan_verification.progress_state) via the VerificationRepository.
    The framework resolves the db path via ``_state_db_path`` which
    defaults to ``<PLANS_DIR.parent> / state.db`` (i.e. the
    development ``backend/state.db``). We redirect that to a per-test
    ``tmp_path / state.db`` so the test does not depend on the
    developer's real db.
    """
    import server
    server._state_db_path = lambda request=None: tmp_path / "state.db"  # noqa: F841
    return TestClient(app)


def _write_plan(
    plan_dir: Path,
    *,
    plan_id: str,
    vps: List[Dict[str, Any]],
) -> None:
    """Write a minimal ``verification_plan.json`` to ``plan_dir``.

    Uses the canonical envelope key ``verification_points`` (the
    shape :class:`VerificationAgent` writes on disk). The endpoint
    also accepts ``vps`` for plans from the executor pipeline, but
    the agent-shaped envelope is the more common one in fixtures.
    """
    plan_file = plan_dir / "verification_plan.json"
    plan_file.write_text(
        json.dumps(
            {"plan_id": plan_id, "verification_points": vps},
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )


def _write_progress(
    plan_dir: Path,
    *,
    plan_id: str,
    current_vp: Any = None,
    current_layer: Any = None,
    completed_vps: List[str] = (),
    failed_vps: List[str] = (),
    skipped_vps: List[str] = (),
    layer_summaries: Dict[str, Dict[str, int]] = None,
    updated_at: str = "2026-06-07T10:05:00.000000Z",
    verification_round: int = 0,
    reuse: Any = None,
    verdicts: Optional[List[Dict[str, Any]]] = None,
) -> Path:
    """Write a complete ``verification_progress_state.json`` to ``plan_dir``.

    Mirrors the on-disk layout :class:`VerificationExecutor`
    produces — every field the endpoint reads is set explicitly so
    the tests pin the full schema.

    ``verification_round`` is the round stamped on the AUTHORITATIVE
    ``plan_verification`` row (architecture decision 1): it is the only
    store of the round the ``/progress`` endpoint reports. The default
    is 0 — the column's default — so callers that do not care about
    the round keep the behaviour they had before the parameter
    existed.

    ``reuse`` is the round's cross-round reuse judgement as the
    executor's pre-flight writes it.  It is written **into**
    ``progress_state`` (that is where ``update_reuse_state`` puts it)
    and is absent altogether when the round has not judged yet —
    exactly as in production.

    ``verdicts`` appends entries to the row's verdict table through
    ``append_verdict`` — the same write path the executor uses, so the
    stored column has exactly the shape production produces
    (``[{"vp_id", "status", ...}, ...]``).  The three terminal buckets
    are derived from that table, so a test that needs a VP to be
    DEFERRED (a verdict that lands in no terminal bucket) writes it
    here rather than in ``progress_state``'s cached lists.
    """
    progress_payload = {
        "plan_id": plan_id,
        "current_vp": current_vp,
        "current_layer": current_layer,
        "completed_vps": list(completed_vps),
        "failed_vps": list(failed_vps),
        "skipped_vps": list(skipped_vps),
        "layer_summaries": dict(layer_summaries) if layer_summaries is not None else {},
        "updated_at": updated_at,
    }
    if reuse is not None:
        progress_payload["reuse"] = reuse
    # The /progress endpoint reads from the state-machine SQLite row
    # (plan_verification.progress_state) via the VerificationRepository.
    # The fixture (client) redirects ``_state_db_path`` to a per-test
    # db path. We MUST write to that exact path — the endpoint's
    # state-machine helper opens the same db_path when serving the
    # GET request.
    # The helper is idempotent: ``insert_or_replace`` semantics so
    # multiple helpers in the same test don't trip the UNIQUE
    # constraint on plan_id.
    from state_machine.db.connection import open as open_db
    from state_machine.db.schema import migrate
    from state_machine.repositories.verification_repository import (
        VerificationRepository,
    )
    import server
    db_path = server._state_db_path(None)
    db_path.parent.mkdir(parents=True, exist_ok=True)
    conn = open_db(db_path)
    migrate(conn)
    # Idempotent insert: if a row already exists for this plan_id,
    # delete and reinsert so the progress_state reflects the latest
    # call. This mirrors how the live executor overwrites progress
    # state on every status change.
    repo = VerificationRepository(conn)
    existing = repo.summary(plan_id)
    if existing is not None:
        # Use a quick UPDATE on the progress_state column instead of
        # delete+insert so the row's started_at is preserved across
        # helper invocations within the same test. The round is
        # re-stamped here too — it is part of the same authoritative
        # row.
        encoded = repo._encode_fields({
            "progress_state": progress_payload,
            "round": verification_round,
        })
        repo._conn.execute(
            "UPDATE plan_verification SET progress_state = ?, round = ? "
            "WHERE plan_id = ?",
            (encoded["progress_state"], encoded["round"], plan_id),
        )
        repo._conn.commit()
    else:
        repo.insert(
            plan_id,
            verification_status="running",
            progress_state=progress_payload,
            round=verification_round,
        )
    for verdict in verdicts or []:
        repo.append_verdict(plan_id, verdict)
    conn.close()
    return db_path


def _write_round_log(
    plan_dir: Path,
    *,
    name: str,
    entries: List[Dict[str, Any]],
    mtime: float,
) -> Path:
    """Write one round log (JSON lines) and pin its modification time.

    The readers pick the newest round by modification time — the round
    counter resets on restart, so the time is the only monotonic signal
    — so a test that leaves the times to the filesystem decides
    nothing.  ``mtime`` is an epoch stamp, lower for the older round.
    """
    logs_dir = plan_dir / "logs"
    logs_dir.mkdir(parents=True, exist_ok=True)
    log_file = logs_dir / name
    log_file.write_text(
        "".join(json.dumps(entry, ensure_ascii=False) + "\n" for entry in entries),
        encoding="utf-8",
    )
    os.utime(log_file, (mtime, mtime))
    return log_file


def _vp_event(vp_id: str, event_type: str, timestamp: str) -> Dict[str, Any]:
    """One ``vp_start`` / ``vp_complete`` entry, in the writer's shape.

    ``verification_persistence.py`` writes
    ``{"verification_point_id", "event_type", "timestamp", "data"}``,
    and the readers match ``event_type`` (the 2026-08-25 audit).
    """
    return {
        "event_type": event_type,
        "verification_point_id": vp_id,
        "timestamp": timestamp,
        "data": {},
    }


def _write_vp_start_log(
    plan_dir: Path,
    *,
    vp_id: str,
    round_number: int = 1,
    timestamp: str = "2026-06-07T10:04:30.000000Z",
) -> Path:
    """Write a JSON-lines log file containing one ``vp_start`` event.

    Used by the ``started_at`` recovery path: the endpoint scans
    the round log files for the most recent ``vp_start`` event
    whose ``verification_point_id`` matches the in-flight VP.

    2026-09-14: the event-name key is ``event_type``, matching
    ``VerificationPersistenceManager.write_verification_point_log``
    (``verification_persistence.py`` writes
    ``{"verification_point_id", "event_type", "timestamp", "data"}``).
    This fixture used to emit the legacy ``"event"`` key, so
    ``server._read_latest_vp_start`` / ``_read_all_vp_starts`` — which
    read ``event_type`` since the 2026-08-25 audit — matched nothing
    and ``current_vp.started_at`` came back ``None``.
    """
    logs_dir = plan_dir / "logs"
    logs_dir.mkdir(parents=True, exist_ok=True)
    log_file = logs_dir / f"verification_{round_number}_20260607_100430.log"
    entry = {
        "event_type": "vp_start",
        "verification_point_id": vp_id,
        "round": round_number,
        "timestamp": timestamp,
        "data": {"title": "Login API contract", "method": "automated_test"},
    }
    log_file.write_text(json.dumps(entry, ensure_ascii=False) + "\n", encoding="utf-8")
    return log_file


def _append_vp_log_event(
    plan_dir: Path,
    *,
    vp_id: str,
    event_type: str,
    round_number: int = 1,
    timestamp: str = "2026-06-07T10:09:30.000000Z",
) -> Path:
    """Append one event to the round log written by
    :func:`_write_vp_start_log` (same file naming scheme).

    2026-09-14: the progress endpoint treats the NEWEST round log as
    live truth — a ``vp_start`` without a subsequent ``vp_complete``
    means the VP is mid-flight regardless of the persisted verdict
    lists. Tests modelling "VP finished" must therefore append the
    matching ``vp_complete`` event, not just rewrite the progress
    state.
    """
    logs_dir = plan_dir / "logs"
    log_file = logs_dir / f"verification_{round_number}_20260607_100430.log"
    entry = {
        "event_type": event_type,
        "verification_point_id": vp_id,
        "round": round_number,
        "timestamp": timestamp,
        "data": {},
    }
    with open(log_file, "a", encoding="utf-8") as f:
        f.write(json.dumps(entry, ensure_ascii=False) + "\n")
    return log_file


def _write_plan_state(
    plan_dir: Path,
    *,
    plan_id: str,
    current_phase: str = "verification_running",
    verification_status: str = "running",
    verification_round: int = 1,
) -> None:
    """Write a minimal ``plan_state.json`` to ``plan_dir``.

    The authoritative ``plan_verification`` row is the ONLY source of
    the lifecycle fields (``verification_status`` / ``verification_round``)
    — architecture decision 1. ``plan_state.json`` is a fallback the
    ``/progress`` endpoint only reaches when there is NO state database
    at all; with a state database present it must not be read for the
    round. The file is still written here because it is part of a real
    plan's on-disk layout.
    """
    (plan_dir / "plan_state.json").write_text(
        json.dumps(
            {
                "plan_id": plan_id,
                "current_phase": current_phase,
                "completed_phases": [],
                "review_rounds": {"prd": 0, "arch": 0, "test": 0},
                "flags": {},
                "verification": {
                    "status": verification_status,
                    "round": verification_round,
                    "max_rounds": 3,
                    "stop_reason": None,
                },
                "last_updated": "2026-06-07T10:05:00",
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )


# ---------------------------------------------------------------------------
# Test 1: /progress returns the documented schema
# ---------------------------------------------------------------------------


def test_progress_returns_schema(
    client: TestClient,
    isolated_plans_dir,  # noqa: F841  — autouse fixture; doc reference
    tmp_path: Path,
) -> None:
    """Round 1, mid-flight on ``VP-002``, with one completed VP
    (``VP-001``) and one pending VP (``VP-003``). The endpoint must
    return the full documented schema with the right values for
    every field.

    Specifically:

      * ``plan_id`` / ``verification_status`` / ``verification_round``
        are read from the AUTHORITATIVE ``plan_verification`` row —
        the only source of the lifecycle fields.
      * ``current_vp`` is a dict with the in-flight VP's id /
        title / layer / started_at (started_at recovered from the
        JSON-lines log).
      * ``completed_vps`` is ``["VP-001"]``; ``pending_vps`` is
        ``["VP-003"]`` (the only VP in the plan that isn't in a
        terminal list and isn't the in-flight VP).
      * ``current_layer`` is the executor-recorded layer of the
        in-flight VP (``"L2"``).
      * ``layer_summaries`` is keyed by ``"L1"`` / ``"L2"`` /
        ``"L3"`` in canonical order, with the executor's counters
        copied verbatim and missing layers populated as zeros.
      * ``counts.in_progress`` is exactly ``1``.
      * ``last_updated_at`` is the executor-written timestamp.
    """
    plan_id = "20260607-progress-schema"
    plan_dir = isolated_plans_dir / plan_id
    plan_dir.mkdir(parents=True, exist_ok=True)

    # 3-VP plan covering each layer: VP-001 / L1, VP-002 / L2,
    # VP-003 / L3. ``VP-002`` is the in-flight one.
    _write_plan(
        plan_dir,
        plan_id=plan_id,
        vps=[
            {
                "id": "VP-001",
                "title": "Login API contract",
                "verification_method": "automated_test",
                "layer": 1,
            },
            {
                "id": "VP-002",
                "title": "Login form on mobile",
                "verification_method": "ui_validation",
                "layer": 2,
            },
            {
                "id": "VP-003",
                "title": "Login analytics funnel",
                "verification_method": "code_review",
                "layer": 3,
            },
        ],
    )
    _write_progress(
        plan_dir,
        plan_id=plan_id,
        current_vp="VP-002",
        current_layer="L2",
        completed_vps=["VP-001"],
        failed_vps=[],
        skipped_vps=[],
        layer_summaries={
            "L1": {"total": 1, "completed": 1, "failed": 0, "skipped": 0},
            "L2": {"total": 1, "completed": 0, "failed": 0, "skipped": 0},
            "L3": {"total": 1, "completed": 0, "failed": 0, "skipped": 0},
        },
        verification_round=1,
    )
    _write_vp_start_log(
        plan_dir,
        vp_id="VP-002",
        round_number=1,
        timestamp="2026-06-07T10:04:30.000000Z",
    )
    _write_plan_state(
        plan_dir,
        plan_id=plan_id,
        current_phase="verification_running",
        verification_status="running",
        verification_round=1,
    )

    # The lifecycle fields come from the AUTHORITATIVE
    # ``plan_verification`` row — written by ``_write_progress`` above
    # (``verification_round=1``). plan_state.json is still seeded: it
    # is part of a real plan's on-disk layout, but the endpoint must
    # not read the round from it.
    resp = client.get(f"/api/verification/{plan_id}/progress")
    assert resp.status_code == 200, resp.text

    body = resp.json()
    assert body["plan_id"] == plan_id
    assert body["verification_status"] == "running"
    assert body["verification_round"] == 1

    # current_vp is a dict with the in-flight VP's id / title /
    # started_at. (The ``layer`` field was removed 2026-06-13.)
    cv = body["current_vp"]
    assert cv is not None, "current_vp must be non-null while a VP is in flight"
    assert cv["id"] == "VP-002"
    assert cv["title"] == "Login form on mobile"
    assert "layer" not in cv, (
        "current_vp.layer was removed with the L1/L2/L3 layer concept"
    )
    assert cv["started_at"] == "2026-06-07T10:04:30.000000Z"

    # Index lists: one completed, zero failed / skipped, the
    # remaining plan VP (VP-003) is pending.
    assert body["completed_vps"] == ["VP-001"]
    assert body["failed_vps"] == []
    assert body["skipped_vps"] == []
    assert body["pending_vps"] == ["VP-003"]

    # layer_summaries / current_layer are kept in the response
    # shape for backward compat with older API consumers, but
    # always empty / None (the layer concept was removed
    # 2026-06-13).
    assert body["layer_summaries"] == {}
    assert body["current_layer"] is None

    # counts.in_progress is exactly 1 while a VP is in flight.
    assert body["counts"] == {
        "total": 3,
        "completed": 1,
        "failed": 0,
        "skipped": 0,
        "in_progress": 1,
        "pending": 1,
    }
    assert body["last_updated_at"] == "2026-06-07T10:05:00.000000Z"


# ---------------------------------------------------------------------------
# Test 2: /progress returns 404 when the progress state file is missing
# ---------------------------------------------------------------------------


def test_progress_404_when_no_state(
    client: TestClient,
    isolated_plans_dir,  # noqa: F841  — autouse fixture; doc reference
    tmp_path: Path,
) -> None:
    """When ``verification_progress_state.json`` is missing under
    the plan directory (verification hasn't started, or the run is
    so early the first ``vp_status_changed`` event hasn't fired),
    the endpoint returns ``404`` with a friendly error body.

    The dashboard uses 404 to decide whether to fall back to
    ``/status`` (which always answers, even when verification
    hasn't started). Returning 200 with a synthetic "no VPs yet"
    payload would obscure the difference between "verification is
    mid-flight on VP-002" and "verification never started", so
    404 is the right status code here.
    """
    plan_id = "20260607-progress-no-state"
    plan_dir = isolated_plans_dir / plan_id
    plan_dir.mkdir(parents=True, exist_ok=True)

    # The plan directory exists (otherwise the endpoint returns
    # "Plan not found", which is a different 404). The progress
    # state file is intentionally NOT written.
    (plan_dir / "plan_state.json").write_text(
        json.dumps(
            {
                "plan_id": plan_id,
                "current_phase": "executing",
                "completed_phases": [],
                "review_rounds": {"prd": 0, "arch": 0, "test": 0},
                "flags": {},
                "verification": {"status": "pending", "round": 0, "max_rounds": 3, "stop_reason": None},
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )

    resp = client.get(f"/api/verification/{plan_id}/progress")
    assert resp.status_code == 404, resp.text

    body = resp.json()
    # FastAPI HTTPException serialises the ``detail`` field as
    # whatever the user passed (here a string). The dashboard
    # keys on the error string being non-empty + status==404.
    err = (body.get("error") or body.get("detail") or "").lower()
    assert "verification" in err or "not started" in err, (
        f"expected 404 body to mention verification / not started, got {body!r}"
    )


# ---------------------------------------------------------------------------
# Test 3: counts is derived from the index lists (in_progress == 1 iff current_vp set)
# ---------------------------------------------------------------------------


def test_progress_counts_match_lists(
    client: TestClient,
    isolated_plans_dir,  # noqa: F841  — autouse fixture; doc reference
    tmp_path: Path,
) -> None:
    """``counts`` must be derived from the index lists, not a stale
    snapshot. Specifically:

      * ``counts.total``     = ``len(plan)``
      * ``counts.completed`` = ``len(completed_vps)``
      * ``counts.failed``    = ``len(failed_vps)``
      * ``counts.skipped``   = ``len(skipped_vps)``
      * ``counts.pending``   = ``len(pending_vps)``
      * ``counts.in_progress = 1 if current_vp else 0``

    This contract is the one the Feishu bridge relies on to
    render the live progress bar — if the counts drift from the
    lists, the bar shows a non-integer percentage.

    The test covers both branches of the in_progress condition:

      * Phase A — one in-flight VP (``current_vp`` is set): the
        endpoint should return ``in_progress=1``, and the in-flight
        VP must NOT appear in ``pending_vps``.
      * Phase B — no in-flight VP (``current_vp`` is None): the
        endpoint should return ``in_progress=0`` and the plan's
        remaining VPs should all appear in ``pending_vps``.
    """
    plan_id = "20260607-progress-counts"
    plan_dir = isolated_plans_dir / plan_id
    plan_dir.mkdir(parents=True, exist_ok=True)

    # 4-VP plan: VP-001..VP-004.  ``VP-003`` is set to in-flight
    # in Phase A and to None in Phase B.
    _write_plan(
        plan_dir,
        plan_id=plan_id,
        vps=[
            {"id": "VP-001", "title": "VP-001", "layer": 1},
            {"id": "VP-002", "title": "VP-002", "layer": 1},
            {"id": "VP-003", "title": "VP-003", "layer": 2},
            {"id": "VP-004", "title": "VP-004", "layer": 2},
        ],
    )
    _write_plan_state(
        plan_dir,
        plan_id=plan_id,
        verification_status="running",
        verification_round=1,
    )

    # ---- Phase A: one in-flight VP (current_vp="VP-003") ----
    _write_progress(
        plan_dir,
        plan_id=plan_id,
        current_vp="VP-003",
        current_layer="L2",
        completed_vps=["VP-001"],
        failed_vps=["VP-002"],
        skipped_vps=[],
        layer_summaries={
            "L1": {"total": 2, "completed": 1, "failed": 1, "skipped": 0},
            "L2": {"total": 2, "completed": 0, "failed": 0, "skipped": 0},
        },
    )
    _write_vp_start_log(plan_dir, vp_id="VP-003", round_number=1)

    resp_a = client.get(f"/api/verification/{plan_id}/progress")
    assert resp_a.status_code == 200, resp_a.text
    body_a = resp_a.json()

    # The in-flight VP is in current_vp, NOT in pending_vps.
    assert body_a["current_vp"] is not None
    assert body_a["current_vp"]["id"] == "VP-003"
    assert "VP-003" not in body_a["pending_vps"]

    # Counts derived from the index lists:
    #   total=4, completed=1, failed=1, skipped=0, pending=1 (VP-004),
    #   in_progress=1 (VP-003 is in flight).
    assert body_a["counts"] == {
        "total": 4,
        "completed": 1,
        "failed": 1,
        "skipped": 0,
        "in_progress": 1,
        "pending": 1,
    }
    # Belt-and-suspenders: each list length matches the count.
    assert len(body_a["completed_vps"]) == body_a["counts"]["completed"]
    assert len(body_a["failed_vps"]) == body_a["counts"]["failed"]
    assert len(body_a["skipped_vps"]) == body_a["counts"]["skipped"]
    assert len(body_a["pending_vps"]) == body_a["counts"]["pending"]
    # And the sum of completed + failed + skipped + pending + in_progress
    # equals total (every VP in the plan is accounted for).
    sum_indices = (
        body_a["counts"]["completed"]
        + body_a["counts"]["failed"]
        + body_a["counts"]["skipped"]
        + body_a["counts"]["pending"]
        + body_a["counts"]["in_progress"]
    )
    assert sum_indices == body_a["counts"]["total"]

    # ---- Phase B: no in-flight VP (current_vp=None) ----
    # Re-write the progress file with no in-flight VP. The
    # executor's ``current_vp`` is None between rounds (or after
    # a layer boundary short-circuit completes), so the bridge
    # needs to render a "0 in_progress" state correctly.
    _write_progress(
        plan_dir,
        plan_id=plan_id,
        current_vp=None,
        current_layer=None,
        completed_vps=["VP-001", "VP-003"],
        failed_vps=["VP-002"],
        skipped_vps=[],
        layer_summaries={
            "L1": {"total": 2, "completed": 1, "failed": 1, "skipped": 0},
            "L2": {"total": 2, "completed": 1, "failed": 0, "skipped": 0},
        },
    )
    # 2026-09-14: the newest round log is live truth — VP-003 finished,
    # so its vp_complete must land in the log. Without it the endpoint
    # (correctly, per the current-VP fix) reports VP-003 as mid-flight.
    _append_vp_log_event(
        plan_dir, vp_id="VP-003", event_type="vp_complete",
    )

    resp_b = client.get(f"/api/verification/{plan_id}/progress")
    assert resp_b.status_code == 200, resp_b.text
    body_b = resp_b.json()

    # current_vp is None → current_layer should also be None.
    assert body_b["current_vp"] is None
    assert body_b["current_layer"] is None

    # All plan VPs are accounted for: 2 completed, 1 failed,
    # 0 skipped, 1 pending (VP-004), 0 in_progress. The pending
    # VP list is the lone plan VP not in a terminal list.
    assert body_b["pending_vps"] == ["VP-004"]
    assert body_b["counts"] == {
        "total": 4,
        "completed": 2,
        "failed": 1,
        "skipped": 0,
        "in_progress": 0,
        "pending": 1,
    }
    # And again, sum of index lengths + in_progress == total.
    sum_indices_b = (
        body_b["counts"]["completed"]
        + body_b["counts"]["failed"]
        + body_b["counts"]["skipped"]
        + body_b["counts"]["pending"]
        + body_b["counts"]["in_progress"]
    )
    assert sum_indices_b == body_b["counts"]["total"]


# ---------------------------------------------------------------------------
# Test 4: the reuse judgement belongs to the round that produced it
# ---------------------------------------------------------------------------
#
# 2026-12-27.  ``progress_state.reuse`` is written by the executor's
# pre-flight, i.e. **after** the round has started.  Until it does, the
# column still holds the *previous* round's judgement — and the card
# then shows two different rounds at once:
#
#   「🔄 当前轮次：round 1」        ← this round
#   「♻️ 复用判断：复用 1 条 …」      ← last round's numbers
#
# The judgement is only true for the round that produced it, so the
# payload serves it only for that round.


def _reuse_blob(round_no: int) -> Dict[str, Any]:
    """A reuse judgement, shaped the way the executor writes it."""
    return {
        "round": round_no,
        "prev_round": max(round_no - 1, 0),
        "counts": {
            "total": 3,
            "reused": 1,
            "rerun": 2,
            "dispatched": 2,
            "already_concluded": 0,
        },
        "reused": ["VP-001"],
        "decisions": [],
    }


def _reuse_plan(client: TestClient, plans_dir: Path, plan_id: str, *,
                verification_round: int, reuse: Any) -> Dict[str, Any]:
    """A one-VP plan whose progress state carries ``reuse``."""
    plan_dir = plans_dir / plan_id
    plan_dir.mkdir(parents=True, exist_ok=True)
    _write_plan(
        plan_dir,
        plan_id=plan_id,
        vps=[{"id": "VP-001", "title": "VP-001", "layer": 1}],
    )
    _write_progress(
        plan_dir,
        plan_id=plan_id,
        current_vp=None,
        verification_round=verification_round,
        reuse=reuse,
    )
    resp = client.get(f"/api/verification/{plan_id}/progress")
    assert resp.status_code == 200, resp.text
    return resp.json()


def test_reuse_of_a_previous_round_is_not_served(
    client: TestClient,
    isolated_plans_dir,  # noqa: F841  — autouse fixture; doc reference
    tmp_path: Path,
) -> None:
    """A reuse judgement that belongs to **another** round is not served.

    The round is 1; the judgement says round 3.  Serving it would put
    round 3's numbers under round 1's heading.
    """
    body = _reuse_plan(
        client,
        isolated_plans_dir,
        "20261227-progress-reuse-stale",
        verification_round=1,
        reuse=_reuse_blob(3),
    )

    assert body["verification_round"] == 1
    assert body["reuse"] is None, (
        "a reuse judgement from round 3 must not be served as round 1's"
    )


def test_reuse_of_the_current_round_is_served(
    client: TestClient,
    isolated_plans_dir,  # noqa: F841  — autouse fixture; doc reference
    tmp_path: Path,
) -> None:
    """A judgement that belongs to this round is served verbatim."""
    body = _reuse_plan(
        client,
        isolated_plans_dir,
        "20261227-progress-reuse-current",
        verification_round=3,
        reuse=_reuse_blob(3),
    )

    assert body["verification_round"] == 3
    assert body["reuse"] == _reuse_blob(3)


def test_reuse_without_a_round_is_not_served(
    client: TestClient,
    isolated_plans_dir,  # noqa: F841  — autouse fixture; doc reference
    tmp_path: Path,
) -> None:
    """A judgement with no round cannot be attributed to one.

    A blob without ``round`` says nothing about which round produced
    it — so it is not this round's judgement and must not be served.
    """
    body = _reuse_plan(
        client,
        isolated_plans_dir,
        "20261227-progress-reuse-roundless",
        verification_round=1,
        reuse={"counts": {"total": 3, "reused": 1, "rerun": 2}},
    )

    assert body["verification_round"] == 1
    assert body["reuse"] is None


# ---------------------------------------------------------------------------
# Test 5: an obsolete VP is not part of what the progress shows
# ---------------------------------------------------------------------------
#
# 2026-12-27.  An obsolete VP is never dispatched
# (``VerificationExecutor._build_items_from_plan`` drops it) and never
# produces a verdict — but its ``vp_start`` from the round that
# dispatched it before the plan retired it is still in the log, so the
# log scan still sees it and it used to be reported as "in progress"
# for ever.


def test_obsolete_vp_with_a_stale_start_is_not_counted_as_running(
    client: TestClient,
    isolated_plans_dir,  # noqa: F841  — autouse fixture; doc reference
    tmp_path: Path,
) -> None:
    """The obsolete VP leaves the display set entirely."""
    plan_id = "20261227-progress-obsolete-running"
    plan_dir = isolated_plans_dir / plan_id
    plan_dir.mkdir(parents=True, exist_ok=True)

    _write_plan(
        plan_dir,
        plan_id=plan_id,
        vps=[
            {"id": "VP-001", "title": "VP-001", "layer": 1},
            {"id": "VP-002", "title": "VP-002", "layer": 1, "obsolete": True},
        ],
    )
    _write_progress(
        plan_dir, plan_id=plan_id, current_vp=None, verification_round=1,
    )
    # The stale start: VP-002 was dispatched before the plan retired it.
    _write_vp_start_log(plan_dir, vp_id="VP-002", round_number=1)

    resp = client.get(f"/api/verification/{plan_id}/progress")
    assert resp.status_code == 200, resp.text
    body = resp.json()

    assert [v["id"] for v in body["vps"]] == ["VP-001"]
    assert body["counts"]["total"] == 1
    assert body["counts"]["in_progress"] == 0
    assert body["pending_vps"] == ["VP-001"]
    # Nothing is really running — the only candidate was retired.
    assert body["current_vp"] is None


# ---------------------------------------------------------------------------
# Test 5: the running set is the CURRENT round's
# ---------------------------------------------------------------------------
#
# 2026-12-27. The running set was derived from a scan of **every** round
# log the plan ever wrote: a VP that had ever produced a ``vp_start``
# and whose current verdict was not PASSED/FAILED/SKIPPED read as
# ``running`` — forever.  A DEFERRED verdict lands in no terminal
# bucket, so a VP deferred after an earlier round was a VP that showed
# as running for the rest of the plan's life.
#
# The live plans showed it: one plan reported one VP "running" while its
# current round log held no ``vp_start`` at all, and another reported
# 21.  A stale running set also blanks the round's sub-step (the card
# says nothing but "验证中" while it has a name to give).
#
# What is pinned here:
#
#   1. a VP that started in an EARLIER round is **pending**, not
#      running, and does not count towards ``counts.in_progress``;
#   2. a VP that started in the CURRENT round and has not finished is
#      still **running**, and ``current_vp`` still names it;
#   3. a ``vp_start`` the log rotation moved into the round's copy is
#      still read — the rotation must not hide a running VP.


def _stale_running_plan(
    plan_dir: Path,
    *,
    plan_id: str,
    vps: List[Dict[str, Any]],
) -> None:
    """A plan whose two VPs are the two halves of the incident."""
    plan_dir.mkdir(parents=True, exist_ok=True)
    _write_plan(plan_dir, plan_id=plan_id, vps=vps)


def test_a_vp_that_started_in_an_earlier_round_is_not_running(
    client: TestClient,
    isolated_plans_dir,  # noqa: F841  — autouse fixture; doc reference
    tmp_path: Path,
) -> None:
    """A ``vp_start`` from an earlier round does not make a VP running.

    The plan's current round ran ``VP-002`` to the end; ``VP-001``
    started (and finished) in an **earlier** round and its verdict is
    DEFERRED — a verdict that lands in no terminal bucket.  The answer
    for ``VP-001`` is therefore *pending*: it is not running, and it is
    not finished either.
    """
    plan_id = "20261227-stale-running-history"
    plan_dir = isolated_plans_dir / plan_id
    _stale_running_plan(
        plan_dir,
        plan_id=plan_id,
        vps=[
            {"id": "VP-001", "title": "deferred after an earlier round"},
            {"id": "VP-002", "title": "ran in this round"},
        ],
    )
    _write_progress(
        plan_dir,
        plan_id=plan_id,
        current_vp=None,
        verdicts=[
            {"vp_id": "VP-001", "status": "DEFERRED"},
            {"vp_id": "VP-002", "status": "PASSED"},
        ],
    )
    # An EARLIER round: VP-001 started there, and finished there.
    _write_round_log(
        plan_dir,
        name="verification_1_20260601_090000.log",
        entries=[
            _vp_event("VP-001", "vp_start", "2026-06-01T09:00:00"),
            _vp_event("VP-001", "vp_complete", "2026-06-01T09:30:00"),
        ],
        mtime=1000.0,
    )
    # The CURRENT round: VP-002 ran and finished; VP-001 never started.
    _write_round_log(
        plan_dir,
        name="verification_1_20260607_100430.log",
        entries=[
            _vp_event("VP-002", "vp_start", "2026-06-07T10:04:30"),
            _vp_event("VP-002", "vp_complete", "2026-06-07T10:09:30"),
        ],
        mtime=2000.0,
    )

    resp = client.get(f"/api/verification/{plan_id}/progress")
    assert resp.status_code == 200, resp.text
    body = resp.json()

    entries = {entry["id"]: entry for entry in body["vps"]}
    assert entries["VP-001"]["status"] == "pending", (
        "a VP that started in an EARLIER round is not running now: "
        f"{entries['VP-001']}"
    )
    assert "VP-001" in body["pending_vps"], (
        f"a deferred VP is pending, not running: {body['pending_vps']}"
    )
    assert body["counts"]["in_progress"] == 0, (
        f"nothing is running in this round: {body['counts']}"
    )
    # The VP that really ran in this round is untouched.
    assert entries["VP-002"]["status"] == "completed"
    # The round's sub-step is nameable again — a stale running set used
    # to blank it out, and the card then said nothing but "验证中".
    assert body["activity"] is not None, (
        "the round's sub-step must not be blanked out by a stale running set"
    )


def test_the_vp_running_in_the_current_round_is_still_running(
    client: TestClient,
    isolated_plans_dir,  # noqa: F841  — autouse fixture; doc reference
    tmp_path: Path,
) -> None:
    """The fix must not cost the live case: a VP that started in the
    current round and has not finished is still ``running``, still
    counts towards ``counts.in_progress``, and still names itself in
    ``current_vp``."""
    plan_id = "20261227-stale-running-current"
    plan_dir = isolated_plans_dir / plan_id
    _stale_running_plan(
        plan_dir,
        plan_id=plan_id,
        vps=[
            {"id": "VP-001", "title": "deferred after an earlier round"},
            {"id": "VP-002", "title": "running right now"},
        ],
    )
    _write_progress(
        plan_dir,
        plan_id=plan_id,
        current_vp=None,
        verdicts=[{"vp_id": "VP-001", "status": "DEFERRED"}],
    )
    _write_round_log(
        plan_dir,
        name="verification_1_20260601_090000.log",
        entries=[
            _vp_event("VP-001", "vp_start", "2026-06-01T09:00:00"),
            _vp_event("VP-001", "vp_complete", "2026-06-01T09:30:00"),
        ],
        mtime=1000.0,
    )
    # The CURRENT round: VP-002 started and has not finished.
    _write_round_log(
        plan_dir,
        name="verification_1_20260607_100430.log",
        entries=[
            _vp_event("VP-002", "vp_start", "2026-06-07T10:04:30"),
        ],
        mtime=2000.0,
    )

    resp = client.get(f"/api/verification/{plan_id}/progress")
    assert resp.status_code == 200, resp.text
    body = resp.json()

    entries = {entry["id"]: entry for entry in body["vps"]}
    assert entries["VP-002"]["status"] == "running", (
        f"the VP running in this round must read as running: {entries['VP-002']}"
    )
    assert body["counts"]["in_progress"] == 1, (
        f"exactly one VP is running: {body['counts']}"
    )
    assert body["current_vp"] is not None, (
        "the running VP must still be named by current_vp"
    )
    assert body["current_vp"]["id"] == "VP-002"
    assert "VP-002" not in body["pending_vps"]
    # The stale one is still not running.
    assert entries["VP-001"]["status"] == "pending"
    assert "VP-001" in body["pending_vps"]


def test_a_vp_running_in_the_current_round_survives_the_log_rotation(
    client: TestClient,
    isolated_plans_dir,  # noqa: F841  — autouse fixture; doc reference
    tmp_path: Path,
) -> None:
    """A ``vp_start`` the rotation moved into the round's copy is read.

    The round log rotates: a ``vp_start`` is written early and its
    ``vp_complete`` late, so the rotation can land exactly between the
    two.  Reading only the live file then sees half a VP — a VP that
    started and never finished.  The reader therefore reads the whole
    family of the newest round, and the rotation must not hide the VP
    that is running.
    """
    plan_id = "20261227-stale-running-rotation"
    plan_dir = isolated_plans_dir / plan_id
    _stale_running_plan(
        plan_dir,
        plan_id=plan_id,
        vps=[
            {"id": "VP-001", "title": "running right now"},
            {"id": "VP-002", "title": "deferred after an earlier round"},
        ],
    )
    _write_progress(
        plan_dir,
        plan_id=plan_id,
        current_vp=None,
        verdicts=[{"vp_id": "VP-002", "status": "DEFERRED"}],
    )
    # An EARLIER round, which ran VP-002.
    _write_round_log(
        plan_dir,
        name="verification_1_20260601_090000.log",
        entries=[
            _vp_event("VP-002", "vp_start", "2026-06-01T09:00:00"),
            _vp_event("VP-002", "vp_complete", "2026-06-01T09:30:00"),
        ],
        mtime=1000.0,
    )
    # The CURRENT round: the rotation moved VP-001's vp_start into the
    # copy, and the live file kept the newer lines.
    _write_round_log(
        plan_dir,
        name="verification_1_20260607_100430.log.1",
        entries=[
            _vp_event("VP-001", "vp_start", "2026-06-07T10:04:30"),
        ],
        mtime=1500.0,
    )
    _write_round_log(
        plan_dir,
        name="verification_1_20260607_100430.log",
        entries=[
            _vp_event("VP-002", "vp_start", "2026-06-07T10:10:00"),
            _vp_event("VP-002", "vp_complete", "2026-06-07T10:20:00"),
        ],
        mtime=2000.0,
    )

    resp = client.get(f"/api/verification/{plan_id}/progress")
    assert resp.status_code == 200, resp.text
    body = resp.json()

    entries = {entry["id"]: entry for entry in body["vps"]}
    assert entries["VP-001"]["status"] == "running", (
        "a vp_start the rotation moved aside is still a running VP: "
        f"{entries['VP-001']}"
    )
    assert body["counts"]["in_progress"] == 1, (
        f"exactly one VP is running: {body['counts']}"
    )
    assert body["current_vp"] is not None
    assert body["current_vp"]["id"] == "VP-001"
    assert entries["VP-002"]["status"] == "pending"
