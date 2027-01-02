"""Cross-round reuse in the verification executor (defect 2, executor side).

Background (2026-12-20 / 2026-12-21)
------------------------------------
Defect 2 was broken end to end: the parent wrote the handover with only
the *current* round's verdicts, the worker read it only on a resume, and
the executor inside the worker therefore never saw the previous round's
conclusions.  Its round-scoped table (``_verdicts_by_round``) had a single
bucket, so ``_seed_reused_verdicts(prev_round)`` always found nothing and
``reused_from_round`` stayed 0 for every recorded verdict (production:
2385 verdicts, 0 reuses).

This file is the **executor side** of that seam.  The executor has to:

* bucket the handed-over verdicts **by their own round** — the previous
  round's bucket must not be empty, or the reuse judgement has nothing to
  read;
* seed the previous round's reusable conclusions into the current round
  (:meth:`VerificationExecutor._seed_reused_verdicts`), stamping them with
  the current round number **and** ``reused_from_round`` so the ledger can
  tell "ran this round" from "reused from round N";
* refuse to reuse whenever the judgement says so
  (:func:`verification_round_scope.may_reuse` — missing
  covers), and never reuse because "there is no counterexample";
* make the reuse **countable**: the reused verdict reaches the ledger with
  a non-zero ``reused_from_round``, and the executor exposes a readable
  copy of it (like :meth:`VerificationExecutor.covers_missing_reasons`).

The seam is driven **through the real handover** — a state database, the
parent's writer, the worker's reader — because a hand-written sidecar
hides exactly the defect this file is about.

Test command::

    cd backend && python3 -m pytest tests/unit/test_executor_reuse_vloop_fixes.py -v
"""

from __future__ import annotations

import json
import sys
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

import pytest

# ``backend/`` 进 sys.path，``import verification_executor`` 才成立 ——
# 与仓库里其它测试文件同一套做法，从哪个目录起 pytest 都一样。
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
    REUSED_FROM_ROUND_FIELD,
    VerificationExecutor,
    definition_fingerprint_for_vp,
)
from verification_round_scope import (  # noqa: E402
    load_round_instances,
    record_round_scope,
)

pytestmark = pytest.mark.unit

#: 计划 id（每个用例一份独立的 plan 目录，所以 id 相同也不会串行）。
PLAN_ID = "executor-cross-round-reuse"

#: 当前轮与上一轮。**上一轮是 1** —— 1 是正数，不是假值：任何「上一轮是
#: 0 就跳过」的写法都会把第一轮的历史悄悄丢掉。
CURRENT_ROUND = 2
PREV_ROUND = 1

#: 上一轮那条结论负责的范围（目录前缀）。
COVERS = ("backend/verification/",)

#: 本轮改到的文件 —— 与 :data:`COVERS` **不相交**。
DISJOINT_CHANGES = ("backend/server.py",)

#: 范围**之外**的一份改动 —— 2027-01-02 起它不再有特殊待遇。
OUTSIDE_SCOPE_CHANGE = ("backend/prompts.py",)


# ---------------------------------------------------------------------------
# 小工具
# ---------------------------------------------------------------------------


def _plan(
    *vp_ids: str,
    covers: Optional[Dict[str, List[str]]] = None,
) -> Dict[str, Any]:
    """一份只含给定验证点的计划。

    计划**必须**定义这些 id —— 计划没定义的 id，它的裁决会被当成孤儿
    隔离掉（``_quarantine_orphan_verdicts``），那测的就不是轮次作用域了。
    """
    scope = covers or {}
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
                "covers_paths": list(scope.get(vp_id, [])),
            }
            for vp_id in vp_ids
        ],
        "criteria": [{"id": "AC-001", "text": "系统可用"}],
    }


