"""The late fact, at the level of the running system.

A fact about a plan — "the executor finished", "the executor is still
alive", "the round failed" — arrives *after* the plan has moved on.
The executor woke up after its generation was superseded, the round
came back from a call that took longer than the plan's lease, the
watchdog wrote a verdict for a round that had already been replaced.

Such a fact must be **discarded**: the phase neither advances nor
retreats, the version does not move, and the attempt leaves a trace so
that an operator can see that the late fact really happened.

What this file pins down, at the level of the system rather than of the
authority's unit tests:

* the **recovery scan** — the parent process asking whether the
  generation that owned the plan is still alive — writes an inferred
  ending that carries the **original** epoch, and the fact that
  follows the inference is discarded;
* the discard holds for **every kind of executor**: the one that runs
  the plan's tasks, the one that runs the repairs, and the one that
  judges the result;
* a **renewal** and a **binding** from a superseded generation are
  discarded too — they are the two writes that keep a plan alive, and
  a late one of those is how a plan stays alive that nobody is working
  on;
* the **production writer** — ``server._persist_verification_terminal``,
  the function every verification and repair round ends with — refuses
  the late fact and leaves the plan's row and the plan's verification
  row exactly as they were.

The liveness questions are answered by a REAL process: a real child,
terminated and reaped, so the kernel's answer about its pid is the
answer the assertion is about.
"""

from __future__ import annotations

import json
import sqlite3
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest

from state_authority import (
    ReasonCode,
    STAGE_ROLES,
    bind_pid,
    finish_stage,
    renew_lease,
    start_stage,
)


# ---------------------------------------------------------------------------
# The marker the cases that drive a real process carry
# ---------------------------------------------------------------------------

# ``backend/pytest.ini`` — the config a ``backend/tests`` run resolves —
# runs pytest with ``--strict-markers``, and pytest checks a marker at
# the moment it is *used*, so a case that carries a marker the governing
# config does not declare aborts collection for its whole module.  The
# module registers the marker with the live config before it uses it —
# the pattern ``backend/tests/unit/test_stage_lifecycle.py``
# established for ``needs_real_process``.
_NEEDS_REAL_PROCESS_DESCRIPTION = (
    "needs_real_process: cases that drive a real server / real subprocess / "
    "real repository rather than a fixture double, so they need a quiet "
    "machine and a port to themselves."
)


def _register_needs_real_process_marker() -> None:
    """Declare the ``needs_real_process`` marker with the live pytest config."""
    config = getattr(pytest.mark, "_config", None)
    if config is None:  # pragma: no cover - a collection always has a config
        return
    known = {
        line.split(":")[0].split("(")[0].strip()
        for line in config.getini("markers")
    }
    if "needs_real_process" not in known:
        config.addinivalue_line("markers", _NEEDS_REAL_PROCESS_DESCRIPTION)


_register_needs_real_process_marker()

_NEEDS_REAL_PROCESS = pytest.mark.needs_real_process


# ---------------------------------------------------------------------------
# Reading the row back
# ---------------------------------------------------------------------------


def _routing_row(state_db: Path, plan_id: str) -> dict[str, Any]:
    """The ``plan_routing`` row of ``plan_id`` as a plain dict."""
    conn = sqlite3.connect(str(state_db))
    conn.row_factory = sqlite3.Row
    try:
        row = conn.execute(
            "SELECT * FROM plan_routing WHERE plan_id = ?", (plan_id,)
        ).fetchone()
        return dict(row) if row is not None else {}
    finally:
        conn.close()


def _audit_rows(state_db: Path, plan_id: str) -> list[dict[str, Any]]:
    """Every ``state_audit`` row of ``plan_id``, oldest first."""
    conn = sqlite3.connect(str(state_db))
    conn.row_factory = sqlite3.Row
    try:
        rows = conn.execute(
            "SELECT * FROM state_audit WHERE plan_id = ? ORDER BY rowid",
            (plan_id,),
        ).fetchall()
        return [dict(row) for row in rows]
    finally:
        conn.close()


def _audit_detail(row: dict[str, Any]) -> dict[str, Any]:
    """The ``detail`` column of an audit row, decoded."""
    raw = row.get("detail")
    if not raw:
        return {}
    try:
        value = json.loads(raw)
    except (TypeError, ValueError):
        return {}
    return value if isinstance(value, dict) else {}


