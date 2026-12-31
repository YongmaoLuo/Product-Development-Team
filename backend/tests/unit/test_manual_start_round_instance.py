"""The manual in-process ``/start`` must give the round its **own** instance.

The rule (2026-12-25, review record F1)
----------------------------------------
"这一轮是不是续跑同一轮实例" has exactly **one** answer source: **the caller
hands the instance down**.  Neither the verdict-cache ``resume`` flag nor the
round number answers it.

``resume`` says "keep the verdict cache" — the already-PASSED verification
points are filtered out by ``BaseExecutor.run``'s ``completed_set``.  It does
**not** say "this round continues that one".  A brand new round 2 is a brand
new round, whatever its number says — and after ``reset_rounds`` the OLD
cycle's round 2 is still on disk with its own instance.

The incident this pins
----------------------
The old cycle ran rounds 1..4 (instances 1..4).  The counter was reset, so
the new cycle's round 1 took instance 5.  The new cycle's round 2 — a
**brand new** round — went through the **in-process** manual ``/start``, which
called ``start_verification_cycle(..., resume=(resumed or next_round > 1))``
and **no** ``round_instance``.  The agent then allocated with
``resume=True`` and got the **old cycle's round 2** (instance 2) — so the old
cycle's PASSED landed in this round's bucket, ``already_concluded_this_round``
fired, and the verification point was **never dispatched**.  The 2026-12-24
content-hub incident, through a second road.

What this file pins
-------------------
1. the in-process manual ``/start`` hands a **fresh** instance down (the
   production route, driven end to end);
2. the agent, told "no instance", allocates a **fresh** one — it does not
   read ``resume`` as "continue that instance";
3. the old cycle's round 2 is **not** "this round's own conclusion" under the
   new instance, and the round's previous instance is the new cycle's round 1;
4. the other direction still holds: a round that **really** continues one
   keeps the instance it already had.

Test command::

    cd backend && python3 -m pytest tests/unit/test_manual_start_round_instance.py -v
"""

from __future__ import annotations

import json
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
import verification_agent as verification_agent_module  # noqa: E402
from routes import verification as routes_verification  # noqa: E402
from verification_executor import (  # noqa: E402
    REUSE_REASON_ALREADY_CONCLUDED,
    VERDICT_HEAD_SHA_FIELD,
    VERDICT_INSTANCE_FIELD,
    VerificationExecutor,
    definition_fingerprint_for_vp,
)
from verification_round_scope import (  # noqa: E402
    allocate_round_instance,
    load_round_instances,
    previous_round_instance,
    record_round_scope,
)

pytestmark = pytest.mark.unit

PLAN_ID = "manual-start-round-instance"

#: The **old** cycle's rounds — they ran before the counter was reset.
OLD_ROUNDS = (1, 2, 3, 4)

#: The scope the conclusions are responsible for.
COVERS = ("backend/verification/",)

#: A change outside that scope and outside the shared surface.
DISJOINT = ("backend/server.py",)

#: The instance the old cycle's round 2 took — the one the fresh round 2
#: must NOT take.
OLD_ROUND_TWO_INSTANCE = 2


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
    """A real git tree — the live change set is computed against it."""
    repo = tmp_path / "product"
    repo.mkdir()
    _git(repo, "init", "-q")
    _git(repo, "config", "user.email", "reuse@example.com")
    _git(repo, "config", "user.name", "Reuse Test")
    heads: Dict[str, str] = {}
    for label in ("old-round-4", "new-round-1"):
        target = repo / "backend" / f"{label}.py"
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(f"{label}\n", encoding="utf-8")
        scope = repo / "backend" / "verification" / "module.py"
        scope.parent.mkdir(parents=True, exist_ok=True)
        scope.write_text("scoped\n", encoding="utf-8")
        _git(repo, "add", "-A")
        _git(repo, "commit", "-q", "-m", label)
        heads[label] = _git(repo, "rev-parse", "HEAD")
    return repo, heads


