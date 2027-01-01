"""A round that never ran must not leave a **placeholder** instance behind.

The incident (2026-12-29, plan ``20261023-PDT-MiniMax-Code-CLI``)
------------------------------------------------------------------
A round's identity is its **round instance** (``verification_round_scope.json``'s
``instances``, monotonic).  The instance number is handed out **before** the
round starts, because the round-start preflight has to write its marker on the
instance's own record — the number cannot be allocated after the check.

So a round the preflight **refuses** had already been given an instance
number.  That number was never given back, and the record left on disk carried
**nothing but a round number**: no ``head_sha``, no ``prev_head_sha``, no
``changed``, no ``lineage``, no conclusion.  A **placeholder**.

The next round then asked "which round ran before this one?" and got two
different answers:

* the **write** side (``record_round_scope``) answered "the nearest instance
  that knows its own commit" — it fell back past the placeholder to the round
  that really ran (instance 18);
* the **read** side (the reuse judgement, and the handover to the worker)
  answered "the instance right below this one" — the placeholder (instance 19).

The read side therefore read an **empty bucket** out of the placeholder, said
"there is no previous round", and re-ran every verification point.  On that
plan 129 verdicts were re-run behind a placeholder that had never measured
anything — and a change set that touched no shared surface could not have
been reused at all.

What this file pins
-------------------
1. **The write side** — a round the preflight refuses leaves **no** instance
   behind, and the number it took is handed out again (no id is skipped).
2. **The reclaim is narrow** — a round that *continues* an instance
   (``continue_instance=True``) keeps it, with its own commit and conclusions.
3. **The read side** — "the previous round" is the nearest instance that
   **really ran** (it knows its commit, it is not ``foreign``), so a
   placeholder in between is skipped; a conclusion that is reusable is reused
   and names the round it came from.
4. **The handover** — the sidecar the parent hands the worker carries that
   same round's conclusions.

The judge is never bypassed: the reuse case goes through the real
``may_reuse`` against a real git change set (nothing is monkeypatched away).

Test command::

    cd backend && python3 -m pytest tests/unit/test_round_instance_placeholder.py -v
"""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

import pytest

_BACKEND_DIR = Path(__file__).resolve().parents[2]
if str(_BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(_BACKEND_DIR))

import base_drift  # noqa: E402
import server  # noqa: F401 — seeds sys.modules['server'] before the import
import verification_agent  # noqa: E402
import verification_loop as vl  # noqa: E402
from base_drift import STATUS_CONFLICTS, STATUS_NONE  # noqa: E402
from routes import verification as routes_verification  # noqa: E402
from state_machine.db.connection import open as open_db  # noqa: E402
from state_machine.db.schema import migrate  # noqa: E402
from state_machine.repositories.verification_repository import (  # noqa: E402
    VerificationRepository,
)
from verification_executor import (  # noqa: E402
    REUSE_REASON_REUSED_FROM_ROUND,
    VERDICT_INSTANCE_FIELD,
    VerificationExecutor,
    definition_fingerprint_for_vp,
)
from verification_lineage import LineageUnrepairableError  # noqa: E402
from verification_round_scope import (  # noqa: E402
    ROUND_PREFLIGHT_MARKER_KEY,
    allocate_round_instance,
    load_round_instances,
    record_round_scope,
    write_scope_document,
)
from verification_scope_fingerprint import (  # noqa: E402
    SCOPE_DIGESTS_FIELD,
    scope_digests,
)
from tests.unit.test_preflight_loop_timing import (  # noqa: E402
    _Ledger,
    _report,
    _wire,
)

pytestmark = pytest.mark.unit

PLAN_ID = "round-instance-placeholder"

#: The scope the conclusions are responsible for.
COVERS = ("backend/verification/module.py",)

#: A change outside that scope and outside the shared surface.
DISJOINT_FILE = "backend/server.py"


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


def _product_repo(tmp_path: Path) -> Tuple[Path, Dict[str, str]]:
    """A real git tree — the change set is computed against it.

    Two commits: the tree instance 18 stood on, and the tree the current
    instance stands on.  The change between them touches a file that is
    neither inside the conclusion's scope nor on the shared surface, so a
    conclusion about the scope may be reused.
    """
    repo = tmp_path / "product"
    repo.mkdir()
    _git(repo, "init", "-q")
    _git(repo, "config", "user.email", "placeholder@example.com")
    _git(repo, "config", "user.name", "Placeholder Test")
    heads: Dict[str, str] = {}
    for label in ("round-18", "round-20"):
        scope = repo / "backend" / "verification" / "module.py"
        scope.parent.mkdir(parents=True, exist_ok=True)
        scope.write_text("scoped\n", encoding="utf-8")
        touched = repo / DISJOINT_FILE
        touched.parent.mkdir(parents=True, exist_ok=True)
        touched.write_text(f"{label}\n", encoding="utf-8")
        _git(repo, "add", "-A")
        _git(repo, "commit", "-q", "-m", label)
        heads[label] = _git(repo, "rev-parse", "HEAD")
    return repo, heads


