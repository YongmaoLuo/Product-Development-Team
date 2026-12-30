"""2026-12-30: a fresh round is not stale because the PREVIOUS round's logs are old.

The incident
------------
Production, 2026-12-30 12:08-12:10, plan ``20261214-Perpetual-Selection``:

* 12:08:06 — ``POST /api/plan/.../lifecycle/start`` → ``dispatched=verification``
  ``detail=start_verification(fresh)``.  The auto entry runs **round 4**
  (``resumed=False``); the round's start is ``2026-12-30T12:08:07.057657``
  (``started_at_ts=1798603687.057657``, recorded in the plan's own
  ``.verification_runtime.json``).
* 12:08:07 — the preflight lets the round through (``__preflight__
  base_drift_none``).
* 12:09:29 — the watchdog ticks.  The round's worker has **not** started yet
  (it starts at 12:10:43 — the box was running six plans at once), so the
  plan directory holds no log file of round 4 at all.  The newest
  ``logs/verification_*.log`` on disk is round 3's
  ``verification_3_20261227_200542.log``, whose mtime is 2026-12-27 20:30:19:

  .. code-block:: text

     [verification_watchdog] staleness plan=20261214-Perpetual-Selection
       file=('logs/verification_*.log', 'logs/vp_attempts/*.log', 'logs/repair_*.log')
       age=229149.9s threshold=900.0 reason=verification_log_stale
       heartbeat_seen=True last_heartbeat_age_sec=2364

  229149.9 s is 63.6 hours — the age of the PREVIOUS round's log, not of
  this round's silence.  The round had been running for **82 seconds**.
* 12:09:31 — the triage then reads round 3's log for the VPs "in flight"
  (eight unpaired ``vp_start`` records from three days earlier) and the
  death sequence kills leftovers; 12:09:32 the plan is written
  ``failed / verification_log_stale``.
* 12:10:43 — the round's worker starts, two minutes after the plan was
  already dead.

The defect
----------
The watchdog measured **this round's** silence against **the plan
directory**: "the newest mtime among the files the plan ever wrote".  A
plan directory is shared by every round the plan ever ran, so the moment a
new round begins the newest file in it belongs to the PREVIOUS round.  Two
questions were asked about the wrong thing:

* *how long has THIS round been silent?* — answered with the previous
  round's log mtime (63.6 h instead of 82 s);
* *which VPs are in flight in THIS round?* — answered with the previous
  round's unpaired ``vp_start`` records (eight VPs that had finished days
  earlier).

The contract this file pins
---------------------------
1. The staleness ladder measures **this round**: only files written at or
   after the round's own start are its output evidence, and a round that
   has written none of them yet is measured from its own start.
2. The triage's "VPs in flight" come from **this round**'s log only.
3. The existing verdicts are untouched: a round that has been silent for
   longer than the threshold is still stale, and the triage still decides
   between ``stale hold`` and ``truly dead past hard cap`` by the age.
"""

from __future__ import annotations

import json
import os
import time
from datetime import datetime, timedelta
from pathlib import Path
from unittest.mock import Mock, patch

import pytest

import server as server_mod
import verification_loop as vl


PLAN = "plan-fresh-round-stale"

#: The watchdog's staleness threshold (the production default).
STALENESS_SECONDS = 900.0

#: The hard ceiling (the production default is derived from the
#: threshold; pinned here so the ages below are exact).
HARD_CAP_SECONDS = 2700.0

#: The age the incident's round had when the watchdog condemned it: the
#: round began at 12:08:07 and the tick came at 12:09:29.
INCIDENT_ROUND_AGE = 82.0

#: The age of the PREVIOUS round's log (2026-12-27 20:30:19, three days
#: before the incident).
PREVIOUS_ROUND_LOG_AGE = 3 * 24 * 3600.0


# ---------------------------------------------------------------------------
# helpers
# ---------------------------------------------------------------------------


def _vp_start(vp_id: str, ts: str = "2026-12-27T20:05:00") -> dict:
    """A ``vp_start`` with no ``vp_complete`` after it — a VP in flight."""
    return {
        "event_type": "vp_start",
        "verification_point_id": vp_id,
        "timestamp": ts,
    }


def _write_round_log(
    plan_dir: Path, name: str, entries: list, age: float,
) -> Path:
    """A round log carrying ``entries``, last written ``age`` seconds ago."""
    logs = plan_dir / "logs"
    logs.mkdir(parents=True, exist_ok=True)
    path = logs / name
    with open(path, "w", encoding="utf-8") as handle:
        for entry in entries:
            handle.write(json.dumps(entry, ensure_ascii=False) + "\n")
    stamp = time.time() - age
    os.utime(path, (stamp, stamp))
    return path


