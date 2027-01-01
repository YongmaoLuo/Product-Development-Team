"""Resume hydration for the delegated verification worker.

Background (2026-12-19)
-----------------------
After a quota exhaustion, the resumed round runs in a **fresh** worker
process.  The worker's :class:`verification_worker.FactVerifRepo` used to
start with an empty verdict list, so the executor's hydration saw no
verdicts, ``_completed_vps`` stayed empty, and ``BaseExecutor.run``
re-dispatched every verification point of the round even though the
interrupted process had already written its verdicts to the parent's
``plan_verification.verdicts``.

The fix has two halves, and both are pinned here:

* the **parent** (``routes.verification.spawn_verification_worker``) reads
  the persisted verdicts out of the worker's sandbox copy of ``state.db``
  (``plan_verification.verdicts``) and writes them to a JSON sidecar
  beside the sandbox database — **this round's** verdicts (only when the
  round continues) **and the earlier rounds'** ones, each keeping the
  round it was reached in;
* the **worker** (``FactVerifRepo``) loads that sidecar and returns the
  verdicts from ``summary()`` — without emitting them as facts — so the
  executor hydration marks this round's PASSED VPs as completed and only
  re-runs incomplete / FAILED / UNKNOWN / DEFERRED VPs.

A fresh round (``resume=False``) still starts with an empty **current-round
view** and runs every verification point — but it does receive the earlier
rounds' verdicts, because those are what the cross-round reuse judgement
reads (defect 2).

Two views since 2026-12-20 (defect 2, cross-round reuse)
-------------------------------------------------------
The worker keeps **two separate views** of what the parent handed over
(see :mod:`verification_worker`):

* the **current-round view** — ``summary()["verdicts"]`` /
  ``_load_resume_verdicts()``: what *this* round has already concluded.
  Another round's verdict never enters it; a PASSED from another round
  must not become this round's "already verified".
* the **cross-round history** — ``summary()["all_verdicts"]`` /
  ``_load_all_verdicts()``: every verdict the parent handed over, each
  keeping the round it was reached in.  The executor buckets the history
  by that stamp.

Why the old assertions were migrated (2026-12-20)
--------------------------------------------------
The assertions that used to say *"the handover carries this round and
nothing else"* now say *"the **view** the worker derives from the
handover holds this round and nothing else"*.  The handover **file** is
exactly the thing that has to grow to carry the previous round's
conclusions — pinning its contents to "this round only" would pin the
defect back in place.  The invariant itself is unchanged and is still
enforced, only where it belongs: the current-round view never contains
another round's verdict, and the cross-round history is readable on its
own with every verdict's **original** round stamp intact.

What changed on 2026-12-21
-------------------------
The handover grew for real: the parent writes the earlier rounds'
verdicts too (defect 2), and it writes the sidecar on a **fresh** round
as well — a fresh round is not a resume, but the previous round's
conclusion still has to reach it or the reuse judgement has nothing to
read.  What stays unchanged is the split: the current-round view is this
round's, the history is everybody's, and they are never mixed.
"""

from __future__ import annotations

import json
import shutil
import subprocess
import tempfile
from pathlib import Path
from typing import Any, Dict, List, Optional

import pytest

# ``server`` has to be imported FIRST: it pulls in the routers at its own
# module scope, and reaching ``routes.verification`` directly trips a
# circular import.
import server as server_mod  # noqa: E402,F401  (imported for its side effect)
import executor_facts  # noqa: E402
import executor_runtime  # noqa: E402
import verification_executor  # noqa: E402
import verification_worker  # noqa: E402
from routes import verification as routes_verification  # noqa: E402
from state_machine.db.connection import open as open_db  # noqa: E402
from state_machine.db.schema import migrate  # noqa: E402
from state_machine.repositories.verification_repository import (  # noqa: E402
    VerificationRepository,
)

pytestmark = pytest.mark.unit

PLAN_ID = "resume-verdict-handoff"
ROUND_N = 2
VP_IDS = (
    "VP-001",  # round 2 PASSED → skipped
    "VP-002",  # round 1 PASSED only → runs
    "VP-003",  # round 2 FAILED → runs
    "VP-004",  # round 2 UNKNOWN → runs
    "VP-005",  # round 2 DEFERRED → runs
    "VP-006",  # no verdict → runs
    "VP-007",  # round 2 PASSED with a stale definition fingerprint → runs
)


def _plan() -> Dict[str, Any]:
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
                "expected_result": "接口返回 200",
            }
            for vp_id in VP_IDS
        ],
        "criteria": [{"id": "AC-001", "text": "系统可用"}],
    }


def _fingerprint(vp_id: str) -> str:
    plan = _plan()
    vp = next(v for v in plan["vps"] if v["id"] == vp_id)
    return verification_executor.definition_fingerprint_for_vp(vp)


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
    """The tree this round verifies — a **real** git repository.

    2026-12-31: a conclusion has to say which tree it was judged on, and the
    executor has to be able to read the tree as it stands now.  A fixture
    without a real tree measures the "cannot tell" path (every conclusion is
    invalid → everything re-runs), not the resume path this file is about.
    """
    repo = plan_dir.parent / "project"
    if (repo / ".git").exists():
        return repo
    (repo / "backend" / "verification").mkdir(parents=True)
    (repo / "backend" / "verification" / "module.py").write_text(
        "scoped\n", encoding="utf-8",
    )
    _git(repo, "init", "-q")
    _git(repo, "config", "user.email", "worker-resume@example.com")
    _git(repo, "config", "user.name", "Worker Resume")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", "initial")
    return repo