def _plan(*vp_ids: str) -> Dict[str, Any]:
    """A plan that defines the given verification points."""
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
    vp_id: str,
    *,
    status: str = "PASSED",
    round_no: int,
    instance: int,
    covers: Tuple[str, ...] = COVERS,
    project_dir: Optional[Path] = None,
) -> Dict[str, Any]:
    """A verdict as the ledger stores it: its round, its instance, its scope.

    2027-01-01: it also carries the **definition fingerprint** and the
    **content fingerprint** of its scope.  Production stamps both on every
    conclusion (``_stamp_definition_fingerprint`` /
    ``_stamp_scope_digests``), and the cross-round reuse judgement asks
    for both: a conclusion that cannot say which definition it was earned
    under, or which bytes, is not reusable (fail closed).  A sample
    without them measures that refusal, not the reuse this file is about.
    """
    verdict: Dict[str, Any] = {
        "vp_id": vp_id,
        "status": status,
        "reasons": [f"{status} in round {round_no}"],
        "evidence": {},
        "round": round_no,
        VERDICT_INSTANCE_FIELD: instance,
        "covers_paths": list(covers),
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
    project_dir: Path,
    verdicts: List[Tuple[str, Dict[str, Any]]],
    *,
    round_no: int,
    instance: int,
) -> VerificationExecutor:
    """An executor that knows which round **instance** it is."""
    ex = VerificationExecutor(
        verification_plan=_plan("VP-X"),
        plan_id=PLAN_ID,
        plan_dir=plan_dir,
        sub_agent_runner=_runner,
        verif_repo=None,
        round_no=round_no,
        round_instance=instance,
        project_dir=project_dir,
    )
    ex._adopt_loaded_verdicts(verdicts)
    return ex


def _the_incident_shape(
    plan_dir: Path, head_of_18: str, head_of_20: str,
) -> None:
    """The instance table the 2026-12-29 incident produced.

    Instance 18 ran (it knows its commit), instance 19 is the **placeholder**
    a refused round left behind, and instance 20 is the round that came
    after it.  The numbers are the incident's; the shape is what matters.
    """
    write_scope_document(plan_dir, {
        "version": 2,
        "instances": {
            "18": {
                "round": 1,
                "head_sha": head_of_18,
                "lineage": "verified",
            },
            # The placeholder: a round number and nothing else.
            "19": {"round": 2},
            "20": {
                "round": 1,
                "head_sha": head_of_20,
                "lineage": "verified",
            },
        },
        "rounds": {},
    })


def _state_db(db_path: Path, entries: List[Dict[str, Any]]) -> Path:
    """A state database holding the given verdicts."""
    db_path.parent.mkdir(parents=True, exist_ok=True)
    conn = open_db(db_path)
    try:
        migrate(conn)
        repo = VerificationRepository(conn)
        repo.insert(PLAN_ID, "running", round=1, max_rounds=3)
        for entry in entries:
            repo.append_verdict(PLAN_ID, entry)
        conn.commit()
    finally:
        conn.close()
    return db_path


# ---------------------------------------------------------------------------
# 1. The write side: a refused round leaves no instance behind
# ---------------------------------------------------------------------------


def test_a_refused_round_leaves_no_round_instance_behind(
    tmp_path: Path, monkeypatch,
):
    """The preflight refuses the round — no instance is left on disk.

    The number was handed out before the check (the check writes its
    marker on the instance's own record), so the refusal has to give it
    back.  A placeholder left behind becomes the next round's "previous
    round" and hides the round that really ran.
    """
    ledger = _Ledger()
    agent, orch, plan_dir, merge_calls, state = _wire(
        tmp_path, monkeypatch, ledger, merge_status=STATUS_CONFLICTS,
    )

    before = load_round_instances(plan_dir)
    report, conflict = vl._dispatch_verification_round(
        "plan-preflight-loop-timing", plan_dir, orch, 1,
        resume=False, init_round=True,
    )

    assert conflict is None, f"the round was refused, not conflicted: {conflict!r}"
    assert report is not None, "the refused round must report its refusal"
    after = load_round_instances(plan_dir)
    assert after == before, (
        "a refused round left a round instance behind: "
        f"{after!r} (before: {before!r})"
    )