def _stale_audit(state_db: Path, plan_id: str) -> list[dict[str, Any]]:
    """The rows that say a fact was discarded for being late."""
    return [
        row
        for row in _audit_rows(state_db, plan_id)
        if row["reason_code"] == ReasonCode.STALE_EPOCH.value
    ]


def _verification_row(state_db: Path, plan_id: str) -> dict[str, Any]:
    """The ``plan_verification`` row of ``plan_id`` as a plain dict."""
    conn = sqlite3.connect(str(state_db))
    conn.row_factory = sqlite3.Row
    try:
        row = conn.execute(
            "SELECT * FROM plan_verification WHERE plan_id = ?", (plan_id,)
        ).fetchone()
        return dict(row) if row is not None else {}
    finally:
        conn.close()


def _open_a_verification_round(state_db: Path, plan_id: str) -> None:
    """Give ``plan_id`` the verification round the terminal write records.

    The harness plan carries a routing row but no verification row, and
    a round cannot be recorded against a plan that has none.  The row is
    seeded so that the verdict's ABSENCE afterwards means "the fact was
    discarded" rather than "there was nowhere to put it".
    """
    from state_machine.db.connection import open as open_db
    from state_machine.db.schema import migrate
    from state_machine.repositories.verification_repository import (
        VerificationRepository,
    )

    conn = open_db(str(state_db))
    try:
        migrate(conn)
        VerificationRepository(conn).init_round(plan_id, round_n=1, max_rounds=3)
    finally:
        conn.close()


# ---------------------------------------------------------------------------
# A real child process
# ---------------------------------------------------------------------------


def _spawn_child(seconds: float = 30.0) -> subprocess.Popen:
    """A child process that stays alive for ``seconds``."""
    return subprocess.Popen(
        [sys.executable, "-c", f"import time; time.sleep({seconds})"],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )


def _stop_child(child: subprocess.Popen) -> None:
    """Stop the child and reap it, so its pid is gone for good.

    Reaping is the part that matters: a child that has exited but has
    not been waited for is still a row in the process table, and a pid
    that is still there is a pid the authority is right to call alive.
    """
    if child.poll() is None:
        child.terminate()
    try:
        child.wait(timeout=10)
    except subprocess.TimeoutExpired:  # pragma: no cover - a stuck child
        child.kill()
        child.wait(timeout=10)


# ---------------------------------------------------------------------------
# The recovery scan
# ---------------------------------------------------------------------------


@_NEEDS_REAL_PROCESS
def test_the_recovery_scan_infers_the_ending_with_the_original_epoch(
    isolated_data_root, make_plan
) -> None:
    """The scan's own ending carries the epoch it was made from.

    The parent process finds a plan whose executor is gone and whose
    lease has run out.  Nobody is going to write the ending any more,
    so the parent writes it — and it writes it as the generation that
    was still in charge, not as a new one.  The epoch in the audit row
    is the ORIGINAL epoch: that is the generation the inference was
    made about, and it is the number a late fact has to be compared
    against.
    """
    plan_id = make_plan(
        phase="executing", version=3, epoch=1, lease="2020-01-01T00:00:00Z"
    )

    child = _spawn_child()
    try:
        handle = start_stage(plan_id, role="execution")
        bound = bind_pid(
            handle, pid=child.pid, started_at="2026-11-12T10:00:00Z"
        )
        assert bound.ok is True

        _stop_child(child)
        assert child.poll() is not None

        result = renew_lease(handle, expires_at="2026-11-12T10:05:00Z")

        assert result.ok is False
        assert result.code is ReasonCode.EXECUTOR_EXITED

        row = _routing_row(isolated_data_root.state_db, plan_id)
        # The plan is terminal: nobody is working on it any more.
        assert row["current_phase"] == "failed"
        # The generation is retired, so a late executor holding the old
        # handle cannot write anything.
        assert row["executor_epoch"] == handle.epoch + 1
        assert row["executor_token"] is None

        inferences = [
            row_
            for row_ in _audit_rows(isolated_data_root.state_db, plan_id)
            if _audit_detail(row_).get("inferred") == "terminal"
        ]
        assert len(inferences) == 1
        # The epoch the inference was made FROM — not the epoch it left
        # behind.
        assert inferences[0]["epoch"] == handle.epoch
    finally:
        _stop_child(child)


