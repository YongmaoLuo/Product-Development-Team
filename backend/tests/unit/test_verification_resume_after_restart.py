"""A verification round the server's own shutdown interrupted must resume.

The 2026-12-24 incident (the "boot 299" restart)
-------------------------------------------------
The server went down with five verification rounds in flight.  The
shutdown wrote a checkpoint for every one of them (that part worked), and
the next boot read them back — but the rounds did not run:

1. **The recovered ghost blocked the resume.**  The startup scan rebuilt
   the round's in-memory record from disk: ``verification_status ==
   "running"``, ``recovered``, no thread.  The automatic entry's
   duplicate-start guard read that ``running`` and returned — so the
   round nobody was running never started, and the plan sat there.  The
   manual ``/start`` route had demoted such a ghost to ``pending`` since
   2026-10-20; the automatic route had not.

2. **An empty executor's exit completed the plan.**  The executor that
   the scheduler started had nothing to do; it exited, the automatic
   entry skipped (see 1), and the "the loop returned, the phase is
   ``executing``, so the plan is done" fallback stamped ``completed`` on
   a plan whose round was still waiting to be resumed.

3. **The resumed round re-answered what it had already answered.**  The
   manual start resolved the round (``_resolve_start_round``) and knew
   the round was an interrupted one being resumed — but it handed only
   the round NUMBER to the automatic entry.  The entry's own answer to
   "is this round a resume?" came out ``False``, so the round was
   dispatched as a fresh one: the verification points the interrupted
   round had already answered were dispatched all over again.

This file pins the three fixes:

* the recovered ghost is demoted and the round runs;
* a duplicate start that dispatches nothing is a **refusal**, so the
  plan is not completed underneath the round that owns it;
* the round that re-enters itself keeps its own conclusions — and the
  judgement says so (``already_concluded_this_round``) instead of
  blaming some earlier round for not having them.

Every test here drives the **production entry points** (the automatic
entry, the settle, the reuse preflight) — never an internal method that
nothing else calls.

Test command::

    cd backend && python3 -m pytest tests/unit/test_verification_resume_after_restart.py -v
"""

from __future__ import annotations

import subprocess

import json
import sys
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Dict, List, Optional, Tuple

import pytest

# ``backend/`` 进 sys.path，``import verification_loop`` 才成立 ——
# 与仓库里其它测试文件同一套做法，从哪个目录起 pytest 都一样。
_BACKEND_DIR = Path(__file__).resolve().parents[2]
_REPO_ROOT = _BACKEND_DIR.parent
for _entry in (_BACKEND_DIR, _REPO_ROOT):
    if str(_entry) not in sys.path:
        sys.path.insert(0, str(_entry))

import server as server_mod  # noqa: E402,F401  (imported for its side effect)
import executor_facts  # noqa: E402
import verification_loop  # noqa: E402
import verification_worker  # noqa: E402
from routes import verification as routes_verification  # noqa: E402
from state_machine.db.connection import open as open_db  # noqa: E402
from state_machine.db.schema import migrate  # noqa: E402
from state_machine.repositories.verification_repository import (  # noqa: E402
    VerificationRepository,
)
from verification_executor import (  # noqa: E402
    DEFINITION_FINGERPRINT_FIELD,
    VERDICT_HEAD_SHA_FIELD,
    REUSE_REASON_ALREADY_CONCLUDED,
    REUSE_REASON_REUSED_FROM_ROUND,
    VerificationExecutor,
    definition_fingerprint_for_vp,
)
from verification_round_scope import (  # noqa: E402
    allocate_round_instance,
    record_round_scope,
)

pytestmark = pytest.mark.unit

#: The plan this file judges.  Not a date-shaped id: the privacy scan
#: rejects those in new files.
PLAN_ID = "verify-resume-after-restart"

#: The round the plan had reached when the server's shutdown interrupted it.
INTERRUPTED_ROUND = 3

#: The round the reuse judgement runs in (the one being re-entered).
CURRENT_ROUND = 2

#: The round before it — the cross-round history the judgement reads.
PREV_ROUND = 1

