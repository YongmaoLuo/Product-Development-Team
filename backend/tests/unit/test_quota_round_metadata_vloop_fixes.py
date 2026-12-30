"""2026-12-20 (vloop fixes, task 7): a parked verification round says WHY it waits.

Background
----------
The executor's side of a quota wait already writes down how long the
wait is: the marker in ``tasks.json`` carries ``wait_sec`` and ``at``
(``agent._stop_reason_for_quota_wait``), and ``quota_resume`` reads them
back into ``ParkedPlan.wait_sec`` / ``ParkedPlan.parked_at``.  The
VERIFICATION side parks itself in its own row — ``quota_resume`` says so
in words: *"the verification side parks itself in its own row, which
carries the wait itself"* — and that row carried nothing but a status
and a reason.

So a parked verification round could not say:

  * how long the wait is (``wait_sec`` — the floor under the earliest
    recovery time: the plan may not be woken before the window runs
    out), and
  * when it started waiting (``at`` — the wait counts from this moment),
    and
  * whether the meter could be read at all (``quota_unreadable`` — an
    unreadable meter says nothing about when it will come back, so the
    wait has no upper bound; it is not an error and it is not a failure).

Everything here is inside ``tmp_path``: the plan directory, the state
database, the runtime snapshot.  The operator's own ``state.db`` is never
touched.  No provider is contacted: the fault is injected at the
signal's own boundary.
"""

from __future__ import annotations

import json

from datetime import datetime
from pathlib import Path
from typing import Any, Dict

import pytest

# ``server`` has to be imported FIRST: it pulls in the routers at its own
# module scope, and reaching ``routes.verification`` directly trips a
# circular import.
import server as server_mod  # noqa: E402,F401  (imported for its side effect)
import verification_loop  # noqa: E402
from capacity_wait import WAIT_WINDOW, QuotaWaitExhausted  # noqa: E402
from plan_status import QUOTA_WAIT_PHASE  # noqa: E402
from state_machine.db.connection import open as open_db  # noqa: E402
from state_machine.db.schema import migrate  # noqa: E402
from state_machine.repositories.verification_repository import (  # noqa: E402
    VerificationRepository,
)
from tests.fixtures.authority_harness import insert_plan_routing_row  # noqa: E402


#: The plan this file drives.
PLAN_ID = "20261220-vloop-fixes-quota-round-metadata"

#: The round the seeded plan is on.
ROUND_N = 2

#: The provider the fault is injected on.
PROVIDER = "MiniMax Token Plan Huawei"

#: The verdict the seeded round had already collected — the park must not
#: touch it (a parked round resumes with its verdicts intact).
SEEDED_VERDICTS = [{"vp_id": "VP-001", "verdict": "fail"}]

#: The results envelope the seeded round had already written.
SEEDED_RESULTS = {"pytest_summary": "1 failed"}

#: The execution envelope the seeded round had already written.
SEEDED_EXECUTION_RESULTS = {"VP-001": {"exit_code": 1}}

#: The key the park's metadata lives under, inside the row's
#: ``runtime_state`` blob.  It is the same key the in-memory record and
#: the side-channel snapshot carry, so a reader looks in one place.
PARK_DETAIL_KEY = "quota_park"

#: The word that says "the meter could not be read".
UNREADABLE_WORD = "quota_unreadable"


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _unreadable_reading(provider: str = PROVIDER) -> Dict[str, Any]:
    """The reading of a provider whose meter could not be read.

    This is the row shape ``provider_order.quota_reading_snapshot``
    produces: a provider that was asked about and had no usable meter
    says ``unreadable`` — and says nothing about the budget behind it.
    """
    return {
        "provider": provider,
        "exhausted": False,
        "remaining_pct": None,
        "exhausted_tier": None,
        "resets_at": None,
        "unreadable": True,
    }


