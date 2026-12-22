"""The resume sweep — one pass over the parked plans.

What the sweep is
-----------------
Requirement R2 says the parked work goes back out by itself within two
minutes; R3 says one plan runs once; R4 says every automatic revival
writes a line.  Those three are properties of a *sweep* — a single pass
that asks "who is parked?", asks "is the quota window open again?", and
then puts the answers together.  This file pins that pass.

The order of the two questions is the load-bearing part
-------------------------------------------------------
**The table is read first, and the probe is sent second.**  A sweep that
probed first would ask the provider quota endpoint on every heartbeat
tick — thirty seconds apart, all night, on a machine with nothing parked
at all.  That is a real cost (a request per tick) paid for no possible
benefit: with nothing parked there is nothing the reading could revive.
So the sweep reads the parked table, and only a table with rows in it
licenses a probe.

The four decisions the sweep makes
---------------------------------
1. **Nothing parked → nothing happens, and no probe is sent.**  The
   probe is not merely unused in that case — it is not *called*, and
   the case below pins that by handing the sweep a probe that records
   its own calls.
2. **The quota has to be back before anything is started.**  A reading
   that is empty, or one where every provider is still exhausted, is
   the answer "the window is still shut" — and the answer is "start
   nothing".  This is the negative control: it is what makes the
   "quota recovered" case mean something.
3. **One plan cannot block the next.**  The caller is a heartbeat
   thread; an exception raised out of one plan's revival would stop the
   sweep for *every* plan.  So a failure is absorbed, logged, and the
   sweep moves on.
4. **A plan is not retried on every tick.**  R2 asks for a revival
   within two minutes; a plan whose revival is *refused* would
   otherwise be retried every thirty seconds, writing a line every
   thirty seconds, forever.  So a plan that was attempted recently is
   left alone until the retry window has passed.

The two log lines
-----------------
R4 fixes the shape of the *success* line::

    quota_recovered_resume plan=<id> round=<n> reason=quota_recovered

That line is what an operator reads to answer "did the automatic
revival happen, and for which round?".  A plan whose revival was
*refused* is a different event, and it gets a different line — one that
says so — because a sweep that reported a refusal in the success
vocabulary would claim a revival that did not happen.

The probe is injected (``probe=``), the clock is injected (``now=``) and
the revival callers are injected (``resume_execution_fn=`` /
``resume_verification_fn=``), so that the contract can be pinned
without a server, a database or a plan directory.
"""

from __future__ import annotations

import json
import logging
import sqlite3
import sys
import time
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace

import pytest

BACKEND_DIR = Path(__file__).resolve().parents[2]
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))

# ``server`` resolves the plan directory the execution side parks
# itself in, so the sweep reads the marker's window from there.
import server  # noqa: E402
import quota_resume  # noqa: E402
from quota_resume import ParkedPlan  # noqa: E402
from state_machine.db import schema as _schema  # noqa: E402

pytestmark = pytest.mark.unit


# ---------------------------------------------------------------------------
# Fixtures / helpers
# ---------------------------------------------------------------------------

#: The stamp the seeded rows carry.  A constant, because nothing in this
#: criterion reads a timestamp — and a constant keeps the seed honest.
_STAMP = "2026-11-15T00:00:00Z"


def _state_db() -> sqlite3.Connection:
    """An in-memory state database carrying the *real* schema.

    The real schema is applied on purpose: a hand-written
    ``CREATE TABLE plan_execution (plan_id, exec_status)`` would let
    the sweep drift away from the columns the product actually writes,
    and the drift would only show up in production.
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
    """Write one parked ``plan_verification`` row that carries its detail.

    The verification side parks itself and writes the park's own
    metadata — how long the wait is, and since when — into the row's
    ``runtime_state``.  A seed that leaves ``runtime_state`` empty is a
    park that recorded nothing, which is a different case from a park
    that recorded a window; this helper is how the two are told apart.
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


def _open_window():
    """A provider whose quota window is open again."""
    return SimpleNamespace(exhausted=False)


def _closed_window():
    """A provider whose quota window is still shut."""
    return SimpleNamespace(exhausted=True)


@pytest.fixture(autouse=True)
def _clear_the_retry_ledger():
    """The retry ledger is module state; every case starts with it empty.

    Without this, a case that leaves an attempt behind would put the
    next case's plan into its cooldown and the two cases would depend
    on each other — the failure mode this file is supposed to be
    pinning, not reproducing.
    """
    quota_resume._LAST_ATTEMPT.clear()
    yield
    quota_resume._LAST_ATTEMPT.clear()


@pytest.fixture(autouse=True)
def _clear_the_park_reason_ledger():
    """The park-reason ledger is module state too, and it starts empty.

    It remembers why a plan was last left parked, so that a condition
    which does not change is said once.  A case that left an entry
    behind would silence the next case's line — and the next case
    would then be asserting on a ledger it does not own.
    """
    quota_resume._LAST_PARK_REASON.clear()
    yield
    quota_resume._LAST_PARK_REASON.clear()


@pytest.fixture(autouse=True)
def _the_routing_table_names_p1(monkeypatch):
    """The routing table names exactly the provider these cases use.

    2026-12-19.  The sweep asks "is the quota window open again?" of
    the providers the ROUTING TABLE names, and of nobody else — a
    provider nobody routes to is not evidence either way.

    So the table is pinned here.  Without this the answer would depend
    on whether the machine running the case happens to have a routing
    table and a CC Switch database: the same case would be green in a
    container (no table, so the whole-map fallback) and red on the
    developer's box (a real table naming four other providers, so
    ``p1`` is filtered out and the plan never revives).  A test whose
    answer depends on the machine it runs on pins nothing.

    A case that wants a different fleet patches the seam itself.
    """
    monkeypatch.setattr(
        quota_resume, "_routed_provider_names", lambda: ["p1"]
    )


# ---------------------------------------------------------------------------
# Nothing parked: no probe is sent
# ---------------------------------------------------------------------------


