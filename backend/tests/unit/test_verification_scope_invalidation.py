"""范围失效：一条本轮已有的结论，在树变了之后还算不算数。

背景（2026-12-30 的现场）
------------------------
``repair-150`` 改了 ``backend/verification_checkpoint.py`` —— 那正是
VP-015/025/077 的 ``covers_paths``。但 round 1 实例 22 里的旧 ``FAILED``
被**原样复用**（``reuse_preflight_judged``: already_concluded=132 /
dispatched=0），于是修复之后那三条一次都没重跑。

原因：「本轮自己已经得出的结论」那条判断只按**实例桶里有没有** + **定义
指纹对不对得上**回答，而那两条都答不出**树变没变**。

本文件钉住的四件事
------------------
1. **改到范围** → 失效 → **真的重跑**（不是换个理由词而已）；
2. **没改到范围** → 不失效 → 继续复用（**哪怕它是 FAILED**）；
3. **同一棵树** → 不失效 → 继续复用；
4. **答不出来**（读不到现在的 HEAD / 读不到变更集 / 结论没带 ``head_sha``）
   → 失效 → 重跑（安全的一侧）。

钉住它们的**理由**：失效判据只有一份，四条口径（``_current_round_entries``
/ ``_current_round_conclusions`` / ``_dispatch_skip_ids`` / ``_reuse_decision``）
必须给出**同一个**答案 —— 否则预判的派发集与真的派发集又对不上。

**负控**：``test_executor_reuse_preflight.py`` 钉的是复用**理由词**，
``test_executor_reuse_vloop_fixes.py`` 钉的是复用**行为**；本文件钉的是
「范围失效」这条新判据本身。

**为什么这个文件要一个真的 git 仓库**：``head_sha`` 与变更集都是**真的
git 事实**。一个假 sha 的仓库量的是「框架怎么读一个不存在的 commit」，不是
「框架怎么判断一条结论还成不成立」。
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
    REUSE_REASON_NOT_PASSED_THIS_ROUND,
    REUSE_REASON_SCOPE_INVALIDATED,
    VERDICT_HEAD_SHA_FIELD,
    VERDICT_TOUCHED_PATHS_FIELD,
    VerificationExecutor,
    definition_fingerprint_for_vp,
)
from verification_round_scope import (  # noqa: E402
    load_round_instances,
    record_round_scope,
)

pytestmark = pytest.mark.unit

#: The plan this file judges.  Not a date-shaped id: the privacy scan
#: rejects those in new files.
PLAN_ID = "scope-invalidation-plan"

#: The current round and the round before it.
CURRENT_ROUND = 2
PREV_ROUND = 1

#: The scope the conclusion is responsible for.
COVERS = ("backend/verification_checkpoint.py",)

#: A file that is **not** in the scope.
OUTSIDE = "backend/other.py"


# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------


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


@pytest.fixture
def project(tmp_path: Path) -> Path:
    """A **real** git repository — HEAD and the change set must be real."""
    repo = tmp_path / "project"
    (repo / "backend").mkdir(parents=True)
    (repo / "backend" / "verification_checkpoint.py").write_text(
        "checkpoint = 1\n", encoding="utf-8",
    )
    (repo / "backend" / "other.py").write_text("other = 1\n", encoding="utf-8")
    _git(repo, "init", "-q")
    _git(repo, "config", "user.email", "scope@example.com")
    _git(repo, "config", "user.name", "Scope Invalidation")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", "initial")
    return repo


def _plan(
    *vp_ids: str,
    covers: Optional[Dict[str, List[str]]] = None,
) -> Dict[str, Any]:
    """A plan with the given verification points."""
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


def _plan_dir(tmp_path: Path) -> Path:
    plan_dir = tmp_path / "plans" / PLAN_ID
    plan_dir.mkdir(parents=True, exist_ok=True)
    return plan_dir


def _verdict(
    plan: Dict[str, Any],
    vp_id: str,
    status: str = "FAILED",
    *,
    round_no: int = CURRENT_ROUND,
    covers: Optional[List[str]] = None,
    head_sha: str = "",
) -> Dict[str, Any]:
    """A verdict stamped with its round, its scope and **the tree it saw**.

    It carries the plan's **current definition fingerprint** (the executor
    stamps that on every conclusion it records) and — since 2026-12-31 — the
    **HEAD of the tree it was judged on**.  A fixture without the head sha
    cannot prove which tree it is about, so the resume path treats it as
    "unknown" and re-runs the point: a fixture without it would measure
    something production never does.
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


