"""恢复同一轮不再重跑本轮已有的结论（2026-12-29）。

背景
----
2026-12-29 14:55–15:15（plan 20261023-PDT-MiniMax-Code-CLI）：一轮验证
（129 条验证点）跑到一半，:8000 重启（server_shutdown）把它打断。14:57:59
loop 自动**恢复同一轮** —— 同一实例 20，实例的 ``head_sha`` 没变（树的 head
没变，VP 的代码与验收口径都没动）。

恢复的那一轮把**本轮自己已经判过**的几条又派了一遍：VP-015 / 023 / 025 /
066 / 077（4 条 ``FAILED`` + 1 条 ``UNKNOWN``）。重跑出来的结论一模一样
（15:03:26 VP-077 FAILED；15:04:25 VP-025 FAILED；15:08:00 VP-023 FAILED；
15:11:00 VP-015 FAILED）—— 钱花了，结论没变。

本文件钉住的是**恢复路径上的派发**：

1. 同一实例已有的结论（``PASSED`` / ``FAILED`` / ``UNKNOWN`` / ``BLOCKED``）
   **不再派发** —— 它们就是这一轮的裁决；
2. ``DEFERRED`` 仍要派（它说的是「这一轮还没跑」，不是结论）；
3. 定义指纹变了的那条仍要派（那条结论说的是另一件事）；
4. **全新一轮**（新实例）仍要重跑上一轮的红结论（「skip the green ones,
   re-run the red ones」）；
5. **同一个实例号**、**另一个轮次号**的那条结论也不冒充本轮（实例号是
   按计划目录单调递增的，记录不在了它会从 1 重新数）；
6. 预判的派发数（``counts.dispatched``）与**真的**派发数是同一个数。

**负控**：把 :meth:`VerificationExecutor._dispatch_skip_ids` 里「本轮已经有
结论的那些」那一段去掉，1 / 2 / 4 三条立刻变红；把
:meth:`VerificationExecutor._current_round_entries` 里那道轮次号的矛盾检查
去掉，第 5 条立刻变红。

测试命令::

    cd backend && python3 -m pytest \
        tests/unit/verification/test_resumed_round_keeps_its_own_verdicts.py -v
"""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path
from typing import Any, Dict, List, Optional

import pytest

# ``backend/`` 进 sys.path，``import verification_executor`` 才成立 ——
# 与仓库里其它测试文件同一套做法，从哪个目录起 pytest 都一样。
_BACKEND_DIR = Path(__file__).resolve().parents[3]
_REPO_ROOT = _BACKEND_DIR.parent
for _entry in (_BACKEND_DIR, _REPO_ROOT):
    if str(_entry) not in sys.path:
        sys.path.insert(0, str(_entry))

from state_machine.db.connection import open as open_db  # noqa: E402
from state_machine.db.schema import migrate  # noqa: E402
from state_machine.repositories.verification_repository import (  # noqa: E402
    VerificationRepository,
)
from verification_executor import (  # noqa: E402
    REUSE_REASON_NOT_PASSED_THIS_ROUND,
    VERDICT_HEAD_SHA_FIELD,
    VERDICT_INSTANCE_FIELD,
    VerificationExecutor,
    definition_fingerprint_for_vp,
)
from verification_round_scope import (  # noqa: E402
    allocate_round_instance,
    record_round_scope,
)
from verification_verdict_provenance import (  # noqa: E402
    FINGERPRINT_FIELD as COMMAND_FINGERPRINT_FIELD,
    command_fingerprint,
)

pytestmark = pytest.mark.unit

#: 计划 id（每个用例一份独立的状态库，所以 id 相同也不会串行）。
PLAN_ID = "resumed-round-verdicts"

#: 被中断的那一轮的轮次号，与它**之前**那一轮。
CURRENT_ROUND = 2
PREV_ROUND = 1

#: 上一轮那条结论负责的范围（目录前缀）。
COVERS = ("backend/verification/",)

#: 本轮改到的文件 —— 与 :data:`COVERS` **不相交**。
DISJOINT_CHANGES = ("backend/server.py",)


# ---------------------------------------------------------------------------
# 小工具
# ---------------------------------------------------------------------------


