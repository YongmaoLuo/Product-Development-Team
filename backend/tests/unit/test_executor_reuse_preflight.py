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

import subprocess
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
    VERDICT_HEAD_SHA_FIELD,
    REUSE_REASON_CHANGED_INTERSECT,
    REUSE_REASON_DEFERRED_THIS_ROUND,
    REUSE_REASON_NOT_PASSED_THIS_ROUND,
    REUSE_REASON_NO_PREVIOUS_ROUND,
    REUSE_REASON_NO_ROUND_SCOPE,
    REUSE_REASON_PREV_NOT_PASSED,
    REUSE_REASON_PREV_VERDICT_MISSING,
    REUSE_REASON_REUSED_FROM_ROUND,
    VerificationExecutor,
    definition_fingerprint_for_vp,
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
#:
#: A **file**, not a directory.  2027-01-02: a directory entry is a legal
#: scope again (it matches itself plus everything below it, and
#: ``narrow_covers_paths`` shrinks it to the files the point names).
COVERS = ("backend/verification/module.py",)

#: A change that is outside the scope.
DISJOINT_CHANGES = ("backend/server.py",)

#: A change outside the declared scope.
OUTSIDE_SCOPE_CHANGE = ("backend/prompts.py",)


# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------


def _plan(
    *vp_ids: str,
    covers: Optional[Dict[str, List[str]]] = None,
    obsolete: Tuple[str, ...] = (),
) -> Dict[str, Any]:
    """A plan with the given verification points.

    The plan must **define** these ids: a verdict for an id the plan
    does not define is quarantined as an orphan, and the judgement
    would then be about the wrong thing.

    ``obsolete`` marks verification points the plan **retired itself** —
    they carry the ``obsolete`` marker and are therefore outside the
    dispatch working set (:meth:`_build_items_from_plan`).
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
                **({"obsolete": True} if vp_id in obsolete else {}),
            }
            for vp_id in vp_ids
        ],
        "criteria": [{"id": "AC-001", "text": "系统可用"}],
    }


def _verdict(
    plan: Dict[str, Any],
    vp_id: str,
    status: str = "PASSED",
    *,
    round_no: int = PREV_ROUND,
    covers: Optional[List[str]] = None,
    head_sha: str = "",
) -> Dict[str, Any]:
    """A schema-shaped verdict, stamped with its round and its scope.

    It also carries the plan's **current definition fingerprint** — the
    executor stamps that on every conclusion it records
    (:meth:`VerificationExecutor._stamp_definition_fingerprint`).  A
    verdict without it cannot prove which definition it was earned
    under, so the resume path treats it as "unknown" and **re-runs** the
    point (the same rule :class:`BaseExecutor` applies).  A fixture
    without it would therefore measure something production never does.

    2026-12-31: it carries the **HEAD of the tree it was judged on** too.
    A conclusion that cannot say which tree it is about is "undecidable",
    and the scope judgement treats that as **invalid** — so a fixture
    without it measures the invalidation path, not the reuse one.
    """
    vp = next(
        (v for v in plan["vps"] if str(v.get("id") or "") == vp_id), None,
    )
    assert vp is not None, f"the plan must define {vp_id!r}"
    return {
        "vp_id": vp_id,
        "status": status,
        "reasons": [f"{status} in round {round_no}"],
        "evidence": {},
        "round": round_no,
        "covers_paths": list(covers if covers is not None else COVERS),
        "definition_fingerprint": definition_fingerprint_for_vp(vp),
        VERDICT_HEAD_SHA_FIELD: head_sha,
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
    """The tree this plan verifies — a **real** git repository.

    2026-12-31: a conclusion has to say which tree it is about, and the
    executor has to be able to read the tree as it stands now.  A fixture
    without a real tree measures the "cannot tell" path (every conclusion
    is invalid → everything re-runs), not the reuse path this file is
    about.
    """
    repo = plan_dir.parents[1] / "project"
    if (repo / ".git").exists():
        return repo
    (repo / "backend" / "verification").mkdir(parents=True)
    (repo / "backend" / "verification" / "module.py").write_text(
        "scoped\n", encoding="utf-8",
    )
    (repo / "backend" / "server.py").write_text("server\n", encoding="utf-8")
    (repo / "backend" / "prompts.py").write_text("prompts\n", encoding="utf-8")
    (repo / "backend" / "other").mkdir(parents=True)
    (repo / "backend" / "other" / "thing.py").write_text(
        "other\n", encoding="utf-8",
    )
    _git(repo, "init", "-q")
    _git(repo, "config", "user.email", "reuse@example.com")
    _git(repo, "config", "user.name", "Reuse Preflight")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", "initial")
    return repo


def _head_sha(plan_dir: Path) -> str:
    """The tree's HEAD right now."""
    return _git(_project_dir(plan_dir), "rev-parse", "HEAD")


