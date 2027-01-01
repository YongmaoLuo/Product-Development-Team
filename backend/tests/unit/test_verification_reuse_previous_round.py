"""The reuse source is **the previous round** — the instance, not the number.

The rule (2026-12-25)
---------------------
"上一轮" means **the round instance that ran immediately before this one**.
The round *number* is not that: ``reset_rounds`` puts the counter back to 1,
so the same number then names two different rounds.  The 2026-12-24
content-hub incident is exactly this: after the counter was reset, round 3
took its "already concluded" verdict from an **older** cycle's round 3, so a
verification point that had just FAILED in the round before it was never
dispatched at all — the round passed on a verdict about a tree it never
measured.

So:

* the reuse source is **one** instance — the one right before this one;
* "this round already answered it" means **this instance** answered it;
* the handover to the worker carries the **previous instance's** verdicts
  (plus this instance's own, when the round really continues one).

What this file pins:

1. the content-hub reproduction — after the reset, each new round reads the
   round that ran before **it**, not the round with the highest number;
2. two instances with the **same** round number do not share a bucket;
3. the handover is by instance;
4. the scope records and the change set are by instance;
5. old verdicts (written before instances existed) are never taken for
   "this round's own conclusion".

Test command::

    cd backend && python3 -m pytest tests/unit/test_verification_reuse_previous_round.py -v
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
    REUSE_REASON_REUSED_FROM_ROUND,
    REUSED_FROM_ROUND_FIELD,
    VERDICT_INSTANCE_FIELD,
    VerificationExecutor,
    definition_fingerprint_for_vp,
)
from verification_round_scope import (  # noqa: E402
    allocate_round_instance,
    load_round_instances,
    record_round_scope,
)
from verification_scope_fingerprint import (  # noqa: E402
    SCOPE_DIGESTS_FIELD,
    scope_digests,
)

pytestmark = pytest.mark.unit

PLAN_ID = "reuse-previous-round"

#: The rounds of the **old** cycle — the ones that ran before the counter
#: was reset.  Their instances are 1..4.
OLD_ROUNDS = (1, 2, 3, 4)

#: The scope the conclusions are responsible for.
COVERS = ("backend/verification/module.py",)

#: A change outside that scope and outside the shared surface.
DISJOINT = ("backend/server.py",)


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

    The scope the conclusions claim (``backend/verification/``) has to
    exist in the tree: a scope that points at a path the tree does not
    have is refused (fail closed) — which is a different question from the
    one this file asks.
    """
    repo = tmp_path / "product"
    repo.mkdir()
    _git(repo, "init", "-q")
    _git(repo, "config", "user.email", "reuse@example.com")
    _git(repo, "config", "user.name", "Reuse Test")
    heads: Dict[str, str] = {}
    for label in ("old-round-1", "old-round-4", "new-round-1"):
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


def _record_round(plan_dir: Path, round_no: int, head: str) -> int:
    """Record one round's scope and return the instance it took.

    The instance is **allocated** (not derived from the round number): the
    counter can be reset, so the same number names two different rounds and
    only the instance tells them apart.
    """
    instance = allocate_round_instance(plan_dir, round_no, resume=False)
    record_round_scope(
        plan_dir,
        round_no,
        instance=instance,
        head_sha=head,
        prev_head_sha=head,
        changed=DISJOINT,
    )
    return instance


# ---------------------------------------------------------------------------
# 1. The content-hub reproduction
# ---------------------------------------------------------------------------


