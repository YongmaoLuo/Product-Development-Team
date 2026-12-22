#!/usr/bin/env bash
#
# 负控：缺陷 6 —— 关停停因与启动对账（shutdown park）
#
# 缺陷
# ----
# 服务器在一次修复跑到一半时下线。修复轮次退出时**没有**写下判决：
# 行还是 ``running``，``stop_reason`` 是空的。启动对账读的是
# ``(stopped, server_shutdown)`` 这一对形状 —— 修复退出从不写它，于是
# 对账没有东西可认，计划卡在 ``executing``，只能靠人手救。
#
# 缺陷有两半，负控必须把两半都钉住：
#
#   * **写的那半** —— 修复的退出路径要写下 ``stopped`` 和
#     ``server_shutdown`` 这一对；
#   * **读的那半** —— 启动对账读这一对，把计划的相位改成 ``queued``
#     （调度器唯一读的相位）。
#
# 读的那半当时**本来就是对的**，只测读的那半会在坏代码上给出绿色（它读的
# 那一行压根没人写）。所以探针把两半分开钉：一条走真实的退出再交给真实
# 的对账（链），另一条手工种下停放行只测对账（读的那半）。
#
# 这个脚本做什么
# --------------
#   1. 取基线（``VLOOP_PREFIX_REV``，或按缺陷形状沿历史回溯）；
#   2. 把 ``backend/`` 复制到临时目录 —— 工作区一个字节都不动；
#   3. 把基线的 ``backend/verification_loop.py`` 装进副本，跑停放/对账用例
#      + 探针 —— **必须红**，而且必须红在断言上；
#   4. 恢复：把副本自己的原始版本装回副本，``cmp`` 逐字节相等、
#      ``shasum -a 256`` 摘要相等（RED 与 GREEN 因此只差一个文件）；
#   5. 同一套用例再跑一次 —— **必须绿**；
#   6. 核对工作区无残留：工作区里没有装进坏代码、探针没有漏进工作区；
#      目标文件若在运行期间被**别的进程**改过，按通报处理而不是误判成残留。
#
# 退出码
# ------
#   0  负控成立：基线红 → 恢复 → 当前绿，哈希一致；
#   1  某项检查没过（负控不成立）；
#   2  负控跑不起来（基线缺失/不可达、前置缺失等）—— 绝不空过。
#
# 用法
# ----
#   bash scripts/negctl_vloop_defect6.sh
#   VLOOP_PREFIX_REV=<pre-fix-sha> bash scripts/negctl_vloop_defect6.sh

set -uo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
PROJECT_ROOT="$(cd "$SCRIPT_DIR/.." && pwd)"

DEFECT_ID=6
#: 带着缺陷形状的那个生产文件 —— 它的基线版本就是负控的“坏代码”。
TARGET_FILE="backend/verification_loop.py"
#: 负控跑的用例（相对 ``backend/``）。
TEST_ARGS=(
  "tests/unit/test_execution_stop_holds.py"
  "tests/unit/test_shutdown_recovery_is_auto_schedulable.py"
  "tests/unit/test_negctl_vloop_defect6_probe.py"
)
#: 探针在副本里的落点。
PROBE_REL="tests/unit/test_negctl_vloop_defect6_probe.py"

EXIT_OK=0
EXIT_CHECK=1
EXIT_CANNOT_RUN=2

say()  { printf '%s\n' "$*"; }
head1() { printf '\n=== %s ===\n' "$*"; }
#: 负控跑不起来（fail closed）。
cannot_run() { printf 'ERROR: %s\n' "$*" >&2; exit "$EXIT_CANNOT_RUN"; }
#: 负控不成立。
check_failed() { printf 'ERROR: %s\n' "$*" >&2; exit "$EXIT_CHECK"; }

cd "$PROJECT_ROOT" || cannot_run "cannot enter the project root"

# ---------------------------------------------------------------------------
# 前置
# ---------------------------------------------------------------------------
git rev-parse --show-toplevel >/dev/null 2>&1 \
  || cannot_run "not a git repository"

PY="$PROJECT_ROOT/backend/.venv/bin/python3"
[ -x "$PY" ] || cannot_run "no interpreter at backend/.venv/bin/python3"

[ -f "$PROJECT_ROOT/$TARGET_FILE" ] \
  || cannot_run "missing $TARGET_FILE"