def _seed_plan(db_path: Path, plan_dir: Path, project_dir: Path) -> None:
    """Seed a plan that is mid-verification: a running round, a verdict."""
    conn = open_db(str(db_path))
    try:
        migrate(conn)
        insert_plan_routing_row(
            conn,
            PLAN_ID,
            current_phase="verification_running",
            updated_at="2026-12-20T00:00:00",
        )
        conn.execute(
            "INSERT INTO plan_execution (plan_id, attempt_count, project_dir, "
            "exec_status, updated_at) VALUES (?, ?, ?, ?, ?)",
            (PLAN_ID, 1, str(project_dir), "running", "2026-12-20T00:00:00"),
        )
        VerificationRepository(conn).insert(
            PLAN_ID,
            "running",
            round=ROUND_N,
            max_rounds=3,
            verdicts=SEEDED_VERDICTS,
            results=SEEDED_RESULTS,
            execution_results=SEEDED_EXECUTION_RESULTS,
        )
        conn.commit()
    finally:
        conn.close()


@pytest.fixture
def plan_env(tmp_path, monkeypatch):
    """A plan that is mid-verification, inside the test's own tree."""
    plans_root = tmp_path / "plans"
    plans_root.mkdir()
    db_path = tmp_path / "state.db"
    plan_dir = plans_root / PLAN_ID
    plan_dir.mkdir()
    project_dir = tmp_path / "project"
    project_dir.mkdir()

    # The state database: the operator's own is never touched.
    monkeypatch.setenv("PDT_STATE_DB_PATH", str(db_path))
    monkeypatch.setattr(server_mod, "PLANS_DIR", plans_root)
    monkeypatch.setattr(
        server_mod, "_state_db_path", lambda *a, **k: db_path,
    )
    monkeypatch.setattr(
        server_mod, "_plan_dir", lambda pid: plans_root / pid,
    )
    _seed_plan(db_path, plan_dir, project_dir)
    _clear_memory(PLAN_ID)

    yield {
        "plan_dir": plan_dir,
        "project_dir": project_dir,
        "db_path": db_path,
        "plans_root": plans_root,
    }

    _clear_memory(PLAN_ID)


def _clear_memory(plan_id: str) -> None:
    """Forget every in-memory trace of this plan — the "restart"."""
    server_mod._verification_state.pop(plan_id, None)
    server_mod._verification_legacy_state.pop(plan_id, None)
    server_mod._verification_locks.pop(plan_id, None)
    server_mod._verification_handles.pop(plan_id, None)
    try:
        server_mod._release_verification_connection(plan_id)
    except Exception:  # noqa: BLE001 — a plan without a connection is fine
        pass


def _verification_row(db_path: Path, plan_id: str = PLAN_ID) -> Dict[str, Any]:
    """The plan's own verification row, as the database sees it."""
    conn = open_db(str(db_path))
    try:
        repo = VerificationRepository(conn)
        row = repo.current(plan_id)
        # 裁决账本搬到 ``plan_verdict_ledger`` 之后，这一列不再存历史；
        # 断言要看的是"这一轮收过的裁决"，所以从账本取回完整历史。
        if row is not None:
            row["verdicts"] = repo.verdicts(plan_id)
    finally:
        conn.close()
    assert row is not None, "the plan's verification row must still be there"
    return row


def _park_detail(row: Dict[str, Any]) -> Dict[str, Any]:
    """The park's metadata, as the row carries it."""
    runtime = row.get("runtime_state")
    assert isinstance(runtime, dict), (
        "the parked round's metadata lives in the row's runtime_state "
        f"blob (got {runtime!r})"
    )
    detail = runtime.get(PARK_DETAIL_KEY)
    assert isinstance(detail, dict), (
        "the row must carry the park's metadata under "
        f"{PARK_DETAIL_KEY!r} (got {detail!r})"
    )
    return detail


def _quota_signal(
    wait_sec: float = 90.0,
    readings: Any = None,
) -> QuotaWaitExhausted:
    """The typed signal the providers' refusal becomes."""
    return QuotaWaitExhausted(
        providers=[PROVIDER], waited_sec=0.0, kind=WAIT_WINDOW,
        wait_sec=wait_sec, readings=readings,
    )


# ---------------------------------------------------------------------------
# 1. The parked round says how long it waits, and since when
# ---------------------------------------------------------------------------


