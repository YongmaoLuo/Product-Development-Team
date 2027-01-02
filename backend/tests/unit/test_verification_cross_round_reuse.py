"""Cross-round reuse reads **the previous round** — and only that one.

The rule (2026-12-25)
---------------------
The reuse judgement asks one question: "is this the conclusion of the
round that ran **immediately before** this one?"  The answer is a round
**instance**, not a round *number*: the counter can be reset back to 1, so
the same number then names two different rounds — and the older one's
PASSED must not be allowed to pose as "this round already answered it"
(that is what made the 2026-12-24 content-hub round 3 skip VP-038, which
had just FAILED in the round before it).

So the source is **one** instance: the one right before this one in the
order the rounds ran.  Older rounds are not candidates — not "candidates
in descending round number", not "the newest round that passes the
criteria".  One source, or none.

What this file pins:

* the previous round's conclusions **are** reachable after the counter was
  reset — the reset does not throw them away;
* an **older** round's conclusions are **not** reachable — they are not
  the previous round;
* a previous round that knows no commit is skipped, not guessed at;
* the criteria themselves did not change (missing scope, intersection);
* the judgement names the round the conclusion really came from.

Test command::

    cd backend && python3 -m pytest tests/unit/test_verification_cross_round_reuse.py -v
"""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Dict, List, Optional, Tuple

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
    definition_fingerprint_for_vp,
    vps_requiring_dispatch,
)
from verification_round_scope import record_round_scope  # noqa: E402
from verification_scope_fingerprint import (  # noqa: E402
    SCOPE_DIGESTS_FIELD,
    scope_digests,
)

pytestmark = pytest.mark.unit

#: The plan this file judges.  Not a date-shaped id: the privacy scan
#: rejects those in new files.
PLAN_ID = "cross-round-reuse"

#: The round counter after the reset — the defect's shape.  The counter
#: says 1 while the rounds that actually ran are 1, 2, 3, 4.
CURRENT_ROUND = 1

#: The scope each round is responsible for.  The verdicts carry their own
#: ``covers_paths``, so the scopes differ per round — that is what makes
#: "this round's conclusion is stale but the previous round's is not"
#: expressible.
# 2026-12-28：``covers_paths`` 只接受具体文件 —— 范围写成轮次真正量过的文件。
COVERS_B = ("backend/b/kept.py",)
COVERS_A = ("backend/a/touched.py",)
COVERS_C = ("backend/c/quiet.py",)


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

    The commits are laid out so that the questions have different answers:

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

    It declares **no scope of its own**: the scope of each conclusion is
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
    instance: int = 0,
    project_dir: Optional[Path] = None,
) -> Dict[str, Any]:
    """A verdict as the ledger stores it: its own round and its own scope.

    2027-01-01: it also carries the **definition fingerprint** and the
    **content fingerprint** of the files it covers — production stamps both
    on every conclusion it records (``record_verdict``), and the reuse
    judgement now asks for both: a conclusion that cannot say which
    definition and which bytes it was earned under is **not** reusable
    (fail closed).  A fixture without them measures a path production
    never takes.
    """
    verdict: Dict[str, Any] = {
        "vp_id": vp_id,
        "status": status,
        "reasons": [f"{status} in round {round_no}"],
        "evidence": {},
        "round": round_no,
        "covers_paths": list(covers),
        "instance": instance,
        "definition_fingerprint": definition_fingerprint_for_vp(
            _plan(vp_id)["vps"][0],
        ),
    }
    if project_dir is not None:
        verdict[SCOPE_DIGESTS_FIELD] = scope_digests(covers, project_dir)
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
    """An executor that has the cross-round history in its instance table."""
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


# ---------------------------------------------------------------------------
# The scenario
# ---------------------------------------------------------------------------


@pytest.fixture
def reset_counter(tmp_path):
    """The content-hub shape: the counter says 1, the rounds say 1..4.

    The rounds that ran before the reset are **instances 1..4** — the
    instance number is the identity, and it is not reset by the counter.
    The round about to run (the counter says 1) is **instance 5**.
    """
    plan_dir = tmp_path / "plans" / PLAN_ID
    plan_dir.mkdir(parents=True, exist_ok=True)
    repo, heads = _product_repo(tmp_path)
    record_round_scope(
        plan_dir, 1, head_sha=heads["round2"], prev_head_sha="before-round-1",
    )
    record_round_scope(
        plan_dir, 2, head_sha=heads["round3"], prev_head_sha=heads["round2"],
    )
    record_round_scope(
        plan_dir, 3, head_sha=heads["round4"], prev_head_sha=heads["round3"],
    )
    record_round_scope(
        plan_dir, 4, head_sha=heads["head"], prev_head_sha=heads["round4"],
    )
    # The round about to run: the counter was reset to 1, so it takes the
    # next instance — 5 — and the previous instance is 4 (the old round 4).
    record_round_scope(
        plan_dir, 1, head_sha=heads["head"], prev_head_sha=heads["head"],
    )
    return SimpleNamespace(
        plan_dir=plan_dir,
        project_dir=repo,
        heads=heads,
        instance=5,
    )