def _verdict(
    vp_id: str,
    status: str = "PASSED",
    *,
    round_no: int = PREV_ROUND,
    covers: Optional[List[str]] = None,
) -> Dict[str, Any]:
    """一条**合乎 schema** 的裁决（``status`` / ``reasons`` / ``evidence``）。

    带着三样东西：轮次号、它负责的范围（``covers_paths``）、以及状态 ——
    复用判据（``may_reuse``）要的就是这三样。

    2027-01-01：还带着**定义指纹** —— 生产上每条结论都带它
    （``record_verdict`` 盖的），而跨轮复用要问「这条结论判的还是不是现在
    这条定义」。一条说不清自己是在哪条定义下挣出来的结论**不可复用**
    （fail closed）：样本不带它，测的就不是生产走的那条路。
    """
    return {
        "vp_id": vp_id,
        "status": status,
        "reasons": [f"{status} in round {round_no}"],
        "evidence": {},
        "round": round_no,
        "covers_paths": list(covers if covers is not None else COVERS),
        "definition_fingerprint": definition_fingerprint_for_vp(
            _plan(vp_id)["vps"][0],
        ),
    }


def _plan_dir(tmp_path: Path) -> Path:
    """这个计划的目录（轮次作用域记录也落在这里）。"""
    plan_dir = tmp_path / "plans" / PLAN_ID
    plan_dir.mkdir(parents=True, exist_ok=True)
    return plan_dir


def _write_scope(plan_dir: Path, round_no: int, changed: Any = ()) -> None:
    """记下某一轮的轮次作用域（HEAD / 上一轮 HEAD / 变更集）。

    上一轮**先**记：复用判据读的「上一轮」是执行顺序上紧挨着当前轮的那一个
    **实例**，所以上一轮自己的作用域记录必须在盘上 —— 否则没有上一轮可复用，
    整轮全量重跑。
    """
    if round_no > 1:
        record_round_scope(
            plan_dir,
            round_no - 1,
            head_sha=f"sha-of-round-{round_no - 1}",
            prev_head_sha=f"sha-of-round-{max(round_no - 2, 0)}",
        )
    record_round_scope(
        plan_dir,
        round_no,
        head_sha=f"sha-of-round-{round_no}",
        prev_head_sha=f"sha-of-round-{max(round_no - 1, 0)}",
        changed=changed,
    )


def _current_instance(plan_dir: Path, round_no: int = CURRENT_ROUND) -> int:
    """这一轮实例的号。"""
    instances = load_round_instances(plan_dir)
    candidates = [
        instance
        for instance, record in instances.items()
        if record.get("round") == round_no
    ]
    return max(candidates) if candidates else 0


def _worker_repo(
    plan_dir: Path,
    entries: List[Dict[str, Any]],
    *,
    round_no: int = CURRENT_ROUND,
    include_current_round: bool = True,
) -> Tuple[verification_worker.FactVerifRepo, verification_worker.WorkerContext]:
    """worker 侧那个仓库 —— 走**真的交接路径**（父侧写 → worker 读）。

    父侧从状态库里读出已落库的裁决，写成 sidecar；worker 把它读成两份
    视图：``summary()["verdicts"]`` 是**本轮视图**，``summary()["all_verdicts"]``
    是**跨轮历史**（每一轮的结论，各带自己的轮次戳）。执行器要把历史那
    一半也接住 —— 否则上一轮的结论根本进不了轮次作用域表。
    """
    db_path = plan_dir.parent / "state.db"
    db_path.parent.mkdir(parents=True, exist_ok=True)
    conn = open_db(db_path)
    try:
        migrate(conn)
        repo = VerificationRepository(conn)
        repo.insert(PLAN_ID, "running", round=round_no, max_rounds=3)
        for entry in entries:
            repo.append_verdict(PLAN_ID, entry)
        conn.commit()
    finally:
        conn.close()

    sidecar = routes_verification._write_worker_resume_verdicts(
        str(db_path),
        PLAN_ID,
        round_no,
        include_current_round=include_current_round,
        round_instance=_current_instance(plan_dir, round_no),
        plan_dir=plan_dir,
    )
    assert sidecar, "the parent must hand the verdicts over"
    env = {
        verification_worker.ENV_PLAN_ID: PLAN_ID,
        verification_worker.ENV_EPOCH: "1",
        verification_worker.ENV_TOKEN: "token-cross-round-reuse",
        verification_worker.ENV_PLAN_DIR: str(plan_dir),
        verification_worker.ENV_ROUND: str(round_no),
        verification_worker.ENV_ROUND_INSTANCE: str(
            _current_instance(plan_dir, round_no)
        ),
        verification_worker.ENV_RESUME: "1",
        verification_worker.ENV_RESUME_VERDICTS: str(sidecar),
    }
    config = verification_worker.WorkerConfig.from_env(env)
    emitter = executor_facts.FactEmitter(plan_dir, config.epoch, config.seq_start)
    context = verification_worker.WorkerContext(config=config, emitter=emitter)
    return verification_worker.FactVerifRepo(context), context


