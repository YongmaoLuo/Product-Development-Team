"""The timing facts — how long a command took, and how long a point took.

Background
----------
A verification round said **that** it ran and **what** it concluded, but
never **how long** anything took: the fact channel carried verdicts,
progress and a round report, and the cost of a round could not be
attributed to the command inside it that was slow.  So the round's own
cost was a number nobody could act on.

The two facts this file pins close that gap, on the channel that already
exists:

* ``command_timed`` — one verification **command** finished: its
  elapsed time, the exit code it produced, whether it ran out of its
  budget, which attempt of the budget ladder it was, and the tree it
  ran against;
* ``vp_timed`` — one verification **point** concluded: its elapsed time,
  the status it concluded with, and how many commands it ran.

What this file pins
-------------------
* **the field contract** — every field of both kinds is present, of the
  right type, and in range (``duration_ms >= 0``, ``exit_code`` may be
  ``None`` but is never a fabricated zero, ``timed_out`` is a bool);
* **the emitter owns ``epoch`` and ``seq``** — a fact that carries its
  own lands with the emitter's numbers, because those two fields are
  what the parent compares and a second source of truth for them would
  break replay;
* **the duration comes from the monotonic clock** — and only from it:
  no ``psutil``, no ``getrusage``, no wall clock that a timezone change
  could move;
* **the round's own dispatch writes the facts** — the agent's real
  dispatch path, the real repository and the real emitter, ending in the
  plan's real fact file;
* **the parent tolerates the two new kinds** — they advance the
  sequence number and change no state, a verdict fact mixed in with
  them still applies, and a damaged line still does not stop the pump.

The tests run against real files in a real temporary directory: the
properties under test are properties of a file — of its lines, their
ordering and their fields — and not of a mock.
"""

from __future__ import annotations

import asyncio
import json
import sys
import time
from pathlib import Path
from typing import Any, Dict, List, Optional

import pytest


_BACKEND_DIR = Path(__file__).resolve().parents[2]
if str(_BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(_BACKEND_DIR))


import executor_facts  # noqa: E402
# ``server`` before ``routes.verification``: the route module imports the
# server, and the server imports the route module back for one name.
import server as server_mod  # noqa: E402,F401
import verification_worker as worker  # noqa: E402
from executor_facts import FactEmitter, read_facts  # noqa: E402
from routes import verification as routes_verification  # noqa: E402
from verification_agent import VerificationAgent  # noqa: E402
from verification_worker import (  # noqa: E402
    FactVerifRepo,
    WorkerConfig,
    WorkerContext,
)


PLAN_ID = "plan-under-test"


#: The fields the emitter writes on every fact, on top of the fact's own.
EMITTER_FIELDS = ("epoch", "seq", "ts")

#: The contract of a ``command_timed`` fact.
COMMAND_TIMED_FIELDS = (
    "kind",
    "vp_id",
    "round",
    "round_instance",
    "command_index",
    "command",
    "duration_ms",
    "exit_code",
    "timed_out",
    "attempt",
    "budget_sec",
    "tree_sha",
)

#: The contract of a ``vp_timed`` fact.
VP_TIMED_FIELDS = (
    "kind",
    "vp_id",
    "round",
    "round_instance",
    "duration_ms",
    "status",
    "command_count",
    "tree_sha",
)


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _plan_dir(tmp_path: Path) -> Path:
    """A plan directory of its own."""
    plan_dir = tmp_path / "plan"
    plan_dir.mkdir(parents=True, exist_ok=True)
    return plan_dir


def _rows(plan_dir: Path) -> List[Dict[str, Any]]:
    """Every fact row the plan's fact file carries."""
    return list(read_facts(plan_dir))


def _kinds(plan_dir: Path) -> List[str]:
    """The kinds of the plan's facts, in the order they were written."""
    return [str(row.get("kind") or "") for row in _rows(plan_dir)]


def _only(plan_dir: Path, kind: str) -> Dict[str, Any]:
    """The one fact of ``kind`` — and only one, or the test fails."""
    matching = [row for row in _rows(plan_dir) if row.get("kind") == kind]
    assert len(matching) == 1, (
        f"exactly one {kind} fact was expected, got {len(matching)}: "
        f"{_kinds(plan_dir)}"
    )
    return matching[0]