def _write_scope(plan_dir: Path, round_no: int, changed: Any = ()) -> None:
    """Record a round's scope (HEAD / previous HEAD / change set).

    The round **before** it is recorded first: the reuse judgement reads
    "the previous round" as the round *instance* right before this one, so
    the previous round's own scope record has to be on disk — otherwise
    there is no previous round to reuse from, and every point re-runs.

    2026-12-31: the HEAD recorded here is the **real** one.  The executor
    asks the tree what it looks like now, and a made-up sha has no common
    ancestor with a real commit — the previous round would be read as
    "another lineage" and nothing would be reusable at all.
    """
    head = _head_sha(plan_dir)
    if round_no > 1:
        record_round_scope(
            plan_dir,
            round_no - 1,
            head_sha=head,
            prev_head_sha=head,
        )
    record_round_scope(
        plan_dir,
        round_no,
        head_sha=head,
        prev_head_sha=head,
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
            # Every conclusion handed over must say which tree it is about:
            # the worker cannot invent one, and a conclusion that cannot
            # say is treated as invalid (2026-12-31).
            stamped = dict(entry)
            if not stamped.get(VERDICT_HEAD_SHA_FIELD):
                stamped[VERDICT_HEAD_SHA_FIELD] = _head_sha(plan_dir)
            repo.append_verdict(PLAN_ID, stamped)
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
        project_dir=_project_dir(plan_dir),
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
        plan_dir, [_verdict(plan, "VP-001", "PASSED", round_no=PREV_ROUND)],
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
        plan_dir, [_verdict(plan, "VP-001", "PASSED", round_no=PREV_ROUND)],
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
        plan_dir, [_verdict(plan, "VP-001", "PASSED", round_no=PREV_ROUND)],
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
        plan_dir, [_verdict(plan, "VP-001", "PASSED", round_no=PREV_ROUND)],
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
        plan_dir, [_verdict(plan, "VP-001", "PASSED", round_no=PREV_ROUND)],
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
        plan_dir, [_verdict(plan, "VP-001", "PASSED", round_no=PREV_ROUND)],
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
            "VP-REUSED": ["backend/other/thing.py"],
            "VP-CHANGED": list(COVERS),
            "VP-FAILED": list(COVERS),
            "VP-NEW": list(COVERS),
            # VP-NO-SCOPE declares no scope at all.
        },
    )
    plan_dir = _plan_dir(tmp_path)
    # The change lands inside ``backend/verification/`` — the scope of
    # VP-CHANGED — but outside the scope.
    _write_scope(plan_dir, CURRENT_ROUND, ("backend/verification/module.py",))
    repo, _context = _worker_repo(
        plan_dir,
        [
            _verdict(plan, "VP-REUSED", "PASSED", round_no=PREV_ROUND,
                     covers=["backend/other/thing.py"]),
            _verdict(plan, "VP-CHANGED", "PASSED", round_no=PREV_ROUND),
            _verdict(plan, "VP-FAILED", "FAILED", round_no=PREV_ROUND),
            _verdict(plan, "VP-NO-SCOPE", "PASSED", round_no=PREV_ROUND, covers=[]),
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


def test_a_change_outside_the_scope_is_reused_not_named_as_a_special_reason(
    tmp_path: Path,
) -> None:
    """A change outside the scope is **reused** — there is no special reason.

    2027-01-02: the "shared surface" reason (``shared_surface``) is gone.  A
    change to ``backend/prompts.py`` is just an ordinary change: the verdict
    is reused when it is outside the point's scope, and re-run when it is
    inside it.
    """
    plan = _plan("VP-001", covers={"VP-001": list(COVERS)})
    plan_dir = _plan_dir(tmp_path)
    _write_scope(plan_dir, CURRENT_ROUND, OUTSIDE_SCOPE_CHANGE)
    repo, _context = _worker_repo(
        plan_dir, [_verdict(plan, "VP-001", "PASSED", round_no=PREV_ROUND)],
    )
    ex = _executor(plan_dir, plan, repo=repo)

    payload = ex._run_reuse_preflight()

    assert _reasons(payload)["VP-001"] == REUSE_REASON_REUSED_FROM_ROUND


def test_a_change_inside_the_scope_is_named_as_changed_intersect(
    tmp_path: Path,
) -> None:
    """A change inside the scope still refuses the conclusion, and says so."""
    plan = _plan("VP-001", covers={"VP-001": list(COVERS)})
    plan_dir = _plan_dir(tmp_path)
    _write_scope(plan_dir, CURRENT_ROUND, ("backend/verification/module.py",))
    repo, _context = _worker_repo(
        plan_dir, [_verdict(plan, "VP-001", "PASSED", round_no=PREV_ROUND)],
    )
    ex = _executor(plan_dir, plan, repo=repo)

    payload = ex._run_reuse_preflight()

    assert _reasons(payload)["VP-001"] == REUSE_REASON_CHANGED_INTERSECT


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
        plan_dir, [_verdict(plan, "VP-001", "PASSED", round_no=PREV_ROUND)],
    )
    ex = _executor(plan_dir, plan, repo=repo)

    payload = ex._run_reuse_preflight()

    assert _reasons(payload)["VP-001"] == REUSE_REASON_NO_ROUND_SCOPE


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
            _verdict(plan, "VP-001", "PASSED", round_no=PREV_ROUND),
            _verdict(plan, "VP-002", "PASSED", round_no=PREV_ROUND),
        ],
    )
    ex = _executor(plan_dir, plan, repo=repo)

    payload = ex._run_reuse_preflight()
    counts = payload["counts"]

    assert counts["total"] == len(payload["decisions"]) == 2
    assert counts["reused"] == len(payload["reused"]) == 2
    assert counts["rerun"] == 0
    assert counts["reused"] + counts["rerun"] == counts["total"]
    # 2026-12-26: 两条都被复用了 → 这一轮**一条都不用派发**。
    assert counts["dispatched"] == 0
    assert counts["already_concluded"] == 0
    assert counts["deferred"] == 0


