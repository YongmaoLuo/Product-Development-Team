"""The automatic verification entry must resume the round it was given.

Defect 3 (2026-12-23, the content-hub incident)
------------------------------------------------
``lifecycle/start`` → ``_start_execution`` → the execution finished in
seconds → the **automatic** verification loop started.  It started at
**round 1**, always: ``_run_auto_verification_loop_inner``'s ``start_round``
defaulted to 1, and only the manual ``POST /api/verification/{id}/start``
endpoint ever asked ``routes.verification._resolve_start_round`` which
round to run.

So a plan whose verification round 3 had been interrupted by the server's
own shutdown came back as "round 1":

* ``init_round(round_n=1)`` overwrote ``plan_verification.round`` (3 → 1);
* the reuse judgement then looked for "round 0" and found nothing to
  reuse;
* all 42 verification points were dispatched again against a tree that had
  already been verified three times.

The two entries answer the SAME question — "which round does this start
run?" — so they must answer it with the SAME judgment.  This file pins
that: the automatic entry resolves its round through
``routes.verification._resolve_start_round`` (the manual entry's
judgment), a new plan still starts at round 1, a checkpoint still resumes
the round it names, and a resumed round receives the conclusions it had
already reached.

Test command::

    cd backend && python3 -m pytest tests/unit/test_verification_auto_entry_round_resume.py -v
"""

from __future__ import annotations

import json
import sys
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Dict, List

import pytest

# ``backend/`` 进 sys.path，``import verification_loop`` 才成立 ——
# 与仓库里其它测试文件同一套做法，从哪个目录起 pytest 都一样。
_BACKEND_DIR = Path(__file__).resolve().parents[2]
_REPO_ROOT = _BACKEND_DIR.parent
for _entry in (_BACKEND_DIR, _REPO_ROOT):
    if str(_entry) not in sys.path:
        sys.path.insert(0, str(_entry))

import server as server_mod  # noqa: E402,F401  (imported for its side effect)
import verification_loop  # noqa: E402
import verification_worker  # noqa: E402
import executor_facts  # noqa: E402
from routes import verification as routes_verification  # noqa: E402
from state_machine.db.connection import open as open_db  # noqa: E402
from state_machine.db.schema import migrate  # noqa: E402
from state_machine.repositories.verification_repository import (  # noqa: E402
    VerificationRepository,
)
from verification_round_scope import (  # noqa: E402
    allocate_round_instance,
)

pytestmark = pytest.mark.unit

#: The plan this file judges.  Not a date-shaped id: the privacy scan
#: rejects those in new files.
PLAN_ID = "auto-entry-round-resume"

#: The round the plan had reached when the server's shutdown interrupted it.
INTERRUPTED_ROUND = 3


# ---------------------------------------------------------------------------
# Fixtures / helpers
# ---------------------------------------------------------------------------


@pytest.fixture
def hermetic(tmp_path, monkeypatch):
    """A hermetic plan directory + state database + project tree.

    The state database is the plan's own truth (``plan_verification``), so
    the round this file judges has to live in a database of its own — a
    developer's ``state.db`` must never be read or written by a test.
    """
    plan_dir = tmp_path / "plans" / PLAN_ID
    plan_dir.mkdir(parents=True, exist_ok=True)
    project_dir = tmp_path / "project"
    project_dir.mkdir(parents=True, exist_ok=True)

    db_path = tmp_path / "state.db"
    conn = open_db(db_path)
    try:
        migrate(conn)
    finally:
        conn.close()

    monkeypatch.setattr(server_mod, "_state_db_path", lambda: db_path)
    monkeypatch.setattr(server_mod, "_plan_dir", lambda pid: plan_dir)
    # The orchestrator is built for real; the coding tool is not needed.
    monkeypatch.setattr(server_mod, "create_coding_tool", lambda *a, **k: None)

    # The in-memory round tables are process-global: a round this file
    # started would otherwise make the NEXT test in this file look like a
    # duplicate auto-start ("a verification round is already running").
    # They are snapshotted and restored around every run.
    legacy_before = dict(server_mod._verification_legacy_state)
    handles_before = dict(server_mod._verification_state)
    yield SimpleNamespace(
        plan_dir=plan_dir,
        project_dir=project_dir,
        db_path=db_path,
    )
    with server_mod._verification_lock:
        server_mod._verification_legacy_state.clear()
        server_mod._verification_legacy_state.update(legacy_before)
        server_mod._verification_state.clear()
        server_mod._verification_state.update(handles_before)


