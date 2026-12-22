"""Reading the parked plans out of the state database.

The criterion this file pins
----------------------------
Requirement R3 of the quota-park work says, in one line: *only revive
what was parked because of quota*.  Task 1 delivered the decision
(:func:`quota_resume.select_parked_plans`) as a pure function over rows
that somebody else hands it.  This file pins the *other* half: where the
rows come from.

Two readers need that half, and they need it in two different shapes:

* the heartbeat sweeps the whole table every tick and asks "who is
  parked?" — it needs every parked plan, not one;
* the death latch asks "is THIS plan parked?" for a single plan it is
  about to declare dead — it needs one answer, and it needs that answer
  to be *false* for anything it cannot prove.

The read therefore has one property that matters more than the rest:
**it never raises**.  A heartbeat thread that dies on one malformed row
stops the whole resumption loop for every plan, and a death latch that
raises on a row it cannot read declares the plan dead when it is only
unreadable.  So every failure mode — no tables, a missing column, a
corrupt file — answers the empty answer: no plan is parked, and no plan
is proven to be parked.

What these tests are for
------------------------
They pin the *wiring* between the durable tables and the decision layer:
which columns carry the park, which of them are read, and what happens
when the read cannot be done at all.  The decision itself — which rows
count as parked — is pinned in ``test_quota_resume_select.py``; these
cases must not grow a second copy of it.
"""

from __future__ import annotations

import json
import sqlite3
import sys
import types
from datetime import datetime, timezone
from pathlib import Path

import pytest

BACKEND_DIR = Path(__file__).resolve().parents[2]
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))

# ``server`` must be imported first: it seeds ``sys.modules['server']``
# and then wires the ``routes`` package, and ``routes.execution``
# late-binds back into it.
import server  # noqa: E402
from routes import execution as routes_execution  # noqa: E402
from quota_resume import (  # noqa: E402
    ParkedPlan,
    plan_parked,
    read_parked_plans,
)
from state_machine.db import schema as _schema  # noqa: E402
from state_machine.db import connection as _connection  # noqa: E402

pytestmark = pytest.mark.unit


# ---------------------------------------------------------------------------
# Fixtures / helpers
# ---------------------------------------------------------------------------

#: The stamp the seeded rows carry.  It is a constant because nothing in
#: this criterion reads a timestamp, and a constant keeps the seed honest:
#: a test that grows a timestamp dependency should have to say so.
_STAMP = "2026-11-15T00:00:00Z"


def _state_db() -> sqlite3.Connection:
    """An in-memory state database carrying the *real* schema.

    The real schema is applied on purpose.  A hand-written
    ``CREATE TABLE plan_execution (plan_id, exec_status, stop_reason)``
    would let the reader drift away from the columns the product
    actually writes, and the drift would only show up in production —
    where the column that carries the park is named
    ``verification_stop_reason`` and not ``stop_reason``.
    """
    conn = sqlite3.connect(":memory:", isolation_level=None)
    _schema.migrate(conn)
    return conn


def _seed_execution(
    conn: sqlite3.Connection,
    plan_id: str,
    exec_status: str = "waiting_for_quota",
    stop_reason: str = "waiting_for_quota",
    project_dir: str = None,
) -> None:
    """Write one ``plan_execution`` row."""
    conn.execute(
        "INSERT OR REPLACE INTO plan_execution "
        "(plan_id, exec_status, stop_reason, project_dir, updated_at) "
        "VALUES (?, ?, ?, ?, ?)",
        (plan_id, exec_status, stop_reason, project_dir, _STAMP),
    )


def _seed_verification(
    conn: sqlite3.Connection,
    plan_id: str,
    verification_status: str = "waiting_for_quota",
    verification_stop_reason: str = "waiting_for_quota",
    round: int = 2,
) -> None:
    """Write one ``plan_verification`` row."""
    conn.execute(
        "INSERT OR REPLACE INTO plan_verification "
        "(plan_id, verification_status, round, verification_stop_reason, updated_at) "
        "VALUES (?, ?, ?, ?, ?)",
        (plan_id, verification_status, round, verification_stop_reason, _STAMP),
    )