@_NEEDS_REAL_PROCESS
def test_the_fact_that_follows_the_inference_is_discarded(
    isolated_data_root, make_plan
) -> None:
    """The executor that comes back after the scan finds nothing to say.

    The inference ended the plan and retired the generation.  The
    executor wakes up with a fact of its own — "I finished" — and that
    fact belongs to a generation that no longer exists.  It is
    discarded: the phase stays where the scan put it, and the version
    does not move.
    """
    plan_id = make_plan(
        phase="executing", version=3, epoch=1, lease="2020-01-01T00:00:00Z"
    )

    child = _spawn_child()
    try:
        handle = start_stage(plan_id, role="execution")
        bind_pid(handle, pid=child.pid, started_at="2026-11-12T10:00:00Z")

        _stop_child(child)
        assert child.poll() is not None

        scan = renew_lease(handle, expires_at="2026-11-12T10:05:00Z")
        assert scan.code is ReasonCode.EXECUTOR_EXITED

        before = _routing_row(isolated_data_root.state_db, plan_id)

        result = finish_stage(
            handle, outcome="completed", target_phase="completed"
        )

        assert result.ok is False
        assert result.code is ReasonCode.STALE_EPOCH

        after = _routing_row(isolated_data_root.state_db, plan_id)
        # The phase neither advances nor retreats: the late fact wanted
        # "completed", the plan stays where the scan left it.
        assert after["current_phase"] == before["current_phase"] == "failed"
        assert after["version"] == before["version"]

        refusals = _stale_audit(isolated_data_root.state_db, plan_id)
        assert len(refusals) == 1
        detail = _audit_detail(refusals[0])
        assert detail["expected_epoch"] == handle.epoch
        assert detail["current_epoch"] == before["executor_epoch"]
    finally:
        _stop_child(child)


# ---------------------------------------------------------------------------
# Every kind of executor
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("role", STAGE_ROLES)
def test_a_late_fact_is_discarded_for_every_kind_of_executor(
    isolated_data_root, make_plan, role: str
) -> None:
    """The guard is the same for the three kinds, and it covers all three.

    The execution stage, the repair stage and the verification stage
    each get their own generation, and each of them can be overtaken by
    the next.  A late ending from any of them is discarded the same way:
    the phase does not move, the version does not move, and the attempt
    is audited with the epoch it carried and the epoch that is current.
    """
    plan_id = make_plan(phase="executing", version=3, epoch=1)

    first = start_stage(plan_id, role=role)
    # The next generation takes over.
    second = start_stage(plan_id, role=role)

    before = _routing_row(isolated_data_root.state_db, plan_id)

    result = finish_stage(first, outcome="failed", target_phase="failed")

    assert result.ok is False
    assert result.code is ReasonCode.STALE_EPOCH
    assert result.phase == before["current_phase"]

    after = _routing_row(isolated_data_root.state_db, plan_id)
    assert after["current_phase"] == before["current_phase"] == "executing"
    assert after["version"] == before["version"]
    assert after["executor_epoch"] == second.epoch

    refusals = _stale_audit(isolated_data_root.state_db, plan_id)
    assert len(refusals) == 1
    detail = _audit_detail(refusals[0])
    assert detail["expected_epoch"] == first.epoch
    assert detail["current_epoch"] == second.epoch


def test_a_renewal_from_a_superseded_generation_is_discarded(
    isolated_data_root, make_plan
) -> None:
    """A late renewal cannot keep the plan alive.

    The renewal is the write that says "somebody is still working on
    this plan".  A renewal from a generation that has been superseded
    says exactly the opposite of the truth — nobody is working on it,
    the plan moved on — so it is discarded and the lease keeps the
    value it had.
    """
    plan_id = make_plan(phase="executing", version=3, epoch=1)

    first = start_stage(plan_id, role="execution")
    start_stage(plan_id, role="execution")

    before = _routing_row(isolated_data_root.state_db, plan_id)

    result = renew_lease(first, expires_at="2099-01-01T00:00:00Z")

    assert result.ok is False
    assert result.code is ReasonCode.STALE_EPOCH

    after = _routing_row(isolated_data_root.state_db, plan_id)
    assert after["lease_expires_at"] == before["lease_expires_at"]
    assert after["lease_expires_at"] != "2099-01-01T00:00:00Z"
    assert after["current_phase"] == before["current_phase"]

    refusals = _stale_audit(isolated_data_root.state_db, plan_id)
    assert len(refusals) == 1


