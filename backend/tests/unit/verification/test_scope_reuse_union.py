"""The reuse scope is **the declared scope ∪ the scope the evidence names**.

2027-01-02 (C2-③)
-----------------
The reuse judgement used to read the **declared** scope only
(``covers_paths``), while the "is this conclusion still valid?" judgement
read the **union** (declared ∪ the paths the evidence names).  Two readings
of "which slice of the repository is this conclusion about" -- so the two
answers could disagree.

Owner's rule (one sentence, one scope):

    reuse when the changed files do not intersect
    (my ``covers_paths`` ∪ my ``evidence`` paths)

So this file pins the **union** reading, and it pins it **through the
executor's own entry points** -- :meth:`_run_reuse_preflight` (the preflight
stage the executor runs before dispatching anything) and
:meth:`_seed_reused_verdicts_for_current_round` (the seeding the executor
does when a round starts).  A test that only calls a predicate would not
show that the executor reads that predicate.

Also pinned here (C2-②): a **directory** is a valid scope.  It matches
itself plus everything below it, and it is no longer refused.

Test command::

    cd backend && python3 -m pytest tests/unit/verification/test_scope_reuse_union.py -v
"""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

import pytest

_BACKEND_DIR = Path(__file__).resolve().parents[3]
_REPO_ROOT = _BACKEND_DIR.parent
for _entry in (_BACKEND_DIR, _REPO_ROOT):
    if str(_entry) not in sys.path:
        sys.path.insert(0, str(_entry))

from verification_agent import (  # noqa: E402
    VerificationAgent,
    _attach_covers_paths,
    _authored_covers_paths,
)
from verification_executor import (  # noqa: E402
    REUSE_REASON_CHANGED_INTERSECT,
    REUSE_REASON_REUSED_FROM_ROUND,
    VerificationExecutor,
    definition_fingerprint_for_vp,
)
from verification_round_scope import (  # noqa: E402
    MAX_EXPANDED_FILES_PER_ENTRY,
    expand_covers_to_files,
    record_round_scope,
)
from verification_scope_fingerprint import (  # noqa: E402
    SCOPE_DIGESTS_FIELD,
    scope_digests,
)

pytestmark = pytest.mark.unit

#: The plan this file judges.
PLAN_ID = "scope-reuse-union"

#: The round this file runs, and the one before it.  They must differ:
#: a repeated round number rewrites the same instance record instead of
#: opening a new one, and then there is no "previous round" to read.
CURRENT_ROUND = 2
PREV_ROUND = 1

#: The **declared** scope of the previous round's conclusion.  It does not
#: mention ``backend/foo.py`` -- that file is named by the **evidence**.
DECLARED_COVERS = ("backend/other.py",)

#: The file the previous round's evidence names.
EVIDENCE_FILE = "backend/foo.py"

#: A file that belongs to nothing: a change to it touches no scope at all.
QUIET_FILE = "backend/quiet.py"


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _git(repo: Path, *args: str) -> str:
    out = subprocess.run(
        ["git", *args],
        cwd=str(repo),
        capture_output=True,
        text=True,
        check=True,
    )
    return out.stdout.strip()


def _product_repo(tmp_path: Path, changed_path: str) -> Tuple[Path, str, str]:
    """A real git tree — the live change set is computed against it.

    The base commit holds every file the scopes name; the second commit
    changes exactly one file, and that file is what the change set will be.
    """
    repo = tmp_path / "product"
    repo.mkdir()
    _git(repo, "init", "-q")
    _git(repo, "config", "user.email", "scope@example.com")
    _git(repo, "config", "user.name", "Scope Test")

    for path in ("backend/other.py", EVIDENCE_FILE, QUIET_FILE):
        target = repo / path
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(f"{path}\n", encoding="utf-8")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", "base")
    base = _git(repo, "rev-parse", "HEAD")

    changed = repo / changed_path
    changed.parent.mkdir(parents=True, exist_ok=True)
    changed.write_text("changed\n", encoding="utf-8")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", "this-round")
    head = _git(repo, "rev-parse", "HEAD")
    return repo, base, head


