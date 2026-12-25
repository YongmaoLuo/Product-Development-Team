"""2026-12-20 — the vLoop fixes' security matrix.

What this file is for
---------------------
The vLoop fixes are, underneath, a set of **doors that were left open**:
a quota meter that could not be read was read as "there is room", a
released-round ledger was allowed to move a start past a round that was
still in flight, a verification point without a declared scope was
silently re-run, a judgment round was allowed to lose a FAILED entry to a
prompt budget, a park with no wait was revived immediately, and a run
stopped by the operator was read as a run the server had interrupted.

Every one of those is the same shape of defect: **when the situation
cannot be decided, the code let the work through.**  So this file is
written as an adversarial matrix, not as a feature test suite:

* **the seven fail-closed gates** — one row per door, each row the
  tempting input and the answer that must come back;
* **the malformed persisted input table** — the disk is not trusted:
  broken JSON, a JSON array where an object belongs, a missing field, a
  NaN, a negative number, a truncated file;
* **the minimised log and reason** — the marker and the log event carry
  a whitelist and nothing else, and no secret sentinel rides along;
* **the persistent-unreadable soak** — a hundred ticks of a meter that
  cannot be read must not escalate, must not mark the plan as blocked on
  a human, and must not bury the one line that matters under a hundred
  identical ones;
* **the static gates** — the five write-authority gates the fixes were
  built on are still green.

The layer
---------
``integration``, not ``unit``: the matrix spans several modules
(``quota_resume``, ``routes.execution``, ``routes.verification``,
``verification_round_scope``, ``verification_agent``) and the last
case runs the static gates as a real subprocess, which is a process
boundary a unit case may not cross.

Covers: test decision point 11 (security test strategy — the
fail-closed invariants, the malformed persisted input and the write
permission boundary), arch decision point 7 (scope boundary and system
invariants), and test decision point 1 (layered fixtures, pure functions
first, mock boundaries).
"""

from __future__ import annotations

import json
import logging
import math
import os
import sqlite3
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Callable, Dict, List, Optional, Tuple

import pytest

_BACKEND_DIR = Path(__file__).resolve().parents[2]
if str(_BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(_BACKEND_DIR))

# ``server`` has to be imported FIRST: it pulls in the routers at its
# own module scope, and reaching ``routes.execution`` directly trips a
# circular import.
import server as server_mod  # noqa: E402,F401  (imported for its side effect)
import agent as agent_mod  # noqa: E402
import quota_resume  # noqa: E402
import routes.execution as routes_execution  # noqa: E402
import routes.verification as routes_verification  # noqa: E402
import verification_agent  # noqa: E402
import verification_worker  # noqa: E402
from capacity_wait import QuotaWaitExhausted, quota_wait_event_data  # noqa: E402
from quota_resume import ParkedPlan  # noqa: E402
from state_machine.db import schema as _schema  # noqa: E402
from verification_agent import (  # noqa: E402
    JUDGMENT_PROMPT_CHAR_BUDGET,
    JudgmentMergeIncomplete,
    Orchestrator,
    _merge_judgment_verdicts,
    _shard_judgment_items,
)
from verification_round_scope import (  # noqa: E402
    COVERS_MISSING_REASON,
    covers_missing_reason,
    may_reuse,
)

pytestmark = pytest.mark.integration


# ---------------------------------------------------------------------------
# The whitelists
# ---------------------------------------------------------------------------

#: The keys the ``reason_detail`` marker may carry.
#:
#: The marker is written to ``tasks.json``, which an operator reads and
#: which other processes read.  It says **why** a run stopped and **how
#: long** the provider's room stays gone — and nothing else.  A key that
#: is not on this list has no business being there, and the test below
#: fails if one shows up.
#:
#: The list is the **writer's** vocabulary (``agent.
#: _stop_reason_for_quota_wait``): ``wait_known`` says whether the wait
#: was measured at all, and the reader needs it — a wait of unknown
#: length is not a wait of no length.
MARKER_KEY_WHITELIST = frozenset(
    {
        "providers",
        "needs_manual_topup",
        "waited_sec",
        "wait_sec",
        "wait_known",
        "readings",
        "at",
    }
)