def test_verification_park_writes_wait_sec_and_at(plan_env):
    """A parked verification round carries the wait it is in.

    The wait is the floor under the earliest recovery time: the plan may
    not be woken before the window runs out, and the wait counts from the
    moment the round parked.  Without the two numbers the parked round
    says only "I am waiting" — and a reader cannot tell "waited five
    minutes" from "waits until the window rolls".
    """
    verification_loop._park_round_for_quota_exhaustion(
        PLAN_ID, ROUND_N, _quota_signal(wait_sec=90.0),
    )

    row = _verification_row(plan_env["db_path"])
    detail = _park_detail(row)

    assert detail["wait_sec"] == 90.0, (
        "the park must write down how long the wait is "
        f"(got {detail.get('wait_sec')!r})"
    )
    assert detail["wait_known"] is True, (
        "the park must say that the wait was measured — the number "
        "alone cannot, because zero is both 'no wait' and 'nobody "
        f"measured one' (got {detail.get('wait_known')!r})"
    )
    at = detail.get("at")
    assert isinstance(at, str) and at.strip(), (
        f"the park must write down when it parked (got {at!r})"
    )
    # The stamp is a moment, not a decoration: it has to parse.
    datetime.fromisoformat(at)


def test_verification_park_unreadable_reason_contains_quota_unreadable(plan_env):
    """A park whose meter could not be read says so — in the reason.

    An unreadable meter is neither exhausted nor known to be open: it
    carries no verdict at all, so the wait it causes has NO upper bound.
    That is not an error and not a failure, and the reason the round
    parked has to say so — a reader that sees a plain "waiting for
    quota" would wait for a window that was never measured.
    """
    verification_loop._park_round_for_quota_exhaustion(
        PLAN_ID, ROUND_N,
        _quota_signal(wait_sec=90.0, readings=[_unreadable_reading()]),
    )

    row = _verification_row(plan_env["db_path"])
    reason = row.get("verification_stop_reason") or ""
    assert UNREADABLE_WORD in reason, (
        "the reason the round parked must say the meter could not be "
        f"read (got {reason!r})"
    )
    assert UNREADABLE_WORD in reason.lower(), (
        f"the reason must be readable as a word (got {reason!r})"
    )

    detail = _park_detail(row)
    assert detail["quota_unreadable"] is True, (
        "the metadata must say the meter could not be read "
        f"(got {detail.get('quota_unreadable')!r})"
    )

    # An unreadable meter is not a failure, and its wait has NO upper
    # bound: the round parks and keeps parking.  So the park must not
    # escalate into "failed" — that would end the round's life over a
    # meter that was merely silent.
    assert row["verification_status"] == QUOTA_WAIT_PHASE, (
        "an unreadable meter must not escalate the park into a failure "
        f"(got {row['verification_status']!r})"
    )


# ---------------------------------------------------------------------------
# 2. The park keeps the round — it is a pause, not an ending
# ---------------------------------------------------------------------------


def test_mark_parked_preserves_round_verdicts_and_results(plan_env):
    """Parking a round keeps its number, its verdicts and its results.

    A parked round is NOT over: it still has work left, and it resumes
    under the SAME number once capacity comes back.  So the park writes
    the status and the metadata, and touches nothing else — and parking
    twice writes the same values.
    """
    conn = open_db(str(plan_env["db_path"]))
    try:
        repo = VerificationRepository(conn)
        detail = {
            "wait_sec": 90.0,
            "at": "2026-12-20T00:00:00",
            "quota_unreadable": False,
        }
        repo.mark_parked(PLAN_ID, reason=QUOTA_WAIT_PHASE, detail=detail)
        # Parking twice is idempotent: the second arrival has to change
        # nothing.
        repo.mark_parked(PLAN_ID, reason=QUOTA_WAIT_PHASE, detail=detail)
    finally:
        conn.close()

    row = _verification_row(plan_env["db_path"])

    assert row["verification_status"] == QUOTA_WAIT_PHASE, (
        f"the row must be parked (got {row['verification_status']!r})"
    )
    assert row["round"] == ROUND_N, (
        "the park must not move the round — the round resumes in place "
        f"(got {row['round']!r})"
    )
    assert row["max_rounds"] == 3, (
        f"the park must not touch the round budget (got {row['max_rounds']!r})"
    )
    assert row["verdicts"] == SEEDED_VERDICTS, (
        "the verdicts the round already collected must survive the park "
        f"(got {row['verdicts']!r})"
    )
    assert row["results"] == SEEDED_RESULTS, (
        f"the results envelope must survive the park (got {row['results']!r})"
    )
    assert row["execution_results"] == SEEDED_EXECUTION_RESULTS, (
        "the execution envelope must survive the park "
        f"(got {row['execution_results']!r})"
    )

    detail = _park_detail(row)
    assert detail["wait_sec"] == 90.0, (
        f"the park's metadata must survive the second park "
        f"(got {detail!r})"
    )


