"""Every verdict that reaches the ledger must carry the round **instance**.

Why the instance and not the round number
------------------------------------------
The counter can be reset (``reset_rounds``), so the same round *number*
names two different rounds.  The **instance** is the identity: it is
allocated per round and never repeats.  Both sides of the handover bucket
by it — the executor's instance buckets answer "this round already
concluded it" (current instance) and "what may be reused" (the previous
instance).

A verdict that reaches the ledger **without** an instance cannot be placed
at all: :func:`verification_round_scope.instance_of_verdict` falls back to
the round number, and a round number that two rounds share places
nothing.  A verdict it cannot place is neither a reuse source nor a
current-round conclusion.  The safe side is "re-run" — which is exactly
what the round then does with everything, every time.

The two writers that dropped it
-------------------------------
* :meth:`VerificationExecutor._record_result` — the **production** path
  (``BaseExecutor.run`` → one verdict per verification point).  It stamps
  the instance onto the verdict it is about to write
  (``_stamp_round``) and then copies the fields into the ledger payload
  by hand — the instance was not among them.
* :meth:`verification_agent.Orchestrator._record_rerun_verdict` — the
  re-run's verdict.  Same shape: the stamp is there
  (``_stamp_rerun_verdict`` → ``executor._stamp_round``), the payload is
  not.

What this file pins
--------------------
1. both writers put the instance into the payload they hand to the ledger;
2. the handover is by instance, end to end — the parent writes the entry
   the executor produced, the worker reads it back;
3. the reuse judgement finds the previous instance's conclusion in the
   bucket the executor itself filled;
4. the ledger writers carry **the same** key set — the invariant that
   keeps the next writer from dropping the next field.

Test command::

    cd backend && python3 -m pytest tests/unit/test_verification_verdict_instance_persist.py -v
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
from verification_agent import VerificationAgent  # noqa: E402
from verification_executor import (  # noqa: E402
    VERDICT_INSTANCE_FIELD,
    VERDICT_ROUND_FIELD,
    VerificationExecutor,
)
from verification_round_scope import (  # noqa: E402
    allocate_round_instance,
    record_round_scope,
)
from vp_split import VpSplitter  # noqa: E402

pytestmark = pytest.mark.unit

PLAN_ID = "verdict-instance-persist"

#: The scope the conclusions are responsible for.
COVERS = ("backend/verification/module.py",)

#: A change outside that scope and outside the shared surface — so the
#: conclusion may be reused.
DISJOINT = ("backend/server.py",)


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


class _FakeRepo:
    """The ledger's surface, captured: what was written, in order."""

    def __init__(self) -> None:
        self.appended: List[Tuple[str, Dict[str, Any]]] = []

    def summary(self, plan_id: str) -> Optional[Dict[str, Any]]:
        return None

    def append_verdict(self, plan_id: str, payload: Dict[str, Any]) -> None:
        self.appended.append((plan_id, payload))

    def update_progress_state(self, *args: Any, **kwargs: Any) -> None:
        return None

    @property
    def payloads(self) -> List[Dict[str, Any]]:
        return [payload for _, payload in self.appended]


def _verdict(status: str = "PASSED") -> Dict[str, Any]:
    """A verdict as the engine produces it (schema: status / reasons / evidence)."""
    return {"status": status, "reasons": [f"{status} here"], "evidence": {}}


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
                "test_command": "pytest tests/test_x.py",
                "covers_paths": list(COVERS),
            }
            for vp_id in vp_ids
        ],
        "criteria": [{"id": "AC-001", "text": "系统可用"}],
    }


def _git(repo: Path, *args: str) -> str:
    out = subprocess.run(
        ["git", *args],
        cwd=str(repo),
        capture_output=True,
        text=True,
        check=True,
    )
    return out.stdout.strip()