#: The keys the quota-wait **log event** may carry.
#:
#: The event is the same information as the marker, plus the one word
#: that says which kind of park it is.
EVENT_KEY_WHITELIST = frozenset(
    {
        "kind",
        "providers",
        "needs_manual_topup",
        "waited_sec",
        "wait_sec",
        "at",
    }
)

#: The keys the quota-wait **log record** may carry.
#:
#: The record is the marker plus the two attempt counters and the
#: marker itself as a string.
LOG_RECORD_KEY_WHITELIST = MARKER_KEY_WHITELIST | {
    "attempt",
    "max_attempts",
    "reason_detail",
}

#: The synthetic secrets the writer must never carry.
#:
#: These are checked as **whole strings**, not as the bare fragments
#: ``sk-`` / ``Bearer`` / ``token=``: the bare fragment ``sk-`` is a
#: substring of ``task-``, so a search for it would fire on the word
#: ``task_manager`` and on a plan named ``task-1``.  A synthetic secret
#: that appears nowhere else says exactly what it says — the writer
#: copied this string out of the run and into the marker.
#:
#: The third sentinel is spelled with a phrase instead of a
#: high-entropy string.  A high-entropy value behind the keyword
#: ``token`` is the shape of a real credential, and this repository's
#: own ``gitleaks`` gate scans the branch history — so such a literal
#: would block the push under rule ``generic-api-key`` even though it
#: opens nothing.  What the leak assertion needs is a string that
#: appears nowhere else, and the ``token=`` prefix is part of it: the
#: prefix is exactly what a writer would copy out of the run.
SECRET_SENTINELS = (
    "sk-SENTINEL-0123456789abcdef",
    "Bearer SENTINEL-0123456789abcdef",
    "token=SENTINEL-not-a-real-credential",
)

#: The five write-authority static gates the vLoop fixes were built on.
#:
#: They are run as a subprocess, in their own process, because a static
#: gate that walks the production tree is a gate about the **tree**, and
#: a tree is only visible from outside the process that imported it.
STATIC_GATE_FILES = (
    "tests/static_gates/test_authority_write_path_is_single.py",
    "tests/static_gates/test_verification_mirror_write_removed.py",
    "tests/static_gates/test_no_json_state_filename_in_backend_source.py",
    "tests/static_gates/test_state_db_path_has_one_resolver.py",
    "tests/static_gates/test_plan_routing_verification_is_not_a_source.py",
)


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _state_db() -> sqlite3.Connection:
    """An in-memory state database carrying the *real* schema."""
    conn = sqlite3.connect(":memory:", isolation_level=None)
    _schema.migrate(conn)
    return conn


def _reading_open() -> SimpleNamespace:
    """A provider whose quota window is open again."""
    return SimpleNamespace(exhausted=False, unreadable=False, shape=None)


def _reading_unreadable() -> SimpleNamespace:
    """A provider whose meter could not be read at all."""
    return SimpleNamespace(exhausted=False, unreadable=True, shape="unreadable")


class _FakeTaskManager:
    """The bit of the task manager the quota-wait writer touches."""

    def __init__(self) -> None:
        self.stop_reason: Optional[str] = None
        self.reason_detail: Optional[str] = None

    def set_stop_reason(
        self, stop_reason: str, reason_detail: Optional[str] = None
    ) -> None:
        self.stop_reason = stop_reason
        self.reason_detail = reason_detail


class _FakeLogger:
    """A logger that keeps what it was told, so the test can read it."""

    def __init__(self) -> None:
        self.records: List[Dict[str, Any]] = []

    def _record(self, level: str, event: str, message: str, **kwargs: Any) -> None:
        self.records.append(
            {
                "level": level,
                "event": event,
                "message": message,
                "task_id": kwargs.get("task_id"),
                "data": dict(kwargs.get("data") or {}),
            }
        )

    def debug(self, event: str, message: str, **kwargs: Any) -> None:
        self._record("debug", event, message, **kwargs)

    def info(self, event: str, message: str, **kwargs: Any) -> None:
        self._record("info", event, message, **kwargs)

    def warning(self, event: str, message: str, **kwargs: Any) -> None:
        self._record("warning", event, message, **kwargs)

    def error(self, event: str, message: str, **kwargs: Any) -> None:
        self._record("error", event, message, **kwargs)