def test_sweep_skips_probe_when_nothing_parked():
    """An empty table means the sweep never asks the quota endpoint.

    This is the case the background of R2 warns about: a heartbeat that
    probes on every tick drags a request to the provider endpoint every
    thirty seconds, forever, on a machine that has nothing to revive.
    So the sweep reads the table *first*, and the probe is called only
    when the table had rows.

    The probe here records its own calls, so "not called" is an
    observation rather than an inference from the empty result.
    """
    conn = _state_db()
    calls: list = []

    def probe():
        calls.append("probed")
        return {"p1": _open_window()}

    assert quota_resume.run_resume_sweep(conn=conn, probe=probe, now=1000.0) == []
    assert calls == []


# ---------------------------------------------------------------------------
# The revival happens, and it is written down
# ---------------------------------------------------------------------------


def test_sweep_resumes_and_logs(caplog):
    """A parked plan with the window open is revived, and the line is written.

    R4 fixes the shape of the line an operator reads: which plan, which
    round, and why.  All three fields are asserted here — a line that
    carried the plan but not the round would answer "was it revived?"
    without answering "which round?", and the round is exactly what
    tells two revivals of the same plan apart.
    """
    conn = _state_db()
    _seed_execution(conn, "p9")
    revived: list = []

    def resume_execution_fn(plan: ParkedPlan) -> bool:
        revived.append(plan.plan_id)
        return True

    with caplog.at_level(logging.INFO, logger="quota_resume"):
        resumed = quota_resume.run_resume_sweep(
            conn=conn,
            probe=lambda: {"p1": _open_window()},
            now=1000.0,
            resume_execution_fn=resume_execution_fn,
        )

    assert resumed == ["p9"]
    assert revived == ["p9"]
    assert any(
        "quota_recovered_resume plan=p9 round=0 reason=quota_recovered"
        in record.getMessage()
        for record in caplog.records
    )


def test_sweep_resumes_a_parked_verification_round(caplog):
    """A parked verification round is revived through the verification caller.

    The two kinds are not interchangeable: a revival has to go out
    through the start path that owns that kind of work, and the line
    R4 asks for carries the round the revival continued.  So the round
    in the line is the verification's own round, not the execution's
    zero.
    """
    conn = _state_db()
    _seed_verification(conn, "p8", round=3)
    revived: list = []

    def resume_verification_fn(plan: ParkedPlan) -> bool:
        revived.append((plan.plan_id, plan.round))
        return True

    with caplog.at_level(logging.INFO, logger="quota_resume"):
        resumed = quota_resume.run_resume_sweep(
            conn=conn,
            probe=lambda: {"p1": _open_window()},
            now=1000.0,
            resume_verification_fn=resume_verification_fn,
        )

    assert resumed == ["p8"]
    assert revived == [("p8", 3)]
    assert any(
        "quota_recovered_resume plan=p8 round=3 reason=quota_recovered"
        in record.getMessage()
        for record in caplog.records
    )


def test_sweep_revives_only_the_execution_when_both_tables_are_parked():
    """A plan parked in both tables is revived once — as the execution.

    The two tables park different work: the execution and the
    verification round.  Reviving both at once would put two start
    paths on one plan at the same moment, and the verification would
    start against an execution that is still being written.  So the
    execution goes first, and the verification round is picked up by
    the next sweep, when the execution is no longer parked.
    """
    conn = _state_db()
    _seed_execution(conn, "p9")
    _seed_verification(conn, "p9", round=2)
    executions: list = []
    verifications: list = []

    resumed = quota_resume.run_resume_sweep(
        conn=conn,
        probe=lambda: {"p1": _open_window()},
        now=1000.0,
        resume_execution_fn=lambda plan: executions.append(plan.plan_id) or True,
        resume_verification_fn=lambda plan: verifications.append(plan.plan_id) or True,
    )

    assert resumed == ["p9"]
    assert executions == ["p9"]
    assert verifications == []


# ---------------------------------------------------------------------------
# The negative control: the window is still shut
# ---------------------------------------------------------------------------


def test_sweep_gated_by_quota_recovery():
    """A reading in which every provider is exhausted starts nothing.

    This is the negative control for the whole criterion.  Without it,
    "the sweep revives a parked plan" would be a statement about the
    sweep's wiring rather than about its *gate*: the sweep has to
    notice that the window is still shut, and the answer to that
    question has to be "start nothing".

    The empty reading is the other half of the same answer, and it is
    checked here too — an empty reading is not a recovery.
    """
    conn = _state_db()
    _seed_execution(conn, "p9")
    revived: list = []

    def resume_execution_fn(plan: ParkedPlan) -> bool:
        revived.append(plan.plan_id)
        return True

    assert (
        quota_resume.run_resume_sweep(
            conn=conn,
            probe=lambda: {"p1": _closed_window()},
            now=1000.0,
            resume_execution_fn=resume_execution_fn,
        )
        == []
    )
    assert revived == []

    assert (
        quota_resume.run_resume_sweep(
            conn=conn,
            probe=lambda: {},
            now=1000.0,
            resume_execution_fn=resume_execution_fn,
        )
        == []
    )
    assert revived == []


# ---------------------------------------------------------------------------
# The retry window
# ---------------------------------------------------------------------------


def test_sweep_respects_retry_cooldown():
    """A plan attempted inside the retry window is left alone.

    R2 asks for a revival within two minutes; the sweep runs every
    thirty seconds.  Without a retry window, a plan whose revival is
    refused would be retried on every single tick and would write a
    line on every single tick — the log becomes noise and the noise
    hides the one line that matters.

    So the second pass over the same plan, at the same moment, does not
    call the revival caller at all.
    """
    conn = _state_db()
    _seed_execution(conn, "p9")
    revived: list = []

    def resume_execution_fn(plan: ParkedPlan) -> bool:
        revived.append(plan.plan_id)
        return True

    first = quota_resume.run_resume_sweep(
        conn=conn,
        probe=lambda: {"p1": _open_window()},
        now=1000.0,
        resume_execution_fn=resume_execution_fn,
    )
    second = quota_resume.run_resume_sweep(
        conn=conn,
        probe=lambda: {"p1": _open_window()},
        now=1000.0,
        resume_execution_fn=resume_execution_fn,
    )

    assert first == ["p9"]
    assert second == []
    assert revived == ["p9"]