def _write_scope(plan_dir: Path, head_sha: str) -> None:
    """Record both rounds' scope — with the **real** commit.

    The previous round is recorded first: the reuse judgement reads "the
    previous round" as the round *instance* right before this one, so the
    previous round's own scope record has to be on disk.
    """
    record_round_scope(
        plan_dir,
        PREV_ROUND,
        head_sha=head_sha,
        prev_head_sha=head_sha,
    )
    record_round_scope(
        plan_dir,
        CURRENT_ROUND,
        head_sha=head_sha,
        prev_head_sha=head_sha,
    )


def _current_instance(plan_dir: Path, round_no: int = CURRENT_ROUND) -> int:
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
    """The worker-side repository — through the **real** handover."""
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
        verification_worker.ENV_TOKEN: "token-scope-invalidation",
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
    project_dir: Path,
    repo: Optional[Any] = None,
    round_no: Optional[int] = CURRENT_ROUND,
) -> VerificationExecutor:
    return VerificationExecutor(
        verification_plan=plan,
        plan_id=PLAN_ID,
        plan_dir=plan_dir,
        project_dir=project_dir,
        sub_agent_runner=_runner,
        verif_repo=repo,
        round_no=round_no,
    )


def _reasons(payload: Dict[str, Any]) -> Dict[str, str]:
    """``vp_id`` → reason."""
    return {
        str(entry.get("vp_id")): str(entry.get("reason"))
        for entry in payload.get("decisions") or []
    }


def _commit(repo: Path, relative: str, content: str) -> str:
    """Change a file and commit it — the tree moves."""
    target = repo / relative
    target.write_text(content, encoding="utf-8")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", f"touch {relative}")
    return _git(repo, "rev-parse", "HEAD")


# ---------------------------------------------------------------------------
# 1. 改到范围 → 失效 → 真的重跑
# ---------------------------------------------------------------------------


def test_a_change_inside_the_scope_invalidates_the_conclusion(
    tmp_path: Path, project: Path,
) -> None:
    """The file the point is responsible for changed → the conclusion is void.

    This is the 2026-12-30 incident: the repair touched
    ``backend/verification_checkpoint.py`` (the point's own scope) and the
    old FAILED was reused as-is, so the fixed code was never verified.
    """
    plan = _plan("VP-001", covers={"VP-001": list(COVERS)})
    plan_dir = _plan_dir(tmp_path)
    head = _git(project, "rev-parse", "HEAD")
    _write_scope(plan_dir, head)
    repo, _context = _worker_repo(
        plan_dir, [_verdict(plan, "VP-001", "FAILED", head_sha=head)],
    )
    ex = _executor(plan_dir, plan, project, repo=repo)

    _commit(project, COVERS[0], "checkpoint = 2\n")

    payload = ex._run_reuse_preflight()

    assert _reasons(payload)["VP-001"] == REUSE_REASON_SCOPE_INVALIDATED, (
        "a conclusion about a tree that has changed under it must say so"
    )
    assert "VP-001" not in ex._dispatch_skip_ids(), (
        "the invalidated conclusion must not skip the dispatch — it has to "
        "really run again"
    )
    assert payload["counts"]["dispatched"] == 1, (
        f"the invalidated point must be dispatched again: {payload['counts']!r}"
    )


