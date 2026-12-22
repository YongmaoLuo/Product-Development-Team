"""The repair re-entry's round chain, against a REAL SQLite row.

Why this file is an integration test and not a unit test
-------------------------------------------------------
The defect this file pins is a defect of ORDER, and order is invisible
to a stub.  ``_on_repair_complete`` used to call
``begin_verification()`` — with NO argument — BEFORE it read the
current row, and that call wrote ``round = 0`` into the authoritative
``plan_verification`` row (``round_n=None`` reads as "nobody named a
round", and the method's own default is 0).  The read that followed
therefore saw 0, ``_plan_next_round`` answered 1, and EVERY re-entry
started at round 1 again — however many rounds the plan had already
spent, and with a budget guard that could never trip.

A stubbed repository cannot see this.  A stub answers every read with a
constant, so "0 was written" and "0 was read" collapse into the same
fact and the chain looks perfectly monotonic.  The chain only shows up
when the write and the read hit the SAME store — a real SQLite file.

So this file runs the production callback against a real database:

  * ``PDT_STATE_DB_PATH`` points at a per-test file under ``tmp_path``;
  * the schema is built by ``state_machine.db.schema.migrate`` — the
    production migration, not a hand-written ``CREATE TABLE``;
  * the row is seeded through the production repository
    (``VerificationRepository.insert``);
  * the callback is the production ``_make_repair_on_complete``.

Only the collaborators that are NOT about the round counter are
stand-ins: the coding tool, the orchestrator, the dispatch and the
terminal writer (the last one records what the chain decided instead of
writing a verdict into a plan that does not exist).

The operator's ``state.db`` is never touched.  ``PDT_STATE_DB_PATH``
redirects every writer, and ``state_machine.db.connection.open`` refuses
to open the live database at all under pytest.

What the three cases pin
------------------------
1. ``test_repair_reentry_real_sqlite_round_sequence`` — the row's round
   goes 2 → 3 and NEVER visits 0.  The chain is observed at the DATABASE
   level: the round is sampled out of the authoritative row after every
   write into it, so a write that landed on 0 cannot hide.
2. ``test_repair_reentry_budget_exhausted_stops`` — a plan whose budget
   is spent stops the chain and writes NO new round; the row keeps the
   round it had.
3. ``test_repair_reentry_prompt_keeps_failed_deferred_ids`` — the points
   round 1 FAILED or DEFERRED are still named in the judgment prompt the
   next round builds.  The envelope is read back out of the SAME row the
   re-entry wrote, so a round that forgot its failures cannot hide.
"""

from __future__ import annotations

import os
import sys
from pathlib import Path
from typing import Any, Dict, List, Optional
from unittest.mock import MagicMock

import pytest

_BACKEND_DIR = Path(__file__).resolve().parents[2]
if str(_BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(_BACKEND_DIR))

# ``server`` first: ``verification_loop`` imports it and ``server`` imports
# back, so importing the inner one first trips the cycle.
import server  # noqa: E402
import verification_loop as vl  # noqa: E402
import round_process_ledger  # noqa: E402
from state_machine.repositories.verification_repository import (  # noqa: E402
    VerificationRepository,
)
from verification_agent import VerificationAgent  # noqa: E402


pytestmark = [pytest.mark.integration]


# ---------------------------------------------------------------------------
# The recorder
# ---------------------------------------------------------------------------