def _command_fact(**overrides: Any) -> Dict[str, Any]:
    """A ``command_timed`` fact carrying the whole contract."""
    fact = {
        "kind": worker.FACT_COMMAND_TIMED,
        "vp_id": "VP-001",
        "round": 3,
        "round_instance": 9,
        "command_index": 0,
        "command": "pytest -q",
        "duration_ms": 2500,
        "exit_code": 0,
        "timed_out": False,
        "attempt": 1,
        "budget_sec": 1800.0,
        "tree_sha": "abc123",
    }
    fact.update(overrides)
    return fact


def _vp_fact(**overrides: Any) -> Dict[str, Any]:
    """A ``vp_timed`` fact carrying the whole contract."""
    fact = {
        "kind": worker.FACT_VP_TIMED,
        "vp_id": "VP-001",
        "round": 3,
        "round_instance": 9,
        "duration_ms": 4100,
        "status": "PASSED",
        "command_count": 1,
        "tree_sha": "abc123",
    }
    fact.update(overrides)
    return fact


# ---------------------------------------------------------------------------
# 1. The field contract, on the lines the emitter wrote
# ---------------------------------------------------------------------------


def test_command_timed_fact_contract(tmp_path: Path) -> None:
    """A ``command_timed`` line carries the whole contract, in range."""
    plan_dir = _plan_dir(tmp_path)
    emitter = FactEmitter(plan_dir, epoch=1, seq_start=0)
    emitter.emit(_command_fact())

    row = _only(plan_dir, worker.FACT_COMMAND_TIMED)
    for field in EMITTER_FIELDS + COMMAND_TIMED_FIELDS:
        assert field in row, f"{field} is missing from {row}"
    assert row["kind"] == worker.FACT_COMMAND_TIMED
    assert row["epoch"] == 1
    assert row["seq"] == 1
    assert isinstance(row["vp_id"], str) and row["vp_id"]
    assert isinstance(row["round"], int) and row["round"] >= 0
    assert isinstance(row["round_instance"], int) and row["round_instance"] >= 0
    assert isinstance(row["command_index"], int) and row["command_index"] >= 0
    assert isinstance(row["command"], str)
    assert isinstance(row["duration_ms"], int) and row["duration_ms"] >= 0
    assert row["exit_code"] is None or isinstance(row["exit_code"], int)
    assert isinstance(row["timed_out"], bool)
    assert isinstance(row["attempt"], int) and row["attempt"] >= 1
    assert isinstance(row["budget_sec"], (int, float)) and row["budget_sec"] >= 0
    assert isinstance(row["tree_sha"], str)


def test_vp_timed_fact_contract(tmp_path: Path) -> None:
    """A ``vp_timed`` line carries the whole contract, in range."""
    plan_dir = _plan_dir(tmp_path)
    emitter = FactEmitter(plan_dir, epoch=1, seq_start=0)
    emitter.emit(_vp_fact())

    row = _only(plan_dir, worker.FACT_VP_TIMED)
    for field in EMITTER_FIELDS + VP_TIMED_FIELDS:
        assert field in row, f"{field} is missing from {row}"
    assert row["kind"] == worker.FACT_VP_TIMED
    assert isinstance(row["vp_id"], str) and row["vp_id"]
    assert isinstance(row["round"], int) and row["round"] >= 0
    assert isinstance(row["round_instance"], int) and row["round_instance"] >= 0
    assert isinstance(row["duration_ms"], int) and row["duration_ms"] >= 0
    assert isinstance(row["status"], str)
    assert isinstance(row["command_count"], int) and row["command_count"] >= 0
    assert isinstance(row["tree_sha"], str)


def test_a_command_with_no_exit_code_says_so(tmp_path: Path) -> None:
    """A command that never reported an exit code has ``None`` — not ``0``.

    Zero means "the command succeeded".  A command that was killed, or
    that never started, succeeded at nothing, and a fact that says
    otherwise would put a success into the record.
    """
    plan_dir = _plan_dir(tmp_path)
    emitter = FactEmitter(plan_dir, epoch=1, seq_start=0)
    emitter.emit(_command_fact(exit_code=None, timed_out=True))

    row = _only(plan_dir, worker.FACT_COMMAND_TIMED)
    assert row["exit_code"] is None
    assert row["timed_out"] is True


