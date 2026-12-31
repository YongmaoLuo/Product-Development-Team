"""修复批次与失败验证点**毫无交集** —— 告警、回到修复生成、连续两次问人。

背景（2026-12-31）
------------------
一批修复改完了，然后循环**照常**跑了一遍验证。问题是：那批修复改的东西与
失败的验证点负责的那一片**毫无交集** —— 那些点一个都没被碰过，于是这一轮
验证只会得到**同样**的失败。白烧一整轮。

本文件钉住的三件事
------------------
1. **毫无交集** → **不启动验证轮**，记一条告警，回到「生成修复任务」的流程；
2. **连续第二次**毫无交集 → **创建 HITL 决策**并把链停下（自动修复连着两批
   都打偏，再自动试第三次只是烧钱）；
3. **有交集** → 正常走验证轮（这条是负控：判据不许把正常的修复也拦下来）。

钉住它们的**理由**：判据要问的两份事实（改动集、失败点的范围）都是**真的**
git 事实与盘上的报告，所以这个文件要一个**真的 git 仓库**与一份**真的报
告** —— 一个假的仓库量的是「框架怎么读一个不存在的 commit」。

**负控**：``test_executor_reuse_vloop_fixes.py`` 钉的是复用**行为**，
``test_verification_scope_invalidation.py`` 钉的是「范围失效」那条判据；本
文件钉的是**修复批次**这一侧。
"""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path
from typing import Any, Dict, List, Optional, Set

import pytest

_BACKEND_DIR = Path(__file__).resolve().parents[2]
_REPO_ROOT = _BACKEND_DIR.parent
for _entry in (_BACKEND_DIR, _REPO_ROOT):
    if str(_entry) not in sys.path:
        sys.path.insert(0, str(_entry))

import server  # noqa: E402  (imported for its side effect)
import round_process_ledger  # noqa: E402
import verification_loop as vl  # noqa: E402
from state_machine.repositories.verification_repository import (  # noqa: E402
    VerificationRepository,
)
from verification_round_scope import record_round_scope  # noqa: E402

pytestmark = pytest.mark.unit

PLAN_ID = "repair-misses-failed-vps"

#: The file the failing point is responsible for.
TARGET = "backend/target.py"

#: A file it is **not** responsible for.
OUTSIDE = "backend/other.py"


def _git(repo: Path, *args: str) -> str:
    proc = subprocess.run(
        ["git", *args],
        cwd=str(repo),
        capture_output=True,
        text=True,
        check=True,
    )
    return proc.stdout.strip()


class _World:
    """Everything the callback touched, recorded as it happened."""

    def __init__(
        self, plan_id: str, plan_dir: Path, project_dir: Path,
    ) -> None:
        self.plan_id = plan_id
        self.plan_dir = plan_dir
        self.project_dir = project_dir
        #: every ``check_cycle_conditions`` call
        self.cycles: List[Dict[str, Any]] = []
        #: every verification round the callback dispatched
        self.dispatched: List[Dict[str, Any]] = []
        #: every terminal verdict the callback wrote
        self.terminals: List[Dict[str, Any]] = []
        #: every repair-executor dispatch
        self.executor_dispatches: List[Any] = []
        #: every round event the callback wrote ``(kind, sub_kind)``
        self.events: List[Any] = []
        #: every plan logger the callback was handed
        self.loggers: List[Any] = []
        #: every orchestrator the callback built
        self.orchestrators: List[Any] = []
        #: the repair tasks the (fake) generator hands back
        self.repair_tasks: List[Dict[str, Any]] = [
            {"id": "repair-1", "failed_vp_id": "VP-001"},
        ]


def _write_plan_and_report(plan_dir: Path) -> None:
    """The plan's own scope and the previous round's report.

    The report is the **source** for "which points failed last round" — the
    same file the repair generation reads.
    """
    plan_dir.mkdir(parents=True, exist_ok=True)
    (plan_dir / "verification_plan.json").write_text(
        json.dumps({
            "verification_points": [
                {
                    "id": "VP-001",
                    "title": "验证点 VP-001",
                    "covers_paths": [TARGET],
                },
            ],
        }, ensure_ascii=False),
        encoding="utf-8",
    )
    (plan_dir / "verification_report.json").write_text(
        json.dumps({
            "overall_status": "FAILED",
            "verification_results": [
                {
                    "id": "VP-001",
                    "status": "FAILED",
                    "actual_result": f"the check inside {TARGET} failed",
                    "evidence": "",
                },
            ],
        }, ensure_ascii=False),
        encoding="utf-8",
    )