class _RoundChain:
    """What the callback did to the authoritative row, in order."""

    def __init__(self, plan_id: str, plan_dir: Path, project_dir: Path) -> None:
        self.plan_id = plan_id
        self.plan_dir = plan_dir
        self.project_dir = project_dir
        #: the round the authoritative row carried, sampled after EVERY
        #: write into it.  Consecutive duplicates collapse, so this is the
        #: CHAIN of rounds the row went through — a write that landed on
        #: 0 shows up here as a 0, however briefly it lived there.
        self.rounds: List[int] = []
        #: every terminal verdict the chain wrote
        self.terminals: List[Dict[str, Any]] = []
        #: every round the chain dispatched, with the number it ran under
        self.dispatched: List[Dict[str, Any]] = []

    # -- the authoritative row ------------------------------------------------

    def read_row(self) -> Optional[Dict[str, Any]]:
        """The row as it stands in the real database, right now."""
        conn = server._open_verification_state()[0]
        try:
            row = VerificationRepository(conn).current(self.plan_id)
        finally:
            conn.close()
        return row

    def sample(self) -> None:
        """Record the round the row carries right now."""
        row = self.read_row()
        if row is None:
            return
        round_n = row.get("round")
        if round_n is None:
            return
        if not self.rounds or self.rounds[-1] != round_n:
            self.rounds.append(round_n)

    @property
    def last_terminal(self) -> Dict[str, Any]:
        return self.terminals[-1]


# ---------------------------------------------------------------------------
# The world
# ---------------------------------------------------------------------------


@pytest.fixture
def chain(monkeypatch: Any, tmp_path: Path, isolated_data_root, make_plan):
    """A plan with a real verification row, and the callback that drives it."""
    plan_id = make_plan(phase="executing", plan_id="p-round-integration")
    plan_dir = isolated_data_root.plan_dir(plan_id)
    project_dir = tmp_path / "project"
    project_dir.mkdir()
    c = _RoundChain(plan_id, plan_dir, project_dir)

    round_process_ledger.reset_for_tests()

    # --- the row -------------------------------------------------------------
    def _seed_row(
        round_n: int,
        max_rounds: int,
        execution_results: Any = None,
        verdicts: Optional[List[Dict[str, Any]]] = None,
    ) -> None:
        conn = isolated_data_root.connect()
        try:
            VerificationRepository(conn).insert(
                plan_id,
                verification_status="running",
                round=round_n,
                max_rounds=max_rounds,
                verification_stop_reason=None,
                results=None,
                verdicts=verdicts or [],
                execution_results=execution_results if execution_results is not None else [],
                started_at="2026-12-20T00:00:00Z",
            )
        finally:
            conn.close()

    c.seed_row = _seed_row

    # --- the boundary this file is written against ---------------------------
    # The state database is a per-test file, its schema was built by the
    # PRODUCTION migration, and every production writer resolves to that
    # file — so the operator's ``state.db`` cannot be written by accident.
    # These are assertions, not comments: a harness that stops honouring
    # the override fails here instead of quietly writing somewhere else.
    assert os.environ.get("PDT_STATE_DB_PATH") == str(
        isolated_data_root.state_db
    ), "the per-test state database override is not in force"
    assert isolated_data_root.state_db.is_relative_to(tmp_path), (
        f"the state database {isolated_data_root.state_db} is not this "
        "test's own file"
    )
    assert server._state_db_path() == isolated_data_root.state_db, (
        "the production writers do not resolve to the per-test database"
    )
    _schema_conn = isolated_data_root.connect()
    try:
        _tables = {
            row[0] for row in _schema_conn.execute(
                "SELECT name FROM sqlite_master WHERE type = 'table'"
            )
        }
    finally:
        _schema_conn.close()
    assert "plan_verification" in _tables, (
        "the production migration did not build the schema this file needs"
    )

    # --- the writes, watched at the DATABASE level ---------------------------
    # Every writer of the authoritative row goes through one of these two
    # doors, so sampling the row after each of them sees every round the
    # row ever carried — including one that lived for a single statement.
    _real_init_round = VerificationRepository.init_round

    def _recording_init_round(
        self: Any, pid: str, round_n: int, max_rounds: int,
    ) -> None:
        _real_init_round(self, pid, round_n=round_n, max_rounds=max_rounds)
        c.sample()

    monkeypatch.setattr(
        VerificationRepository, "init_round", _recording_init_round,
    )

    _real_set_state = VerificationRepository.set_state

    def _recording_set_state(self: Any, pid: str, **kwargs: Any) -> None:
        _real_set_state(self, pid, **kwargs)
        c.sample()

    monkeypatch.setattr(
        VerificationRepository, "set_state", _recording_set_state,
    )

    # --- the plan ------------------------------------------------------------
    monkeypatch.setattr(server, "_plan_dir", lambda _pid: plan_dir)
    monkeypatch.setattr(
        server, "create_coding_tool", lambda *_a, **_kw: MagicMock(),
    )

    # --- the orchestrator ----------------------------------------------------
    class _Orchestrator:
        def __init__(self, *_a: Any, **_kw: Any) -> None:
            pass

        def check_cycle_conditions(
            self, _report: Any, round_number: Optional[int] = None,
        ) -> Dict[str, Any]:
            return {"status": "failed", "repair_tasks": []}

        def confirm_repair_and_rerun(self) -> None:
            return None

    monkeypatch.setattr(server, "VerificationOrchestrator", _Orchestrator)

    # --- the terminal write, the reap, the hand-off --------------------------
    def _record_terminal(
        _pid: str, status: str, stop_reason: Optional[str], **kwargs: Any,
    ) -> None:
        c.terminals.append({
            "status": status,
            "stop_reason": stop_reason,
            **kwargs,
        })

    monkeypatch.setattr(
        server, "_record_verification_terminal", _record_terminal,
    )

    monkeypatch.setattr(
        server, "_reap_managed_services", lambda *_a, **_kw: None,
    )
    monkeypatch.setattr(
        server, "_run_repair_execution_async", lambda *_a, **_kw: None,
    )

    # --- the repair path -----------------------------------------------------
    monkeypatch.setattr(vl, "_repair_path_stop_reason", lambda _pid: "")
    monkeypatch.setattr(
        vl, "_get_pending_repair_tasks", lambda *_a, **_kw: [],
    )

    # --- the dispatch --------------------------------------------------------
    def _dispatch(
        _pid: str, _plan_dir: Path, _orch: Any, round_number: int,
        **_kwargs: Any,
    ):
        c.dispatched.append({"round_number": round_number})
        return {}, None

    monkeypatch.setattr(vl, "_dispatch_verification_round", _dispatch)

    import verification_cancel as _vc_mod

    monkeypatch.setattr(_vc_mod, "is_cancelled", lambda _pid: False)

    def _callback():
        """The repair-complete callback, as the auto-loop builds it."""
        return vl._make_repair_on_complete(
            plan_id, project_dir, round_token="verification_loop-PREV",
        )

    c.callback = _callback

    yield c

    # The callback may leave the plan in the process-wide registries; a
    # leftover entry keeps a later module's "every registry is empty"
    # early exit from firing, so give the registries back as they were.
    try:
        vl._release_verification_state_conn(plan_id)
    except Exception:  # noqa: BLE001 — teardown must not mask a failure
        pass
    server._verification_legacy_state.pop(plan_id, None)
    server._verification_state.pop(plan_id, None)
    round_process_ledger.reset_for_tests()