def _plan(*vp_ids: str, test_command: Optional[str] = None) -> Dict[str, Any]:
    """一份只含给定验证点的计划。

    计划**必须**定义这些 id —— 计划没定义的 id，它的裁决会被当成孤儿隔离掉
    （``_quarantine_orphan_verdicts``），那测的就不是派发了。

    ``test_command`` 给那条验证点一条**验收命令**（生产里 ``api_test`` 之类
    的方法都带它）。命令是「结论的出处」：命令变了，那条结论说的就是另一件事，
    它得重跑（``verification_verdict_provenance``）。
    """
    vps = []
    for vp_id in vp_ids:
        vp = {
            "id": vp_id,
            "title": f"验证点 {vp_id}",
            "related_prd_criteria": ["AC-001"],
            "verification_method": "api_test",
            "verification_phase": 1,
            "priority": "medium",
            "expected_result": "通过",
            "covers_paths": list(COVERS),
        }
        if test_command is not None:
            vp["test_command"] = test_command
        vps.append(vp)
    return {
        "plan_id": PLAN_ID,
        "vps": vps,
        "criteria": [{"id": "AC-001", "text": "系统可用"}],
    }


def _plan_dir(tmp_path: Path) -> Path:
    """这个计划的目录（轮次作用域记录也落在这里）。"""
    plan_dir = tmp_path / "plans" / PLAN_ID
    plan_dir.mkdir(parents=True, exist_ok=True)
    return plan_dir


def _git(repo: Path, *args: str) -> str:
    """在 ``repo`` 里跑一条 git 命令，返回它的标准输出。"""
    proc = subprocess.run(
        ["git", *args],
        cwd=str(repo),
        capture_output=True,
        text=True,
        check=True,
    )
    return proc.stdout.strip()


def _project_dir(plan_dir: Path) -> Path:
    """这个计划要验的那棵树 —— 一个**真的** git 仓库。

    2026-12-31：一条结论得说得出「它是在哪棵树上判出来的」，执行器也得能
    读出「现在这棵树」。夹具里没有真树，量到的就是「答不出来」那条路（每条
    结论都失效 → 全部重跑），而不是本文件要钉的那条：「树没动 → 恢复同一轮
    不重跑本轮已有的结论」。
    """
    repo = plan_dir.parents[1] / "project"
    if (repo / ".git").exists():
        return repo
    (repo / "backend" / "verification").mkdir(parents=True)
    (repo / "backend" / "verification" / "module.py").write_text(
        "scoped\n", encoding="utf-8",
    )
    (repo / "backend" / "server.py").write_text("server\n", encoding="utf-8")
    _git(repo, "init", "-q")
    _git(repo, "config", "user.email", "resumed-round@example.com")
    _git(repo, "config", "user.name", "Resumed Round")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", "initial")
    return repo


def _head_sha(plan_dir: Path) -> str:
    """那棵树现在的 HEAD。"""
    return _git(_project_dir(plan_dir), "rev-parse", "HEAD")


def _write_scope(plan_dir: Path, round_no: int, changed: Any = ()) -> None:
    """记下某一轮的轮次作用域（HEAD / 上一轮 HEAD / 变更集）。

    记一轮就**发一个实例号** —— 实例号才是「这一轮」的身份（轮次号会重复）。

    2026-12-31：这里记的 HEAD 是**真的**那个。执行器要问树「现在长什么样」，
    而假 sha 与真 commit 没有共同祖先 —— 变更集算不出来，「本轮已有结论」
    那一条就会被判成失效（``scope_invalidated``），于是本文件要钉的契约
    根本走不到。
    """
    head = _head_sha(plan_dir)
    record_round_scope(
        plan_dir,
        round_no,
        head_sha=head,
        prev_head_sha=head,
        changed=changed,
    )


def _instance_of(plan_dir: Path, round_no: int) -> int:
    """那一轮**沿用**的实例号（被打断后恢复的那一轮拿回自己的实例）。"""
    return allocate_round_instance(plan_dir, round_no, resume=True)