def test_a_binding_from_a_superseded_generation_is_discarded(
    isolated_data_root, make_plan
) -> None:
    """A late binding cannot make the dead the owner.

    The binding writes the pid of the process that owns the plan.  A
    binding from a superseded generation would attach the plan to a
    process that does not own it — so it is discarded, and the row
    keeps saying that nobody owns the plan.
    """
    plan_id = make_plan(phase="executing", version=3, epoch=1)

    first = start_stage(plan_id, role="execution")
    second = start_stage(plan_id, role="execution")

    result = bind_pid(
        first, pid=4242, started_at="2026-11-12T10:00:00Z"
    )

    assert result.ok is False
    assert result.code is ReasonCode.STALE_EPOCH

    row = _routing_row(isolated_data_root.state_db, plan_id)
    assert row["executor_pid"] is None
    assert row["executor_epoch"] == second.epoch

    refusals = _stale_audit(isolated_data_root.state_db, plan_id)
    assert len(refusals) == 1


# ---------------------------------------------------------------------------
# The production writer
# ---------------------------------------------------------------------------


def test_the_production_terminal_write_is_discarded(
    isolated_data_root, make_plan, monkeypatch
) -> None:
    """The function the rounds actually end with refuses the late fact.

    ``server._persist_verification_terminal`` is what a verification
    round and a repair round both end with.  It writes the verdict to
    ``plan_verification``, moves the plan's phase and mirrors the
    verdict — four steps, all best-effort, all of which used to be
    guarded by the round's *file* marker.

    The file marker cannot see the case that matters most: the round
    that was overtaken without anybody writing a marker.  The database
    can, and it is the decider.  So the whole fact is discarded — the
    verdict is not written, the phase does not move — and the attempt
    is audited with both epochs.
    """
    import server

    monkeypatch.setattr(server, "PLANS_DIR", isolated_data_root.plans_dir)

    plan_id = make_plan(phase="verification_running", version=3, epoch=1)
    _open_a_verification_round(isolated_data_root.state_db, plan_id)

    first = start_stage(plan_id, role="verification", token="round-1")
    # The next generation takes over — and nobody wrote a marker: the
    # file guard has nothing to say.
    second = start_stage(plan_id, role="repair")

    before = _routing_row(isolated_data_root.state_db, plan_id)

    server._persist_verification_terminal(
        plan_id, "failed", "max_rounds_reached", round_token="round-1"
    )

    after = _routing_row(isolated_data_root.state_db, plan_id)
    # The phase neither advanced nor retreated.
    assert after["current_phase"] == before["current_phase"]
    assert after["current_phase"] == "verification_running"
    assert after["version"] == before["version"]

    # The verdict was not written either: the fact is discarded whole.
    verdict = _verification_row(isolated_data_root.state_db, plan_id)
    assert verdict.get("verification_status") != "failed"

    refusals = _stale_audit(isolated_data_root.state_db, plan_id)
    assert len(refusals) == 1
    detail = _audit_detail(refusals[0])
    assert detail["expected_epoch"] == first.epoch
    assert detail["current_epoch"] == second.epoch


def test_the_production_terminal_write_of_the_current_generation_goes_through(
    isolated_data_root, make_plan, monkeypatch
) -> None:
    """The guard refuses the late — not the on time.

    A round that still owns the plan writes its verdict: the phase
    moves to the terminal phase, the verdict lands in
    ``plan_verification``, and nothing is audited as a refusal.
    """
    import server

    monkeypatch.setattr(server, "PLANS_DIR", isolated_data_root.plans_dir)

    plan_id = make_plan(phase="verification_running", version=3, epoch=1)
    _open_a_verification_round(isolated_data_root.state_db, plan_id)

    handle = start_stage(plan_id, role="verification", token="round-1")

    server._persist_verification_terminal(
        plan_id, "failed", "max_rounds_reached", round_token="round-1"
    )

    row = _routing_row(isolated_data_root.state_db, plan_id)
    assert row["current_phase"] == "failed"

    verdict = _verification_row(isolated_data_root.state_db, plan_id)
    assert verdict.get("verification_status") == "failed"

    assert _stale_audit(isolated_data_root.state_db, plan_id) == []