# ---------------------------------------------------------------------------
# The named cases
# ---------------------------------------------------------------------------


def test_repair_reentry_real_sqlite_round_sequence(chain: _RoundChain) -> None:
    """The re-entry continues the round counter: 2 → 3, never through 0."""
    chain.seed_row(round_n=2, max_rounds=5)
    chain.sample()

    chain.callback()(0)

    row = chain.read_row()
    assert row is not None
    assert row["round"] == 3, (
        "the authoritative row does not carry the next round; it carries "
        f"{row['round']}"
    )
    assert 0 not in chain.rounds, (
        "the row carried round 0 at some point — the re-entry wrote a round "
        "before it read the current one, so the read saw the write; the "
        f"chain was {chain.rounds}"
    )
    assert chain.rounds == [2, 3], (
        "the round chain is not the monotonic 2 → 3 the re-entry owes; it "
        f"was {chain.rounds}"
    )
    assert chain.dispatched, "the re-entered round never dispatched"
    assert chain.dispatched[-1]["round_number"] == 3, (
        "the re-entered round ran under the wrong round number: "
        f"{chain.dispatched[-1]['round_number']}"
    )


def test_repair_reentry_budget_exhausted_stops(chain: _RoundChain) -> None:
    """A spent budget stops the chain without minting a round."""
    chain.seed_row(round_n=5, max_rounds=5)
    chain.sample()

    chain.callback()(0)

    assert chain.terminals, "the chain stopped without saying why"
    assert chain.last_terminal["status"] == "loop_stopped", (
        "a plan whose budget is spent must stop the chain, not re-enter; it "
        f"wrote {chain.last_terminal}"
    )
    assert chain.last_terminal["stop_reason"] == "max_rounds_reached"

    row = chain.read_row()
    assert row is not None
    assert row["round"] == 5, (
        "a spent budget is not a reason to renumber the plan; the row "
        f"carries {row['round']}"
    )
    assert chain.rounds == [5], (
        "a spent budget must not write a new round at all; the chain of "
        f"rounds was {chain.rounds}"
    )
    assert not chain.dispatched, "a spent budget must not dispatch a round"