def _seed_row(
    db_path: Path,
    *,
    round_no: int,
    status: str,
    max_rounds: int = 5,
) -> None:
    """The plan's own verification row — the fact the start judgment reads."""
    conn = open_db(db_path)
    try:
        migrate(conn)
        repo = VerificationRepository(conn)
        repo.insert(PLAN_ID, status, round=round_no, max_rounds=max_rounds)
        conn.commit()
    finally:
        conn.close()


def _row_round(db_path: Path) -> Any:
    """The round the plan's own row says."""
    conn = open_db(db_path)
    try:
        row = VerificationRepository(conn).current(PLAN_ID)
    finally:
        conn.close()
    return None if row is None else row.get("round")


def _capture_the_dispatch(monkeypatch, seen: Dict[str, Any]) -> None:
    """Stop the loop right after it has chosen the round.

    The loop dispatches the round through ``_dispatch_verification_round``;
    replacing it with a recorder turns "which round did the automatic entry
    choose?" into a question with an answer, and stops the loop before it
    spends a token.
    """

    def _fake(plan_id, plan_dir, orch, round_number, **kwargs):
        seen["round"] = round_number
        seen["resume"] = kwargs.get("resume")
        # A cancellation is the loop's own "stop here" signal: no terminal
        # record, no repair tasks — the test is about the round that was
        # chosen, not about what the loop does afterwards.
        raise verification_loop.VerificationCancelled(plan_id, "test stop")

    monkeypatch.setattr(
        verification_loop, "_dispatch_verification_round", _fake,
    )


def _run_the_auto_entry(hermetic) -> None:
    """Drive the production entry — no round number is passed in."""
    verification_loop._run_auto_verification_loop_inner(
        PLAN_ID, hermetic.plan_dir, hermetic.project_dir, max_rounds=5,
    )


# ---------------------------------------------------------------------------
# 1. The automatic entry resumes the interrupted round
# ---------------------------------------------------------------------------


def test_the_auto_entry_resumes_the_interrupted_round(hermetic, monkeypatch):
    """A round the shutdown interrupted is resumed **in place**.

    The row says round 3 and the round never finished (the status is one
    of the three unfinished ones), so the automatic entry must run **round
    3** — the same judgment the manual ``/start`` endpoint makes.
    """
    _seed_row(
        hermetic.db_path, round_no=INTERRUPTED_ROUND, status="loop_stopped",
    )
    seen: Dict[str, Any] = {}
    _capture_the_dispatch(monkeypatch, seen)

    _run_the_auto_entry(hermetic)

    assert seen["round"] == INTERRUPTED_ROUND, (
        "the automatic entry must resume the round that was interrupted, "
        f"not start a new one — it ran round {seen.get('round')!r}"
    )
    assert seen["resume"] is True, (
        "a resumed round is a resume: it keeps the conclusions it already "
        f"reached (resume={seen.get('resume')!r})"
    )


def test_the_auto_entry_does_not_rewrite_the_round_as_one(hermetic, monkeypatch):
    """The row's round must survive the automatic entry.

    This is the defect's visible damage: ``init_round(round_n=1)`` overwrote
    ``plan_verification.round`` (3 → 1), so the row stopped naming the round
    that was in flight — and every later reader (the reuse judgement, the
    status endpoint, the report) read a plan that had never been verified.
    """
    _seed_row(
        hermetic.db_path, round_no=INTERRUPTED_ROUND, status="loop_stopped",
    )
    _capture_the_dispatch(monkeypatch, {})

    _run_the_auto_entry(hermetic)

    assert _row_round(hermetic.db_path) == INTERRUPTED_ROUND, (
        "the automatic entry overwrote the plan's round — the interrupted "
        f"round is now round {_row_round(hermetic.db_path)!r}"
    )