def _bare_agent() -> Any:
    """An agent with nothing but the three things the writer touches.

    ``object.__new__`` is the documented way to get one — the agent's
    own docstring says a test may build it that way (``getattr`` is used
    for exactly that reason).
    """
    agent = object.__new__(agent_mod.AutonomousAgent)
    agent.task_manager = _FakeTaskManager()
    agent.logger = _FakeLogger()
    return agent


class _FakeWorkerConfig:
    """The two fields of the worker's config the sidecar reader reads."""

    def __init__(self, resume_verdicts: Optional[str], round_no: int = 3) -> None:
        self.resume = resume_verdicts is not None
        self.resume_verdicts = resume_verdicts
        self.round = round_no
        self.round_instance = 0


class _FakeWorkerContext:
    """A worker context carrying nothing but the config."""

    def __init__(self, config: _FakeWorkerConfig) -> None:
        self.config = config


def _sidecar_reader(path: Path, round_no: int = 3) -> Any:
    """A worker repository reading its sidecar from ``path``."""
    return verification_worker.FactVerifRepo(
        _FakeWorkerContext(_FakeWorkerConfig(str(path), round_no))
    )


def _writes_no_secret(blob: str) -> Optional[str]:
    """The first sentinel that appears in ``blob`` — ``None`` when none does."""
    for sentinel in SECRET_SENTINELS:
        if sentinel in blob:
            return sentinel
    return None


@pytest.fixture(autouse=True)
def _clear_the_module_ledgers():
    """The sweep's ledgers are module state; every case starts empty.

    Without this, a case that leaves a park reason behind would silence
    the next case's line — and the next case would then be asserting on
    a ledger it does not own.
    """
    quota_resume._LAST_ATTEMPT.clear()
    quota_resume._LAST_PARK_REASON.clear()
    quota_resume._LAST_REFUSAL_REASON.clear()
    yield
    quota_resume._LAST_ATTEMPT.clear()
    quota_resume._LAST_PARK_REASON.clear()
    quota_resume._LAST_REFUSAL_REASON.clear()


# ---------------------------------------------------------------------------
# 1. The seven-row fail-closed matrix
# ---------------------------------------------------------------------------


