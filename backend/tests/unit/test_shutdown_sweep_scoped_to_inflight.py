"""The shutdown sweep is scoped to the current round — and it has a budget.

Why these tests exist
---------------------
2026-12-25, measured on this machine: the shutdown sweep walked **every**
plan's ledger — 120 ledgers, 550 MB of event stream — and it did not
finish.  The backend was SIGKILLed by the watchdog 120 s after the
executors were gone, so the state backup, the lock release and the
"shutdown complete" line never happened.  The plan that was interrupted
by the watchdog was the plan whose own shutdown had not finished.

The fix has two halves, and each is pinned here:

1. **The scope.**  The shutdown sweep now sweeps the plans of the
   *current round* — the ones this backend is running right now, plus the
   ones the scheduler holds — and nothing else.  The whole tree is the
   **boot** sweep's job, and the boot sweep is not on anyone's way out.
2. **The budget.**  Even the scoped sweep may not hold the shutdown
   hostage: it stops when the budget is spent, and it says what it left
   behind.

What the tests hold down:

* a plan outside the scope is not swept, and not even read — its ledger
  is left byte-for-byte as it was;
* the scope the server hands over is the current round's plans;
* the budget stops the sweep and says so in a warning;
* the scheduler's held plans are readable, and a database that cannot
  be read is an empty answer rather than an exception.

Hermeticity
-----------
Nothing here starts or signals a process.  The reaper is stood in for,
and the plans tree is a ``tmp_path`` the test owns.
"""

from __future__ import annotations

import json
import sqlite3
from pathlib import Path

import process_ledger as ledger
import scheduler_ownership
import server
import service_manager as sm


# ---------------------------------------------------------------------------
# helpers
# ---------------------------------------------------------------------------


def _write_ledger(plan_dir: Path, pid: int = 4242) -> Path:
    """A plan directory with a ledger that names one live process."""
    plan_dir.mkdir(parents=True, exist_ok=True)
    path = plan_dir / ledger.LEDGER_FILENAME
    path.write_text(
        json.dumps(
            {
                "event": "spawn",
                "ts": 1.0,
                "terminal": False,
                "pid": pid,
                "role": "executor",
                "record": {
                    "plan_id": plan_dir.name,
                    "role": "executor",
                    "pid": pid,
                    "pgid": pid,
                    "create_time": 1.0,
                    "cmdline": ["/bin/sleep", "30"],
                    "cwd": "",
                    "owner_pid": 1,
                    "owner_role": "backend",
                },
            }
        )
        + "\n",
        encoding="utf-8",
    )
    return path


def _spy_reap_services(monkeypatch) -> list:
    """Stand in for ``service_manager.reap_services``; record what it saw."""
    swept: list = []

    def _fake(plan_dir, plan_id="", **kwargs):
        swept.append(str(plan_id) or Path(plan_dir).name)
        return sm.ReapReport(plan_id=plan_id or Path(plan_dir).name)

    monkeypatch.setattr(sm, "reap_services", _fake)
    return swept


# ---------------------------------------------------------------------------
# the scope
# ---------------------------------------------------------------------------


def test_only_the_named_plans_are_swept(
    tmp_path, monkeypatch, plans_root_lock
):
    """给了 plan_ids，就只处理这些 plan。"""
    plans_root_lock(tmp_path)
    _write_ledger(tmp_path / "p1")
    out_of_scope = _write_ledger(tmp_path / "other", pid=4343)
    before = out_of_scope.read_bytes()
    swept = _spy_reap_services(monkeypatch)

    reports = sm.reap_all_plans(tmp_path, plan_ids=["p1"])

    assert swept == ["p1"], (
        f"the scoped sweep must sweep exactly the plans it was given; it "
        f"swept {swept!r}"
    )
    assert [r.plan_id for r in reports] == ["p1"]