def test_the_side_channel_snapshot_carries_the_park_metadata(plan_env):
    """The snapshot a restarted server reads carries the same metadata.

    The side-channel file is the death mark's file, under the same field
    names — and it is the only trace a restarted process has of a round
    that stopped.  A snapshot that says "parked" without saying how long
    the wait is says half of what the row says.
    """
    verification_loop._park_round_for_quota_exhaustion(
        PLAN_ID, ROUND_N, _quota_signal(wait_sec=90.0),
    )

    snapshot_path = plan_env["plan_dir"] / ".verification_runtime.json"
    assert snapshot_path.exists(), (
        "the park must leave the side-channel snapshot behind — it is the "
        "only trace a restarted server has"
    )
    snapshot = json.loads(snapshot_path.read_text(encoding="utf-8"))

    assert snapshot["verification_status"] == QUOTA_WAIT_PHASE, (
        f"the snapshot must say the round is parked "
        f"(got {snapshot.get('verification_status')!r})"
    )
    detail = snapshot.get(PARK_DETAIL_KEY)
    assert isinstance(detail, dict), (
        f"the snapshot must carry the park's metadata (got {detail!r})"
    )
    assert detail["wait_sec"] == 90.0, (
        f"the snapshot must carry the wait (got {detail!r})"
    )


# ---------------------------------------------------------------------------
# 3. The boundaries: an old signal, and the plan's own files
# ---------------------------------------------------------------------------


class _SignalWithoutWaitAttribute(RuntimeError):
    """An exhaustion signal from before the wait was measured at all."""


class _SignalWithEmptyWait(RuntimeError):
    """A signal whose wait was measured and came out empty."""

    wait_sec = None


@pytest.mark.parametrize(
    "signal_class",
    [_SignalWithoutWaitAttribute, _SignalWithEmptyWait],
    ids=["no_wait_attribute", "empty_wait"],
)
def test_a_signal_without_a_wait_writes_zero_instead_of_crashing(
    plan_env, signal_class,
):
    """A signal that carries no wait parks the round anyway.

    Older exhaustion signals do not have the attribute at all, and a
    signal whose wait came out empty is the same kind of animal.  Both
    are still signals that the providers ran dry.  The park has to go
    on: the round must end up parked, the metadata must say "no wait
    was measured" (zero), and nothing may raise — a park that crashes
    is not a park, and the crash happens on the one path whose whole
    job is to stop the round gently.

    A signal with no readings at all is NOT an unreadable meter: it
    says nothing about the meter, and a verdict invented out of a
    silence is the mistake this rule exists to prevent.
    """
    verification_loop._park_round_for_quota_exhaustion(
        PLAN_ID, ROUND_N, signal_class("the providers ran dry"),
    )

    row = _verification_row(plan_env["db_path"])
    assert row["verification_status"] == QUOTA_WAIT_PHASE, (
        f"the round must still be parked (got {row['verification_status']!r})"
    )

    detail = _park_detail(row)
    assert detail["wait_sec"] == 0.0, (
        "a signal with no wait must write a plain zero — not a crash, "
        f"and not a number nobody measured (got {detail.get('wait_sec')!r})"
    )
    assert detail["wait_known"] is False, (
        "the park must say that the window was never measured — the zero "
        "above is a placeholder, not a measurement, and a reader that "
        "cannot tell the two apart revives the round straight back into "
        f"the wall it just hit (got {detail.get('wait_known')!r})"
    )
    assert detail["quota_unreadable"] is False, (
        "a signal with no readings says nothing about the meter, so it is "
        "not an unreadable one (got {0!r})".format(
            detail.get("quota_unreadable")
        )
    )