def _snapshot_the_report(plan_dir: Path) -> None:
    """把上一轮的结论搬进 ``rounds[-1].results``，并清空顶层。

    这就是 ``snapshot_round_results`` + ``clear_round_results`` 在**新一轮
    开工时**做的事（``verification/orchestrator.py`` 的 round start）。

    报告在这个形状下**仍然是"上一轮有失败"的报告** —— 失败点只是搬了家。
    只读顶层 ``verification_results`` 的读法在这里读到**零个失败点**，于是
    「这批修复打偏了吗」永远答「没有失败点 → 没有打偏」。
    """
    path = plan_dir / "verification_report.json"
    data = json.loads(path.read_text(encoding="utf-8"))
    data["rounds"] = [{
        "round": 0,
        "results": data.get("verification_results") or [],
        "snapshot_at": "2026-12-31T00:00:00Z",
    }]
    data["verification_results"] = []
    path.write_text(
        json.dumps(data, indent=2, ensure_ascii=False), encoding="utf-8",
    )


@pytest.fixture
def world(monkeypatch: Any, tmp_path: Path, isolated_data_root, make_plan):
    """Wire the callback's world and hand back the recorder."""
    plan_id = make_plan(phase="executing", plan_id=PLAN_ID)
    plan_dir = isolated_data_root.plan_dir(plan_id)
    _write_plan_and_report(plan_dir)

    # A **real** repository: the change set is a git fact.
    project_dir = tmp_path / "project"
    (project_dir / "backend").mkdir(parents=True)
    (project_dir / "backend" / "target.py").write_text(
        "target = 1\n", encoding="utf-8",
    )
    (project_dir / "backend" / "other.py").write_text(
        "other = 1\n", encoding="utf-8",
    )
    _git(project_dir, "init", "-q")
    _git(project_dir, "config", "user.email", "repair@example.com")
    _git(project_dir, "config", "user.name", "Repair Scope")
    _git(project_dir, "add", "-A")
    _git(project_dir, "commit", "-q", "-m", "initial")
    baseline = _git(project_dir, "rev-parse", "HEAD")

    # The round scope: the tree the previous verification round stood on.
    record_round_scope(
        plan_dir, 1, head_sha=baseline, prev_head_sha=baseline,
    )

    w = _World(plan_id, plan_dir, project_dir)
    w.baseline = baseline

    round_process_ledger.reset_for_tests()

    # The round counter's row — the counter below rides on it.
    conn = isolated_data_root.connect()
    try:
        VerificationRepository(conn).init_round(
            plan_id, round_n=0, max_rounds=5,
        )
    finally:
        conn.close()

    monkeypatch.setattr(server, "_plan_dir", lambda _pid: plan_dir)
    monkeypatch.setattr(
        server, "create_coding_tool", lambda *_a, **_kw: object(),
    )

    class _Orchestrator:
        def __init__(self, *_a: Any, **_kw: Any) -> None:
            # The same-failure counters the real orchestrator keeps in its
            # loop-tracking file.  ``check_cycle_conditions`` bumps them;
            # re-judging the **same** round must not.
            self._previous_failed_keys = {("VP-001", "broken")}
            self._same_failure_counts = {"VP-001|broken": 1}
            self.saved_payloads: List[Any] = []
            w.orchestrators.append(self)

        def check_cycle_conditions(
            self, _report: Any, round_number: Optional[int] = None,
        ) -> Dict[str, Any]:
            w.cycles.append({"round_number": round_number})
            # The real one bumps the counter for the failures of the report
            # it is given.
            self._same_failure_counts["VP-001|broken"] += 1
            return {
                "status": "failed",
                "repair_tasks": list(w.repair_tasks),
                "stop_reason": None,
            }

        def _save_loop_tracking(self) -> None:
            self.saved_payloads.append({
                "previous_failed_keys": sorted(self._previous_failed_keys),
                "same_failure_counts": dict(self._same_failure_counts),
            })

    monkeypatch.setattr(server, "VerificationOrchestrator", _Orchestrator)

    def _record_terminal(
        _pid: str, status: str, stop_reason: Optional[str], **kwargs: Any,
    ) -> None:
        w.terminals.append({
            "status": status,
            "stop_reason": stop_reason,
            **kwargs,
        })

    monkeypatch.setattr(
        server, "_record_verification_terminal", _record_terminal,
    )

    def _executor_dispatch(*_a: Any, **_kw: Any) -> None:
        w.executor_dispatches.append(True)

    monkeypatch.setattr(
        server, "_run_repair_execution_async", _executor_dispatch,
    )

    def _dispatch(
        _pid: str, _plan_dir: Path, _orch: Any, round_number: int, **kwargs: Any,
    ):
        w.dispatched.append({
            "round_number": round_number,
            "resume": kwargs.get("resume"),
        })
        return {}, None

    monkeypatch.setattr(vl, "_dispatch_verification_round", _dispatch)

    monkeypatch.setattr(vl, "_repair_path_stop_reason", lambda _pid: "")
    monkeypatch.setattr(vl, "_get_pending_repair_tasks", lambda *_a, **_kw: [])
    def _event_logger(_plan_dir: Path):
        class _Logger:
            """The shape of :class:`execution_logger.ExecutionLogger`.

            **Not** a callable: the real logger is an object with
            ``error(event, message, data=...)``.  A fake that is a plain
            function would let a call site that treats the logger as a
            callable pass its test while writing **nothing** in
            production — so the fake has the real shape.
            """

            def __init__(self) -> None:
                self.entries: List[Any] = []

            def error(
                self, event: str, message: str, data: Any = None,
            ) -> None:
                self.entries.append((event, message, data))

        logger = _Logger()
        w.loggers.append(logger)
        return logger

    monkeypatch.setattr(vl, "_verification_event_logger", _event_logger)

    import verification_cancel as _vc_mod

    monkeypatch.setattr(_vc_mod, "is_cancelled", lambda _pid: False)

    yield w

    server._verification_legacy_state.pop(plan_id, None)
    server._verification_state.pop(plan_id, None)
    round_process_ledger.reset_for_tests()


