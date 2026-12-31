"""The live fact pump — the round's progress reaches the database **while it runs**.

Background (2026-12-22)
-----------------------
A verification round runs in a child process.  The child writes its
verdicts and its progress as **facts**; the parent is the one that
applies them to ``state.db``.  Until now the parent applied them **once,
after the child exited** — so a round that took ninety minutes showed an
empty ``plan_verification`` row for ninety minutes, ``/progress``
answered ``404 verification not started``, and the Feishu card showed
nothing at all.  The operator could not tell a running round from a dead
one.

So the parent now **pumps while the round runs**: every few seconds it
reads the facts that arrived and applies them.

What this file pins:

* **the live pump applies facts while the worker is still alive** — the
  database carries the round's verdicts and progress before the child
  exits;
* **every fact is applied exactly once** — the worker exits, the final
  pump runs, and no verdict is written twice;
* **the live pump reads incrementally** — it never re-parses the whole
  fact file (the file of a long plan grows past tens of megabytes);
* **the live pump does not move the round's stage** — the round is still
  *waiting for the worker*, and a pump that re-stamped the stage would
  make the stall check watch the wrong step;
* **a pump that fails does not break the wait** — the exit status is the
  fact, and the pump must neither interrupt nor delay it;
* **the sidecar cursor survives a restart** — a parent that lost its
  handle resumes where the live pump stopped, so a verdict is not
  appended twice.

The tests run against a real state database and real fact files: the
properties under test are properties of the seam between the two.
"""

from __future__ import annotations

import json
import sys
from pathlib import Path
from typing import Any, Dict, List, Optional

import pytest

_BACKEND_DIR = Path(__file__).resolve().parents[2]
if str(_BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(_BACKEND_DIR))

import executor_facts  # noqa: E402
import server as server_mod  # noqa: E402
import verification_round_stage  # noqa: E402
import verification_worker as worker  # noqa: E402
from routes import verification as routes_verification  # noqa: E402
from state_machine.db.connection import open as open_db  # noqa: E402
from state_machine.db.schema import migrate  # noqa: E402
from state_machine.repositories.verification_repository import (  # noqa: E402
    VerificationRepository,
)

pytestmark = pytest.mark.unit

#: The plan this file pumps facts for.  It is **not** a date-shaped id:
#: the privacy scan rejects those in new files.
PLAN_ID = "live-fact-pump-plan"


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


class _FakeProcess:
    """A child that stays alive until it is told to exit."""

    def __init__(self, exit_code: Optional[int] = None) -> None:
        self._exit_code = exit_code

    def poll(self) -> Optional[int]:
        return self._exit_code


class _FakeSpec:
    """The part of the executor spec the pump reads."""

    def __init__(self, plan_id: str, plan_dir: Path) -> None:
        self.plan_id = plan_id
        self.plan_dir = plan_dir


class _FakeHandle:
    """A live round's handle — the thing the parent's waiter holds."""

    def __init__(
        self, plan_dir: Path, *, exit_code: Optional[int] = None,
        fact_seq_start: int = 0,
    ) -> None:
        self.spec = _FakeSpec(PLAN_ID, plan_dir)
        self.process = _FakeProcess(exit_code)
        self.fact_seq_start = fact_seq_start
        self.pid = 4242


def _plan_dir(tmp_path: Path) -> Path:
    plan_dir = tmp_path / "plans" / PLAN_ID
    plan_dir.mkdir(parents=True, exist_ok=True)
    return plan_dir


def _state(tmp_path: Path) -> Path:
    """The path of a real state database with this plan's row in it."""
    db_path = tmp_path / "state.db"
    conn = open_db(db_path)
    try:
        migrate(conn)
        repo = VerificationRepository(conn)
        repo.insert(PLAN_ID, "running", round=2, max_rounds=3)
        conn.commit()
    finally:
        conn.close()
    return db_path


def _open_state(monkeypatch: Any, db_path: Path) -> None:
    """Point the route's state opener at this test's database.

    The opener hands out a **fresh** connection every time, exactly as
    the real one does — the route closes the connection when it is done
    with it, so a shared connection would be closed under the next
    caller.
    """
    from state_machine.repositories.routing_repository import (  # noqa: PLC0415
        RoutingRepository,
    )

    def _open():
        conn = open_db(db_path)
        return conn, RoutingRepository(conn), VerificationRepository(conn)

    monkeypatch.setattr(
        routes_verification._server, "_open_verification_state", _open,
    )