def _verdict(
    plan_dir: Path,
    vp_id: str,
    plan: Dict[str, Any],
    status: str,
    *,
    round_no: int,
    instance: int,
    fingerprint: Optional[str] = None,
) -> Dict[str, Any]:
    """一条带**轮次**与**实例**戳的裁决 —— 生产上落库的就是这个样子。

    实例戳是承重的：它回答「这条结论属于哪一轮」。裁决落库时盖上它
    （``VerificationExecutor._stamp_round``），worker 侧的交接也按它分桶
    （``routes.verification._write_worker_resume_verdicts``）。

    2026-12-31：它还带着**判定时那棵树的 HEAD**（``head_sha``）。生产上每条
    结论都盖了它（``VerificationExecutor._stamp_head_sha``）；没有它的结论
    答不出「树变没变」，于是被判失效 → 重跑。夹具少了这一项，量到的就是
    那条失效路径，而不是本文件要钉的「树没动 → 不重跑」。
    """
    vp = next(v for v in plan["vps"] if v["id"] == vp_id)
    return {
        "vp_id": vp_id,
        "status": status,
        "reasons": [f"{status} in round {round_no}"],
        "evidence": {},
        "round": round_no,
        VERDICT_INSTANCE_FIELD: instance,
        "covers_paths": list(vp.get("covers_paths") or []),
        "definition_fingerprint": (
            fingerprint
            if fingerprint is not None
            else definition_fingerprint_for_vp(vp)
        ),
        VERDICT_HEAD_SHA_FIELD: _head_sha(plan_dir),
    }


def _db(tmp_path: Path):
    """一份带 ``plan_verification`` 行的状态库（返回 ``(conn, repo)``）。"""
    conn = open_db(tmp_path / "state.db")
    migrate(conn)
    repo = VerificationRepository(conn)
    repo.insert(PLAN_ID, verification_status="running", round=CURRENT_ROUND)
    conn.commit()
    return conn, repo


def _executor(
    plan_dir: Path,
    plan: Dict[str, Any],
    repo: Any,
    *,
    instance: int,
    dispatched: List[str],
) -> VerificationExecutor:
    """执行器 + 一个**记录派发**的 runner。

    runner 记录下每一次真正被叫起来的验证点 —— 那就是「真的派发」。
    """

    async def _runner(vp: Dict[str, Any]) -> Dict[str, Any]:
        dispatched.append(str(vp.get("id") or ""))
        return {"status": "PASSED", "reasons": ["ok"], "evidence": {}}

    return VerificationExecutor(
        verification_plan=plan,
        plan_id=PLAN_ID,
        plan_dir=plan_dir,
        sub_agent_runner=_runner,
        verif_repo=repo,
        round_no=CURRENT_ROUND,
        round_instance=instance,
        project_dir=_project_dir(plan_dir),
    )


# ---------------------------------------------------------------------------
# 1. 恢复同一轮：本轮已有的结论不再派发
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_a_resumed_round_does_not_re_run_its_own_red_verdicts(
    tmp_path: Path,
) -> None:
    """本轮自己判过的那些 —— 绿的红的一样 —— **不再派发**。

    现场（2026-12-29）：恢复那一轮把本轮已有的 4 条 ``FAILED`` + 1 条
    ``UNKNOWN`` 又派了一遍，结论一模一样。它们的代码与验收口径一个字没动，
    重跑买不到任何新信息 —— 这一轮的裁决就是它们。

    这里从**生产入口**进去（``VerificationExecutor.run``），看**真的**被
    派发了哪几条。
    """
    plan = _plan("VP-FAILED", "VP-UNKNOWN", "VP-PASSED", "VP-NEW")
    plan_dir = _plan_dir(tmp_path)
    _write_scope(plan_dir, PREV_ROUND, DISJOINT_CHANGES)
    _write_scope(plan_dir, CURRENT_ROUND, DISJOINT_CHANGES)
    instance = _instance_of(plan_dir, CURRENT_ROUND)

    conn, repo = _db(tmp_path)
    try:
        for vp_id, status in (
            ("VP-FAILED", "FAILED"),
            ("VP-UNKNOWN", "UNKNOWN"),
            ("VP-PASSED", "PASSED"),
        ):
            repo.append_verdict(
                PLAN_ID,
                _verdict(
                    plan_dir, vp_id, plan, status,
                    round_no=CURRENT_ROUND, instance=instance,
                ),
            )
        conn.commit()

        dispatched: List[str] = []
        ex = _executor(
            plan_dir, plan, repo, instance=instance, dispatched=dispatched,
        )

        await ex.run()

        assert dispatched == ["VP-NEW"], (
            "a resumed round must not re-run the verdicts it already has "
            f"— dispatched {dispatched!r}"
        )
        # 派发集与预判的派发集是**同一个集合**（同一份 predicate）。
        assert set(ex._dispatch_required_ids) == set(dispatched), (
            f"the dispatch set and the required set must be one set — got "
            f"{sorted(ex._dispatch_required_ids)!r} vs {dispatched!r}"
        )
        # 预判的派发数与真的派发数是**同一个数**。
        counts = ex.reuse_judgement["counts"]
        assert counts["dispatched"] == len(dispatched) == 1, (
            f"the predicted dispatch count must be what the round dispatches "
            f"— got {counts!r} vs {dispatched!r}"
        )
        assert counts["already_concluded"] == 3, (
            f"the three verdicts this round already has are its own — got "
            f"{counts!r}"
        )
        assert (
            counts["reused"] + counts["dispatched"] + counts["already_concluded"]
            + counts["deferred"]
            == counts["total"]
        ), f"the five numbers must describe one set — got {counts!r}"
    finally:
        conn.close()