def _head_sha(plan_dir: Path) -> str:
    """The tree's HEAD right now."""
    return _git(_project_dir(plan_dir), "rev-parse", "HEAD")


def _verdict(
    plan_dir: Path,
    vp_id: str,
    status: str,
    *,
    round_no: int = ROUND_N,
    fingerprint: Optional[str] = None,
) -> Dict[str, Any]:
    """A conclusion, as the parent hands it over.

    2026-12-31: it carries the **HEAD of the tree it was judged on**
    (``head_sha``).  Production stamps it on every conclusion
    (``VerificationExecutor._stamp_head_sha``); a conclusion that cannot
    say which tree it is about is "undecidable", and the scope judgement
    treats that as **invalid** — so a fixture without it measures the
    invalidation path, not the resume one.
    """
    return {
        "vp_id": vp_id,
        "status": status,
        "reasons": [f"{status} in round {round_no}"],
        "evidence": {},
        "round": round_no,
        "definition_fingerprint": (
            fingerprint if fingerprint is not None else _fingerprint(vp_id)
        ),
        verification_executor.VERDICT_HEAD_SHA_FIELD: _head_sha(plan_dir),
    }


def _config(
    plan_dir: Path,
    sidecar: Optional[Path],
    *,
    resume: bool,
    round_no: int = ROUND_N,
) -> verification_worker.WorkerConfig:
    env = {
        verification_worker.ENV_PLAN_ID: PLAN_ID,
        verification_worker.ENV_EPOCH: "1",
        verification_worker.ENV_TOKEN: "token-resume",
        verification_worker.ENV_PLAN_DIR: str(plan_dir),
        verification_worker.ENV_ROUND: str(round_no),
        verification_worker.ENV_RESUME: "1" if resume else "0",
    }
    if sidecar is not None:
        env[verification_worker.ENV_RESUME_VERDICTS] = str(sidecar)
    return verification_worker.WorkerConfig.from_env(env)


async def _run_executor_with_repo(
    plan_dir: Path,
    sidecar: Optional[Path],
    *,
    resume: bool,
) -> tuple[List[str], verification_worker.FactVerifRepo, verification_worker.WorkerContext]:
    from verification_executor import VerificationExecutor

    plan_dir.mkdir(parents=True, exist_ok=True)
    config = _config(plan_dir, sidecar, resume=resume)
    emitter = executor_facts.FactEmitter(plan_dir, config.epoch, config.seq_start)
    context = verification_worker.WorkerContext(config=config, emitter=emitter)
    repo = verification_worker.FactVerifRepo(context)

    dispatched: List[str] = []

    def runner(vp: Dict[str, Any]) -> Dict[str, Any]:
        dispatched.append(str(vp["id"]))
        return {"status": "PASSED", "reasons": ["ok"], "evidence": {}}

    executor = VerificationExecutor(
        verification_plan=_plan(),
        plan_id=PLAN_ID,
        plan_dir=plan_dir,
        sub_agent_runner=runner,
        verif_repo=repo,
        round_no=ROUND_N,
        project_dir=_project_dir(plan_dir),
    )
    await executor.run()
    return dispatched, repo, context


def _sidecar_with_this_and_old_round(plan_dir: Path) -> Path:
    plan_dir.mkdir(parents=True, exist_ok=True)
    entries = [
        _verdict(plan_dir, "VP-001", "PASSED"),
        _verdict(plan_dir, "VP-002", "PASSED", round_no=1),
        _verdict(plan_dir, "VP-003", "FAILED"),
        _verdict(plan_dir, "VP-004", "UNKNOWN"),
        _verdict(plan_dir, "VP-005", "DEFERRED"),
        _verdict(plan_dir, "VP-007", "PASSED", fingerprint="stale-fingerprint"),
    ]
    path = plan_dir / "resume-verdicts.json"
    path.write_text(json.dumps(entries), encoding="utf-8")
    return path


def _sidecar_with_the_old_round_only(plan_dir: Path) -> Path:
    """一轮**不是续跑**时父侧写的那一份交接：只有更早几轮。

    父侧在这一轮自己还没跑出任何结论，所以本轮的那一份它没有；更早几轮
    的那份**必须**有（缺陷 2：那是跨轮复用的输入）。
    """
    plan_dir.mkdir(parents=True, exist_ok=True)
    entries = [_verdict(plan_dir, "VP-002", "PASSED", round_no=1)]
    path = plan_dir / "resume-verdicts.json"
    path.write_text(json.dumps(entries), encoding="utf-8")
    return path