def test_the_counts_say_what_is_actually_dispatched(tmp_path: Path) -> None:
    """「本轮派发多少条」是它自己的数 —— 不是「没复用多少条」。

    ``rerun`` 回答的是**另一个**问题：「有多少条**没复用**」。它把「本轮
    已经判过、不用再跑」的那些也算进去了 —— 于是把它当「本轮待派发」印
    在卡片上，读的人看见的数与实际派发的数对不上（现场：卡片写着
    「本轮待派发 63 条」，那一轮只派发了 25 条）。

    这里摆出三种命运各一条：复用的（不派发）、本轮**做成**的（不派发）、
    没判过的（**要派发**）。

    2026-12-29：第二条那条的措辞从「判过」改成「**做成**」了 ——
    派发侧只跳过做成的那些（``BaseExecutor._resumable_completed_ids``：
    「skip the green ones, re-run the red ones」），而 ``FAILED`` 在**全新
    一轮**里**要重跑**。

    2026-12-29（恢复同一轮）：那条规则只属于**全新一轮**。**恢复同一轮**
    （同一实例）里本轮**已经有结论**的那些 —— 绿的红的 alike —— 就是这一轮
    的裁决，**不再派发**。那条分界由
    :func:`test_a_point_that_failed_this_round_is_not_dispatched_again`
    （恢复同一轮）与 :func:`test_a_point_that_failed_this_round_is_named_as_a_rerun`
    （全新一轮里的理由）一起钉住。
    """
    plan = _plan(
        "VP-REUSED", "VP-JUDGED", "VP-NEW",
        covers={
            # VP-REUSED 负责另一片 —— 下面的变更碰不到它，所以它能复用。
            "VP-REUSED": ["backend/other/thing.py"],
            "VP-JUDGED": list(COVERS),
            "VP-NEW": list(COVERS),
        },
    )
    plan_dir = _plan_dir(tmp_path)
    _write_scope(plan_dir, CURRENT_ROUND, DISJOINT_CHANGES)
    repo, _context = _worker_repo(
        plan_dir,
        [
            _verdict(plan, "VP-REUSED", "PASSED", round_no=PREV_ROUND,
                     covers=["backend/other/thing.py"]),
            _verdict(plan, "VP-JUDGED", "PASSED", round_no=PREV_ROUND),
            # 本轮已经**做成**（绿的）—— 不派发，也不复用。
            _verdict(plan, "VP-JUDGED", "PASSED", round_no=CURRENT_ROUND),
        ],
    )
    ex = _executor(plan_dir, plan, repo=repo)

    payload = ex._run_reuse_preflight()
    counts = payload["counts"]

    assert counts["total"] == 3
    assert counts["reused"] == 1, (
        f"the point whose scope was not touched must be reused — got "
        f"{counts!r}"
    )
    # 旧字段的含义一个字没改：``rerun`` = **未复用** = total - reused。
    assert counts["rerun"] == counts["total"] - counts["reused"] == 2
    # 真的会被派发的只有 VP-NEW 那一条。
    assert counts["dispatched"] == 1, (
        f"only the point this round never answered may be dispatched — got "
        f"{counts!r}"
    )
    assert counts["dispatched"] < counts["rerun"], (
        f"the dispatched count must be the smaller one — got {counts!r}"
    )
    assert counts["already_concluded"] == (
        counts["total"] - counts["reused"] - counts["dispatched"]
    ) == 1
    assert counts["deferred"] == 0