def _emit(plan_dir: Path, seq: int, kind: str, **fields: Any) -> None:
    """Write one fact row into the plan's fact file (the real emitter)."""
    emitter = executor_facts.FactEmitter(plan_dir, epoch=1, seq_start=seq - 1)
    emitter.emit({"kind": kind, **fields})


def _verdict_fact(plan_dir: Path, seq: int, vp_id: str) -> None:
    _emit(
        plan_dir, seq, worker.FACT_VERDICT_APPENDED,
        plan_id=PLAN_ID,
        verdict={"vp_id": vp_id, "status": "PASSED", "reasons": [], "evidence": {}},
    )


def _progress_fact(plan_dir: Path, seq: int, completed: List[str]) -> None:
    _emit(
        plan_dir, seq, worker.FACT_PROGRESS_UPDATED,
        plan_id=PLAN_ID,
        progress={
            "current_vp": completed[-1] if completed else None,
            "completed_vps": list(completed),
            "failed_vps": [],
            "skipped_vps": [],
        },
    )


def _row(db_path: Path) -> Dict[str, Any]:
    """The plan's row, read through a connection of its own."""
    conn = open_db(db_path)
    try:
        repo = VerificationRepository(conn)
        row = repo.current(PLAN_ID)
        assert row is not None, "the plan's row must be there"
        return row
    finally:
        conn.close()


def _verdicts(db_path: Path) -> List[Dict[str, Any]]:
    """The plan's verdicts, read from the ledger.

    2026-12-30: the verdicts live in ``plan_verdict_ledger`` (one row
    per verdict); the legacy ``plan_verification.verdicts`` column is
    empty from v8 on.
    """
    conn = open_db(db_path)
    try:
        return list(VerificationRepository(conn).verdicts(PLAN_ID))
    finally:
        conn.close()


# ---------------------------------------------------------------------------
# 1. The live pump applies facts while the worker is alive
# ---------------------------------------------------------------------------


def test_the_live_pump_applies_facts_while_the_worker_is_alive(
    tmp_path: Path, monkeypatch,
) -> None:
    """The round's verdicts and progress land **before** the child exits.

    This is the whole point of the live pump: a round that shows nothing
    until it ends is a round nobody can steer.
    """
    plan_dir = _plan_dir(tmp_path)
    db_path = _state(tmp_path)
    _open_state(monkeypatch, db_path)

    _verdict_fact(plan_dir, 1, "VP-001")
    _progress_fact(plan_dir, 2, ["VP-001"])

    handle = _FakeHandle(plan_dir)
    # The child stays alive; the budget runs out.
    exit_code = routes_verification.wait_verification_worker(
        handle, budget_seconds=0.2, pump_interval_seconds=0.0,
    )

    assert exit_code is None, (
        "the child is still running — the budget is what ends the wait, "
        "not the child"
    )

    verdicts = _verdicts(db_path)
    assert len(verdicts) == 1, (
        "the verdict must be in the database while the round is still "
        f"running — got {verdicts!r}"
    )
    assert verdicts[0]["vp_id"] == "VP-001"
    progress = _row(db_path)["progress_state"]
    assert isinstance(progress, dict) and progress, (
        f"the progress view must be there too — got {progress!r}"
    )
    assert progress["completed_vps"] == ["VP-001"]