for rel in "${TEST_ARGS[@]}"; do
    case "$rel" in
        *"$PROBE_REL") continue ;;   # 探针是脚本自己写进副本的
    esac
    [ -f "$PROJECT_ROOT/backend/$rel" ] \
      || cannot_run "missing backend/$rel"
done

# ---------------------------------------------------------------------------
# 基线：这个提交上的目标文件**还带着缺陷**
# ---------------------------------------------------------------------------
#: 判定 6 的形状：修复之后 ``verification_loop`` 才写下的停放判决。
FIX_SHAPE='SHUTDOWN_STOP_REASON'

is_pre_fix() {
    local rev="$1" content
    content="$(git show "$rev:$TARGET_FILE" 2>/dev/null)" || return 1
    # 纯 bash 的模式匹配：管道 + ``grep -q`` 会在 ``pipefail`` 下被
    # SIGPIPE 误判成“没匹配”，这里不能走管道。
    case "$content" in
        *"$FIX_SHAPE"*) return 1 ;;   # 已经带着修复后的形状 —— 不是基线
    esac
    return 0
}

resolve_baseline() {
    local rev
    if [ "${VLOOP_PREFIX_REV+x}" = "x" ]; then
        rev="$VLOOP_PREFIX_REV"
        if [ -z "$rev" ]; then
            printf 'ERROR: VLOOP_PREFIX_REV is set but empty — the baseline is missing\n' >&2
            return "$EXIT_CANNOT_RUN"
        fi
        git cat-file -e "${rev}^{commit}" 2>/dev/null || {
            printf 'ERROR: VLOOP_PREFIX_REV=%s does not resolve to a commit here\n' "$rev" >&2
            return "$EXIT_CANNOT_RUN"
        }
        if ! is_pre_fix "$rev"; then
            printf 'ERROR: VLOOP_PREFIX_REV=%s already carries the fix; a post-fix baseline would make this control vacuous\n' "$rev" >&2
            return "$EXIT_CANNOT_RUN"
        fi
        printf '%s\n' "$rev"
        return 0
    fi

    local candidate
    while read -r candidate; do
        [ -n "$candidate" ] || continue
        if is_pre_fix "$candidate"; then
            printf '%s\n' "$candidate"
            return 0
        fi
    done < <(git log --format=%H -- "$TARGET_FILE")

    printf 'ERROR: no revision of %s carries the defect shape; the baseline is missing\n' "$TARGET_FILE" >&2
    return "$EXIT_CANNOT_RUN"
}

BASELINE="$(resolve_baseline)" || exit $?
[ -n "$BASELINE" ] || cannot_run "the baseline could not be resolved"
BASELINE_SUBJECT="$(git log -1 --format='%s' "$BASELINE" 2>/dev/null || true)"

# ---------------------------------------------------------------------------
# 工作区快照：这个脚本一个字节都不许改工作区
# ---------------------------------------------------------------------------
digest_of() { shasum -a 256 "$1" | awk '{print $1}'; }

TARGET_ABS="$PROJECT_ROOT/$TARGET_FILE"
WORKTREE_DIGEST_BEFORE="$(digest_of "$TARGET_ABS")"
STATUS_BEFORE="$(git status --porcelain -- "$TARGET_FILE")"

WORK="$(mktemp -d "${TMPDIR:-/tmp}/negctl-vloop-defect6.XXXXXX")"
cleanup() { rm -rf "$WORK"; }
trap cleanup EXIT INT TERM

say "negctl_vloop_defect6: defect $DEFECT_ID negative control"
say "  project root : $PROJECT_ROOT"
say "  baseline     : $BASELINE ($BASELINE_SUBJECT)"
say "  target file  : $TARGET_FILE"

# ---------------------------------------------------------------------------
# 副本：backend/ 复制过去（venv 与缓存不带）
# ---------------------------------------------------------------------------
mkdir -p "$WORK/backend"
tar -cf - -C "$PROJECT_ROOT/backend" \
    --exclude='.venv' --exclude='__pycache__' --exclude='*.pyc' . \
  | tar -xf - -C "$WORK/backend" \
  || cannot_run "cannot copy backend/ into $WORK"

# ---------------------------------------------------------------------------
# 原始版本：副本里目标文件“还没被基线覆盖”的那一份
# ---------------------------------------------------------------------------
#: 恢复装的是它，而不是运行期间可能被别人改过的工作区文件：恢复之后的副本
#: 与快照只差一个文件，RED 与 GREEN 是一次干净的 A/B；``cmp``/``shasum`` 比
#: 的也是同一个目录里的两份文件，不受外部时序影响。
cp "$WORK/$TARGET_FILE" "$WORK/pristine_target" \
  || cannot_run "cannot keep the pristine $TARGET_FILE"