def test_sweep_retries_after_the_retry_window():
    """Past the retry window the plan is tried again.

    The other half of the cooldown: a window that never opened would
    strand the plan forever, and R2 would never be satisfied.  So the
    window has an end, and past it the sweep tries again.
    """
    conn = _state_db()
    _seed_execution(conn, "p9")
    revived: list = []

    def resume_execution_fn(plan: ParkedPlan) -> bool:
        revived.append(plan.plan_id)
        return True

    quota_resume.run_resume_sweep(
        conn=conn,
        probe=lambda: {"p1": _open_window()},
        now=1000.0,
        resume_execution_fn=resume_execution_fn,
    )
    later = quota_resume.run_resume_sweep(
        conn=conn,
        probe=lambda: {"p1": _open_window()},
        now=1000.0 + quota_resume.MIN_RETRY_SEC,
        resume_execution_fn=resume_execution_fn,
    )

    assert later == ["p9"]
    assert revived == ["p9", "p9"]


# ---------------------------------------------------------------------------
# One plan cannot block the next
# ---------------------------------------------------------------------------


def test_sweep_isolates_one_failure(caplog):
    """A plan whose revival blows up does not stop the next plan.

    The caller is a heartbeat thread that sweeps every parked plan.  An
    exception raised out of one plan's revival would unwind that thread
    and stop the sweep for *every* plan — one broken plan would keep
    the whole fleet parked.

    So the failure is absorbed and logged, and the sweep carries on to
    the next plan.
    """
    conn = _state_db()
    _seed_execution(conn, "p1")
    _seed_execution(conn, "p2")

    def resume_execution_fn(plan: ParkedPlan) -> bool:
        if plan.plan_id == "p1":
            raise RuntimeError("the executor could not be spawned")
        return True

    with caplog.at_level(logging.ERROR, logger="quota_resume"):
        resumed = quota_resume.run_resume_sweep(
            conn=conn,
            probe=lambda: {"p1": _open_window()},
            now=1000.0,
            resume_execution_fn=resume_execution_fn,
        )

    assert resumed == ["p2"]
    assert any(record.levelno >= logging.ERROR for record in caplog.records)


# ---------------------------------------------------------------------------
# A refused revival is not a revival
# ---------------------------------------------------------------------------


def test_sweep_writes_a_warning_when_the_revival_is_refused(caplog):
    """A refused revival is reported as a refusal, in its own vocabulary.

    The success line says a revival happened.  A start path that
    refuses the plan (it is already running, it is archived, it has no
    usable working directory) means no revival happened — so it gets
    its own line, and the success line is not written for it.

    Mixing the two would be worse than either: an operator reading
    ``quota_recovered_resume`` would conclude the plan was running when
    it is not.
    """
    conn = _state_db()
    _seed_execution(conn, "p9")

    with caplog.at_level(logging.INFO, logger="quota_resume"):
        resumed = quota_resume.run_resume_sweep(
            conn=conn,
            probe=lambda: {"p1": _open_window()},
            now=1000.0,
            resume_execution_fn=lambda plan: False,
        )

    assert resumed == []
    messages = [record.getMessage() for record in caplog.records]
    assert any("quota_resume_skipped plan=p9 kind=execution" in line for line in messages)
    assert not any("quota_recovered_resume" in line for line in messages)


# ---------------------------------------------------------------------------
# The default probe
# ---------------------------------------------------------------------------


def test_default_probe_uses_the_shared_watchdog(monkeypatch):
    """Without a fixture, the probe is the shared quota watchdog's.

    The watchdog is the one place in the product that reads the
    provider quota payload, and it merges concurrent readers into one
    request.  A second reader would be a second opinion about the
    same window — and the window is a fact, not an opinion.

    The scene is named so that the probe is legible in the log next to
    the other reads of the same payload.
    """
    import quota_watchdog

    seen: list = []

    class _StubWatchdog:
        def probe(self, *, scene="", **kwargs):
            seen.append(scene)
            return {"p1": _open_window()}

    monkeypatch.setattr(quota_watchdog, "get_shared_quota_watchdog", lambda: _StubWatchdog())
    monkeypatch.delenv("PDT_QUOTA_FIXTURE", raising=False)

    reading = quota_resume._default_probe()

    assert seen == ["quota_resume_sweep"]
    assert quota_resume.quota_recovered(reading) is True


def test_default_probe_reads_the_fixture_file(monkeypatch, tmp_path):
    """With a fixture, the reading comes from the file on disk.

    The fixture exists so that an end-to-end case can *change* the
    quota reading — write the file, sweep, watch the plan start — with
    no provider endpoint involved.  The file says whether the window is
    open, and the sweep reads it the same way it reads any other
    reading.
    """
    path = tmp_path / "quota.json"
    path.write_text(json.dumps({"exhausted": False}), encoding="utf-8")
    monkeypatch.setenv("PDT_QUOTA_FIXTURE", str(path))

    reading = quota_resume._default_probe()

    assert isinstance(reading, dict)
    assert quota_resume.quota_recovered(reading) is True

    path.write_text(json.dumps({"exhausted": True}), encoding="utf-8")
    assert quota_resume.quota_recovered(quota_resume._default_probe()) is False


