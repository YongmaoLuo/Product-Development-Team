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
  this round's persisted verdicts out of the worker's sandbox copy of
  ``state.db`` (``plan_verification.verdicts``), keeps only the current
  round, and writes them to a JSON sidecar beside the sandbox database;
* the **worker** (``FactVerifRepo``) loads that sidecar on ``resume=True``
  and returns the verdicts from ``summary()`` — without emitting them as
  facts — so the executor hydration marks this round's PASSED VPs as
  completed and only re-runs incomplete / FAILED / UNKNOWN / DEFERRED VPs.

A fresh round (``resume=False``) still starts with an empty verdict table
and runs every verification point.
"""

from __future__ import annotations

import json
import shutil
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


def _verdict(
    vp_id: str,
    status: str,
    *,
    round_no: int = ROUND_N,
    fingerprint: Optional[str] = None,
) -> Dict[str, Any]:
    return {
        "vp_id": vp_id,
        "status": status,
        "reasons": [f"{status} in round {round_no}"],
        "evidence": {},
        "round": round_no,
        "definition_fingerprint": (
            fingerprint if fingerprint is not None else _fingerprint(vp_id)
        ),
    }


def _config(
    plan_dir: Path,
    sidecar: Optional[Path],
    *,
    resume: bool,
) -> verification_worker.WorkerConfig:
    env = {
        verification_worker.ENV_PLAN_ID: PLAN_ID,
        verification_worker.ENV_EPOCH: "1",
        verification_worker.ENV_TOKEN: "token-resume",
        verification_worker.ENV_PLAN_DIR: str(plan_dir),
        verification_worker.ENV_ROUND: str(ROUND_N),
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
    )
    await executor.run()
    return dispatched, repo, context


def _sidecar_with_this_and_old_round(plan_dir: Path) -> Path:
    plan_dir.mkdir(parents=True, exist_ok=True)
    entries = [
        _verdict("VP-001", "PASSED"),
        _verdict("VP-002", "PASSED", round_no=1),
        _verdict("VP-003", "FAILED"),
        _verdict("VP-004", "UNKNOWN"),
        _verdict("VP-005", "DEFERRED"),
        _verdict("VP-007", "PASSED", fingerprint="stale-fingerprint"),
    ]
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
    assert all(v["round"] == ROUND_N for v in repo.summary(PLAN_ID)["verdicts"]), (
        "the worker's resumed verdict view must not contain other rounds: "
        f"{repo.summary(PLAN_ID)['verdicts']!r}"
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
async def test_fresh_round_runs_every_vp_and_ignores_the_sidecar(
    tmp_path: Path,
) -> None:
    """Fresh round (``resume=False``): full run, no sidecar loading."""
    plan_dir = tmp_path / "plan"
    sidecar = _sidecar_with_this_and_old_round(plan_dir)

    dispatched, repo, context = await _run_executor_with_repo(
        plan_dir, sidecar, resume=False,
    )

    assert set(dispatched) == set(VP_IDS), (
        "a fresh round must still run every verification point, even if a "
        f"sidecar path is present in the environment; dispatched={dispatched!r}"
    )


# ---------------------------------------------------------------------------
# Parent handoff (production spawn entry)
# ---------------------------------------------------------------------------


def _temp_dir(monkeypatch, tmp_path: Path) -> Path:
    directory = tmp_path / "temp"
    directory.mkdir(parents=True, exist_ok=True)
    monkeypatch.setattr(tempfile, "tempdir", str(directory))
    return directory


def _seed_state_db(db_path: Path) -> None:
    conn = open_db(db_path)
    try:
        migrate(conn)
        repo = VerificationRepository(conn)
        repo.insert(PLAN_ID, "running", round=ROUND_N, max_rounds=3)
        # VP-001 appears twice in the same round: a later verdict wins.
        repo.append_verdict(PLAN_ID, _verdict("VP-001", "FAILED"))
        repo.append_verdict(PLAN_ID, _verdict("VP-001", "PASSED"))
        repo.append_verdict(PLAN_ID, _verdict("VP-003", "FAILED"))
        repo.append_verdict(PLAN_ID, _verdict("VP-004", "UNKNOWN"))
        repo.append_verdict(PLAN_ID, _verdict("VP-002", "PASSED", round_no=1))
        conn.commit()
    finally:
        conn.close()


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


def test_spawn_on_resume_hands_only_this_rounds_verdicts(
    tmp_path: Path, monkeypatch,
) -> None:
    """``spawn_verification_worker(resume=True)`` writes the sidecar.

    The production spawn path reads the sandbox copy's
    ``plan_verification.verdicts``, filters to the current round, keeps
    the latest verdict per VP, writes the sidecar beside the sandbox DB,
    and names it in the worker's environment.
    """
    _temp_dir(monkeypatch, tmp_path)
    db_path = tmp_path / "state.db"
    _seed_state_db(db_path)
    plan_dir = tmp_path / "plans" / PLAN_ID
    plan_dir.mkdir(parents=True)
    project_dir = tmp_path / "project"
    project_dir.mkdir()
    monkeypatch.setenv("PDT_STATE_DB_PATH", str(db_path))
    captured = _spawn_capture(monkeypatch)

    handle = routes_verification.spawn_verification_worker(
        PLAN_ID, plan_dir, project_dir,
        epoch=1, token="token-resume", round_number=ROUND_N, resume=True,
    )
    try:
        env = captured["spec"].env
        sidecar = env.get(verification_worker.ENV_RESUME_VERDICTS)
        assert sidecar, (
            "the resumed worker was not handed its round's persisted "
            f"verdicts: env={sorted(env)!r}"
        )
        sidecar_path = Path(sidecar)
        assert sidecar_path.is_file()
        assert sidecar_path.parent == Path(env["PDT_STATE_DB_PATH"]).parent, (
            "the sidecar must live in the sandbox directory so it is "
            "deleted with the sandbox when the round is reaped"
        )
        loaded = json.loads(sidecar_path.read_text(encoding="utf-8"))
        assert {v["vp_id"] for v in loaded} == {"VP-001", "VP-003", "VP-004"}, (
            "the sidecar must carry this round's verdicts and only this "
            f"round's (round 1's VP-002 excluded): {loaded!r}"
        )
        assert all(v["round"] == ROUND_N for v in loaded)
        by_vp = {v["vp_id"]: v for v in loaded}
        assert by_vp["VP-001"]["status"] == "PASSED", (
            "the latest verdict for a VP within the round must win"
        )
        assert by_vp["VP-001"].get("definition_fingerprint"), (
            "definition fingerprints must survive the handoff — the "
            "executor's resume filter validates them"
        )

        # The env the parent wrote is what the worker reads back.
        config = verification_worker.WorkerConfig.from_env(env)
        assert config.resume is True
        assert config.resume_verdicts == sidecar_path
        assert config.round == ROUND_N
        emitter = executor_facts.FactEmitter(plan_dir, config.epoch, config.seq_start)
        context = verification_worker.WorkerContext(config=config, emitter=emitter)
        repo = verification_worker.FactVerifRepo(context)
        assert {v["vp_id"] for v in repo.summary(PLAN_ID)["verdicts"]} == {
            "VP-001", "VP-003", "VP-004",
        }
    finally:
        _cleanup_handle(handle, captured["spec"].env)


def test_spawn_on_a_fresh_round_does_not_hand_resume_verdicts(
    tmp_path: Path, monkeypatch,
) -> None:
    """``spawn_verification_worker(resume=False)`` stays a clean-slate run."""
    _temp_dir(monkeypatch, tmp_path)
    db_path = tmp_path / "state.db"
    _seed_state_db(db_path)
    plan_dir = tmp_path / "plans" / PLAN_ID
    plan_dir.mkdir(parents=True)
    project_dir = tmp_path / "project"
    project_dir.mkdir()
    monkeypatch.setenv("PDT_STATE_DB_PATH", str(db_path))
    captured = _spawn_capture(monkeypatch)

    handle = routes_verification.spawn_verification_worker(
        PLAN_ID, plan_dir, project_dir,
        epoch=1, token="token-fresh", round_number=ROUND_N, resume=False,
    )
    try:
        env = captured["spec"].env
        assert verification_worker.ENV_RESUME_VERDICTS not in env, (
            "a fresh round must not receive a resume verdicts sidecar: "
            f"{env.get(verification_worker.ENV_RESUME_VERDICTS)!r}"
        )
        sandbox_dir = Path(env["PDT_STATE_DB_PATH"]).parent
        assert not (
            sandbox_dir / routes_verification._WORKER_RESUME_VERDICTS_FILENAME
        ).exists(), (
            "a fresh round must not write a resume verdicts sidecar"
        )
    finally:
        _cleanup_handle(handle, captured["spec"].env)
