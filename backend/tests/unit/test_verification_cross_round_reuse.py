"""Cross-round reuse must reach **every** earlier round, not only the last one.

Defect 4 (2026-12-23, the content-hub incident)
------------------------------------------------
The requirement is explicit: round 1 must still see the conclusions earlier
rounds produced — round 2, round 3, round 4, and any later round number, not
only the one immediately above it.

The executor's reuse source was **one** round — ``current - 1`` — so when the
round counter was reset to 1 (the automatic entry overwriting the row, see
defect 3), the reuse judgement looked for "round 0":

* ``_seed_reused_verdicts_for_current_round`` returned nothing for
  ``current <= 1``;
* the change set was read from the **current** round's own scope record
  (``prev_head_sha=""`` after the reset → ``None`` → "we don't know what
  changed" → a full re-run).

On the production plan that meant: round 3 had 42 PASSED verdicts (with
``covers_paths`` and a definition fingerprint), round 3's ``head_sha`` was
the worktree HEAD, and its change set was empty — so 42/42 were reusable.
Instead all 42 were dispatched again.

The fix: the source is **every** round other than this one, scanned from
the highest round number down; each candidate is judged against **its own**
commit (that round's recorded ``head_sha``) up to the current HEAD, and the
first candidate that passes the (unchanged) criteria is the source.

Test command::

    cd backend && python3 -m pytest tests/unit/test_verification_cross_round_reuse.py -v
"""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Dict, List, Tuple

import pytest

_BACKEND_DIR = Path(__file__).resolve().parents[2]
_REPO_ROOT = _BACKEND_DIR.parent
for _entry in (_BACKEND_DIR, _REPO_ROOT):
    if str(_entry) not in sys.path:
        sys.path.insert(0, str(_entry))

from verification_executor import (  # noqa: E402
    REUSE_REASON_PREV_VERDICT_MISSING,
    REUSE_REASON_REUSED_FROM_ROUND,
    REUSED_FROM_ROUND_FIELD,
    VerificationExecutor,
    vps_requiring_dispatch,
)
from verification_round_scope import record_round_scope  # noqa: E402

pytestmark = pytest.mark.unit

#: The plan this file judges.  Not a date-shaped id: the privacy scan
#: rejects those in new files.
PLAN_ID = "cross-round-reuse"

#: The round counter after the reset — the defect's shape.
CURRENT_ROUND = 1

#: The scope each round is responsible for.  The verdicts carry their own
#: ``covers_paths``, so the scopes differ per round — that is what makes
#: "round 4 is stale but round 2 still holds" expressible.
COVERS_B = ("backend/b/",)
COVERS_A = ("backend/a/",)
COVERS_C = ("backend/c/",)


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


def _product_repo(tmp_path) -> Tuple[Path, Dict[str, str]]:
    """A real git tree — the live change set is computed against it.

    The commits are laid out so that the three questions have different
    answers:

    * round 2 measured ``backend/b/`` — untouched since;
    * round 4 measured ``backend/c/`` — untouched since;
    * round 4 also measured ``backend/a/`` — and ``backend/a/late.py`` was
      committed **after** round 4, so that conclusion is stale while
      round 2's is not.
    """
    repo = tmp_path / "product"
    repo.mkdir()
    _git(repo, "init", "-q")
    _git(repo, "config", "user.email", "reuse@example.com")
    _git(repo, "config", "user.name", "Reuse Test")

    heads: Dict[str, str] = {}
    for label, path in (
        ("round2", "backend/b/kept.py"),
        ("round3", "backend/a/touched.py"),
        ("round4", "backend/c/quiet.py"),
    ):
        target = repo / path
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(f"{label}\n", encoding="utf-8")
        _git(repo, "add", "-A")
        _git(repo, "commit", "-q", "-m", label)
        heads[label] = _git(repo, "rev-parse", "HEAD")

    # The commit that lands after round 4 — it lands inside ``backend/a/``.
    late = repo / "backend/a/late.py"
    late.parent.mkdir(parents=True, exist_ok=True)
    late.write_text("late\n", encoding="utf-8")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", "after-round-4")
    heads["head"] = _git(repo, "rev-parse", "HEAD")
    return repo, heads