def test_a_point_that_failed_this_round_is_not_dispatched_again(
    tmp_path: Path,
) -> None:
    """本轮**判过但没过**的那条 —— **不再派发**：它是这一轮的裁决。

    2026-12-29（现场）：一轮验证被 :8000 重启打断，恢复后（**同一实例**）
    把它自己已经判过的那几条又派了一遍 —— 4 条 ``FAILED`` + 1 条
    ``UNKNOWN``。VP 的代码与验收口径一个字没动，重跑出来的结论一模一样。

    所以本轮**已经有结论**的那些 —— 绿的红的一样 —— 就是**这一轮**的裁决
    （:meth:`VerificationExecutor._current_round_conclusions`）。派发侧与
    预判侧用**同一份**口径（:func:`vps_requiring_dispatch`）：本轮有没有
    结论。

    理由词表一个字没动：没过的那条仍然带 ``not_passed_this_round`` ——
    那个词说的是**结论本身**（本轮判过，没过），不是「它会不会再跑」。
    """
    plan = _plan(
        "VP-FAILED", "VP-PASSED", "VP-NEW",
        covers={
            "VP-FAILED": list(COVERS),
            "VP-PASSED": list(COVERS),
            "VP-NEW": list(COVERS),
        },
    )
    plan_dir = _plan_dir(tmp_path)
    _write_scope(plan_dir, CURRENT_ROUND, DISJOINT_CHANGES)
    repo, _context = _worker_repo(
        plan_dir,
        [
            _verdict(plan, "VP-FAILED", "FAILED", round_no=CURRENT_ROUND),
            _verdict(plan, "VP-PASSED", "PASSED", round_no=CURRENT_ROUND),
        ],
    )
    ex = _executor(plan_dir, plan, repo=repo)

    payload = ex._run_reuse_preflight()
    counts = payload["counts"]
    reasons = _reasons(payload)

    assert counts["total"] == 3
    # VP-FAILED（本轮判过，没过）+ VP-PASSED（本轮做成）—— 两条都是这一轮
    # 自己的裁决，不派发；VP-NEW 没判过，要派发。
    assert counts["dispatched"] == 1, (
        f"a point this round already answered is not asked again — got "
        f"{counts!r}"
    )
    assert counts["already_concluded"] == 2, (
        f"both verdicts this round already has are its own — got {counts!r}"
    )
    assert (
        counts["reused"] + counts["dispatched"] + counts["already_concluded"]
        + counts["deferred"]
        == counts["total"]
    ), f"the five numbers must describe one set — got {counts!r}"

    # 理由也得跟着事实走：没过的那条**不能说**成「已经答过」——
    # 说成那样，读的人以为它做成了。
    assert reasons["VP-FAILED"] == REUSE_REASON_NOT_PASSED_THIS_ROUND, (
        f"a point that failed this round is named as not passed — got "
        f"{reasons!r}"
    )
    assert reasons["VP-FAILED"] != REUSE_REASON_ALREADY_CONCLUDED
    assert reasons["VP-PASSED"] == REUSE_REASON_ALREADY_CONCLUDED, (
        f"a point this round finished is named as concluded — got {reasons!r}"
    )


