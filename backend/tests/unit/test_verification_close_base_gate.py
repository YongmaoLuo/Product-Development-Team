"""验证收口的基准对齐闸门：合了上游的树必须重新验证。

What this file witnesses
------------------------
一轮验证通过之后、**进入收尾阶段之前**，计划要再问一次：分支还跟
``origin/main`` 对齐吗？

* 对齐（``none``）→ 照旧进收尾阶段；
* 刚把上游合进来（``merged``）→ **不进**收尾阶段。树变了 —— 刚才那轮
  全绿的结论是关于合之前那棵树的 —— 所以闸门起**下一轮**验证
  （round+1，理由 ``base_drift_reverify``），那一轮占正常的轮次预算；
* 冲突（``conflicts``）→ 走现有的 base-drift 阻塞轮那条路（修复任务 +
  执行器 + 再验证一轮）；
* 工作树不干净（``dirty_tree``）/ 核验失败（``failed``）→ 收不了口：
  终态 ``failed``，停止原因 ``base_drift_dirty_tree`` / ``base_drift_failed``；
* 核验不了（``disabled`` / ``skipped``）→ 记一条 WARNING，继续现有流程。

没有要求书的计划**完全不受影响**：闸门只在 ``has_postprocess_spec``
为真时存在。

什么是真的，什么是注入的
------------------------
真的：真的临时 git 仓（真的 ``origin`` 远端、真的 ``git merge``）、
真的 ``PlanState``、真的闸门代码。

注入的：**基准核验的结果**（``check_and_merge_base`` 的返回）与**下一轮
验证的启动**（下一轮要真的起一轮验证，那件事在这里做不到，所以它被
换成一个记录器）。合并那一条是真的：
``test_the_close_gate_merges_a_real_upstream_base`` 里的仓真的被合了，
HEAD 真的变了。
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Dict, List, Optional, Tuple

import pytest

_BACKEND_DIR = Path(__file__).resolve().parents[2]
if str(_BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(_BACKEND_DIR))

# ``server`` first: ``verification_loop`` imports it and ``server`` imports
# back, so importing the inner one first trips the cycle.
import base_drift  # noqa: E402
import server as srv  # noqa: E402
import verification_loop as vl  # noqa: E402


PLAN_ID = "p-close-base-align-gate"

SPEC_FILENAME = "postprocess.json"

VALID_BOOK: Dict[str, Any] = {
    "items": [
        {
            "id": "publish-notes",
            "action": "发布说明",
            "acceptance_predicate": {"kind": "exit_code"},
            "evidence_requirement": {"kind": "exit_code"},
            "external": False,
            "required": True,
            "wait": {"type": "none"},
            "command": ["echo", "ok"],
        },
    ],
}


class _FakeRouting:
    """The routing repository, reduced to the CAS the passed round does."""

    def __init__(self) -> None:
        self.cases: List[Tuple[Any, ...]] = []

    def try_mark_phase(
        self, plan_id: str, expected: Any, phase: str
    ) -> None:
        """Record the phase CAS the round attempted."""
        self.cases.append((plan_id, expected, phase))


class _FakeVerification:
    """The verification store, reduced to the two calls the gate makes."""

    def __init__(self) -> None:
        self.rows: Dict[str, Dict[str, Any]] = {}
        self.init_calls: List[Tuple[Any, ...]] = []

    def current(self, plan_id: str) -> Optional[Dict[str, Any]]:
        """The plan's verification row — its round and its budget."""
        return self.rows.get(plan_id)

    def init_round(
        self, plan_id: str, *, round_n: int = 0, max_rounds: int = 0
    ) -> None:
        """Record the round the gate leaves on the row."""
        self.init_calls.append((plan_id, round_n, max_rounds))
        self.rows[plan_id] = {"round": round_n, "max_rounds": max_rounds}


class _RecordingLogger:
    """The plan's event logger, reduced to the one call the gate makes."""

    def __init__(self) -> None:
        self.events: List[Tuple[str, str, Dict[str, Any]]] = []

    def warning(self, event: str, message: str, **kwargs: Any) -> None:
        """Record one warning event."""
        data = kwargs.get("data")
        self.events.append(
            (event, message, dict(data) if isinstance(data, dict) else {})
        )


def _report(status: str, **kwargs: Any) -> base_drift.BaseDriftReport:
    """A base-drift report with one status — the gate's input."""
    return base_drift.BaseDriftReport(status=status, **kwargs)