def _product_repo(tmp_path) -> Tuple[Path, str]:
    """A real git tree — the live change set is computed against it.

    The scope the conclusions claim (``backend/verification/``) has to
    exist in the tree: a scope that points at a path the tree does not
    have is refused (fail closed), which is a different question from the
    one this file asks.
    """
    repo = tmp_path / "product"
    repo.mkdir()
    _git(repo, "init", "-q")
    _git(repo, "config", "user.email", "instance@example.com")
    _git(repo, "config", "user.name", "Instance Test")
    scope = repo / "backend" / "verification" / "module.py"
    scope.parent.mkdir(parents=True, exist_ok=True)
    scope.write_text("scoped\n", encoding="utf-8")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", "tree")
    return repo, _git(repo, "rev-parse", "HEAD")


def _record_round(plan_dir: Path, round_no: int, head: str) -> int:
    """Record one round's scope and return the instance it took."""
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


def _executor(
    plan_dir: Path,
    plan: Dict[str, Any],
    project_dir: Path,
    repo: Any,
    *,
    round_no: int,
    instance: int,
) -> VerificationExecutor:
    """An executor that knows which round **instance** it is."""
    return VerificationExecutor(
        verification_plan=plan,
        plan_id=PLAN_ID,
        plan_dir=plan_dir,
        sub_agent_runner=lambda vp: _verdict("PASSED"),
        verif_repo=repo,
        round_no=round_no,
        round_instance=instance,
        project_dir=project_dir,
    )


@pytest.fixture
def round_pair(tmp_path):
    """Four rounds whose **numbers** repeat — the counter was reset.

    * instance 1 ran round 4 (the old cycle's round 4);
    * instance 2 ran round 1 (the counter was reset);
    * instance 3 ran round 4 (the new cycle's round 4);
    * instance 4 ran round 1 (the counter was reset again).

    So round 4 names two rounds and round 1 names two rounds: **the round
    number alone cannot place a verdict**.  Only the instance can — and
    that is the whole point of this file.  The previous instance of
    instance 4 is instance 3 (the round-4 one).
    """
    plan_dir = tmp_path / "plans" / PLAN_ID
    plan_dir.mkdir(parents=True, exist_ok=True)
    repo, head = _product_repo(tmp_path)

    first = _record_round(plan_dir, 4, head)
    second = _record_round(plan_dir, 1, head)
    previous = _record_round(plan_dir, 4, head)
    current = _record_round(plan_dir, 1, head)

    return {
        "plan_dir": plan_dir,
        "project_dir": repo,
        "first": first,
        "second": second,
        "previous": previous,
        "current": current,
    }


# ---------------------------------------------------------------------------
# 1. The two writers carry the instance
# ---------------------------------------------------------------------------


def test_the_executor_writes_the_round_instance_into_the_ledger(round_pair):
    """``_record_result`` — the production path — keeps the instance.

    It stamps the instance onto the verdict (``_stamp_round``); the ledger
    payload must carry it, or the entry cannot be placed in any bucket.
    """
    repo = _FakeRepo()
    ex = _executor(
        round_pair["plan_dir"], _plan("VP-001"), round_pair["project_dir"],
        repo, round_no=4, instance=round_pair["previous"],
    )

    ex._record_result("VP-001", _verdict("PASSED"))

    payload = repo.payloads[-1]
    assert payload[VERDICT_INSTANCE_FIELD] == round_pair["previous"], (
        "the ledger row must say which round instance produced it: "
        f"{payload!r}"
    )
    assert payload[VERDICT_INSTANCE_FIELD] > 0, (
        f"the instance must be a real one: {payload!r}"
    )
    assert payload[VERDICT_ROUND_FIELD] == 4, (
        f"the round number travels with it: {payload!r}"
    )


def test_the_re_run_writes_the_round_instance_into_the_ledger(round_pair):
    """The re-run's verdict keeps the instance too.

    The re-run is graded by the same rules as the first attempt, so it is
    recorded the same way — and the next round reads it by instance.
    """
    repo = _FakeRepo()
    ex = _executor(
        round_pair["plan_dir"], _plan("VP-001"), round_pair["project_dir"],
        repo, round_no=4, instance=round_pair["previous"],
    )
    agent = VerificationAgent(
        plan_dir=round_pair["plan_dir"],
        project_dir=round_pair["project_dir"],
        verif_repo=repo,
    )

    agent._record_rerun_verdict(
        "VP-001", _verdict("FAILED"), _verdict("PASSED"), executor=ex,
    )

    payload = repo.payloads[-1]
    assert payload[VERDICT_INSTANCE_FIELD] == round_pair["previous"], (
        "the re-run's ledger row must say which round instance produced it: "
        f"{payload!r}"
    )
    assert payload[VERDICT_INSTANCE_FIELD] > 0, (
        f"the instance must be a real one: {payload!r}"
    )