async def _runner(vp: Dict[str, Any]) -> Dict[str, Any]:
    """本文件不真跑验证点 —— 这个 runner 只是为了让构造器有东西可包。"""
    return {"status": "PASSED", "reasons": ["ok"], "evidence": {}}


def _executor(
    plan_dir: Path,
    plan: Dict[str, Any],
    repo: Optional[Any] = None,
    round_no: Optional[int] = CURRENT_ROUND,
) -> VerificationExecutor:
    return VerificationExecutor(
        verification_plan=plan,
        plan_id=PLAN_ID,
        plan_dir=plan_dir,
        sub_agent_runner=_runner,
        verif_repo=repo,
        round_no=round_no,
    )


def _reused_facts(context: verification_worker.WorkerContext) -> List[Dict[str, Any]]:
    """worker 发出的、带复用来源的裁决事实。"""
    return [
        fact["verdict"]
        for fact in context.emitted
        if fact.get("kind") == verification_worker.FACT_VERDICT_APPENDED
        and isinstance(fact.get("verdict"), dict)
        and fact["verdict"].get(REUSED_FROM_ROUND_FIELD)
    ]


# ---------------------------------------------------------------------------
# 1. 按轮入桶
# ---------------------------------------------------------------------------


def test_executor_adopt_buckets_by_round_including_round_1(
    tmp_path: Path,
) -> None:
    """装载到的裁决**按它自己的轮次**入桶 —— 第 1 轮有自己的桶。

    折叠成 ``{vp_id: v}`` 就分不出「哪条属于哪一轮」，而复用判据要的正是
    「上一轮那一个桶」。历史轮那一条也不许被盖成当前轮。
    """
    plan = _plan("VP-001", covers={"VP-001": list(COVERS)})
    plan_dir = _plan_dir(tmp_path)
    ex = _executor(plan_dir, plan)

    loaded = [("VP-001", _verdict("VP-001", "PASSED", round_no=PREV_ROUND))]
    ex._adopt_loaded_verdicts(loaded)

    bucket = ex._verdicts_by_round.get(PREV_ROUND)
    assert bucket is not None, (
        f"round {PREV_ROUND} must get its own bucket — "
        f"buckets: {sorted(ex._verdicts_by_round)}"
    )
    assert set(bucket) == {"VP-001"}
    assert bucket["VP-001"]["status"] == "PASSED"
    # 历史轮那一条保持它自己的轮次 —— 不许被盖成当前轮。
    assert bucket["VP-001"]["round"] == PREV_ROUND
    assert bucket["VP-001"]["round"] != CURRENT_ROUND
    # 本轮视图里没有它 —— 上一轮的结论不替本轮说话。
    assert ex._current_round_verdicts() == {}


# ---------------------------------------------------------------------------
# 2. 复用盖章
# ---------------------------------------------------------------------------


def test_seed_reused_verdicts_stamps_reused_from_round_1_and_current_round(
    tmp_path: Path,
) -> None:
    """复用项以**本轮**的轮次号写回，并标 ``reused_from_round=1``。

    两样都要：只标来源轮次而不换轮次号，本轮视图里就没有它（复用等于没
    发生）；只换轮次号而不标来源，账本就分不出「本轮真跑」与「复用」。
    """
    plan = _plan("VP-001", covers={"VP-001": list(COVERS)})
    plan_dir = _plan_dir(tmp_path)
    _write_scope(plan_dir, CURRENT_ROUND, DISJOINT_CHANGES)
    repo, _context = _worker_repo(
        plan_dir, [_verdict("VP-001", "PASSED", round_no=PREV_ROUND)],
    )
    ex = _executor(plan_dir, plan, repo=repo)

    reused = ex._seed_reused_verdicts(PREV_ROUND)
    assert reused == {"VP-001"}, (
        "prev_round=1 is a real round — it must not be skipped as a falsy value"
    )

    stamped = ex._current_round_verdicts()["VP-001"]
    assert stamped["round"] == CURRENT_ROUND
    assert stamped[REUSED_FROM_ROUND_FIELD] == PREV_ROUND
    # 上一轮那一份仍在（审计痕迹不丢）。
    assert ex._verdicts_by_round[PREV_ROUND]["VP-001"]["round"] == PREV_ROUND