def test_the_live_pump_writes_no_duplicate_verdict_after_the_exit(
    tmp_path: Path, monkeypatch,
) -> None:
    """The worker exits, the final pump runs, and nothing is written twice.

    A verdict applied twice is a verdict written twice — the count on the
    card would then say two of something the round concluded once.
    """
    plan_dir = _plan_dir(tmp_path)
    db_path = _state(tmp_path)
    _open_state(monkeypatch, db_path)

    _verdict_fact(plan_dir, 1, "VP-001")
    handle = _FakeHandle(plan_dir)

    # The live pump runs while the child is alive.
    routes_verification.wait_verification_worker(
        handle, budget_seconds=0.2, pump_interval_seconds=0.0,
    )
    assert len(_verdicts(db_path)) == 1

    # The child writes one more verdict and exits; the parent pumps again.
    _verdict_fact(plan_dir, 2, "VP-002")
    handle.process = _FakeProcess(0)
    exit_code = routes_verification.wait_verification_worker(
        handle, pump_interval_seconds=0.0,
    )
    assert exit_code == 0

    applied, last_seq, _report = routes_verification.pump_verification_facts(
        PLAN_ID, plan_dir, after_seq=routes_verification._fact_seq_cursor(handle),
    )

    assert applied == 1, (
        "the final pump applies only the fact that arrived after the live "
        f"pump — got {applied}"
    )
    assert last_seq == 2
    verdicts = _verdicts(db_path)
    assert [v["vp_id"] for v in verdicts] == ["VP-001", "VP-002"], (
        f"each verdict must be applied exactly once — got {verdicts!r}"
    )


# ---------------------------------------------------------------------------
# 2. The live pump reads incrementally
# ---------------------------------------------------------------------------


def test_the_live_pump_never_re_reads_the_whole_fact_file(
    tmp_path: Path, monkeypatch,
) -> None:
    """The live pump reads forward from its offset, not from the beginning.

    The fact file of a long plan grows past tens of megabytes; a parent
    that re-parses all of it every few seconds spends its time reading
    history instead of reading what is new.
    """
    plan_dir = _plan_dir(tmp_path)
    db_path = _state(tmp_path)
    _open_state(monkeypatch, db_path)

    def _boom(*args: Any, **kwargs: Any):
        raise AssertionError(
            "the live pump must not read the whole fact file — it reads "
            "forward from its byte offset"
        )

    monkeypatch.setattr(executor_facts, "read_facts", _boom)

    offsets: List[int] = []
    real_read = executor_facts.read_facts_from

    def _spy(path: Any, byte_offset: int = 0):
        offsets.append(int(byte_offset))
        return real_read(path, byte_offset=byte_offset)

    monkeypatch.setattr(executor_facts, "read_facts_from", _spy)

    _verdict_fact(plan_dir, 1, "VP-001")
    handle = _FakeHandle(plan_dir)
    routes_verification.wait_verification_worker(
        handle, budget_seconds=0.2, pump_interval_seconds=0.0,
    )
    first = len(offsets)
    assert first >= 1, "the live pump must read the fact file"

    _verdict_fact(plan_dir, 2, "VP-002")
    routes_verification.wait_verification_worker(
        handle, budget_seconds=0.2, pump_interval_seconds=0.0,
    )

    assert len(offsets) > first, "the second pump must read again"
    assert offsets[first] > 0, (
        f"the second read must start where the first stopped — got "
        f"{offsets[first]}"
    )
    assert offsets[first] == offsets[first - 1] or offsets[first] > 0


def test_the_live_pump_reads_only_what_arrived(tmp_path: Path, monkeypatch) -> None:
    """A second batch of facts is read from the offset, not from the top."""
    plan_dir = _plan_dir(tmp_path)
    db_path = _state(tmp_path)
    _open_state(monkeypatch, db_path)

    _verdict_fact(plan_dir, 1, "VP-001")
    handle = _FakeHandle(plan_dir)
    routes_verification.wait_verification_worker(
        handle, budget_seconds=0.2, pump_interval_seconds=0.0,
    )

    _verdict_fact(plan_dir, 2, "VP-002")
    applied, last_seq, _report, new_offset = (
        routes_verification.pump_verification_facts_incremental(
            PLAN_ID, plan_dir,
            after_seq=routes_verification._fact_seq_cursor(handle),
            after_offset=routes_verification._fact_offset_cursor(handle),
        )
    )

    assert applied == 1, "only the new fact is applied"
    assert last_seq == 2
    assert new_offset == (plan_dir / executor_facts.FACTS_FILENAME).stat().st_size
    assert [v["vp_id"] for v in _verdicts(db_path)] == ["VP-001", "VP-002"]


# ---------------------------------------------------------------------------
# 3. The live pump does not move the round's stage
# ---------------------------------------------------------------------------