def _seed_verification_park(
    conn: sqlite3.Connection,
    plan_id: str,
    detail: dict,
    round: int = 2,
) -> None:
    """Write one parked ``plan_verification`` row carrying its detail.

    The verification side parks itself and writes the park's own
    metadata into its row.  A row whose ``runtime_state`` is empty is a
    park that recorded nothing, which is a different case from a park
    that recorded a window — this helper is how the two are told apart.
    """
    conn.execute(
        "INSERT OR REPLACE INTO plan_verification "
        "(plan_id, verification_status, round, verification_stop_reason, "
        "runtime_state, updated_at) "
        "VALUES (?, ?, ?, ?, ?, ?)",
        (
            plan_id,
            "waiting_for_quota",
            round,
            "waiting_for_quota",
            json.dumps({"quota_park": detail}, ensure_ascii=False),
            _STAMP,
        ),
    )


# ---------------------------------------------------------------------------
# The two tables the reader reads
# ---------------------------------------------------------------------------


def test_read_parked_plans_reads_execution_row():
    """A parked execution is read out of ``plan_execution``.

    The execution table is where a run that stopped for capacity leaves
    its marker: ``exec_status`` says the run is waiting for quota and
    ``stop_reason`` says why.  The reader hands the row to the shared
    decision layer, which is what decides that the row counts as parked
    — this file only proves the row *reaches* it, and that the answer
    it comes back with names the execution.

    The kind matters downstream: the resumer starts an execution and a
    verification through different paths, so a row that arrives with the
    wrong kind would be revived by the wrong one.
    """
    conn = _state_db()
    _seed_execution(conn, "p9")

    assert read_parked_plans(conn) == [
        ParkedPlan(
            plan_id="p9",
            kind="execution",
            round=0,
            reason="waiting_for_quota",
        )
    ]


def test_read_parked_plans_reads_verification_row():
    """A parked verification round is read out of ``plan_verification``.

    The verification table carries its park in its own vocabulary:
    ``verification_status`` says the round is waiting for quota and
    ``verification_stop_reason`` says why.  The round number travels
    with it, because the resumed round *is* the round that stopped —
    starting a new round would throw away the verdicts the stopped one
    had already reached.
    """
    conn = _state_db()
    _seed_verification(conn, "p9", round=2)

    assert read_parked_plans(conn) == [
        ParkedPlan(
            plan_id="p9",
            kind="verification",
            round=2,
            reason="waiting_for_quota",
        )
    ]


def test_read_parked_plans_dedupes_a_plan_parked_in_both_tables():
    """A plan parked in both tables is read once.

    The decision layer owns the de-duplication — a plan parked as an
    execution *and* as a verification is one plan, and reviving it
    twice would break the single-instance rule the whole plan rests on.
    This case pins that the reader does not add a second copy of that
    rule on top: it hands both tables over and takes one answer back.
    """
    conn = _state_db()
    _seed_execution(conn, "p9")
    _seed_verification(conn, "p9", round=2)

    assert read_parked_plans(conn) == [
        ParkedPlan(
            plan_id="p9",
            kind="execution",
            round=0,
            reason="waiting_for_quota",
        )
    ]


# ---------------------------------------------------------------------------
# The rows that are not parked
# ---------------------------------------------------------------------------


def test_plan_parked_false_for_user_stop():
    """A plan a human stopped is not parked, and must not be revived.

    ``/stop`` is a human decision and it is final for that run: the
    plan is not running, but it is not waiting for capacity either.
    Reviving it would undo the human, and it would do so silently — the
    operator asked for the plan to stop and the plan starts itself again
    a few minutes later.

    This is the case the single-plan reader exists for: the death latch
    asks "is this plan parked?" before it declares a plan dead, and a
    plan the human stopped is exactly the plan it must not touch.
    """
    conn = _state_db()
    _seed_execution(conn, "p9", exec_status="stopped", stop_reason="user_stopped")

    assert plan_parked(conn, "p9") is False


def test_plan_parked_false_for_stopped_execution_even_with_the_quota_marker():
    """A terminal status wins over the quota marker.

    The marker says "this run stopped for capacity"; the status says
    "this run is over".  When both are on the row, the status is the
    later word: a run that was parked and *then* stopped has an ending,
    and reviving it would re-run work whose outcome was already
    written down.

    So the marker alone must not be enough.  This case exists because
    the two halves are read from different columns, and a reader that
    only looked at the marker column would revive stopped plans.
    """
    conn = _state_db()
    _seed_execution(conn, "p9", exec_status="stopped", stop_reason="waiting_for_quota")

    assert plan_parked(conn, "p9") is False