@pytest.fixture
def armed(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> SimpleNamespace:
    """Arm the module: a plan root, a fake routing CAS, recorders.

    Attributes:
        plan_dir: The plan's directory.
        routing: The fake routing repository.
        terminals: Every terminal record the round wrote.
        started: Every plan id the finishing stage was asked to run.
        logger: The plan's event logger double.
        next_rounds: Every ``(plan_id, plan_dir, project_dir, round)`` the
            gate asked to verify next.
        blocks: Every blocked round the gate recorded.
        repairs: Every repair task the gate persisted.
        repair_runs: Every repair execution the gate dispatched.
        checks: Every base-drift check the gate asked for.
        real_check: The real ``check_and_merge_base`` — the case that
            needs a real repository restores it.
    """
    plans_root = tmp_path / "plans"
    plans_root.mkdir(parents=True, exist_ok=True)
    monkeypatch.setattr(srv, "PLANS_DIR", plans_root)

    routing = _FakeRouting()
    verif = _FakeVerification()
    verif.rows[PLAN_ID] = {"round": 2, "max_rounds": 5}
    monkeypatch.setattr(
        srv, "_open_verification_state", lambda: (None, routing, verif)
    )

    terminals: List[Tuple[Any, ...]] = []

    def _record_terminal(
        plan_id: str, status: str, stop_reason: Optional[str], **kwargs: Any
    ) -> None:
        terminals.append((plan_id, status, stop_reason, kwargs))

    monkeypatch.setattr(srv, "_record_verification_terminal", _record_terminal)

    started: List[str] = []
    monkeypatch.setattr(
        vl, "_start_postprocess",
        lambda plan_id, on_failure=None: started.append(plan_id),
    )

    logger = _RecordingLogger()
    monkeypatch.setattr(vl, "_verification_event_logger", lambda _dir: logger)

    dispatches: List[Tuple[Any, ...]] = []

    def _fake_dispatch(
        plan_dir: Any, plan_id: str, *, reason: str = ""
    ) -> None:
        dispatches.append((plan_dir, plan_id, reason))

    monkeypatch.setattr(vl, "_record_dispatch_bindings", _fake_dispatch)

    next_rounds: List[Tuple[Any, ...]] = []

    def _fake_repair_factory(
        plan_id: str, project_dir: Any, tool: Any = None, **kwargs: Any
    ) -> Any:
        next_rounds.append((plan_id, project_dir, tool, kwargs))

        def _on_complete(*args: Any, **_: Any) -> None:
            next_rounds.append(("callback", plan_id))

        return _on_complete

    monkeypatch.setattr(vl, "_make_repair_on_complete", _fake_repair_factory)

    blocks: List[Tuple[Any, ...]] = []

    def _fake_block(
        plan_id: str, round_token: Any, blocked: Any, **kwargs: Any
    ) -> None:
        blocks.append((plan_id, round_token, blocked, kwargs))

    monkeypatch.setattr(vl, "_record_base_drift_round_block", _fake_block)

    repairs: List[Tuple[Any, ...]] = []

    def _fake_repair_task(
        plan_id: str,
        plan_dir: Any,
        project_dir: Any,
        round_number: int,
        report: Any,
    ) -> str:
        repairs.append((plan_id, plan_dir, project_dir, round_number, report))
        return "repair-r3-01"

    # 2026-12-13（第三轮评审）：旧名（``_persist_close_base_drift_repair_task``）
    # 已被删掉 —— 收口闸门直接调 :func:`_ensure_base_drift_repair_task`，同一件事
    # 不该有两个名字。这里 monkeypatch 的就是那一个实现。
    # ``raising=False``：这个名字是本次改动新加的 —— 生产代码里还没有它
    # 的时候（负控：把改动撤掉），这一处照样能装上，测试于是**断言**红，
    # 而不是停在装夹具那一步。
    monkeypatch.setattr(
        vl, "_ensure_base_drift_repair_task", _fake_repair_task,
        raising=False,
    )

    repair_runs: List[Tuple[Any, ...]] = []

    def _fake_repair_run(plan_id: str, project_dir: Any, **kwargs: Any) -> None:
        repair_runs.append((plan_id, project_dir, kwargs))

    monkeypatch.setattr(srv, "_run_repair_execution_async", _fake_repair_run)

    real_check = base_drift.check_and_merge_base
    checks: List[Tuple[Any, ...]] = []

    def _fake_check(project_dir: Any, **kwargs: Any) -> Any:
        checks.append((project_dir, kwargs))
        return _report(base_drift.STATUS_NONE)

    monkeypatch.setattr(base_drift, "check_and_merge_base", _fake_check)

    plan_dir = plans_root / PLAN_ID
    plan_dir.mkdir(parents=True, exist_ok=True)

    return SimpleNamespace(
        plan_dir=plan_dir,
        routing=routing,
        terminals=terminals,
        started=started,
        logger=logger,
        next_rounds=next_rounds,
        dispatches=dispatches,
        verif=verif,
        blocks=blocks,
        repairs=repairs,
        repair_runs=repair_runs,
        checks=checks,
        real_check=real_check,
    )


def _write_book(plan_dir: Path) -> Path:
    """Write the legal requirement book into the plan directory."""
    path = plan_dir / SPEC_FILENAME
    path.write_text(
        json.dumps(VALID_BOOK, ensure_ascii=False), encoding="utf-8"
    )
    return path


def _use_project_dir(monkeypatch: pytest.MonkeyPatch, project_dir: Any) -> None:
    """Point the plan at ``project_dir`` — the tree the gate merges into."""
    monkeypatch.setattr(srv, "_get_project_dir", lambda _plan_id: project_dir)


# ---------------------------------------------------------------------
# A plan that declares nothing is not touched at all
# ---------------------------------------------------------------------


def test_a_plan_without_a_requirement_book_is_never_asked_about_alignment(
    armed: SimpleNamespace, monkeypatch: pytest.MonkeyPatch
):
    """没有要求书 → 闸门一次都不问，行为与从前逐字一致。"""
    _use_project_dir(monkeypatch, armed.plan_dir.parent)
    ps = srv.PlanState(armed.plan_dir)

    vl._handle_passed_round(PLAN_ID, 2, ps)

    assert armed.checks == [], "a plan without a book must not be checked"
    assert ps.get_current_phase() == "completed"
    assert len(armed.terminals) == 1
    assert armed.terminals[0][1] == "passed"


# ---------------------------------------------------------------------
# Aligned — the finishing stage goes on
# ---------------------------------------------------------------------


def test_an_aligned_branch_enters_the_finishing_stage(
    armed: SimpleNamespace, monkeypatch: pytest.MonkeyPatch
):
    """对齐（``none``）→ 照旧进收尾阶段，终态不由验证写。"""
    _write_book(armed.plan_dir)
    _use_project_dir(monkeypatch, armed.plan_dir.parent)
    ps = srv.PlanState(armed.plan_dir)

    vl._handle_passed_round(PLAN_ID, 2, ps)

    assert len(armed.checks) == 1, armed.checks
    assert ps.get_current_phase() == "post_processing"
    assert armed.started == [PLAN_ID]
    assert armed.terminals == []


# ---------------------------------------------------------------------
# Merged — the tree changed, so the next round has to verify it
# ---------------------------------------------------------------------


def _merged_report() -> base_drift.BaseDriftReport:
    """A report shaped like the one a real merge produces."""
    return _report(
        base_drift.STATUS_MERGED,
        base_ref="origin/main",
        base_sha="base-sha",
        behind=3,
        ahead=1,
        head_before="head-before",
        head_after="head-after",
        merge_commit="merge-commit",
    )


def test_a_merged_base_does_not_enter_the_finishing_stage(
    armed: SimpleNamespace, monkeypatch: pytest.MonkeyPatch
):
    """刚合进来的上游 → 不进收尾阶段，起下一轮验证。"""
    _write_book(armed.plan_dir)
    _use_project_dir(monkeypatch, armed.plan_dir.parent)
    monkeypatch.setattr(
        base_drift,
        "check_and_merge_base",
        lambda project_dir, **kwargs: _merged_report(),
    )
    ps = srv.PlanState(armed.plan_dir)

    vl._handle_passed_round(PLAN_ID, 2, ps)

    assert armed.started == [], "the finishing stage must not run"
    assert ps.get_current_phase() != "post_processing"
    assert armed.terminals == [], "the next round is still running"

    # 这一轮的 dispatch 理由写明它**为什么**跑 —— 是基准对齐
    assert armed.dispatches, armed.dispatches
    assert armed.dispatches[0][1] == PLAN_ID, armed.dispatches
    assert armed.dispatches[0][2] == vl.BASE_DRIFT_REVERIFY_REASON, (
        armed.dispatches
    )

    # 下一轮验证真的被起头：修复轮那条路上的回调被调用了
    assert armed.next_rounds, armed.next_rounds
    assert armed.next_rounds[0][0] == PLAN_ID, armed.next_rounds
    assert ("callback", PLAN_ID) in armed.next_rounds, armed.next_rounds

    # 下一轮是 round + 1：行上留着刚过的那一轮，生产的那段算术给出 +1
    row = armed.verif.rows[PLAN_ID]
    assert row["round"] == 2, row
    next_round, _max_rounds, exhausted = vl._plan_next_round(row)
    assert next_round == 3, (next_round, row)
    assert exhausted is False


def test_a_merged_base_writes_the_audit_event(
    armed: SimpleNamespace, monkeypatch: pytest.MonkeyPatch
):
    """合并这件事要留痕：事件名 + 合并前后两个 HEAD sha + 基准 sha。"""
    _write_book(armed.plan_dir)
    _use_project_dir(monkeypatch, armed.plan_dir.parent)
    monkeypatch.setattr(
        base_drift,
        "check_and_merge_base",
        lambda project_dir, **kwargs: _merged_report(),
    )
    ps = srv.PlanState(armed.plan_dir)

    vl._handle_passed_round(PLAN_ID, 2, ps)

    assert armed.logger.events, armed.logger.events
    name, _message, data = armed.logger.events[0]
    assert name == vl.BASE_DRIFT_CLOSE_MERGED_EVENT, armed.logger.events
    assert data["head_before"] == "head-before", data
    assert data["head_after"] == "head-after", data
    assert data["base_sha"] == "base-sha", data
    assert data["merge_commit"] == "merge-commit", data


def test_a_merged_base_with_a_spent_budget_fails_the_verification(
    armed: SimpleNamespace, monkeypatch: pytest.MonkeyPatch
):
    """轮次预算用完了 → 终态 failed，停止原因看得出是基准对齐导致的。"""
    _write_book(armed.plan_dir)
    _use_project_dir(monkeypatch, armed.plan_dir.parent)
    monkeypatch.setattr(
        base_drift,
        "check_and_merge_base",
        lambda project_dir, **kwargs: _merged_report(),
    )
    # 这一轮已经是最后一轮：下一轮超预算。
    armed.verif.rows[PLAN_ID] = {"round": 2, "max_rounds": 2}
    ps = srv.PlanState(armed.plan_dir)

    vl._handle_passed_round(PLAN_ID, 2, ps)

    assert armed.started == [], "the finishing stage must not run"
    assert len(armed.terminals) == 1, armed.terminals
    plan_id, status, stop_reason, _kwargs = armed.terminals[0]
    assert plan_id == PLAN_ID
    assert status == "failed"
    assert stop_reason == vl.BASE_DRIFT_REVERIFY_EXHAUSTED_STOP_REASON


# ---------------------------------------------------------------------
# Conflicts — the existing blocked-round path
# ---------------------------------------------------------------------


def test_a_conflicted_base_blocks_the_round_and_asks_for_a_repair(
    armed: SimpleNamespace, monkeypatch: pytest.MonkeyPatch
):
    """冲突 → 阻塞轮 + 修复任务 + 执行器修完再验证。"""
    _write_book(armed.plan_dir)
    _use_project_dir(monkeypatch, armed.plan_dir.parent)
    monkeypatch.setattr(
        base_drift,
        "check_and_merge_base",
        lambda project_dir, **kwargs: _report(
            base_drift.STATUS_CONFLICTS,
            base_ref="origin/main",
            base_sha="base-sha",
            behind=2,
            ahead=1,
            conflict_files=[{"path": "a.py", "conflict_blocks": 1}],
        ),
    )
    ps = srv.PlanState(armed.plan_dir)

    vl._handle_passed_round(PLAN_ID, 2, ps)

    assert armed.started == [], "the finishing stage must not run"
    assert ps.get_current_phase() != "post_processing"

    # 冲突变成一条修复任务
    assert len(armed.repairs) == 1, armed.repairs
    assert armed.repairs[0][3] == 2, armed.repairs

    # 轮次被写成「被阻塞」
    assert len(armed.blocks) == 1, armed.blocks
    _plan_id, _token, blocked, kwargs = armed.blocks[0]
    assert blocked["status"] == base_drift.STATUS_CONFLICTS, blocked
    assert kwargs.get("repair_task_id") == "repair-r3-01", kwargs

    # 执行器被叫起来修
    assert len(armed.repair_runs) == 1, armed.repair_runs
    assert (
        armed.repair_runs[0][2].get("scene")
        == base_drift.BASE_DRIFT_MERGE_SCENE
    ), armed.repair_runs


# ---------------------------------------------------------------------
# The two ways the gate itself fails
# ---------------------------------------------------------------------


def test_a_dirty_working_tree_fails_the_verification(
    armed: SimpleNamespace, monkeypatch: pytest.MonkeyPatch
):
    """工作树不干净 → 收不了口：终态 failed，停止原因 dirty_tree。"""
    _write_book(armed.plan_dir)
    _use_project_dir(monkeypatch, armed.plan_dir.parent)
    monkeypatch.setattr(
        base_drift,
        "check_and_merge_base",
        lambda project_dir, **kwargs: _report(
            base_drift.STATUS_DIRTY_TREE,
            base_ref="origin/main",
            behind=1,
            ahead=0,
            stderr_excerpt="error: Your local changes would be overwritten",
        ),
    )
    ps = srv.PlanState(armed.plan_dir)

    vl._handle_passed_round(PLAN_ID, 2, ps)

    assert armed.started == [], "the finishing stage must not run"
    assert len(armed.terminals) == 1, armed.terminals
    _plan_id, status, stop_reason, _kwargs = armed.terminals[0]
    assert status == "failed"
    assert stop_reason == vl.BASE_DRIFT_DIRTY_TREE_STOP_REASON


def test_a_failed_alignment_check_fails_the_verification(
    armed: SimpleNamespace, monkeypatch: pytest.MonkeyPatch
):
    """核验失败 → 收不了口：终态 failed，停止原因 base_drift_failed。"""
    _write_book(armed.plan_dir)
    _use_project_dir(monkeypatch, armed.plan_dir.parent)
    monkeypatch.setattr(
        base_drift,
        "check_and_merge_base",
        lambda project_dir, **kwargs: _report(
            base_drift.STATUS_FAILED,
            base_ref="origin/main",
            stderr_excerpt="fatal: bad revision 'origin/main'",
        ),
    )
    ps = srv.PlanState(armed.plan_dir)

    vl._handle_passed_round(PLAN_ID, 2, ps)

    assert armed.started == [], "the finishing stage must not run"
    assert len(armed.terminals) == 1, armed.terminals
    _plan_id, status, stop_reason, _kwargs = armed.terminals[0]
    assert status == "failed"
    assert stop_reason == vl.BASE_DRIFT_FAILED_STOP_REASON


# ---------------------------------------------------------------------
# The unverifiable alignment — warn and go on
# ---------------------------------------------------------------------


def test_an_unverifiable_alignment_warns_and_goes_on(
    armed: SimpleNamespace, monkeypatch: pytest.MonkeyPatch
):
    """核验不了（``disabled``）→ 记一条 WARNING，继续现有流程。"""
    _write_book(armed.plan_dir)
    _use_project_dir(monkeypatch, armed.plan_dir.parent)
    monkeypatch.setattr(
        base_drift,
        "check_and_merge_base",
        lambda project_dir, **kwargs: _report(base_drift.STATUS_DISABLED),
    )
    ps = srv.PlanState(armed.plan_dir)

    vl._handle_passed_round(PLAN_ID, 2, ps)

    assert ps.get_current_phase() == "post_processing"
    assert armed.started == [PLAN_ID]


# ---------------------------------------------------------------------
# The real thing: a real repository, a real merge
# ---------------------------------------------------------------------


def _git(repo: Path, *args: str, check: bool = True) -> str:
    """Run one git command in ``repo``; return its stripped stdout."""
    environment = dict(os.environ)
    environment["GIT_MERGE_AUTOEDIT"] = "no"
    environment["GIT_EDITOR"] = "true"
    completed = subprocess.run(
        ["git", "-C", str(repo), *args],
        check=check,
        capture_output=True,
        text=True,
        env=environment,
    )
    return completed.stdout.strip()


def _init_repo(path: Path) -> None:
    """A scratch repository with a local committing identity."""
    path.mkdir(parents=True, exist_ok=True)
    _git(path, "init", "--quiet", "-b", "main")
    for key, value in (
        ("user.email", "gate@example.invalid"),
        ("user.name", "gate"),
        ("commit.gpgsign", "false"),
    ):
        _git(path, "config", key, value)


def _behind_worktree(tmp_path: Path) -> Tuple[Path, str, str]:
    """A clone whose ``origin/main`` moved ahead of it.

    Returns:
        ``(work, head_before, upstream_sha)`` — the clone, the sha it is
        at before the gate runs, and the sha upstream is at.
    """
    remote = tmp_path / "remote.git"
    remote.mkdir(parents=True, exist_ok=True)
    subprocess.run(
        ["git", "init", "--bare", "--quiet", str(remote)],
        check=True,
        capture_output=True,
        text=True,
    )

    seed = tmp_path / "seed"
    _init_repo(seed)
    (seed / "base.txt").write_text("base\n", encoding="utf-8")
    _git(seed, "add", "base.txt")
    _git(seed, "commit", "--quiet", "-m", "base")
    _git(seed, "remote", "add", "origin", str(remote))
    _git(seed, "push", "--quiet", "origin", "main")

    work = tmp_path / "work"
    subprocess.run(
        ["git", "clone", "--quiet", "-b", "main", str(remote), str(work)],
        check=True,
        capture_output=True,
        text=True,
    )
    for key, value in (
        ("user.email", "gate@example.invalid"),
        ("user.name", "gate"),
        ("commit.gpgsign", "false"),
    ):
        _git(work, "config", key, value)
    (work / "local.txt").write_text("local\n", encoding="utf-8")
    _git(work, "add", "local.txt")
    _git(work, "commit", "--quiet", "-m", "local")
    head_before = _git(work, "rev-parse", "HEAD")

    upstream = tmp_path / "upstream"
    subprocess.run(
        ["git", "clone", "--quiet", "-b", "main", str(remote), str(upstream)],
        check=True,
        capture_output=True,
        text=True,
    )
    for key, value in (
        ("user.email", "gate@example.invalid"),
        ("user.name", "gate"),
        ("commit.gpgsign", "false"),
    ):
        _git(upstream, "config", key, value)
    (upstream / "upstream.txt").write_text("upstream\n", encoding="utf-8")
    _git(upstream, "add", "upstream.txt")
    _git(upstream, "commit", "--quiet", "-m", "upstream")
    _git(upstream, "push", "--quiet", "origin", "main")
    upstream_sha = _git(upstream, "rev-parse", "HEAD")

    _git(work, "fetch", "--quiet", "origin")
    return work, head_before, upstream_sha


def test_the_close_gate_merges_a_real_upstream_base(
    armed: SimpleNamespace, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
):
    """真的仓：主线前进以后，收口闸门真的把上游合进来，然后起下一轮。

    这是这条改动唯一一处**真的动 git** 的地方：``git merge`` 跑的是
    ``base_drift.check_and_merge_base`` 里的那一条，仓里的 HEAD 真的变了，
    ``origin/main`` 真的成了 HEAD 的祖先。
    """
    work, head_before, upstream_sha = _behind_worktree(tmp_path / "repos")
    _write_book(armed.plan_dir)
    _use_project_dir(monkeypatch, work)
    monkeypatch.setenv("PDT_BASE_DRIFT_ENABLED", "1")
    monkeypatch.setenv("PDT_BASE_DRIFT_BASE", "origin/main")
    # 这一条用真的核验：真的仓、真的 fetch、真的 merge。
    monkeypatch.setattr(
        base_drift, "check_and_merge_base", armed.real_check
    )
    ps = srv.PlanState(armed.plan_dir)

    vl._handle_passed_round(PLAN_ID, 1, ps)

    # 真的合了：HEAD 变了，上游成了祖先
    head_after = _git(work, "rev-parse", "HEAD")
    assert head_after != head_before, "the gate did not merge anything"
    _git(work, "merge-base", "--is-ancestor", "origin/main", "HEAD")
    assert (work / "upstream.txt").is_file(), "the upstream content is missing"
    assert upstream_sha in _git(
        work, "rev-list", "--parents", "-n", "1", "HEAD"
    )

    # 不进收尾阶段；起下一轮（round+1）
    assert armed.started == [], "the finishing stage must not run"
    assert ps.get_current_phase() != "post_processing"
    assert armed.next_rounds, armed.next_rounds
    row = armed.verif.rows[PLAN_ID]
    assert row["round"] == 1, row
    assert vl._plan_next_round(row)[0] == 2, row

    # 合并留痕
    names = [event[0] for event in armed.logger.events]
    assert vl.BASE_DRIFT_CLOSE_MERGED_EVENT in names, armed.logger.events