def test_the_park_does_not_rewrite_the_plans_own_json(plan_env):
    """The park writes its own file and leaves the plan's files alone.

    The plan's directory holds the plan's own records — the
    verification plan, the task list.  They are what a reader (and the
    next round) reads to know what the plan IS, and the park changes
    none of it: the park is a pause of the round, not a rewrite of the
    plan.  The only file the park writes is its own side channel.
    """
    plan_dir = plan_env["plan_dir"]
    written_before = {
        "verification.json": b'{"verification_plan": "VP-001, VP-002"}\n',
        "tasks.json": b'{"tasks": [{"id": "task-1"}]}\n',
    }
    for name, payload in written_before.items():
        (plan_dir / name).write_bytes(payload)

    verification_loop._park_round_for_quota_exhaustion(
        PLAN_ID, ROUND_N, _quota_signal(wait_sec=90.0),
    )

    for name, payload in written_before.items():
        path = plan_dir / name
        assert path.exists(), f"the park must not delete {name}"
        assert path.read_bytes() == payload, (
            f"the park must not rewrite {name} — it is the plan's own "
            "record, and the park changes what the plan IS about"
        )


# ---------------------------------------------------------------------------
# 4. The two things a park must NOT do
# ---------------------------------------------------------------------------


def test_a_park_never_closes_the_plan(plan_env, monkeypatch):
    """Parking a round does not close the plan.

    A closed plan is a finished plan: its cards say so, its lifecycle
    says so, and nothing resumes it.  A parked round has work left and
    resumes under the same number once capacity comes back — so the park
    must not publish the "plan closed" event, which is the ONE event
    that means "this is over".

    The events are captured at the notifier's door rather than by
    reading a card: the event bus is the contract every consumer of the
    plan's state reads.
    """
    from notifications import state_events

    published = []

    def _record(kind, plan_id, **payload):
        published.append((kind, plan_id, payload))

    monkeypatch.setattr(state_events, "publish_safe", _record)

    verification_loop._park_round_for_quota_exhaustion(
        PLAN_ID, ROUND_N, _quota_signal(wait_sec=90.0),
    )

    closed = [
        kind for kind, _, _ in published
        if kind == state_events.KIND_PLAN_CLOSED
    ]
    assert not closed, (
        "a parked round is a pause, not an ending — the plan must not be "
        f"closed (published: {published!r})"
    )


def test_a_terminal_round_is_not_overwritten_by_a_park(plan_env):
    """A round that already ended keeps its ending.

    The first ending wins.  A round that reached ``passed`` / ``failed``
    / ``loop_stopped`` is DONE, and a quota signal that arrives after
    the fact must not rewrite that verdict into "waiting for quota" —
    the operator would be told the plan is still coming, when it is not.

    A refused park writes NOTHING at all: not the status, not the
    reason, and not the metadata.  A half-written park would say two
    things at once.
    """
    conn = open_db(str(plan_env["db_path"]))
    try:
        conn.execute(
            "UPDATE plan_verification SET verification_status = ? "
            "WHERE plan_id = ?",
            ("passed", PLAN_ID),
        )
        conn.commit()
    finally:
        conn.close()

    conn = open_db(str(plan_env["db_path"]))
    try:
        VerificationRepository(conn).mark_parked(
            PLAN_ID,
            reason=QUOTA_WAIT_PHASE,
            detail={
                "wait_sec": 90.0,
                "at": "2026-12-20T00:00:00",
                "quota_unreadable": False,
            },
        )
    finally:
        conn.close()

    row = _verification_row(plan_env["db_path"])

    assert row["verification_status"] == "passed", (
        "the first ending wins — a late quota signal must not rewrite a "
        f"finished round (got {row['verification_status']!r})"
    )
    runtime = row.get("runtime_state") or {}
    assert PARK_DETAIL_KEY not in runtime, (
        "a refused park writes nothing at all — not even the metadata "
        f"(got {runtime!r})"
    )
