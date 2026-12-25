"""The reuse preflight — the cross-round reuse judgement, said out loud.

Background (2026-12-22)
-----------------------
The cross-round reuse judgement existed, but it was **invisible**: the
executor seeded the previous round's reusable conclusions into the
current round and nothing said *why* the other verification points ran
again.  An operator reading a round saw "80 verification points, 68
results" and could not tell how many of them actually ran.

So the judgement became a **normalised round-level stage**: it runs
before anything is dispatched and produces one record per verification
point — reused or re-run, with a fixed reason and the round the
conclusion came from.  The framework computes it; no model is asked.

What this file pins:

* **the judgement runs and lands** — the payload reaches the ledger
  (``update_reuse_state``) and the round log (``event_logger``);
* **it runs before anything is dispatched** — the payload is emitted
  before the first verification point runs;
* **the reasons are the fixed vocabulary** — one word per cause, the
  same word everywhere;
* **round 1 still produces a judgement** — "nothing was reused" and
  "nothing was judged" are two different things;
* **a removed verification point is not judged** — it is not part of
  this plan's subject;
* **it is emitted once** — the seeding runs twice in a round (once at
  construction, once when the round starts), and two judgements would
  be two answers.

**Negative control**: ``tests/unit/test_executor_reuse_vloop_fixes.py``
pins the reuse *behaviour* (which points are reused, which are not).
This file must not change that behaviour — and does not.
"""

from __future__ import annotations

import sys
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

import pytest

_BACKEND_DIR = Path(__file__).resolve().parents[2]
_REPO_ROOT = _BACKEND_DIR.parent
for _entry in (_BACKEND_DIR, _REPO_ROOT):
    if str(_entry) not in sys.path:
        sys.path.insert(0, str(_entry))

import server as server_mod  # noqa: E402,F401  (imported for its side effect)
import executor_facts  # noqa: E402
import verification_worker  # noqa: E402
from routes import verification as routes_verification  # noqa: E402
from state_machine.db.connection import open as open_db  # noqa: E402
from state_machine.db.schema import migrate  # noqa: E402
from state_machine.repositories.verification_repository import (  # noqa: E402
    VerificationRepository,
)
from verification_executor import (  # noqa: E402
    REUSE_REASON_ALREADY_CONCLUDED,
    REUSE_REASON_CHANGED_INTERSECT,
    REUSE_REASON_NO_PREVIOUS_ROUND,
    REUSE_REASON_NO_ROUND_SCOPE,
    REUSE_REASON_PREV_NOT_PASSED,
    REUSE_REASON_PREV_VERDICT_MISSING,
    REUSE_REASON_REUSED_FROM_ROUND,
    REUSE_REASON_SHARED_SURFACE,
    VerificationExecutor,
)
from verification_round_scope import (  # noqa: E402
    COVERS_MISSING_REASON,
    load_round_instances,
    record_round_scope,
)

pytestmark = pytest.mark.unit

#: The plan this file judges.  Not a date-shaped id: the privacy scan
#: rejects those in new files.
PLAN_ID = "reuse-preflight-plan"

#: The current round and the round before it.
CURRENT_ROUND = 2
PREV_ROUND = 1

#: The scope the previous round's conclusion was responsible for.
COVERS = ("backend/verification/",)

#: A change that is outside the scope and outside the shared surface.
DISJOINT_CHANGES = ("backend/server.py",)

#: A change on the shared surface.
SHARED_SURFACE_CHANGE = ("backend/prompts.py",)


# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------


def _plan(*vp_ids: str, covers: Optional[Dict[str, List[str]]] = None) -> Dict[str, Any]:
    """A plan with the given verification points.

    The plan must **define** these ids: a verdict for an id the plan
    does not define is quarantined as an orphan, and the judgement
    would then be about the wrong thing.
    """
    scope = covers or {}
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
                "covers_paths": list(scope.get(vp_id, [])),
            }
            for vp_id in vp_ids
        ],
        "criteria": [{"id": "AC-001", "text": "系统可用"}],
    }