def test_read_parked_plans_ignores_a_failed_verification_round():
    """A failed verification round is not parked.

    ``failed`` says the round ended for good and its verdict stands.
    The round may still carry a quota marker from the moment it parked,
    but a round that ended has nothing left to resume — and reviving it
    would re-run a judgement that has already been written down.
    """
    conn = _state_db()
    _seed_verification(
        conn,
        "p9",
        verification_status="failed",
        verification_stop_reason="waiting_for_quota",
    )

    assert read_parked_plans(conn) == []
    assert plan_parked(conn, "p9") is False


def test_plan_parked_true_for_a_quota_park():
    """The positive answer, so the negative ones are not vacuous.

    A test that only ever sees ``False`` would also pass against a
    reader that never reads anything.  The latch needs to be able to
    say *yes*: a plan parked for capacity is not dead, it is waiting,
    and the latch must be able to tell those two apart.
    """
    conn = _state_db()
    _seed_execution(conn, "p9")

    assert plan_parked(conn, "p9") is True


def test_plan_parked_false_for_an_unknown_plan():
    """A plan with no rows at all is not parked."""
    conn = _state_db()
    _seed_execution(conn, "p9")

    assert plan_parked(conn, "p-other") is False


# ---------------------------------------------------------------------------
# The read that cannot be done
# ---------------------------------------------------------------------------


def test_read_parked_plans_swallows_broken_db():
    """A database without the tables answers "nothing is parked".

    The reader is called from a heartbeat thread and from a death latch.
    Both run inside a process that has other work to do, so a read that
    raises is not a failed read — it is a dead thread, and the dead
    thread takes the whole resumption loop with it.

    So the answer to "I could not read the table" is the empty answer.
    The cost of that choice is a park that is not noticed until the
    next tick; the cost of the other choice is a heartbeat that never
    runs again.
    """
    conn = sqlite3.connect(":memory:", isolation_level=None)

    assert read_parked_plans(conn) == []
    assert plan_parked(conn, "p9") is False


def test_read_parked_plans_swallows_a_missing_column():
    """A table that lost a column answers "nothing is parked".

    The columns that carry the park are named by the schema, and a
    database written by an older build may not have them.  Reading
    around the missing column would be worse than not reading: the
    reader would answer "this plan is parked" from a half-understood
    row, and would revive it on the strength of a column it could not
    read.
    """
    conn = sqlite3.connect(":memory:", isolation_level=None)
    conn.execute(
        "CREATE TABLE plan_execution (plan_id TEXT, exec_status TEXT, stop_reason TEXT)"
    )
    conn.execute(
        "CREATE TABLE plan_verification (plan_id TEXT, verification_status TEXT, round INTEGER)"
    )
    conn.execute(
        "INSERT INTO plan_execution VALUES ('p9', 'waiting_for_quota', 'waiting_for_quota')"
    )

    assert read_parked_plans(conn) == []


def test_read_parked_plans_swallows_a_corrupt_file(tmp_path):
    """A corrupt database file answers "nothing is parked".

    SQLite does not refuse to open a file that is not a database — it
    refuses at the first statement.  So the corrupt case reaches the
    reader as an exception from the query, and the reader has to absorb
    it exactly like the missing-table case.
    """
    db_path = tmp_path / "state.db"
    db_path.write_bytes(b"this is not a sqlite database at all")

    conn = sqlite3.connect(str(db_path))
    try:
        assert read_parked_plans(conn) == []
        assert plan_parked(conn, "p9") is False
    finally:
        conn.close()


# ---------------------------------------------------------------------------
# The connection the reader opens for itself
# ---------------------------------------------------------------------------