@pytest.mark.asyncio
async def test_a_resumed_round_keeps_the_red_verdict_in_the_report(
    tmp_path: Path,
) -> None:
    """不重跑 ≠ 不算数 —— 那条结论仍然是这一轮的裁决。

    跳过的是**派发**，不是结论：那条 ``FAILED`` 仍在本轮的裁决表里，报告
    读的就是它。
    """
    plan = _plan("VP-FAILED", "VP-NEW")
    plan_dir = _plan_dir(tmp_path)
    _write_scope(plan_dir, PREV_ROUND, DISJOINT_CHANGES)
    _write_scope(plan_dir, CURRENT_ROUND, DISJOINT_CHANGES)
    instance = _instance_of(plan_dir, CURRENT_ROUND)

    conn, repo = _db(tmp_path)
    try:
        repo.append_verdict(
            PLAN_ID,
            _verdict(
                plan_dir, "VP-FAILED", plan, "FAILED",
                round_no=CURRENT_ROUND, instance=instance,
            ),
        )
        conn.commit()

        dispatched: List[str] = []
        ex = _executor(
            plan_dir, plan, repo, instance=instance, dispatched=dispatched,
        )

        await ex.run()

        verdicts = {
            str(entry.get("vp_id")): entry
            for entry in ex.collect_verdicts()
        }
        assert verdicts["VP-FAILED"]["status"] == "FAILED", (
            "the round's own verdict must stay in the ledger — got "
            f"{verdicts!r}"
        )
    finally:
        conn.close()


@pytest.mark.asyncio
async def test_a_deferred_verdict_is_still_dispatched(tmp_path: Path) -> None:
    """``DEFERRED`` 仍要派 —— 它说的是「这一轮还没跑」，不是结论。

    延后的全量关卡必须在前提消失后**真跑**：把它当成「已经答过」，它就永远
    不会被跑（``is_deferred_verdict`` / :func:`is_round_conclusion` 的分界）。
    """
    plan = _plan("VP-DEFERRED", "VP-NEW")
    plan_dir = _plan_dir(tmp_path)
    _write_scope(plan_dir, PREV_ROUND, DISJOINT_CHANGES)
    _write_scope(plan_dir, CURRENT_ROUND, DISJOINT_CHANGES)
    instance = _instance_of(plan_dir, CURRENT_ROUND)

    conn, repo = _db(tmp_path)
    try:
        repo.append_verdict(
            PLAN_ID,
            _verdict(
                plan_dir, "VP-DEFERRED", plan, "DEFERRED",
                round_no=CURRENT_ROUND, instance=instance,
            ),
        )
        conn.commit()

        dispatched: List[str] = []
        ex = _executor(
            plan_dir, plan, repo, instance=instance, dispatched=dispatched,
        )

        await ex.run()

        assert "VP-DEFERRED" in dispatched, (
            "a deferred point has not run this round — it must be dispatched "
            f"again — dispatched {dispatched!r}"
        )
    finally:
        conn.close()