def test_emitter_owns_epoch_seq(tmp_path: Path) -> None:
    """A fact that carries its own ``epoch``/``seq`` lands with the emitter's.

    Those two fields are what the parent compares to decide whether a
    fact has already been applied.  A fact that carried its own would be
    a second source of truth for exactly the two fields a replay depends
    on.
    """
    plan_dir = _plan_dir(tmp_path)
    emitter = FactEmitter(plan_dir, epoch=7, seq_start=41)
    emitter.emit(_command_fact(epoch=999, seq=999))

    row = _only(plan_dir, worker.FACT_COMMAND_TIMED)
    assert row["epoch"] == 7, row
    assert row["seq"] == 42, row


def test_duration_from_monotonic(monkeypatch) -> None:
    """The duration is the difference of two monotonic samples."""
    real_monotonic = time.monotonic
    samples = iter([100.0, 102.5])

    def _fake_monotonic() -> float:
        try:
            return next(samples)
        except StopIteration:
            # Anything that asks the clock after the two samples the
            # test scripts gets the real clock — a fake that ran out
            # would break the machinery around the test, not the test.
            return real_monotonic()

    monkeypatch.setattr(time, "monotonic", _fake_monotonic)

    started = executor_facts.monotonic_now()
    duration = executor_facts.elapsed_ms(started)

    assert duration == 2500, duration


def test_a_duration_is_never_negative(monkeypatch) -> None:
    """A clock that went backwards must not produce a negative duration."""
    monkeypatch.setattr(time, "monotonic", lambda: 100.0)
    assert executor_facts.elapsed_ms(200.0) == 0


# ---------------------------------------------------------------------------
# 2. The repository — the writer that owns the contract
# ---------------------------------------------------------------------------


def _repository(plan_dir: Path) -> FactVerifRepo:
    """The worker's own repository, over a real emitter and a real file."""
    config = WorkerConfig(
        plan_id=PLAN_ID,
        epoch=1,
        token="token-under-test",
        plan_dir=plan_dir,
        project_dir=plan_dir,
        round=3,
        round_instance=9,
    )
    emitter = FactEmitter(plan_dir, epoch=1, seq_start=0)
    return FactVerifRepo(WorkerContext(config=config, emitter=emitter))


def test_the_repository_writes_the_two_kinds(tmp_path: Path) -> None:
    """The repository's two writers put the two kinds on the channel."""
    plan_dir = _plan_dir(tmp_path)
    repo = _repository(plan_dir)

    repo.record_command_timing(
        vp_id="VP-001",
        round=3,
        round_instance=9,
        command_index=0,
        command="pytest -q",
        duration_ms=2500,
        exit_code=0,
        timed_out=False,
        attempt=1,
        budget_sec=1800.0,
        tree_sha="abc123",
    )
    repo.record_vp_timing(
        vp_id="VP-001",
        round=3,
        round_instance=9,
        duration_ms=4100,
        status="PASSED",
        command_count=1,
        tree_sha="abc123",
    )

    assert _kinds(plan_dir) == [
        worker.FACT_COMMAND_TIMED,
        worker.FACT_VP_TIMED,
    ]
    command_row = _only(plan_dir, worker.FACT_COMMAND_TIMED)
    assert command_row["duration_ms"] == 2500
    assert command_row["exit_code"] == 0
    assert command_row["timed_out"] is False
    vp_row = _only(plan_dir, worker.FACT_VP_TIMED)
    assert vp_row["duration_ms"] == 4100
    assert vp_row["status"] == "PASSED"
    assert vp_row["command_count"] == 1