def test_read_parked_plans_opens_its_own_connection(tmp_path, monkeypatch):
    """With no connection handed in, the reader opens its own.

    The heartbeat has no connection to lend: it is a background thread,
    and the connection it would borrow belongs to a request that is
    already over.  So the reader resolves the state database's path
    itself and closes the connection it opened — a connection left open
    by a thread that runs every few seconds is a file descriptor leak
    that only shows up as "too many open files" hours later.

    The path comes from ``server._state_db_path()`` — the one place that
    knows how the state database's location is resolved — so the reader
    follows the same override the rest of the product follows.

    The connection the reader opened is closed again before it returns.
    That is the part of the contract that is easy to lose: a reader
    that opens its own connection and forgets to close it leaks one
    file descriptor per tick, and the symptom of that leak arrives
    hours later, in a process nobody suspects.
    """
    db_path = tmp_path / "state.db"
    conn = sqlite3.connect(str(db_path), isolation_level=None)
    _schema.migrate(conn)
    _seed_execution(conn, "p9")
    conn.close()

    stub = types.ModuleType("server")
    stub._state_db_path = lambda: db_path
    monkeypatch.setitem(sys.modules, "server", stub)

    opened: list = []
    real_open = _connection.open

    def _recording_open(path):
        opened_conn = real_open(path)
        opened.append(opened_conn)
        return opened_conn

    monkeypatch.setattr(_connection, "open", _recording_open)

    assert read_parked_plans() == [
        ParkedPlan(
            plan_id="p9",
            kind="execution",
            round=0,
            reason="waiting_for_quota",
        )
    ]
    assert plan_parked(None, "p9") is True

    # Every connection the reader opened was closed again.
    assert opened, "the reader did not open a connection of its own"
    for leaked in opened:
        with pytest.raises(sqlite3.ProgrammingError):
            leaked.execute("SELECT 1")


# ---------------------------------------------------------------------------
# The working directory the row records
# ---------------------------------------------------------------------------


def test_read_parked_plans_reads_project_dir():
    """The reader brings the recorded working directory out with it.

    The park lives in ``exec_status`` / ``stop_reason``, but the
    directory the run was in lives in a third column — and it is the
    column the start path needs.  A run that stopped for capacity has
    no pause checkpoint to carry the directory, so the durable row is
    the only place it can come from; a reader that does not bring it
    out leaves the resumer with nothing to hand over, and the start
    path refuses the plan (400) on every tick, forever.

    The directory is carried as it is recorded: no resolution, no
    normalisation, no default.  The start path resolves it itself, and
    a reader that resolved it too would be a second opinion about
    which directory the run was in.
    """
    conn = _state_db()
    _seed_execution(conn, "p9", project_dir="/tmp/worktrees/p9")

    parked = read_parked_plans(conn)

    assert [entry.plan_id for entry in parked] == ["p9"]
    assert [entry.project_dir for entry in parked] == ["/tmp/worktrees/p9"]


def test_read_parked_plans_without_project_dir_still_reads_the_row():
    """A row that records no directory is still a parked plan.

    The column is optional in the schema and empty in every row written
    before the run had a directory, so the reader has to cope with its
    absence: the plan is parked either way.  What it cannot be is
    *revived* — which is a fact the resumer reports, not a reason for
    the reader to pretend the plan is not parked.

    This is the backwards-compatible half of the change: an old row
    reads as before, with no directory attached.
    """
    conn = _state_db()
    _seed_execution(conn, "p9")

    parked = read_parked_plans(conn)

    assert parked == [
        ParkedPlan(
            plan_id="p9",
            kind="execution",
            round=0,
            reason="waiting_for_quota",
        )
    ]
    assert parked[0].project_dir is None


# ---------------------------------------------------------------------------
# The wait the marker carries
# ---------------------------------------------------------------------------
#
# A quota park is recorded in two places, and they say different things.
# The plan's own ``tasks.json`` marker says *why* the run stopped and
# *how long* the provider's room stays gone; the durable row says that
# the plan is parked at all.
#
# The wait lives in the marker, so the read side has to be able to read
# it back.  A wait that is written but never read is a wait nothing
# respects: the sweep would revive the plan on the first tick, and the
# plan would hit the same wall again.


def _write_marker(plan_dir: Path, detail: dict) -> Path:
    """Write a ``tasks.json`` carrying the quota marker with ``detail``."""
    plan_dir.mkdir(parents=True, exist_ok=True)
    tasks_file = plan_dir / "tasks.json"
    tasks_file.write_text(
        json.dumps(
            {
                "tasks": [],
                "stop_reason": "waiting_for_quota",
                "reason_detail": json.dumps(detail),
            }
        ),
        encoding="utf-8",
    )
    return tasks_file