def test_a_plan_outside_the_scope_is_not_read(
    tmp_path, monkeypatch, plans_root_lock
):
    """集合外的 plan：账本不被读、不被改写。

    ``read_ledger`` 读的是**整个事件流**（2026-12-25：120 个台账、550 MB），
    这正是当年把关机卡死的那一步。所以「不扫」必须等于「不读」。
    """
    plans_root_lock(tmp_path)
    _write_ledger(tmp_path / "p1")
    out_of_scope = _write_ledger(tmp_path / "other", pid=4343)
    before = out_of_scope.read_bytes()

    read: list = []
    monkeypatch.setattr(
        sm, "read_ledger", lambda plan_dir: read.append(Path(plan_dir)) or {}
    )

    def _no_enumeration(plans_dir):
        raise AssertionError(
            "the scoped sweep must not enumerate the plans tree — that is "
            "the step that reads every ledger"
        )

    monkeypatch.setattr(sm, "_plan_dirs_to_sweep", _no_enumeration)
    _spy_reap_services(monkeypatch)

    sm.reap_all_plans(tmp_path, plan_ids=["p1"])

    assert read == [], (
        f"a plan outside the scope must not have its ledger read; "
        f"{[str(p) for p in read]!r} were read"
    )
    assert out_of_scope.read_bytes() == before, (
        "the ledger of a plan outside the scope must not be modified"
    )


def test_a_plan_that_is_not_there_is_not_an_error(
    tmp_path, monkeypatch, plans_root_lock
):
    """不存在的 plan 目录直接跳过，不报错。"""
    plans_root_lock(tmp_path)
    _write_ledger(tmp_path / "p1")
    swept = _spy_reap_services(monkeypatch)

    reports = sm.reap_all_plans(tmp_path, plan_ids=["p1", "does-not-exist"])

    assert swept == ["p1"]
    assert [r.plan_id for r in reports] == ["p1"]


def test_a_plan_without_a_ledger_is_skipped(
    tmp_path, monkeypatch, plans_root_lock
):
    """没有台账的 plan 直接跳过，不报错。"""
    plans_root_lock(tmp_path)
    (tmp_path / "p2").mkdir()
    _write_ledger(tmp_path / "p1")
    swept = _spy_reap_services(monkeypatch)

    reports = sm.reap_all_plans(tmp_path, plan_ids=["p1", "p2"])

    assert swept == ["p1"]
    assert [r.plan_id for r in reports] == ["p1"]


# ---------------------------------------------------------------------------
# the budget
# ---------------------------------------------------------------------------


def test_the_budget_stops_the_sweep_and_says_so(
    tmp_path, monkeypatch, plans_root_lock, caplog
):
    """预算用完就收手，并说清楚还剩几个 plan。"""
    import time as _time

    plans_root_lock(tmp_path)
    _write_ledger(tmp_path / "p1")
    _write_ledger(tmp_path / "p2")
    _write_ledger(tmp_path / "p3")

    def _slow(plan_dir, plan_id="", **kwargs):
        _time.sleep(0.2)
        return sm.ReapReport(plan_id=plan_id or Path(plan_dir).name)

    monkeypatch.setattr(sm, "reap_services", _slow)

    with caplog.at_level("WARNING", logger="service_manager"):
        reports = sm.reap_all_plans(
            tmp_path, plan_ids=["p1", "p2", "p3"], budget_seconds=0.05
        )

    assert len(reports) == 1, (
        "the sweep must stop when the budget is spent; it produced "
        f"{len(reports)} report(s)"
    )
    assert "sweep budget exhausted" in caplog.text, (
        f"the sweep must say that it ran out of budget; it said {caplog.text!r}"
    )
    assert "2 plan(s) left for the next boot" in caplog.text, (
        f"the sweep must say how many plans it left behind; it said "
        f"{caplog.text!r}"
    )


def test_no_budget_means_no_cap(tmp_path, monkeypatch, plans_root_lock):
    """默认（budget_seconds=None）保持原行为：全部扫完。"""
    plans_root_lock(tmp_path)
    _write_ledger(tmp_path / "p1")
    _write_ledger(tmp_path / "p2")
    swept = _spy_reap_services(monkeypatch)

    sm.reap_all_plans(tmp_path, plan_ids=["p1", "p2"])

    assert sorted(swept) == ["p1", "p2"]


# ---------------------------------------------------------------------------
# the server's side of it
# ---------------------------------------------------------------------------


