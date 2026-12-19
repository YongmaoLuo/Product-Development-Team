"""A recycled pid is not a live VP child — even when os.kill says EPERM.

Background (2026-12-19)
-----------------------
After a backend restart, the plan's ledger still carries spawn records
whose processes died without writing an exit event (a killed child never
gets to).  The OS then recycles those pids.  On macOS a recycled pid can
belong to a system process this user may not signal, so
``os.kill(pid, 0)`` raises ``PermissionError`` (EPERM).

``routes.verification._ledger_pid_is_alive`` used to answer ``True`` on
EPERM before ever comparing the recorded start time with the live
process' start time.  A stale ``subagent`` / ``vp_service`` record
therefore looked like a live verification child, the plan's round lease
looked blocking, and ``POST /api/plan/<id>/lifecycle/start`` answered
``409 EXECUTOR_RUNNING`` for a plan nobody was running.

The rule pinned here is: **EPERM is not identity**.  The identity probe
(``process_identity.probe_result``) decides:

* identity exists and its ``create_time`` is outside the tolerance from
  the recorded one → the pid was recycled → ``False``;
* identity exists and matches → ``True``;
* no identity, machine readable → the pid names no process → ``False``;
* no identity, machine unreadable → conservative ``True``;
* the probe itself raises → conservative ``True``.

Hermeticity
-----------
Everything lives in ``tmp_path``.  The EPERM case is injected by
replacing ``os.kill`` for one pid; the probe answer is injected by
replacing ``process_identity.probe_result``.  The live-process case
spawns one child and reaps it in ``finally``.
"""

from __future__ import annotations

import os
import subprocess
import sys
import time
from pathlib import Path
from typing import Optional

import pytest

# ``server`` has to be imported FIRST: it pulls in the routers at its own
# module scope, and reaching ``routes.verification`` directly trips a
# circular import.
import server as server_mod  # noqa: E402,F401  (imported for its side effect)
import process_identity  # noqa: E402
import process_ledger as ledger  # noqa: E402
from routes import verification as routes_verification  # noqa: E402


PLAN_ID = "20261219-lease-recycled-pid"
#: The recorded start time and the recycled process' start time from the
#: 2026-12-19 incident — 14086s apart, well beyond the 2s tolerance.
RECORDED_CREATE_TIME = 1797654255.778
RECYCLED_CREATE_TIME = 1797668342.085


def _record(pid: int, *, create_time: float, role: str = "vp_service") -> ledger.ProcessRecord:
    return ledger.ProcessRecord(
        plan_id=PLAN_ID,
        role=role,
        pid=pid,
        pgid=pid,
        create_time=create_time,
        cmdline=["python", "-c", "sleep"],
        cwd="/tmp",
        owner_pid=os.getpid(),
        owner_role="backend",
    )


def _eperm_for(monkeypatch, target_pid: int) -> None:
    """Make ``os.kill(target_pid, 0)`` raise PermissionError; keep the rest."""
    real_kill = os.kill

    def fake_kill(pid, sig):
        if int(pid) == target_pid:
            raise PermissionError(1, "Operation not permitted")
        return real_kill(pid, sig)

    monkeypatch.setattr(routes_verification.os, "kill", fake_kill)


def _probe_until_identity(pid: int, tries: int = 40, delay: float = 0.05) -> Optional[process_identity.ProcessIdentity]:
    """Probe ``pid`` until an identity is readable (spawn timing on macOS)."""
    for _ in range(tries):
        identity = process_identity.probe(pid)
        if identity is not None and identity.create_time is not None:
            return identity
        time.sleep(delay)
    return None


class TestLedgerPidIsAlive:
    def test_recycled_pid_with_eperm_is_not_alive(self, monkeypatch):
        """EPERM + create_time mismatch → False (the 2026-12-19 incident)."""
        pid = 32259
        monkeypatch.setattr(
            process_identity,
            "probe_result",
            lambda p: (
                process_identity.ProcessIdentity(pid=pid, create_time=RECYCLED_CREATE_TIME),
                True,
            ),
        )
        _eperm_for(monkeypatch, pid)

        assert routes_verification._ledger_pid_is_alive(
            _record(pid, create_time=RECORDED_CREATE_TIME, role="subagent")
        ) is False

    def test_matching_live_process_is_alive(self):
        """A real live child whose start time matches the record → True."""
        proc = subprocess.Popen(
            [sys.executable, "-c", "import time; time.sleep(300)"],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            start_new_session=True,
        )
        try:
            ident = _probe_until_identity(proc.pid)
            assert ident is not None and ident.create_time is not None
            record = _record(proc.pid, create_time=ident.create_time)
            assert routes_verification._ledger_pid_is_alive(record) is True
        finally:
            proc.kill()
            proc.wait(timeout=10)

    def test_unreadable_identity_is_conservatively_alive(self, monkeypatch):
        """EPERM + probe cannot read the machine → True (conservative)."""
        pid = 32260
        monkeypatch.setattr(process_identity, "probe_result", lambda p: (None, False))
        _eperm_for(monkeypatch, pid)

        assert routes_verification._ledger_pid_is_alive(
            _record(pid, create_time=RECORDED_CREATE_TIME)
        ) is True

    def test_identity_none_and_readable_means_gone(self, monkeypatch):
        """EPERM + machine read answered "no such process" → False."""
        pid = 32261
        monkeypatch.setattr(process_identity, "probe_result", lambda p: (None, True))
        _eperm_for(monkeypatch, pid)

        assert routes_verification._ledger_pid_is_alive(
            _record(pid, create_time=RECORDED_CREATE_TIME)
        ) is False

    def test_probe_exception_is_conservatively_alive(self, monkeypatch):
        """A probe that raises is not evidence of death → True."""
        pid = 32262
        _eperm_for(monkeypatch, pid)

        def boom(_pid):
            raise RuntimeError("probe failed")

        monkeypatch.setattr(process_identity, "probe_result", boom)

        assert routes_verification._ledger_pid_is_alive(
            _record(pid, create_time=RECORDED_CREATE_TIME)
        ) is True


class TestPlanHasLiveVpChild:
    def test_stale_ledger_record_with_eperm_recycled_pid_is_not_live(self, tmp_path, monkeypatch):
        """Stale spawn record + EPERM + recycled pid → no live VP child."""
        plan_dir = tmp_path / "plan"
        plan_dir.mkdir()
        pid = 35171
        ledger.record_spawn(
            plan_dir,
            _record(pid, create_time=RECORDED_CREATE_TIME, role="subagent"),
        )
        monkeypatch.setattr(
            process_identity,
            "probe_result",
            lambda p: (
                process_identity.ProcessIdentity(pid=pid, create_time=RECYCLED_CREATE_TIME),
                True,
            ),
        )
        _eperm_for(monkeypatch, pid)

        assert routes_verification._plan_has_live_vp_child(plan_dir) is False

    def test_live_vp_child_with_matching_identity_is_live(self, tmp_path):
        """A real live VP child recorded with its true start time → True."""
        plan_dir = tmp_path / "plan"
        plan_dir.mkdir()
        proc = subprocess.Popen(
            [sys.executable, "-c", "import time; time.sleep(300)"],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            start_new_session=True,
        )
        try:
            ident = _probe_until_identity(proc.pid)
            assert ident is not None and ident.create_time is not None
            ledger.record_spawn(
                plan_dir,
                _record(proc.pid, create_time=ident.create_time, role="vp_service"),
            )
            assert routes_verification._plan_has_live_vp_child(plan_dir) is True
        finally:
            proc.kill()
            proc.wait(timeout=10)