def test_quota_wait_detail_normalizes_wait_sec(tmp_path):
    """The marker's wait comes back as a number.

    The wait is the floor under the revival, so the read side has to
    answer with a number a deadline can be computed from — and with the
    same number the marker was written with, or the deadline is a
    different one from the one the provider asked for.

    The rest of the marker is left alone: the providers, the flag and
    the moment are the marker's to say, and a reader that re-derived
    them would be a second opinion about a record that already exists.
    """
    tasks_file = _write_marker(
        tmp_path / "plans" / "p1",
        {
            "providers": ["deepseek"],
            "needs_manual_topup": False,
            "waited_sec": 30,
            "wait_sec": 60,
            "at": "2026-12-20T00:00:00Z",
        },
    )

    detail = routes_execution._quota_wait_detail(tasks_file)

    assert detail is not None
    assert detail["wait_sec"] == 60.0
    assert detail["providers"] == ["deepseek"]
    assert detail["needs_manual_topup"] is False
    assert detail["waited_sec"] == 30.0
    assert detail["at"] == "2026-12-20T00:00:00Z"


def test_quota_wait_detail_normalizes_a_malformed_wait_sec(tmp_path):
    """A wait that says nothing usable is written as zero.

    A malformed wait must not become a *short* wait and must not
    become an exception: a wait of ``"abc"`` is not a wait of zero
    seconds, it is a wait nobody recorded.  The detail the HTTP layer
    reads says zero, because the detail is a number field and a number
    it can be.

    What the detail cannot say is the thing that matters: zero is both
    "the provider asked for no wait" and "nobody could read a wait at
    all".  The reader that decides whether a plan may be revived reads
    the marker itself and keeps the two apart — see
    ``test_a_marker_with_an_unreadable_wait_carries_no_usable_window``.

    The key stays in the detail when the marker carried one, so a
    consumer reads the same shape either way and only the value
    differs.
    """
    for raw in ("abc", -5, float("nan"), None):
        tasks_file = _write_marker(
            tmp_path / "plans" / f"p-{raw}",
            {"providers": ["deepseek"], "wait_sec": raw},
        )

        detail = routes_execution._quota_wait_detail(tasks_file)

        assert detail is not None, raw
        assert detail["wait_sec"] == 0.0, raw


def test_quota_wait_detail_keeps_a_legacy_marker_readable(tmp_path):
    """A marker written before the wait existed reads as it always did.

    The wait is only in the detail when the marker carries one.  A plan
    parked by an older build has no wait to report, and its detail
    reads exactly as it did before — the alternative (inventing a
    ``0.0`` for every marker) would change what every reader of the
    detail sees, including the ones that compare it whole.
    """
    tasks_file = _write_marker(
        tmp_path / "plans" / "p1",
        {"providers": ["deepseek"], "waited_sec": 30},
    )

    detail = routes_execution._quota_wait_detail(tasks_file)

    assert detail is not None
    assert "wait_sec" not in detail
    # The absence is the old behaviour: no window, no deadline.
    assert detail.get("wait_sec", 0.0) == 0.0


def test_quota_wait_detail_malformed_returns_none_safely(tmp_path):
    """A plan file that cannot be read is not a marker — and never raises.

    The disposition that reads this marker decides whether a run that
    stopped for capacity is *parked* or *failed*.  A file that cannot
    be parsed has to say "not a marker" rather than raise: a raised
    error on this path is a 500 on a run that is only waiting for
    capacity to come back.

    A marker whose *detail* is broken is a different case, and it is
    the opposite one: the detail is lost, the marker stands.  A plan
    whose marker cannot be parsed is still parked, and parking it is
    what keeps its tasks eligible for another dispatch.
    """
    plan_dir = tmp_path / "plans" / "p1"
    plan_dir.mkdir(parents=True)

    broken = plan_dir / "broken.json"
    broken.write_text("{this is not json at all", encoding="utf-8")
    assert routes_execution._quota_wait_detail(broken) is None

    not_an_object = plan_dir / "list.json"
    not_an_object.write_text("[1, 2, 3]", encoding="utf-8")
    assert routes_execution._quota_wait_detail(not_an_object) is None

    assert routes_execution._quota_wait_detail(plan_dir / "missing.json") is None

    broken_detail = plan_dir / "broken_detail.json"
    broken_detail.write_text(
        json.dumps(
            {
                "stop_reason": "waiting_for_quota",
                "reason_detail": "this is not json either",
            }
        ),
        encoding="utf-8",
    )
    assert routes_execution._quota_wait_detail(broken_detail) == {}