# ---------------------------------------------------------------------------
# 3. 接缝：父侧交接 → worker → executor → 复用计数
# ---------------------------------------------------------------------------


def test_seam_reuse_count_is_nonzero(tmp_path: Path) -> None:
    """接缝全链路跑一遍，复用计数**非零**（2385 条全 0 的旧态不许重现）。

    真的状态库 → 父侧写交接 → worker 读 → 执行器按轮入桶 → 复用播种 →
    账本里 ``reused_from_round > 0`` 的条数。
    """
    plan = _plan(
        "VP-001", "VP-002", covers={"VP-001": list(COVERS), "VP-002": list(COVERS)},
    )
    plan_dir = _plan_dir(tmp_path)
    _write_scope(plan_dir, CURRENT_ROUND, DISJOINT_CHANGES)
    repo, context = _worker_repo(
        plan_dir,
        [
            _verdict("VP-001", "PASSED", round_no=PREV_ROUND),
            _verdict("VP-002", "PASSED", round_no=PREV_ROUND),
        ],
    )
    ex = _executor(plan_dir, plan, repo=repo)

    reused = ex._seed_reused_verdicts_for_current_round()
    assert reused == {"VP-001", "VP-002"}, (
        f"the seam did not carry the previous round across: {sorted(reused)}"
    )

    current = ex._current_round_verdicts()
    count = sum(
        1 for verdict in current.values()
        if verdict.get(REUSED_FROM_ROUND_FIELD)
    )
    assert count > 0, "reuse count must be non-zero across the worker→executor seam"
    assert count == 2
    # 本轮视图里的每一条都带着本轮的轮次号。
    assert all(verdict["round"] == CURRENT_ROUND for verdict in current.values())


def test_reuse_is_countable_in_the_ledger_and_readable(tmp_path: Path) -> None:
    """复用**可数**：账本里那条结论带非零的 ``reused_from_round``。

    账本是父侧写的（worker 发的裁决事实原样进库），所以「复用了几条」
    这件事必须能从账本里读出来，而不是只活在执行器的内存里。
    """
    plan = _plan("VP-001", covers={"VP-001": list(COVERS)})
    plan_dir = _plan_dir(tmp_path)
    _write_scope(plan_dir, CURRENT_ROUND, DISJOINT_CHANGES)
    repo, context = _worker_repo(
        plan_dir, [_verdict("VP-001", "PASSED", round_no=PREV_ROUND)],
    )
    ex = _executor(plan_dir, plan, repo=repo)

    assert ex._seed_reused_verdicts_for_current_round() == {"VP-001"}

    reused_facts = _reused_facts(context)
    assert len(reused_facts) == 1, (
        "the reused verdict must reach the ledger — otherwise the reuse "
        f"count is 0 in the state: {context.emitted!r}"
    )
    assert reused_facts[0][REUSED_FROM_ROUND_FIELD] == PREV_ROUND, (
        "the ledger entry must name the round the conclusion came from: "
        f"{reused_facts[0]!r}"
    )
    assert reused_facts[0]["round"] == CURRENT_ROUND, (
        "the ledger entry belongs to this round: "
        f"{reused_facts[0]!r}"
    )
    # 可读副本（与 covers_missing_reasons 同一套做法）：调用方据此把
    # 「这一轮复用了什么」说出来。
    assert ex.reused_verdict_sources() == {"VP-001": PREV_ROUND}