def test_a_point_that_failed_this_round_is_named_as_a_rerun(
    tmp_path: Path,
) -> None:
    """本轮**判过但没过**的那条 —— 理由是「没通过」，不是「已经答过」。

    2026-12-29：``already_concluded_this_round`` 这个词原来覆盖的是「本轮
    有**结论**」。而结论不等于做成：``FAILED`` / ``UNKNOWN`` / ``BLOCKED``
    都**没做成**。说成「已经答过」就是在说一件没有发生过的事 —— 读的人以为
    那条验证点做成了。

    那个理由词说的是**结论本身**（「本轮判过，没过」），不是「它会不会再跑」
    —— 会不会再跑由派发侧那份口径说（**全新一轮**里要重跑，**恢复同一轮**
    里不重跑）。
    """
    plan = _plan("VP-001", covers={"VP-001": list(COVERS)})
    plan_dir = _plan_dir(tmp_path)
    _write_scope(plan_dir, CURRENT_ROUND, DISJOINT_CHANGES)
    repo, _context = _worker_repo(
        plan_dir,
        [
            _verdict(plan, "VP-001", "PASSED", round_no=PREV_ROUND),
            _verdict(plan, "VP-001", "FAILED", round_no=CURRENT_ROUND),
        ],
    )
    ex = _executor(plan_dir, plan, repo=repo)

    payload = ex._run_reuse_preflight()

    assert _reasons(payload)["VP-001"] == REUSE_REASON_NOT_PASSED_THIS_ROUND
    assert _reasons(payload)["VP-001"] != REUSE_REASON_ALREADY_CONCLUDED, (
        "a point that failed this round did not succeed — it must not be "
        "named as already concluded"
    )


def test_a_point_this_round_finished_is_named_as_concluded(
    tmp_path: Path,
) -> None:
    """本轮**做成**的那条 —— 不重跑，理由是「已经答过」。

    这是 :func:`test_a_point_that_failed_this_round_is_not_dispatched_again`
    的另一半：``PASSED`` 与 ``FAILED`` 走的是两条路。
    """
    plan = _plan("VP-001", covers={"VP-001": list(COVERS)})
    plan_dir = _plan_dir(tmp_path)
    _write_scope(plan_dir, CURRENT_ROUND, DISJOINT_CHANGES)
    repo, _context = _worker_repo(
        plan_dir,
        [
            _verdict(plan, "VP-001", "PASSED", round_no=PREV_ROUND),
            _verdict(plan, "VP-001", "PASSED", round_no=CURRENT_ROUND),
        ],
    )
    ex = _executor(plan_dir, plan, repo=repo)

    payload = ex._run_reuse_preflight()

    assert _reasons(payload)["VP-001"] == REUSE_REASON_ALREADY_CONCLUDED