def _running_state(
    round_age: float,
    thread_alive: bool = True,
    round_no: int = 4,
) -> dict:
    """The legacy round record the watchdog reads.

    ``started_at_ts`` is the round's own start — the anchor of the whole
    staleness ladder (the same field the startup-grace guard reads).
    """
    started = time.time() - round_age
    thread = Mock()
    thread.is_alive.return_value = thread_alive
    return {
        "plan_id": PLAN,
        "verification_status": "running",
        "verification_round": round_no,
        "thread": thread,
        "started_at": datetime.fromtimestamp(started).isoformat(),
        "started_at_ts": started,
    }


def _stale_events(plan_id: str = PLAN) -> list:
    """The stale judgements recorded for ``plan_id``, oldest first."""
    return [
        event
        for event in vl._VERIFICATION_STALE_EVENTS
        if event.get("plan_id") == plan_id
    ]


def _run_lazy_check() -> Mock:
    """Drive the REAL watchdog entry point, terminal write observable.

    ``_lazy_check_verification`` is what the server's heartbeat calls once
    per running plan — this is the production decision, not an internal
    helper.
    """
    with patch.object(server_mod, "_persist_verification_terminal") as persist, \
         patch.object(server_mod, "_mark_verification_failed_dead") as mark, \
         patch.object(server_mod, "_cleanup_dead_verification_processes") as cleanup, \
         patch.object(server_mod, "_kill_orphaned_vp_processes",
                      return_value=[]) as orphan_kill, \
         patch.object(server_mod, "_kill_sub_agent_process"):
        server_mod._lazy_check_verification(PLAN)
    persist._mark = mark  # type: ignore[attr-defined]
    persist._cleanup = cleanup  # type: ignore[attr-defined]
    persist._orphan_kill = orphan_kill  # type: ignore[attr-defined]
    return persist


@pytest.fixture
def plan_env(tmp_path, monkeypatch):
    """A plan directory the watchdog may read, and nothing else.

    The plan directory, the thresholds and the HITL sweep are all inside
    the test's own tree: the sweep is orthogonal to the staleness ladder,
    and it would otherwise reach for the state database of the machine the
    test runs on.
    """
    plans_root = tmp_path / "plans"
    plan_dir = plans_root / PLAN
    plan_dir.mkdir(parents=True)
    # The tee/junit artifact root: the liveness probe globs it for a
    # fresh artifact of the VP it is asking about.  Pointed at the test's
    # own tree, because the real /tmp holds artifacts of whatever else
    # runs on this machine — and an artifact that happens to be there
    # would answer the probe for us.
    tmp_root = tmp_path / "tmp"
    tmp_root.mkdir()
    monkeypatch.setattr(server_mod, "PLANS_DIR", plans_root)
    monkeypatch.setattr(server_mod, "_VP_TMP_ROOT", tmp_root)
    monkeypatch.setattr(
        server_mod, "VERIFICATION_WATCHDOG_STALENESS_SECONDS", STALENESS_SECONDS,
    )
    monkeypatch.setattr(
        server_mod, "VERIFICATION_HARD_STALE_SECONDS", HARD_CAP_SECONDS,
    )
    # The liveness probe shells out to ``pgrep``; default it to "no
    # matching process" so the triage is deterministic.
    monkeypatch.setattr(
        server_mod, "_vp_artifact_processes", lambda vp_id: []
    )
    monkeypatch.setattr(vl, "_expire_hitl_decisions", lambda now: 0)
    monkeypatch.setattr(vl, "_handle_hitl_strict_timeout", lambda plan_id, now: None)
    server_mod._WATCHDOG_STATS["per_plan_last_action_ts"].pop(PLAN, None)
    server_mod._execution_state.pop(PLAN, None)
    server_mod._verification_state.pop(PLAN, None)
    vl._VERIFICATION_STALE_EVENTS.clear()
    yield plan_dir
    server_mod._verification_state.pop(PLAN, None)
    server_mod._execution_state.pop(PLAN, None)
    server_mod._WATCHDOG_STATS["per_plan_last_action_ts"].pop(PLAN, None)
    vl._VERIFICATION_STALE_EVENTS.clear()


# ---------------------------------------------------------------------------
# 1. the incident, as a test
# ---------------------------------------------------------------------------