def test_the_refused_round_leaves_the_shape_it_would_have_written(
    tmp_path: Path, monkeypatch,
):
    """The placeholder on disk is exactly ``{"round": N}`` — nothing else.

    That is the record the allocator writes, and it is what makes the
    record a placeholder: no commit, no change set, no conclusion.  The
    test says so out loud so that the shape the reclaim has to recognise
    is a fact about the production writer, not an assumption.
    """
    ledger = _Ledger()
    agent, orch, plan_dir, merge_calls, state = _wire(
        tmp_path, monkeypatch, ledger, merge_status=STATUS_CONFLICTS,
    )

    allocated = allocate_round_instance(plan_dir, 1)
    assert load_round_instances(plan_dir) == {allocated: {"round": 1}}, (
        "the allocator writes a round number and nothing else — that is "
        "the placeholder the reclaim has to recognise"
    )


def test_a_refused_round_does_not_burn_the_instance_number(
    tmp_path: Path, monkeypatch,
):
    """Refused once, allowed once → the allowed round takes instance **1**.

    The number is not wasted and no id is skipped: the allocator hands
    out ``max + 1``, so a released number is handed out again.
    """
    ledger = _Ledger()
    agent, orch, plan_dir, merge_calls, state = _wire(
        tmp_path, monkeypatch, ledger, merge_status=STATUS_CONFLICTS,
    )

    vl._dispatch_verification_round(
        "plan-preflight-loop-timing", plan_dir, orch, 1,
        resume=False, init_round=True,
    )
    assert load_round_instances(plan_dir) == {}, (
        "the refused round left nothing behind"
    )

    # The second round is allowed through.
    monkeypatch.setattr(
        base_drift, "check_and_merge_base",
        lambda *args, **kwargs: _report(STATUS_NONE),
    )
    vl._dispatch_verification_round(
        "plan-preflight-loop-timing", plan_dir, orch, 2,
        resume=False, init_round=True,
    )

    instances = load_round_instances(plan_dir)
    assert sorted(instances) == [1], (
        f"the allowed round must take instance 1, not 2: {instances!r}"
    )


def test_a_refused_round_does_not_burn_the_number_after_a_real_one(
    tmp_path: Path, monkeypatch,
):
    """With instance N on disk, a refused round must not cost a number.

    The next round takes N+1 — the refused round's number is handed back,
    so nothing is skipped.
    """
    ledger = _Ledger()
    agent, orch, plan_dir, merge_calls, state = _wire(
        tmp_path, monkeypatch, ledger, merge_status=STATUS_CONFLICTS,
    )

    # A round that really ran: it knows its commit.
    record_round_scope(
        plan_dir, 1, instance=1, head_sha="a" * 40, prev_head_sha="b" * 40,
    )

    vl._dispatch_verification_round(
        "plan-preflight-loop-timing", plan_dir, orch, 2,
        resume=False, init_round=True,
    )
    assert sorted(load_round_instances(plan_dir)) == [1], (
        "the refused round left the round that ran alone on disk"
    )

    monkeypatch.setattr(
        base_drift, "check_and_merge_base",
        lambda *args, **kwargs: _report(STATUS_NONE),
    )
    vl._dispatch_verification_round(
        "plan-preflight-loop-timing", plan_dir, orch, 3,
        resume=False, init_round=True,
    )

    instances = load_round_instances(plan_dir)
    assert sorted(instances) == [1, 2], (
        f"the next round takes N+1 (2), the refused number is handed back: "
        f"{instances!r}"
    )


def test_a_refused_resumed_round_keeps_the_instance_it_continues(
    tmp_path: Path, monkeypatch,
):
    """A **resumed** round keeps its instance — the reclaim is narrow.

    ``continue_instance=True`` means "this round continues the interrupted
    one", so the instance it holds is the interrupted round's own: with
    its commit and its conclusions.  A refusal must not erase that.
    """
    ledger = _Ledger()
    agent, orch, plan_dir, merge_calls, state = _wire(
        tmp_path, monkeypatch, ledger, merge_status=STATUS_CONFLICTS,
    )

    head = "a" * 40
    record_round_scope(
        plan_dir, 1, instance=1, head_sha=head, prev_head_sha="b" * 40,
    )

    vl._dispatch_verification_round(
        "plan-preflight-loop-timing", plan_dir, orch, 1,
        resume=False, init_round=True, continue_instance=True,
    )

    records = load_round_instances(plan_dir)
    assert 1 in records, (
        f"the continued instance must survive the refusal: {records!r}"
    )
    assert records[1].get("head_sha") == head, (
        f"the continued instance must keep its own commit: {records[1]!r}"
    )


