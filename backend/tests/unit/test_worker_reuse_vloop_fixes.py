"""The handover the parent writes and the two views the worker keeps.

Background (2026-12-20 / 2026-12-21)
------------------------------------
Defect 2 was a **handover** defect, not only a worker defect: the parent
wrote the sidecar with only the *current* round's verdicts
(``routes.verification._write_worker_resume_verdicts`` dropped every entry
whose ``round`` was not the wanted one), and the worker read it only when
the round was a resume (``FactVerifRepo._read_resume_verdict_entries``
returned ``[]`` unless ``config.resume``).  So the worker's cross-round
history was empty for a fresh round and held only the current round for a
resumed one — the executor's round-scoped table (``_verdicts_by_round``)
never had a *previous* round bucket, ``_seed_reused_verdicts`` found
nothing, and ``reused_from_round`` stayed 0 for every recorded verdict
(production: 2385 verdicts, 0 reuses).

This file pins the **two ends of the real handover**:

* the parent side — the sidecar really written by
  ``routes.verification._write_worker_resume_verdicts`` out of a real
  state database, carrying the earlier rounds' verdicts **with their
  original round stamp**;
* the worker side — the two views derived from that sidecar: the
  **current-round view** (what this round may skip) and the **cross-round
  history** (what the reuse judgement reads).

The sidecar is never hand-written here: the whole point of the defect is
that a fabricated sidecar hides it.  The one exception is the
malformed-entry case, which the parent cannot produce by construction (it
writes well-formed entries) and which exists to pin the reader's
tolerance.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

import pytest

# ``server`` has to be imported FIRST: it pulls in the routers at its own
# module scope, and reaching ``routes.verification`` directly trips a
# circular import.
import server as server_mod  # noqa: E402,F401  (imported for its side effect)
import executor_facts  # noqa: E402
import verification_worker  # noqa: E402
from routes import verification as routes_verification  # noqa: E402
from state_machine.db.connection import open as open_db  # noqa: E402
from state_machine.db.schema import migrate  # noqa: E402
from state_machine.repositories.verification_repository import (  # noqa: E402
    VerificationRepository,
)

pytestmark = pytest.mark.unit

PLAN_ID = "worker-cross-round-history"
ROUND_N = 2
PREV_ROUND = 1


def _verdict(vp_id: str, status: str, *, round_no: int) -> Dict[str, Any]:
    return {
        "vp_id": vp_id,
        "status": status,
        "reasons": [f"{status} in round {round_no}"],
        "evidence": {},
        "round": round_no,
    }


# ---------------------------------------------------------------------------
# The real handover: a state database in, a sidecar out
# ---------------------------------------------------------------------------


def _state_db(db_path: Path, entries: List[Dict[str, Any]]) -> Path:
    """一份真的状态库 —— 裁决按追加顺序进去（库里是**累积列表**）。"""
    db_path.parent.mkdir(parents=True, exist_ok=True)
    conn = open_db(db_path)
    try:
        migrate(conn)
        repo = VerificationRepository(conn)
        repo.insert(PLAN_ID, "running", round=ROUND_N, max_rounds=3)
        for entry in entries:
            repo.append_verdict(PLAN_ID, entry)
        conn.commit()
    finally:
        conn.close()
    return db_path


def _handover(
    tmp_path: Path,
    entries: List[Dict[str, Any]],
    *,
    round_number: int = ROUND_N,
    include_current_round: bool = True,
) -> Path:
    """父侧真的写一次交接（不是手写的 sidecar）。"""
    from verification_round_scope import record_round_scope

    plan_dir = tmp_path / "plan"
    plan_dir.mkdir(parents=True, exist_ok=True)
    # 每一轮的作用域记录 —— 轮次**实例**住在里面。交接按实例筛：上一轮
    # 实例的结论（复用的输入）+ 真正续跑时本轮实例自己的结论。
    for round_no in range(1, round_number + 1):
        record_round_scope(
            plan_dir,
            round_no,
            head_sha=f"sha-of-round-{round_no}",
            prev_head_sha=f"sha-of-round-{max(round_no - 1, 0)}",
        )
    db_path = _state_db(tmp_path / "state.db", entries)
    sidecar = routes_verification._write_worker_resume_verdicts(
        str(db_path),
        PLAN_ID,
        round_number,
        include_current_round=include_current_round,
        round_instance=_instance_of(plan_dir, round_number),
        plan_dir=plan_dir,
    )
    assert sidecar, (
        "the parent must hand the verdicts over — the worker has no state "
        "stack and cannot read the database itself"
    )
    return Path(sidecar)


def _instance_of(plan_dir: Path, round_no: int) -> int:
    """这一轮实例的号。"""
    from verification_round_scope import load_round_instances

    instances = load_round_instances(plan_dir)
    candidates = [
        instance
        for instance, record in instances.items()
        if record.get("round") == round_no
    ]
    return max(candidates) if candidates else 0


def _handed_over(sidecar: Path) -> List[Dict[str, Any]]:
    loaded = json.loads(sidecar.read_text(encoding="utf-8"))
    assert isinstance(loaded, list)
    return loaded


# ---------------------------------------------------------------------------
# The worker side
# ---------------------------------------------------------------------------


def _repo(
    plan_dir: Path,
    sidecar: Optional[Path],
    *,
    resume: bool,
    round_no: int = ROUND_N,
) -> Tuple[verification_worker.FactVerifRepo, verification_worker.WorkerContext]:
    plan_dir.mkdir(parents=True, exist_ok=True)
    env = {
        verification_worker.ENV_PLAN_ID: PLAN_ID,
        verification_worker.ENV_EPOCH: "1",
        verification_worker.ENV_TOKEN: "token-cross-round",
        verification_worker.ENV_PLAN_DIR: str(plan_dir),
        verification_worker.ENV_ROUND: str(round_no),
        verification_worker.ENV_ROUND_INSTANCE: str(
            _instance_of(plan_dir, round_no)
        ),
        verification_worker.ENV_RESUME: "1" if resume else "0",
    }
    if sidecar is not None:
        env[verification_worker.ENV_RESUME_VERDICTS] = str(sidecar)
    config = verification_worker.WorkerConfig.from_env(env)
    emitter = executor_facts.FactEmitter(
        plan_dir, config.epoch, config.seq_start,
    )
    context = verification_worker.WorkerContext(config=config, emitter=emitter)
    return verification_worker.FactVerifRepo(context), context


# ---------------------------------------------------------------------------
# 1. 父侧：交接文件带着**更早几轮**的结论
# ---------------------------------------------------------------------------


def test_parent_handover_carries_earlier_rounds_with_their_original_round(
    tmp_path: Path,
) -> None:
    """交接文件里有更早几轮的结论，各自带**它自己**的轮次号。

    轮次号是复用判据的钥匙：把它盖成当前轮，上一轮的结论就分不出来了
    （它会看起来像这一轮自己跑出来的）。
    """
    entries = [
        _verdict("VP-001", "FAILED", round_no=PREV_ROUND),
        _verdict("VP-002", "PASSED", round_no=PREV_ROUND),
        # 同一轮里后来者赢。
        _verdict("VP-001", "PASSED", round_no=PREV_ROUND),
        _verdict("VP-003", "PASSED", round_no=ROUND_N),
    ]

    sidecar = _handover(tmp_path, entries, include_current_round=True)
    handed = _handed_over(sidecar)

    assert {(v["vp_id"], int(v["round"])) for v in handed} == {
        ("VP-001", PREV_ROUND),
        ("VP-002", PREV_ROUND),
        ("VP-003", ROUND_N),
    }, (
        "the handover must carry the earlier rounds' verdicts next to this "
        f"round's own: {handed!r}"
    )
    by_key = {(v["vp_id"], int(v["round"])): v for v in handed}
    assert by_key[("VP-001", PREV_ROUND)]["status"] == "PASSED", (
        "within one round the latest verdict wins — the executor hydrates "
        f"one final state per VP: {handed!r}"
    )
    assert by_key[("VP-001", PREV_ROUND)]["round"] == PREV_ROUND, (
        "a verdict keeps the round it was reached in: "
        f"{handed!r}"
    )


def test_parent_handover_for_a_fresh_round_carries_the_earlier_rounds_only(
    tmp_path: Path,
) -> None:
    """一轮**不是续跑**的交接只带更早几轮 —— 本轮的那一份它自己还没跑。

    但更早几轮**必须**在：否则这一轮拿不到上一轮的结论，复用无从谈起
    （这正是缺陷 2 的形状）。
    """
    entries = [
        _verdict("VP-001", "PASSED", round_no=PREV_ROUND),
        _verdict("VP-003", "PASSED", round_no=ROUND_N),
    ]

    sidecar = _handover(
        tmp_path, entries, include_current_round=False,
    )
    handed = _handed_over(sidecar)

    assert {(v["vp_id"], int(v["round"])) for v in handed} == {
        ("VP-001", PREV_ROUND),
    }, (
        "a fresh round starts from a clean slate of its own verdicts, but "
        "the previous round's conclusion still has to reach it: "
        f"{handed!r}"
    )


# ---------------------------------------------------------------------------
# 2. worker 侧：两份视图
# ---------------------------------------------------------------------------


def test_worker_history_keeps_every_handover_round(tmp_path: Path) -> None:
    """跨轮历史：每一轮的结论都在，各带自己的轮次号。"""
    plan_dir = tmp_path / "plan"
    sidecar = _handover(
        tmp_path,
        [
            _verdict("VP-001", "PASSED", round_no=PREV_ROUND),
            _verdict("VP-002", "PASSED", round_no=ROUND_N),
        ],
    )

    repo, context = _repo(plan_dir, sidecar, resume=True)

    history = repo._load_all_verdicts()
    assert [v["vp_id"] for v in history] == ["VP-001", "VP-002"], (
        "the history must hold the verdicts of every round that was handed "
        f"over, not just this round's: {history!r}"
    )
    assert history[0]["round"] == PREV_ROUND, (
        "the previous round's verdict must keep the round it was reached "
        "in — a rewritten stamp would make it look like this round's own "
        f"conclusion: {history!r}"
    )
    assert [v["round"] for v in repo.summary(PLAN_ID)["all_verdicts"]] == [
        PREV_ROUND, ROUND_N,
    ], (
        "the summary exposes the cross-round history next to the current "
        "round's view, so the executor can bucket it by round"
    )
    assert context.emitted == [], (
        "a handed-over verdict is history the parent already holds — "
        "emitting it again would duplicate facts: %r" % (context.emitted,)
    )


def test_worker_current_round_view_still_filters_to_round_no(
    tmp_path: Path,
) -> None:
    """本轮视图仍然是本轮的结论 —— 更早的那一份不许混进来。

    上一轮的 PASSED 进了本轮的跳过集 = 上一轮替本轮说话。
    """
    plan_dir = tmp_path / "plan"
    sidecar = _handover(
        tmp_path,
        [
            _verdict("VP-001", "PASSED", round_no=PREV_ROUND),
            _verdict("VP-002", "FAILED", round_no=ROUND_N),
        ],
    )

    repo, _context = _repo(plan_dir, sidecar, resume=True)

    assert repo._load_resume_verdicts() == [
        dict(_verdict("VP-002", "FAILED", round_no=ROUND_N), instance=2),
    ], (
        "the current-round view must not leak another round's verdicts — "
        "an older round's PASSED entering this round's skip set is the "
        f"regression this split exists to prevent: {repo._load_resume_verdicts()!r}"
    )
    loaded = repo.summary(PLAN_ID)["verdicts"]
    assert [v["vp_id"] for v in loaded] == ["VP-002"], (
        f"the summary's current-round view changed: {loaded!r}"
    )
    assert all(v["round"] == ROUND_N for v in loaded), (
        f"every entry of the current-round view belongs to this round: {loaded!r}"
    )


def test_worker_fresh_round_keeps_the_history_but_starts_empty(
    tmp_path: Path,
) -> None:
    """一轮**不是续跑**的：历史在（能复用），本轮视图空（自己重跑）。

    缺陷 2 的形状正是这里：一轮不是续跑时父侧根本不写交接，worker 读到
    的历史是空的，于是上一轮的结论永远进不了复用判据。
    """
    plan_dir = tmp_path / "plan"
    sidecar = _handover(
        tmp_path,
        [_verdict("VP-001", "PASSED", round_no=PREV_ROUND)],
        include_current_round=False,
    )

    repo, _context = _repo(plan_dir, sidecar, resume=False)

    assert [v["vp_id"] for v in repo._load_all_verdicts()] == ["VP-001"], (
        "the previous round's conclusion has to reach a fresh round too — "
        "otherwise the reuse judgement has nothing to read: "
        f"{repo._load_all_verdicts()!r}"
    )
    assert repo._load_resume_verdicts() == [], (
        "a fresh round starts from an empty verdict table — it has not "
        f"concluded anything yet: {repo._load_resume_verdicts()!r}"
    )
    assert repo.summary(PLAN_ID)["verdicts"] == [], (
        "a fresh round starts with an empty verdict table"
    )
    assert [v["vp_id"] for v in repo.summary(PLAN_ID)["all_verdicts"]] == [
        "VP-001",
    ], (
        "the cross-round history is what the reuse judgement reads — a "
        "fresh round must have it too"
    )


def test_worker_skips_malformed_sidecar_entries(tmp_path: Path) -> None:
    """一条坏掉的交接项被跳过 —— 它不许把这一轮带崩。

    这一份 sidecar 是手写的：父侧写的每一项都是**合乎形状**的，坏项只
    能来自别处（半写完的文件、被别的东西改过的文件）。读侧必须对它不
    崩、也不收。
    """
    plan_dir = tmp_path / "plan"
    plan_dir.mkdir(parents=True, exist_ok=True)
    sidecar = plan_dir / "resume-verdicts.json"
    sidecar.write_text(
        json.dumps(
            [
                dict(_verdict("VP-001", "PASSED", round_no=PREV_ROUND), instance=1),
                "not-a-verdict",
                {"vp_id": "VP-003", "status": "PASSED"},
                {"vp_id": "VP-004", "status": "PASSED", "round": "not-a-number"},
                dict(_verdict("VP-002", "FAILED", round_no=ROUND_N), instance=2),
            ],
        ),
        encoding="utf-8",
    )

    repo, _context = _repo(plan_dir, sidecar, resume=True)

    history = repo._load_all_verdicts()
    assert [v["vp_id"] for v in history] == ["VP-001", "VP-002"], (
        "an entry that is not a verdict, or that carries no readable round, "
        "must be skipped instead of raising — a broken handover must not "
        f"take the round down: {history!r}"
    )
    assert repo._load_resume_verdicts() == [
        dict(_verdict("VP-002", "FAILED", round_no=ROUND_N), instance=2),
    ], (
        "the current-round view skips the malformed entries too: "
        f"{repo._load_resume_verdicts()!r}"
    )