@pytest.fixture
def content_hub(tmp_path):
    """The 2026-12-24 incident, rebuilt.

    * the **old** cycle ran rounds 1..4 (instances 1..4).  ``VP-X`` passed in
      the old round 3 **and** in the old round 4;
    * the counter was reset to 1, so the **new** cycle starts at round 1
      again — instance 5.  Its previous round is the old round 4;
    * the new round 2 (instance 6) runs after it, and ``VP-Y`` **fails**
      there;
    * the new round 3 (instance 7) runs after that.
    """
    plan_dir = tmp_path / "plans" / PLAN_ID
    plan_dir.mkdir(parents=True, exist_ok=True)
    repo, heads = _product_repo(tmp_path)

    old: Dict[int, int] = {}
    for round_no in OLD_ROUNDS:
        old[round_no] = _record_round(plan_dir, round_no, heads[f"old-round-1"])

    # The counter was reset: the new cycle's round 1 is a **new** instance.
    new_1 = _record_round(plan_dir, 1, heads["old-round-4"])
    new_2 = _record_round(plan_dir, 2, heads["new-round-1"])
    new_3 = _record_round(plan_dir, 3, heads["new-round-1"])

    return {
        "plan_dir": plan_dir,
        "project_dir": repo,
        "old": old,
        "new_1": new_1,
        "new_2": new_2,
        "new_3": new_3,
    }


def test_after_the_reset_the_previous_round_is_the_old_round_four(content_hub):
    """The new round 1 reuses from the old round **4** — and from nothing else.

    The old cycle's round 3 also passed ``VP-X``.  It is **not** the
    previous round — the old round 4 ran after it — so it is not a source.
    """
    plan_dir = content_hub["plan_dir"]
    old = content_hub["old"]
    ex = _executor(
        plan_dir,
        _plan("VP-X"),
        content_hub["project_dir"],
        [
            ("VP-X", _verdict("VP-X", project_dir=content_hub["project_dir"], round_no=4, instance=old[4])),
            ("VP-X", _verdict("VP-X", project_dir=content_hub["project_dir"], round_no=3, instance=old[3])),
        ],
        round_no=1,
        instance=content_hub["new_1"],
    )

    reused = ex._seed_reused_verdicts_for_current_round()

    assert reused == {"VP-X"}, f"{reused!r}"
    assert ex.reused_verdict_sources() == {"VP-X": 4}, (
        "the source is the previous round — the old round 4 — not the old "
        f"round 3: {ex.reused_verdict_sources()!r}"
    )


def test_the_new_round_two_reads_the_new_round_one_not_the_old_round_four(
    content_hub,
):
    """The new round 2's previous round is the new round **1**.

    The old round 4 has a conclusion too, and its round number (4) is
    higher than the new round 2's (2) — but "the previous round" is a
    question about **execution order**, not about the number.
    """
    plan_dir = content_hub["plan_dir"]
    old = content_hub["old"]
    ex = _executor(
        plan_dir,
        _plan("VP-X"),
        content_hub["project_dir"],
        [
            # The old round 4's conclusion is on disk.
            ("VP-X", _verdict("VP-X", project_dir=content_hub["project_dir"], round_no=4, instance=old[4])),
            # The new round 1 concluded it too.
            ("VP-X", _verdict("VP-X", project_dir=content_hub["project_dir"], round_no=1, instance=content_hub["new_1"])),
        ],
        round_no=2,
        instance=content_hub["new_2"],
    )

    reused = ex._seed_reused_verdicts_for_current_round()

    assert reused == {"VP-X"}, f"{reused!r}"
    assert ex.reused_verdict_sources() == {"VP-X": 1}, (
        "the source is the new round 1 — the round that ran immediately "
        f"before this one: {ex.reused_verdict_sources()!r}"
    )


def test_a_point_that_failed_in_the_previous_round_runs_again(content_hub):
    """A FAILED conclusion of the previous round is not "already concluded".

    The incident: ``VP-Y`` FAILED in the new round 2.  In the new round 3
    an **older** cycle's round 3 had a PASSED for it, and that PASSED was
    taken for "this round already answered it" — so the point was never
    dispatched.  Here it must run again.
    """
    plan_dir = content_hub["plan_dir"]
    old = content_hub["old"]
    ex = _executor(
        plan_dir,
        _plan("VP-Y"),
        content_hub["project_dir"],
        [
            # The previous round (the new round 2) FAILED it.
            ("VP-Y", _verdict("VP-Y", project_dir=content_hub["project_dir"], status="FAILED", round_no=2,
                              instance=content_hub["new_2"])),
            # The old cycle's round 3 PASSED it — that is the trap.
            ("VP-Y", _verdict("VP-Y", project_dir=content_hub["project_dir"], round_no=3, instance=old[3])),
        ],
        round_no=3,
        instance=content_hub["new_3"],
    )

    payload = ex._run_reuse_preflight()

    reasons = {
        str(entry["vp_id"]): str(entry["reason"])
        for entry in payload["decisions"]
    }
    assert reasons["VP-Y"] != REUSE_REASON_ALREADY_CONCLUDED, (
        "the older cycle's PASSED must not pose as this round's own "
        f"conclusion: {reasons!r}"
    )
    assert payload["counts"]["reused"] == 0, (
        "a FAILED conclusion of the previous round is not reused: "
        f"{payload['counts']!r}"
    )
    assert payload["decisions"][0]["reused_from_round"] is None, (
        "no source round is named for a point that has to run again: "
        f"{payload['decisions']!r}"
    )