def test_default_probe_never_raises_on_a_bad_fixture(monkeypatch, tmp_path):
    """A broken fixture is an empty reading, not an exception.

    The sweep runs inside a heartbeat thread.  A raise here would kill
    that thread — and with it the revival of every parked plan — over a
    file that happens to be truncated.  So every way the file can be
    wrong answers the empty reading: no reading, no recovery, no
    revival, and the next tick asks again.
    """
    monkeypatch.setenv("PDT_QUOTA_FIXTURE", str(tmp_path / "absent.json"))
    assert quota_resume._default_probe() == {}

    corrupt = tmp_path / "corrupt.json"
    corrupt.write_text("{not json at all", encoding="utf-8")
    monkeypatch.setenv("PDT_QUOTA_FIXTURE", str(corrupt))
    assert quota_resume._default_probe() == {}

    not_an_object = tmp_path / "list.json"
    not_an_object.write_text(json.dumps([1, 2, 3]), encoding="utf-8")
    monkeypatch.setenv("PDT_QUOTA_FIXTURE", str(not_an_object))
    assert quota_resume._default_probe() == {}


# ---------------------------------------------------------------------------
# The working directory, all the way through the sweep
# ---------------------------------------------------------------------------
#
# The sweep is the production entry: the heartbeat calls it, it reads
# the parked plans, and it hands each one to the resumer.  The cases
# below therefore drive the whole chain — the row, the read, the
# decision, the resumer, the start path — because that chain is where
# a parked run used to stop.


def test_sweep_starts_a_parked_plan_with_the_recorded_project_dir(caplog):
    """A parked plan whose row records a directory is started with it.

    The chain that matters: the row carries the directory, the reader
    brings it out, and the resumer hands it to the start path in the
    request body.  Drop any link and the start path refuses the plan
    with a 400 — and the plan is refused again on the next tick, and
    the one after that, with nothing in the log to say why.
    """
    calls: list = []

    def fake_start(plan_id: str, req=None):
        calls.append((plan_id, req))
        return {"status": "running"}

    conn = _state_db()
    _seed_execution(conn, "p9", project_dir="/tmp/worktrees/p9")

    with caplog.at_level(logging.INFO, logger="quota_resume"):
        resumed = quota_resume.run_resume_sweep(
            conn=conn,
            probe=lambda: {"p1": _open_window()},
            now=1000.0,
            resume_execution_fn=lambda plan: quota_resume.resume_execution(
                plan, starter=fake_start
            ),
        )

    assert resumed == ["p9"]
    assert len(calls) == 1
    plan_id, req = calls[0]
    assert plan_id == "p9"
    assert req is not None
    assert req.project_dir == "/tmp/worktrees/p9"


def test_sweep_names_the_missing_project_dir_in_its_skip_line(caplog):
    """A plan with no recorded directory is skipped, and says why.

    The skip line is what an operator reads when a parked plan does
    not come back.  ``start_refused`` says "the start path said no"
    and leaves the operator to guess; ``missing_project_dir`` says
    the one thing that is true here: the row carries no working
    directory, so the start path has nowhere to put the executor.

    The line is written from inside the sweep — the production entry —
    so the reason cannot be lost between the resumer and the log.
    """
    from fastapi import HTTPException

    def fake_start(plan_id: str):
        raise HTTPException(400, "project_dir is required. Provide the absolute path.")

    conn = _state_db()
    _seed_execution(conn, "p9")

    with caplog.at_level(logging.INFO, logger="quota_resume"):
        resumed = quota_resume.run_resume_sweep(
            conn=conn,
            probe=lambda: {"p1": _open_window()},
            now=1000.0,
            resume_execution_fn=lambda plan: quota_resume.resume_execution(
                plan, starter=fake_start
            ),
        )

    assert resumed == []
    messages = [record.getMessage() for record in caplog.records]
    assert any(
        "quota_resume_skipped plan=p9 kind=execution reason=missing_project_dir" in message
        for message in messages
    )
    assert any("reason=missing_project_dir" in message for message in messages)


# ---------------------------------------------------------------------------
# The scope of the question: only the routed providers may answer it
# ---------------------------------------------------------------------------
#
# 2026-12-19.  The sweep judged "the quota window is open again" against
# the WHOLE quota map.  CC Switch's payload covers the whole machine —
# DeepSeek, Kimi, Zhipu and every other tool's providers are in it — so
# a provider nobody routes to was never exhausted, the window therefore
# always read as open, and a parked plan was revived straight back into
# the wall it had just hit.
#
# The rule: the routing table is an ALLOWLIST, so only the providers it
# names may say the window is open again.


def test_quota_recovered_ignores_a_provider_outside_the_routing_table():
    """A provider nobody routes to is not evidence that the window is open.

    This is the incident, stated at the level of the predicate: the four
    routed providers are all exhausted, and one provider the table does
    NOT name still has budget.  Judged against the whole map that reads
    as "recovered"; judged against the routed providers it is "still
    shut".
    """
    quota_map = {
        "MiniMax Token Plan Apple": _closed_window(),
        "MiniMax Token Plan Huawei": _closed_window(),
        "MiniMax Token Plan Father": _closed_window(),
        "MiniMax Token Plan mother": _closed_window(),
        "DeepSeek API": _open_window(),
    }

    assert quota_resume.quota_recovered(
        quota_map,
        providers=[
            "MiniMax Token Plan Apple",
            "MiniMax Token Plan Huawei",
            "MiniMax Token Plan Father",
            "MiniMax Token Plan mother",
        ],
    ) is False, (
        "a provider the routing table does not name must not open the "
        "window — that is what revived the plan into the wall"
    )


def test_quota_recovered_is_true_when_one_routed_provider_is_open():
    """One routed provider with budget IS a recovery."""
    quota_map = {
        "p1": _closed_window(),
        "p2": _open_window(),
        "DeepSeek API": _closed_window(),
    }

    assert quota_resume.quota_recovered(quota_map, providers=["p1", "p2"]) is True


def test_quota_recovered_is_false_when_no_routed_provider_has_a_reading():
    """A provider set that matches nobody in the reading is not a recovery.

    "No reading" is not "an open window": a provider the reading does
    not mention was never asked, and treating it as open would revive a
    plan on the strength of a question nobody answered.
    """
    quota_map = {"DeepSeek API": _open_window()}

    assert quota_resume.quota_recovered(quota_map, providers=["p1"]) is False