def _commit(repo: Path, relative: str, content: str) -> None:
    target = repo / relative
    target.write_text(content, encoding="utf-8")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", f"touch {relative}")


def _callback(world: _World):
    """The repair-complete callback, as the auto-loop builds it."""
    return vl._make_repair_on_complete(
        world.plan_id, world.project_dir,
        round_token="verification_loop-PREV",
    )


def _decisions(plan_id: str) -> List[Dict[str, Any]]:
    """The HITL questions asked for this plan."""
    from hitl.store import HitlStore

    store = HitlStore(server._state_db_path())
    try:
        return [
            {
                "decision_id": d.decision_id,
                "question": d.question,
                "options": list(d.options or ()),
                "status": str(getattr(d, "status", "")),
            }
            for d in store.list_by_plan(plan_id)
        ]
    finally:
        store.close()


# ---------------------------------------------------------------------------
# 1. 毫无交集 → 不验证，回到修复生成
# ---------------------------------------------------------------------------


def test_a_repair_that_misses_the_failing_point_does_not_verify(
    world: _World,
) -> None:
    """The batch touched something else → the verification round is skipped.

    Those points were not touched, so re-running them buys nothing: the
    round would produce the very same failures.
    """
    _commit(world.project_dir, OUTSIDE, "other = 2\n")

    _callback(world)(0)

    assert world.dispatched == [], (
        "a verification round was dispatched although the repair touched "
        "nothing the failing point is responsible for"
    )
    assert world.cycles, (
        "the loop must go back to the repair generation — that is the "
        "existing entry, not a new one"
    )
    assert world.executor_dispatches, (
        "the regenerated repair tasks must reach the executor"
    )
    assert not [
        t for t in world.terminals
        if t.get("stop_reason") == vl.REPAIR_MISSES_FAILED_VPS_STOP_REASON
    ], (
        "the first miss must not stop the chain — the loop goes back to "
        "repair generation"
    )


def test_a_repair_that_misses_the_failing_point_is_alerted(
    world: _World,
) -> None:
    """The miss must be **visible** — a log line and a round event."""
    _commit(world.project_dir, OUTSIDE, "other = 3\n")

    _callback(world)(0)

    events = [
        entry
        for logger in world.loggers
        for entry in logger.entries
    ]
    assert any(
        entry[0] == vl.EVENT_REPAIR_MISSES_FAILED_VPS for entry in events
    ), (
        "the miss must land in the plan's event log; the events were "
        f"{events!r}"
    )
    assert any(
        "VP-001" in (entry[2] or {}).get("failed_vp_ids", [])
        for entry in events
    ), (
        "the alert must name the failing point it missed: "
        f"{events!r}"
    )


def test_the_miss_counter_survives_the_round(world: _World) -> None:
    """The count is read back from the state — it is not an in-memory thing.

    The callback runs on a background thread and the chain can be resumed
    after a restart, so a counter that only lives in memory would read zero
    again and the second miss would never be seen.
    """
    _commit(world.project_dir, OUTSIDE, "other = 4\n")

    _callback(world)(0)

    assert vl._repair_no_intersection_count(world.plan_id) == 1, (
        "the counter did not land — the second miss would never be seen"
    )


def test_a_miss_is_seen_after_the_report_was_snapshotted(world: _World) -> None:
    """The failures may have moved into ``rounds[-1].results``.

    A round's start snapshots the previous round's results into
    ``rounds[N-1].results`` and empties the top-level
    ``verification_results``.  The failures did not go anywhere — they
    moved.  A reader that only looks at the top level sees **no failing
    point** and therefore answers "this batch did not miss anything" —
    which is the opposite of the truth, and it is exactly what happened to
    the report reader on 2026-09-12.

    The check must read the failures the way the repair path reads them:
    top level **and** the last round snapshot.
    """
    _snapshot_the_report(world.plan_dir)
    _commit(world.project_dir, OUTSIDE, "other = 9\n")

    _callback(world)(0)

    assert world.dispatched == [], (
        "the failing point lives in the round snapshot — the batch missed it "
        "and the verification round must not start"
    )
    assert world.cycles, (
        "the loop must go back to the repair generation"
    )