def test_the_live_pump_leaves_the_stage_on_waiting_worker_exit(
    tmp_path: Path, monkeypatch,
) -> None:
    """The round is still waiting for the worker — the stage must say so.

    The stage names the step the round is in.  A live pump that
    re-stamped it would make the round look like it had moved on (into
    "applying verdicts") when it had not, and the stall check would then
    watch the wrong thing.
    """
    plan_dir = _plan_dir(tmp_path)
    db_path = _state(tmp_path)
    _open_state(monkeypatch, db_path)

    verification_round_stage.mark_stage(
        plan_dir, PLAN_ID, "waiting_worker_exit",
    )
    _verdict_fact(plan_dir, 1, "VP-001")
    _progress_fact(plan_dir, 2, ["VP-001"])

    handle = _FakeHandle(plan_dir)
    routes_verification.wait_verification_worker(
        handle, budget_seconds=0.2, pump_interval_seconds=0.0,
    )

    record = verification_round_stage.read_stage(plan_dir)
    assert record is not None
    assert record["stage"] == "waiting_worker_exit", (
        "the live pump must not re-stamp the round's stage — it applied "
        f"facts, it did not move the round on: {record!r}"
    )


def test_the_live_pump_writes_no_stage_marks_at_all(
    tmp_path: Path, monkeypatch,
) -> None:
    """With no stage to begin with, the live pump writes none.

    The final pump (after the worker exits) is the one that marks the
    stages; the live one must not.
    """
    plan_dir = _plan_dir(tmp_path)
    db_path = _state(tmp_path)
    _open_state(monkeypatch, db_path)

    marks: List[str] = []
    real_mark = verification_round_stage.mark_stage

    def _spy(plan_dir_: Any, plan_id: Any, stage: Any, **details: Any) -> None:
        marks.append(str(stage))
        return real_mark(plan_dir_, plan_id, stage, **details)

    monkeypatch.setattr(verification_round_stage, "mark_stage", _spy)

    _verdict_fact(plan_dir, 1, "VP-001")
    handle = _FakeHandle(plan_dir)
    routes_verification.wait_verification_worker(
        handle, budget_seconds=0.2, pump_interval_seconds=0.0,
    )

    assert marks == [], (
        f"the live pump must not mark any stage — got {marks!r}"
    )


# ---------------------------------------------------------------------------
# 4. A pump that fails does not break the wait
# ---------------------------------------------------------------------------


def test_a_failing_pump_does_not_change_the_exit_status(
    tmp_path: Path, monkeypatch,
) -> None:
    """The exit status is the fact; a broken pump must not swallow it."""
    plan_dir = _plan_dir(tmp_path)
    db_path = _state(tmp_path)
    _open_state(monkeypatch, db_path)

    def _boom(*args: Any, **kwargs: Any):
        raise RuntimeError("the pump could not read the fact file")

    monkeypatch.setattr(
        routes_verification, "pump_verification_facts_incremental", _boom,
    )

    handle = _FakeHandle(plan_dir, exit_code=0)
    exit_code = routes_verification.wait_verification_worker(
        handle, pump_interval_seconds=0.0,
    )

    assert exit_code == 0, (
        "the child's own exit status is the fact — a pump that raised must "
        f"not change it (got {exit_code!r})"
    )


def test_a_failing_pump_does_not_stop_the_wait(
    tmp_path: Path, monkeypatch,
) -> None:
    """A pump that raises every time must not turn the wait into an error."""
    plan_dir = _plan_dir(tmp_path)
    db_path = _state(tmp_path)
    _open_state(monkeypatch, db_path)

    def _boom(*args: Any, **kwargs: Any):
        raise RuntimeError("the pump could not read the fact file")

    monkeypatch.setattr(
        routes_verification, "pump_verification_facts_incremental", _boom,
    )

    handle = _FakeHandle(plan_dir)
    exit_code = routes_verification.wait_verification_worker(
        handle, budget_seconds=0.2, pump_interval_seconds=0.0,
    )

    assert exit_code is None, (
        "the wait must end on the budget, not on the pump's exception"
    )


# ---------------------------------------------------------------------------
# 5. The sidecar cursor survives a restart
# ---------------------------------------------------------------------------