def test_fail_closed_matrix_seven_rows(monkeypatch):
    """Seven doors, seven tempting inputs, seven refusals.

    Each row is the gate, the input that would let the work through if
    the gate were open, and the answer that has to come back.  The rows
    are checked one by one so a failure names the door that was left
    open rather than "the matrix is red".
    """
    # -- row 1: an unreadable meter is not an open window --------------
    def row_quota_unreadable() -> Tuple[bool, str]:
        reading = {"p1": _reading_unreadable()}
        ok = quota_resume.quota_recovered(reading) is False
        return ok, f"quota_recovered(unreadable) -> {quota_resume.quota_recovered(reading)!r}"

    # -- row 2: the plan's own wait is a floor under the revival -------
    def row_wait_window() -> Tuple[bool, str]:
        monkeypatch.setattr(
            quota_resume, "_routed_provider_names", lambda: ["p1"]
        )
        parked = ParkedPlan(
            plan_id="p-wait",
            kind=quota_resume.KIND_VERIFICATION,
            round=1,
            reason="waiting_for_quota",
            wait_sec=60.0,
            parked_at=1000.0,
        )
        monkeypatch.setattr(
            quota_resume, "read_parked_plans", lambda conn=None: [parked]
        )
        calls: List[Any] = []
        revived = quota_resume.run_resume_sweep(
            conn=_state_db(),
            probe=lambda: {"p1": _reading_open()},
            now=1030.0,
            resume_execution_fn=lambda plan: calls.append(plan) or True,
            resume_verification_fn=lambda plan: calls.append(plan) or True,
        )
        ok = revived == [] and not calls
        return ok, (
            f"revived={revived!r} callback_calls={len(calls)} "
            f"(the wait runs out at 1060.0, the tick was at 1030.0)"
        )

    # -- row 3: only the server may park a run for a restart ------------
    def row_shutdown_park() -> Tuple[bool, str]:
        operator_stop = routes_execution._is_a_shutdown_parked_run(
            {"exec_status": "stopped", "stop_reason": "operator_stopped"}
        )
        server_stop = routes_execution._is_a_shutdown_parked_run(
            {"exec_status": "stopped", "stop_reason": "server_shutdown"}
        )
        ok = operator_stop is False and server_stop is True
        return ok, (
            f"operator_stop={operator_stop!r} server_shutdown={server_stop!r}"
        )

    # -- row 4: a released ledger may not skip a round in flight -------
    def row_released_ledger() -> Tuple[bool, str]:
        row = {
            "round": 1,
            "verification_status": "waiting_for_quota",
            "executor_state": {"released_rounds": [{"round": 2}]},
        }
        answer = routes_verification._resolve_start_round(row, None)
        ok = answer == (1, True)
        return ok, f"_resolve_start_round -> {answer!r} (expected (1, True))"

    # -- row 5: a verification point without a scope is not reusable ---
    def row_covers_missing() -> Tuple[bool, str]:
        reusable = may_reuse("PASSED", [], ("backend/quota_resume.py",), False)
        reason = covers_missing_reason(
            "PASSED", [], ("backend/quota_resume.py",), False
        )
        ok = reusable is False and reason == COVERS_MISSING_REASON
        return ok, (
            f"may_reuse={reusable!r} reason={reason!r} "
            f"(expected False / {COVERS_MISSING_REASON!r})"
        )

    # -- row 6: a must-include judgment entry is never truncated -------
    def row_judgment_shard() -> Tuple[bool, str]:
        # The entry has to be BIGGER than the budget, or the sharding
        # never reaches the branch that would have to cut it.  An entry
        # that fits is carried whole by every path, and a test that only
        # says that proves nothing.
        long_text = "F" * (JUDGMENT_PROMPT_CHAR_BUDGET + 1000)
        items = [
            {"id": "VP-059", "status": "FAILED", "text": long_text},
            {"id": "VP-060", "status": "PASSED", "text": "y" * 50},
        ]
        batches = _shard_judgment_items(items, JUDGMENT_PROMPT_CHAR_BUDGET)
        kept = [
            entry
            for batch in batches
            for entry in batch
            if entry.get("id") == "VP-059"
        ]
        alone = any(
            len(batch) == 1 and batch[0].get("id") == "VP-059"
            for batch in batches
        )
        intact = bool(kept) and kept[0].get("text") == long_text
        ok = intact and alone
        return ok, (
            f"batches={len(batches)} kept_entries={len(kept)} "
            f"alone_in_its_batch={alone} "
            f"text_length={len(kept[0].get('text') or '') if kept else 0} "
            f"(the full text is {len(long_text)} characters, the budget is "
            f"{JUDGMENT_PROMPT_CHAR_BUDGET})"
        )

    # -- row 7: a short merge is refused, and the degraded path exists --
    def row_judgment_merge() -> Tuple[bool, str]:
        execution_results = [
            {
                "vp_id": f"VP-{index:03d}",
                "status": "FAILED" if index in (59, 71, 77, 80) else "PASSED",
            }
            for index in range(1, 83)
        ]
        expected_ids = [entry["vp_id"] for entry in execution_results]
        short = [
            {"id": entry["vp_id"], "status": entry["status"]}
            for entry in execution_results
            if entry["vp_id"] != "VP-077"
        ]
        refused = False
        missing: List[str] = []
        try:
            _merge_judgment_verdicts(short, expected_ids)
        except JudgmentMergeIncomplete as incomplete:
            refused = True
            missing = list(incomplete.missing_ids)
        whole = _merge_judgment_verdicts(
            [
                {"id": entry["vp_id"], "status": entry["status"]}
                for entry in execution_results
            ],
            expected_ids,
        )
        degraded_path = hasattr(Orchestrator, "_persist_fallback_report")
        ok = refused and missing == ["VP-077"] and len(whole) == 82 and degraded_path
        return ok, (
            f"refused={refused!r} missing={missing!r} merged={len(whole)} "
            f"degraded_path={degraded_path!r}"
        )

    matrix: List[Tuple[str, Callable[[], Tuple[bool, str]]]] = [
        ("quota_recovered / unreadable reading", row_quota_unreadable),
        ("run_resume_sweep / wait window not elapsed", row_wait_window),
        ("_is_a_shutdown_parked_run / operator stop", row_shutdown_park),
        ("_resolve_start_round / stale released ledger", row_released_ledger),
        ("may_reuse / covers missing", row_covers_missing),
        ("_shard_judgment_items / must-include entry", row_judgment_shard),
        ("_merge_judgment_verdicts / short merge", row_judgment_merge),
    ]

    assert len(matrix) == 7, "the fail-closed matrix has exactly seven rows"
    for name, check in matrix:
        ok, detail = check()
        assert ok, f"fail-closed row violated: {name} — {detail}"