def test_a_fresh_round_is_not_condemned_by_the_previous_rounds_log(plan_env):
    """The round that had been running for 82 s is NOT stale.

    The plan directory holds round 3's log (three days old, with eight
    unpaired ``vp_start`` records in it) and nothing of round 4's own.
    The watchdog must read that as "this round has been silent for 82 s",
    not as "this round has been silent for 63.6 hours" — and 82 s is not
    silence, it is a round that has just begun.

    Nothing may be written: no stale verdict, no death sequence, no
    terminal write.
    """
    _write_round_log(
        plan_env,
        "verification_3_20261227_200542.log",
        [_vp_start(f"VP-{n:03d}") for n in (11, 12, 18, 22, 23, 54, 57, 59)],
        age=PREVIOUS_ROUND_LOG_AGE,
    )
    server_mod._verification_state[PLAN] = _running_state(INCIDENT_ROUND_AGE)

    persist = _run_lazy_check()

    assert persist.assert_not_called() is None, (
        "a round that has been running for 82 s must not be written off — "
        f"the watchdog fired: {persist.call_args_list!r}"
    )
    assert persist._mark.call_args_list == [], (  # type: ignore[attr-defined]
        "no in-memory mark may be written for a round that just began"
    )
    assert persist._cleanup.call_args_list == [], (  # type: ignore[attr-defined]
        "the death sequence must not run for a round that just began"
    )
    assert _stale_events() == [], (
        "the previous round's log must not produce a stale judgement: "
        f"{_stale_events()!r}"
    )
    assert server_mod._verification_state[PLAN]["verification_status"] == "running"


def test_the_previous_rounds_log_does_not_report_vps_in_flight(plan_env):
    """The eight unpaired ``vp_start`` records are NOT VPs in flight.

    They belong to round 3, which finished three days ago.  The triage
    asks "which VPs are running in THIS round", and the answer for a round
    that has not written a log of its own is: none.
    """
    _write_round_log(
        plan_env,
        "verification_3_20261227_200542.log",
        [_vp_start("VP-011"), _vp_start("VP-012")],
        age=PREVIOUS_ROUND_LOG_AGE,
    )
    server_mod._verification_state[PLAN] = _running_state(INCIDENT_ROUND_AGE)

    activity = server_mod._read_latest_round_vp_activity(
        plan_env,
        since_ts=time.time() - INCIDENT_ROUND_AGE,
    )
    assert activity == {}, (
        "the previous round's unpaired vp_start records are not VPs in "
        f"flight: {activity!r}"
    )


# ---------------------------------------------------------------------------
# 2. this round's own silence is still silence
# ---------------------------------------------------------------------------


def test_this_rounds_own_silence_is_still_stale(plan_env):
    """A round that has written nothing for longer than the threshold is
    stale — the fix measures THIS round, it does not excuse it.

    The age is the round's own: 1000 s since the round began.  That is
    past the 900 s threshold, so the ladder fires — and the triage holds
    it (no VP in flight, the thread is alive, the age is under the hard
    cap), exactly as it always did.
    """
    _write_round_log(
        plan_env,
        "verification_3_20261227_200542.log",
        [_vp_start("VP-011")],
        age=PREVIOUS_ROUND_LOG_AGE,
    )
    server_mod._verification_state[PLAN] = _running_state(1000.0)

    persist = _run_lazy_check()

    events = _stale_events()
    assert len(events) == 1, f"expected one stale judgement, got {events!r}"
    assert events[0]["reason"] == "verification_log_stale", events[0]
    # The age is THIS round's silence — not the previous round's log.
    assert 1000.0 - 60.0 <= events[0]["age_sec"] <= 1000.0 + 60.0, (
        f"the age must be the round's own silence, got {events[0]['age_sec']!r}"
    )
    # Under the hard cap, with the thread alive: held, not written off.
    persist.assert_not_called()


def test_this_round_silent_past_the_hard_cap_is_written_off(plan_env):
    """The other half of the contract: the hard cap still kills.

    A round that has been silent for longer than the hard cap is dead,
    and the fix does not make it immortal.
    """
    _write_round_log(
        plan_env,
        "verification_3_20261227_200542.log",
        [_vp_start("VP-011")],
        age=PREVIOUS_ROUND_LOG_AGE,
    )
    server_mod._verification_state[PLAN] = _running_state(
        HARD_CAP_SECONDS + 120.0,
    )

    persist = _run_lazy_check()

    persist.assert_called_once()
    assert persist.call_args[0][2] == "verification_log_stale", (
        f"the stop reason must name the silent round log: "
        f"{persist.call_args[0][2]!r}"
    )


def test_a_fresh_round_log_keeps_the_round_alive(plan_env):
    """A round that IS writing its own log is not stale."""
    _write_round_log(
        plan_env,
        "verification_4_20261230_121044.log",
        [_vp_start("VP-011", ts="2026-12-30T12:10:44")],
        age=10.0,
    )
    server_mod._verification_state[PLAN] = _running_state(INCIDENT_ROUND_AGE)

    persist = _run_lazy_check()

    persist.assert_not_called()
    assert _stale_events() == []


# ---------------------------------------------------------------------------
# 3. the triage's VPs come from this round
# ---------------------------------------------------------------------------