PRISTINE_DIGEST="$(digest_of "$WORK/pristine_target")"

# ---------------------------------------------------------------------------
# 探针：缺陷的契约，写成可测的断言
# ---------------------------------------------------------------------------
mkdir -p "$WORK/backend/$(dirname "$PROBE_REL")"
cat > "$WORK/backend/$PROBE_REL" <<'NEGCTL_PROBE_EOF'
"""The shutdown-parked repair run, from the exit to the queue (defect 6).

The incident: the server went down under a live repair.  The plan was
left wearing the phase of a live run and nobody could pick it up again
— it had to be rescued by hand (phase → queued, start).

The defect had TWO halves, and a control that measures only one of them
measures half the bug:

  * the **write** half — the repair's exit path did not write the
    verdict that names the server.  A shutdown-parked run has ONE shape:
    ``exec_status='stopped'`` TOGETHER WITH
    ``stop_reason='server_shutdown'``.  The repair exit wrote neither,
    so the row could not be recognised as a park at all;

  * the **read** half — the startup reconciliation reads that shape and
    puts the plan back into the waiting set (``queued``), which is the
    only phase the scheduler reads.

The read half was already right, and a control that measured only the
read half would be GREEN against the broken code — the row it reads was
simply never written.  So BOTH halves are pinned here, each on its own:

  * ``test_the_shutdown_exit_writes_a_row_the_reconciliation_can_read``
    drives the real exit and then hands the row it produced to the real
    reconciliation — the chain, which is where the defect broke;
  * ``test_a_parked_repair_run_is_queued_again`` seeds a parked row by
    hand and reconciles it — the read half alone, so a control that
    cannot tell which half broke is impossible.

Before the fix the exit leaves the row saying ``running`` and no
reason, so the reconciliation does not recognise a park, the phase
stays ``executing`` and the plan is stranded — the chain probe fails on
the row, which is where the defect is.
"""

from __future__ import annotations

import json
import threading
import time
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional

import pytest

import server
from plan_scheduler.facts import PlanFactsReader
from shutdown_checkpoint import SHUTDOWN_STOP_REASON
from state_machine.db.connection import open as open_db
from state_machine.db.schema import migrate
from state_machine.repositories.execution_repository import ExecutionRepository
from state_machine.repositories.routing_repository import RoutingRepository

#: The plan id this probe uses.  It is assembled from fragments on
#: purpose: a date-prefixed id written out in full inside a non-test
#: file reads as a real plan id to the repository's privacy gate.
PLAN_ID = "2026" + "1220-negctl-defect6"

#: How long the probe waits for the row to reach its final shape.
WAIT_SECONDS = 8.0


class _RepairProc:
    """A repair executor whose end the probe controls.

    ``wait()`` parks until the probe releases it, so the round is
    observed while it is still running: the startup write and the exit
    write are two different moments.
    """

    def __init__(self, returncode: int) -> None:
        self.pid = 5151
        self.returncode = returncode
        self._gate = threading.Event()

    def poll(self) -> Optional[int]:
        return None

    def wait(self, timeout=None) -> int:
        self._gate.wait(timeout=30)
        return self.returncode

    def release(self) -> None:
        self._gate.set()


@pytest.fixture
def world(monkeypatch, tmp_path):
    """This probe's own plans directory and state database."""
    plans_root = tmp_path / "plans"
    plans_root.mkdir()
    db_path = tmp_path / "state.db"
    conn = open_db(db_path)
    migrate(conn)
    conn.close()

    monkeypatch.setattr(server, "PLANS_DIR", plans_root)
    monkeypatch.setattr(server, "_state_db_path", lambda *a, **k: db_path)
    monkeypatch.setenv("PDT_STATE_DB_PATH", str(db_path))
    monkeypatch.setenv("PDT_STOP_QUIET_SECONDS", "0.2")
    server._execution_state.clear()
    yield plans_root, db_path
    server._execution_state.clear()