# ---------------------------------------------------------------------------
# Worker hydration
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_resume_skips_this_rounds_passed_and_runs_the_rest(
    tmp_path: Path,
) -> None:
    """Resume: this round's PASSED VP is skipped; the rest still run.

    The sidecar deliberately also carries a round-1 verdict for VP-002,
    so this also pins that the worker's loader keeps the round scope: the
    old-round verdict is not loaded into this round's view.
    """
    plan_dir = tmp_path / "plan"
    sidecar = _sidecar_with_this_and_old_round(plan_dir)

    dispatched, repo, context = await _run_executor_with_repo(
        plan_dir, sidecar, resume=True,
    )

    assert set(dispatched) == {
        "VP-002", "VP-003", "VP-004", "VP-005", "VP-006", "VP-007",
    }, (
        "resume must skip only this round's PASSED verdict (VP-001) and "
        "re-run incomplete / FAILED / UNKNOWN / DEFERRED / stale-definition "
        f"VPs; dispatched={dispatched!r}"
    )
    assert "VP-001" not in dispatched

    # The **current-round view** (what this round may skip) is unchanged:
    # it holds this round's verdicts only.
    current_view = repo.summary(PLAN_ID)["verdicts"]
    assert all(v["round"] == ROUND_N for v in current_view), (
        "the worker's current-round view must not contain other rounds' "
        f"verdicts: {current_view!r}"
    )

    # The **cross-round history** (what the reuse judgement reads) is a
    # separate view: it keeps every handed-over verdict, each with the
    # round it was reached in.
    history = repo.summary(PLAN_ID)["all_verdicts"]
    assert {v["vp_id"] for v in history} == {
        "VP-001", "VP-002", "VP-003", "VP-004", "VP-005", "VP-007",
    }, (
        "the cross-round history keeps every handed-over verdict, not just "
        f"this round's: {history!r}"
    )
    assert {v["vp_id"]: v["round"] for v in history}["VP-002"] == 1, (
        "the cross-round history keeps each verdict's original round: "
        f"{history!r}"
    )


def test_worker_does_not_emit_hydrated_verdicts_as_facts(tmp_path: Path) -> None:
    """Constructing ``FactVerifRepo`` on a resume emits nothing."""
    plan_dir = tmp_path / "plan"
    sidecar = _sidecar_with_this_and_old_round(plan_dir)
    config = _config(plan_dir, sidecar, resume=True)
    emitter = executor_facts.FactEmitter(plan_dir, config.epoch, config.seq_start)
    context = verification_worker.WorkerContext(config=config, emitter=emitter)

    repo = verification_worker.FactVerifRepo(context)

    assert context.emitted == [], (
        "hydrated verdicts are already in the parent's database — emitting "
        "them again would duplicate facts: %r" % (context.emitted,)
    )
    loaded = repo.summary(PLAN_ID)["verdicts"]
    assert {v["vp_id"] for v in loaded} == {
        "VP-001", "VP-003", "VP-004", "VP-005", "VP-007",
    }
    assert all(v["round"] == ROUND_N for v in loaded)


@pytest.mark.asyncio
async def test_fresh_round_runs_every_vp_and_keeps_the_history(
    tmp_path: Path,
) -> None:
    """Fresh round (``resume=False``): full run — but it keeps the history.

    一轮不是续跑时，它**自己**的结论表是空的（它什么都还没跑），但上一轮
    的结论必须留在历史里 —— 跨轮复用的判据读的就是那一份。没有它，复用
    永远是 0（缺陷 2）。
    """
    plan_dir = tmp_path / "plan"
    sidecar = _sidecar_with_the_old_round_only(plan_dir)

    dispatched, repo, context = await _run_executor_with_repo(
        plan_dir, sidecar, resume=False,
    )

    assert set(dispatched) == set(VP_IDS), (
        "a fresh round must still run every verification point, even if a "
        f"sidecar path is present in the environment; dispatched={dispatched!r}"
    )
    summary = repo.summary(PLAN_ID)
    assert {v["vp_id"] for v in summary["all_verdicts"]} == {"VP-002"}, (
        "the cross-round history must reach a fresh round too — it is what "
        f"the reuse judgement reads: {summary['all_verdicts']!r}"
    )
    assert {v["vp_id"]: int(v["round"]) for v in summary["all_verdicts"]} == {
        "VP-002": 1,
    }, (
        "each handed-over verdict keeps the round it was reached in: "
        f"{summary['all_verdicts']!r}"
    )
    assert summary["verdicts"] == [] or all(
        v["round"] == ROUND_N for v in summary["verdicts"]
    ), (
        "a fresh round starts from an empty verdict table: every verdict in "
        f"its view is one it reached itself: {summary['verdicts']!r}"
    )


# ---------------------------------------------------------------------------
# Parent handoff (production spawn entry)
# ---------------------------------------------------------------------------


def _temp_dir(monkeypatch, tmp_path: Path) -> Path:
    directory = tmp_path / "temp"
    directory.mkdir(parents=True, exist_ok=True)
    monkeypatch.setattr(tempfile, "tempdir", str(directory))
    return directory


def _seed_state_db(db_path: Path, plan_dir: Path) -> None:
    conn = open_db(db_path)
    try:
        migrate(conn)
        repo = VerificationRepository(conn)
        repo.insert(PLAN_ID, "running", round=ROUND_N, max_rounds=3)
        # VP-001 appears twice in the same round: a later verdict wins.
        repo.append_verdict(PLAN_ID, _verdict(plan_dir, "VP-001", "FAILED"))
        repo.append_verdict(PLAN_ID, _verdict(plan_dir, "VP-001", "PASSED"))
        repo.append_verdict(PLAN_ID, _verdict(plan_dir, "VP-003", "FAILED"))
        repo.append_verdict(PLAN_ID, _verdict(plan_dir, "VP-004", "UNKNOWN"))
        repo.append_verdict(PLAN_ID, _verdict(plan_dir, "VP-002", "PASSED", round_no=1))
        conn.commit()
    finally:
        conn.close()