def _plan(*vp_ids: str) -> Dict[str, Any]:
    """A plan that defines the given verification points.

    It declares **no scope of its own**: the scope of each conclusion is
    the one that round recorded.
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
            }
            for vp_id in vp_ids
        ],
        "criteria": [{"id": "AC-001", "text": "系统可用"}],
    }


def _verdict(
    vp_id: str,
    *,
    round_no: int,
    covers: Tuple[str, ...],
    instance: int,
    project_dir: Path,
    evidence: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    """A verdict as the ledger stores it: its own round, scope and evidence.

    It carries the **definition fingerprint** and the **content fingerprint**
    of the files it covers — production stamps both on every conclusion it
    records, and the reuse judgement asks for both.

    The content fingerprint is taken over the **expanded** scope, the way
    production takes it (:meth:`_scope_digests_for_vp` reads the scope
    through :func:`expand_covers_to_files`) — a directory entry has no
    content of its own, so a fingerprint over it would be empty and every
    conclusion would read as "not comparable".
    """
    verdict: Dict[str, Any] = {
        "vp_id": vp_id,
        "status": "PASSED",
        "reasons": [f"PASSED in round {round_no}"],
        "evidence": dict(evidence) if evidence is not None else {},
        "round": round_no,
        "covers_paths": list(covers),
        "instance": instance,
        "definition_fingerprint": definition_fingerprint_for_vp(
            _plan(vp_id)["vps"][0],
        ),
    }
    verdict[SCOPE_DIGESTS_FIELD] = scope_digests(
        expand_covers_to_files(covers, project_root=project_dir), project_dir,
    )
    return verdict


async def _runner(vp: Dict[str, Any]) -> Dict[str, Any]:
    """This file does not run verification points — the judgement is the subject."""
    return {"status": "PASSED", "reasons": ["ok"], "evidence": {}}


def _executor(
    plan_dir: Path,
    plan: Dict[str, Any],
    project_dir: Path,
    verdicts: List[Tuple[str, Dict[str, Any]]],
    *,
    instance: int,
) -> VerificationExecutor:
    """An executor that has the previous round's conclusion in its tables."""
    ex = VerificationExecutor(
        verification_plan=plan,
        plan_id=PLAN_ID,
        plan_dir=plan_dir,
        sub_agent_runner=_runner,
        verif_repo=None,
        round_no=CURRENT_ROUND,
        round_instance=instance,
        project_dir=project_dir,
    )
    ex._adopt_loaded_verdicts(verdicts)
    return ex


def _reasons(payload: Dict[str, Any]) -> Dict[str, str]:
    """``vp_id`` → reason."""
    return {
        str(entry.get("vp_id")): str(entry.get("reason"))
        for entry in payload.get("decisions") or []
    }


def _scenario(
    tmp_path: Path,
    changed_path: str,
    *,
    covers: Tuple[str, ...] = DECLARED_COVERS,
    evidence: Optional[Dict[str, Any]] = None,
) -> VerificationExecutor:
    """One round on a real tree: the previous round judged, this round changed
    exactly ``changed_path``."""
    plan_dir = tmp_path / "plans" / PLAN_ID
    plan_dir.mkdir(parents=True, exist_ok=True)
    repo, base, head = _product_repo(tmp_path, changed_path)

    # Instance 1: the previous round (it judged ``base``).  Its round number
    # differs from this round's — a repeated round number would rewrite the
    # same instance's record instead of opening a new one.
    record_round_scope(plan_dir, PREV_ROUND, head_sha=base, prev_head_sha="before-round-1")
    # Instance 2: the round about to run.
    record_round_scope(plan_dir, CURRENT_ROUND, head_sha=head, prev_head_sha=base)

    plan = _plan("VP-001")
    verdict = _verdict(
        "VP-001",
        round_no=PREV_ROUND,
        covers=covers,
        instance=1,
        project_dir=repo,
        evidence=evidence,
    )
    return _executor(plan_dir, plan, repo, [("VP-001", verdict)], instance=2)


# ---------------------------------------------------------------------------
# 1. The evidence is part of the scope
# ---------------------------------------------------------------------------


def test_a_change_to_a_file_the_evidence_names_refuses_reuse(tmp_path: Path) -> None:
    """The previous round's evidence named ``backend/foo.py`` → that file is
    part of the conclusion's scope → changing it invalidates the conclusion.

    The **declared** scope does not mention it.  Only the union does.
    """
    ex = _scenario(
        tmp_path,
        EVIDENCE_FILE,
        evidence={"output": f"检查 {EVIDENCE_FILE} 的输出"},
    )

    assert ex._seed_reused_verdicts_for_current_round() == set(), (
        "the conclusion is about the file its evidence names — changing that "
        "file must re-run it"
    )
    assert _reasons(ex._run_reuse_preflight())["VP-001"] == (
        REUSE_REASON_CHANGED_INTERSECT
    )