def test_parked_plan_reads_wait_sec_and_at_from_reason(tmp_path, monkeypatch):
    """The parked plan is read back with the wait its own marker records.

    The sweep's hard window is ``parked_at + wait_sec``, and both
    numbers come from the marker: the wait the provider's meter asked
    for, and the moment the run gave up.  A reader that dropped either
    of them would leave the sweep with nothing to count from, and a
    window nobody can compute is a window nobody respects — the plan
    would be revived on the first tick.

    The moment is read as a number of seconds, so the deadline is one
    addition away, and the timezone the marker was written in is the
    one the deadline is computed in.
    """
    plans_dir = tmp_path / "plans"
    plan_dir = plans_dir / "p9"
    plan_dir.mkdir(parents=True)
    (plan_dir / "tasks.json").write_text(
        json.dumps(
            {
                "tasks": [],
                "stop_reason": "waiting_for_quota",
                "reason_detail": json.dumps(
                    {
                        "providers": ["deepseek"],
                        "waited_sec": 30,
                        "wait_sec": 60,
                        "at": "2026-12-20T00:00:00Z",
                    }
                ),
            }
        ),
        encoding="utf-8",
    )
    monkeypatch.setattr(server, "PLANS_DIR", plans_dir)

    conn = _state_db()
    _seed_execution(conn, "p9")

    parked = read_parked_plans(conn)

    assert len(parked) == 1
    plan = parked[0]
    assert plan.wait_sec == 60.0
    assert plan.parked_at == datetime(2026, 12, 20, tzinfo=timezone.utc).timestamp()


def test_a_marker_with_an_unreadable_wait_carries_no_usable_window(
    tmp_path, monkeypatch
):
    """A wait nobody can read is not a wait of zero seconds.

    The marker is read raw, so the reader can tell "zero seconds" from
    "nobody could read a wait" — and the difference is the one that
    decides whether a plan may be revived.  A measured zero is a window
    that has already run out; a wait of unknown length may not revive
    anything.

    So the plan carries no usable wait, and it says the window was
    never measured.
    """
    plans_dir = tmp_path / "plans"
    monkeypatch.setattr(server, "PLANS_DIR", plans_dir)

    markers = (
        {"providers": ["deepseek"], "at": "2026-12-20T00:00:00Z"},
        {"providers": ["deepseek"], "wait_sec": -5, "at": "2026-12-20T00:00:00Z"},
        {"providers": ["deepseek"], "wait_sec": "abc", "at": "2026-12-20T00:00:00Z"},
        {"providers": ["deepseek"], "wait_sec": None, "at": "2026-12-20T00:00:00Z"},
        {
            "providers": ["deepseek"],
            "wait_sec": float("nan"),
            "at": "2026-12-20T00:00:00Z",
        },
    )
    for index, detail in enumerate(markers):
        plan_id = f"p{index}"
        _write_marker(plans_dir / plan_id, detail)

        conn = _state_db()
        _seed_execution(conn, plan_id)

        parked = read_parked_plans(conn)

        assert len(parked) == 1, detail
        assert parked[0].wait_sec is None, detail
        assert parked[0].wait_known is False, detail
        assert parked[0].parked_at == datetime(
            2026, 12, 20, tzinfo=timezone.utc
        ).timestamp(), detail


# ---------------------------------------------------------------------------
# The marker the production writer produces
# ---------------------------------------------------------------------------
#
# The case above builds its markers by hand, and a hand-built marker can
# say things no writer ever writes.  The cases below use the marker the
# *product* writes: the one the executor produces when it parks a run.
# A reader that only handles a marker nobody writes proves nothing
# about a plan that is really parked.