def test_a_takeover_between_the_precheck_and_the_write_is_still_discarded(
    isolated_data_root, make_plan, monkeypatch
) -> None:
    """The pre-check is a question; the write is the answer.

    ``_persist_verification_terminal`` asks the authority "is your
    generation still the current one?" BEFORE it writes, because what
    follows is a sequence of writes.  But the question and the write are
    not the same instant: the next generation can take the plan over
    between the two, and the writer that asked has already been told
    "yes".

    So the generation has to travel WITH the write: the comparison
    belongs inside the transaction that performs the write, not in a
    check that ran before it.  This case pins that window — the
    pre-check is answered "yes" (exactly what it would have said had
    the takeover not happened yet), the takeover happens anyway, and the
    verdict is discarded whole: the verification row keeps the status
    it had, the phase does not move, the version does not move, and the
    attempt is audited with both generations.
    """
    import server
    import state_authority

    monkeypatch.setattr(server, "PLANS_DIR", isolated_data_root.plans_dir)

    plan_id = make_plan(phase="verification_running", version=3, epoch=1)
    _open_a_verification_round(isolated_data_root.state_db, plan_id)

    first = start_stage(plan_id, role="verification", token="round-1")
    # The next generation takes over.  The pre-check below is answered
    # "yes" — the answer it would have given if the takeover had not
    # happened yet — so the window between the check and the write is
    # exactly the window this case opens.
    second = start_stage(plan_id, role="repair")

    def _the_pre_check_says_yes(*_args, **_kwargs):
        return state_authority.ApplyResult(ok=True, code=None)

    monkeypatch.setattr(
        state_authority, "check_generation", _the_pre_check_says_yes
    )

    before = _routing_row(isolated_data_root.state_db, plan_id)

    server._persist_verification_terminal(
        plan_id, "failed", "max_rounds_reached", round_token="round-1"
    )

    # The verdict is not written: the fact is discarded whole.
    verdict = _verification_row(isolated_data_root.state_db, plan_id)
    assert verdict.get("verification_status") != "failed"

    after = _routing_row(isolated_data_root.state_db, plan_id)
    # The phase neither advanced nor retreated.
    assert after["current_phase"] == before["current_phase"]
    assert after["version"] == before["version"]

    refusals = _stale_audit(isolated_data_root.state_db, plan_id)
    assert len(refusals) == 1
    detail = _audit_detail(refusals[0])
    assert detail["expected_epoch"] == first.epoch
    assert detail["current_epoch"] == second.epoch


# ---------------------------------------------------------------------------
# The execution turn
# ---------------------------------------------------------------------------


def test_the_execution_turn_mints_a_generation(
    isolated_data_root, make_plan
) -> None:
    """The turn that runs the plan's tasks owns the plan for its length.

    The row says so: the turn's number becomes the row's
    ``executor_epoch`` and the kind of executor becomes the row's
    ``executor_role``.  A generation that is not minted cannot be
    compared, so a late ending could not be told from an on-time one.
    """
    import server  # noqa: F401 — the routes module needs the server first

    plan_id = make_plan(phase="executing", version=3, epoch=1)

    # The turn's number is minted by the authority itself; the route
    # module mints it inside the start's own transaction.
    epoch = start_stage(plan_id, role="execution").epoch

    assert epoch is not None
    row = _routing_row(isolated_data_root.state_db, plan_id)
    assert row["executor_epoch"] == epoch
    assert row["executor_role"] == "execution"


def test_the_execution_terminal_write_of_a_superseded_run_is_discarded(
    isolated_data_root, make_plan
) -> None:
    """The run that comes back after the next one took over writes nothing.

    The executor wakes up with an ending of its own — "I failed" — and
    the plan has moved on since.  The ending carries the generation the
    run was given, and the row names a different one, so the ending is
    discarded: the phase neither advances nor retreats, the version does
    not move, and the attempt is audited with both epochs.
    """
    import server  # noqa: F401 — the routes module needs the server first
    from routes import execution as routes_execution

    plan_id = make_plan(phase="executing", version=3, epoch=1)
    plan_dir = isolated_data_root.plan_dir(plan_id)

    first = start_stage(plan_id, role="execution")
    # The next generation takes over.
    second = start_stage(plan_id, role="execution")

    before = _routing_row(isolated_data_root.state_db, plan_id)

    written = routes_execution._write_execution_terminal(
        plan_dir, plan_id, "failed", epoch=first.epoch,
    )

    assert written is False

    after = _routing_row(isolated_data_root.state_db, plan_id)
    assert after["current_phase"] == before["current_phase"] == "executing"
    assert after["version"] == before["version"]

    refusals = _stale_audit(isolated_data_root.state_db, plan_id)
    assert len(refusals) == 1
    detail = _audit_detail(refusals[0])
    assert detail["expected_epoch"] == first.epoch
    assert detail["current_epoch"] == second.epoch