def test_a_change_away_from_both_scope_and_evidence_reuses(tmp_path: Path) -> None:
    """Changing a file that belongs to neither the declared scope nor the
    evidence leaves the conclusion valid → reuse."""
    ex = _scenario(
        tmp_path,
        QUIET_FILE,
        evidence={"output": f"检查 {EVIDENCE_FILE} 的输出"},
    )

    assert ex._seed_reused_verdicts_for_current_round() == {"VP-001"}
    assert _reasons(ex._run_reuse_preflight())["VP-001"] == (
        REUSE_REASON_REUSED_FROM_ROUND
    )


def test_the_declared_scope_alone_still_decides_when_the_evidence_is_empty(
    tmp_path: Path,
) -> None:
    """No evidence → the scope is the declared one: its file still guards."""
    ex = _scenario(tmp_path, EVIDENCE_FILE)

    assert ex._seed_reused_verdicts_for_current_round() == {"VP-001"}


# ---------------------------------------------------------------------------
# 2. A directory is a valid scope
# ---------------------------------------------------------------------------


def test_a_directory_scope_intersects_a_change_inside_it(tmp_path: Path) -> None:
    """``covers_paths`` names a directory → a change inside it is a change to
    the conclusion's scope → re-run.

    2027-01-02: a directory entry used to be refused outright
    (``covers_missing:not_a_file``), which made every directory-scoped
    conclusion unreusable.
    """
    ex = _scenario(tmp_path, EVIDENCE_FILE, covers=("backend",))

    assert ex._seed_reused_verdicts_for_current_round() == set()
    # The reason is the intersection — not some other refusal.
    assert _reasons(ex._run_reuse_preflight())["VP-001"] == (
        REUSE_REASON_CHANGED_INTERSECT
    )


def test_a_directory_scope_permits_reuse_for_a_change_outside_it(
    tmp_path: Path,
) -> None:
    """A directory scope + a change outside the directory → reuse."""
    ex = _scenario(tmp_path, "docs/readme.md", covers=("backend",))

    assert ex._seed_reused_verdicts_for_current_round() == {"VP-001"}
    assert _reasons(ex._run_reuse_preflight())["VP-001"] == (
        REUSE_REASON_REUSED_FROM_ROUND
    )


def test_a_wide_directory_scope_is_no_longer_refused_as_not_a_file(
    tmp_path: Path,
) -> None:
    """A directory scope is no longer refused with ``covers_missing:not_a_file``.

    The executor expands a directory scope into the files below it, but only
    up to a cap (:data:`MAX_EXPANDED_FILES_PER_ENTRY`); a **wider** directory
    survives the expansion as a directory.  2026-01-02 such an entry was
    refused outright — the reason ``covers_missing:not_a_file:<dir>`` is what
    the production data was full of.

    The scope is legal now, so that reason must not appear any more.  (The
    content-fingerprint criterion has its own answer for a scope it cannot
    read; that is a different mechanism and a different reason.)
    """
    plan_dir = tmp_path / "plans" / PLAN_ID
    plan_dir.mkdir(parents=True, exist_ok=True)
    repo, base, head = _product_repo(tmp_path, EVIDENCE_FILE)

    # Widen the scope directory past the expansion cap, so the executor keeps
    # it as a directory instead of expanding it into files.
    wide = repo / "wide"
    wide.mkdir()
    for index in range(MAX_EXPANDED_FILES_PER_ENTRY + 1):
        (wide / f"file_{index:04d}.py").write_text("x = 1\n", encoding="utf-8")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", "widen")
    head = _git(repo, "rev-parse", "HEAD")

    record_round_scope(plan_dir, PREV_ROUND, head_sha=base, prev_head_sha="before")
    record_round_scope(plan_dir, CURRENT_ROUND, head_sha=head, prev_head_sha=base)

    plan = _plan("VP-001")
    verdict = _verdict(
        "VP-001",
        round_no=PREV_ROUND,
        covers=("wide",),
        instance=1,
        project_dir=repo,
    )
    ex = _executor(plan_dir, plan, repo, [("VP-001", verdict)], instance=2)

    reason = _reasons(ex._run_reuse_preflight())["VP-001"]
    assert not reason.startswith("covers_missing:not_a_file"), (
        "a directory scope is legal now — it must not be refused with the "
        f"not-a-file reason any more (got {reason!r})"
    )


# ---------------------------------------------------------------------------
# 3. The generation side: a directory is legal, and it gets narrowed
# ---------------------------------------------------------------------------