@pytest.mark.asyncio
async def test_a_changed_definition_is_still_dispatched(tmp_path: Path) -> None:
    """定义指纹变了的那条仍要派 —— 那条结论说的是**另一件事**。

    计划改写了这条验证点：id 一样，问题不一样。关于旧问题的结论对不上新
    的问题，所以它要重跑。
    """
    plan = _plan("VP-CHANGED", "VP-NEW")
    plan_dir = _plan_dir(tmp_path)
    _write_scope(plan_dir, PREV_ROUND, DISJOINT_CHANGES)
    _write_scope(plan_dir, CURRENT_ROUND, DISJOINT_CHANGES)
    instance = _instance_of(plan_dir, CURRENT_ROUND)

    conn, repo = _db(tmp_path)
    try:
        repo.append_verdict(
            PLAN_ID,
            _verdict(
                plan_dir, "VP-CHANGED", plan, "FAILED",
                round_no=CURRENT_ROUND, instance=instance,
                fingerprint="sha-of-another-definition",
            ),
        )
        conn.commit()

        dispatched: List[str] = []
        ex = _executor(
            plan_dir, plan, repo, instance=instance, dispatched=dispatched,
        )

        await ex.run()

        assert "VP-CHANGED" in dispatched, (
            "a conclusion about another definition does not answer this one "
            f"— dispatched {dispatched!r}"
        )
    finally:
        conn.close()


# ---------------------------------------------------------------------------
# 2. 全新一轮：上一轮的红结论仍要重跑
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_a_brand_new_round_still_re_runs_the_previous_rounds_red(
    tmp_path: Path,
) -> None:
    """**全新一轮**（新实例）—— 上一轮的红结论照旧重跑。

    「skip the green ones, re-run the red ones」是**全新一轮**的规则：上一轮
    的绿结论能复用就复用，复用不了的（范围变了）就重跑；红的永远重跑。

    与「恢复同一轮」的区别是**实例**：新的一轮发自己的实例号，上一轮的
    结论在**上一个**实例的桶里 —— 它不是这一轮的裁决。
    """
    plan = _plan("VP-FAILED", "VP-NEW")
    plan_dir = _plan_dir(tmp_path)
    _write_scope(plan_dir, PREV_ROUND, DISJOINT_CHANGES)
    _write_scope(plan_dir, CURRENT_ROUND, DISJOINT_CHANGES)
    prev_instance = allocate_round_instance(plan_dir, PREV_ROUND, resume=True)
    # 全新一轮：**新**实例号。
    new_instance = allocate_round_instance(plan_dir, CURRENT_ROUND, resume=False)

    conn, repo = _db(tmp_path)
    try:
        repo.append_verdict(
            PLAN_ID,
            _verdict(
                plan_dir, "VP-FAILED", plan, "FAILED",
                round_no=PREV_ROUND, instance=prev_instance,
            ),
        )
        conn.commit()

        dispatched: List[str] = []
        ex = _executor(
            plan_dir, plan, repo, instance=new_instance, dispatched=dispatched,
        )

        await ex.run()

        assert "VP-FAILED" in dispatched, (
            "a brand new round re-runs the red ones — dispatched "
            f"{dispatched!r}"
        )
    finally:
        conn.close()


@pytest.mark.asyncio
async def test_another_instances_verdict_does_not_masquerade_as_this_rounds(
    tmp_path: Path,
) -> None:
    """**另一个实例**的那条结论不冒充「本轮已判」。

    轮次号会重复：``reset_rounds`` 把计数器归零之后，旧周期的第 2 轮与新
    周期的第 2 轮**共用一个轮次号**。身份是**实例号** —— 旧周期那条
    ``FAILED`` 带着旧周期的实例号，它不是新周期这一轮的裁决，那条验证点
    照旧要跑（2026-12-24 的 content-hub 现场：VP-038 在新一轮是 FAILED，
    却被旧周期第 3 轮的 PASSED 顶成「本轮已判」，于是它根本没跑）。

    这一条是「别修过头」的护栏：口径一旦退回到「按轮次号取」，它就会变红。
    """
    plan = _plan("VP-FAILED", "VP-NEW")
    plan_dir = _plan_dir(tmp_path)
    # 旧周期也有一轮第 2 轮 —— 轮次号一样，实例号不一样。
    _write_scope(plan_dir, CURRENT_ROUND, DISJOINT_CHANGES)
    old_instance = allocate_round_instance(plan_dir, CURRENT_ROUND, resume=True)
    # 新周期的新一轮：同号，不同实例。
    new_instance = allocate_round_instance(plan_dir, CURRENT_ROUND, resume=False)

    conn, repo = _db(tmp_path)
    try:
        repo.append_verdict(
            PLAN_ID,
            _verdict(
                plan_dir, "VP-FAILED", plan, "FAILED",
                round_no=CURRENT_ROUND, instance=old_instance,
            ),
        )
        conn.commit()

        dispatched: List[str] = []
        ex = _executor(
            plan_dir, plan, repo, instance=new_instance, dispatched=dispatched,
        )

        await ex.run()

        assert "VP-FAILED" in dispatched, (
            "another instance's verdict is not this round's conclusion — "
            f"dispatched {dispatched!r}"
        )
    finally:
        conn.close()