def test_this_rounds_unpaired_vp_start_is_still_a_vp_in_flight(
    plan_env, monkeypatch,
):
    """The floor must not blind the watchdog: a VP this round started and
    has not finished IS in flight.

    The probe is stubbed so the question the triage asked is observable:
    which VPs did it consider?
    """
    # The log was written AFTER the round began (its age is smaller than
    # the round's) and it has been silent for longer than the threshold —
    # so the ladder fires and the triage asks about the VP.
    _write_round_log(
        plan_env,
        "verification_4_20261230_121044.log",
        [_vp_start("VP-011", ts="2026-12-30T12:10:44")],
        age=STALENESS_SECONDS + 50.0,
    )
    server_mod._verification_state[PLAN] = _running_state(
        STALENESS_SECONDS + 300.0,
    )
    probed: list = []
    monkeypatch.setattr(
        vl, "_verification_liveness_probe",
        lambda plan_id, vps: (probed.append(list(vps)) or (False, "stubbed")),
    )

    _run_lazy_check()

    assert probed == [["VP-011"]], (
        f"the triage must consider the VPs THIS round started, got {probed!r}"
    )


def test_the_previous_rounds_vps_are_not_killed_as_leftovers(
    plan_env, monkeypatch,
):
    """Past the hard cap the round is written off — but the leftovers the
    death sequence kills are THIS round's, not the previous round's.

    Before the fix the triage read round 3's eight unpaired ``vp_start``
    records and the death sequence killed those VPs by name.
    """
    _write_round_log(
        plan_env,
        "verification_3_20261227_200542.log",
        [_vp_start("VP-011"), _vp_start("VP-012")],
        age=PREVIOUS_ROUND_LOG_AGE,
    )
    server_mod._verification_state[PLAN] = _running_state(
        HARD_CAP_SECONDS + 120.0,
    )

    persist = _run_lazy_check()

    persist.assert_called_once()
    cleanup = persist._cleanup  # type: ignore[attr-defined]
    cleanup.assert_called_once()
    killed_vps = cleanup.call_args[0][1]
    assert killed_vps == [], (
        "the previous round's VPs must not be killed as this round's "
        f"leftovers: {killed_vps!r}"
    )


# ---------------------------------------------------------------------------
# 4. the edges
# ---------------------------------------------------------------------------


def test_a_record_without_a_start_stamp_keeps_the_old_behaviour(plan_env):
    """A legacy record with no start stamp at all: the grace guard is
    skipped, so the ladder never runs and nothing is judged.

    This is the pre-existing behaviour (under-protect rather than crash on
    a clock string we do not recognise) and the fix does not change it.
    """
    server_mod._verification_state[PLAN] = {
        "plan_id": PLAN,
        "verification_status": "running",
        "verification_round": 4,
        "thread": Mock(**{"is_alive.return_value": True}),
        # Neither ``started_at_ts`` nor ``started_at``.
    }

    persist = _run_lazy_check()

    persist.assert_not_called()
    assert _stale_events() == []


def test_the_start_stamp_is_derived_from_the_iso_field(plan_env):
    """A record that carries only the ISO ``started_at`` is anchored by
    it — the same answer the grace guard already gave.
    """
    started = time.time() - INCIDENT_ROUND_AGE
    server_mod._verification_state[PLAN] = {
        "plan_id": PLAN,
        "verification_status": "running",
        "verification_round": 4,
        "thread": Mock(**{"is_alive.return_value": True}),
        "started_at": datetime.fromtimestamp(started).isoformat(),
    }

    _run_lazy_check()

    assert _stale_events() == [], (
        "a round that began 82 s ago must not be stale, whatever field "
        "carries its start"
    )
    assert server_mod._verification_state[PLAN]["started_at_ts"] == pytest.approx(
        started, abs=1.0,
    )


def test_evidence_from_before_the_round_does_not_count(plan_env):
    """Evidence that predates the round is not this round's evidence.

    ``execution.log`` carries a real event, but the file was last written
    long before this round began: it may not pull the age back into the
    previous round's timeline.  The round's own silence is 500 s — under
    the threshold — so the round is NOT stale.
    """
    plan_dir = plan_env
    execution_log = plan_dir / "execution.log"
    execution_log.write_text(
        json.dumps({
            "ts": "2026-12-27T20:05:00",
            "level": "INFO",
            "event": "provider_quota_window_wait",
            "message": "a probe from the previous round",
        }) + "\n",
        encoding="utf-8",
    )
    old = time.time() - 5000.0
    os.utime(execution_log, (old, old))
    server_mod._verification_state[PLAN] = _running_state(500.0)

    persist = _run_lazy_check()

    persist.assert_not_called()
    assert _stale_events() == [], (
        "evidence from before the round began must not make the round stale: "
        f"{_stale_events()!r}"
    )