def test_an_invalidated_point_is_not_reported_as_already_concluded(
    tmp_path: Path, project: Path,
) -> None:
    """The reason word must not still say "this round already answered it".

    The old word is a **claim about the conclusion**: "this round judged it".
    After the tree moved under it, that claim is false — the round judged a
    *different* tree.
    """
    plan = _plan("VP-001", covers={"VP-001": list(COVERS)})
    plan_dir = _plan_dir(tmp_path)
    head = _git(project, "rev-parse", "HEAD")
    _write_scope(plan_dir, head)
    repo, _context = _worker_repo(
        plan_dir, [_verdict(plan, "VP-001", "FAILED", head_sha=head)],
    )
    ex = _executor(plan_dir, plan, project, repo=repo)

    _commit(project, COVERS[0], "checkpoint = 3\n")

    payload = ex._run_reuse_preflight()
    reason = _reasons(payload)["VP-001"]

    assert reason != REUSE_REASON_ALREADY_CONCLUDED
    assert reason != REUSE_REASON_NOT_PASSED_THIS_ROUND


# ---------------------------------------------------------------------------
# 2. 没改到范围 → 不失效 → 继续复用（哪怕它是 FAILED）
# ---------------------------------------------------------------------------


def test_a_change_outside_the_scope_keeps_the_conclusion(
    tmp_path: Path, project: Path,
) -> None:
    """The tree moved, but **not** where the point is responsible.

    Re-running it would buy nothing: the point's own code did not change.
    So the old FAILED stands — it is still the answer to "does this point
    pass?".
    """
    plan = _plan("VP-001", covers={"VP-001": list(COVERS)})
    plan_dir = _plan_dir(tmp_path)
    head = _git(project, "rev-parse", "HEAD")
    _write_scope(plan_dir, head)
    repo, _context = _worker_repo(
        plan_dir, [_verdict(plan, "VP-001", "FAILED", head_sha=head)],
    )
    ex = _executor(plan_dir, plan, project, repo=repo)

    _commit(project, OUTSIDE, "other = 2\n")

    payload = ex._run_reuse_preflight()

    assert _reasons(payload)["VP-001"] == REUSE_REASON_NOT_PASSED_THIS_ROUND, (
        "a FAILED conclusion that is still in scope keeps standing — the "
        "repair did not touch the point's own code"
    )
    assert "VP-001" in ex._dispatch_skip_ids(), (
        "the point must not be dispatched again — nothing it is about changed"
    )
    assert payload["counts"]["dispatched"] == 0, (
        f"nothing must be dispatched: {payload['counts']!r}"
    )


def test_a_conclusion_that_names_a_file_in_its_evidence_is_about_that_file(
    tmp_path: Path, project: Path,
) -> None:
    """The scope is the declared paths **plus** the files the evidence names.

    A point that declares no scope but whose evidence names the file it read
    is about that file — and a change to it invalidates the conclusion.
    """
    plan = _plan("VP-001", covers={"VP-001": []})
    plan_dir = _plan_dir(tmp_path)
    head = _git(project, "rev-parse", "HEAD")
    _write_scope(plan_dir, head)
    verdict = _verdict(plan, "VP-001", "FAILED", covers=[], head_sha=head)
    verdict["evidence"] = {
        "text": f"the run failed inside {COVERS[0]} (see the trace)",
    }
    repo, _context = _worker_repo(plan_dir, [verdict])
    ex = _executor(plan_dir, plan, project, repo=repo)

    _commit(project, COVERS[0], "checkpoint = 4\n")

    payload = ex._run_reuse_preflight()

    assert _reasons(payload)["VP-001"] == REUSE_REASON_SCOPE_INVALIDATED, (
        "the evidence named the file — a change to it invalidates the "
        "conclusion even though the point declared no scope"
    )


# ---------------------------------------------------------------------------
# 3. 同一棵树 → 不失效 → 继续复用
# ---------------------------------------------------------------------------