#: The scope a conclusion was responsible for.
#: The scope that conclusion is responsible for (a **concrete file** —
#: production ``covers_paths`` only accepts files: a directory-shaped
#: entry is legacy data and the read side refuses it (fail closed)
#: once a project root is given).
COVERS = ("backend/verification/module.py",)

#: A change that is outside the scope and outside the shared surface.
DISJOINT_CHANGES = ("backend/server.py",)


# ---------------------------------------------------------------------------
# Fixtures / helpers
# ---------------------------------------------------------------------------


@pytest.fixture
def hermetic(tmp_path, monkeypatch):
    """A hermetic plan directory + state database + project tree.

    The state database is the plan's own truth (``plan_verification``), so
    a developer's ``state.db`` must never be read or written by a test.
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
    monkeypatch.setattr(server_mod, "create_coding_tool", lambda *a, **k: None)

    # The in-memory round tables are process-global: a round this file
    # started would otherwise make the NEXT test in this file look like a
    # duplicate auto-start.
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


def _seed_routing_row(db_path: Path, phase: str) -> None:
    """The plan's routing row — the phase the settle reads."""
    from tests.fixtures.authority_harness import insert_plan_routing_row

    conn = open_db(db_path)
    try:
        migrate(conn)
        insert_plan_routing_row(
            conn,
            PLAN_ID,
            replace=True,
            current_phase=phase,
            version=0,
            completed_phases="[]",
            review_rounds="{}",
            flags="{}",
            verification="null",
            last_updated="2026-12-24T00:00:00",
            updated_at="2026-12-24T00:00:00Z",
        )
        conn.commit()
    finally:
        conn.close()


def _phase(db_path: Path) -> Any:
    """The plan's phase as the database holds it."""
    conn = open_db(db_path)
    try:
        row = conn.execute(
            "SELECT current_phase FROM plan_routing WHERE plan_id = ?",
            (PLAN_ID,),
        ).fetchone()
        return row[0] if row else None
    finally:
        conn.close()


def _ghost_record(*, live: bool) -> Dict[str, Any]:
    """The in-memory round record the startup scan rebuilds from disk.

    ``live=True`` is a round that really is running (it has a thread);
    ``live=False`` is the **ghost** — the record says "running" only
    because the row it was rebuilt from said so, and the process that
    owned it is gone.
    """
    return {
        "plan_id": PLAN_ID,
        "verification_status": "running",
        "verification_round": INTERRUPTED_ROUND,
        "verification_max_rounds": 5,
        "results": {},
        "repair_tasks": [],
        "started_at": "2026-12-24T05:28:00",
        "updated_at": "2026-12-24T05:28:00",
        "orchestrator": None,
        "thread": object() if live else None,
        "stop_reason": None,
        "recovered": True,
        "resumed_from_shutdown": True,
    }


def _capture_the_dispatch(monkeypatch, seen: Dict[str, Any]) -> None:
    """Stop the loop right after it has chosen the round.

    The loop dispatches the round through ``_dispatch_verification_round``;
    replacing it with a recorder turns "did the automatic entry start the
    round?" into a question with an answer, and stops the loop before it
    spends a token.
    """

    def _fake(plan_id, plan_dir, orch, round_number, **kwargs):
        seen["round"] = round_number
        seen["resume"] = kwargs.get("resume")
        raise verification_loop.VerificationCancelled(plan_id, "test stop")

    monkeypatch.setattr(
        verification_loop, "_dispatch_verification_round", _fake,
    )


def _run_the_auto_entry(hermetic, outcome=None) -> Any:
    """Drive the production entry — no round number is passed in."""
    outcome = outcome or verification_loop._VerificationLoopOutcome()
    verification_loop._run_auto_verification_loop_inner(
        PLAN_ID, hermetic.plan_dir, hermetic.project_dir,
        max_rounds=5, outcome=outcome,
    )
    return outcome


# ---------------------------------------------------------------------------
# 1. The recovered ghost must not block the resume
# ---------------------------------------------------------------------------