# ---------------------------------------------------------------------------
# 2. The handover is by instance — end to end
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


def test_the_handover_carries_the_executors_own_entry(round_pair, tmp_path):
    """The entry the executor produced reaches the worker, instance and all.

    The whole chain, with nothing hand-made: the executor writes it, the
    ledger stores it, the parent hands it over by instance, and the worker
    reads it back into **this round's** view.

    This round's number is shared with an earlier round, so the number
    alone cannot place the entry: without the instance the handover is
    **empty** and the round re-runs everything it already knows.
    """
    plan_dir = round_pair["plan_dir"]
    instance = round_pair["current"]

    repo = _FakeRepo()
    ex = _executor(
        plan_dir, _plan("VP-001"), round_pair["project_dir"], repo,
        round_no=1, instance=instance,
    )
    ex._record_result("VP-001", _verdict("PASSED"))
    produced = repo.payloads[-1]

    db_path = _state_db(tmp_path / "state.db", [produced])

    sidecar = routes_verification._write_worker_resume_verdicts(
        str(db_path), PLAN_ID, 1, include_current_round=True,
        round_instance=instance, plan_dir=plan_dir,
    )
    assert sidecar, "the parent must hand the verdicts over"
    handed = json.loads(Path(sidecar).read_text(encoding="utf-8"))

    assert [v["vp_id"] for v in handed] == ["VP-001"], (
        "the executor's own entry must be handed over: "
        f"{handed!r}"
    )
    assert handed[0][VERDICT_INSTANCE_FIELD] == instance, (
        f"the handed-over entry keeps its instance: {handed!r}"
    )

    env = {
        verification_worker.ENV_PLAN_ID: PLAN_ID,
        verification_worker.ENV_EPOCH: "1",
        verification_worker.ENV_TOKEN: "token-instance-persist",
        verification_worker.ENV_PLAN_DIR: str(plan_dir),
        verification_worker.ENV_ROUND: "1",
        verification_worker.ENV_ROUND_INSTANCE: str(instance),
        verification_worker.ENV_RESUME: "1",
        verification_worker.ENV_RESUME_VERDICTS: str(sidecar),
    }
    config = verification_worker.WorkerConfig.from_env(env)
    emitter = executor_facts.FactEmitter(plan_dir, config.epoch, config.seq_start)
    context = verification_worker.WorkerContext(config=config, emitter=emitter)
    worker_repo = verification_worker.FactVerifRepo(context)

    view = worker_repo._load_resume_verdicts()
    assert [v["vp_id"] for v in view] == ["VP-001"], (
        "the worker must read back the entry the executor wrote: "
        f"{view!r}"
    )
    assert view[0][VERDICT_INSTANCE_FIELD] == instance, (
        f"and it must still say which instance it is: {view!r}"
    )


# ---------------------------------------------------------------------------
# 3. The previous instance's conclusion is a reuse source
# ---------------------------------------------------------------------------