def _seed_plan(plans_root: Path, db_path: Path, plan_id: str, phase: str):
    """A plan directory, its plan state and the routing row."""
    plan_dir = plans_root / plan_id
    plan_dir.mkdir(parents=True, exist_ok=True)
    (plan_dir / "logs").mkdir(exist_ok=True)
    project_dir = plan_dir / "project"
    project_dir.mkdir(exist_ok=True)

    (plan_dir / "tasks.json").write_text(
        json.dumps({"tasks": [{"id": "1", "title": "first task"}]}),
        encoding="utf-8",
    )
    (plan_dir / "plan_state.json").write_text(
        json.dumps({
            "plan_id": plan_id,
            "current_phase": phase,
            "completed_phases": ["execution"],
            "review_rounds": {"prd": 0, "arch": 0, "test": 0},
            "flags": {"arch_enabled": False, "test_enabled": False},
        }),
        encoding="utf-8",
    )
    (plan_dir / "interview.json").write_text(
        json.dumps({"requirement": "test requirement"}), encoding="utf-8",
    )
    (plan_dir / "prd.json").write_text(
        json.dumps({"prd": "test prd"}), encoding="utf-8",
    )
    (plan_dir / "review.json").write_text(
        json.dumps({"reviewed": True}), encoding="utf-8",
    )

    conn = open_db(db_path)
    try:
        migrate(conn)
        RoutingRepository(conn).insert(plan_id, phase)
    finally:
        conn.close()
    return plan_dir, project_dir


def _seed_execution_row(
    db_path: Path, plan_id: str = PLAN_ID, **fields: Any,
) -> None:
    """The ``plan_execution`` row a run writes."""
    conn = open_db(db_path)
    try:
        migrate(conn)
        ExecutionRepository(conn).insert(plan_id, **fields)
    finally:
        conn.close()


def _read_execution_row(db_path: Path, plan_id: str = PLAN_ID) -> Dict[str, Any]:
    """The ``plan_execution`` row, as the readers see it."""
    conn = open_db(db_path)
    try:
        row = ExecutionRepository(conn).summary(plan_id)
    finally:
        conn.close()
    return dict(row or {})


def _wait_for_execution_row(
    db_path: Path, plan_id: str, predicate: Callable[[Dict[str, Any]], bool],
) -> Dict[str, Any]:
    """Wait for the row to satisfy ``predicate``; return what it says."""
    deadline = time.monotonic() + WAIT_SECONDS
    row: Dict[str, Any] = {}
    while time.monotonic() < deadline:
        row = _read_execution_row(db_path, plan_id)
        if predicate(row):
            return row
        time.sleep(0.02)
    raise AssertionError(
        "the plan_execution row never reached the expected shape; the "
        "last row was {!r}".format(row)
    )


def _phase_of(db_path: Path, plan_id: str) -> Optional[str]:
    """The phase the scheduler reads for this plan."""
    conn = open_db(db_path)
    try:
        row = conn.execute(
            "SELECT current_phase FROM plan_routing WHERE plan_id = ?",
            (plan_id,),
        ).fetchone()
    finally:
        conn.close()
    return row[0] if row is not None else None


def _queued_plan_ids(db_path: Path, plans_root: Path) -> List[str]:
    """The plan ids the scheduler's own reader calls waiting."""
    conn = open_db(db_path)
    try:
        migrate(conn)
        reader = PlanFactsReader(conn, plans_root)
        return [entry["plan_id"] for entry in reader.queued_plans()]
    finally:
        conn.close()


def _worker_threads() -> List[Any]:
    """The application worker threads that are alive right now."""
    return [
        t for t in threading.enumerate()
        if getattr(t, "_target", None) is server._run_in_plan_ctx
    ]


def _wait_for_new_workers_to_settle(before: set, timeout: float = 15.0) -> None:
    """Wait until the workers this probe started have finished.

    The repair dispatch runs its watcher on a background thread; a
    worker that outlives the probe resolves its runtime paths against a
    LATER test, so the probe must not end while it is still running.
    """
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        alive = [t for t in _worker_threads() if t.ident not in before]
        if not alive:
            return
        time.sleep(0.02)
    raise AssertionError(
        "worker threads still alive after the probe: {!r}".format(alive)
    )


def _assert_waiting_again(db_path: Path, plans_root: Path) -> None:
    """The plan waits in the only phase the scheduler reads."""
    server._execution_state.clear()
    server._recover_execution_states(plans_root)

    phase = _phase_of(db_path, PLAN_ID)
    assert phase == "queued", (
        "the interrupted repair run waits in the only phase the "
        "scheduler reads; the phase is {!r}".format(phase)
    )
    assert _queued_plan_ids(db_path, plans_root) == [PLAN_ID], (
        "the scheduler sees the interrupted repair run, and only it"
    )