def test_the_live_pump_writes_the_cursor_sidecar(
    tmp_path: Path, monkeypatch,
) -> None:
    """The cursor lands on disk — a restart needs it."""
    plan_dir = _plan_dir(tmp_path)
    db_path = _state(tmp_path)
    _open_state(monkeypatch, db_path)

    _verdict_fact(plan_dir, 1, "VP-001")
    handle = _FakeHandle(plan_dir)
    routes_verification.wait_verification_worker(
        handle, budget_seconds=0.2, pump_interval_seconds=0.0,
    )

    sidecar = plan_dir / routes_verification.FACT_PUMP_CURSOR_FILENAME
    assert sidecar.exists(), "the live pump must leave its cursor on disk"
    payload = json.loads(sidecar.read_text(encoding="utf-8"))
    assert payload["last_seq"] == 1
    assert payload["offset"] > 0


def test_the_reap_resumes_from_the_sidecar_when_the_handle_is_gone(
    tmp_path: Path, monkeypatch,
) -> None:
    """A restart that lost the handle must not apply a verdict twice.

    The sidecar is the second witness of "where the facts got to".  The
    reaper takes the **larger** of the persisted routing cursor and the
    sidecar's cursor: skipping a fact that was never applied loses it,
    and applying one twice writes it twice.
    """
    plan_dir = _plan_dir(tmp_path)
    db_path = _state(tmp_path)
    _open_state(monkeypatch, db_path)

    _verdict_fact(plan_dir, 1, "VP-001")
    handle = _FakeHandle(plan_dir)
    routes_verification.wait_verification_worker(
        handle, budget_seconds=0.2, pump_interval_seconds=0.0,
    )
    assert len(_verdicts(db_path)) == 1

    # The parent restarts: the handle is gone, the routing cursor knows
    # nothing, but the sidecar does.
    monkeypatch.setattr(
        routes_verification, "_routing_last_applied_seq", lambda plan_id: None,
    )
    seen: List[int] = []
    real_pump = routes_verification.pump_verification_facts

    def _spy(plan_id: str, directory: Any, *, after_seq: int = 0):
        seen.append(int(after_seq))
        return real_pump(plan_id, directory, after_seq=after_seq)

    monkeypatch.setattr(routes_verification, "pump_verification_facts", _spy)
    monkeypatch.setattr(server_mod, "_process_of", lambda state: _FakeProcess(0))
    monkeypatch.setattr(
        server_mod, "_plan_dir", lambda plan_id: plan_dir,
    )
    monkeypatch.setattr(
        server_mod, "_verification_worker_handle", lambda plan_id: None,
    )
    monkeypatch.setattr(
        server_mod, "_round_is_invalidated", lambda plan_id, token: False,
    )
    monkeypatch.setattr(
        server_mod, "_persist_verification_terminal", lambda *a, **k: None,
    )
    monkeypatch.setattr(server_mod, "_clear_verification_handle", lambda plan_id: None)
    monkeypatch.setattr(
        server_mod, "_release_verification_connection", lambda plan_id: None,
    )
    monkeypatch.setattr(
        routes_verification, "finish_verification_stage", lambda *a, **k: None,
    )
    import executor_runtime  # noqa: PLC0415 — local import on purpose
    monkeypatch.setattr(executor_runtime, "wait_and_record", lambda handle: None)

    outcome = routes_verification.reap_verification_round(
        PLAN_ID, {"epoch": 1, "token": "token-live-pump"},
    )

    assert outcome is not None
    assert seen == [1], (
        "the reaper must resume from the sidecar's cursor — otherwise the "
        f"verdict is applied a second time (after_seq={seen!r})"
    )
    assert [v["vp_id"] for v in _verdicts(db_path)] == ["VP-001"], (
        "the verdict must be applied exactly once across the restart"
    )


