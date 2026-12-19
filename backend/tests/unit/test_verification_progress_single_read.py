"""The verification progress reads the row **once**, and the logs once.

Why these tests exist
---------------------
``GET /api/verification/{plan_id}/progress`` is on the hot path of the
scheduler's read model: the scheduler asks every live plan how many
verification points it is running, and the answer comes from this
endpoint.  On 2026-12-19 it took 0.35–0.7 seconds per plan, and the
profile said why:

* the ``plan_verification`` row was read **three times** per request,
  and every read decodes twelve JSON columns (0.23s);
* the round logs were scanned from the beginning every time — 5644
  ``json.loads`` calls (0.11s).

Both are functions of the state, and the state does not change between
two reads of it.  So the row is read once and handed around, and the
log scan is carried forward as long as the logs have not moved.

What this file holds down:

1. **One read of the row.**  One progress read reads the
   ``plan_verification`` row once — not twice, and not three times.
2. **The repair still runs, and still sees the row.**  The
   read-through self-heal is not skipped, and it is given the row that
   was read.
3. **A change is still seen.**  A row that changed between two reads
   is answered with the new value — the cache is not a blind spot.
4. **The log scan is carried forward, and forgotten when the logs
   move.**  A log that grew is scanned again; a log that did not is
   not.
"""

from __future__ import annotations

import json
import sys
from pathlib import Path
from typing import Any, Dict, List, Optional

import pytest

BACKEND_DIR = Path(__file__).resolve().parents[2]
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))

import server as _server  # noqa: E402  — imported first: the routes import it
import routes.verification as _routes_verification  # noqa: E402


PLAN_ID = "progress-single-read"


# ---------------------------------------------------------------------------
# The doubles
# ---------------------------------------------------------------------------


class _CountingVerificationRepo:
    """The verification repository, counting how often the row is read."""

    def __init__(self, row: Optional[Dict[str, Any]]) -> None:
        self.row = row
        self.current_calls = 0
        self.repair_calls = 0
        self.repair_row: Any = None

    def current(self, plan_id: str) -> Optional[Dict[str, Any]]:
        """The row — counted."""
        self.current_calls += 1
        return dict(self.row) if self.row is not None else None

    def summary(self, plan_id: str) -> Optional[Dict[str, Any]]:
        """The row, the way the production repository spells it."""
        return self.current(plan_id)

    def repair_stale_terminal_state(
        self, plan_id: str, row: Optional[Dict[str, Any]] = None
    ) -> Optional[str]:
        """The self-heal — and the row it was given."""
        self.repair_calls += 1
        self.repair_row = row
        return None


class _RoutingRepo:
    """The routing repository: the plan is in the verification phase."""

    def current(self, plan_id: str) -> Dict[str, Any]:
        """The plan's routing row."""
        return {"plan_id": plan_id, "current_phase": "verification_running"}


# ---------------------------------------------------------------------------
# The helpers
# ---------------------------------------------------------------------------


def _row(**overrides) -> Dict[str, Any]:
    """A ``plan_verification`` row, in the shape the reader expects."""
    row: Dict[str, Any] = {
        "plan_id": PLAN_ID,
        "verification_status": "running",
        "round": 1,
        "max_rounds": 3,
        "results": None,
        "verdicts": [],
        "progress_state": {
            "current_vp": "VP-001",
            "completed_vps": [],
            "failed_vps": [],
            "skipped_vps": [],
            "updated_at": "2026-12-19T00:00:00",
        },
        "execution_results": [],
        "runtime_state": {},
        "executor_state": {},
        "verification_stop_reason": None,
        "started_at": "2026-12-19T00:00:00",
        "updated_at": "2026-12-19T00:00:00",
    }
    row.update(overrides)
    return row


def _plan_dir(tmp_path: Path) -> Path:
    """A plan directory with the machine plan the reader reads."""
    plan_dir = tmp_path / "plans" / PLAN_ID
    plan_dir.mkdir(parents=True, exist_ok=True)
    (plan_dir / "verification_plan.json").write_text(
        json.dumps(
            {
                "verification_points": [
                    {"id": "VP-001", "title": "the first point"},
                    {"id": "VP-002", "title": "the second point"},
                ]
            }
        ),
        encoding="utf-8",
    )
    return plan_dir


def _body(repo: _CountingVerificationRepo, plan_dir: Path) -> Dict[str, Any]:
    """Build the progress answer against the given repository."""
    return _routes_verification._verification_progress_body(
        PLAN_ID,
        (None, _RoutingRepo(), None, repo, None),
    )


# ---------------------------------------------------------------------------
# 1 — one read of the row
# ---------------------------------------------------------------------------


def test_the_row_is_read_once(tmp_path: Path, monkeypatch) -> None:
    """One progress read reads the ``plan_verification`` row once."""
    _plan_dir(tmp_path)
    monkeypatch.setattr(
        _routes_verification._server, "_plan_dir", lambda plan_id: (
            tmp_path / "plans" / plan_id
        )
    )
    repo = _CountingVerificationRepo(_row())

    body = _body(repo, tmp_path / "plans" / PLAN_ID)

    assert repo.current_calls == 1, (
        "the verification row was read {0} times for one progress read; "
        "it is one row and it is decoded once".format(repo.current_calls)
    )
    assert body["plan_id"] == PLAN_ID