def test_a_retired_point_is_neither_judged_nor_counted(tmp_path: Path) -> None:
    """计划自己作废的验证点不在工作集里 —— 既不被**判**，也不被**数**。

    2026-12-26：复用判断原先遍历的是 ``_plan_vps()``（**含**计划自己作废的
    验证点），于是 ``counts.dispatched`` 比真实派发数多一条 —— 现场那个
    64 条的计划里 ``VP-RETIRED``（真实的计划里那条叫 ``VP-023``）带着
    ``obsolete``。工作集只有一份：:meth:`_build_items_from_plan`。
    """
    plan = _plan(
        "VP-REUSED", "VP-JUDGED", "VP-NEW", "VP-RETIRED",
        covers={
            "VP-REUSED": ["backend/other/thing.py"],
            "VP-JUDGED": list(COVERS),
            "VP-NEW": list(COVERS),
            "VP-RETIRED": list(COVERS),
        },
        obsolete=("VP-RETIRED",),
    )
    plan_dir = _plan_dir(tmp_path)
    _write_scope(plan_dir, CURRENT_ROUND, DISJOINT_CHANGES)
    repo, _context = _worker_repo(
        plan_dir,
        [
            _verdict(plan, "VP-REUSED", "PASSED", round_no=PREV_ROUND,
                     covers=["backend/other/thing.py"]),
            _verdict(plan, "VP-JUDGED", "PASSED", round_no=PREV_ROUND),
            _verdict(plan, "VP-JUDGED", "FAILED", round_no=CURRENT_ROUND),
        ],
    )
    ex = _executor(plan_dir, plan, repo=repo)

    payload = ex._run_reuse_preflight()
    counts = payload["counts"]

    judged = [entry["vp_id"] for entry in payload["decisions"]]
    assert "VP-RETIRED" not in judged, (
        f"a retired point must not be judged — got {judged!r}"
    )
    assert counts["total"] == 3, (
        f"a retired point is outside the working set — got {counts!r}"
    )
    assert counts["reused"] == 1
    # 2026-12-29：VP-JUDGED 本轮**FAILED** —— 它是**这一轮**自己的裁决，
    # 不派发；VP-NEW 没判过，要派发。
    assert counts["dispatched"] == 1, (
        f"the point this round already judged is not asked again, and the "
        f"one this round never answered is — got {counts!r}"
    )
    assert counts["already_concluded"] == 1
    assert counts["deferred"] == 0
    assert (
        counts["reused"] + counts["dispatched"] + counts["already_concluded"]
        + counts["deferred"]
        == counts["total"]
    ), f"the five numbers must describe one set — got {counts!r}"

    # 「真的会被派发」不能是一个近似说法 —— 它就是**派发集本身**：执行器
    # 续跑时算出来的那一份（``BaseExecutor.run`` 的 pending：工作集减去
    # 「可以跳过」的那些）。
    #
    # 2026-12-29：这里比的是执行器自己的续跑过滤（**不是**
    # ``_dispatch_required_ids`` —— 那是「一条结论都没有」的那份）。
    ex._rebuild_dispatch_set(set(payload["reused"]))
    items = ex._build_items_from_plan()
    resumable = ex._resumable_completed_ids(items)
    pending_ids = {
        ex._derive_item_id(item) for item in items
        if ex._derive_item_id(item) not in resumable
    }
    # 复用的那几条在生产里由「复用播种」写成本轮的结论，续跑时于是跳过
    # 它们；这个夹具没有播种，所以它们还在 pending 里 —— 减掉它们，两边
    # 说的就是同一个集合。
    dispatched_ids = pending_ids - set(payload["reused"])
    # VP-JUDGED 本轮**判过**（FAILED）—— 它是这一轮自己的裁决，不派发；
    # VP-NEW 没判过，要派发。
    assert dispatched_ids == {"VP-NEW"}, (
        f"the dispatched count must be the dispatch set itself — got "
        f"{sorted(pending_ids)!r} vs {counts!r}"
    )
    assert counts["dispatched"] == len(dispatched_ids), (
        f"the dispatched count must be the dispatch set itself — got "
        f"{sorted(dispatched_ids)!r} vs {counts!r}"
    )
    assert "VP-RETIRED" not in ex._dispatch_required_ids
    assert "VP-RETIRED" not in pending_ids