def test_quota_recovered_without_a_provider_set_keeps_the_whole_map_answer():
    """The single-argument call is unchanged.

    Several callers have no provider set to narrow the reading by, and
    their answer must stay what it was: any entry that is not exhausted
    is a recovery.
    """
    quota_map = {"p1": _closed_window(), "DeepSeek API": _open_window()}

    assert quota_resume.quota_recovered(quota_map) is True
    assert quota_resume.quota_recovered({"p1": _closed_window()}) is False
    assert quota_resume.quota_recovered({}) is False


def test_sweep_does_not_revive_on_a_provider_outside_the_routing_table(
    monkeypatch, caplog,
):
    """The sweep leaves the plan parked when only an unrouted provider is open.

    This is the whole accident, driven through the production entry: the
    parked plan, the probe, the sweep.  The reading says the four routed
    providers are all shut and one provider nobody routes to has budget.
    The plan must stay parked, and the log must NOT carry a revival
    line.
    """
    monkeypatch.setattr(
        quota_resume,
        "_routed_provider_names",
        lambda: [
            "MiniMax Token Plan Apple",
            "MiniMax Token Plan Huawei",
            "MiniMax Token Plan Father",
            "MiniMax Token Plan mother",
        ],
    )
    conn = _state_db()
    _seed_execution(conn, "p9")
    revived: list = []

    with caplog.at_level(logging.INFO, logger="quota_resume"):
        resumed = quota_resume.run_resume_sweep(
            conn=conn,
            probe=lambda: {
                "MiniMax Token Plan Apple": _closed_window(),
                "MiniMax Token Plan Huawei": _closed_window(),
                "MiniMax Token Plan Father": _closed_window(),
                "MiniMax Token Plan mother": _closed_window(),
                "DeepSeek API": _open_window(),
            },
            now=1000.0,
            resume_execution_fn=lambda plan: revived.append(plan.plan_id) or True,
        )

    assert resumed == []
    assert revived == [], (
        "the plan must stay parked — a provider the routing table does not "
        "name is not evidence that the window is open"
    )
    messages = [record.getMessage() for record in caplog.records]
    assert not any("quota_recovered_resume" in line for line in messages), (
        f"no revival may be reported (got {messages!r})"
    )


def test_sweep_revives_when_a_routed_provider_is_open(caplog):
    """The ordinary case still revives.

    The filter narrows the question; it must not close it.  A routed
    provider with budget is a recovery, and the plan comes back.
    """
    conn = _state_db()
    _seed_execution(conn, "p9")
    revived: list = []

    with caplog.at_level(logging.INFO, logger="quota_resume"):
        resumed = quota_resume.run_resume_sweep(
            conn=conn,
            probe=lambda: {"p1": _open_window(), "DeepSeek API": _closed_window()},
            now=1000.0,
            resume_execution_fn=lambda plan: revived.append(plan.plan_id) or True,
        )

    assert resumed == ["p9"]
    assert revived == ["p9"]
    assert any(
        "quota_recovered_resume plan=p9 round=0 reason=quota_recovered"
        in record.getMessage()
        for record in caplog.records
    )


def test_sweep_falls_back_to_the_whole_reading_without_a_routing_table(
    monkeypatch, caplog,
):
    """No routing table means the whole map is the fleet.

    A deployment with no routing table dispatches without tier limits,
    so every provider CC Switch reports IS one of ours, and the
    whole-map reading is the right answer.  The sweep must say it fell
    back — an operator reading the log has to be able to tell which
    question was asked.
    """
    monkeypatch.setattr(quota_resume, "_routed_provider_names", lambda: [])
    conn = _state_db()
    _seed_execution(conn, "p9")
    revived: list = []

    with caplog.at_level(logging.INFO, logger="quota_resume"):
        resumed = quota_resume.run_resume_sweep(
            conn=conn,
            probe=lambda: {"DeepSeek API": _open_window()},
            now=1000.0,
            resume_execution_fn=lambda plan: revived.append(plan.plan_id) or True,
        )

    assert resumed == ["p9"], (
        "without a routing table the whole reading is the fleet's reading"
    )
    assert revived == ["p9"]
    messages = [record.getMessage() for record in caplog.records]
    assert any(
        "the routing table names no providers" in line for line in messages
    ), f"the fallback must be said out loud (got {messages!r})"


def test_sweep_never_asks_for_a_probe_when_nothing_is_parked(monkeypatch):
    """An empty table still ends the sweep before the probe.

    The routing scope does not change the ORDER of the two questions: the
    table is read first, and nothing parked means no probe is sent.
    """
    monkeypatch.setattr(
        quota_resume, "_routed_provider_names", lambda: ["p1"]
    )
    conn = _state_db()
    calls: list = []

    def probe():
        calls.append("probed")
        return {"p1": _open_window()}

    assert quota_resume.run_resume_sweep(conn=conn, probe=probe, now=1000.0) == []
    assert calls == []


# ---------------------------------------------------------------------------
# A reading that could not be taken is not a window that opened
# ---------------------------------------------------------------------------
#
# The defect, at the level of the predicate.  CC Switch reports a
# provider it could not meter as a reading whose ``exhausted`` flag is
# false — the budget is not *known* to be spent, so the flag does not
# say it is spent.  Read that default as "there is room", the reading
# revives a plan straight back into the wall it just hit, and the plan
# parks again on the next tick, forever.
#
# So the two signals that say "this meter could not be read" are both
# refusals, and each of them refuses on its own.


def test_quota_recovered_unreadable_is_not_recovery():
    """A reading that could not be taken is not an open window.

    ``exhausted=False`` on an unreadable reading does not mean "there
    is room": it means nobody could tell.  Treating the default as
    evidence is what revived the plan into the wall.
    """
    reading = {
        "deepseek": SimpleNamespace(
            exhausted=False, unreadable=True, shape="unreadable"
        ),
    }

    assert quota_resume.quota_recovered(reading) is False, (
        "an unreadable reading carries no verdict — it must not open the "
        "window"
    )