@pytest.mark.asyncio
async def test_a_recycled_instance_number_does_not_masquerade_as_this_round(
    tmp_path: Path,
) -> None:
    """**同一个实例号**、**另一个轮次号**的那条结论 —— 不是本轮的结论。

    实例号是**按计划目录**单调递增的（``verification_round_scope.json`` 里
    的那张实例表）。那份记录不在了（计划目录换了、记录被清掉）时，号从 1
    重新数 —— 于是新一轮拿到的号与上一轮撞上，上一轮那几条结论的实例戳
    就冒充成了本轮的（2026-12-29：修复后重新进入的那一轮因此**一条验证点
    都没跑**）。

    轮次号是第二道旁证：两边的轮次号都说得出且**不相等** → 矛盾 → 那条
    结论不是本轮的 → 照旧派发。

    这一条与上面那条互为镜像：上面钉的是「实例不同」，这条钉的是「实例
    相同、轮次号不同」。少了任何一道，另一道就足以让那条验证点不跑。
    """
    plan = _plan("VP-FAILED", "VP-NEW")
    plan_dir = _plan_dir(tmp_path)
    # 盘上只有第 1 轮 —— 它的实例号是 1。
    _write_scope(plan_dir, PREV_ROUND, DISJOINT_CHANGES)
    recycled = allocate_round_instance(plan_dir, PREV_ROUND, resume=True)

    conn, repo = _db(tmp_path)
    try:
        repo.append_verdict(
            PLAN_ID,
            _verdict(
                plan_dir, "VP-FAILED", plan, "FAILED",
                round_no=PREV_ROUND, instance=recycled,
            ),
        )
        conn.commit()

        dispatched: List[str] = []
        # 本轮：轮次号 2，实例号**又是 1**（号被重新数过）。
        ex = _executor(
            plan_dir, plan, repo, instance=recycled, dispatched=dispatched,
        )

        await ex.run()

        assert "VP-FAILED" in dispatched, (
            "a conclusion from another round does not answer this round — "
            f"dispatched {dispatched!r}"
        )
    finally:
        conn.close()


# ---------------------------------------------------------------------------
# 3. 「本轮已判」的三道旁证：出处、身份、定义
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_a_stale_verdict_is_still_dispatched(tmp_path: Path) -> None:
    """**出处过期**的那条结论 —— 照旧派发。

    命令变了，那条结论说的就是**另一件事**：它挣的是旧命令的功劳。契约是
    「命令变了要重跑」（``verification_verdict_provenance``）。旧代码靠
    ``_backfill_index_lists_from_verdicts`` 的摘除循环做到这件事 —— 而那个
    循环只摘了 ``_verdicts`` 与**轮次表**，漏了**实例桶**：而「本轮已经有
    结论」那份口径读的正是实例桶。于是恢复同一实例时，那条过期结论冒充成
    「本轮已判」→ 不再派发。
    """
    plan = _plan("VP-STALE", "VP-NEW", test_command="pytest -q")
    plan_dir = _plan_dir(tmp_path)
    _write_scope(plan_dir, PREV_ROUND, DISJOINT_CHANGES)
    _write_scope(plan_dir, CURRENT_ROUND, DISJOINT_CHANGES)
    instance = _instance_of(plan_dir, CURRENT_ROUND)

    conn, repo = _db(tmp_path)
    try:
        stale = _verdict(
            plan_dir, "VP-STALE", plan, "FAILED",
            round_no=CURRENT_ROUND, instance=instance,
        )
        # 这条结论挣的是**另一条命令**的功劳 → 出处过期。
        stale[COMMAND_FINGERPRINT_FIELD] = command_fingerprint("pytest --lf")
        repo.append_verdict(PLAN_ID, stale)
        conn.commit()

        dispatched: List[str] = []
        ex = _executor(
            plan_dir, plan, repo, instance=instance, dispatched=dispatched,
        )

        # 那条过期结论**不进本轮桶** —— 摘除循环要把实例桶里那一份也摘掉
        # （它只摘 ``_verdicts`` 与轮次表时，这条结论就留在桶里冒充「本轮已判」）。
        assert "VP-STALE" not in ex._current_round_bucket(), (
            "a stale conclusion must not stay in this round's bucket — got "
            f"{sorted(ex._current_round_bucket())!r}"
        )

        await ex.run()

        assert "VP-STALE" in dispatched, (
            "a conclusion earned under another command must be run again — "
            f"dispatched {dispatched!r}"
        )
    finally:
        conn.close()