def _verdict(
    vp_id: str,
    status: str = "PASSED",
    *,
    round_no: int = PREV_ROUND,
    covers: Optional[List[str]] = None,
) -> Dict[str, Any]:
    """A schema-shaped verdict, stamped with its round and its scope."""
    return {
        "vp_id": vp_id,
        "status": status,
        "reasons": [f"{status} in round {round_no}"],
        "evidence": {},
        "round": round_no,
        "covers_paths": list(covers if covers is not None else COVERS),
    }


def _plan_dir(tmp_path: Path) -> Path:
    plan_dir = tmp_path / "plans" / PLAN_ID
    plan_dir.mkdir(parents=True, exist_ok=True)
    return plan_dir


def _write_scope(plan_dir: Path, round_no: int, changed: Any = ()) -> None:
    """Record a round's scope (HEAD / previous HEAD / change set).

    The round **before** it is recorded first: the reuse judgement reads
    "the previous round" as the round *instance* right before this one, so
    the previous round's own scope record has to be on disk — otherwise
    there is no previous round to reuse from, and every point re-runs.
    """
    if round_no > 1:
        record_round_scope(
            plan_dir,
            round_no - 1,
            head_sha=f"sha-of-round-{round_no - 1}",
            prev_head_sha=f"sha-of-round-{max(round_no - 2, 0)}",
        )
    record_round_scope(
        plan_dir,
        round_no,
        head_sha=f"sha-of-round-{round_no}",
        prev_head_sha=f"sha-of-round-{max(round_no - 1, 0)}",
        changed=changed,
    )


def _current_instance(plan_dir: Path, round_no: int = CURRENT_ROUND) -> int:
    """The instance the round about to run has."""
    instances = load_round_instances(plan_dir)
    candidates = [
        instance
        for instance, record in instances.items()
        if record.get("round") == round_no
    ]
    return max(candidates) if candidates else 0