def test_an_older_rounds_verdict_never_enters_the_current_round_bucket(
    content_hub,
):
    """The current round's bucket holds **this instance's** verdicts only.

    The old cycle's round 3 and the new cycle's round 3 share a round
    **number**; they are two different rounds, and the old one's verdict
    must not be reachable as "this round's own conclusion".
    """
    plan_dir = content_hub["plan_dir"]
    old = content_hub["old"]
    ex = _executor(
        plan_dir,
        _plan("VP-Y"),
        content_hub["project_dir"],
        [
            ("VP-Y", _verdict("VP-Y", project_dir=content_hub["project_dir"], round_no=3, instance=old[3])),
            ("VP-Y", _verdict("VP-Y", project_dir=content_hub["project_dir"], round_no=3, instance=content_hub["new_3"])),
        ],
        round_no=3,
        instance=content_hub["new_3"],
    )

    bucket = ex._current_round_bucket()

    assert set(bucket) == {"VP-Y"}, f"{bucket!r}"
    assert bucket["VP-Y"][VERDICT_INSTANCE_FIELD] == content_hub["new_3"], (
        "the bucket must hold this instance's verdict — the old cycle's "
        f"round 3 is a different round: {bucket!r}"
    )
    assert old[3] in ex._verdicts_by_instance, (
        "the old cycle's round is still on record — in **its own** bucket: "
        f"{sorted(ex._verdicts_by_instance)}"
    )
    assert (
        ex._verdicts_by_instance[old[3]]["VP-Y"][VERDICT_INSTANCE_FIELD]
        == old[3]
    ), f"{ex._verdicts_by_instance[old[3]]!r}"


# ---------------------------------------------------------------------------
# 2. Two instances, one round number
# ---------------------------------------------------------------------------


def test_two_instances_with_the_same_round_number_do_not_share_a_bucket(
    content_hub,
):
    """Same round number, two instances: the verdicts do not overwrite.

    ``_verdicts`` keeps the latest verdict per verification point (that is
    the history's shape), but the **instance buckets** keep both — the
    reuse judgement reads the buckets, and a verdict that overwrote
    another one would be read as the wrong round's conclusion.
    """
    plan_dir = content_hub["plan_dir"]
    old = content_hub["old"]
    ex = _executor(
        plan_dir,
        _plan("VP-X"),
        content_hub["project_dir"],
        [
            ("VP-X", _verdict("VP-X", project_dir=content_hub["project_dir"], status="FAILED", round_no=3,
                              instance=old[3])),
            ("VP-X", _verdict("VP-X", project_dir=content_hub["project_dir"], status="PASSED", round_no=3,
                              instance=content_hub["new_3"])),
        ],
        round_no=3,
        instance=content_hub["new_3"],
    )

    assert ex._verdicts_by_instance[old[3]]["VP-X"]["status"] == "FAILED", (
        "the older instance keeps its own conclusion: "
        f"{ex._verdicts_by_instance[old[3]]!r}"
    )
    assert (
        ex._verdicts_by_instance[content_hub["new_3"]]["VP-X"]["status"]
        == "PASSED"
    ), f"{ex._verdicts_by_instance[content_hub['new_3']]!r}"