def test_the_execution_terminal_write_of_the_current_run_goes_through(
    isolated_data_root, make_plan
) -> None:
    """The guard refuses the late — not the on time."""
    import server  # noqa: F401 — the routes module needs the server first
    from routes import execution as routes_execution

    plan_id = make_plan(phase="executing", version=3, epoch=1)
    plan_dir = isolated_data_root.plan_dir(plan_id)

    handle = start_stage(plan_id, role="execution")

    written = routes_execution._write_execution_terminal(
        plan_dir, plan_id, "failed", epoch=handle.epoch,
    )

    assert written is True

    row = _routing_row(isolated_data_root.state_db, plan_id)
    assert row["current_phase"] == "failed"
    assert _stale_audit(isolated_data_root.state_db, plan_id) == []


# ---------------------------------------------------------------------------
# The repair
# ---------------------------------------------------------------------------


def test_a_superseded_round_starts_no_repair(
    isolated_data_root, make_plan, monkeypatch, tmp_path
) -> None:
    """The repair does not start when its round is no longer in charge.

    The repair is the round's work.  A round that was overtaken must
    not start one: the executor it would spawn would work on a plan
    that has moved on, and its ending would land on a plan that is not
    its own.  So the dispatch asks the DATABASE — the generation the
    round holds against the generation the row holds — and refuses
    before the subprocess is spawned.
    """
    import server

    plan_id = make_plan(phase="verification_repairing", version=3, epoch=1)

    start_stage(plan_id, role="verification", token="round-1")
    # The next generation takes over.
    start_stage(plan_id, role="repair")

    server._verification_state[plan_id] = {"round_token": "round-1"}

    spawned = []
    monkeypatch.setattr(
        server,
        "_spawn_executor_subprocess",
        lambda *a, **kw: spawned.append((a, kw)),
    )

    project_dir = tmp_path / "project"
    project_dir.mkdir()

    out = server._run_repair_execution_async(plan_id, project_dir)

    assert out["status"] == "skipped"
    assert out["reason"] == "stale_generation"
    assert spawned == [], "a superseded round must not spawn a repair"

    row = _routing_row(isolated_data_root.state_db, plan_id)
    assert row["current_phase"] == "verification_repairing"


def test_the_repair_of_the_round_in_charge_starts(
    isolated_data_root, make_plan, monkeypatch, tmp_path
) -> None:
    """The guard refuses the late — not the on time.

    The round that still owns the plan dispatches its repair, and the
    dispatch reaches the spawn.
    """
    import server

    plan_id = make_plan(phase="verification_repairing", version=3, epoch=1)

    start_stage(plan_id, role="verification", token="round-1")

    server._verification_state[plan_id] = {"round_token": "round-1"}

    def _spawn_failed(*_a, **_kw):
        raise OSError("no executor in this test")

    monkeypatch.setattr(server, "_spawn_executor_subprocess", _spawn_failed)

    project_dir = tmp_path / "project"
    project_dir.mkdir()

    out = server._run_repair_execution_async(plan_id, project_dir)

    # The spawn-failure shape is the proof that the dispatch got as far
    # as the spawn: the guard did not stand in its way.
    assert out == {"status": "failed", "pid": None}


# ---------------------------------------------------------------------------
# The single-round verification path
# ---------------------------------------------------------------------------


def test_the_single_round_path_mints_a_generation(
    isolated_data_root, make_plan
) -> None:
    """The round that runs one round and ends owns the plan for its length.

    The single-round path has no round token of its own, so the
    authority mints one — and the round's ending carries the number
    that was minted for it.
    """
    import server  # noqa: F401 — the routes module needs the server first
    from routes import verification as routes_verification

    plan_id = make_plan(phase="verification_running", version=3, epoch=1)

    epoch = routes_verification._mint_legacy_round_generation(plan_id)

    assert epoch is not None
    row = _routing_row(isolated_data_root.state_db, plan_id)
    assert row["executor_epoch"] == epoch
    assert row["executor_role"] == "verification"