def _worker_repo(
    plan_dir: Path,
    entries: List[Dict[str, Any]],
    *,
    round_no: int = CURRENT_ROUND,
) -> Tuple[verification_worker.FactVerifRepo, verification_worker.WorkerContext]:
    """The worker-side repository — through the **real** handover.

    The parent writes the verdicts out of the state database into a
    sidecar; the worker reads it back as two views: this round's own
    view and the cross-round history.  The judgement reads the history.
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

    sidecar = routes_verification._write_worker_resume_verdicts(
        str(db_path), PLAN_ID, round_no, include_current_round=True,
        round_instance=_current_instance(plan_dir, round_no),
        plan_dir=plan_dir,
    )
    assert sidecar, "the parent must hand the verdicts over"
    env = {
        verification_worker.ENV_PLAN_ID: PLAN_ID,
        verification_worker.ENV_EPOCH: "1",
        verification_worker.ENV_TOKEN: "token-reuse-preflight",
        verification_worker.ENV_PLAN_DIR: str(plan_dir),
        verification_worker.ENV_ROUND: str(round_no),
        verification_worker.ENV_ROUND_INSTANCE: str(
            _current_instance(plan_dir, round_no)
        ),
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
    plan_dir: Path,
    plan: Dict[str, Any],
    repo: Optional[Any] = None,
    round_no: Optional[int] = CURRENT_ROUND,
    event_logger: Optional[Any] = None,
) -> VerificationExecutor:
    return VerificationExecutor(
        verification_plan=plan,
        plan_id=PLAN_ID,
        plan_dir=plan_dir,
        sub_agent_runner=_runner,
        verif_repo=repo,
        round_no=round_no,
        event_logger=event_logger,
    )


def _reuse_facts(context: verification_worker.WorkerContext) -> List[Dict[str, Any]]:
    """The reuse judgements the worker emitted."""
    return [
        fact["reuse"]
        for fact in context.emitted
        if fact.get("kind") == verification_worker.FACT_REUSE_JUDGED
        and isinstance(fact.get("reuse"), dict)
    ]


def _reasons(payload: Dict[str, Any]) -> Dict[str, str]:
    """``vp_id`` → reason."""
    return {
        str(entry.get("vp_id")): str(entry.get("reason"))
        for entry in payload.get("decisions") or []
    }


# ---------------------------------------------------------------------------
# 1. The judgement runs, and it lands
# ---------------------------------------------------------------------------


def test_the_judgement_reaches_the_ledger(tmp_path: Path) -> None:
    """The payload is written through the repository, exactly once."""
    plan = _plan("VP-001", covers={"VP-001": list(COVERS)})
    plan_dir = _plan_dir(tmp_path)
    _write_scope(plan_dir, CURRENT_ROUND, DISJOINT_CHANGES)
    repo, context = _worker_repo(
        plan_dir, [_verdict("VP-001", "PASSED", round_no=PREV_ROUND)],
    )
    ex = _executor(plan_dir, plan, repo=repo)

    payload = ex._run_reuse_preflight()

    assert len(_reuse_facts(context)) == 1, (
        "the judgement must reach the ledger — otherwise it is invisible "
        f"to the parent: {context.emitted!r}"
    )
    assert _reuse_facts(context)[0]["round"] == CURRENT_ROUND
    assert payload["round"] == CURRENT_ROUND
    assert payload["prev_round"] == PREV_ROUND


def test_the_judgement_is_emitted_only_once(tmp_path: Path) -> None:
    """The seeding runs twice in a round; the judgement must not.

    Two judgements would be two answers to the same question — the
    operator would read "the round judged twice" and count twice.
    """
    plan = _plan("VP-001", covers={"VP-001": list(COVERS)})
    plan_dir = _plan_dir(tmp_path)
    _write_scope(plan_dir, CURRENT_ROUND, DISJOINT_CHANGES)
    repo, context = _worker_repo(
        plan_dir, [_verdict("VP-001", "PASSED", round_no=PREV_ROUND)],
    )
    ex = _executor(plan_dir, plan, repo=repo)

    ex._run_reuse_preflight()
    ex._seed_reused_verdicts_for_current_round()
    ex._run_reuse_preflight()

    assert len(_reuse_facts(context)) == 1, (
        "the judgement must be emitted exactly once per round — got "
        f"{len(_reuse_facts(context))}"
    )


def test_the_judgement_reaches_the_round_log(tmp_path: Path) -> None:
    """The round log says what the judgement was."""
    plan = _plan("VP-001", covers={"VP-001": list(COVERS)})
    plan_dir = _plan_dir(tmp_path)
    _write_scope(plan_dir, CURRENT_ROUND, DISJOINT_CHANGES)
    repo, _context = _worker_repo(
        plan_dir, [_verdict("VP-001", "PASSED", round_no=PREV_ROUND)],
    )
    events: List[Tuple[Any, Any, Any]] = []
    ex = _executor(
        plan_dir, plan, repo=repo,
        event_logger=lambda *args: events.append(args),
    )

    ex._run_reuse_preflight()

    assert events, "the judgement must reach the round log"
    vp_id, event_type, data = events[-1]
    assert vp_id == "__reuse_preflight__"
    assert event_type == "reuse_preflight_judged"
    assert data["round"] == CURRENT_ROUND


def test_a_broken_round_log_does_not_break_the_judgement(tmp_path: Path) -> None:
    """A log that raises must not take the round down."""
    plan = _plan("VP-001", covers={"VP-001": list(COVERS)})
    plan_dir = _plan_dir(tmp_path)
    _write_scope(plan_dir, CURRENT_ROUND, DISJOINT_CHANGES)
    repo, context = _worker_repo(
        plan_dir, [_verdict("VP-001", "PASSED", round_no=PREV_ROUND)],
    )

    def _boom(*args: Any, **kwargs: Any):
        raise RuntimeError("the round log is not writable")

    ex = _executor(plan_dir, plan, repo=repo, event_logger=_boom)

    payload = ex._run_reuse_preflight()

    assert payload["round"] == CURRENT_ROUND
    assert len(_reuse_facts(context)) == 1, (
        "the ledger write must still happen when the log is broken"
    )


def test_the_judgement_is_readable_on_the_executor(tmp_path: Path) -> None:
    """``executor.reuse_judgement`` is the readable copy."""
    plan = _plan("VP-001", covers={"VP-001": list(COVERS)})
    plan_dir = _plan_dir(tmp_path)
    _write_scope(plan_dir, CURRENT_ROUND, DISJOINT_CHANGES)
    repo, _context = _worker_repo(
        plan_dir, [_verdict("VP-001", "PASSED", round_no=PREV_ROUND)],
    )
    ex = _executor(plan_dir, plan, repo=repo)

    assert ex.reuse_judgement is None
    ex._run_reuse_preflight()
    assert ex.reuse_judgement is not None
    assert ex.reuse_judgement["counts"]["reused"] == 1


def test_reset_state_clears_the_judgement(tmp_path: Path) -> None:
    """A cleared state carries no judgement — the next round judges again."""
    plan = _plan("VP-001", covers={"VP-001": list(COVERS)})
    plan_dir = _plan_dir(tmp_path)
    _write_scope(plan_dir, CURRENT_ROUND, DISJOINT_CHANGES)
    repo, context = _worker_repo(
        plan_dir, [_verdict("VP-001", "PASSED", round_no=PREV_ROUND)],
    )
    ex = _executor(plan_dir, plan, repo=repo)

    ex._run_reuse_preflight()
    ex.reset_state()

    assert ex.reuse_judgement is None
    ex._run_reuse_preflight()
    assert len(_reuse_facts(context)) == 2, (
        "a cleared state must be judged again — the old judgement was "
        "about the state that was cleared"
    )


# ---------------------------------------------------------------------------
# 2. The reasons are the fixed vocabulary
# ---------------------------------------------------------------------------


def test_the_reasons_name_every_cause(tmp_path: Path) -> None:
    """One word per cause, and the word is the same everywhere.

    Every cause the judgement can have is exercised here: reused,
    re-run because the scope was hit, re-run because the previous round
    did not pass, re-run because the scope was never declared, and
    re-run because the previous round never saw the point.
    """
    plan = _plan(
        "VP-REUSED", "VP-CHANGED", "VP-FAILED", "VP-NO-SCOPE", "VP-NEW",
        covers={
            # VP-REUSED is responsible for another slice — the change
            # below does not touch it.
            "VP-REUSED": ["backend/other/"],
            "VP-CHANGED": list(COVERS),
            "VP-FAILED": list(COVERS),
            "VP-NEW": list(COVERS),
            # VP-NO-SCOPE declares no scope at all.
        },
    )
    plan_dir = _plan_dir(tmp_path)
    # The change lands inside ``backend/verification/`` — the scope of
    # VP-CHANGED — but not on the shared surface.
    _write_scope(plan_dir, CURRENT_ROUND, ("backend/verification/api.py",))
    repo, _context = _worker_repo(
        plan_dir,
        [
            _verdict("VP-REUSED", "PASSED", round_no=PREV_ROUND,
                     covers=["backend/other/"]),
            _verdict("VP-CHANGED", "PASSED", round_no=PREV_ROUND),
            _verdict("VP-FAILED", "FAILED", round_no=PREV_ROUND),
            _verdict("VP-NO-SCOPE", "PASSED", round_no=PREV_ROUND, covers=[]),
        ],
    )
    ex = _executor(plan_dir, plan, repo=repo)

    payload = ex._run_reuse_preflight()
    reasons = _reasons(payload)

    assert reasons["VP-REUSED"] == REUSE_REASON_REUSED_FROM_ROUND, (
        f"a point whose scope was not touched must be reused — got "
        f"{reasons!r}"
    )
    assert reasons["VP-CHANGED"] == REUSE_REASON_CHANGED_INTERSECT, (
        f"a point whose scope was touched must be re-run — got {reasons!r}"
    )
    assert reasons["VP-FAILED"] == REUSE_REASON_PREV_NOT_PASSED, (
        f"a point that did not pass last round must be re-run — got "
        f"{reasons!r}"
    )
    assert reasons["VP-NO-SCOPE"] == COVERS_MISSING_REASON, (
        f"a point with no declared scope must say so — got {reasons!r}"
    )
    assert reasons["VP-NEW"] == REUSE_REASON_PREV_VERDICT_MISSING, (
        f"a point the previous round never saw must say so — got "
        f"{reasons!r}"
    )


def test_a_shared_surface_change_is_named(tmp_path: Path) -> None:
    """A change on the shared surface is its own reason."""
    plan = _plan("VP-001", covers={"VP-001": list(COVERS)})
    plan_dir = _plan_dir(tmp_path)
    _write_scope(plan_dir, CURRENT_ROUND, SHARED_SURFACE_CHANGE)
    repo, _context = _worker_repo(
        plan_dir, [_verdict("VP-001", "PASSED", round_no=PREV_ROUND)],
    )
    ex = _executor(plan_dir, plan, repo=repo)

    payload = ex._run_reuse_preflight()

    assert _reasons(payload)["VP-001"] == REUSE_REASON_SHARED_SURFACE


def test_a_missing_round_scope_is_named(tmp_path: Path) -> None:
    """No known baseline means "we do not know what changed".

    The previous round is there (it is the previous round instance) — but
    it **knows no commit**, so the change set cannot be computed and the
    conclusion cannot be shown to still hold.
    """
    plan = _plan("VP-001", covers={"VP-001": list(COVERS)})
    plan_dir = _plan_dir(tmp_path)
    # The previous round measured a tree it could not name.
    record_round_scope(plan_dir, PREV_ROUND, head_sha=None)
    record_round_scope(
        plan_dir, CURRENT_ROUND, head_sha=f"sha-of-round-{CURRENT_ROUND}",
    )
    repo, _context = _worker_repo(
        plan_dir, [_verdict("VP-001", "PASSED", round_no=PREV_ROUND)],
    )
    ex = _executor(plan_dir, plan, repo=repo)

    payload = ex._run_reuse_preflight()

    assert _reasons(payload)["VP-001"] == REUSE_REASON_NO_ROUND_SCOPE


def test_a_point_already_concluded_this_round_is_named(tmp_path: Path) -> None:
    """A point this round already concluded is not re-run and not reused."""
    plan = _plan("VP-001", covers={"VP-001": list(COVERS)})
    plan_dir = _plan_dir(tmp_path)
    _write_scope(plan_dir, CURRENT_ROUND, DISJOINT_CHANGES)
    repo, _context = _worker_repo(
        plan_dir,
        [
            _verdict("VP-001", "PASSED", round_no=PREV_ROUND),
            _verdict("VP-001", "FAILED", round_no=CURRENT_ROUND),
        ],
    )
    ex = _executor(plan_dir, plan, repo=repo)

    payload = ex._run_reuse_preflight()

    assert _reasons(payload)["VP-001"] == REUSE_REASON_ALREADY_CONCLUDED


def test_the_counts_add_up(tmp_path: Path) -> None:
    """The counts describe the decisions, and they add up."""
    plan = _plan(
        "VP-001", "VP-002", covers={"VP-001": list(COVERS), "VP-002": list(COVERS)},
    )
    plan_dir = _plan_dir(tmp_path)
    _write_scope(plan_dir, CURRENT_ROUND, DISJOINT_CHANGES)
    repo, _context = _worker_repo(
        plan_dir,
        [
            _verdict("VP-001", "PASSED", round_no=PREV_ROUND),
            _verdict("VP-002", "PASSED", round_no=PREV_ROUND),
        ],
    )
    ex = _executor(plan_dir, plan, repo=repo)

    payload = ex._run_reuse_preflight()
    counts = payload["counts"]

    assert counts["total"] == len(payload["decisions"]) == 2
    assert counts["reused"] == len(payload["reused"]) == 2
    assert counts["rerun"] == 0
    assert counts["reused"] + counts["rerun"] == counts["total"]


# ---------------------------------------------------------------------------
# 3. Round 1 still produces a judgement
# ---------------------------------------------------------------------------


def test_round_one_produces_a_judgement_with_no_previous_round(
    tmp_path: Path,
) -> None:
    """Round 1 has nothing to reuse — and says so.

    "Nothing was reused" and "nothing was judged" are two different
    things: the first is an answer, the second looks like a fault.
    """
    plan = _plan("VP-001", "VP-002", covers={"VP-001": list(COVERS)})
    plan_dir = _plan_dir(tmp_path)
    _write_scope(plan_dir, 1, DISJOINT_CHANGES)
    repo, context = _worker_repo(plan_dir, [], round_no=1)
    ex = _executor(plan_dir, plan, repo=repo, round_no=1)

    payload = ex._run_reuse_preflight()

    assert payload["round"] == 1
    assert payload["prev_round"] == 0
    assert payload["reused"] == []
    assert payload["counts"]["reused"] == 0
    assert payload["counts"]["rerun"] == 2
    assert set(_reasons(payload).values()) == {REUSE_REASON_NO_PREVIOUS_ROUND}
    assert len(_reuse_facts(context)) == 1, (
        "round 1 must produce a judgement too — an absent judgement reads "
        "like a broken round"
    )


# ---------------------------------------------------------------------------
# 4. A removed point is not judged
# ---------------------------------------------------------------------------


def test_a_removed_point_is_not_judged(tmp_path: Path, monkeypatch) -> None:
    """A removed point does not belong to this plan's subject.

    "Why was this point not reused?" has no answer for a point that is
    no longer part of the plan — and it must not be counted either.
    """
    plan = _plan("VP-001", "VP-002", covers={"VP-001": list(COVERS)})
    plan_dir = _plan_dir(tmp_path)
    _write_scope(plan_dir, CURRENT_ROUND, DISJOINT_CHANGES)
    repo, _context = _worker_repo(
        plan_dir, [_verdict("VP-001", "PASSED", round_no=PREV_ROUND)],
    )
    ex = _executor(plan_dir, plan, repo=repo)
    ex._removed_vp_ids = {"VP-002"}

    payload = ex._run_reuse_preflight()

    judged = [entry["vp_id"] for entry in payload["decisions"]]
    assert judged == ["VP-001"], (
        f"a removed point must not be judged — got {judged!r}"
    )
    assert payload["counts"]["total"] == 1


# ---------------------------------------------------------------------------
# 5. The judgement runs before anything is dispatched
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_the_judgement_runs_before_the_first_point_is_dispatched(
    tmp_path: Path,
) -> None:
    """The judgement is **before** the dispatch, not after it.

    "Why did this point run again?" has to be answerable while the round
    is running — and it has to be answerable *before* the point ran,
    because afterwards the question is moot.
    """
    plan = _plan("VP-001", covers={"VP-001": list(COVERS)})
    plan_dir = _plan_dir(tmp_path)
    _write_scope(plan_dir, CURRENT_ROUND, DISJOINT_CHANGES)
    repo, context = _worker_repo(
        plan_dir, [_verdict("VP-001", "PASSED", round_no=PREV_ROUND)],
    )

    order: List[str] = []

    async def _watched_runner(vp: Dict[str, Any]) -> Dict[str, Any]:
        order.append("dispatch")
        return {"status": "PASSED", "reasons": ["ok"], "evidence": {}}

    ex = VerificationExecutor(
        verification_plan=plan,
        plan_id=PLAN_ID,
        plan_dir=plan_dir,
        sub_agent_runner=_watched_runner,
        verif_repo=repo,
        round_no=CURRENT_ROUND,
    )
    original = ex._emit_reuse_preflight

    def _watched(payload: Dict[str, Any]) -> None:
        order.append("judged")
        return original(payload)

    ex._emit_reuse_preflight = _watched  # type: ignore[method-assign]

    await ex.run()

    assert order, "the round must have dispatched something"
    assert order[0] == "judged", (
        f"the judgement must come before the first dispatch — got {order!r}"
    )
    assert len(_reuse_facts(context)) == 1