# ---------------------------------------------------------------------------
# 3. The handover is by instance
# ---------------------------------------------------------------------------


def _state_db(db_path: Path, entries: List[Dict[str, Any]]) -> Path:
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


def test_the_handover_carries_the_previous_instance_only(content_hub, tmp_path):
    """A fresh round is handed the **previous instance's** verdicts.

    Not the current instance's (it has concluded nothing yet), and not the
    older instances' (they are not the previous round).
    """
    plan_dir = content_hub["plan_dir"]
    old = content_hub["old"]
    db_path = _state_db(
        tmp_path / "state.db",
        [
            _verdict("VP-X", project_dir=content_hub["project_dir"], round_no=4, instance=old[4]),
            _verdict("VP-Y", project_dir=content_hub["project_dir"], round_no=1, instance=content_hub["new_1"]),
        ],
    )

    sidecar = routes_verification._write_worker_resume_verdicts(
        str(db_path), PLAN_ID, 1, include_current_round=False,
        round_instance=content_hub["new_2"], plan_dir=plan_dir,
    )
    assert sidecar, "the parent must hand the verdicts over"
    handed = json.loads(Path(sidecar).read_text(encoding="utf-8"))

    assert {v["vp_id"] for v in handed} == {"VP-Y"}, (
        "only the previous instance's verdicts are handed over: "
        f"{handed!r}"
    )
    assert all(v[VERDICT_INSTANCE_FIELD] == content_hub["new_1"]
               for v in handed), (
        "every handed-over entry carries the instance it belongs to: "
        f"{handed!r}"
    )


def test_a_continued_round_is_handed_its_own_verdicts_too(content_hub, tmp_path):
    """A round that **continues** one is handed that instance's verdicts.

    It is the round that was cut short: the conclusions it reached before
    the interruption are still **its own**, and they must go back to it.
    """
    plan_dir = content_hub["plan_dir"]
    db_path = _state_db(
        tmp_path / "state.db",
        [
            _verdict("VP-X", project_dir=content_hub["project_dir"], round_no=1, instance=content_hub["new_1"]),
            _verdict("VP-Y", project_dir=content_hub["project_dir"], round_no=2, instance=content_hub["new_2"]),
        ],
    )

    sidecar = routes_verification._write_worker_resume_verdicts(
        str(db_path), PLAN_ID, 2, include_current_round=True,
        round_instance=content_hub["new_2"], plan_dir=plan_dir,
    )
    assert sidecar
    handed = json.loads(Path(sidecar).read_text(encoding="utf-8"))

    assert {v["vp_id"] for v in handed} == {"VP-X", "VP-Y"}, (
        "a continued round is handed the previous instance's verdicts and "
        f"its own: {handed!r}"
    )


def test_the_worker_view_is_the_instance_not_the_round_number(
    content_hub, tmp_path,
):
    """The worker's current-round view is the **instance's**.

    The old cycle's round 3 and the new cycle's round 3 share a round
    number; the view must not mix them.
    """
    plan_dir = content_hub["plan_dir"]
    old = content_hub["old"]
    db_path = _state_db(
        tmp_path / "state.db",
        [
            _verdict("VP-X", project_dir=content_hub["project_dir"], round_no=3, instance=old[3]),
            _verdict("VP-Y", project_dir=content_hub["project_dir"], round_no=3, instance=content_hub["new_3"]),
        ],
    )

    sidecar = routes_verification._write_worker_resume_verdicts(
        str(db_path), PLAN_ID, 3, include_current_round=True,
        round_instance=content_hub["new_3"], plan_dir=plan_dir,
    )
    assert sidecar

    env = {
        verification_worker.ENV_PLAN_ID: PLAN_ID,
        verification_worker.ENV_EPOCH: "1",
        verification_worker.ENV_TOKEN: "token-previous-round",
        verification_worker.ENV_PLAN_DIR: str(plan_dir),
        verification_worker.ENV_ROUND: "3",
        verification_worker.ENV_ROUND_INSTANCE: str(content_hub["new_3"]),
        verification_worker.ENV_RESUME: "1",
        verification_worker.ENV_RESUME_VERDICTS: str(sidecar),
    }
    config = verification_worker.WorkerConfig.from_env(env)
    emitter = executor_facts.FactEmitter(plan_dir, config.epoch, config.seq_start)
    context = verification_worker.WorkerContext(config=config, emitter=emitter)
    repo = verification_worker.FactVerifRepo(context)

    view = repo._load_resume_verdicts()
    assert {v["vp_id"] for v in view} == {"VP-Y"}, (
        "the current-round view is this instance's — the old cycle's round 3 "
        f"is a different round: {view!r}"
    )