@pytest.mark.asyncio
async def test_a_verdict_without_a_scope_record_does_not_masquerade(
    tmp_path: Path,
) -> None:
    """**本轮身份没有锚**时，旧周期的结论不冒充本轮的裁决。

    实例号是**按计划目录**单调递增的：那份轮次作用域记录不在了（计划目录
    换了、记录被清掉），号就从 1 重新数 —— 新一轮拿到的号与上一轮**撞上**。
    轮次号再撞上（计数器被重置、重新进入同一轮号），旧周期那条结论的**两个
    戳**都与本轮一致 —— 「实例号 + 轮次号」答不出「是不是本轮」。

    所以「本轮身份」必须锚在**不可变的树指纹**上：当前实例的作用域记录
    存在且带着 ``head_sha``（agent 层 ``_round_continues_existing_instance``
    是同一份口径）。读不出来 → 本轮桶当空 → **重跑**（安全的一侧）。
    """
    plan = _plan("VP-OLD", "VP-NEW")
    plan_dir = _plan_dir(tmp_path)
    # **不写**轮次作用域记录 —— 盘上根本没有这个计划的实例记录。
    recycled = 1

    conn, repo = _db(tmp_path)
    try:
        repo.append_verdict(
            PLAN_ID,
            _verdict(
                plan_dir, "VP-OLD", plan, "FAILED",
                round_no=CURRENT_ROUND, instance=recycled,
            ),
        )
        conn.commit()

        dispatched: List[str] = []
        ex = _executor(
            plan_dir, plan, repo, instance=recycled, dispatched=dispatched,
        )

        await ex.run()

        assert "VP-OLD" in dispatched, (
            "a verdict from another cycle must not answer this round — "
            f"dispatched {dispatched!r}"
        )
    finally:
        conn.close()


@pytest.mark.asyncio
async def test_a_verdict_without_a_definition_fingerprint_is_still_dispatched(
    tmp_path: Path,
) -> None:
    """**没有定义指纹**的那条结论 —— 照旧派发（fail closed）。

    它不能证明自己是在**现在这条定义**下挣来的（生产上每条结论都盖了指纹
    —— ``_stamp_definition_fingerprint``；旧数据没有）。基类那份规则是
    「无指纹 = 重跑」（``BaseExecutor._resumable_completed_ids``），这里与它
    **同一份**：否则跳过集与派发集各答一个，结论就漏下去了。
    """
    plan = _plan("VP-OLD", "VP-NEW")
    plan_dir = _plan_dir(tmp_path)
    _write_scope(plan_dir, PREV_ROUND, DISJOINT_CHANGES)
    _write_scope(plan_dir, CURRENT_ROUND, DISJOINT_CHANGES)
    instance = _instance_of(plan_dir, CURRENT_ROUND)

    conn, repo = _db(tmp_path)
    try:
        entry = _verdict(
            plan_dir, "VP-OLD", plan, "FAILED",
            round_no=CURRENT_ROUND, instance=instance,
        )
        entry.pop("definition_fingerprint", None)
        repo.append_verdict(PLAN_ID, entry)
        conn.commit()

        dispatched: List[str] = []
        ex = _executor(
            plan_dir, plan, repo, instance=instance, dispatched=dispatched,
        )

        await ex.run()

        assert "VP-OLD" in dispatched, (
            "a conclusion that cannot prove its definition must be run again "
            f"— dispatched {dispatched!r}"
        )
    finally:
        conn.close()