def test_the_reap_takes_the_larger_of_the_two_cursors(
    tmp_path: Path, monkeypatch,
) -> None:
    """The persisted routing cursor wins when it is further along.

    The larger cursor is the one that cannot lose a fact: skipping one
    that was never applied loses it, applying one twice writes it twice.
    """
    plan_dir = _plan_dir(tmp_path)
    db_path = _state(tmp_path)
    _open_state(monkeypatch, db_path)

    _verdict_fact(plan_dir, 1, "VP-001")
    handle = _FakeHandle(plan_dir)
    routes_verification.wait_verification_worker(
        handle, budget_seconds=0.2, pump_interval_seconds=0.0,
    )

    monkeypatch.setattr(
        routes_verification, "_routing_last_applied_seq", lambda plan_id: 9,
    )
    seen: List[int] = []
    real_pump = routes_verification.pump_verification_facts

    def _spy(plan_id: str, directory: Any, *, after_seq: int = 0):
        seen.append(int(after_seq))
        return real_pump(plan_id, directory, after_seq=after_seq)

    monkeypatch.setattr(routes_verification, "pump_verification_facts", _spy)
    monkeypatch.setattr(server_mod, "_process_of", lambda state: _FakeProcess(0))
    monkeypatch.setattr(server_mod, "_plan_dir", lambda plan_id: plan_dir)
    monkeypatch.setattr(
        server_mod, "_verification_worker_handle", lambda plan_id: None,
    )
    monkeypatch.setattr(
        server_mod, "_round_is_invalidated", lambda plan_id, token: False,
    )
    monkeypatch.setattr(
        server_mod, "_persist_verification_terminal", lambda *a, **k: None,
    )
    monkeypatch.setattr(server_mod, "_clear_verification_handle", lambda plan_id: None)
    monkeypatch.setattr(
        server_mod, "_release_verification_connection", lambda plan_id: None,
    )
    monkeypatch.setattr(
        routes_verification, "finish_verification_stage", lambda *a, **k: None,
    )
    import executor_runtime  # noqa: PLC0415 — local import on purpose
    monkeypatch.setattr(executor_runtime, "wait_and_record", lambda handle: None)

    routes_verification.reap_verification_round(
        PLAN_ID, {"epoch": 1, "token": "token-live-pump-2"},
    )

    assert seen == [9], (
        "the persisted cursor is further along than the sidecar — the "
        f"larger one wins (after_seq={seen!r})"
    )


# ---------------------------------------------------------------------------
# 6. The round's report survives a live pump that took it
# ---------------------------------------------------------------------------
#
# 2027-01-01.  The live pump ticks while the child is still running, and
# a tick that lands between "the child wrote its report" and "the child
# exited" takes the report with it: the pump that runs after the exit
# reads nothing, because the cursor says the report is applied.
#
# The round then reads as "measured nothing" — and a post-repair round
# that reads that way fails the whole plan.

#: The report the round measured — recognisable at a glance.
ROUND_REPORT: Dict[str, Any] = {
    "overall_status": "FAILED",
    "verification_points": [{"vp_id": "VP-001", "status": "FAILED"}],
}


def _report_fact(
    plan_dir: Path, seq: int, report: Dict[str, Any], *, round_number: int = 1,
) -> None:
    """The round's report, as the child writes it."""
    _emit(
        plan_dir, seq, worker.FACT_ROUND_REPORT,
        plan_id=PLAN_ID,
        round=round_number,
        report={"report": report},
    )


class _RacingProcess:
    """A child that is alive for the first poll and gone by the second.

    The live pump's tick falls between those two polls — the window the
    race lives in: the report is on disk, the child is still running,
    and the pump takes the report.
    """

    def __init__(self) -> None:
        self._polls = 0

    def poll(self) -> Optional[int]:
        self._polls += 1
        return None if self._polls == 1 else 0


def _stub_the_round(monkeypatch: Any, handle: Any) -> None:
    """Make the round's child and its bookkeeping harmless.

    The **pumps are not stubbed**: the race is a property of the pump,
    so the pump has to be the real one.  Only the interval changes — a
    zero interval puts the tick on every poll, where the production
    interval of five seconds makes it a matter of luck.
    """
    monkeypatch.setattr(
        routes_verification, "spawn_verification_worker",
        lambda *a, **k: handle,
    )
    real_wait = routes_verification.wait_verification_worker

    def _wait(handle_: Any, *, budget_seconds: Any = None, **kwargs: Any) -> Any:
        return real_wait(
            handle_, budget_seconds=budget_seconds, pump_interval_seconds=0.0,
        )

    monkeypatch.setattr(routes_verification, "wait_verification_worker", _wait)
    monkeypatch.setattr(
        routes_verification, "_release_worker_sandbox", lambda handle: None,
    )
    import executor_runtime  # noqa: PLC0415 — local import on purpose
    monkeypatch.setattr(executor_runtime, "wait_and_record", lambda handle: None)