def _plan(*vp_ids: str) -> Dict[str, Any]:
    """A plan that defines the given verification points.

    It declares **no** scope of its own: the scope of each conclusion is
    the one that round recorded, which is what makes two rounds of the
    same verification point answerable differently.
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
    status: str = "PASSED",
    round_no: int,
    covers: Tuple[str, ...],
) -> Dict[str, Any]:
    """A verdict as the ledger stores it: its own round and its own scope."""
    return {
        "vp_id": vp_id,
        "status": status,
        "reasons": [f"{status} in round {round_no}"],
        "evidence": {},
        "round": round_no,
        "covers_paths": list(covers),
    }


async def _runner(vp: Dict[str, Any]) -> Dict[str, Any]:
    """This file does not run verification points — the judgement is the subject."""
    return {"status": "PASSED", "reasons": ["ok"], "evidence": {}}


def _executor(
    plan_dir: Path,
    plan: Dict[str, Any],
    project_dir: Path,
    verdicts: List[Tuple[str, Dict[str, Any]]],
) -> VerificationExecutor:
    """An executor that has the cross-round history in its round table."""
    ex = VerificationExecutor(
        verification_plan=plan,
        plan_id=PLAN_ID,
        plan_dir=plan_dir,
        sub_agent_runner=_runner,
        verif_repo=None,
        round_no=CURRENT_ROUND,
        project_dir=project_dir,
    )
    ex._adopt_loaded_verdicts(verdicts)
    return ex


def _scope(plan_dir: Path, heads: Dict[str, str]) -> None:
    """Record the rounds' scopes — the commits each round measured.

    Round 5 is recorded **without** a ``head_sha``: that is the "candidate
    round with no baseline" case, and it must be skipped rather than
    guessed at.
    """
    record_round_scope(
        plan_dir, 2, head_sha=heads["round2"], prev_head_sha="before-round-2",
    )
    record_round_scope(
        plan_dir, 3, head_sha=heads["round3"], prev_head_sha=heads["round2"],
    )
    record_round_scope(
        plan_dir, 4, head_sha=heads["round4"], prev_head_sha=heads["round3"],
    )
    record_round_scope(
        plan_dir, 5, head_sha=None, prev_head_sha=heads["round4"],
    )


# ---------------------------------------------------------------------------
# The scenario
# ---------------------------------------------------------------------------


@pytest.fixture
def reset_counter(tmp_path):
    """The content-hub shape: the counter says 1, the rounds say 2, 3, 4, 5."""
    plan_dir = tmp_path / "plans" / PLAN_ID
    plan_dir.mkdir(parents=True, exist_ok=True)
    repo, heads = _product_repo(tmp_path)
    _scope(plan_dir, heads)
    return SimpleNamespace(
        plan_dir=plan_dir,
        project_dir=repo,
        heads=heads,
    )


# ---------------------------------------------------------------------------
# 1. The earlier rounds' conclusions are reachable at all
# ---------------------------------------------------------------------------


def test_the_earlier_rounds_are_reachable_after_the_counter_was_reset(reset_counter):
    """Round 3's conclusions are reusable while the counter says 1.

    This is the whole defect: the counter was reset, and the conclusions
    of rounds 2, 3 and 4 — which were reached against a tree that is still
    the tree — were thrown away with it.
    """
    plan = _plan("VP-D")
    ex = _executor(
        reset_counter.plan_dir,
        plan,
        reset_counter.project_dir,
        [("VP-D", _verdict("VP-D", round_no=3, covers=COVERS_B))],
    )

    reused = ex._seed_reused_verdicts_for_current_round()

    assert reused == {"VP-D"}, (
        "the conclusions of an earlier round are still conclusions — the "
        f"counter being reset does not make them disappear: {reused!r}"
    )
    stamped = ex._current_round_verdicts()["VP-D"]
    assert stamped["round"] == CURRENT_ROUND, (
        "a reused conclusion is written under this round's number"
    )
    assert stamped[REUSED_FROM_ROUND_FIELD] == 3, (
        "the ledger must name the round the conclusion came from: "
        f"{stamped!r}"
    )
    assert ex.reused_verdict_sources() == {"VP-D": 3}


def test_a_reused_conclusion_is_not_dispatched_again(reset_counter):
    """A reused verification point is not dispatched again."""
    plan = _plan("VP-D")
    ex = _executor(
        reset_counter.plan_dir,
        plan,
        reset_counter.project_dir,
        [("VP-D", _verdict("VP-D", round_no=3, covers=COVERS_B))],
    )
    ex._seed_reused_verdicts_for_current_round()

    current = ex._current_round_verdicts()
    assert vps_requiring_dispatch(["VP-D"], current) == set(), (
        "a verification point whose conclusion was reused must not run again"
    )


# ---------------------------------------------------------------------------
# 2. The first candidate that passes wins — and the source is named
# ---------------------------------------------------------------------------


def test_the_first_passing_candidate_wins(reset_counter):
    """Round 4 fails for one point, round 2 passes → round 2 is the source.

    And for another point round 4 passes → round 4 is the source, even
    though round 2 has a conclusion for it too: the candidates are scanned
    from the highest round down, and the first one that passes is taken.
    """
    plan = _plan("VP-A", "VP-B")
    ex = _executor(
        reset_counter.plan_dir,
        plan,
        reset_counter.project_dir,
        [
            # VP-A: round 4 measured backend/a/ — and backend/a/late.py was
            # committed after round 4, so that conclusion is stale. Round 2
            # measured backend/b/, which nothing has touched since.
            ("VP-A", _verdict("VP-A", round_no=4, covers=COVERS_A)),
            ("VP-A", _verdict("VP-A", round_no=2, covers=COVERS_B)),
            # VP-B: round 4 measured backend/c/ — untouched since.
            ("VP-B", _verdict("VP-B", round_no=4, covers=COVERS_C)),
            ("VP-B", _verdict("VP-B", round_no=2, covers=COVERS_B)),
        ],
    )

    reused = ex._seed_reused_verdicts_for_current_round()

    assert reused == {"VP-A", "VP-B"}, (
        f"both points have a usable conclusion in an earlier round: {reused!r}"
    )
    sources = ex.reused_verdict_sources()
    assert sources["VP-A"] == 2, (
        "round 4's conclusion for VP-A is stale (its scope was touched "
        f"afterwards), so round 2's is the source: {sources!r}"
    )
    assert sources["VP-B"] == 4, (
        "round 4's conclusion for VP-B still holds, and the newest "
        f"passing candidate wins: {sources!r}"
    )


def test_a_middle_round_is_reachable_too(reset_counter):
    """Round 3 is a candidate like any other."""
    plan = _plan("VP-D")
    ex = _executor(
        reset_counter.plan_dir,
        plan,
        reset_counter.project_dir,
        [("VP-D", _verdict("VP-D", round_no=3, covers=COVERS_B))],
    )

    ex._seed_reused_verdicts_for_current_round()

    assert ex.reused_verdict_sources() == {"VP-D": 3}


# ---------------------------------------------------------------------------
# 3. A candidate without a baseline is skipped
# ---------------------------------------------------------------------------


def test_a_candidate_without_a_head_is_skipped(reset_counter):
    """Round 5 knows no commit → it is skipped, not guessed at.

    The safe side is a full re-run for that point: a conclusion whose
    baseline is unknown cannot be shown to still hold.
    """
    plan = _plan("VP-E", "VP-D")
    ex = _executor(
        reset_counter.plan_dir,
        plan,
        reset_counter.project_dir,
        [
            ("VP-E", _verdict("VP-E", round_no=5, covers=COVERS_B)),
            ("VP-D", _verdict("VP-D", round_no=3, covers=COVERS_B)),
        ],
    )

    reused = ex._seed_reused_verdicts_for_current_round()

    assert "VP-E" not in reused, (
        "round 5 recorded no commit, so its conclusion cannot be shown to "
        f"still hold — it must be re-run: {reused!r}"
    )
    assert "VP-D" in reused, (
        "the other points are unaffected by one candidate being skipped: "
        f"{reused!r}"
    )


# ---------------------------------------------------------------------------
# 4. The criteria themselves did not change
# ---------------------------------------------------------------------------


def test_a_shared_surface_change_still_refuses_every_round(reset_counter):
    """A change on the shared surface refuses every candidate.

    The scope of the change set is per candidate now, but the criteria are
    not: a shared-surface change invalidates conclusions everywhere.
    """
    # A commit on the shared surface, after every round's head.
    late = reset_counter.project_dir / "backend/prompts.py"
    late.parent.mkdir(parents=True, exist_ok=True)
    late.write_text("prompt\n", encoding="utf-8")
    _git(reset_counter.project_dir, "add", "-A")
    _git(reset_counter.project_dir, "commit", "-q", "-m", "shared-surface")

    plan = _plan("VP-D")
    ex = _executor(
        reset_counter.plan_dir,
        plan,
        reset_counter.project_dir,
        [("VP-D", _verdict("VP-D", round_no=3, covers=COVERS_B))],
    )

    reused = ex._seed_reused_verdicts_for_current_round()

    assert reused == set(), (
        "a shared-surface change invalidates every earlier conclusion: "
        f"{reused!r}"
    )


def test_a_missing_scope_still_refuses(reset_counter):
    """A conclusion with no scope is still refused (fail closed)."""
    plan = _plan("VP-F")
    ex = _executor(
        reset_counter.plan_dir,
        plan,
        reset_counter.project_dir,
        [("VP-F", _verdict("VP-F", round_no=3, covers=()))],
    )

    reused = ex._seed_reused_verdicts_for_current_round()

    assert reused == set(), (
        f"a conclusion without a scope is never reused: {reused!r}"
    )
    assert ex.covers_missing_reasons().get("VP-F"), (
        "the refusal must be readable — a silent refusal is a plan defect "
        f"nobody can see: {ex.covers_missing_reasons()!r}"
    )


# ---------------------------------------------------------------------------
# 5. The judgement says where every conclusion came from
# ---------------------------------------------------------------------------


def test_the_judgement_names_the_real_source_round(reset_counter):
    """The payload keeps its shape and names the real source per point.

    ``prev_round`` stays as the compatibility field it always was (this
    round minus one); the answer to "which round did this come from?" is
    per point, in ``reused_from_round``.
    """
    plan = _plan("VP-A", "VP-B")
    ex = _executor(
        reset_counter.plan_dir,
        plan,
        reset_counter.project_dir,
        [
            ("VP-A", _verdict("VP-A", round_no=4, covers=COVERS_A)),
            ("VP-A", _verdict("VP-A", round_no=2, covers=COVERS_B)),
            ("VP-B", _verdict("VP-B", round_no=4, covers=COVERS_C)),
        ],
    )

    payload = ex._run_reuse_preflight()

    assert payload["round"] == CURRENT_ROUND
    assert payload["prev_round"] == 0, (
        "prev_round stays the compatibility field it always was"
    )
    sources = {
        str(entry["vp_id"]): entry.get("reused_from_round")
        for entry in payload["decisions"]
    }
    assert sources["VP-A"] == 2, f"{payload['decisions']!r}"
    assert sources["VP-B"] == 4, f"{payload['decisions']!r}"
    assert payload["counts"]["reused"] == 2
    assert payload["counts"]["rerun"] == 0
    assert payload["counts"]["total"] == len(payload["decisions"]) == 2


def test_a_point_with_no_earlier_conclusion_is_named_as_such(reset_counter):
    """A point no earlier round ever saw says so."""
    plan = _plan("VP-NEW", "VP-D")
    ex = _executor(
        reset_counter.plan_dir,
        plan,
        reset_counter.project_dir,
        [("VP-D", _verdict("VP-D", round_no=3, covers=COVERS_B))],
    )

    payload = ex._run_reuse_preflight()

    reasons = {
        str(entry["vp_id"]): str(entry["reason"])
        for entry in payload["decisions"]
    }
    assert reasons["VP-NEW"] == REUSE_REASON_PREV_VERDICT_MISSING, f"{reasons!r}"
    assert reasons["VP-D"] == REUSE_REASON_REUSED_FROM_ROUND, f"{reasons!r}"