def test_the_repository_records_a_missing_exit_code_as_absent(
    tmp_path: Path,
) -> None:
    """A command that produced no exit code is recorded as ``None``.

    ``None`` is not "zero": zero means the command succeeded, and a
    command that was killed — or that never started — succeeded at
    nothing.  A fact that says otherwise puts a success into the record.
    """
    plan_dir = _plan_dir(tmp_path)
    repo = _repository(plan_dir)

    repo.record_command_timing(
        vp_id="VP-001",
        round=3,
        round_instance=9,
        command_index=0,
        command="pytest -q",
        duration_ms=10,
        exit_code=None,
        timed_out=True,
        attempt=1,
        budget_sec=1800.0,
        tree_sha="abc123",
    )

    row = _only(plan_dir, worker.FACT_COMMAND_TIMED)
    assert row["exit_code"] is None, row
    assert row["timed_out"] is True, row


def test_the_repository_normalises_what_it_is_given(tmp_path: Path) -> None:
    """A duration that is not a duration is zero, and a code that is not
    a code is absent."""
    plan_dir = _plan_dir(tmp_path)
    repo = _repository(plan_dir)

    repo.record_command_timing(
        vp_id="VP-001",
        round=3,
        round_instance=9,
        command_index=0,
        command="pytest -q",
        duration_ms=-5,
        exit_code="not a code",
        timed_out=1,
        attempt=0,
        budget_sec="not a number",
        tree_sha="abc123",
    )

    row = _only(plan_dir, worker.FACT_COMMAND_TIMED)
    assert row["duration_ms"] == 0, row
    assert row["exit_code"] is None, row
    assert row["timed_out"] is True, row
    assert row["attempt"] == 1, row
    assert row["budget_sec"] == 0.0, row


# ---------------------------------------------------------------------------
# 3. The round's own dispatch — the production path
# ---------------------------------------------------------------------------


def _plan_with_one_vp() -> Dict[str, Any]:
    """A plan with one ``code_review`` point that carries a command.

    The command is the framework's own ``evidence_command`` — the
    sanctioned residue of the retired per-VP ``test_command``, and the
    one command the framework itself runs for a verification point.
    """
    return {
        "verification_points": [
            {
                "id": "VP-001",
                "title": "the evidence command runs",
                "verification_method": "code_review",
                "expected_result": "the command's exit code is observable",
                "evidence_command": "exit 7",
            },
        ],
    }


def _agent_with_repository(plan_dir: Path, project_dir: Path) -> Any:
    """An agent whose facts go through the worker's own repository."""
    repo = _repository(plan_dir)
    agent = VerificationAgent(
        plan_dir=plan_dir,
        project_dir=project_dir,
        coding_tool=None,
        verif_repo=repo,
    )
    agent.start_verification_round(3, round_instance=9)
    return agent


def _dispatch(
    plan_dir: Path, project_dir: Path, monkeypatch, repo: Any,
) -> List[Dict[str, Any]]:
    """Run the plan's one verification point through the real dispatch.

    The verification point's own conclusion is the only thing stubbed —
    the timing layer must not care about it, and a stubbed conclusion
    keeps the test away from a model.
    """
    plan = _plan_with_one_vp()
    # The plan file is the authority on what a verification point is.
    (plan_dir / "verification_plan.json").write_text(
        json.dumps(plan), encoding="utf-8",
    )

    agent = VerificationAgent(
        plan_dir=plan_dir,
        project_dir=project_dir,
        coding_tool=None,
        verif_repo=repo,
    )
    agent.start_verification_round(3, round_instance=9)

    async def _fake_verdict(vp: Dict[str, Any]) -> Dict[str, Any]:
        return {"status": "PASSED", "reasons": ["ok"], "evidence": {}}

    monkeypatch.setattr(agent, "_run_single_vp_async", _fake_verdict)

    executor = agent._build_verification_executor(plan)

    async def _drive() -> List[Dict[str, Any]]:
        return [
            await executor.sub_agent_runner(vp)
            for vp in executor.verification_plan["vps"]
        ]

    return asyncio.run(_drive())