def test_the_recovered_ghost_is_resumed_instead_of_skipped(
    hermetic, monkeypatch,
):
    """A round the shutdown interrupted is resumed, not skipped.

    The record the startup scan rebuilds from disk says "running" — but
    the process that was running it is gone, so nothing is running it.
    The automatic entry must demote that ghost (the manual route's
    ``pending``) and run the round.
    """
    _seed_row(
        hermetic.db_path, round_no=INTERRUPTED_ROUND, status="running",
    )
    with server_mod._verification_lock:
        server_mod._verification_legacy_state[PLAN_ID] = _ghost_record(live=False)
    seen: Dict[str, Any] = {}
    _capture_the_dispatch(monkeypatch, seen)

    outcome = _run_the_auto_entry(hermetic)

    assert seen.get("round") == INTERRUPTED_ROUND, (
        "the interrupted round must be resumed in place — the automatic "
        f"entry dispatched round {seen.get('round')!r} (nothing at all: "
        f"{seen!r})"
    )
    assert outcome.refused is False, (
        "the resumed round is not a refusal — it is this run's round"
    )
    with server_mod._verification_lock:
        record = server_mod._verification_legacy_state[PLAN_ID]
    assert record.get("resumed_from_shutdown") is True, (
        "the ghost's record must be KEPT (demoted), not replaced by a "
        "fresh one — a fresh entry knows nothing about the round the "
        f"shutdown interrupted: {record!r}"
    )
    assert record.get("verification_round") == INTERRUPTED_ROUND, (
        "the resumed round must keep its own round number — the record "
        f"says {record.get('verification_round')!r}"
    )


def test_a_live_round_still_blocks_a_duplicate_auto_start(
    hermetic, monkeypatch,
):
    """A round that really is running keeps the duplicate-start guard.

    The guard is not the bug — a second round on top of a live one is
    worse than a skipped round.  Only the GHOST is demoted.
    """
    _seed_row(
        hermetic.db_path, round_no=INTERRUPTED_ROUND, status="running",
    )
    with server_mod._verification_lock:
        server_mod._verification_legacy_state[PLAN_ID] = _ghost_record(live=True)
    seen: Dict[str, Any] = {}
    _capture_the_dispatch(monkeypatch, seen)

    outcome = _run_the_auto_entry(hermetic)

    assert not seen, (
        f"a live round must still block the duplicate auto-start: {seen!r}"
    )
    assert outcome.refused is True, (
        "a duplicate start that dispatches nothing is a REFUSAL — the "
        "plan's verification workflow is still running, it is just not "
        "this run"
    )


def test_a_plain_running_record_still_blocks_a_duplicate_auto_start(
    hermetic, monkeypatch,
):
    """A record with no ``recovered`` marker is not a ghost.

    Only an entry the startup scan rebuilt from disk can be a ghost: the
    marker is what says "the process that was running this round is
    gone".  Everything else keeps the pre-existing behaviour.
    """
    _seed_row(
        hermetic.db_path, round_no=INTERRUPTED_ROUND, status="running",
    )
    record = _ghost_record(live=False)
    record.pop("recovered")
    with server_mod._verification_lock:
        server_mod._verification_legacy_state[PLAN_ID] = record
    seen: Dict[str, Any] = {}
    _capture_the_dispatch(monkeypatch, seen)

    _run_the_auto_entry(hermetic)

    assert not seen, (
        f"a plain running record must still skip: {seen!r}"
    )


# ---------------------------------------------------------------------------
# 2. An empty executor's exit must not complete the plan
# ---------------------------------------------------------------------------


def test_an_empty_executor_exit_does_not_complete_the_plan(
    hermetic, monkeypatch,
):
    """The plan keeps its phase while its round is still in flight.

    The executor that the scheduler started had nothing to do; it exited,
    the automatic entry skipped (the round is somebody else's), and the
    "the loop returned, the phase is ``executing``, so the plan is done"
    fallback stamped ``completed`` on a plan whose round was waiting to
    be resumed.  A refusal is not a terminal exit, so the plan is left
    where it is.
    """
    _seed_row(
        hermetic.db_path, round_no=INTERRUPTED_ROUND, status="running",
    )
    _seed_routing_row(hermetic.db_path, "executing")
    with server_mod._verification_lock:
        server_mod._verification_legacy_state[PLAN_ID] = _ghost_record(live=True)
    seen: Dict[str, Any] = {}
    _capture_the_dispatch(monkeypatch, seen)

    outcome = _run_the_auto_entry(hermetic)
    verification_loop._settle_phase_after_verification_loop(
        hermetic.plan_dir, outcome,
    )

    assert _phase(hermetic.db_path) == "executing", (
        "the plan must not be completed while its verification round is "
        f"still in flight — the phase is {_phase(hermetic.db_path)!r}"
    )