def test_repair_reentry_prompt_keeps_failed_deferred_ids(
    chain: _RoundChain,
) -> None:
    """The points round 1 failed or deferred are still in the next prompt."""
    envelope = {
        "verification_points": [
            {
                "id": "VP-001",
                "title": "登录可用",
                "related_prd_criteria": "登录成功",
                "verification_method": "automated_test",
                "priority": "high",
                "expected_result": "PASSED",
            },
            {
                "id": "VP-002",
                "title": "限流生效",
                "related_prd_criteria": "限流返回 429",
                "verification_method": "code_review",
                "priority": "medium",
                "expected_result": "PASSED",
            },
            {
                "id": "VP-003",
                "title": "健康检查",
                "related_prd_criteria": "返回 200",
                "verification_method": "api_test",
                "priority": "low",
                "expected_result": "PASSED",
            },
        ],
        "execution_results": [
            {
                "id": "VP-001",
                "status": "FAILED",
                "actual_result": "登录返回 500",
                "evidence": "curl /login -> 500",
            },
            {
                "id": "VP-002",
                "status": "DEFERRED",
                "actual_result": "本轮延后，等限流落地",
                "evidence": "gate deferred behind VP-001",
            },
            {
                "id": "VP-003",
                "status": "PASSED",
                "actual_result": "200",
                "evidence": "curl /health -> 200",
            },
        ],
    }
    chain.seed_row(round_n=1, max_rounds=5, execution_results=envelope)
    chain.sample()

    chain.callback()(0)

    row = chain.read_row()
    assert row is not None
    assert row["round"] == 2, (
        f"the re-entry did not continue the chain; the row carries "
        f"{row['round']}"
    )

    # The judgment layer reads its input out of the SAME authoritative row
    # the re-entry just wrote — not out of a stub, not out of a copy.
    conn = server._open_verification_state()[0]
    try:
        repo = VerificationRepository(conn)
        agent = VerificationAgent(
            plan_dir=chain.plan_dir,
            project_dir=chain.project_dir,
            coding_tool=MagicMock(),
            verif_repo=repo,
        )
        loaded = agent._load_execution_results()
        prompt = agent._build_judgment_prompt(loaded or {})
    finally:
        conn.close()

    assert loaded is not None, (
        "the next round found no execution envelope in the authoritative "
        "row — the re-entry's round write took the previous round's "
        "judgment input with it"
    )
    assert "VP-001" in prompt, (
        "the point round 1 FAILED is not named in the next round's "
        "judgment prompt; the judgment layer cannot see what it has to "
        "fix"
    )
    assert "VP-002" in prompt, (
        "the point round 1 DEFERRED is not named in the next round's "
        "judgment prompt — a deferred point has to be re-run, and the "
        "judgment layer has to know it is still open"
    )
    assert "FAILED" in prompt, "the FAILED verdict did not reach the prompt"
    assert "DEFERRED" in prompt, "the DEFERRED verdict did not reach the prompt"