# ---------------------------------------------------------------------------
# 4. The scope records are by instance
# ---------------------------------------------------------------------------


def test_the_same_round_number_does_not_overwrite_the_other_scope(
    content_hub,
):
    """A new round 1 does not overwrite the old cycle's round 1 record.

    The scope records are where the instances live; a round number that
    repeats must not take the older record's place — the change set of the
    previous instance would then be computed against the wrong tree.
    """
    instances = load_round_instances(content_hub["plan_dir"])

    assert len(instances) == len(OLD_ROUNDS) + 3, (
        f"every round instance keeps its own record: {sorted(instances)}"
    )
    old_one = [
        instance
        for instance, record in instances.items()
        if record.get("round") == 1
    ]
    assert len(old_one) == 2, (
        "round 1 ran twice — the old cycle's and the new cycle's — and "
        f"both are on record: {instances!r}"
    )
    old_record = instances[content_hub["old"][1]]
    new_record = instances[content_hub["new_1"]]
    assert old_record["head_sha"] != new_record["head_sha"], (
        "the two round 1s measured different trees: "
        f"{old_record!r} / {new_record!r}"
    )


def test_the_change_set_is_computed_from_the_previous_instance(content_hub):
    """The change set starts at the **previous instance's** commit.

    The previous instance of the new round 2 is the new round 1 — not the
    old round 4, whose commit is a different tree.
    """
    ex = _executor(
        content_hub["plan_dir"],
        _plan("VP-X"),
        content_hub["project_dir"],
        [],
        round_no=2,
        instance=content_hub["new_2"],
    )

    records = ex._reuse_instance_records()
    head = ex._candidate_head_sha(content_hub["new_1"], records)

    assert head == records[content_hub["new_1"]]["head_sha"], (
        "the change set starts at the previous instance's own commit: "
        f"{head!r}"
    )
    assert head != records[content_hub["old"][4]]["head_sha"], (
        "the old round 4 measured a different tree — its commit must not be "
        f"the baseline: {head!r}"
    )


# ---------------------------------------------------------------------------
# 5. Old data: no instance, no identity
# ---------------------------------------------------------------------------


def test_a_legacy_verdict_is_never_this_rounds_own_conclusion(content_hub):
    """A verdict written before instances existed is not "this round's".

    It carries no instance, so it cannot be placed: it is neither a reuse
    source nor a current-round conclusion.  A round that treats it as its
    own would skip a verification point it never ran.
    """
    plan_dir = content_hub["plan_dir"]
    ex = _executor(
        plan_dir,
        _plan("VP-Z"),
        content_hub["project_dir"],
        [
            # No instance field: the old format.
            ("VP-Z", {
                "vp_id": "VP-Z",
                "status": "PASSED",
                "reasons": ["PASSED in round 3"],
                "evidence": {},
                "round": 3,
                "covers_paths": list(COVERS),
            }),
        ],
        round_no=3,
        instance=content_hub["new_3"],
    )

    payload = ex._run_reuse_preflight()

    reasons = {
        str(entry["vp_id"]): str(entry["reason"])
        for entry in payload["decisions"]
    }
    assert reasons["VP-Z"] != REUSE_REASON_ALREADY_CONCLUDED, (
        "a verdict with no instance must not pose as this round's own "
        f"conclusion: {reasons!r}"
    )
    assert payload["counts"]["reused"] == 0, (
        "a verdict with no instance is not a reuse source: "
        f"{payload['counts']!r}"
    )