def test_a_refused_lineage_round_gives_its_instance_back(
    tmp_path: Path, monkeypatch,
):
    """The agent's own refusal path releases the placeholder too.

    The agent allocates an instance when the caller hands none down, and
    a round the lineage check refuses never begins.  The number it was
    given must go back, exactly as on the loop's preflight path — a
    placeholder left on disk becomes the next round's "previous round".
    """
    plan_dir = tmp_path / "plans" / PLAN_ID
    plan_dir.mkdir(parents=True, exist_ok=True)

    agent = verification_agent.Orchestrator.__new__(
        verification_agent.Orchestrator
    )
    agent.plan_dir = plan_dir

    def _refuse(*args, **kwargs):
        raise LineageUnrepairableError("the tree is not this lineage")

    monkeypatch.setattr(agent, "start_verification_round", _refuse)
    monkeypatch.setattr(
        agent, "_persist_lineage_block",
        lambda exc: {"overall_status": "BLOCKED", "stop_reason": "lineage"},
    )

    blocked = agent.run_full_verification(
        round_number=1, resume=True, round_instance=0,
    )

    assert blocked["overall_status"] == "BLOCKED", f"{blocked!r}"
    assert load_round_instances(plan_dir) == {}, (
        "the refused round left a placeholder behind: "
        f"{load_round_instances(plan_dir)!r}"
    )


# ---------------------------------------------------------------------------
# 2. The read side: the previous round skips the placeholder
# ---------------------------------------------------------------------------


def test_the_previous_round_is_the_one_that_actually_ran(tmp_path: Path):
    """The placeholder in between is skipped — instance 18 is the previous.

    Reading the instance table by execution order alone points at the
    placeholder (19).  The previous round is the nearest instance that
    **really ran**.
    """
    plan_dir = tmp_path / "plans" / PLAN_ID
    plan_dir.mkdir(parents=True, exist_ok=True)
    repo, heads = _product_repo(tmp_path)
    _the_incident_shape(plan_dir, heads["round-18"], heads["round-20"])

    ex = _executor(
        plan_dir, repo, [], round_no=1, instance=20,
    )

    assert ex._reuse_previous_instance() == 18, (
        "the previous round is the nearest instance that really ran, not "
        "the placeholder between it and this one"
    )


def test_a_placeholder_is_not_a_reuse_source(tmp_path: Path):
    """A placeholder carries no conclusion, so it is not a source either.

    The read side answers two questions with the same table: which round
    ran before this one, and which round's conclusions may be reused.  A
    placeholder has neither a commit nor a verdict — it must not be
    mistaken for either.
    """
    plan_dir = tmp_path / "plans" / PLAN_ID
    plan_dir.mkdir(parents=True, exist_ok=True)
    repo, heads = _product_repo(tmp_path)
    _the_incident_shape(plan_dir, heads["round-18"], heads["round-20"])

    ex = _executor(
        plan_dir, repo, [], round_no=1, instance=20,
    )

    assert ex._reuse_candidate_instances(1) == [18], (
        f"the only candidate is the round that ran: "
        f"{ex._reuse_candidate_instances(1)!r}"
    )


def test_a_placeholder_that_kept_its_preflight_marker_is_skipped(
    tmp_path: Path,
):
    """A placeholder whose marker could not be cleared is skipped too.

    The marker is written on the instance record *before* the check runs,
    and the refused round takes it back — but the take-back can fail.  A
    record that still carries the marker never ran either, so it must
    not become the next round's "previous round" on that account.
    """
    plan_dir = tmp_path / "plans" / PLAN_ID
    plan_dir.mkdir(parents=True, exist_ok=True)
    repo, heads = _product_repo(tmp_path)
    write_scope_document(plan_dir, {
        "version": 2,
        "instances": {
            "18": {
                "round": 1,
                "head_sha": heads["round-18"],
                "lineage": "verified",
            },
            "19": {
                "round": 2,
                ROUND_PREFLIGHT_MARKER_KEY: {"ran": True, "merge": True},
            },
            "20": {
                "round": 1,
                "head_sha": heads["round-20"],
                "lineage": "verified",
            },
        },
        "rounds": {},
    })

    ex = _executor(
        plan_dir, repo, [], round_no=1, instance=20,
    )

    assert ex._reuse_previous_instance() == 18, (
        "a record that never got a scope field never ran — the marker "
        "alone does not make it a round"
    )