@pytest.mark.asyncio
async def test_the_dispatched_count_is_what_the_round_really_dispatched(
    tmp_path: Path,
) -> None:
    """从**生产入口**进去：卡片上那个「本轮派发 N 条」就是这一轮真跑了 N 条。

    派发一条一条数 —— runner 被叫了几次，就是真的派发了几条。判断里的
    ``dispatched`` 必须等于它，不能多也不能少；而计划自己作废的那条，
    **根本不会被派发**。

    夹具的裁决带上了**定义指纹**：生产里的裁决都带（执行器盖的戳），而
    续跑路径对「没有指纹」的旧格式裁决一律重跑 —— 那会让这一轮跑得比
    ``dispatched`` 多，却与复用判断无关。
    """
    plan = _plan(
        "VP-REUSED", "VP-JUDGED", "VP-NEW", "VP-RETIRED",
        covers={
            "VP-REUSED": ["backend/other/thing.py"],
            "VP-JUDGED": list(COVERS),
            "VP-NEW": list(COVERS),
            "VP-RETIRED": list(COVERS),
        },
        obsolete=("VP-RETIRED",),
    )
    plan_dir = _plan_dir(tmp_path)
    _write_scope(plan_dir, CURRENT_ROUND, DISJOINT_CHANGES)
    repo, _context = _worker_repo(
        plan_dir,
        [
            _verdict(plan, "VP-REUSED", "PASSED", round_no=PREV_ROUND,
                     covers=["backend/other/thing.py"]),
            _verdict(plan, "VP-JUDGED", "PASSED", round_no=PREV_ROUND),
            # 本轮已经**答过**（绿的）—— 不派发，也不复用。
            _verdict(plan, "VP-JUDGED", "PASSED", round_no=CURRENT_ROUND),
        ],
    )

    dispatched: List[str] = []

    async def _watched_runner(vp: Dict[str, Any]) -> Dict[str, Any]:
        dispatched.append(str(vp.get("id") or ""))
        return {"status": "PASSED", "reasons": ["ok"], "evidence": {}}

    ex = VerificationExecutor(
        verification_plan=plan,
        plan_id=PLAN_ID,
        plan_dir=plan_dir,
        project_dir=_project_dir(plan_dir),
        sub_agent_runner=_watched_runner,
        verif_repo=repo,
        round_no=CURRENT_ROUND,
    )

    await ex.run()

    counts = ex.reuse_judgement["counts"]
    assert dispatched == ["VP-NEW"], (
        f"only the unanswered point may be dispatched — got {dispatched!r}"
    )
    assert "VP-RETIRED" not in dispatched
    assert counts["dispatched"] == len(dispatched) == 1, (
        f"the dispatched count must be what the round dispatched — got "
        f"{counts!r} vs {dispatched!r}"
    )
    assert counts["dispatched"] == len(ex._dispatch_required_ids)
    assert counts["total"] == 3
    assert counts["deferred"] == 0
    assert (
        counts["reused"] + counts["dispatched"] + counts["already_concluded"]
        + counts["deferred"]
        == counts["total"]
    )


def test_a_deferred_point_is_named_as_deferred_not_as_concluded(
    tmp_path: Path,
) -> None:
    """本轮只有一条 DEFERRED —— 那不是「已经答过」，也不是「这一轮要跑」。

    ``DEFERRED`` 不算结论（:func:`is_round_conclusion`），所以旧口径把它算成
    「要派发」（:func:`vps_requiring_dispatch` 只认结论）。把它说成
    ``already_concluded_this_round`` 就是在说一件没发生过的事 —— 而且卡片上
    的派发数会与实际对不上。

    2026-12-29：它**也不是**「这一轮要跑」。``DEFERRED`` 说的是「这一轮还
    没跑」（上游的关卡挡着，等前提消失才在下一轮真跑），所以它单列成
    ``deferred`` 那一格 —— 现场那一轮预判「派发 4 条」，而那 4 条一条都
    没跑（轮次日志里是另外 5 条 ``vp_start``）。
    """
    plan = _plan(
        "VP-DEFERRED", "VP-NEW",
        covers={"VP-DEFERRED": list(COVERS), "VP-NEW": list(COVERS)},
    )
    plan_dir = _plan_dir(tmp_path)
    _write_scope(plan_dir, CURRENT_ROUND, DISJOINT_CHANGES)
    repo, _context = _worker_repo(
        plan_dir,
        [_verdict(plan, "VP-DEFERRED", "DEFERRED", round_no=CURRENT_ROUND)],
    )
    ex = _executor(plan_dir, plan, repo=repo)

    payload = ex._run_reuse_preflight()
    counts = payload["counts"]

    assert _reasons(payload)["VP-DEFERRED"] == REUSE_REASON_DEFERRED_THIS_ROUND, (
        f"a deferred point must say so — got {_reasons(payload)!r}"
    )
    assert _reasons(payload)["VP-DEFERRED"] != REUSE_REASON_ALREADY_CONCLUDED
    # 它这一轮**没跑** —— 所以它不在派发数里，单列成「延后」。
    assert counts["dispatched"] == 1, (
        f"a deferred point does not run this round — it waits for its "
        f"blocker — got {counts!r}"
    )
    assert counts["deferred"] == 1, (
        f"a deferred point must be counted as deferred — got {counts!r}"
    )
    assert counts["already_concluded"] == 0
    assert counts["rerun"] == counts["total"] - counts["reused"] == 2
    assert (
        counts["reused"] + counts["dispatched"] + counts["already_concluded"]
        + counts["deferred"]
        == counts["total"]
    ), f"the five numbers must describe one set — got {counts!r}"