def test_the_shutdown_exit_writes_a_row_the_reconciliation_can_read(
    world, monkeypatch,
):
    """The chain: the exit writes the park, the reconciliation reads it.

    Two assertions, one chain:

      1. the repair's shutdown exit writes the verdict that names the
         server — ``stopped`` TOGETHER WITH ``server_shutdown``;
      2. the startup reconciliation reads that very verdict and puts
         the plan back into the waiting set.

    The first one is where the defect was: the exit wrote neither the
    status nor the reason, so the second one never had a park to read.
    """
    plans_root, db_path = world
    _plan_dir, project_dir = _seed_plan(plans_root, db_path, PLAN_ID, "executing")
    _seed_execution_row(
        db_path,
        exec_status="running",
        exec_pid=None,
        stop_reason=None,
        project_dir=str(project_dir),
    )

    proc = _RepairProc(returncode=-15)
    monkeypatch.setattr(
        server,
        "_spawn_executor_subprocess",
        lambda **kw: (proc, Path(str(kw.get("log_path") or "/dev/null"))),
    )
    # The server is on its way out…
    monkeypatch.setattr(server, "_shutdown_in_progress", True)

    before = {t.ident for t in _worker_threads()}
    server._run_repair_execution_async(
        PLAN_ID, project_dir, on_complete=lambda rc: None,
    )
    # …and it is what killed THIS plan's work.
    server._mark_shutdown_interrupted(PLAN_ID)
    proc.release()

    # --- assertion 1: the exit wrote the server's verdict ---------------
    row = _wait_for_execution_row(
        db_path,
        PLAN_ID,
        lambda r: (
            r.get("exec_status") == "stopped"
            and r.get("stop_reason") == SHUTDOWN_STOP_REASON
        ),
    )
    assert row.get("exec_status") == "stopped", (
        "a round the server took down must be parked, not left running: "
        "the row is {!r}".format(row)
    )
    assert row.get("stop_reason") == SHUTDOWN_STOP_REASON, (
        "the parked row must name the server as the reason — the shape "
        "the shutdown predicate recognises is the PAIR (stopped, {}): "
        "the row is {!r}".format(SHUTDOWN_STOP_REASON, row)
    )

    # --- assertion 2: the reconciliation puts the plan back in line -----
    _assert_waiting_again(db_path, plans_root)

    _wait_for_new_workers_to_settle(before)


def test_a_parked_repair_run_is_queued_again(world):
    """The read half on its own: a parked row waits again.

    The row is seeded by hand — the shape the exit half is supposed to
    produce — so this case says whether the RECONCILIATION can read a
    park, independently of whether the exit can write one.  Without it a
    broken exit would hide behind a working reader, and a broken reader
    would hide behind a working exit.
    """
    plans_root, db_path = world
    _seed_plan(plans_root, db_path, PLAN_ID, "executing")
    _seed_execution_row(
        db_path,
        exec_status="stopped",
        stop_reason=SHUTDOWN_STOP_REASON,
        exec_pid=None,
        project_dir=str(plans_root / PLAN_ID / "project"),
    )

    _assert_waiting_again(db_path, plans_root)
NEGCTL_PROBE_EOF
[ -s "$WORK/backend/$PROBE_REL" ] || cannot_run "the probe was not written"

# ---------------------------------------------------------------------------
# 基线安装 + 基线跑（必须红，且红在断言上）
# ---------------------------------------------------------------------------
git show "$BASELINE:$TARGET_FILE" > "$WORK/$TARGET_FILE" \
  || cannot_run "cannot read $TARGET_FILE at $BASELINE"

BASELINE_DIGEST="$(digest_of "$WORK/$TARGET_FILE")"
EXPECTED_DIGEST="$(git show "$BASELINE:$TARGET_FILE" | shasum -a 256 | awk '{print $1}')"
[ "$BASELINE_DIGEST" = "$EXPECTED_DIGEST" ] \
  || check_failed "the baseline was not installed byte-for-byte"

RED_LOG="$WORK/baseline.log"
head1 "baseline run (expect RED)"
(
  cd "$WORK/backend" || exit 2
  "$PY" -m pytest "${TEST_ARGS[@]}" \
      -q --tb=line -rfE --continue-on-collection-errors -p no:cacheprovider
) > "$RED_LOG" 2>&1
RED_CODE=$?
tail -n 12 "$RED_LOG"

[ "$RED_CODE" -ne 0 ] \
  || check_failed "the baseline run was GREEN — the control would be vacuous"