def _stub_the_round_without_the_live_pump(monkeypatch: Any, handle: Any) -> None:
    """The round's child, without the live pump.

    This is the parent that **lost the handle** — a restart — whose
    round's facts the cursor has already passed.  The live pump never
    ran, so there is no copy of the report on the handle, and the fact
    file is the only witness the round has left.
    """
    monkeypatch.setattr(
        routes_verification, "spawn_verification_worker",
        lambda *a, **k: handle,
    )
    monkeypatch.setattr(
        routes_verification, "wait_verification_worker",
        lambda handle, budget_seconds=None: 0,
    )
    monkeypatch.setattr(
        routes_verification, "_release_worker_sandbox", lambda handle: None,
    )
    import executor_runtime  # noqa: PLC0415 — local import on purpose
    monkeypatch.setattr(executor_runtime, "wait_and_record", lambda handle: None)


def test_the_round_report_survives_a_live_pump_that_took_it(
    tmp_path: Path, monkeypatch,
) -> None:
    """The report the live pump took must still reach the parent.

    This goes through the production entry point
    (``routes.verification.run_verification_round_in_child``): a case
    that called the pump directly would be green whether or not the
    round was wired to it.
    """
    plan_dir = _plan_dir(tmp_path)
    db_path = _state(tmp_path)
    _open_state(monkeypatch, db_path)

    # The child wrote its report and is still running.
    _report_fact(plan_dir, 1, ROUND_REPORT)

    handle = _FakeHandle(plan_dir)
    handle.process = _RacingProcess()
    _stub_the_round(monkeypatch, handle)

    # What the pump after the exit found.
    payloads: List[Any] = []
    real_pump = routes_verification.pump_verification_facts

    def _spy(plan_id: str, directory: Any, *, after_seq: int = 0):
        applied, last_seq, payload = real_pump(
            plan_id, directory, after_seq=after_seq,
        )
        payloads.append(payload)
        return applied, last_seq, payload

    monkeypatch.setattr(routes_verification, "pump_verification_facts", _spy)

    outcome = routes_verification.run_verification_round_in_child(
        PLAN_ID, plan_dir, plan_dir.parent,
        round_number=1, token="tok", epoch=1,
    )

    assert outcome.get("status") == "round_finished", f"got {outcome!r}"
    assert getattr(handle, "fact_seq_applied", 0) == 1, (
        "the live pump must have applied the report fact — it is the "
        "pump that took it (cursor="
        f"{getattr(handle, 'fact_seq_applied', 0)!r})"
    )
    assert payloads == [None], (
        "the race must actually happen — the pump after the exit has to "
        f"find nothing, or this case proves nothing (got {payloads!r})"
    )
    assert outcome.get("report") == ROUND_REPORT, (
        "the round measured something — the report has to reach the "
        "parent whatever the pump did with it (got "
        f"{outcome.get('report')!r})"
    )


def test_the_live_pump_keeps_the_round_report_on_the_handle(
    tmp_path: Path, monkeypatch,
) -> None:
    """The live pump must not swallow the round's report.

    The report is a fact like any other, and the live pump applies
    facts — so the pump that runs after the exit finds nothing, and the
    round reads as "measured nothing".  The pump keeps its copy of the
    report on the handle, where the round can still reach it.
    """
    plan_dir = _plan_dir(tmp_path)
    db_path = _state(tmp_path)
    _open_state(monkeypatch, db_path)

    _report_fact(plan_dir, 1, ROUND_REPORT)
    handle = _FakeHandle(plan_dir)

    applied, last_seq = routes_verification._live_pump_facts(handle)

    assert applied == 1, (
        f"the live pump must apply the report fact — got {applied}"
    )
    assert last_seq == 1
    assert getattr(handle, "round_report", None) == ROUND_REPORT, (
        "the live pump must keep the report it consumed — the pump after "
        "the exit will not find it again"
    )