def test_the_predicted_dispatch_set_is_the_set_that_runs(
    tmp_path: Path,
) -> None:
    """预判的派发集 = 真的跑了的那几条 —— 一个不多一个不少。

    2026-12-29 的现场（129 条验证点）：预判说「派发 4 条」，轮次日志里却是
    另一批 5 条的 ``vp_start``，两批**完全不重叠** —— 预判的那 4 条被上游的
    关卡挡着，一条都没跑；真跑的 5 条预判却说它们「已经答过」。

    四种命运各摆一条，这里钉住它们的去处：

    * 做成（``PASSED``）—— 不派发；
    * 没做成（``FAILED``）—— 本轮**已经判过**，它是这一轮的裁决，不派发
      （**全新一轮**里它要重跑 —— 见
      ``tests/unit/verification/test_resumed_round_keeps_its_own_verdicts.py``）；
    * 延后（``DEFERRED``）—— 这一轮**没跑**，单列（「延后」）；
    * 没判过 —— 算派发。
    """
    plan = _plan(
        "VP-DONE", "VP-FAILED", "VP-DEFERRED", "VP-NEW",
        covers={
            "VP-DONE": list(COVERS),
            "VP-FAILED": list(COVERS),
            "VP-DEFERRED": list(COVERS),
            "VP-NEW": list(COVERS),
        },
    )
    plan_dir = _plan_dir(tmp_path)
    _write_scope(plan_dir, CURRENT_ROUND, DISJOINT_CHANGES)
    repo, _context = _worker_repo(
        plan_dir,
        [
            _verdict(plan, "VP-DONE", "PASSED", round_no=CURRENT_ROUND),
            _verdict(plan, "VP-FAILED", "FAILED", round_no=CURRENT_ROUND),
            _verdict(plan, "VP-DEFERRED", "DEFERRED", round_no=CURRENT_ROUND),
        ],
    )
    ex = _executor(plan_dir, plan, repo=repo)

    payload = ex._run_reuse_preflight()
    counts = payload["counts"]
    reasons = _reasons(payload)

    assert counts["total"] == 4
    assert counts["reused"] == 0
    # 真跑的就是这一条：没判过的那条。
    assert counts["dispatched"] == 1, (
        f"the predicted dispatch set must be the set that runs — got {counts!r}"
    )
    assert counts["already_concluded"] == 2, (
        f"the two points this round already answered are its own — got "
        f"{counts!r}"
    )
    assert counts["deferred"] == 1, (
        f"the deferred point is its own number — got {counts!r}"
    )
    assert (
        counts["reused"] + counts["dispatched"] + counts["already_concluded"]
        + counts["deferred"]
        == counts["total"]
    ), f"the five numbers must describe one set — got {counts!r}"

    # 理由也得跟去处一致 —— 读的人照着理由就知道它跑没跑。
    assert reasons["VP-DONE"] == REUSE_REASON_ALREADY_CONCLUDED
    assert reasons["VP-FAILED"] == REUSE_REASON_NOT_PASSED_THIS_ROUND
    assert reasons["VP-DEFERRED"] == REUSE_REASON_DEFERRED_THIS_ROUND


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
        plan_dir, [_verdict(plan, "VP-001", "PASSED", round_no=PREV_ROUND)],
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
        plan_dir, [_verdict(plan, "VP-001", "PASSED", round_no=PREV_ROUND)],
    )

    order: List[str] = []

    async def _watched_runner(vp: Dict[str, Any]) -> Dict[str, Any]:
        order.append("dispatch")
        return {"status": "PASSED", "reasons": ["ok"], "evidence": {}}

    ex = VerificationExecutor(
        verification_plan=plan,
        plan_id=PLAN_ID,
        plan_dir=plan_dir,
        project_dir=_project_dir(plan_dir),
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