def _tree(tmp_path: Path) -> Path:
    """A small tree: two files under ``backend/routes``."""
    repo = tmp_path / "repo"
    (repo / "backend" / "routes").mkdir(parents=True)
    (repo / "backend" / "routes" / "foo.py").write_text("f = 1\n", encoding="utf-8")
    (repo / "backend" / "routes" / "bar.py").write_text("b = 1\n", encoding="utf-8")
    return repo


def test_authored_covers_paths_no_longer_refuses_a_directory(tmp_path: Path) -> None:
    """A directory is a legal scope: the generation side does not refuse it.

    2026-12-28 refused it (``covers_paths`` only accepted concrete files);
    2027-01-02 makes it legal again — a directory is a (wider) scope, and
    :func:`narrow_covers_paths` shrinks it to the files the point names.
    """
    repo = _tree(tmp_path)

    assert _authored_covers_paths(
        ["backend/routes"], strict=True, project_root=repo,
    ) == ["backend/routes"]


def test_the_generation_side_narrows_a_directory_by_the_files_the_point_names(
    tmp_path: Path,
) -> None:
    """The point names one file under the directory → the scope shrinks to it.

    The scope shrinks to the file the point names; the whole directory is
    not written back.
    """
    repo = _tree(tmp_path)
    plan = [
        {
            "id": "VP-001",
            "expected_result": "路由 backend/routes/foo.py 的注册正确",
            "covers_paths": ["backend/routes"],
        },
    ]

    result = _attach_covers_paths(
        plan, [], strict=True, project_root=repo,
    )

    assert result[0]["covers_paths"] == ["backend/routes/foo.py"]


def test_the_generation_side_keeps_a_directory_it_cannot_narrow(tmp_path: Path) -> None:
    """The point names no file under the directory → it covers the whole
    directory → the directory entry stays."""
    repo = _tree(tmp_path)
    plan = [
        {
            "id": "VP-001",
            "expected_result": "整个路由层的行为正确",
            "covers_paths": ["backend/routes"],
        },
    ]

    result = _attach_covers_paths(
        plan, [], strict=True, project_root=repo,
    )

    assert result[0]["covers_paths"] == ["backend/routes"]


# ---------------------------------------------------------------------------
# 4. The production entry: the plan that lands on disk
# ---------------------------------------------------------------------------


def _llm_vp(**extra: Any) -> Dict[str, Any]:
    """A minimal verification point, in the shape the model produces."""
    vp: Dict[str, Any] = {
        "id": "VP-001",
        "title": "验证点",
        "related_prd_criteria": "验收标准 1",
        "verification_method": "code_review",
        "verification_phase": 1,
        "priority": "high",
        "expected_result": "验证通过",
    }
    vp.update(extra)
    return vp


def _make_agent(tmp_path: Path, vp: Dict[str, Any], *, project_files: Tuple[str, ...]):
    """An agent that is just enough to run the Phase-1 generation (model mocked)."""
    import json
    from unittest.mock import Mock

    plan_dir = tmp_path / "plan"
    plan_dir.mkdir(parents=True, exist_ok=True)
    project_dir = tmp_path / "project"
    project_dir.mkdir(parents=True, exist_ok=True)
    for rel in project_files:
        target = project_dir / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text("x = 1\n", encoding="utf-8")

    tool = Mock()
    tool.query_json.return_value = {"verification_points": [dict(vp)]}
    agent = VerificationAgent(
        plan_dir=plan_dir, project_dir=project_dir, coding_tool=tool,
    )
    return agent, plan_dir


def test_the_plan_that_lands_on_disk_carries_the_narrowed_scope(tmp_path: Path) -> None:
    """The production entry: a directory scope is narrowed **before** the plan
    is persisted.

    This is the end-to-end shape of the change: the plan on disk carries the
    file the point actually names, not the directory it started from — and
    the directory is not refused any more either.
    """
    import json

    agent, plan_dir = _make_agent(
        tmp_path,
        _llm_vp(
            covers_paths=["backend/routes"],
            expected_result="路由 backend/routes/foo.py 的注册正确",
        ),
        project_files=("backend/routes/foo.py", "backend/routes/bar.py"),
    )

    plan = agent.generate_verification_plan(retry_llm=1)

    assert plan["verification_points"][0]["covers_paths"] == [
        "backend/routes/foo.py",
    ]
    persisted = json.loads(
        (plan_dir / "verification_plan.json").read_text(encoding="utf-8")
    )
    assert persisted["verification_points"][0]["covers_paths"] == [
        "backend/routes/foo.py",
    ], "the narrowed scope is what the next round reads"