# ---------------------------------------------------------------------------
# 1. The previous round is reachable — even after the counter was reset
# ---------------------------------------------------------------------------


def test_the_previous_round_is_reachable_after_the_counter_was_reset(
    reset_counter,
):
    """The round that ran before this one is still a source of conclusions.

    The counter was reset, so this round is numbered 1 while the round
    before it was numbered 4.  The number is not the identity: the
    conclusion of that round still holds, so it is still reusable.
    """
    plan = _plan("VP-D")
    ex = _executor(
        reset_counter.plan_dir,
        plan,
        reset_counter.project_dir,
        [("VP-D", _verdict("VP-D", round_no=4, covers=COVERS_B, instance=4,
                      project_dir=reset_counter.project_dir))],
        instance=reset_counter.instance,
    )

    reused = ex._seed_reused_verdicts_for_current_round()

    assert reused == {"VP-D"}, (
        "the previous round's conclusion is still a conclusion — the "
        f"counter being reset does not make it disappear: {reused!r}"
    )
    stamped = ex._current_round_verdicts()["VP-D"]
    assert stamped["round"] == CURRENT_ROUND, (
        "a reused conclusion is written under this round's number"
    )
    assert stamped[REUSED_FROM_ROUND_FIELD] == 4, (
        "the ledger must name the round the conclusion came from: "
        f"{stamped!r}"
    )
    assert ex.reused_verdict_sources() == {"VP-D": 4}


def test_a_reused_conclusion_is_not_dispatched_again(reset_counter):
    """A reused verification point is not dispatched again."""
    plan = _plan("VP-D")
    ex = _executor(
        reset_counter.plan_dir,
        plan,
        reset_counter.project_dir,
        [("VP-D", _verdict("VP-D", round_no=4, covers=COVERS_B, instance=4,
                      project_dir=reset_counter.project_dir))],
        instance=reset_counter.instance,
    )
    ex._seed_reused_verdicts_for_current_round()

    current = ex._current_round_verdicts()
    assert vps_requiring_dispatch(["VP-D"], current) == set(), (
        "a verification point whose conclusion was reused must not run again"
    )


# ---------------------------------------------------------------------------
# 2. Only the previous round — an older one is not the source
# ---------------------------------------------------------------------------


def test_an_older_round_is_not_the_previous_one(reset_counter):
    """A conclusion of an **older** round is not reused.

    Round 3 ran before round 4, and round 4 ran before this one.  The
    previous round is round 4 — so a conclusion that only round 3 reached
    is **not** this round's answer, and the point has to run again.
    """
    plan = _plan("VP-D")
    ex = _executor(
        reset_counter.plan_dir,
        plan,
        reset_counter.project_dir,
        [("VP-D", _verdict("VP-D", round_no=3, covers=COVERS_B, instance=3,
                      project_dir=reset_counter.project_dir))],
        instance=reset_counter.instance,
    )

    reused = ex._seed_reused_verdicts_for_current_round()

    assert reused == set(), (
        "only the previous round is a source — an older round's conclusion "
        f"must not stand in for it: {reused!r}"
    )


def test_the_previous_round_wins_over_an_older_one(reset_counter):
    """When both rounds have a conclusion, the **previous** one is the source.

    The previous round's conclusion is the fresher one: it was measured
    against the tree closest to this round's.
    """
    plan = _plan("VP-A")
    ex = _executor(
        reset_counter.plan_dir,
        plan,
        reset_counter.project_dir,
        [
            ("VP-A", _verdict("VP-A", round_no=4, covers=COVERS_A, instance=4,
                       project_dir=reset_counter.project_dir)),
            ("VP-A", _verdict("VP-A", round_no=3, covers=COVERS_B, instance=3,
                       project_dir=reset_counter.project_dir)),
        ],
        instance=reset_counter.instance,
    )

    ex._seed_reused_verdicts_for_current_round()

    assert ex.reused_verdict_sources() == {"VP-A": 4}, (
        "the previous round is the source — not the older one: "
        f"{ex.reused_verdict_sources()!r}"
    )


# ---------------------------------------------------------------------------
# 3. A previous round without a known commit is skipped
# ---------------------------------------------------------------------------