# ---------------------------------------------------------------------------
# 2. The malformed persisted input table
# ---------------------------------------------------------------------------


def test_malformed_persisted_inputs_never_raise(tmp_path, monkeypatch):
    """The disk is not trusted: broken input fails safe, it never raises.

    Every reader below answers a question about **persisted** state, so
    every one of them can be handed a file a human edited, a script
    truncated, or a version of the product that wrote a different shape.
    The contract is the same for all of them: **answer safely, never
    raise**.  A reader that raises takes the caller's whole request with
    it — a plan whose ``tasks.json`` is malformed must still be
    readable as "not parked", not as a 500.
    """
    # -- the released-round ledger -------------------------------------
    # The audit blob can be bytes, a string, an object, or a list whose
    # entries are not entries at all.
    bad_release = b"{not json"
    assert routes_verification._released_round_numbers(
        {"executor_state": bad_release}
    ) == frozenset()
    assert routes_verification._released_round_numbers(
        {"executor_state": "{not json"}
    ) == frozenset()
    assert routes_verification._released_round_numbers(
        {"executor_state": {"released_rounds": {"round": 2}}}
    ) == frozenset()
    assert routes_verification._released_round_numbers(
        {"executor_state": {"released_rounds": ["VP-001", None, {"no": "round"}, 7]}}
    ) == frozenset()
    assert routes_verification._released_round_numbers(None) == frozenset()
    assert routes_verification._released_round_numbers({}) == frozenset()
    # The good entries in a partly broken ledger still count.
    assert routes_verification._released_round_numbers(
        {"executor_state": {"released_rounds": [{"round": 2}, "junk", {"round": 0}]}}
    ) == frozenset({2})

    # -- the quota-wait marker -----------------------------------------
    tasks_file = tmp_path / "tasks.json"

    # A file that is not JSON at all.
    tasks_file.write_text("{not json", encoding="utf-8")
    assert routes_execution._quota_wait_detail(tasks_file) is None

    # A file whose top level is an array, not an object.
    tasks_file.write_text("[]", encoding="utf-8")
    assert routes_execution._quota_wait_detail(tasks_file) is None

    # A file that is not there at all.
    assert routes_execution._quota_wait_detail(tmp_path / "missing.json") is None

    # A marker with no detail: the marker is still a marker.
    tasks_file.write_text(
        json.dumps({"stop_reason": "waiting_for_quota"}), encoding="utf-8"
    )
    assert routes_execution._quota_wait_detail(tasks_file) == {}

    # A marker whose detail is not JSON.
    tasks_file.write_text(
        json.dumps({"stop_reason": "waiting_for_quota", "reason_detail": "{oops"}),
        encoding="utf-8",
    )
    assert routes_execution._quota_wait_detail(tasks_file) == {}

    # A marker whose detail carries every malformed shape at once.
    bad_detail = {
        "wait_sec": "abc",
        "providers": None,
        "at": float("nan"),
        "waited_sec": "not a number",
    }
    tasks_file.write_text(
        json.dumps(
            {
                "stop_reason": "waiting_for_quota",
                "reason_detail": json.dumps(bad_detail),
            }
        ),
        encoding="utf-8",
    )
    detail = routes_execution._quota_wait_detail(tasks_file)
    assert detail is not None
    assert detail["providers"] == []
    assert detail["waited_sec"] == 0.0
    assert detail["wait_sec"] == 0.0
    assert detail["needs_manual_topup"] is False

    # A negative wait and a NaN wait are both "no wait".
    for bad_wait in (-1.0, float("nan")):
        tasks_file.write_text(
            json.dumps(
                {
                    "stop_reason": "waiting_for_quota",
                    "reason_detail": json.dumps({"wait_sec": bad_wait}),
                }
            ),
            encoding="utf-8",
        )
        normalised = routes_execution._quota_wait_detail(tasks_file)
        assert normalised is not None
        assert normalised["wait_sec"] == 0.0

    # -- the worker sidecar --------------------------------------------
    # The parent hands the worker a JSON file of verdicts.  A broken
    # handover must not take the round down: the bad entries are
    # skipped and the round sees less history, which is the safe side.
    sidecar = tmp_path / "resume_verdicts.json"

    # A file that is not JSON at all: nothing was handed over.
    sidecar.write_text("{not json", encoding="utf-8")
    reader = _sidecar_reader(sidecar)
    assert reader._read_resume_verdict_entries() == []
    assert reader._load_resume_verdicts() == []

    # A file that is not there at all: the same answer.
    reader = _sidecar_reader(tmp_path / "no_such_sidecar.json")
    assert reader._read_resume_verdict_entries() == []

    # A root that is an object rather than a list: its values are the
    # entries.
    sidecar.write_text(
        json.dumps({"a": {"id": "VP-1", "round": 3}}), encoding="utf-8"
    )
    reader = _sidecar_reader(sidecar)
    assert reader._read_resume_verdict_entries() == [{"id": "VP-1", "round": 3}]

    # Entries that are not entries, and entries whose round cannot be
    # read, are skipped; the readable ones survive.
    sidecar.write_text(
        json.dumps(
            [
                "not an entry",
                None,
                {"id": "VP-2", "round": None},
                {"id": "VP-3", "round": "abc"},
                {"id": "VP-4", "round": "3"},
                {"id": "VP-5", "round": -1},
            ]
        ),
        encoding="utf-8",
    )
    reader = _sidecar_reader(sidecar)
    entries = reader._read_resume_verdict_entries()
    assert [entry["id"] for entry in entries] == ["VP-4", "VP-5"], (
        "the unreadable entries must be skipped and the readable ones kept"
    )
    # The round stamp is kept exactly as it was written — it is what
    # tells the rounds apart, and rewriting it would lose that.
    assert entries[0]["round"] == "3"
    # The current-round view holds this round's entries only: a verdict
    # reached in another round never speaks for this one.
    current = reader._load_resume_verdicts()
    assert [entry["id"] for entry in current] == ["VP-4"]

    # -- a wait that is merely huge -------------------------------------
    # A wait of an afternoon is a wait.  It is compared, never rounded,
    # and the deadline it produces does not overflow.
    huge = 1e308
    assert quota_resume._normalized_wait_sec(huge) == huge
    assert not math.isinf(1000.0 + huge)
    huge_plan = ParkedPlan(
        plan_id="p-huge",
        kind=quota_resume.KIND_EXECUTION,
        round=1,
        reason="waiting_for_quota",
        wait_sec=huge,
        parked_at=1000.0,
    )
    assert quota_resume._wait_window_elapsed(huge_plan, 1000.0) is False

    # And the reader hands the huge wait back as it was written.
    tasks_file.write_text(
        json.dumps(
            {
                "stop_reason": "waiting_for_quota",
                "reason_detail": json.dumps({"wait_sec": huge}),
            }
        ),
        encoding="utf-8",
    )
    huge_detail = routes_execution._quota_wait_detail(tasks_file)
    assert huge_detail is not None
    assert huge_detail["wait_sec"] == huge

    # -- the quota fixture ---------------------------------------------
    # The fixture is the sweep's window on the provider quota.  A file
    # that is missing, broken or not an object is the empty reading —
    # which is not a recovery, and never raises.
    monkeypatch.delenv("PDT_QUOTA_FIXTURE", raising=False)

    missing_fixture = tmp_path / "absent.json"
    monkeypatch.setenv("PDT_QUOTA_FIXTURE", str(missing_fixture))
    assert quota_resume._default_probe() == {}

    corrupt_fixture = tmp_path / "corrupt.json"
    corrupt_fixture.write_text("{not json", encoding="utf-8")
    monkeypatch.setenv("PDT_QUOTA_FIXTURE", str(corrupt_fixture))
    assert quota_resume._default_probe() == {}

    array_fixture = tmp_path / "array.json"
    array_fixture.write_text("[1, 2, 3]", encoding="utf-8")
    monkeypatch.setenv("PDT_QUOTA_FIXTURE", str(array_fixture))
    assert quota_resume._default_probe() == {}

    # The fixture that says the meter could not be read.  The fixture
    # reader keeps the ``unreadable`` marker, so the reading says what
    # it was written to say — and an unreadable reading is not a
    # recovery.
    fixture = {"deepseek": {"unreadable": True, "exhausted": False}}
    unreadable_fixture = tmp_path / "unreadable.json"
    unreadable_fixture.write_text(json.dumps(fixture), encoding="utf-8")
    monkeypatch.setenv("PDT_QUOTA_FIXTURE", str(unreadable_fixture))
    reading = quota_resume._default_probe()
    assert reading, "the fixture was read"
    entry = reading["deepseek"]
    assert getattr(entry, "unreadable", False) is True
    assert quota_resume.quota_recovered(reading) is False

    monkeypatch.delenv("PDT_QUOTA_FIXTURE", raising=False)