def test_the_same_tree_keeps_the_conclusion(tmp_path: Path, project: Path) -> None:
    """Nothing moved → the conclusion still stands."""
    plan = _plan("VP-001", covers={"VP-001": list(COVERS)})
    plan_dir = _plan_dir(tmp_path)
    head = _git(project, "rev-parse", "HEAD")
    _write_scope(plan_dir, head)
    repo, _context = _worker_repo(
        plan_dir, [_verdict(plan, "VP-001", "FAILED", head_sha=head)],
    )
    ex = _executor(plan_dir, plan, project, repo=repo)

    payload = ex._run_reuse_preflight()

    assert _reasons(payload)["VP-001"] == REUSE_REASON_NOT_PASSED_THIS_ROUND
    assert "VP-001" in ex._dispatch_skip_ids()
    assert payload["counts"]["dispatched"] == 0, (
        f"nothing must be dispatched: {payload['counts']!r}"
    )


# ---------------------------------------------------------------------------
# 4. 答不出来 → 失效 → 重跑（安全的一侧）
# ---------------------------------------------------------------------------


def test_a_conclusion_without_a_head_is_invalidated(
    tmp_path: Path, project: Path,
) -> None:
    """Old data carries no ``head_sha`` → "cannot tell" → re-run.

    The safe side: a conclusion that cannot say which tree it is about is
    not allowed to stand in for this round's answer.
    """
    plan = _plan("VP-001", covers={"VP-001": list(COVERS)})
    plan_dir = _plan_dir(tmp_path)
    head = _git(project, "rev-parse", "HEAD")
    _write_scope(plan_dir, head)
    repo, _context = _worker_repo(
        plan_dir, [_verdict(plan, "VP-001", "FAILED", head_sha="")],
    )
    ex = _executor(plan_dir, plan, project, repo=repo)

    payload = ex._run_reuse_preflight()

    assert _reasons(payload)["VP-001"] == REUSE_REASON_SCOPE_INVALIDATED
    assert "VP-001" not in ex._dispatch_skip_ids()
    assert payload["counts"]["dispatched"] == 1


def test_an_unreadable_tree_invalidates_the_conclusion(
    tmp_path: Path, project: Path,
) -> None:
    """No project root → the current HEAD cannot be read → re-run."""
    plan = _plan("VP-001", covers={"VP-001": list(COVERS)})
    plan_dir = _plan_dir(tmp_path)
    head = _git(project, "rev-parse", "HEAD")
    _write_scope(plan_dir, head)
    repo, _context = _worker_repo(
        plan_dir, [_verdict(plan, "VP-001", "FAILED", head_sha=head)],
    )
    # No ``project_dir``: the executor cannot ask the tree anything.
    ex = _executor(plan_dir, plan, tmp_path, repo=repo)

    payload = ex._run_reuse_preflight()

    assert _reasons(payload)["VP-001"] == REUSE_REASON_SCOPE_INVALIDATED
    assert payload["counts"]["dispatched"] == 1


# ---------------------------------------------------------------------------
# 5. 写侧：结论带着「它是在哪棵树上判出来的」
# ---------------------------------------------------------------------------


def test_a_recorded_conclusion_carries_the_tree_it_was_judged_on(
    tmp_path: Path, project: Path,
) -> None:
    """The write side stamps the HEAD — otherwise the read side cannot judge."""
    plan = _plan("VP-001", covers={"VP-001": list(COVERS)})
    plan_dir = _plan_dir(tmp_path)
    head = _git(project, "rev-parse", "HEAD")
    _write_scope(plan_dir, head)
    repo, _context = _worker_repo(plan_dir, [])
    ex = _executor(plan_dir, plan, project, repo=repo)

    ex.record_verdict(
        "VP-001",
        {
            "status": "FAILED",
            "reasons": ["boom"],
            "evidence": {"text": f"it failed inside {COVERS[0]}"},
            "actual_result": "boom",
        },
    )

    stored = ex._verdicts.get("VP-001") or {}
    assert stored.get(VERDICT_HEAD_SHA_FIELD) == head, (
        "the conclusion must say which tree it was judged on"
    )
    assert COVERS[0] in (stored.get(VERDICT_TOUCHED_PATHS_FIELD) or []), (
        "the files the evidence names must be structured on the conclusion"
    )