def _record_scopes(plan_dir: Path, *rounds: int) -> None:
    """Record the round scopes of the rounds that ran before this one.

    The scope document is where the round **instances** live — the reuse
    judgement and the handover both read "the previous round" from it.
    """
    from verification_round_scope import record_round_scope

    for round_no in rounds:
        record_round_scope(
            plan_dir,
            round_no,
            head_sha=f"sha-of-round-{round_no}",
            prev_head_sha=f"sha-of-round-{max(round_no - 1, 0)}",
        )


def _instance_of(plan_dir: Path, round_no: int) -> int:
    """The instance the round about to run has."""
    from verification_round_scope import load_round_instances

    instances = load_round_instances(plan_dir)
    candidates = [
        instance
        for instance, record in instances.items()
        if record.get("round") == round_no
    ]
    return max(candidates) if candidates else 0


def _spawn_capture(monkeypatch) -> Dict[str, Any]:
    captured: Dict[str, Any] = {}

    class _Handle:
        pid = 424242

    def _fake_spawn(spec: Any) -> Any:
        captured["spec"] = spec
        return _Handle()

    monkeypatch.setattr(executor_runtime, "spawn", _fake_spawn)
    monkeypatch.setattr(
        server_mod, "_register_verification_handle", lambda *a, **k: {},
    )
    return captured


def _cleanup_handle(handle: Any, env: Dict[str, str]) -> None:
    sandbox = env.get("PDT_STATE_DB_PATH")
    if sandbox:
        shutil.rmtree(str(Path(sandbox).parent), ignore_errors=True)
    scratch = getattr(handle, "scratch_dir", "")
    if scratch:
        shutil.rmtree(str(scratch), ignore_errors=True)


def test_spawn_on_resume_hands_this_round_and_the_earlier_ones(
    tmp_path: Path, monkeypatch,
) -> None:
    """``spawn_verification_worker(resume=True)`` writes the sidecar.

    The production spawn path reads the sandbox copy's
    ``plan_verification.verdicts``, keeps the latest verdict per VP **per
    round**, writes the sidecar beside the sandbox DB, and names it in the
    worker's environment.

    The handover carries **this round's** verdicts and the **earlier
    rounds'** ones, each keeping the round it was reached in (defect 2):
    the earlier rounds' conclusions are what the cross-round reuse
    judgement reads, and they must reach the worker as they are.
    """
    _temp_dir(monkeypatch, tmp_path)
    db_path = tmp_path / "state.db"
    plan_dir = tmp_path / "plans" / PLAN_ID
    plan_dir.mkdir(parents=True)
    _seed_state_db(db_path, plan_dir)
    project_dir = tmp_path / "project"
    project_dir.mkdir()
    _record_scopes(plan_dir, 1, ROUND_N)
    monkeypatch.setenv("PDT_STATE_DB_PATH", str(db_path))
    captured = _spawn_capture(monkeypatch)

    handle = routes_verification.spawn_verification_worker(
        PLAN_ID, plan_dir, project_dir,
        epoch=1, token="token-resume", round_number=ROUND_N, resume=True,
        round_instance=_instance_of(plan_dir, ROUND_N),
        continue_instance=True,
    )
    try:
        env = captured["spec"].env
        sidecar = env.get(verification_worker.ENV_RESUME_VERDICTS)
        assert sidecar, (
            "the resumed worker was not handed the persisted verdicts: "
            f"env={sorted(env)!r}"
        )
        sidecar_path = Path(sidecar)
        assert sidecar_path.is_file()
        assert sidecar_path.parent == Path(env["PDT_STATE_DB_PATH"]).parent, (
            "the sidecar must live in the sandbox directory so it is "
            "deleted with the sandbox when the round is reaped"
        )
        loaded = json.loads(sidecar_path.read_text(encoding="utf-8"))
        this_round = [v for v in loaded if int(v["round"]) == ROUND_N]
        assert {v["vp_id"] for v in this_round} == {
            "VP-001", "VP-003", "VP-004",
        }, (
            "the handover must carry this round's verdicts: "
            f"{loaded!r}"
        )
        by_vp = {v["vp_id"]: v for v in this_round}
        assert by_vp["VP-001"]["status"] == "PASSED", (
            "the latest verdict for a VP within the round must win"
        )
        assert by_vp["VP-001"].get("definition_fingerprint"), (
            "definition fingerprints must survive the handoff — the "
            "executor's resume filter validates them"
        )
        # The earlier round's conclusion is in the handover too, with its
        # own round stamp — that is the input of the reuse judgement.
        earlier = [v for v in loaded if int(v["round"]) < ROUND_N]
        assert {v["vp_id"] for v in earlier} == {"VP-002"}, (
            "the handover must carry the earlier rounds' verdicts as well: "
            f"{loaded!r}"
        )
        assert all(int(v["round"]) < ROUND_N for v in earlier), (
            "an earlier round's verdict keeps the round it was reached in: "
            f"{loaded!r}"
        )

        # The env the parent wrote is what the worker reads back.
        config = verification_worker.WorkerConfig.from_env(env)
        assert config.resume is True
        assert config.resume_verdicts == sidecar_path
        assert config.round == ROUND_N
        emitter = executor_facts.FactEmitter(plan_dir, config.epoch, config.seq_start)
        context = verification_worker.WorkerContext(config=config, emitter=emitter)
        repo = verification_worker.FactVerifRepo(context)
        current_view = repo.summary(PLAN_ID)["verdicts"]
        assert {v["vp_id"] for v in current_view} == {
            "VP-001", "VP-003", "VP-004",
        }, (
            "the worker must see this round's verdicts as its current-round "
            f"view: {current_view!r}"
        )
        assert all(v["round"] == ROUND_N for v in current_view), (
            "the current-round view must not carry another round's verdict: "
            f"{current_view!r}"
        )
        history = repo.summary(PLAN_ID)["all_verdicts"]
        assert {v["vp_id"]: int(v["round"]) for v in history}["VP-002"] == 1, (
            "the cross-round history keeps the earlier round's verdict with "
            f"its own round: {history!r}"
        )
    finally:
        _cleanup_handle(handle, captured["spec"].env)