def test_a_finished_verification_workflow_still_completes_the_plan(
    hermetic,
):
    """The settle still completes a plan whose workflow really ended.

    The regression for the guard above: a terminal outcome (the round ran
    and ended) still promotes the plan.
    """
    _seed_routing_row(hermetic.db_path, "executing")

    outcome = verification_loop._VerificationLoopOutcome()
    verification_loop._settle_phase_after_verification_loop(
        hermetic.plan_dir, outcome,
    )

    assert _phase(hermetic.db_path) == "completed", (
        "a plan whose verification workflow ended must still be completed "
        f"— the phase is {_phase(hermetic.db_path)!r}"
    )


# ---------------------------------------------------------------------------
# 3. The round that re-enters itself keeps its own conclusions
# ---------------------------------------------------------------------------


def _plan(*vp_ids: str) -> Dict[str, Any]:
    """A plan with the given verification points.

    The plan must **define** these ids: a verdict for an id the plan
    does not define is quarantined as an orphan, and the judgement would
    then be about the wrong thing.
    """
    return {
        "plan_id": PLAN_ID,
        "vps": [
            {
                "id": vp_id,
                "title": f"验证点 {vp_id}",
                "related_prd_criteria": ["AC-001"],
                "verification_method": "api_test",
                "verification_phase": 1,
                "priority": "medium",
                "expected_result": "通过",
                "covers_paths": list(COVERS),
            }
            for vp_id in vp_ids
        ],
        "criteria": [{"id": "AC-001", "text": "系统可用"}],
    }


def _verdict(
    plan_dir: Path,
    vp_id: str,
    *,
    round_no: int,
    fingerprint: str,
    status: str = "PASSED",
) -> Dict[str, Any]:
    """A schema-shaped verdict, stamped with its round and its scope.

    2026-12-31: it carries the **HEAD of the tree it was judged on**
    (``head_sha``) too.  Production stamps it on every conclusion
    (``VerificationExecutor._stamp_head_sha``); a conclusion that cannot
    say which tree it is about is "undecidable", and the scope judgement
    treats that as **invalid** — so a fixture without it measures the
    invalidation path, not the resume one.
    """
    return {
        "vp_id": vp_id,
        "status": status,
        "reasons": [f"{status} in round {round_no}"],
        "evidence": {},
        "round": round_no,
        "covers_paths": list(COVERS),
        DEFINITION_FINGERPRINT_FIELD: fingerprint,
        VERDICT_HEAD_SHA_FIELD: _head_sha(plan_dir),
    }