# ---------------------------------------------------------------------------
# 3. The minimised log and reason
# ---------------------------------------------------------------------------


def test_log_reason_whitelist_has_no_secret_sentinels(tmp_path):
    """The marker and the log carry a whitelist, and no secret.

    The marker is written to ``tasks.json`` and the event to the plan's
    own log.  Both are read by people and by other processes, so both
    carry **only** the fields that explain the park — and neither
    carries a secret.

    The sentinel is planted on the exception that caused the park, on
    attributes the whitelist does not name.  A writer that copied the
    exception wholesale would carry them out; a writer that copies the
    whitelist does not.
    """
    agent = _bare_agent()
    exc = QuotaWaitExhausted(
        providers=["deepseek"],
        needs_manual_topup=False,
        waited_sec=30.0,
        wait_sec=60.0,
        readings=[{"provider": "deepseek", "exhausted": True}],
    )
    # The secrets live on the exception, on attributes the whitelist
    # does not name.
    exc.api_key = SECRET_SENTINELS[0]
    exc.authorization = SECRET_SENTINELS[1]
    exc.session = SECRET_SENTINELS[2]

    reason_detail = agent._stop_reason_for_quota_wait(exc, task=None)

    # -- the marker ------------------------------------------------------
    marker = json.loads(reason_detail)
    assert set(marker) <= MARKER_KEY_WHITELIST, (
        f"the marker carries fields outside the whitelist: "
        f"{sorted(set(marker) - MARKER_KEY_WHITELIST)}"
    )
    assert marker["wait_sec"] == 60.0
    assert marker["providers"] == ["deepseek"]

    # -- the log record --------------------------------------------------
    logger = agent.logger
    assert logger.records, "the writer logged the park"
    for record in logger.records:
        assert set(record["data"]) <= LOG_RECORD_KEY_WHITELIST, (
            f"the log record carries fields outside the whitelist: "
            f"{sorted(set(record['data']) - LOG_RECORD_KEY_WHITELIST)}"
        )
        blob = json.dumps(record["data"], default=str) + str(record["message"])
        leaked = _writes_no_secret(blob)
        assert leaked is None, f"the log record leaked {leaked!r}"

    # -- the marker string itself ---------------------------------------
    leaked = _writes_no_secret(reason_detail)
    assert leaked is None, f"the marker leaked {leaked!r}"

    # -- the persisted round trip ---------------------------------------
    # The marker is written to ``tasks.json`` and read back by the
    # reader.  What comes back is the whitelist, too.
    tasks_file = tmp_path / "tasks.json"
    tasks_file.write_text(
        json.dumps(
            {
                "stop_reason": "waiting_for_quota",
                "reason_detail": reason_detail,
            }
        ),
        encoding="utf-8",
    )
    read_back = routes_execution._quota_wait_detail(tasks_file)
    assert read_back is not None
    assert set(read_back) <= EVENT_KEY_WHITELIST, (
        f"the reader hands back fields outside the whitelist: "
        f"{sorted(set(read_back) - EVENT_KEY_WHITELIST)}"
    )
    leaked = _writes_no_secret(json.dumps(read_back, default=str))
    assert leaked is None, f"the reader handed back {leaked!r}"

    # -- the log event payload -------------------------------------------
    event_data = quota_wait_event_data(
        providers=read_back.get("providers"),
        kind=read_back.get("kind"),
        waited_sec=read_back.get("waited_sec", 0.0),
        at=read_back.get("at"),
        needs_manual_topup=bool(read_back.get("needs_manual_topup", False)),
    )
    assert set(event_data) <= EVENT_KEY_WHITELIST, (
        f"the event carries fields outside the whitelist: "
        f"{sorted(set(event_data) - EVENT_KEY_WHITELIST)}"
    )
    leaked = _writes_no_secret(json.dumps(event_data, default=str))
    assert leaked is None, f"the event leaked {leaked!r}"