# ---------------------------------------------------------------------------
# 2. 连续第二次 → 问人
# ---------------------------------------------------------------------------


def test_a_second_miss_in_a_row_asks_a_human(world: _World) -> None:
    """Two batches in a row that both missed → a person decides."""
    _commit(world.project_dir, OUTSIDE, "other = 5\n")
    _callback(world)(0)

    _commit(world.project_dir, OUTSIDE, "other = 6\n")
    _callback(world)(0)

    questions = _decisions(world.plan_id)
    assert questions, (
        "the second miss must ask a human — nobody answered the question "
        "the loop would otherwise keep asking"
    )
    assert "VP-001" in questions[0]["question"], (
        "the question must name the failing point: "
        f"{questions[0]['question']!r}"
    )
    assert vl.REPAIR_MISSES_FAILED_VPS_DEFAULT_OPTION in (
        questions[0]["options"]
    )
    assert world.dispatched == [], (
        "no verification round must be dispatched once the loop has asked"
    )
    assert [
        t for t in world.terminals
        if t.get("stop_reason") == vl.REPAIR_MISSES_FAILED_VPS_STOP_REASON
    ], (
        "the chain must stop with the reason that says why; the terminals "
        f"were {world.terminals!r}"
    )


def test_a_second_miss_does_not_regenerate_another_repair(world: _World) -> None:
    """After the question is asked, the loop stops — it does not keep going."""
    _commit(world.project_dir, OUTSIDE, "other = 7\n")
    _callback(world)(0)
    cycles_after_first = len(world.cycles)

    _commit(world.project_dir, OUTSIDE, "other = 8\n")
    _callback(world)(0)

    assert len(world.cycles) == cycles_after_first, (
        "the loop regenerated repair tasks again after it had asked a human"
    )


def test_going_back_to_repair_generation_does_not_count_a_second_round(
    world: _World,
) -> None:
    """The same-failure counter must not move — no new round happened.

    The counter answers "how many rounds in a row did this failure
    repeat".  Re-judging the **same** report is not a new round — the
    round that produced those failures happened once.  Letting the
    re-judgement bump the counter would make the chain stop one round
    earlier than the truth says, on a round that never ran.
    """
    _commit(world.project_dir, OUTSIDE, "other = 11\n")

    _callback(world)(0)

    assert world.orchestrators, "the loop must have built an orchestrator"
    orch = world.orchestrators[-1]
    assert orch._same_failure_counts["VP-001|broken"] == 1, (
        "the same-failure counter moved although no round ran: "
        f"{orch._same_failure_counts!r}"
    )
    assert orch.saved_payloads, (
        "the restored counters must be written back — the next round reads "
        "them from the tracking file, not from memory"
    )
    assert orch.saved_payloads[-1]["same_failure_counts"] == {
        "VP-001|broken": 1,
    }, (
        "the tracking file must carry the restored counter: "
        f"{orch.saved_payloads[-1]!r}"
    )


# ---------------------------------------------------------------------------
# 3. 有交集 → 正常走验证轮（负控）
# ---------------------------------------------------------------------------


def test_a_repair_that_hits_the_failing_point_verifies_normally(
    world: _World,
) -> None:
    """The batch touched the point's own file → the round must run.

    This is the negative control: the judgement must not stop a repair that
    did land on the right code.
    """
    _commit(world.project_dir, TARGET, "target = 2\n")

    _callback(world)(0)

    assert world.dispatched, (
        "the repair hit the failing point's own file — the verification "
        "round must run"
    )
    assert not _decisions(world.plan_id), (
        "nothing is wrong here — nobody should be asked"
    )
    assert vl._repair_no_intersection_count(world.plan_id) == 0, (
        "the counter must be cleared once the repair lands"
    )


def test_an_unanswerable_change_set_verifies_normally(world: _World) -> None:
    """No scope record → the change set cannot be computed → verify.

    "Cannot tell" is not "nothing changed": the safe side is to verify.
    """
    _commit(world.project_dir, TARGET, "target = 3\n")
    # Wipe the scope record: the baseline HEAD is unknown now.
    (world.plan_dir / "verification_round_scope.json").unlink(missing_ok=True)

    _callback(world)(0)

    assert world.dispatched, (
        "an unreadable change set must not stop the round — the safe side "
        "is to verify"
    )
    assert not _decisions(world.plan_id)