def test_the_previous_instances_entry_is_reused(round_pair):
    """The entry ``_record_result`` produced is found as a reuse source.

    Round 4 (the previous instance) concluded ``VP-001``; the counter was
    reset and the round after it ran round 1.  The conclusion of the
    **previous instance** may be reused — and it is only findable if the
    entry landed in that instance's bucket, which needs the instance on
    the entry: round 4 names two rounds here, so the number alone places
    nothing.
    """
    plan_dir = round_pair["plan_dir"]

    repo = _FakeRepo()
    old_ex = _executor(
        plan_dir, _plan("VP-001"), round_pair["project_dir"], repo,
        round_no=4, instance=round_pair["previous"],
    )
    old_ex._record_result("VP-001", _verdict("PASSED"))
    produced = repo.payloads[-1]

    new_ex = _executor(
        plan_dir, _plan("VP-001"), round_pair["project_dir"], None,
        round_no=1, instance=round_pair["current"],
    )
    # What the ledger hands the next round: the entry as it was written.
    new_ex._adopt_loaded_verdicts([("VP-001", produced)])

    payload = new_ex._run_reuse_preflight()

    reasons = {
        str(entry["vp_id"]): str(entry["reason"])
        for entry in payload["decisions"]
    }
    assert reasons.get("VP-001") == "reused_from_round", (
        "the previous instance's conclusion must be a reuse source: "
        f"{reasons!r}"
    )
    assert payload["counts"]["reused"] == 1, (
        f"one point may be reused: {payload['counts']!r}"
    )
    assert new_ex.reused_verdict_sources() == {"VP-001": 4}, (
        "the source is the previous instance's round: "
        f"{new_ex.reused_verdict_sources()!r}"
    )


# ---------------------------------------------------------------------------
# 4. The ledger writers carry the same keys
# ---------------------------------------------------------------------------


def test_the_ledger_writers_carry_the_same_keys(round_pair):
    """Three writers, one shape — so the next field cannot be dropped.

    ``record_verdict`` (the API path), ``_record_result`` (the production
    path) and ``_record_rerun_verdict`` (the re-run) each copy the
    verdict's fields into the ledger payload **by hand**.  Three hand-
    written copies of one list drift: a field added to one of them is
    missing from the other two, and the verdict that lost it cannot be
    placed any more.

    This is the invariant that keeps the next writer honest: the three
    payloads must carry **the same** key set.
    """
    plan_dir = round_pair["plan_dir"]
    project_dir = round_pair["project_dir"]
    instance = round_pair["previous"]

    repo = _FakeRepo()
    ex = _executor(
        plan_dir, _plan("VP-001", "VP-002"), project_dir, repo,
        round_no=4, instance=instance,
    )
    agent = VerificationAgent(
        plan_dir=plan_dir, project_dir=project_dir, verif_repo=repo,
    )

    ex._record_result("VP-001", _verdict("PASSED"))
    production = repo.payloads[-1]

    ex.record_verdict("VP-002", _verdict("PASSED"))
    api = repo.payloads[-1]

    agent._record_rerun_verdict(
        "VP-001", _verdict("FAILED"), _verdict("PASSED"), executor=ex,
    )
    rerun = repo.payloads[-1]

    assert set(production) == set(api) == set(rerun), (
        "the three ledger writers must carry the same keys: "
        f"{sorted(set(production) ^ set(api))} / "
        f"{sorted(set(production) ^ set(rerun))}"
    )
    for name, payload in (
        ("record_verdict", api),
        ("_record_result", production),
        ("_record_rerun_verdict", rerun),
    ):
        assert VERDICT_INSTANCE_FIELD in payload, (
            f"{name} must write the instance: {sorted(payload)!r}"
        )


# ---------------------------------------------------------------------------
# 5. The SPLIT verdict is a ledger row too
# ---------------------------------------------------------------------------


def test_the_split_verdict_says_which_round_produced_it(round_pair):
    """The parent's ``SPLIT`` verdict is handed over by instance too.

    It is what makes the next round skip the parent — and the handover
    buckets by instance, so a SPLIT row that cannot say which round it
    belongs to is in no bucket at all: the parent runs again, and again,
    and again.
    """
    repo = _FakeRepo()

    ok = VpSplitter.persist_split(
        repo, PLAN_ID, "VP-023", [{"id": "VP-023-1"}], reason="too big",
        round_no=4, instance=round_pair["previous"],
    )

    assert ok is True
    payload = repo.payloads[-1]
    assert payload["status"] == "SPLIT"
    assert payload[VERDICT_INSTANCE_FIELD] == round_pair["previous"], (
        f"the SPLIT row must say which round instance produced it: {payload!r}"
    )
    assert payload[VERDICT_ROUND_FIELD] == 4, (
        f"the round number travels with it: {payload!r}"
    )