def test_the_reused_verdict_is_recorded_once(tmp_path: Path) -> None:
    """同一条复用结论只落一次账 —— 播种跑两遍也不许写两遍。

    播种在一轮里跑两遍（构造时一次、开跑时一次），账本里出现两条一样的
    复用条目就意味着复用计数会翻倍。
    """
    plan = _plan("VP-001", covers={"VP-001": list(COVERS)})
    plan_dir = _plan_dir(tmp_path)
    _write_scope(plan_dir, CURRENT_ROUND, DISJOINT_CHANGES)
    repo, context = _worker_repo(
        plan_dir, [_verdict("VP-001", "PASSED", round_no=PREV_ROUND)],
    )
    ex = _executor(plan_dir, plan, repo=repo)

    # 构造时已经播过一次；这里再播一次。
    ex._seed_reused_verdicts_for_current_round()

    reused_facts = _reused_facts(context)
    assert len(reused_facts) == 1, (
        "the reused verdict must be written to the ledger exactly once — "
        f"{len(reused_facts)} entries: {reused_facts!r}"
    )


def test_a_this_round_conclusion_is_not_overwritten_by_a_reused_one(
    tmp_path: Path,
) -> None:
    """本轮**自己**得出的结论不许被复用的那一份盖掉。

    复用是「这一轮没跑，拿上一轮的来」；这一轮已经跑过的东西不需要复用，
    更不该被替换。
    """
    plan = _plan("VP-001", covers={"VP-001": list(COVERS)})
    plan_dir = _plan_dir(tmp_path)
    _write_scope(plan_dir, CURRENT_ROUND, DISJOINT_CHANGES)
    repo, _context = _worker_repo(
        plan_dir,
        [
            _verdict("VP-001", "PASSED", round_no=PREV_ROUND),
            _verdict("VP-001", "FAILED", round_no=CURRENT_ROUND),
        ],
    )
    ex = _executor(plan_dir, plan, repo=repo)

    assert ex._seed_reused_verdicts_for_current_round() == set(), (
        "a verification point that already has a conclusion in this round "
        "must not be reused over"
    )
    current = ex._current_round_verdicts()["VP-001"]
    assert current["status"] == "FAILED", (
        "this round's own conclusion must survive the reuse judgement: "
        f"{current!r}"
    )
    assert not current.get(REUSED_FROM_ROUND_FIELD), (
        "a conclusion this round reached itself is not a reuse: "
        f"{current!r}"
    )


# ---------------------------------------------------------------------------
# 4. 范围之外 → 复用（2027-01-02：没有"共享面"了）
# ---------------------------------------------------------------------------


def test_a_change_outside_the_scope_is_reused_even_on_a_prompt_file(tmp_path: Path) -> None:
    """变更集落在范围**之外** → 复用。

    2027-01-02：原来 ``backend/prompts.py`` 命中"共享面" → 一条都不复用。
    那条一刀切与范围口径分叉（改到的文件与这条验证点判的东西无关，它凭什么
    失效？）。现在只按范围判：``backend/prompts.py`` 不在
    ``backend/verification/`` 里 → 复用。
    """
    plan = _plan("VP-001", covers={"VP-001": list(COVERS)})
    plan_dir = _plan_dir(tmp_path)
    _write_scope(plan_dir, CURRENT_ROUND, OUTSIDE_SCOPE_CHANGE)
    repo, _context = _worker_repo(
        plan_dir, [_verdict("VP-001", "PASSED", round_no=PREV_ROUND)],
    )
    ex = _executor(plan_dir, plan, repo=repo)

    assert ex._seed_reused_verdicts(PREV_ROUND) == {"VP-001"}
    assert ex._seed_reused_verdicts_for_current_round() == {"VP-001"}
    # 本轮视图里它带着复用来源。
    current = ex._current_round_verdicts()
    assert current.get("VP-001", {}).get(REUSED_FROM_ROUND_FIELD) == PREV_ROUND


def test_a_change_inside_the_scope_is_still_not_reused(tmp_path: Path) -> None:
    """变更集落在范围**之内** → 仍然一条都不复用（这一条没变）。"""
    plan = _plan("VP-001", covers={"VP-001": list(COVERS)})
    plan_dir = _plan_dir(tmp_path)
    _write_scope(plan_dir, CURRENT_ROUND, ("backend/verification/worker.py",))
    repo, _context = _worker_repo(
        plan_dir, [_verdict("VP-001", "PASSED", round_no=PREV_ROUND)],
    )
    ex = _executor(plan_dir, plan, repo=repo)

    assert ex._seed_reused_verdicts(PREV_ROUND) == set()
    assert ex._seed_reused_verdicts_for_current_round() == set()
    # 本轮视图里没有它 —— 上一轮的结论不替本轮说话。
    assert ex._current_round_verdicts() == {}