def _worker_repo(
    plan_dir: Path,
    entries: List[Dict[str, Any]],
    *,
    round_no: int = CURRENT_ROUND,
) -> Tuple[verification_worker.FactVerifRepo, verification_worker.WorkerContext]:
    """The worker-side repository — through the **real** handover.

    The parent writes the verdicts out of the state database into a
    sidecar; the worker reads it back as two views: this round's own
    view and the cross-round history.
    """
    db_path = plan_dir.parent / "state.db"
    db_path.parent.mkdir(parents=True, exist_ok=True)
    conn = open_db(db_path)
    try:
        migrate(conn)
        repo = VerificationRepository(conn)
        repo.insert(PLAN_ID, "running", round=round_no, max_rounds=3)
        for entry in entries:
            repo.append_verdict(PLAN_ID, entry)
        conn.commit()
    finally:
        conn.close()

    # 2026-12-25: the handover speaks in **round instances** — the round
    # number is not an identity (the counter can be reset back to 1, so
    # the same number then names two different rounds).  The round that
    # was interrupted has the instance its own scope record carries;
    # the parent hands that instance down, and the worker reads the
    # sidecar back through it.
    instance = allocate_round_instance(plan_dir, round_no, resume=True)
    assert instance > 0, "the interrupted round must have an instance"

    sidecar = routes_verification._write_worker_resume_verdicts(
        str(db_path), PLAN_ID, round_no, include_current_round=True,
        round_instance=instance, plan_dir=plan_dir,
    )
    assert sidecar, "the parent must hand the verdicts over"
    env = {
        verification_worker.ENV_PLAN_ID: PLAN_ID,
        verification_worker.ENV_EPOCH: "1",
        verification_worker.ENV_TOKEN: "token-resume-after-restart",
        verification_worker.ENV_PLAN_DIR: str(plan_dir),
        verification_worker.ENV_ROUND: str(round_no),
        verification_worker.ENV_ROUND_INSTANCE: str(instance),
        verification_worker.ENV_RESUME: "1",
        verification_worker.ENV_RESUME_VERDICTS: str(sidecar),
    }
    config = verification_worker.WorkerConfig.from_env(env)
    emitter = executor_facts.FactEmitter(plan_dir, config.epoch, config.seq_start)
    context = verification_worker.WorkerContext(config=config, emitter=emitter)
    return verification_worker.FactVerifRepo(context), context


async def _runner(vp: Dict[str, Any]) -> Dict[str, Any]:
    """A runner that always passes — the judgement is what is under test."""
    return {"status": "PASSED", "reasons": ["ok"], "evidence": {}}


def _executor(
    plan_dir: Path, plan: Dict[str, Any], repo: Optional[Any] = None,
) -> VerificationExecutor:
    return VerificationExecutor(
        verification_plan=plan,
        plan_id=PLAN_ID,
        plan_dir=plan_dir,
        sub_agent_runner=_runner,
        verif_repo=repo,
        round_no=CURRENT_ROUND,
        project_dir=_project_dir(plan_dir),
    )


def _reasons(payload: Dict[str, Any]) -> Dict[str, str]:
    """``vp_id`` → reason."""
    return {
        str(entry.get("vp_id")): str(entry.get("reason"))
        for entry in payload.get("decisions") or []
    }


def _plan_dir(tmp_path: Path) -> Path:
    plan_dir = tmp_path / "plans" / PLAN_ID
    plan_dir.mkdir(parents=True, exist_ok=True)
    return plan_dir


def _git(repo: Path, *args: str) -> str:
    """Run a git command in ``repo`` and return its stdout."""
    proc = subprocess.run(
        ["git", *args],
        cwd=str(repo),
        capture_output=True,
        text=True,
        check=True,
    )
    return proc.stdout.strip()


def _project_dir(plan_dir: Path) -> Path:
    """The tree this round verifies — a **real** git repository.

    2026-12-31: a conclusion has to say which tree it was judged on, and the
    executor has to be able to read the tree as it stands now.  A fixture
    without a real tree measures the "cannot tell" path (every conclusion is
    invalid → everything re-runs), not the resume path this file is about.
    """
    repo = plan_dir.parents[1] / "project"
    if (repo / ".git").exists():
        return repo
    (repo / "backend" / "verification").mkdir(parents=True)
    (repo / "backend" / "verification" / "module.py").write_text(
        "scoped\n", encoding="utf-8",
    )
    (repo / "backend" / "server.py").write_text("server\n", encoding="utf-8")
    _git(repo, "init", "-q")
    _git(repo, "config", "user.email", "resume-restart@example.com")
    _git(repo, "config", "user.name", "Resume After Restart")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", "initial")
    return repo


def _head_sha(plan_dir: Path) -> str:
    """The tree's HEAD right now."""
    return _git(_project_dir(plan_dir), "rev-parse", "HEAD")