def test_quota_recovered_shape_unreadable_rejected():
    """The shape refuses on its own, with no flag beside it.

    The flag and the shape are two spellings of the same fact, and a
    reading may carry one without the other.  A reading that says
    "unreadable" in its shape and nothing else is just as unreadable,
    so it is refused just as firmly.
    """
    reading = {
        "deepseek": SimpleNamespace(
            exhausted=False, unreadable=False, shape="unreadable"
        ),
    }

    assert quota_resume.quota_recovered(reading) is False, (
        "the shape alone says the meter could not be read"
    )


def test_quota_recovered_mixes_unreadable_and_readable_providers():
    """One readable provider with room is still a recovery.

    The unreadable reading is refused; the readable one is not.  A
    fleet that has one provider with room can carry the work that was
    parked, so the refusal must not swallow the whole map.
    """
    mixed = {
        "p1": SimpleNamespace(exhausted=False, unreadable=True, shape="unreadable"),
        "p2": _open_window(),
    }
    all_unreadable = {
        "p1": SimpleNamespace(exhausted=False, unreadable=True, shape="unreadable"),
        "p2": SimpleNamespace(exhausted=False, unreadable=False, shape="unreadable"),
    }

    assert quota_resume.quota_recovered(mixed) is True
    assert quota_resume.quota_recovered(all_unreadable) is False


def test_quota_recovered_with_an_empty_provider_set_is_not_recovery():
    """An empty provider set names nobody, and nobody says nothing.

    The whole-map answer is a different question: it asks about every
    provider in the reading.  A set that matches nobody is not a
    recovery, and it never was.
    """
    reading = {"p1": _open_window()}

    assert quota_resume.quota_recovered(reading, providers=[]) is False


def test_sweep_leaves_the_plan_parked_when_the_reading_is_unreadable(caplog):
    """An unreadable reading parks the plan, and says why.

    The plan waits for a reading that says something.  There is no
    upper bound on that wait — an unreadable meter says nothing about
    when it will come back — and no escalation: the provider's quota
    is infrastructure, and infrastructure waits.
    """
    conn = _state_db()
    _seed_execution(conn, "p9")
    revived: list = []

    with caplog.at_level(logging.INFO, logger="quota_resume"):
        resumed = quota_resume.run_resume_sweep(
            conn=conn,
            probe=lambda: {
                "p1": SimpleNamespace(
                    exhausted=False, unreadable=True, shape="unreadable"
                ),
            },
            now=1000.0,
            resume_execution_fn=lambda plan: revived.append(plan.plan_id) or True,
        )

    assert resumed == []
    assert revived == [], (
        "an unreadable reading must not revive the plan"
    )
    messages = [record.getMessage() for record in caplog.records]
    assert any("quota_unreadable" in line for line in messages), (
        f"the reason the plan stayed parked must be written down "
        f"(got {messages!r})"
    )


def test_sweep_does_not_repeat_the_unreadable_line_on_every_tick(caplog):
    """The condition does not change from tick to tick, so the line does not.

    The sweep runs every thirty seconds.  A provider whose meter stays
    unreadable would have one line written every thirty seconds,
    forever, and the line that matters would be buried under the line
    that repeats.
    """
    conn = _state_db()
    _seed_execution(conn, "p9")

    def unreadable_probe():
        return {
            "p1": SimpleNamespace(
                exhausted=False, unreadable=True, shape="unreadable"
            ),
        }

    with caplog.at_level(logging.INFO, logger="quota_resume"):
        for tick in range(5):
            assert quota_resume.run_resume_sweep(
                conn=conn, probe=unreadable_probe, now=1000.0 + 30 * tick
            ) == []

    lines = [
        record.getMessage()
        for record in caplog.records
        if "quota_unreadable" in record.getMessage()
    ]
    assert len(lines) == 1, (
        f"the unreadable reason is written when it changes, not on every "
        f"tick (got {lines!r})"
    )


# ---------------------------------------------------------------------------
# The wait a plan recorded is a floor, not a suggestion
# ---------------------------------------------------------------------------
#
# The plan parked because the provider had no room, and the reading that
# parks it says how long that room stays gone.  A probe that answers
# "there is room again" before that moment is not evidence — it is the
# reading of a provider that has not recharged yet — so the plan waits.


def _parked_plan(**overrides) -> ParkedPlan:
    """A parked verification round, as the sweep sees it."""
    fields = {
        "plan_id": "p1",
        "kind": "verification",
        "round": 1,
        "reason": "waiting_for_quota",
    }
    fields.update(overrides)
    return ParkedPlan(**fields)


def test_sweep_respects_wait_sec_floor(monkeypatch):
    """A plan whose wait has not run out stays parked.

    The reading says the window is open, but the plan recorded a wait
    of sixty seconds and only fifty-nine have passed.  One second is
    the difference between "the room is back" and "the room is still
    gone", and the sweep answers the second one.
    """
    plan = _parked_plan(wait_sec=60.0, parked_at=1000.0)
    monkeypatch.setattr(quota_resume, "read_parked_plans", lambda conn: [plan])
    revived: list = []

    def resume_verification_fn(parked) -> bool:
        revived.append(parked.plan_id)
        return True

    resumed = quota_resume.run_resume_sweep(
        conn=None,
        probe=lambda: {"p1": _open_window()},
        now=1059.0,
        resume_verification_fn=resume_verification_fn,
    )

    assert resumed == [], (
        "the plan must stay parked until its own wait has run out"
    )
    assert revived == [], (
        "no revival may be attempted before the wait has run out"
    )


def test_sweep_revives_once_the_wait_window_has_passed(monkeypatch):
    """At the deadline the plan comes back.

    The window is a floor, not a gate: at exactly the moment the wait
    runs out the plan may be revived, and after that it is revived the
    way any other parked plan is.
    """
    plan = _parked_plan(wait_sec=60.0, parked_at=1000.0)
    monkeypatch.setattr(quota_resume, "read_parked_plans", lambda conn: [plan])
    revived: list = []

    resumed = quota_resume.run_resume_sweep(
        conn=None,
        probe=lambda: {"p1": _open_window()},
        now=1060.0,
        resume_verification_fn=lambda parked: revived.append(parked.plan_id) or True,
    )

    assert resumed == ["p1"]
    assert revived == ["p1"]