def test_the_dispatch_writes_the_timing_facts(
    tmp_path: Path, monkeypatch,
) -> None:
    """The round's own dispatch writes both facts into the plan's file.

    This is the path the product takes: the executor's runner, the
    agent's dispatcher, the framework's command, the worker's
    repository, the emitter, and the plan's real fact file.  Nothing
    here is a mock except the verification point's own conclusion —
    which the timing layer must not care about.
    """
    plan_dir = _plan_dir(tmp_path)
    project_dir = tmp_path / "project"
    project_dir.mkdir(parents=True, exist_ok=True)

    repo = _repository(plan_dir)
    results = _dispatch(plan_dir, project_dir, monkeypatch, repo)

    assert _kinds(plan_dir) == [
        worker.FACT_COMMAND_TIMED,
        worker.FACT_VP_TIMED,
    ], _kinds(plan_dir)

    command_row = _only(plan_dir, worker.FACT_COMMAND_TIMED)
    assert command_row["vp_id"] == "VP-001", command_row
    assert command_row["command"] == "exit 7", command_row
    assert command_row["exit_code"] == 7, command_row
    assert command_row["timed_out"] is False, command_row
    assert command_row["duration_ms"] >= 0, command_row
    assert command_row["round"] == 3, command_row
    assert command_row["round_instance"] == 9, command_row

    vp_row = _only(plan_dir, worker.FACT_VP_TIMED)
    assert vp_row["vp_id"] == "VP-001", vp_row
    assert vp_row["duration_ms"] >= 0, vp_row
    assert vp_row["status"] == results[0]["status"], vp_row
    assert vp_row["command_count"] == 1, vp_row


def test_a_failing_write_leaves_the_verdict_alone(
    tmp_path: Path, monkeypatch,
) -> None:
    """A repository that cannot write the fact must not change anything.

    The timing facts are observations.  A disk that cannot take one is a
    fact about the disk, and the verification point's conclusion must
    not move because of it — so the same dispatch, run against a
    repository that refuses to write, has to conclude exactly what it
    concludes when the write succeeds.
    """

    class _BrokenRepository:
        def record_command_timing(self, **fields: Any) -> int:
            raise OSError("the disk said no")

        def record_vp_timing(self, **fields: Any) -> int:
            raise OSError("the disk said no")

    project_dir = tmp_path / "project"
    project_dir.mkdir(parents=True, exist_ok=True)

    working_plan_dir = _plan_dir(tmp_path / "working")
    working = _dispatch(
        working_plan_dir, project_dir, monkeypatch,
        _repository(working_plan_dir),
    )
    broken_plan_dir = _plan_dir(tmp_path / "broken")
    broken = _dispatch(
        broken_plan_dir, project_dir, monkeypatch, _BrokenRepository(),
    )

    assert broken[0]["status"] == working[0]["status"], (
        broken[0], working[0]
    )
    assert len(broken[0]["reasons"]) == len(working[0]["reasons"]), (
        broken[0]["reasons"], working[0]["reasons"]
    )
    assert _rows(broken_plan_dir) == [], "no fact file was written"
    assert _kinds(working_plan_dir) == [
        worker.FACT_COMMAND_TIMED,
        worker.FACT_VP_TIMED,
    ]


# ---------------------------------------------------------------------------
# 4. The parent — the two new kinds change no state
# ---------------------------------------------------------------------------


def _apply_with_spy(
    monkeypatch, rows: List[Any], plan_dir: Path,
) -> List[Dict[str, Any]]:
    """Apply the rows with ``_apply_verification_facts`` watched.

    Returns what the spy was called with (once per call).
    """
    calls: List[Dict[str, Any]] = []

    def _spy(*args: Any, **kwargs: Any) -> None:
        calls.append({"args": args, "kwargs": kwargs})

    monkeypatch.setattr(
        routes_verification, "_apply_verification_facts", _spy,
    )
    applied, last_seq, _report = routes_verification.\
        _apply_collected_verification_facts(
            PLAN_ID, plan_dir, rows, after_seq=0,
        )
    assert applied >= 0
    assert last_seq >= 0
    return calls