# ---------------------------------------------------------------------------
# 4. R7：本轮全部有结论 → 一条都不派发
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_a_round_whose_every_point_is_concluded_dispatches_nothing(
    tmp_path: Path,
) -> None:
    """本轮**每一条**都判过了 —— 这一轮**一条都不用派发**。

    用户那句原则：「停下来时状态冻结落盘，重启时像从没停过一样接着跑」——
    恢复的那一轮不该再派任何 ``vp_start``，直接进 ``report_judgment``。

    预判的派发数也必须是 0（它与真的派发集是同一个 predicate）。
    """
    plan = _plan("VP-PASSED", "VP-FAILED", "VP-UNKNOWN")
    plan_dir = _plan_dir(tmp_path)
    _write_scope(plan_dir, PREV_ROUND, DISJOINT_CHANGES)
    _write_scope(plan_dir, CURRENT_ROUND, DISJOINT_CHANGES)
    instance = _instance_of(plan_dir, CURRENT_ROUND)

    conn, repo = _db(tmp_path)
    try:
        for vp_id, status in (
            ("VP-PASSED", "PASSED"),
            ("VP-FAILED", "FAILED"),
            ("VP-UNKNOWN", "UNKNOWN"),
        ):
            repo.append_verdict(
                PLAN_ID,
                _verdict(
                    plan_dir, vp_id, plan, status,
                    round_no=CURRENT_ROUND, instance=instance,
                ),
            )
        conn.commit()

        dispatched: List[str] = []
        ex = _executor(
            plan_dir, plan, repo, instance=instance, dispatched=dispatched,
        )

        await ex.run()

        assert dispatched == [], (
            "a round whose every point is already concluded dispatches "
            f"nothing — dispatched {dispatched!r}"
        )
        counts = ex.reuse_judgement["counts"]
        assert counts["dispatched"] == 0, (
            f"the predicted dispatch count must be zero too — got {counts!r}"
        )
        assert counts["already_concluded"] == 3, (
            f"all three verdicts are this round's own — got {counts!r}"
        )
        assert set(ex._dispatch_required_ids) == set(), (
            f"the required set must be empty too — got "
            f"{sorted(ex._dispatch_required_ids)!r}"
        )
    finally:
        conn.close()


# ---------------------------------------------------------------------------
# 5. 理由词表一个字没动
# ---------------------------------------------------------------------------


def test_the_reason_words_are_unchanged(tmp_path: Path) -> None:
    """本轮判过但没过的那条，理由仍然是 ``not_passed_this_round``。

    那个词说的是**结论本身**（本轮判过，没过），不是「它会不会再跑」——
    会不会再跑由派发侧那份口径说。理由词表是跨模块的契约（父侧按它落库，
    卡片按它渲染），所以它一个字都不改。
    """
    plan = _plan("VP-FAILED")
    plan_dir = _plan_dir(tmp_path)
    _write_scope(plan_dir, PREV_ROUND, DISJOINT_CHANGES)
    _write_scope(plan_dir, CURRENT_ROUND, DISJOINT_CHANGES)
    instance = _instance_of(plan_dir, CURRENT_ROUND)

    conn, repo = _db(tmp_path)
    try:
        repo.append_verdict(
            PLAN_ID,
            _verdict(
                plan_dir, "VP-FAILED", plan, "FAILED",
                round_no=CURRENT_ROUND, instance=instance,
            ),
        )
        conn.commit()

        ex = _executor(plan_dir, plan, repo, instance=instance, dispatched=[])
        payload = ex._run_reuse_preflight()
        reasons = {
            str(entry.get("vp_id")): str(entry.get("reason"))
            for entry in payload.get("decisions") or []
        }

        assert reasons["VP-FAILED"] == REUSE_REASON_NOT_PASSED_THIS_ROUND, (
            f"the reason words are a cross-module contract — got {reasons!r}"
        )
    finally:
        conn.close()