def test_spawn_on_a_fresh_round_hands_the_earlier_rounds_only(
    tmp_path: Path, monkeypatch,
) -> None:
    """``spawn_verification_worker(resume=False)`` hands the **earlier** rounds.

    一轮不是续跑时，它自己的结论还没有（它刚开始），但**上一轮的结论必须
    到达它** —— 否则跨轮复用的判据读不到任何东西，复用永远是 0（缺陷 2）。
    """
    _temp_dir(monkeypatch, tmp_path)
    db_path = tmp_path / "state.db"
    plan_dir = tmp_path / "plans" / PLAN_ID
    plan_dir.mkdir(parents=True)
    _seed_state_db(db_path, plan_dir)
    project_dir = tmp_path / "project"
    project_dir.mkdir()
    _record_scopes(plan_dir, 1, ROUND_N)
    monkeypatch.setenv("PDT_STATE_DB_PATH", str(db_path))
    captured = _spawn_capture(monkeypatch)

    handle = routes_verification.spawn_verification_worker(
        PLAN_ID, plan_dir, project_dir,
        epoch=1, token="token-fresh", round_number=ROUND_N, resume=False,
        round_instance=_instance_of(plan_dir, ROUND_N),
    )
    try:
        env = captured["spec"].env
        sidecar = env.get(verification_worker.ENV_RESUME_VERDICTS)
        assert sidecar, (
            "a fresh round must still receive the earlier rounds' verdicts: "
            f"env={sorted(env)!r}"
        )
        sidecar_path = Path(sidecar)
        loaded = json.loads(sidecar_path.read_text(encoding="utf-8"))
        assert {v["vp_id"] for v in loaded} == {"VP-002"}, (
            "a fresh round has concluded nothing itself — the handover must "
            f"carry the earlier rounds only: {loaded!r}"
        )
        assert all(int(v["round"]) < ROUND_N for v in loaded), (
            "each verdict keeps the round it was reached in: "
            f"{loaded!r}"
        )
    finally:
        _cleanup_handle(handle, captured["spec"].env)


# ---------------------------------------------------------------------------
# The two views of the handover (defect 2, cross-round reuse)
# ---------------------------------------------------------------------------


def test_resume_spawn_current_round_view_unchanged(
    tmp_path: Path, monkeypatch,
) -> None:
    """The resumed worker's current-round view is this round — and only this.

    The handover **file** is exactly what has to grow to carry the
    previous round's conclusions, so the invariant is enforced on the
    **view the worker derives** from it: whatever the handover carries,
    the round's own view holds this round's verdicts and never another
    round's.

    The handover carries a round-1 verdict here, so that "no other round
    leaks into this round's view" is actually exercised instead of being
    vacuously true.
    """
    _temp_dir(monkeypatch, tmp_path)
    db_path = tmp_path / "state.db"
    plan_dir = tmp_path / "plans" / PLAN_ID
    plan_dir.mkdir(parents=True)
    _seed_state_db(db_path, plan_dir)
    project_dir = tmp_path / "project"
    project_dir.mkdir()
    _record_scopes(plan_dir, 1, ROUND_N)
    monkeypatch.setenv("PDT_STATE_DB_PATH", str(db_path))
    captured = _spawn_capture(monkeypatch)

    handle = routes_verification.spawn_verification_worker(
        PLAN_ID, plan_dir, project_dir,
        epoch=1, token="token-resume", round_number=ROUND_N, resume=True,
        round_instance=_instance_of(plan_dir, ROUND_N),
        continue_instance=True,
    )
    try:
        env = captured["spec"].env
        sidecar_path = Path(env[verification_worker.ENV_RESUME_VERDICTS])
        handed_over = json.loads(sidecar_path.read_text(encoding="utf-8"))
        assert {
            v["vp_id"] for v in handed_over if int(v["round"]) < ROUND_N
        } == {"VP-002"}, (
            "the handover must carry the previous round's verdict for this "
            f"test to say anything: {handed_over!r}"
        )

        config = verification_worker.WorkerConfig.from_env(env)
        emitter = executor_facts.FactEmitter(
            plan_dir, config.epoch, config.seq_start,
        )
        context = verification_worker.WorkerContext(
            config=config, emitter=emitter,
        )
        repo = verification_worker.FactVerifRepo(context)

        current_view = repo.summary(PLAN_ID)["verdicts"]
        assert {v["vp_id"] for v in current_view} == {
            "VP-001", "VP-003", "VP-004",
        }, (
            "the current-round view must hold this round's verdicts only — "
            "the previous round's VP-002 must not leak into it: "
            f"{current_view!r}"
        )
        assert all(v["round"] == ROUND_N for v in current_view), (
            "every entry of the current-round view belongs to this round: "
            f"{current_view!r}"
        )
        assert "VP-002" not in {v["vp_id"] for v in current_view}, (
            "another round's verdict must not become this round's 'already "
            f"verified': {current_view!r}"
        )
    finally:
        _cleanup_handle(handle, captured["spec"].env)