def test_the_round_falls_back_to_the_handle_when_the_file_offers_nothing(
    tmp_path: Path, monkeypatch,
) -> None:
    """The handle's copy of the report is the parent's own word.

    The fact file is the **last** resort; this case says the handle's
    copy answers when the file has nothing left to offer — a plan
    directory that was trimmed, a fact file that was rotated away.
    """
    plan_dir = _plan_dir(tmp_path)
    db_path = _state(tmp_path)
    _open_state(monkeypatch, db_path)

    _report_fact(plan_dir, 1, ROUND_REPORT)

    handle = _FakeHandle(plan_dir)
    handle.process = _RacingProcess()
    _stub_the_round(monkeypatch, handle)

    monkeypatch.setattr(
        routes_verification, "_last_round_report_fact",
        lambda plan_dir, **kwargs: None,
    )

    outcome = routes_verification.run_verification_round_in_child(
        PLAN_ID, plan_dir, plan_dir.parent,
        round_number=1, token="tok", epoch=1,
    )

    assert outcome.get("status") == "round_finished", f"got {outcome!r}"
    assert outcome.get("report") == ROUND_REPORT, (
        "the handle carried the report — the round has to answer with it "
        f"(got {outcome.get('report')!r})"
    )


def test_the_round_reads_the_report_off_the_fact_file_when_the_handle_is_gone(
    tmp_path: Path, monkeypatch,
) -> None:
    """A parent that lost the handle still gets the report.

    The cursor says what has been **applied**, not what has been
    **written** — and a restart that lost the handle has no copy of the
    report to fall back on.  The fact file still has it.
    """
    plan_dir = _plan_dir(tmp_path)
    db_path = _state(tmp_path)
    _open_state(monkeypatch, db_path)

    _report_fact(plan_dir, 1, ROUND_REPORT)

    # The round's facts start at 1 and the cursor has passed them: the
    # pump finds nothing, and the handle carries no report.
    handle = _FakeHandle(plan_dir, fact_seq_start=1)
    _stub_the_round_without_the_live_pump(monkeypatch, handle)

    outcome = routes_verification.run_verification_round_in_child(
        PLAN_ID, plan_dir, plan_dir.parent,
        round_number=1, token="tok", epoch=1,
    )

    assert outcome.get("status") == "round_finished", f"got {outcome!r}"
    assert outcome.get("report") == ROUND_REPORT, (
        "the report is still on disk — the cursor says what was applied, "
        f"not what was written (got {outcome.get('report')!r})"
    )


def test_the_last_resort_answers_with_this_rounds_report(
    tmp_path: Path, monkeypatch,
) -> None:
    """The fact file accumulates over the whole plan.

    An earlier round's report is not this round's answer — the round
    number is what tells them apart, and the last resort has to answer
    with the round that asked.
    """
    plan_dir = _plan_dir(tmp_path)
    db_path = _state(tmp_path)
    _open_state(monkeypatch, db_path)

    _report_fact(plan_dir, 1, {"overall_status": "PASSED"}, round_number=1)
    _report_fact(plan_dir, 2, {"overall_status": "FAILED"}, round_number=2)

    # The cursor has passed both reports, so the pump finds nothing.
    handle = _FakeHandle(plan_dir, fact_seq_start=2)
    _stub_the_round_without_the_live_pump(monkeypatch, handle)

    outcome = routes_verification.run_verification_round_in_child(
        PLAN_ID, plan_dir, plan_dir.parent,
        round_number=1, token="tok", epoch=1,
    )

    assert outcome.get("report") == {"overall_status": "PASSED"}, (
        "the round must answer with ITS OWN report — an earlier round's "
        f"report is not this round's answer (got {outcome.get('report')!r})"
    )


def test_a_round_that_measured_nothing_still_reports_nothing(
    tmp_path: Path, monkeypatch,
) -> None:
    """The guard the fix must not weaken.

    A round that really wrote no report measured nothing, and the parent
    has to say so: the post-repair callback answers that with a crash
    verdict, and a round that measured nothing deserves it.
    """
    plan_dir = _plan_dir(tmp_path)
    db_path = _state(tmp_path)
    _open_state(monkeypatch, db_path)

    handle = _FakeHandle(plan_dir)
    handle.process = _RacingProcess()
    _stub_the_round(monkeypatch, handle)

    outcome = routes_verification.run_verification_round_in_child(
        PLAN_ID, plan_dir, plan_dir.parent,
        round_number=1, token="tok", epoch=1,
    )

    assert outcome.get("status") == "round_finished", f"got {outcome!r}"
    assert outcome.get("report") is None, (
        "a round that wrote no report measured nothing — the fix must not "
        f"invent one (got {outcome.get('report')!r})"
    )