def test_sweep_ignores_a_wait_of_zero(monkeypatch):
    """A plan that recorded no wait carries no window.

    Zero is the default, and it is what every plan parked before this
    rule existed carries.  The sweep answers it the way it always
    answered it.
    """
    plan = _parked_plan(wait_sec=0.0, parked_at=1000.0)
    monkeypatch.setattr(quota_resume, "read_parked_plans", lambda conn: [plan])
    revived: list = []

    resumed = quota_resume.run_resume_sweep(
        conn=None,
        probe=lambda: {"p1": _open_window()},
        now=1000.0,
        resume_verification_fn=lambda parked: revived.append(parked.plan_id) or True,
    )

    assert resumed == ["p1"]
    assert revived == ["p1"]


def test_sweep_keeps_a_plan_with_an_unreadable_wait_parked(monkeypatch):
    """A wait nobody can read is not "no wait" — the plan keeps waiting.

    A record carrying a negative number, a word, a null or a NaN says
    nothing about how long the provider's room stays gone.  It used to
    be normalised to zero, and a zero wait is a window that has already
    run out — so the plan was revived on the first tick and put
    straight back into the wall it had just hit.

    A wait that cannot be read is a wait of *unknown* length now, and
    the only safe reading of an unknown length is "not yet".  The plan
    stays parked until somebody measures the window again.
    """
    for index, malformed in enumerate((-5.0, "abc", None, float("nan"))):
        plan = _parked_plan(
            plan_id=f"p{index}", wait_sec=malformed, parked_at=1000.0
        )
        monkeypatch.setattr(
            quota_resume, "read_parked_plans", lambda conn, plan=plan: [plan]
        )
        revived: list = []

        resumed = quota_resume.run_resume_sweep(
            conn=None,
            probe=lambda: {"p1": _open_window()},
            now=1000.0,
            resume_verification_fn=lambda parked: revived.append(parked.plan_id) or True,
        )

        assert resumed == [], (
            f"a wait nobody can read ({malformed!r}) must not revive the plan"
        )
        assert revived == []


def test_sweep_keeps_a_plan_whose_window_was_never_measured_parked(monkeypatch):
    """A plan whose wait was never measured keeps waiting.

    "I do not know how long this takes" and "this takes no time" are
    different facts, and only one of them may revive a plan.  A record
    that says it never measured the window carries no usable wait, so
    the plan stays parked — the same conservative answer a malformed
    wait gets.
    """
    plan = _parked_plan(plan_id="p0", wait_sec=0.0, parked_at=1000.0, wait_known=False)
    monkeypatch.setattr(quota_resume, "read_parked_plans", lambda conn: [plan])
    revived: list = []

    resumed = quota_resume.run_resume_sweep(
        conn=None,
        probe=lambda: {"p1": _open_window()},
        now=1000.0,
        resume_verification_fn=lambda parked: revived.append(parked.plan_id) or True,
    )

    assert resumed == [], "a window that was never measured must not revive the plan"
    assert revived == []


# ---------------------------------------------------------------------------
# The verification row carries its own window
# ---------------------------------------------------------------------------
#
# The verification side parks itself and writes the park's metadata into
# its own row.  A reader that reads the row but not the metadata sees a
# parked plan with no window at all — and revives it on the first tick,
# which puts the round straight back into the wall it just hit.


def test_sweep_respects_the_verification_rows_own_window():
    """A parked verification round waits for its own window to run out.

    The row says the wait is ten minutes and says since when.  A probe
    that answers "the room is back" before that moment is not evidence —
    it is the reading of a provider that has not recharged yet — so the
    round stays parked.  At the deadline it comes back.
    """
    conn = _state_db()
    parked_at = datetime(2026, 12, 20, tzinfo=timezone.utc).timestamp()
    _seed_verification_park(
        conn,
        "pv1",
        {"wait_sec": 600.0, "at": "2026-12-20T00:00:00Z", "wait_known": True},
    )
    revived: list = []

    resumed = quota_resume.run_resume_sweep(
        conn=conn,
        probe=lambda: {"p1": _open_window()},
        now=parked_at + 599.0,
        resume_verification_fn=lambda parked: revived.append(parked.plan_id) or True,
    )

    assert resumed == [], "the round must stay parked until its own wait runs out"
    assert revived == []

    resumed = quota_resume.run_resume_sweep(
        conn=conn,
        probe=lambda: {"p1": _open_window()},
        now=parked_at + 600.0,
        resume_verification_fn=lambda parked: revived.append(parked.plan_id) or True,
    )

    assert resumed == ["pv1"], "the round comes back once its wait has run out"
    assert revived == ["pv1"]


def test_sweep_keeps_a_verification_row_with_an_unreadable_wait_parked():
    """A verification row whose wait nobody can read stays parked.

    The same conservative answer the malformed wait gets on the
    execution side: a wait of unknown length is not a wait of no
    length.  The row-level case matters because this is where the wait
    actually comes from — the reader used to drop the window entirely
    and revive the round on the first tick.
    """
    conn = _state_db()
    parked_at = datetime(2026, 12, 20, tzinfo=timezone.utc).timestamp()
    for index, detail in enumerate(
        (
            {"at": "2026-12-20T00:00:00Z"},
            {"wait_sec": -5.0, "at": "2026-12-20T00:00:00Z"},
            {"wait_sec": "abc", "at": "2026-12-20T00:00:00Z"},
            {"wait_sec": None, "at": "2026-12-20T00:00:00Z"},
            {"wait_sec": float("nan"), "at": "2026-12-20T00:00:00Z"},
        )
    ):
        _seed_verification_park(conn, f"pv{index}", detail)
        revived: list = []

        resumed = quota_resume.run_resume_sweep(
            conn=conn,
            probe=lambda: {"p1": _open_window()},
            now=parked_at + 1.0,
            resume_verification_fn=lambda parked: revived.append(parked.plan_id) or True,
        )

        assert resumed == [], (
            f"a wait nobody can read ({detail!r}) must not revive the round"
        )
        assert revived == []