def test_the_shutdown_sweep_is_scoped_to_the_current_round(
    tmp_path, monkeypatch
):
    """关机清扫交给 reaper 的，是**当前轮次**的 plan 集合和预算。

    这是生产入口：``_shutdown_all_executions`` → ``_sweep_process_ledgers``
    → ``service_manager.reap_all_plans``。测试从入口进去，看它交出去的
    参数，而不是直接调内部方法。
    """
    calls: list = []

    def _fake_reap(plans_dir, **kwargs):
        calls.append(kwargs)
        return []

    monkeypatch.setattr(server, "_reap_all_plans", _fake_reap)
    # The checkpoint pass is another contract (it has its own tests); it
    # is stubbed so this file is about the sweep's scope.
    monkeypatch.setattr(server, "_shutdown_checkpoint_pass", lambda: None)
    monkeypatch.setattr(
        server, "_execution_state", {"p1": {"status": "running"}}
    )
    monkeypatch.setattr(server, "_verification_state", {})
    monkeypatch.setattr(server, "_verification_legacy_state", {})
    monkeypatch.setattr(
        server, "_verification_shutdown_interrupted_plans", {"p3"}
    )
    monkeypatch.setattr(server, "_scheduler_held_plan_ids", lambda: {"p2"})
    monkeypatch.setenv("PDT_PLANS_DIR", str(tmp_path / "plans"))

    server._shutdown_all_executions()

    assert len(calls) == 1, (
        f"the shutdown path must sweep the ledgers exactly once; it called "
        f"{len(calls)} time(s)"
    )
    kwargs = calls[0]
    assert kwargs["plan_ids"] == {"p1", "p2", "p3"}, (
        "the scope of the shutdown sweep is the current round: the "
        f"in-flight executions, the scheduler's plans and the plans this "
        f"shutdown interrupted; it was {kwargs['plan_ids']!r}"
    )
    assert kwargs["budget_seconds"] == server.SHUTDOWN_SWEEP_BUDGET_SECONDS, (
        "the shutdown sweep must carry the budget; it carried "
        f"{kwargs['budget_seconds']!r}"
    )
    assert kwargs["caller"] == "server.shutdown_sweep"


def test_a_plan_that_is_not_in_flight_is_not_in_the_scope(monkeypatch):
    """已经跑完的计划不在关机清扫的范围里。"""
    monkeypatch.setattr(
        server,
        "_execution_state",
        {"done": {"status": "completed", "ended_at": 1.0}},
    )
    monkeypatch.setattr(server, "_verification_state", {})
    monkeypatch.setattr(server, "_verification_legacy_state", {})
    monkeypatch.setattr(server, "_verification_shutdown_interrupted_plans", set())
    monkeypatch.setattr(server, "_scheduler_held_plan_ids", lambda: set())

    assert server._current_round_plan_ids() == set()


# ---------------------------------------------------------------------------
# the scheduler's held plans
# ---------------------------------------------------------------------------


def test_scheduler_held_plan_ids_reads_the_slots(tmp_path):
    """表里有行，就返回那些 plan。"""
    db_path = tmp_path / "state.db"
    conn = sqlite3.connect(str(db_path))
    try:
        conn.execute(
            "CREATE TABLE scheduler_slot (plan_id TEXT PRIMARY KEY, slot INTEGER)"
        )
        conn.execute("INSERT INTO scheduler_slot VALUES ('p1', 1)")
        conn.execute("INSERT INTO scheduler_slot VALUES ('p2', 1)")
        conn.commit()
    finally:
        conn.close()

    assert scheduler_ownership.scheduler_held_plan_ids(db_path) == {"p1", "p2"}


def test_scheduler_held_plan_ids_without_a_table_is_empty(tmp_path):
    """没有 ``scheduler_slot`` 表 → 空集合，不抛。"""
    db_path = tmp_path / "state.db"
    sqlite3.connect(str(db_path)).close()  # 库在，表不在

    assert scheduler_ownership.scheduler_held_plan_ids(db_path) == set()


def test_scheduler_held_plan_ids_without_a_database_is_empty(tmp_path):
    """库都不在 → 空集合，不抛。"""
    assert scheduler_ownership.scheduler_held_plan_ids(
        tmp_path / "missing.db"
    ) == set()