def test_cross_round_history_keeps_original_round(tmp_path: Path) -> None:
    """The cross-round history is readable on its own, rounds intact.

    The worker keeps two separate views of what the parent handed over:
    the current-round view (what this round may skip) and the cross-round
    history (what the reuse judgement reads).  The history keeps **every**
    verdict, each with the round it was reached in — a rewritten stamp
    would make the previous round's conclusion look like this round's
    own, and the executor buckets the history by that stamp.
    """
    plan_dir = tmp_path / "plan"
    sidecar = _sidecar_with_this_and_old_round(plan_dir)
    config = _config(plan_dir, sidecar, resume=True)
    emitter = executor_facts.FactEmitter(plan_dir, config.epoch, config.seq_start)
    context = verification_worker.WorkerContext(config=config, emitter=emitter)

    repo = verification_worker.FactVerifRepo(context)
    summary = repo.summary(PLAN_ID)

    history = summary["all_verdicts"]
    assert {v["vp_id"] for v in history} == {
        "VP-001", "VP-002", "VP-003", "VP-004", "VP-005", "VP-007",
    }, (
        "the cross-round history keeps every handed-over verdict, not just "
        f"this round's: {history!r}"
    )
    rounds = {v["vp_id"]: v["round"] for v in history}
    assert rounds["VP-002"] == 1, (
        "a verdict keeps the round it was reached in — a rewritten stamp "
        f"would make the previous round look like this one: {history!r}"
    )
    assert all(
        rounds[vp_id] == ROUND_N
        for vp_id in ("VP-001", "VP-003", "VP-004", "VP-005", "VP-007")
    ), (
        "this round's own verdicts keep this round's stamp: "
        f"{history!r}"
    )

    current_view = summary["verdicts"]
    assert {v["vp_id"] for v in current_view} == {
        "VP-001", "VP-003", "VP-004", "VP-005", "VP-007",
    }, (
        "the current-round view is unchanged by the history: "
        f"{current_view!r}"
    )
    assert "VP-002" not in {v["vp_id"] for v in current_view}, (
        "the previous round's verdict must stay out of this round's view: "
        f"{current_view!r}"
    )
    assert all(v["round"] == ROUND_N for v in current_view), (
        f"every entry of the current-round view is this round's: {current_view!r}"
    )


# ---------------------------------------------------------------------------
# The reset-counter handover (2026-12-24)
# ---------------------------------------------------------------------------
#
# 轮次计数器可以被 ``reset_rounds`` **重置**：重置之后本轮的编号（1）比盘上
# 已有轮次（2、3、4）**小**。于是「轮号大于本轮 = 更晚」的读法在重置之后
# 是反的 —— 那些轮次是**更早跑出来**的结论。
#
# 交接侧以前按「比当前轮大 → 丢掉」处理，于是第 2/3/4 轮的结论**在交给
# worker 之前**就没了：worker 的跨轮历史为空 → 执行器的轮次作用域表里只剩
# 本轮那一个桶 → 复用判据每一条都判成 ``no_previous_round`` → 复用恒为 0
# （2026-12-24 content-hub 现场：50 个验证点全量重派，而盘上第 3、4 轮各
# 有 42 条 PASSED 的结论）。
#
# 执行器那一侧的口径早就是「所有 ≠ current 的轮次」
# （``verification_executor._reuse_candidate_rounds``）。这里钉的是交接侧
# 与它**一致**。


#: 重置后的当前轮（计数器回到 1）。
RESET_ROUND = 1

#: 盘上还在的、更早跑出来的几轮。
HISTORY_ROUNDS = (2, 3, 4)


def _reset_plan() -> Dict[str, Any]:
    """复位现场这一轮用的计划：每一轮一个验证点。

    2027-01-01: 提到模块级，是因为**历史轮的结论**要按这份计划算自己的
    定义指纹（:func:`_history_verdict`）—— 计划在哪算，两边就得用同一份。
    """
    return {
        "plan_id": PLAN_ID,
        "vps": [
            {
                "id": f"VP-R{round_no}",
                "title": f"验证点 VP-R{round_no}",
                "related_prd_criteria": ["AC-001"],
                "verification_method": "api_test",
                "verification_phase": 1,
                "priority": "medium",
                "expected_result": "通过",
                "covers_paths": ["backend/verification/"],
            }
            for round_no in HISTORY_ROUNDS
        ],
        "criteria": [{"id": "AC-001", "text": "系统可用"}],
    }


def _history_verdict(vp_id: str, status: str, *, round_no: int) -> Dict[str, Any]:
    """一条**历史轮**的结论（复位现场那几轮）。

    2027-01-01: 它带上**定义指纹** —— 生产上每条结论都带
    （``_stamp_definition_fingerprint``），而跨轮复用要问「这条结论是不是
    在**这条定义**下挣出来的」。没有指纹的结论**答不出**这个问题，于是
    按 fail closed 不复用（与 ``_definition_still_matches`` 同一份口径）。
    样本不带它，测的就不是复用了。

    指纹取自**这一轮用的那份计划**（:func:`_reset_plan`）—— 计划改了定义，
    旧结论就不该被搬过来。
    """
    fingerprint = ""
    for vp in _reset_plan()["vps"]:
        if str(vp.get("id")) == vp_id:
            fingerprint = verification_executor.definition_fingerprint_for_vp(vp)
            break
    return {
        "vp_id": vp_id,
        "status": status,
        "reasons": [f"{status} in round {round_no}"],
        "evidence": {},
        "round": round_no,
        "definition_fingerprint": fingerprint,
    }