# ---------------------------------------------------------------------------
# 4. The persistent-unreadable soak
# ---------------------------------------------------------------------------


def test_persistent_unreadable_100_ticks_no_escalation_no_storm(monkeypatch):
    """A hundred ticks of an unreadable meter: no escalation, no storm.

    The provider's meter is infrastructure, and infrastructure waits.
    So a meter that cannot be read for a hundred ticks means the plan
    keeps waiting — and the consequences of that wait are all negative
    outcomes that must **not** happen:

    * **no escalation** — the reason the plan waits stays
      ``quota_unreadable`` and never turns into a refusal, a failure or
      a "blocked on a human" verdict;
    * **no log storm** — the one line that explains the park is written
      once.  A line every tick would bury it under ninety-nine copies
      of itself;
    * **no revival** — nothing is started, and no attempt is recorded,
      so there is no state to write either.
    """
    monkeypatch.setattr(quota_resume, "_routed_provider_names", lambda: ["p1"])
    parked = ParkedPlan(
        plan_id="p-soak",
        kind=quota_resume.KIND_VERIFICATION,
        round=1,
        reason="waiting_for_quota",
    )
    monkeypatch.setattr(
        quota_resume, "read_parked_plans", lambda conn=None: [parked]
    )

    records: List[logging.LogRecord] = []

    class _Collector(logging.Handler):
        def emit(self, record: logging.LogRecord) -> None:
            records.append(record)

    handler = _Collector()
    quota_resume.log.addHandler(handler)
    calls: List[Any] = []
    try:
        for tick in range(100):
            revived = quota_resume.run_resume_sweep(
                conn=_state_db(),
                probe=lambda: {"p1": _reading_unreadable()},
                now=1000.0 + tick,
                resume_execution_fn=lambda plan: calls.append(plan) or True,
                resume_verification_fn=lambda plan: calls.append(plan) or True,
            )
            assert revived == [], f"tick {tick} revived {revived!r}"
    finally:
        quota_resume.log.removeHandler(handler)

    # -- no revival, no attempt ------------------------------------------
    assert calls == [], "an unreadable meter must not revive anything"
    assert not quota_resume._LAST_ATTEMPT, (
        "an unreadable meter must not record an attempt"
    )

    # -- no escalation ---------------------------------------------------
    assert quota_resume._LAST_REFUSAL_REASON.get("p-soak") is None, (
        "an unreadable meter is not a refusal and must not escalate into one"
    )
    assert quota_resume._LAST_PARK_REASON.get("p-soak") == (
        quota_resume.UNREADABLE_REASON
    ), "the reason the plan waits must stay quota_unreadable"

    # -- no log storm ----------------------------------------------------
    unreadable_lines = [
        record for record in records
        if quota_resume.UNREADABLE_REASON in record.getMessage()
    ]
    assert len(unreadable_lines) == 1, (
        f"the unreadable line was written {len(unreadable_lines)} times over "
        f"100 ticks; it must be written once"
    )

    # -- nothing anywhere in the log says "blocked on a human" -----------
    for record in records:
        message = record.getMessage()
        assert "BLOCKED_ON_USER" not in message
        assert "blocked_on_user" not in message
        assert "escalat" not in message.lower()
        leaked = _writes_no_secret(message)
        assert leaked is None, f"the log leaked {leaked!r}"


# ---------------------------------------------------------------------------
# 5. The static gates are still green
# ---------------------------------------------------------------------------


def test_static_gates_regression():
    """The five write-authority gates still pass on this tree.

    The vLoop fixes added writes (a stop reason, a wait, a park
    metadata).  The gates that keep those writes behind the repository
    classes are the gates that say the fixes did not open a second
    writer.  They are run here as a subprocess, against the tree as it
    is on disk — a static gate that walks the production tree can only
    be trusted when it is asked from outside the process that imported
    it.
    """
    result = subprocess.run(
        [
            sys.executable,
            "-m",
            "pytest",
            "-q",
            "--no-header",
            "-p",
            "no:cacheprovider",
            *STATIC_GATE_FILES,
        ],
        cwd=str(_BACKEND_DIR),
        capture_output=True,
        text=True,
        timeout=240,
    )
    assert result.returncode == 0, (
        "the write-authority static gates are red:\n"
        f"{result.stdout[-4000:]}\n{result.stderr[-4000:]}"
    )