def test_a_running_row_is_resumed_in_place(hermetic, monkeypatch):
    """``running`` is one of the three unfinished states — it resumes too."""
    _seed_row(hermetic.db_path, round_no=INTERRUPTED_ROUND, status="running")
    seen: Dict[str, Any] = {}
    _capture_the_dispatch(monkeypatch, seen)

    _run_the_auto_entry(hermetic)

    assert seen["round"] == INTERRUPTED_ROUND


def test_a_parked_row_is_resumed_in_place(hermetic, monkeypatch):
    """``waiting_for_quota`` is an unfinished state — it resumes too."""
    _seed_row(
        hermetic.db_path, round_no=INTERRUPTED_ROUND, status="waiting_for_quota",
    )
    seen: Dict[str, Any] = {}
    _capture_the_dispatch(monkeypatch, seen)

    _run_the_auto_entry(hermetic)

    assert seen["round"] == INTERRUPTED_ROUND


# ---------------------------------------------------------------------------
# 2. A new plan still starts at round 1
# ---------------------------------------------------------------------------


def test_a_new_plan_still_starts_at_round_one(hermetic, monkeypatch):
    """A plan with no verification row starts at round 1 — unchanged.

    The fix must not move the common case: a plan that has never been
    verified runs its first round, and that round is a **fresh** one (no
    conclusions to inherit).
    """
    seen: Dict[str, Any] = {}
    _capture_the_dispatch(monkeypatch, seen)

    _run_the_auto_entry(hermetic)

    assert seen["round"] == 1, (
        f"a new plan must start at round 1, not {seen.get('round')!r}"
    )
    assert seen["resume"] is False, (
        "the first round of a new plan is not a resume"
    )


def test_a_finished_round_is_followed_by_the_next_one(hermetic, monkeypatch):
    """A round that really finished → the next round runs.

    That is the same judgment the manual endpoint makes (``current + 1``),
    and it is what the automatic entry used to get wrong in the other
    direction as well: it re-ran round 1 over a plan that had already been
    verified.
    """
    _seed_row(hermetic.db_path, round_no=2, status="passed")
    seen: Dict[str, Any] = {}
    _capture_the_dispatch(monkeypatch, seen)

    _run_the_auto_entry(hermetic)

    assert seen["round"] == 3, (
        "a finished round is followed by the next one — the automatic "
        f"entry ran round {seen.get('round')!r}"
    )


# ---------------------------------------------------------------------------
# 3. A checkpoint still resumes the round it names
# ---------------------------------------------------------------------------


def test_the_auto_entry_resumes_the_round_a_checkpoint_names(
    hermetic, monkeypatch,
):
    """A genuine checkpoint resumes **its** round.

    The checkpoint is the trace that outlives the process: the operator
    pressed stop, the round was written down with the verdicts it had
    reached, and the next start picks that round back up.
    """
    from pause_state import write_pause_checkpoint

    _seed_row(hermetic.db_path, round_no=INTERRUPTED_ROUND, status="passed")
    write_pause_checkpoint(
        hermetic.plan_dir,
        kind="verification",
        reason="user_requested",
        verification_round=INTERRUPTED_ROUND,
    )
    seen: Dict[str, Any] = {}
    _capture_the_dispatch(monkeypatch, seen)

    _run_the_auto_entry(hermetic)

    assert seen["round"] == INTERRUPTED_ROUND, (
        "the checkpoint names round 3 and the start must pick that round "
        f"up — it ran round {seen.get('round')!r}"
    )
    assert seen["resume"] is True


# ---------------------------------------------------------------------------
# 4. The resumed round receives the conclusions it already reached
# ---------------------------------------------------------------------------


def _seed_verdicts(db_path: Path, entries: List[Dict[str, Any]]) -> None:
    """Persist verdicts under the plan's own row."""
    conn = open_db(db_path)
    try:
        migrate(conn)
        repo = VerificationRepository(conn)
        repo.insert(
            PLAN_ID, "running", round=INTERRUPTED_ROUND, max_rounds=5,
        )
        for entry in entries:
            repo.append_verdict(PLAN_ID, entry)
        conn.commit()
    finally:
        conn.close()