def _seed_reset_counter_state_db(db_path: Path) -> None:
    """盘上留着第 2、3、4 轮的结论，外加重置**之前**第 1 轮的那几条。

    第 1 轮那几条是重置前跑出来的 —— 它们属于「重置前的第 1 轮」，与重置后
    的第 1 轮**不是同一轮**。这一轮是 fresh 的（本轮自己什么都还没跑），
    所以它们不该被当成「本轮的结论」交出去。
    """
    conn = open_db(db_path)
    try:
        migrate(conn)
        repo = VerificationRepository(conn)
        repo.insert(PLAN_ID, "running", round=RESET_ROUND, max_rounds=4)
        repo.append_verdict(
            PLAN_ID, _history_verdict("VP-OLD-1", "PASSED", round_no=1),
        )
        for round_no in HISTORY_ROUNDS:
            repo.append_verdict(
                PLAN_ID,
                _history_verdict(
                    f"VP-R{round_no}", "PASSED", round_no=round_no,
                ),
            )
        conn.commit()
    finally:
        conn.close()


def _reset_counter_sidecar(tmp_path: Path) -> Tuple[Path, Path]:
    """父侧真的写一次交接（重置后的现场）。

    计数器回到 1，盘上留着旧周期的第 1、2、3、4 轮的结论。**实例**才是
    身份：旧周期那四轮是实例 1..4，而这一轮（计数器说是第 1 轮）拿的是
    实例 5 —— 于是「上一轮」是实例 4（旧周期的第 4 轮），不是旧周期的
    第 2、3 轮。

    Returns ``(plan_dir, sidecar_path)``.
    """
    from verification_round_scope import (
        allocate_round_instance,
        record_round_scope,
    )

    plan_dir = tmp_path / "plan"
    plan_dir.mkdir(parents=True, exist_ok=True)
    _record_scopes(plan_dir, 1, 2, 3, 4)
    instance = allocate_round_instance(plan_dir, RESET_ROUND, resume=False)
    record_round_scope(
        plan_dir, RESET_ROUND, instance=instance,
        head_sha="sha-of-the-new-round-1",
    )

    db_path = tmp_path / "state.db"
    _seed_reset_counter_state_db(db_path)
    sidecar = routes_verification._write_worker_resume_verdicts(
        str(db_path),
        PLAN_ID,
        RESET_ROUND,
        include_current_round=False,
        round_instance=instance,
        plan_dir=plan_dir,
    )
    assert sidecar, "the parent must hand the verdicts over"
    return plan_dir, Path(sidecar)


def test_the_handover_carries_the_previous_round_only(
    tmp_path: Path,
) -> None:
    """交接只带**上一轮**的结论 —— 更早的几轮不带。

    这是复位现场的形状：计数器回到 1，盘上留着旧周期第 1、2、3、4 轮的
    结论。上一轮是**实例 4**（旧周期的第 4 轮）—— 别的轮不是上一轮，
    它们的结论不是这一轮的输入。
    """
    _plan_dir, sidecar = _reset_counter_sidecar(tmp_path)
    handed = json.loads(sidecar.read_text(encoding="utf-8"))

    assert {(v["vp_id"], int(v["round"])) for v in handed} == {
        ("VP-R4", 4),
    }, (
        "the handover must carry the previous round's conclusions — and "
        f"only those: {handed!r}"
    )
    assert all(int(v["round"]) != RESET_ROUND for v in handed), (
        "a fresh round has concluded nothing itself — the handover must not "
        f"carry this round's own verdicts: {handed!r}"
    )


def test_the_worker_history_carries_the_previous_round_only(
    tmp_path: Path,
) -> None:
    """worker 的跨轮历史里有上一轮，本轮视图是空的。

    两份视图仍然分开：历史是**上一轮**的结论（本轮视图空），本轮视图是
    **这一轮**的结论（这一轮自己还没跑，所以空）。混起来就成了「上一轮替
    本轮说话」。
    """
    plan_dir, sidecar = _reset_counter_sidecar(tmp_path)

    config = _config(plan_dir, sidecar, resume=False, round_no=RESET_ROUND)
    emitter = executor_facts.FactEmitter(plan_dir, config.epoch, config.seq_start)
    context = verification_worker.WorkerContext(config=config, emitter=emitter)
    repo = verification_worker.FactVerifRepo(context)

    history = repo._load_all_verdicts()
    assert {int(v["round"]) for v in history} == {4}, (
        "the cross-round history must reach the worker with the previous "
        f"round: {history!r}"
    )

    summary = repo.summary(PLAN_ID)
    assert {int(v["round"]) for v in summary["all_verdicts"]} == {4}, (
        "the summary's cross-round history must carry the previous round: "
        f"{summary['all_verdicts']!r}"
    )
    assert summary["verdicts"] == [], (
        "a fresh round starts with an empty current-round view: "
        f"{summary['verdicts']!r}"
    )
    assert repo._load_resume_verdicts() == [], (
        "the current-round view must not leak another round's verdict: "
        f"{repo._load_resume_verdicts()!r}"
    )


