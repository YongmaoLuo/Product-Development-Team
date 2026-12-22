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


def _sidecar_with_the_old_round_only(plan_dir: Path) -> Path:
    """一轮**不是续跑**时父侧写的那一份交接：只有更早几轮。

    父侧在这一轮自己还没跑出任何结论，所以本轮的那一份它没有；更早几轮
    的那份**必须**有（缺陷 2：那是跨轮复用的输入）。
    """
    plan_dir.mkdir(parents=True, exist_ok=True)
    entries = [_verdict("VP-002", "PASSED", round_no=1)]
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