def test_the_resumed_round_receives_its_own_conclusions(hermetic):
    """A resumed round must get the conclusions it already reached.

    The handover is what carries them: the parent writes the row's
    verdicts into a sidecar, and the worker reads it back.  A round that is
    resumed gets **its own** round's conclusions (``include_current_round``)
    — without them it re-runs every verification point it had already
    answered, which is exactly the waste this defect is about.
    """
    _seed_verdicts(
        hermetic.db_path,
        [
            {
                "vp_id": "VP-001",
                "status": "PASSED",
                "reasons": ["ok"],
                "evidence": {},
                "round": INTERRUPTED_ROUND,
                "covers_paths": ["backend/verification/"],
            },
        ],
    )

    # 2026-12-25: the handover speaks in **round instances**, not round
    # numbers — the round number is not an identity (the counter can be
    # reset back to 1, so the same number then names two different
    # rounds).  The interrupted round had run, so it has the instance
    # its own scope record carries; the parent hands that instance down
    # and the verdict is placed by it.
    instance = allocate_round_instance(
        hermetic.plan_dir, INTERRUPTED_ROUND, resume=True,
    )
    assert instance > 0, "the interrupted round must have an instance"

    sidecar = routes_verification._write_worker_resume_verdicts(
        str(hermetic.db_path), PLAN_ID, INTERRUPTED_ROUND,
        include_current_round=True,
        round_instance=instance,
        plan_dir=hermetic.plan_dir,
    )
    assert sidecar, "the parent must hand the round's verdicts over"

    entries = json.loads(Path(sidecar).read_text(encoding="utf-8"))
    assert [e["vp_id"] for e in entries] == ["VP-001"], (
        f"the resumed round's own conclusion must be handed over: {entries!r}"
    )
    assert entries[0]["round"] == INTERRUPTED_ROUND, (
        "the conclusion keeps the round it was reached in: "
        f"{entries[0]!r}"
    )

    # And the worker side reads it back: the executor hydrates the round's
    # own conclusions, so the verification points that already have one are
    # not dispatched again.
    env = {
        verification_worker.ENV_PLAN_ID: PLAN_ID,
        verification_worker.ENV_EPOCH: "1",
        verification_worker.ENV_TOKEN: "token-auto-entry-resume",
        verification_worker.ENV_PLAN_DIR: str(hermetic.plan_dir),
        verification_worker.ENV_ROUND: str(INTERRUPTED_ROUND),
        verification_worker.ENV_ROUND_INSTANCE: str(instance),
        verification_worker.ENV_RESUME: "1",
        verification_worker.ENV_RESUME_VERDICTS: str(sidecar),
    }
    config = verification_worker.WorkerConfig.from_env(env)
    emitter = executor_facts.FactEmitter(
        hermetic.plan_dir, config.epoch, config.seq_start,
    )
    context = verification_worker.WorkerContext(config=config, emitter=emitter)
    repo = verification_worker.FactVerifRepo(context)

    from verification_executor import (
        VerificationExecutor,
        vps_requiring_dispatch,
    )

    async def _runner(vp: Dict[str, Any]) -> Dict[str, Any]:
        return {"status": "PASSED", "reasons": ["ok"], "evidence": {}}

    plan = {
        "plan_id": PLAN_ID,
        "vps": [
            {
                "id": "VP-001",
                "title": "验证点 VP-001",
                "related_prd_criteria": ["AC-001"],
                "verification_method": "api_test",
                "verification_phase": 1,
                "priority": "medium",
                "expected_result": "通过",
                "covers_paths": ["backend/verification/"],
            },
        ],
        "criteria": [{"id": "AC-001", "text": "系统可用"}],
    }
    ex = VerificationExecutor(
        verification_plan=plan,
        plan_id=PLAN_ID,
        plan_dir=hermetic.plan_dir,
        sub_agent_runner=_runner,
        verif_repo=repo,
        round_no=INTERRUPTED_ROUND,
        round_instance=instance,
    )

    current = ex._current_round_verdicts()
    assert "VP-001" in current, (
        "the resumed round must see the conclusion it already reached: "
        f"{current!r}"
    )
    assert vps_requiring_dispatch(["VP-001"], current) == set(), (
        "a verification point that already has a conclusion in this round "
        "must not be dispatched again"
    )