def test_a_previous_round_that_did_not_pass_is_not_reused(tmp_path: Path) -> None:
    """上一轮**没通过** → 不复用，``reused_from_round`` 保持 0。

    负控：复用只对上一轮的 PASSED 结论成立。上一轮 FAILED 的那条**必须**
    到达执行器（交接现在带更早几轮）—— 到了才轮得到「不用」这件事，
    否则「不复用」是「压根没看见」，两回事。
    """
    plan = _plan("VP-001", covers={"VP-001": list(COVERS)})
    plan_dir = _plan_dir(tmp_path)
    _write_scope(plan_dir, CURRENT_ROUND, DISJOINT_CHANGES)
    repo, _context = _worker_repo(
        plan_dir, [_verdict("VP-001", "FAILED", round_no=PREV_ROUND)],
    )
    ex = _executor(plan_dir, plan, repo=repo)

    # 前置条件：上一轮那条真的到了执行器（否则下面的断言是空转）。
    assert "VP-001" in ex._verdicts_by_round.get(PREV_ROUND, {}), (
        "the previous round's verdict must reach the executor — "
        f"buckets: {sorted(ex._verdicts_by_round)}"
    )

    assert ex._seed_reused_verdicts_for_current_round() == set(), (
        "a previous round that did not pass must not be reused"
    )
    assert ex._current_round_verdicts() == {}, (
        "the previous round's FAILED conclusion must not speak for this "
        f"round: {ex._current_round_verdicts()!r}"
    )
    assert ex.reused_verdict_sources() == {}


def test_a_change_inside_the_covered_scope_is_not_reused(tmp_path: Path) -> None:
    """变更集与上一轮声明的**范围相交** → 不复用，``reused_from_round`` 保持 0。

    负控：范围说「我只管 backend/verification/」，本轮改了那里面的文件，
    上一轮的结论就不作数了 —— 必须真跑。
    """
    plan = _plan("VP-001", covers={"VP-001": list(COVERS)})
    plan_dir = _plan_dir(tmp_path)
    _write_scope(plan_dir, CURRENT_ROUND, ("backend/verification/executor.py",))
    repo, _context = _worker_repo(
        plan_dir, [_verdict("VP-001", "PASSED", round_no=PREV_ROUND)],
    )
    ex = _executor(plan_dir, plan, repo=repo)

    assert "VP-001" in ex._verdicts_by_round.get(PREV_ROUND, {}), (
        "the previous round's verdict must reach the executor — "
        f"buckets: {sorted(ex._verdicts_by_round)}"
    )

    assert ex._seed_reused_verdicts_for_current_round() == set(), (
        "a change inside the covered scope must invalidate the reuse"
    )
    assert ex._current_round_verdicts() == {}, (
        "the previous round's conclusion must not speak for this round: "
        f"{ex._current_round_verdicts()!r}"
    )
    assert ex.reused_verdict_sources() == {}


def test_missing_covers_is_refused_and_readable(tmp_path: Path) -> None:
    """缺范围 → 不复用，且**原因读得出来**（fail closed）。

    「没有反例」不等于「可以复用」：判据答不上来就是不复用。
    """
    plan = _plan("VP-001", covers={"VP-001": []})
    plan_dir = _plan_dir(tmp_path)
    _write_scope(plan_dir, CURRENT_ROUND, DISJOINT_CHANGES)
    repo, _context = _worker_repo(
        plan_dir,
        [_verdict("VP-001", "PASSED", round_no=PREV_ROUND, covers=[])],
    )
    ex = _executor(plan_dir, plan, repo=repo)

    assert ex._seed_reused_verdicts_for_current_round() == set()
    assert ex.covers_missing_reasons().get("VP-001"), (
        "the refusal must be readable — a silent refusal is a plan defect "
        f"nobody can see: {ex.covers_missing_reasons()!r}"
    )
    assert ex.reused_verdict_sources() == {}, (
        "nothing was reused, so the reuse table must be empty: "
        f"{ex.reused_verdict_sources()!r}"
    )