def _write_scope(plan_dir: Path, round_no: int, changed: Any = ()) -> None:
    """Record a round's scope (HEAD / previous HEAD / change set).

    2026-12-31: the HEAD recorded here is the **real** one.  The executor
    asks the tree what it looks like now, and a made-up sha has no common
    ancestor with a real commit — the round would be read as "another
    lineage" and nothing would be reusable at all.
    """
    head = _head_sha(plan_dir)
    record_round_scope(
        plan_dir,
        round_no,
        head_sha=head,
        prev_head_sha=head,
        changed=changed,
    )


def test_the_round_that_re_enters_itself_keeps_its_own_conclusions(
    tmp_path: Path,
):
    """A verification point this round already answered is not asked again.

    The interrupted round's own conclusions are handed back to it (the
    resume handover), so the judgement must read them as **this round's**
    answers — not as something an earlier round failed to have.
    """
    plan = _plan("VP-001")
    plan_dir = _plan_dir(tmp_path)
    _write_scope(plan_dir, CURRENT_ROUND, DISJOINT_CHANGES)
    fingerprint = definition_fingerprint_for_vp(plan["vps"][0])
    repo, _context = _worker_repo(
        plan_dir,
        [_verdict(plan_dir, "VP-001", round_no=CURRENT_ROUND, fingerprint=fingerprint)],
    )
    ex = _executor(plan_dir, plan, repo=repo)

    payload = ex._run_reuse_preflight()

    assert _reasons(payload).get("VP-001") == REUSE_REASON_ALREADY_CONCLUDED, (
        "a verification point this round already answered must be "
        f"reported as such — the judgement says {_reasons(payload)!r}"
    )
    required = ex._rebuild_dispatch_set()
    assert "VP-001" not in required, (
        "a verification point that already has a conclusion in this round "
        f"must not be dispatched again: {required!r}"
    )


def test_a_changed_definition_is_answered_again(tmp_path: Path):
    """A conclusion about another definition does not answer this one.

    The plan rewrote the verification point: the id is the same, the
    question is not.  The conclusion it carries is about the old
    definition, so the point must be run again.
    """
    plan = _plan("VP-001")
    plan_dir = _plan_dir(tmp_path)
    _write_scope(plan_dir, CURRENT_ROUND, DISJOINT_CHANGES)
    repo, _context = _worker_repo(
        plan_dir,
        [_verdict(plan_dir, "VP-001", round_no=CURRENT_ROUND, fingerprint="sha-of-another-definition")],
    )
    ex = _executor(plan_dir, plan, repo=repo)

    payload = ex._run_reuse_preflight()

    assert _reasons(payload).get("VP-001") != REUSE_REASON_ALREADY_CONCLUDED, (
        "a conclusion about another definition must not be read as this "
        f"round's answer — the judgement says {_reasons(payload)!r}"
    )
    required = ex._rebuild_dispatch_set()
    assert "VP-001" in required, (
        "a verification point whose definition changed must be run "
        f"again: {required!r}"
    )


def test_an_earlier_rounds_conclusion_is_still_reused(tmp_path: Path):
    """The cross-round reuse judgement is untouched.

    A conclusion from an **earlier** round is still reused when the four
    reuse criteria hold — the fix only gave the current round's own
    conclusions their say.
    """
    plan = _plan("VP-001")
    plan_dir = _plan_dir(tmp_path)
    # 2026-12-25: 「上一轮」是**执行顺序上紧挨着当前轮的那一个轮次实例**，
    # 不是「轮次号比当前轮小的那些轮次」。所以盘上要记着**两轮**：上一轮
    # （第 1 轮）与当前轮（第 2 轮）—— 两轮各自的实例。
    _write_scope(plan_dir, PREV_ROUND, DISJOINT_CHANGES)
    _write_scope(plan_dir, CURRENT_ROUND, DISJOINT_CHANGES)
    fingerprint = definition_fingerprint_for_vp(plan["vps"][0])
    repo, _context = _worker_repo(
        plan_dir,
        [_verdict(plan_dir, "VP-001", round_no=PREV_ROUND, fingerprint=fingerprint)],
    )
    ex = _executor(plan_dir, plan, repo=repo)

    payload = ex._run_reuse_preflight()

    assert _reasons(payload).get("VP-001") == REUSE_REASON_REUSED_FROM_ROUND, (
        "an earlier round's conclusion must still be reused — the "
        f"judgement says {_reasons(payload)!r}"
    )
    required = ex._rebuild_dispatch_set()
    assert "VP-001" not in required, (
        f"a reused verification point must not be dispatched: {required!r}"
    )