def test_the_repair_still_runs_and_is_given_the_row(
    tmp_path: Path, monkeypatch
) -> None:
    """The self-heal is not skipped, and it does not read the row again."""
    _plan_dir(tmp_path)
    monkeypatch.setattr(
        _routes_verification._server, "_plan_dir", lambda plan_id: (
            tmp_path / "plans" / plan_id
        )
    )
    repo = _CountingVerificationRepo(_row())

    _body(repo, tmp_path / "plans" / PLAN_ID)

    assert repo.repair_calls == 1, (
        "the read-through self-heal did not run: the answer would show a "
        "status the row does not have"
    )
    assert repo.repair_row is not None, (
        "the repair was not given the row that was read; it read the row "
        "a second time"
    )
    assert repo.current_calls == 1, (
        "the repair read the row a second time: {0} reads".format(
            repo.current_calls
        )
    )


# ---------------------------------------------------------------------------
# 2 — a change is still seen
# ---------------------------------------------------------------------------


def test_a_row_that_changed_is_answered_with_the_new_value(
    tmp_path: Path, monkeypatch
) -> None:
    """The row is read on every request, so a change is seen at once."""
    _plan_dir(tmp_path)
    monkeypatch.setattr(
        _routes_verification._server, "_plan_dir", lambda plan_id: (
            tmp_path / "plans" / plan_id
        )
    )
    repo = _CountingVerificationRepo(_row())

    first = _body(repo, tmp_path / "plans" / PLAN_ID)
    assert first["current_vp"]["id"] == "VP-001"

    repo.row = _row(
        progress_state={
            "current_vp": "VP-002",
            "completed_vps": ["VP-001"],
            "failed_vps": [],
            "skipped_vps": [],
            "updated_at": "2026-12-19T00:01:00",
        }
    )

    second = _body(repo, tmp_path / "plans" / PLAN_ID)
    assert second["current_vp"]["id"] == "VP-002", (
        "the changed row was not seen: {0}".format(second["current_vp"])
    )
    assert second["completed_vps"] == ["VP-001"]
    assert repo.current_calls == 2, (
        "the row was read {0} times for two reads".format(repo.current_calls)
    )


# ---------------------------------------------------------------------------
# 3 — the log scan is carried forward, and forgotten when the logs move
# ---------------------------------------------------------------------------


def _write_log(plan_dir: Path, name: str, entries: List[Dict[str, Any]]) -> Path:
    """Write a round log with the given entries."""
    logs = plan_dir / "logs"
    logs.mkdir(parents=True, exist_ok=True)
    path = logs / name
    with path.open("w", encoding="utf-8") as handle:
        for entry in entries:
            handle.write(json.dumps(entry) + "\n")
    return path


def _vp_start(vp_id: str, stamp: str) -> Dict[str, Any]:
    """One ``vp_start`` log entry."""
    return {
        "event_type": "vp_start",
        "verification_point_id": vp_id,
        "timestamp": stamp,
    }


def test_the_log_scan_is_carried_forward_and_forgotten_when_the_logs_move(
    tmp_path: Path,
) -> None:
    """A log that did not change is not scanned again; a log that grew is."""
    plan_dir = tmp_path / "plan"
    plan_dir.mkdir()
    log = _write_log(plan_dir, "verification_1_x.log", [_vp_start("VP-001", "t1")])

    first = _routes_verification._read_all_vp_starts(plan_dir)
    assert first == {"VP-001": "t1"}

    # The log has not moved: the answer is the answer, and the scan is
    # not repeated.
    second = _routes_verification._read_all_vp_starts(plan_dir)
    assert second == {"VP-001": "t1"}

    # The log grew: the new entry has to be seen.
    with log.open("a", encoding="utf-8") as handle:
        handle.write(json.dumps(_vp_start("VP-002", "t2")) + "\n")

    third = _routes_verification._read_all_vp_starts(plan_dir)
    assert third == {"VP-001": "t1", "VP-002": "t2"}, (
        "the grown log was not scanned again: {0}".format(third)
    )


def test_a_new_log_file_is_noticed(tmp_path: Path) -> None:
    """A log that was added is a change to the answer."""
    plan_dir = tmp_path / "plan"
    plan_dir.mkdir()
    _write_log(plan_dir, "verification_1_x.log", [_vp_start("VP-001", "t1")])

    first = _routes_verification._read_all_vp_starts(plan_dir)
    assert first == {"VP-001": "t1"}

    _write_log(plan_dir, "verification_2_x.log", [_vp_start("VP-002", "t2")])

    second = _routes_verification._read_all_vp_starts(plan_dir)
    assert second == {"VP-001": "t1", "VP-002": "t2"}, (
        "the added log was not noticed: {0}".format(second)
    )


def test_the_caller_gets_its_own_dictionary(tmp_path: Path) -> None:
    """A caller that changes the answer does not change it for the next one."""
    plan_dir = tmp_path / "plan"
    plan_dir.mkdir()
    _write_log(plan_dir, "verification_1_x.log", [_vp_start("VP-001", "t1")])

    first = _routes_verification._read_all_vp_starts(plan_dir)
    first.pop("VP-001")

    second = _routes_verification._read_all_vp_starts(plan_dir)
    assert second == {"VP-001": "t1"}, (
        "the caller changed the cache: {0}".format(second)
    )