def test_the_single_round_ending_of_a_superseded_round_is_discarded(
    isolated_data_root, make_plan, monkeypatch
) -> None:
    """A round that was overtaken does not close the plan.

    The single-round path carries the generation it was minted with,
    so its ending is refused when the row names a different one — the
    same refusal every other terminal write gets.
    """
    import server  # noqa: F401 — the routes module needs the server first
    from routes import verification as routes_verification

    monkeypatch.setattr(server, "PLANS_DIR", isolated_data_root.plans_dir)

    plan_id = make_plan(phase="verification_running", version=3, epoch=1)
    _open_a_verification_round(isolated_data_root.state_db, plan_id)

    first = routes_verification._mint_legacy_round_generation(plan_id)
    # The next generation takes over.
    second = start_stage(plan_id, role="repair")

    before = _routing_row(isolated_data_root.state_db, plan_id)

    server._persist_verification_terminal(
        plan_id, "failed", "max_rounds_reached", epoch=first,
    )

    after = _routing_row(isolated_data_root.state_db, plan_id)
    assert after["current_phase"] == before["current_phase"]
    assert after["version"] == before["version"]

    verdict = _verification_row(isolated_data_root.state_db, plan_id)
    assert verdict.get("verification_status") != "failed"

    refusals = _stale_audit(isolated_data_root.state_db, plan_id)
    assert len(refusals) == 1
    detail = _audit_detail(refusals[0])
    assert detail["expected_epoch"] == first
    assert detail["current_epoch"] == second.epoch


# ---------------------------------------------------------------------------
# The scheduler's stop
# ---------------------------------------------------------------------------


def _scheduler_engine(conn):
    """A scheduler engine bound to ``conn`` and nothing else.

    The collaborators the stop does not read — the facts, the ledger,
    the command executor, the sink — are placeholders: this file is
    about one decision and the generation it was made against.
    """
    from plan_scheduler.config import SchedulerConfig
    from plan_scheduler.engine import PlanSchedulerEngine

    class _ConfigLoader:
        def __init__(self, config):
            self._config = config

        def __call__(self):
            return self._config

    return PlanSchedulerEngine(
        config_loader=_ConfigLoader(SchedulerConfig()),
        store=object(),
        facts=object(),
        ledger=object(),
        commands=object(),
        sink=object(),
        conn=conn,
    )


def test_the_scheduler_stop_of_a_superseded_plan_is_discarded(
    isolated_data_root, make_plan
) -> None:
    """The scheduler's decision to stop a plan is about the plan it saw.

    A plan can be handed to the next turn and be back in the queue by
    the time the write lands — waiting for capacity, waiting for a
    slot.  The phase predicate then holds while the plan belongs to
    somebody else, so the predicate alone is not enough: the write
    carries the generation the decision was made against, and a stale
    one is refused.  The phase neither advances nor retreats.
    """
    plan_id = make_plan(phase="queued", version=3, epoch=1)

    first = start_stage(plan_id, role="execution")
    # The next generation takes over.  The plan is still in the queue,
    # so the phase predicate holds and only the generation can tell
    # the two situations apart.
    second = start_stage(plan_id, role="execution")

    conn = isolated_data_root.connect()
    try:
        engine = _scheduler_engine(conn)
        before = _routing_row(isolated_data_root.state_db, plan_id)

        engine._mark_plan_stopped(plan_id, epoch=first.epoch)

        after = _routing_row(isolated_data_root.state_db, plan_id)
        assert after["current_phase"] == before["current_phase"] == "queued"
        assert after["version"] == before["version"]
    finally:
        conn.close()

    refusals = _stale_audit(isolated_data_root.state_db, plan_id)
    assert len(refusals) == 1
    detail = _audit_detail(refusals[0])
    assert detail["expected_epoch"] == first.epoch
    assert detail["current_epoch"] == second.epoch


def test_the_scheduler_stop_of_the_plan_in_charge_goes_through(
    isolated_data_root, make_plan
) -> None:
    """The guard refuses the late — not the on time."""
    plan_id = make_plan(phase="queued", version=3, epoch=1)

    handle = start_stage(plan_id, role="execution")

    conn = isolated_data_root.connect()
    try:
        engine = _scheduler_engine(conn)
        engine._mark_plan_stopped(plan_id, epoch=handle.epoch)
    finally:
        conn.close()

    row = _routing_row(isolated_data_root.state_db, plan_id)
    assert row["current_phase"] == "stopped"
    assert _stale_audit(isolated_data_root.state_db, plan_id) == []