def test_the_manual_start_hands_its_resume_answer_to_the_dispatch(
    tmp_path: Path, monkeypatch,
):
    """The manual ``/start`` route's answer must reach the round.

    The manual endpoint resolves the round itself
    (``_resolve_start_round``) and knows whether that round is an
    interrupted one being resumed.  It used to hand over the round
    NUMBER only, so the automatic entry's own answer came out ``False``
    and the interrupted **round 1** was dispatched as a fresh one — the
    verification points it had already answered were asked again.
    """
    seen: Dict[str, Any] = {}

    def _fake_dispatch(plan_id, plan_dir, orch, round_number, **kwargs):
        seen["round"] = round_number
        seen["resume"] = kwargs.get("resume")
        raise verification_loop.VerificationCancelled(plan_id, "test stop")

    monkeypatch.setattr(
        verification_loop, "_dispatch_verification_round", _fake_dispatch,
    )
    monkeypatch.setattr(
        verification_loop, "_resolve_auto_start_round",
        lambda *_a, **_kw: (1, False),
    )
    plan_dir = tmp_path / "plans" / PLAN_ID
    plan_dir.mkdir(parents=True, exist_ok=True)
    project_dir = tmp_path / "project"
    project_dir.mkdir(parents=True, exist_ok=True)

    outcome = verification_loop._VerificationLoopOutcome()
    verification_loop._run_auto_verification_loop_inner(
        PLAN_ID, plan_dir, project_dir, max_rounds=5,
        start_round=1, outcome=outcome, resumed=True,
    )

    assert seen.get("round") == 1, (
        f"the caller named the round: {seen!r}"
    )
    assert seen.get("resume") is True, (
        "the caller's 'this round is a resume' answer must reach the "
        f"dispatch — it dispatched with resume={seen.get('resume')!r}"
    )


def test_the_handover_carries_the_current_round_when_the_round_is_resumed(
    tmp_path: Path,
):
    """The sidecar carries the resumed round's own conclusions.

    The handover is what puts the interrupted round's conclusions back in
    its hands; without them it re-answers everything it had already
    answered, whatever the judgement says.
    """
    plan_dir = tmp_path / "plans" / PLAN_ID
    plan_dir.mkdir(parents=True, exist_ok=True)
    db_path = tmp_path / "state.db"
    conn = open_db(db_path)
    try:
        migrate(conn)
        repo = VerificationRepository(conn)
        repo.insert(PLAN_ID, "running", round=CURRENT_ROUND, max_rounds=3)
        repo.append_verdict(
            PLAN_ID,
            {
                "vp_id": "VP-001",
                "status": "PASSED",
                "reasons": ["ok"],
                "evidence": {},
                "round": CURRENT_ROUND,
                "covers_paths": list(COVERS),
            },
        )
        conn.commit()
    finally:
        conn.close()

    # 2026-12-25: the handover speaks in **round instances** — the round
    # number is not an identity.  The interrupted round has the instance
    # its own scope record carries, and the parent hands that instance
    # down; the conclusion is placed by it.
    instance = allocate_round_instance(plan_dir, CURRENT_ROUND, resume=True)
    assert instance > 0, "the interrupted round must have an instance"

    sidecar = routes_verification._write_worker_resume_verdicts(
        str(db_path), PLAN_ID, CURRENT_ROUND, include_current_round=True,
        round_instance=instance, plan_dir=plan_dir,
    )
    assert sidecar, "the parent must hand the round's verdicts over"
    entries = json.loads(Path(sidecar).read_text(encoding="utf-8"))
    assert [e["vp_id"] for e in entries] == ["VP-001"], (
        f"the resumed round's own conclusion must be handed over: {entries!r}"
    )
    assert entries[0]["round"] == CURRENT_ROUND, (
        f"the conclusion keeps the round it was reached in: {entries[0]!r}"
    )