def test_a_round_that_ran_without_a_readable_commit_is_still_the_previous(
    tmp_path: Path,
):
    """A round that began but whose commit is unreadable is still a round.

    Its change set cannot be computed, so nothing may be reused — but
    that is the reuse judgement's own answer (``no_round_scope``), not a
    reason to hand the next round an **older** round's conclusions
    instead.
    """
    plan_dir = tmp_path / "plans" / PLAN_ID
    plan_dir.mkdir(parents=True, exist_ok=True)
    repo, heads = _product_repo(tmp_path)
    write_scope_document(plan_dir, {
        "version": 2,
        "instances": {
            "18": {
                "round": 1,
                "head_sha": heads["round-18"],
                "lineage": "verified",
            },
            # It ran; its commit could not be read.
            "19": {"round": 2, "head_sha": None, "lineage": "unverified"},
            "20": {
                "round": 1,
                "head_sha": heads["round-20"],
                "lineage": "verified",
            },
        },
        "rounds": {},
    })

    ex = _executor(
        plan_dir, repo, [], round_no=1, instance=20,
    )

    assert ex._reuse_previous_instance() == 19, (
        "the round that began is the previous round — the one before it is "
        "not silently substituted for it"
    )


def test_a_conclusion_from_the_round_that_ran_is_reused(tmp_path: Path):
    """The judgement says "reused", and names the round it came from.

    The judge is the real one: the change set is computed against a real
    git tree, the scope is read off the verdict, and ``may_reuse`` is not
    bypassed.  The conclusion passed in instance 18, the change set
    between that tree and this one touches nothing the conclusion is
    responsible for, and no shared surface is touched — so it may be
    reused, and the placeholder in between must not stop it.
    """
    plan_dir = tmp_path / "plans" / PLAN_ID
    plan_dir.mkdir(parents=True, exist_ok=True)
    repo, heads = _product_repo(tmp_path)
    _the_incident_shape(plan_dir, heads["round-18"], heads["round-20"])

    ex = _executor(
        plan_dir,
        repo,
        [("VP-X", _verdict("VP-X", round_no=1, instance=18, project_dir=repo))],
        round_no=1,
        instance=20,
    )

    payload = ex._run_reuse_preflight()

    decisions = {
        str(entry["vp_id"]): entry for entry in payload["decisions"]
    }
    assert decisions["VP-X"]["decision"] == "reused", (
        "the conclusion of the round that really ran may be reused — the "
        f"placeholder between it and this one must not stop it: {payload!r}"
    )
    assert decisions["VP-X"]["reason"] == REUSE_REASON_REUSED_FROM_ROUND, (
        f"the reason must say where it came from: {decisions['VP-X']!r}"
    )
    assert decisions["VP-X"]["reused_from_round"] == 1, (
        "the source is the round number of instance 18 (its round 1): "
        f"{decisions['VP-X']!r}"
    )
    assert payload["prev_round"] == 1, (
        f"the previous round is instance 18's round: {payload!r}"
    )


# ---------------------------------------------------------------------------
# 3. The handover to the worker
# ---------------------------------------------------------------------------


def test_the_handover_carries_the_round_that_ran(tmp_path: Path):
    """The sidecar carries instance 18's conclusions, not the placeholder's.

    The parent hands the worker the previous round's conclusions, and the
    worker reads exactly that bucket.  A placeholder in between would
    empty the handover — the worker's reuse judgement would then find
    nothing to reuse.
    """
    plan_dir = tmp_path / "plans" / PLAN_ID
    plan_dir.mkdir(parents=True, exist_ok=True)
    repo, heads = _product_repo(tmp_path)
    _the_incident_shape(plan_dir, heads["round-18"], heads["round-20"])

    db_path = _state_db(
        tmp_path / "state.db",
        [_verdict("VP-X", round_no=1, instance=18)],
    )

    sidecar = routes_verification._write_worker_resume_verdicts(
        str(db_path), PLAN_ID, 1, include_current_round=False,
        round_instance=20, plan_dir=plan_dir,
    )
    assert sidecar, "the parent must hand the verdicts over"
    handed = json.loads(Path(sidecar).read_text(encoding="utf-8"))

    assert {v["vp_id"] for v in handed} == {"VP-X"}, (
        "the round that really ran is the one handed over: "
        f"{handed!r}"
    )
    assert all(v[VERDICT_INSTANCE_FIELD] == 18 for v in handed), (
        f"every handed-over entry carries the instance it belongs to: {handed!r}"
    )