def test_the_parent_ignores_the_timing_facts(
    tmp_path: Path, monkeypatch,
) -> None:
    """Timing facts advance the sequence number and change no state."""
    plan_dir = _plan_dir(tmp_path)
    emitter = FactEmitter(plan_dir, epoch=1, seq_start=0)
    emitter.emit(_command_fact())
    emitter.emit(_vp_fact())
    rows = _rows(plan_dir)
    assert [row["kind"] for row in rows] == [
        worker.FACT_COMMAND_TIMED,
        worker.FACT_VP_TIMED,
    ]

    calls = _apply_with_spy(monkeypatch, rows, plan_dir)

    assert calls == [], "the timing kinds must not reach the state writer"

    applied, last_seq, _report = routes_verification.\
        _apply_collected_verification_facts(
            PLAN_ID, plan_dir, rows, after_seq=0,
        )
    assert applied == 2, applied
    assert last_seq == 2, last_seq


def test_a_verdict_fact_beside_a_timing_fact_still_applies(
    tmp_path: Path, monkeypatch,
) -> None:
    """The new kinds do not stop the ordinary path from running."""
    plan_dir = _plan_dir(tmp_path)
    emitter = FactEmitter(plan_dir, epoch=1, seq_start=0)
    emitter.emit(_command_fact())
    emitter.emit({
        "kind": worker.FACT_VERDICT_APPENDED,
        "plan_id": PLAN_ID,
        "verdict": {
            "vp_id": "VP-001", "status": "PASSED",
            "reasons": [], "evidence": {},
        },
    })
    emitter.emit(_vp_fact())
    rows = _rows(plan_dir)

    calls = _apply_with_spy(monkeypatch, rows, plan_dir)

    assert len(calls) == 1, calls
    assert calls[0]["kwargs"]["verdicts"], calls[0]["kwargs"]


def test_the_parent_tolerates_damaged_and_unknown_rows(
    tmp_path: Path, monkeypatch,
) -> None:
    """A row that is not a fact must not stop the rows after it."""
    plan_dir = _plan_dir(tmp_path)
    emitter = FactEmitter(plan_dir, epoch=1, seq_start=0)
    emitter.emit(_command_fact())
    emitter.emit(_vp_fact())
    good = _rows(plan_dir)

    rows: List[Any] = [
        "not an object at all",
        {"kind": "a_kind_nobody_declared", "seq": 3},
        {"kind": worker.FACT_COMMAND_TIMED, "seq": "not a number"},
        {"kind": worker.FACT_COMMAND_TIMED, "seq": 4},  # no fields at all
        *good,
        None,
    ]

    calls = _apply_with_spy(monkeypatch, rows, plan_dir)

    assert calls == [], "nothing here is a verdict"


def test_a_damaged_line_does_not_stop_the_pump(
    tmp_path: Path, monkeypatch,
) -> None:
    """A truncated line is skipped; the facts after it are still applied."""
    plan_dir = _plan_dir(tmp_path)
    facts = plan_dir / "executor_facts.jsonl"
    facts.write_text(
        '{"epoch": 1, "seq": 1, "kind": "command_timed", "vp_id": "VP-0\n'
        '{"epoch": 1, "seq": 2, "kind": "verification_verdict_appended", '
        '"plan_id": "' + PLAN_ID + '", "verdict": {"vp_id": "VP-001", '
        '"status": "PASSED", "reasons": [], "evidence": {}}}\n',
        encoding="utf-8",
    )

    rows, _offset = routes_verification._read_fact_rows_for_pump(
        plan_dir, after_seq=0,
    )
    assert [row.get("seq") for row in rows] == [2], rows

    calls = _apply_with_spy(monkeypatch, rows, plan_dir)
    assert len(calls) == 1, calls


# ---------------------------------------------------------------------------
# 5. The frozen metric names did not move
# ---------------------------------------------------------------------------


def test_the_timing_facts_did_not_become_metrics() -> None:
    """A timing observation is not a cross-round metric.

    The metric names are frozen by a static gate; a new metric would
    break that gate and change what the framework compares rounds by.
    The timing facts are the raw material for such a metric later — they
    are not one.
    """
    from effect_report import METRIC_NAMES

    assert len(METRIC_NAMES) == 7, list(METRIC_NAMES)
    assert not any("timed" in str(name) for name in METRIC_NAMES), list(
        METRIC_NAMES
    )