def test_a_previous_round_without_a_head_is_skipped(tmp_path):
    """The previous round knows no commit → it is skipped, not guessed at.

    The safe side is a full re-run for that point: a conclusion whose
    baseline is unknown cannot be shown to still hold.
    """
    plan_dir = tmp_path / "plans" / PLAN_ID
    plan_dir.mkdir(parents=True, exist_ok=True)
    repo, heads = _product_repo(tmp_path)
    # The previous round (instance 1) measured a tree it could not name.
    record_round_scope(plan_dir, 1, head_sha=None)
    record_round_scope(plan_dir, 2, head_sha=heads["head"])

    plan = _plan("VP-D")
    ex = _executor(
        plan_dir,
        plan,
        repo,
        [("VP-D", _verdict("VP-D", round_no=1, covers=COVERS_B, instance=1,
                      project_dir=repo))],
        instance=2,
    )

    reused = ex._seed_reused_verdicts_for_current_round()

    assert reused == set(), (
        "the previous round recorded no commit, so its conclusion cannot be "
        f"shown to still hold — it must be re-run: {reused!r}"
    )


# ---------------------------------------------------------------------------
# 4. The criteria themselves did not change
# ---------------------------------------------------------------------------


def test_a_change_outside_the_scope_still_reuses(reset_counter):
    """2027-01-02: no "shared surface" any more — the scope decides.

    A commit on ``backend/prompts.py`` is outside ``COVERS_B``
    (``backend/b/kept.py``), so the conclusion still holds and is reused.
    """
    # A commit outside every point's scope, after every round's head.
    late = reset_counter.project_dir / "backend/prompts.py"
    late.parent.mkdir(parents=True, exist_ok=True)
    late.write_text("prompt\n", encoding="utf-8")
    _git(reset_counter.project_dir, "add", "-A")
    _git(reset_counter.project_dir, "commit", "-q", "-m", "outside-scope")

    plan = _plan("VP-D")
    ex = _executor(
        reset_counter.plan_dir,
        plan,
        reset_counter.project_dir,
        [("VP-D", _verdict("VP-D", round_no=4, covers=COVERS_B, instance=4,
                      project_dir=reset_counter.project_dir))],
        instance=reset_counter.instance,
    )

    reused = ex._seed_reused_verdicts_for_current_round()

    assert reused == {"VP-D"}, (
        "a change outside the point's scope leaves the conclusion valid: "
        f"{reused!r}"
    )


def test_a_missing_scope_still_refuses(reset_counter):
    """A conclusion with no scope is still refused (fail closed)."""
    plan = _plan("VP-F")
    ex = _executor(
        reset_counter.plan_dir,
        plan,
        reset_counter.project_dir,
        [("VP-F", _verdict("VP-F", round_no=4, covers=(), instance=4))],
        instance=reset_counter.instance,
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

    ``prev_round`` is the **previous round's number** — the round that ran
    immediately before this one, whatever its number says.
    """
    plan = _plan("VP-A", "VP-B")
    ex = _executor(
        reset_counter.plan_dir,
        plan,
        reset_counter.project_dir,
        [
            ("VP-A", _verdict("VP-A", round_no=4, covers=COVERS_A, instance=4,
                       project_dir=reset_counter.project_dir)),
            ("VP-B", _verdict("VP-B", round_no=4, covers=COVERS_C, instance=4,
                       project_dir=reset_counter.project_dir)),
        ],
        instance=reset_counter.instance,
    )

    payload = ex._run_reuse_preflight()

    assert payload["round"] == CURRENT_ROUND
    assert payload["prev_round"] == 4, (
        "prev_round names the round that ran immediately before this one"
    )
    sources = {
        str(entry["vp_id"]): entry.get("reused_from_round")
        for entry in payload["decisions"]
    }
    assert sources["VP-A"] == 4, f"{payload['decisions']!r}"
    assert sources["VP-B"] == 4, f"{payload['decisions']!r}"
    assert payload["counts"]["reused"] == 2
    assert payload["counts"]["rerun"] == 0
    assert payload["counts"]["total"] == len(payload["decisions"]) == 2


def test_a_point_with_no_previous_conclusion_is_named_as_such(reset_counter):
    """A point the previous round never saw says so."""
    plan = _plan("VP-NEW", "VP-D")
    ex = _executor(
        reset_counter.plan_dir,
        plan,
        reset_counter.project_dir,
        [("VP-D", _verdict("VP-D", round_no=4, covers=COVERS_B, instance=4,
                      project_dir=reset_counter.project_dir))],
        instance=reset_counter.instance,
    )

    payload = ex._run_reuse_preflight()

    reasons = {
        str(entry["vp_id"]): str(entry["reason"])
        for entry in payload["decisions"]
    }
    assert reasons["VP-NEW"] == REUSE_REASON_PREV_VERDICT_MISSING, f"{reasons!r}"
    assert reasons["VP-D"] == REUSE_REASON_REUSED_FROM_ROUND, f"{reasons!r}"