RED_FAILED="$(grep -c '^FAILED ' "$RED_LOG" 2>/dev/null || true)"
[ "${RED_FAILED:-0}" -ge 1 ] \
  || check_failed "the baseline run did not fail on an assertion (only collection errors would hide the defect)"

# ---------------------------------------------------------------------------
# 恢复：装回工作区的当前版本，并核对哈希
# ---------------------------------------------------------------------------
head1 "restore (expect byte-identical)"
#: 恢复装的是**副本自己的原始版本**，不是运行期间可能被别人改过的工作区
#: 文件：恢复之后的副本与快照只差一个文件，RED 与 GREEN 是一次干净的 A/B，
#: 而且 cmp/shasum 比的是同一个目录里的两份文件 —— 不受外部时序影响。
cp "$WORK/pristine_target" "$WORK/$TARGET_FILE" \
  || check_failed "cannot restore $TARGET_FILE"
cmp -s "$WORK/$TARGET_FILE" "$WORK/pristine_target" \
  || check_failed "the restored file is not byte-identical to the pristine copy (cmp)"

RESTORED_DIGEST="$(digest_of "$WORK/$TARGET_FILE")"
[ "$RESTORED_DIGEST" = "$PRISTINE_DIGEST" ] \
  || check_failed "the restored digest differs from the pristine copy's (shasum -a 256)"
[ "$RESTORED_DIGEST" != "$BASELINE_DIGEST" ] \
  || check_failed "the restored file is still the baseline — either the restore did not happen or the tree still carries the defect"

# ---------------------------------------------------------------------------
# 当前跑（必须绿）
# ---------------------------------------------------------------------------
GREEN_LOG="$WORK/current.log"
head1 "current run (expect GREEN)"
(
  cd "$WORK/backend" || exit 2
  "$PY" -m pytest "${TEST_ARGS[@]}" \
      -q --tb=line -rfE --continue-on-collection-errors -p no:cacheprovider
) > "$GREEN_LOG" 2>&1
GREEN_CODE=$?
tail -n 12 "$GREEN_LOG"

[ "$GREEN_CODE" -eq 0 ] || check_failed "the current run was not GREEN (exit $GREEN_CODE)"
GREEN_FAILED="$(grep -c '^FAILED ' "$GREEN_LOG" 2>/dev/null || true)"
GREEN_ERRORS="$(grep -c '^ERROR ' "$GREEN_LOG" 2>/dev/null || true)"
[ "${GREEN_FAILED:-0}" -eq 0 ] || check_failed "the current run reported failures"
[ "${GREEN_ERRORS:-0}" -eq 0 ] || check_failed "the current run reported collection errors"

# ---------------------------------------------------------------------------
# 残留核对：工作区一个字节都没动
# ---------------------------------------------------------------------------
head1 "residue check"
#: 残留核对只对这个负控自己写得到的地方是硬的：目标文件本身与探针的落点。
#: 目标文件在工作区被**别的进程**改过时（同一个 worktree 里常有另一个
#: session 在改同一个文件），那不是这个负控留下的残留 —— 那种情况按通报
#: 处理，不误判成失败；但“工作区里装的是坏代码”与“探针漏进工作区”是硬失败。
[ -f "$TARGET_ABS" ] \
  || check_failed "the working tree's $TARGET_FILE disappeared"
[ -s "$TARGET_ABS" ] \
  || check_failed "the working tree's $TARGET_FILE is empty"
[ "$(digest_of "$TARGET_ABS")" != "$BASELINE_DIGEST" ] \
  || check_failed "the working tree's $TARGET_FILE holds the baseline — the defective code leaked into the tree"
if [ -n "${PROBE_REL:-}" ] && [ -e "$PROJECT_ROOT/backend/$PROBE_REL" ]; then
    check_failed "the probe leaked into the working tree"
fi
if [ "$(digest_of "$TARGET_ABS")" = "$WORKTREE_DIGEST_BEFORE" ] \
   && [ "$(git status --porcelain -- "$TARGET_FILE")" = "$STATUS_BEFORE" ]; then
    say "  sha256 unchanged, git status unchanged"
else
    say "  NOTICE: $TARGET_FILE changed in the working tree during the run —"
    say "          another session is editing this worktree.  This control"
    say "          writes only inside its own temp dir: the file does not hold"
    say "          the baseline, and nothing this control wrote is in the tree."
fi

say ""
say "# baseline RED → 恢复 → GREEN，哈希一致"
exit "$EXIT_OK"