def test_the_reset_counter_scenario_reuses_conclusions(tmp_path: Path) -> None:
    """端到端：计数器被重置之后，复用**非零** —— 且只来自上一轮。

    走的是真的接缝：状态库 → 父侧交接 → worker 读 → 执行器按实例入桶 →
    复用播种 → 复用判断。这一格原来是「每一条都判成 ``no_previous_round``、
    复用 0 条」—— 也就是飞书卡片上那个「复用判断：复用 0 条」。

    复用的来源只有**上一轮**（旧周期的第 4 轮）：旧周期的第 2、3 轮不是
    上一轮，它们的结论不是这一轮的输入。
    """
    from verification_round_scope import (
        allocate_round_instance,
        record_round_scope,
    )

    plan_dir = tmp_path / "plan"
    plan_dir.mkdir(parents=True, exist_ok=True)

    # 计划必须**定义**这些验证点：计划没定义的 id，它的裁决会被当成孤儿
    # 隔离掉，那测的就不是轮次作用域了。
    plan = _reset_plan()

    # 每一轮的作用域记录（HEAD / 上一轮 HEAD / 变更集）。本轮改到的文件与
    # 验证点声明的范围**不相交**，也不命中共享面 —— 所以复用判据答"可以
    # 复用"，答案只由"历史有没有到达"决定。
    for round_no in (1, 2, 3, 4):
        record_round_scope(
            plan_dir,
            round_no,
            head_sha=f"sha-of-round-{round_no}",
            prev_head_sha=f"sha-of-round-{max(round_no - 1, 0)}",
            changed=("backend/server.py",),
        )
    # 这一轮（计数器说是第 1 轮）拿一个新的实例 —— 计数器被重置过，所以
    # 它的轮次号与旧周期的第 1 轮**一样**，身份却不同。
    instance = allocate_round_instance(plan_dir, RESET_ROUND, resume=False)
    record_round_scope(
        plan_dir, RESET_ROUND, instance=instance,
        head_sha="sha-of-the-new-round-1",
        prev_head_sha="sha-of-round-4",
    )

    db_path = tmp_path / "state.db"
    _seed_reset_counter_state_db(db_path)
    sidecar = routes_verification._write_worker_resume_verdicts(
        str(db_path), PLAN_ID, RESET_ROUND, include_current_round=False,
        round_instance=instance, plan_dir=plan_dir,
    )
    assert sidecar

    env = {
        verification_worker.ENV_PLAN_ID: PLAN_ID,
        verification_worker.ENV_EPOCH: "1",
        verification_worker.ENV_TOKEN: "token-reset-counter",
        verification_worker.ENV_PLAN_DIR: str(plan_dir),
        verification_worker.ENV_ROUND: str(RESET_ROUND),
        verification_worker.ENV_ROUND_INSTANCE: str(instance),
        verification_worker.ENV_RESUME: "0",
        verification_worker.ENV_RESUME_VERDICTS: str(sidecar),
    }
    config = verification_worker.WorkerConfig.from_env(env)
    emitter = executor_facts.FactEmitter(plan_dir, config.epoch, config.seq_start)
    context = verification_worker.WorkerContext(config=config, emitter=emitter)
    repo = verification_worker.FactVerifRepo(context)

    async def _runner(vp: Dict[str, Any]) -> Dict[str, Any]:
        return {"status": "PASSED", "reasons": ["ok"], "evidence": {}}

    executor = verification_executor.VerificationExecutor(
        verification_plan=plan,
        plan_id=PLAN_ID,
        plan_dir=plan_dir,
        sub_agent_runner=_runner,
        verif_repo=repo,
        round_no=RESET_ROUND,
        round_instance=instance,
    )

    # 前置条件：上一轮真的到了执行器（否则下面的断言是空转）。
    #
    # 断言的是**包含**，不是相等：执行器的构造器里已经跑过一次复用播种，
    # 播种会把复用的结论以**本轮**的轮次号写回 —— 所以本轮那一个桶本来
    # 就存在。它要证明的是**上一轮那一实例**也在桶里。
    previous_instance = 4
    assert previous_instance in executor._verdicts_by_instance, (
        "the previous round must reach the executor's instance buckets — "
        f"buckets: {sorted(executor._verdicts_by_instance)}"
    )
    assert "VP-R4" in executor._verdicts_by_instance[previous_instance], (
        "the previous round's conclusion must reach the executor — "
        f"buckets: {sorted(executor._verdicts_by_instance)}"
    )

    payload = executor._run_reuse_preflight()

    assert payload["counts"]["reused"] > 0, (
        "the reuse judgement must find something to reuse after the round "
        f"counter was reset — counts: {payload['counts']!r}"
    )
    assert payload["counts"]["reused"] == 1, (
        "only the previous round is a source — the older rounds are not: "
        f"{payload['counts']!r}"
    )
    assert set(payload["reused"]) == {"VP-R4"}, (
        "the reused point must come from the previous round: "
        f"{payload['reused']!r}"
    )
    # 复用来源轮次**逐条**写在判断里（``prev_round`` 只是兼容字段）。
    sources = {
        entry["vp_id"]: entry.get("reused_from_round")
        for entry in payload["decisions"]
    }
    assert sources == {"VP-R2": None, "VP-R3": None, "VP-R4": 4}, (
        "only the previous round's point names a source round — the older "
        f"rounds' points are re-run: {sources!r}"
    )