def _production_marker(wait_value) -> str:
    """The marker the production writer writes for ``wait_value``.

    The wait is fed to the *writer* — the code that parks a run — and
    not to the reader.  The writer is called the way the dispatcher
    calls it, and the marker it returns is the one that gets persisted.

    Args:
        wait_value: The wait the exhaustion signal carries.  It may be
            anything at all, including a word or a NaN: the writer must
            never raise on it.

    Returns:
        The ``reason_detail`` string the writer persisted.
    """
    from agent import AutonomousAgent

    class _TaskManager:
        def set_stop_reason(self, reason, detail):
            self.reason = reason
            self.detail = detail

    agent = types.SimpleNamespace(
        task_manager=_TaskManager(),
        logger=None,
    )
    exc = types.SimpleNamespace(
        providers=["deepseek"],
        needs_manual_topup=False,
        waited_sec=0.0,
        wait_sec=wait_value,
        readings=[],
    )
    return AutonomousAgent._stop_reason_for_quota_wait(agent, exc, None, 1, 1)


def _park_the_plan(plans_dir: Path, plan_id: str, marker: str) -> None:
    """Persist ``marker`` as ``plan_id``'s quota marker."""
    plan_dir = plans_dir / plan_id
    plan_dir.mkdir(parents=True, exist_ok=True)
    (plan_dir / "tasks.json").write_text(
        json.dumps(
            {
                "tasks": [],
                "stop_reason": "waiting_for_quota",
                "reason_detail": marker,
            }
        ),
        encoding="utf-8",
    )


def test_a_marker_the_production_wrote_from_a_malformed_wait_says_it_was_never_measured(
    tmp_path, monkeypatch
):
    """A wait nobody could read must not come back as a measured zero.

    The writer has to write a number it can write: a marker that
    raised would be a crash instead of a park, and the crash happens on
    the one path whose whole job is to stop the run gently.  So a
    malformed wait is normalised into a zero — and a normalised zero is
    NOT the same fact as "the provider asked for no wait".

    The marker therefore says which of the two it was, and the reader
    keeps the plan parked when the answer is "nobody measured it": a
    wait of unknown length is not a wait of no length.

    The marker here is the one the production writer produces, so this
    case cannot be satisfied by a marker shape the product never
    writes.
    """
    plans_dir = tmp_path / "plans"
    monkeypatch.setattr(server, "PLANS_DIR", plans_dir)

    for index, raw in enumerate((-5.0, "abc", float("nan"))):
        plan_id = f"pw{index}"
        marker = _production_marker(raw)

        written = json.loads(marker)
        assert written["wait_known"] is False, (
            "the marker must say that nobody measured the wait "
            f"(got {written.get('wait_known')!r} for {raw!r})"
        )
        _park_the_plan(plans_dir, plan_id, marker)

        conn = _state_db()
        _seed_execution(conn, plan_id)

        parked = read_parked_plans(conn)

        assert len(parked) == 1, raw
        assert parked[0].wait_known is False, (
            "a wait nobody could read must not read back as a measured "
            f"one (got {parked[0].wait_known!r} for {raw!r})"
        )


def test_a_marker_the_production_wrote_from_a_measured_zero_still_carries_a_window(
    tmp_path, monkeypatch
):
    """A measured zero is a window that has already run out.

    The flag may only ever hold the window *down*.  A wait of zero that
    the provider really asked for is the one case in which an immediate
    revival is right, so the marker must say "measured" and the reader
    must believe it.

    The writer never raises on the way: a signal that carries no wait at
    all is still a signal that the providers ran dry.
    """
    plans_dir = tmp_path / "plans"
    monkeypatch.setattr(server, "PLANS_DIR", plans_dir)

    for index, raw in enumerate((0.0, 60.0)):
        plan_id = f"pm{index}"
        marker = _production_marker(raw)

        written = json.loads(marker)
        assert written["wait_known"] is True, (
            "a wait that was really measured must be said to be "
            f"measured (got {written.get('wait_known')!r} for {raw!r})"
        )
        _park_the_plan(plans_dir, plan_id, marker)

        conn = _state_db()
        _seed_execution(conn, plan_id)

        parked = read_parked_plans(conn)

        assert len(parked) == 1, raw
        assert parked[0].wait_known is True, (
            "a measured wait must read back as measured "
            f"(got {parked[0].wait_known!r} for {raw!r})"
        )
        assert parked[0].wait_sec == float(raw), raw