# ---------------------------------------------------------------------------
# The execution side's own marker decides
# ---------------------------------------------------------------------------
#
# The execution side parks itself in the plan's ``tasks.json`` marker,
# and that marker is where its window comes from.  The cases below use
# the marker the *product* writes — the one the executor produces when
# it parks a run — so the sweep is asked about a plan that is really
# parked and not about a marker shape no writer ever emits.


def _park_by_the_production_writer(
    plans_dir: Path, plan_id: str, wait_value
) -> str:
    """Park ``plan_id`` the way the executor parks it.

    The wait is fed to the writer, and the marker the writer returns is
    persisted on the plan's ``tasks.json`` — the same two steps the
    product takes when a run stops for capacity.

    Args:
        plans_dir: The directory the plans live in.
        plan_id: The plan to park.
        wait_value: The wait the exhaustion signal carries.  It may be
            a word, a negative number or a NaN: the writer must never
            raise on it.

    Returns:
        The ``reason_detail`` string that was persisted.
    """
    from agent import AutonomousAgent

    class _TaskManager:
        def set_stop_reason(self, reason, detail):
            self.reason = reason
            self.detail = detail

    agent = SimpleNamespace(
        task_manager=_TaskManager(),
        logger=None,
    )
    exc = SimpleNamespace(
        providers=["p1"],
        needs_manual_topup=False,
        waited_sec=0.0,
        wait_sec=wait_value,
        readings=[],
    )
    reason_detail = AutonomousAgent._stop_reason_for_quota_wait(
        agent, exc, None, 1, 1,
    )
    plan_dir = plans_dir / plan_id
    plan_dir.mkdir(parents=True, exist_ok=True)
    (plan_dir / "tasks.json").write_text(
        json.dumps(
            {
                "tasks": [],
                "stop_reason": "waiting_for_quota",
                "reason_detail": reason_detail,
            }
        ),
        encoding="utf-8",
    )
    return reason_detail


def test_sweep_keeps_a_plan_parked_when_its_own_marker_never_measured_the_wait(
    tmp_path, monkeypatch
):
    """The plan's own marker holds it, even though the quota is back.

    The chain is the one the product runs: the writer parks the run,
    the marker is persisted, the sweep reads it back and decides.  A
    wait nobody could read is a wait of *unknown* length, and an
    unknown length is not a length of zero — so the plan stays parked
    until somebody measures the window again.

    The writer normalises that wait into a number it can write (a park
    that raises is a crash, not a park), which is why the marker has to
    say separately that nobody measured it.  A sweep that read the
    number alone revived the plan on the first tick, straight back into
    the wall it had just hit.
    """
    plans_dir = tmp_path / "plans"
    monkeypatch.setattr(server, "PLANS_DIR", plans_dir)

    for index, raw in enumerate((-5.0, "abc", float("nan"))):
        plan_id = f"pm{index}"
        _park_by_the_production_writer(plans_dir, plan_id, raw)

        conn = _state_db()
        _seed_execution(conn, plan_id)
        revived: list = []

        resumed = quota_resume.run_resume_sweep(
            conn=conn,
            probe=lambda: {"p1": _open_window()},
            now=time.time(),
            resume_execution_fn=lambda parked: (
                revived.append(parked.plan_id) or True
            ),
        )

        assert resumed == [], (
            "a wait nobody could read must not revive the plan "
            f"(got {resumed!r} for {raw!r})"
        )
        assert revived == [], (
            "a wait nobody could read must not revive the plan "
            f"(got {revived!r} for {raw!r})"
        )


def test_sweep_revives_a_plan_whose_own_marker_measured_a_zero_wait(
    tmp_path, monkeypatch
):
    """A measured zero is the one case where an immediate revival is right.

    The provider said "no wait", so the window has already run out and
    the plan may come back as soon as the quota opens again.  The flag
    may only ever hold the window *down*, so a wait that was really
    measured must not be treated like one nobody measured.
    """
    plans_dir = tmp_path / "plans"
    monkeypatch.setattr(server, "PLANS_DIR", plans_dir)

    plan_id = "pm0"
    _park_by_the_production_writer(plans_dir, plan_id, 0.0)

    conn = _state_db()
    _seed_execution(conn, plan_id)
    revived: list = []

    resumed = quota_resume.run_resume_sweep(
        conn=conn,
        probe=lambda: {"p1": _open_window()},
        now=time.time(),
        resume_execution_fn=lambda parked: (
            revived.append(parked.plan_id) or True
        ),
    )

    assert resumed == [plan_id], (
        "a measured wait of zero is a window that has already run out, "
        f"so the plan comes back (got {resumed!r})"
    )
    assert revived == [plan_id]


# ---------------------------------------------------------------------------
# The fixture can say what the provider's payload says
# ---------------------------------------------------------------------------


def test_fixture_reading_keeps_the_unreadable_markers(monkeypatch, tmp_path):
    """The fixture can say "unreadable", and the sweep believes it.

    The fixture exists so that a case can *change* the reading.  A
    fixture that could not say "unreadable" would be able to say only
    half of the truth — the half that opens windows — and the marker
    the provider's payload really carries would be dropped on the way
    in.
    """
    path = tmp_path / "quota.json"
    path.write_text(
        json.dumps({"p1": {"exhausted": False, "unreadable": True}}),
        encoding="utf-8",
    )
    monkeypatch.setenv("PDT_QUOTA_FIXTURE", str(path))

    assert quota_resume.quota_recovered(quota_resume._default_probe()) is False

    path.write_text(
        json.dumps({"p1": {"exhausted": False, "shape": "unreadable"}}),
        encoding="utf-8",
    )

    assert quota_resume.quota_recovered(quota_resume._default_probe()) is False