def _write_legacy_scope(plan_dir: Path, head: str) -> None:
    """The old cycle's scope, in the **legacy** (round-numbered) shape.

    A document written before instances existed holds one record per round
    **number**.  Reading it migrates the records into instances 1..4 — the
    very shape ``reset_rounds`` leaves behind: the counter is back at 1, but
    the old cycle's instances are still on disk.
    """
    document = {
        "version": 1,
        "rounds": {
            str(number): {
                "round": number,
                "head_sha": head,
                "changed": list(DISJOINT),
            }
            for number in OLD_ROUNDS
        },
    }
    (plan_dir / "verification_round_scope.json").write_text(
        json.dumps(document, ensure_ascii=False), encoding="utf-8",
    )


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
    plan: Dict[str, Any],
    vp_id: str,
    *,
    status: str = "PASSED",
    round_no: int,
    instance: int,
    covers: Tuple[str, ...] = COVERS,
    head_sha: str = "",
) -> Dict[str, Any]:
    """A verdict as the ledger stores it: its round, its instance, its scope.

    It also carries the plan's **current definition fingerprint** — the
    executor stamps that on every conclusion it records.  A verdict without
    it cannot prove which definition it was earned under, so the resume
    path treats it as "unknown" and **re-runs** the point (the same rule
    :class:`BaseExecutor` applies): a fixture without it would measure
    something production never does.

    2026-12-31: it carries the **HEAD of the tree it was judged on** too
    (``head_sha``).  A conclusion that cannot say which tree it is about is
    "undecidable", and the scope judgement treats that as **invalid** — so
    a fixture without it measures the invalidation path, not the reuse one.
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
        VERDICT_INSTANCE_FIELD: instance,
        "covers_paths": list(covers),
        "definition_fingerprint": definition_fingerprint_for_vp(vp),
        VERDICT_HEAD_SHA_FIELD: head_sha,
    }


async def _runner(vp: Dict[str, Any]) -> Dict[str, Any]:
    """This file does not run verification points — the judgement is the subject."""
    return {"status": "PASSED", "reasons": ["ok"], "evidence": {}}


def _executor(
    plan_dir: Path,
    plan: Dict[str, Any],
    project_dir: Path,
    verdicts: List[Tuple[str, Dict[str, Any]]],
    *,
    round_no: int,
    instance: int,
) -> VerificationExecutor:
    """An executor that knows which round **instance** it is."""
    ex = VerificationExecutor(
        verification_plan=plan,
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


class _RoundStarted(Exception):
    """The round settled on its instance — stop it right there."""


def _instance_the_round_took(
    agent: Any,
    monkeypatch: pytest.MonkeyPatch,
    *,
    round_number: int,
    resume: bool,
    round_instance: int,
) -> int:
    """Drive the production ``run_full_verification``; return the instance.

    The round is stopped right after the instance is settled
    (:meth:`Orchestrator.start_verification_round` is where the round's own
    work begins) — that is the point the instance is decided at, and
    everything after it is the round's own business.
    """
    captured: Dict[str, int] = {}

    def _stop(self: Any, number: int, instance: int) -> None:
        captured["number"] = int(number)
        captured["instance"] = int(instance)
        raise _RoundStarted()

    monkeypatch.setattr(
        verification_agent_module.Orchestrator,
        "start_verification_round",
        _stop,
    )
    with pytest.raises(_RoundStarted):
        agent.run_full_verification(
            round_number=round_number,
            resume=resume,
            round_instance=round_instance,
        )
    return captured["instance"]


# ---------------------------------------------------------------------------
# The fixture: the old cycle is on disk, the new cycle's round 1 has run
# ---------------------------------------------------------------------------


@pytest.fixture
def old_cycle(tmp_path):
    """The old cycle's four rounds (instances 1..4) and the new cycle's round 1.

    That is the state ``reset_rounds`` leaves behind: the counter is back at
    1, the old cycle's instances are still on disk, and the new cycle's
    round 1 has taken a **new** instance (5).
    """
    plan_dir = tmp_path / "plans" / PLAN_ID
    plan_dir.mkdir(parents=True, exist_ok=True)
    repo, heads = _product_repo(tmp_path)

    _write_legacy_scope(plan_dir, heads["old-round-4"])

    # The new cycle's round 1 — a fresh instance, right after the reset.
    new_1 = allocate_round_instance(plan_dir, 1, resume=False)
    record_round_scope(
        plan_dir,
        1,
        instance=new_1,
        head_sha=heads["old-round-4"],
        prev_head_sha=heads["old-round-4"],
        changed=DISJOINT,
    )

    return {
        "plan_dir": plan_dir,
        "project_dir": repo,
        "heads": heads,
        "new_1": new_1,
    }


# ---------------------------------------------------------------------------
# 1. The agent: "no instance given" means "a fresh one", never "that one"
# ---------------------------------------------------------------------------


def test_the_old_cycle_kept_its_own_instances(old_cycle):
    """The fixture is the incident's starting state.

    The old cycle's rounds 1..4 hold instances 1..4 — the same **numbers**
    the new cycle's rounds will use, and the reason a round number cannot
    be an identity.
    """
    instances = load_round_instances(old_cycle["plan_dir"])

    old = {
        instance: record.get("round")
        for instance, record in instances.items()
        if instance <= len(OLD_ROUNDS)
    }
    assert old == {1: 1, 2: 2, 3: 3, 4: 4}, (
        f"the old cycle's instances must be on disk as they were: {instances!r}"
    )
    assert old_cycle["new_1"] == 5, (
        "the new cycle's round 1 is a **new** instance, not the old round 1: "
        f"{old_cycle['new_1']!r}"
    )


def test_without_an_instance_the_agent_allocates_a_fresh_one(old_cycle, monkeypatch):
    """``round_instance=0`` + ``resume=True`` → a **new** instance.

    This is the exact shape the in-process manual ``/start`` used to hand
    down: no instance, and ``resume=True`` because the round number is
    greater than 1 (the verdict cache is kept).  The old code read
    ``resume`` as "continue that instance" and took the **old cycle's round
    2** — instance 2.
    """
    agent = verification_agent_module.Orchestrator(
        old_cycle["plan_dir"],
        old_cycle["project_dir"],
        coding_tool=object(),
    )

    instance = _instance_the_round_took(
        agent, monkeypatch,
        round_number=2,
        resume=True,
        round_instance=0,
    )

    assert instance == 6, (
        "a brand new round 2 must take a NEW instance (6) — not the old "
        f"cycle's round 2 (instance {OLD_ROUND_TWO_INSTANCE}): {instance!r}"
    )
    assert instance != OLD_ROUND_TWO_INSTANCE, (
        "the old cycle's round 2 instance must not be taken over by the new "
        f"cycle's round 2: {instance!r}"
    )


def test_the_round_that_continues_one_keeps_its_instance(old_cycle, monkeypatch):
    """The other direction: a round that really continues one keeps it.

    The instance is handed down by the caller (the loop path's
    ``continue_instance``, the worker's env) — so the agent uses the number
    it was given and does **not** allocate a second one.
    """
    agent = verification_agent_module.Orchestrator(
        old_cycle["plan_dir"],
        old_cycle["project_dir"],
        coding_tool=object(),
    )

    instance = _instance_the_round_took(
        agent, monkeypatch,
        round_number=1,
        resume=True,
        round_instance=old_cycle["new_1"],
    )

    assert instance == old_cycle["new_1"], (
        "a continued round must keep the instance it already had: "
        f"{instance!r}"
    )
    allocated = load_round_instances(old_cycle["plan_dir"])
    assert max(allocated) == old_cycle["new_1"], (
        "a continued round must not allocate a second instance: "
        f"{sorted(allocated)}"
    )


def test_a_resume_keeps_the_instance_it_already_had(old_cycle):
    """``allocate_round_instance(..., resume=True)`` → the **same** instance.

    The reverse direction of the rule: a round that really continues one
    keeps the instance it already had — it does **not** take a new one.

    And it does not take the **old cycle's** one either, even though the
    two share a round number: the instances are monotonic, so the
    greatest instance under that round number is the new cycle's.
    """
    plan_dir = old_cycle["plan_dir"]
    new_2 = allocate_round_instance(plan_dir, 2, resume=False)

    resumed = allocate_round_instance(plan_dir, 2, resume=True)

    assert new_2 == 6, new_2
    assert resumed == new_2, (
        "a resumed round keeps the instance it already had: "
        f"{resumed!r} != {new_2!r}"
    )
    assert resumed != OLD_ROUND_TWO_INSTANCE, (
        "a resumed round must not take the OLD cycle's same-numbered "
        f"instance: {resumed!r}"
    )
    instances = load_round_instances(plan_dir)
    assert max(instances) == new_2, (
        "a resumed round must not allocate a second instance: "
        f"{sorted(instances)}"
    )


def test_the_previous_round_of_the_new_instance_is_the_new_cycle_round_one(
    old_cycle,
):

    """"The previous round" is read off the **execution order**.

    The new cycle's round 2 (instance 6) follows the new cycle's round 1
    (instance 5) — not the old cycle's round 4 (instance 4) and not the old
    cycle's round 1 (instance 1), which is what a same-round-number lookup
    would have found.
    """
    new_2 = allocate_round_instance(old_cycle["plan_dir"], 2, resume=False)
    instances = load_round_instances(old_cycle["plan_dir"])

    previous = previous_round_instance(instances, new_2)

    assert new_2 == 6, new_2
    assert previous == old_cycle["new_1"], (
        "the previous round is the new cycle's round 1 (instance 5), not the "
        f"old cycle's round 1 (instance 1): {previous!r}"
    )


# ---------------------------------------------------------------------------
# 2. The judgement: the old cycle's round 2 is not "this round's own answer"
# ---------------------------------------------------------------------------


def test_the_old_cycles_passed_is_not_this_rounds_own_conclusion(old_cycle):
    """The old cycle's round 2 must not silence this round's verification point.

    Under the old instance (2) the old cycle's PASSED sat in the round's own
    bucket → ``already_concluded_this_round`` → the point was **not
    dispatched**.  Under the new instance (6) it is the **previous** round's
    conclusion: a reuse *candidate*, judged by the reuse criteria — never
    "this round already answered it".
    """
    plan_dir = old_cycle["plan_dir"]
    new_2 = allocate_round_instance(plan_dir, 2, resume=False)

    ex = _executor(
        plan_dir,
        _plan("VP-038"),
        old_cycle["project_dir"],
        [
            # The old cycle's round 2 — the trap.
            (
                "VP-038",
                _verdict(
                    _plan("VP-038"), "VP-038", round_no=2,
                    instance=OLD_ROUND_TWO_INSTANCE,
                    head_sha=old_cycle["heads"]["new-round-1"],
                ),
            ),
        ],
        round_no=2,
        instance=new_2,
    )

    bucket = ex._current_round_bucket()
    assert "VP-038" not in bucket, (
        "the old cycle's round 2 must not be in this round's own bucket: "
        f"{bucket!r}"
    )
    assert "VP-038" not in ex._current_round_verdicts(), (
        "nor in this round's own verdicts: "
        f"{ex._current_round_verdicts()!r}"
    )

    payload = ex._run_reuse_preflight()
    reasons = {
        str(entry["vp_id"]): str(entry["reason"])
        for entry in payload["decisions"]
    }
    assert reasons["VP-038"] != REUSE_REASON_ALREADY_CONCLUDED, (
        "the old cycle's PASSED must not pose as this round's own conclusion: "
        f"{reasons!r}"
    )


def test_under_the_old_instance_the_verdict_did_silence_the_point(old_cycle):
    """The negative control: the OLD instance really did silence the point.

    Without this, the test above could pass for the wrong reason — e.g.
    because the verdict was never loaded at all.  Under instance 2 (the old
    cycle's round 2) the very same verdict IS read as "this round already
    answered it".
    """
    plan_dir = old_cycle["plan_dir"]

    ex = _executor(
        plan_dir,
        _plan("VP-038"),
        old_cycle["project_dir"],
        [
            (
                "VP-038",
                _verdict(
                    _plan("VP-038"), "VP-038", round_no=2,
                    instance=OLD_ROUND_TWO_INSTANCE,
                    head_sha=old_cycle["heads"]["new-round-1"],
                ),
            ),
        ],
        round_no=2,
        instance=OLD_ROUND_TWO_INSTANCE,
    )

    payload = ex._run_reuse_preflight()
    reasons = {
        str(entry["vp_id"]): str(entry["reason"])
        for entry in payload["decisions"]
    }
    assert reasons["VP-038"] == REUSE_REASON_ALREADY_CONCLUDED, (
        "the negative control must reproduce the old behaviour: "
        f"{reasons!r}"
    )


# ---------------------------------------------------------------------------
# 3. The production route: the in-process manual /start hands an instance down
# ---------------------------------------------------------------------------


def _clear_memory(plan_id: str) -> None:
    """Forget every in-memory trace of this plan — the "restart"."""
    server_mod._verification_state.pop(plan_id, None)
    server_mod._verification_legacy_state.pop(plan_id, None)
    server_mod._verification_locks.pop(plan_id, None)
    server_mod._verification_handles.pop(plan_id, None)
    try:
        server_mod._release_verification_connection(plan_id)
    except Exception:  # noqa: BLE001 — a plan without a connection is fine
        pass


@pytest.fixture
def plan_env(tmp_path, monkeypatch):
    """A plan whose last round FINISHED — so the next start is round 2.

    The round is finished (not interrupted), so the start that follows runs
    the **next** round and is **not** a resume: exactly the shape of the
    incident's new cycle's round 2.
    """
    from state_machine.db.connection import open as open_db
    from state_machine.db.schema import migrate
    from state_machine.repositories.verification_repository import (
        VerificationRepository,
    )
    from tests.fixtures.authority_harness import insert_plan_routing_row

    plans_root = tmp_path / "plans"
    plans_root.mkdir()
    db_path = tmp_path / "state.db"
    plan_dir = plans_root / PLAN_ID
    plan_dir.mkdir()
    project_dir = tmp_path / "project"
    project_dir.mkdir()

    # The operator's own state database is never touched.
    monkeypatch.setenv("PDT_STATE_DB_PATH", str(db_path))
    monkeypatch.setattr(server_mod, "PLANS_DIR", plans_root)
    monkeypatch.setattr(
        server_mod, "_state_db_path", lambda *a, **k: db_path,
    )
    monkeypatch.setattr(
        server_mod, "_plan_dir", lambda pid: plans_root / pid,
    )

    conn = open_db(str(db_path))
    try:
        migrate(conn)
        insert_plan_routing_row(
            conn,
            PLAN_ID,
            current_phase="verification_failed",
            updated_at="2026-12-25T00:00:00",
        )
        conn.execute(
            "INSERT INTO plan_execution (plan_id, attempt_count, project_dir, "
            "exec_status, updated_at) VALUES (?, ?, ?, ?, ?)",
            (PLAN_ID, 1, str(project_dir), "completed", "2026-12-25T00:00:00"),
        )
        # The last round FINISHED (failed) — the next start is the NEXT
        # round, and it is NOT a resume of an interrupted one.
        VerificationRepository(conn).insert(
            PLAN_ID, "failed", round=1, max_rounds=3,
        )
        conn.commit()
    finally:
        conn.close()

    _clear_memory(PLAN_ID)
    yield {
        "plan_dir": plan_dir,
        "project_dir": project_dir,
        "db_path": db_path,
        "plans_root": plans_root,
    }
    _clear_memory(PLAN_ID)


class _FakeOrchestrator:
    """The orchestrator the in-process round talks to.

    It records what the round was handed — that is the whole question this
    file asks of the route: **did the round get an instance?**
    """

    def __init__(self, plan_dir: Any, project_dir: Any, **kwargs: Any) -> None:
        self.plan_dir = plan_dir
        self.project_dir = project_dir
        self.calls: List[Dict[str, Any]] = []

    def start_verification_cycle(self, **kwargs: Any) -> Dict[str, Any]:
        self.calls.append(dict(kwargs))
        return {"overall_status": "PASSED"}

    def check_cycle_conditions(
        self, report: Dict[str, Any], round_number: int = 0,
    ) -> Dict[str, Any]:
        return {"status": "passed", "repair_tasks": [], "stop_reason": None}


def test_the_manual_in_process_start_hands_a_fresh_instance_down(
    plan_env, monkeypatch,
):
    """``POST /start`` (in-process) hands the round its **own** instance.

    This walks the production route
    (:func:`routes.verification.start_verification`) — the one a human's
    ``POST /start`` reaches — with the round itself stubbed out: the
    question is what the round was **handed**, not what it concluded.

    Before the fix the route passed no instance at all, and the agent
    allocated one with ``resume=True`` — which is how the fresh round 2
    ended up on the old cycle's round 2.
    """
    plan_dir = plan_env["plan_dir"]

    # The old cycle's instances are on disk (the reset's leftovers).
    _write_legacy_scope(plan_dir, "sha-of-old-round-4")
    # The new cycle's round 1 already ran — it took a new instance.
    new_1 = allocate_round_instance(plan_dir, 1, resume=False)
    record_round_scope(
        plan_dir, 1, instance=new_1,
        head_sha="sha-of-old-round-4", prev_head_sha="sha-of-old-round-4",
        changed=DISJOINT,
    )

    created: List[_FakeOrchestrator] = []

    def _factory(plan_dir_: Any, project_dir: Any, **kwargs: Any) -> _FakeOrchestrator:
        fake = _FakeOrchestrator(plan_dir_, project_dir, **kwargs)
        created.append(fake)
        return fake

    monkeypatch.setattr(server_mod, "VerificationOrchestrator", _factory)
    monkeypatch.setattr(
        server_mod, "create_coding_tool",
        lambda *a, **k: object(),
    )

    request = server_mod.StartVerificationRequest(auto_fix=False)
    answer = routes_verification.start_verification(PLAN_ID, request)

    status = getattr(answer, "status_code", 200)
    assert status < 400, (
        f"the start was refused (status={status!r}, body={answer!r})"
    )
    assert answer["round"] == 2, (
        "the start must run the NEXT round (2), and it is not a resume: "
        f"{answer.get('round')!r}"
    )
    assert answer["resumed"] is False, (
        f"this start is not a resume: {answer.get('resumed')!r}"
    )

    # The round runs in a thread — wait for it.
    thread = server_mod._verification_legacy_state.get(PLAN_ID, {}).get("thread")
    if thread is not None:
        thread.join(timeout=30)

    assert created, "the in-process round must have built its orchestrator"
    calls = created[-1].calls
    assert calls, "the round must have been started"
    handed = calls[-1]

    assert "round_instance" in handed, (
        "the in-process start must hand the round its instance — without one "
        f"the agent has to guess, and it guessed the OLD cycle's round 2: "
        f"{handed!r}"
    )
    assert handed["round_instance"] == 6, (
        "the round must take a NEW instance (6), not the old cycle's round 2 "
        f"(instance {OLD_ROUND_TWO_INSTANCE}): {handed!r}"
    )
    # The verdict-cache semantics are unchanged: round 2 still inherits the
    # cache.  That is a DIFFERENT question from "which instance is mine".
    assert handed["resume"] is True, (
        f"the verdict-cache semantics must not change: {handed!r}"
    )