def test_parked_plan_reads_the_verification_rows_own_window(tmp_path, monkeypatch):
    """The verification side parks itself in its own row, and the row
    carries the window.

    The round parked because the provider had no room, and the row says
    how long that room stays gone and since when.  A reader that left
    the row's runtime state out saw a parked round with no window at
    all — and revived it on the first tick, straight back into the wall
    it had just hit.

    So the window comes back with the plan, and the plan says the
    window was measured.
    """
    plans_dir = tmp_path / "plans"
    monkeypatch.setattr(server, "PLANS_DIR", plans_dir)

    conn = _state_db()
    _seed_verification_park(
        conn,
        "pv1",
        {"wait_sec": 600.0, "at": "2026-12-20T00:00:00Z", "wait_known": True},
    )

    parked = read_parked_plans(conn)

    assert len(parked) == 1
    plan = parked[0]
    assert plan.kind == "verification"
    assert plan.wait_sec == 600.0
    assert plan.parked_at == datetime(2026, 12, 20, tzinfo=timezone.utc).timestamp()
    assert plan.wait_known is True


def test_a_verification_row_with_an_unreadable_wait_carries_no_usable_window(
    tmp_path, monkeypatch
):
    """A verification row whose wait nobody can read carries no window.

    The same conservative answer the execution side gets: a wait of
    unknown length is not a wait of no length.  The row-level case is
    the one that matters here, because this is where the wait actually
    comes from — the reader used to drop the window entirely and revive
    the round on the first tick.
    """
    plans_dir = tmp_path / "plans"
    monkeypatch.setattr(server, "PLANS_DIR", plans_dir)

    details = (
        {"at": "2026-12-20T00:00:00Z"},
        {"wait_sec": -5.0, "at": "2026-12-20T00:00:00Z"},
        {"wait_sec": "abc", "at": "2026-12-20T00:00:00Z"},
        {"wait_sec": None, "at": "2026-12-20T00:00:00Z"},
        {"wait_sec": float("nan"), "at": "2026-12-20T00:00:00Z"},
    )
    for index, detail in enumerate(details):
        conn = _state_db()
        _seed_verification_park(conn, f"pv{index}", detail)

        parked = read_parked_plans(conn)

        assert len(parked) == 1, detail
        assert parked[0].wait_sec is None, detail
        assert parked[0].wait_known is False, detail


def test_a_verification_row_that_says_its_window_was_never_measured(
    tmp_path, monkeypatch
):
    """A record that says "the window was never measured" is believed.

    The wait itself may be perfectly readable — a number the provider
    asked for — and the record may still say that the window was never
    measured.  The record knows something the number does not, so the
    plan is told that the window is unknown: the number stays, and the
    flag says the window may not be relied on.
    """
    plans_dir = tmp_path / "plans"
    monkeypatch.setattr(server, "PLANS_DIR", plans_dir)

    conn = _state_db()
    _seed_verification_park(
        conn,
        "pv1",
        {"wait_sec": 600.0, "wait_known": False, "at": "2026-12-20T00:00:00Z"},
    )

    parked = read_parked_plans(conn)

    assert len(parked) == 1
    assert parked[0].wait_sec == 600.0
    assert parked[0].wait_known is False


def test_parked_plan_without_a_marker_carries_no_window(tmp_path, monkeypatch):
    """A parked plan whose record says nothing carries no window.

    The row says the plan is parked; the record says how long it has to
    wait.  A plan with no marker at all — a plan parked by an older
    build, a plan whose file was rewritten — is still a parked plan,
    and it is read the way it was read before the wait existed: no
    wait, no moment, and therefore no deadline.

    The verification side is the same case: a row that carries no park
    record of its own says nothing about a window either.
    """
    plans_dir = tmp_path / "plans"
    monkeypatch.setattr(server, "PLANS_DIR", plans_dir)

    conn = _state_db()
    _seed_execution(conn, "p9")
    _seed_verification(conn, "pv9")

    parked = read_parked_plans(conn)

    assert len(parked) == 2
    for plan in parked:
        assert plan.wait_sec == 0.0, plan
        assert plan.parked_at is None, plan
        # The record says nothing about the window at all, which is not
        # the same as saying the window was never measured.
        assert plan.wait_known is None, plan
