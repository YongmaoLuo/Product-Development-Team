#!/usr/bin/env bash
#
# 负控：缺陷 4 —— 配额恢复把「读不到计量」当成「有空」，且不尊重 wait_sec
#
# 缺陷
# ----
# ``quota_recovered``（``backend/quota_resume.py``）只问 ``exhausted`` 标志。
# 而 CC Switch 对**读不到计量**的 provider 上报的正是 ``exhausted=False``：
# 预算没有被*证明*用尽 ≠ 预算没用尽。于是这条读数被当成「有空」，停放的计划
# 立刻复活、下一 tick 再次撞回配额墙。
#
# 现场：``wait_sec=49530`` 的计划 32 秒后就被 resume，06:00–10:00 空转 8 次。
# 根因有两半：
#
#   * **不可读 ≠ 可用**：读数不可读的 provider 不得被用来判定恢复；
#   * **等待窗口是硬性最早时间**：``parked_at + wait_sec`` 之前，即使别的探测
#     显示 ``exhausted=False`` 也不 resume。
#
# 修复之后（缺陷 4）：不可读一律按不可用（``unreadable`` 标志与
# ``unreadable`` 形状各自独立判定），``ParkedPlan`` 带上 ``wait_sec`` /
# ``parked_at``，持续不可读时无限等待并把原因标成 ``quota_unreadable``。
#
# 这个脚本做什么
# --------------
# 它是**负控**：证明回归用例真的能抓住这个缺陷，而不是在坏代码上也给绿。
#
#   1. 取基线（``VLOOP_PREFIX_REV``，或按缺陷形状沿历史回溯）；
#   2. 把 ``backend/`` 复制到临时目录 —— 工作区一个字节都不动；
#   3. 把基线的 ``backend/quota_resume.py`` 装进副本，跑回归用例 + 探针 ——
#      **必须红**；
#   4. 恢复：把副本自己的原始版本装回副本，``cmp`` 逐字节相等、
#      ``shasum -a 256`` 摘要相等（RED 与 GREEN 因此只差这一个文件）；
#   5. 同一套用例再跑一次 —— **必须绿**；
#   6. 核对工作区无残留：工作区里没有装进坏代码、探针没有漏进工作区。
#
# 关于基线上的「红」
# ----------------
# 基线上的 ``quota_resume`` 模块还没有「停放原因账本」（``_LAST_PARK_REASON``），
# 而 ``test_quota_resume_sweep.py`` 的每一条用例都先清这本账 —— 所以那些用例
# 在基线上是**夹具报错**（连跑都跑不起来），那是缺陷更重的一种表现。断言级的
# 红由脚本自己写进副本的探针给出：探针只用**修复前后都存在**的 API，因此在
# 基线上真的红在断言上，在当前树上真的绿。
#
# 退出码
# ------
#   0  负控成立：基线红 → 恢复 → 当前绿，哈希一致；
#   1  某项检查没过（负控不成立）；
#   2  负控跑不起来（基线缺失/不可达、前置缺失等）—— 绝不空过。
#
# 用法
# ----
#   bash scripts/negctl_vloop_defect4.sh
#   VLOOP_PREFIX_REV=<pre-fix-sha> bash scripts/negctl_vloop_defect4.sh
#
# ``VLOOP_PREFIX_REV`` 显式给了就必须是**修复前**的提交：脚本会检查它确实
# 带着缺陷的形状，给了一个修复后的提交会直接退出 2（否则这个负控就是在
# 坏代码上假绿）。不给就沿历史回溯，找最近一个还带着缺陷形状的提交。
# 变量被设成空串同样算「基线缺失」，退出 2。

set -uo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
PROJECT_ROOT="$(cd "$SCRIPT_DIR/.." && pwd)"

DEFECT_ID=4
#: 带着缺陷形状的那个生产文件 —— 它的基线版本就是负控的“坏代码”。
TARGET_FILES=(
  "backend/quota_resume.py"
)
#: 每个目标文件的「修复后形状」标记，与 TARGET_FILES 一一对应：
#: 基线上的那份文件**必须没有**它 —— 有它就说明基线已经修好了，
#: 拿它当基线会让这个负控在坏代码上假绿。
MARKERS=(
  "_entry_unreadable"
)
#: 负控跑的用例（相对 ``backend/``）。
TEST_ARGS=(
  "tests/unit/test_quota_resume_sweep.py"
  "tests/unit/test_quota_resume_select.py"
  "tests/unit/test_quota_resume_read.py"
  "tests/unit/test_negctl_vloop_defect4_probe.py"
)
#: 探针在副本里的落点（脚本自己写进去的）。
PROBE_REL="tests/unit/test_negctl_vloop_defect4_probe.py"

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

for rel in "${TARGET_FILES[@]}"; do
    [ -f "$PROJECT_ROOT/$rel" ] \
      || cannot_run "missing $rel"
done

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
#: 这个提交上的每个目标文件都必须**没有**自己的修复后形状标记。
is_pre_fix() {
    local rev="$1" i content
    for i in "${!TARGET_FILES[@]}"; do
        content="$(git show "$rev:${TARGET_FILES[$i]}" 2>/dev/null)" || return 1
        # 纯 bash 的模式匹配：管道 + ``grep -q`` 会在 ``pipefail`` 下被
        # SIGPIPE 误判成“没匹配”，这里不能走管道。
        case "$content" in
            *"${MARKERS[$i]}"*) return 1 ;;   # 已经带着修复后的形状 —— 不是基线
        esac
    done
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

    # 沿目标文件自己的历史回溯：最新的一版**还带着缺陷**的文件内容就是基线。
    local candidate
    while read -r candidate; do
        [ -n "$candidate" ] || continue
        if is_pre_fix "$candidate"; then
            printf '%s\n' "$candidate"
            return 0
        fi
    done < <(git log --format=%H -- "${TARGET_FILES[@]}")

    printf 'ERROR: no revision of %s carries the defect shape; the baseline is missing\n' "${TARGET_FILES[*]}" >&2
    return "$EXIT_CANNOT_RUN"
}

BASELINE="$(resolve_baseline)" || exit $?
[ -n "$BASELINE" ] || cannot_run "the baseline could not be resolved"
BASELINE_SUBJECT="$(git log -1 --format='%s' "$BASELINE" 2>/dev/null || true)"

# ---------------------------------------------------------------------------
# 工作区快照：这个脚本一个字节都不许改工作区
# ---------------------------------------------------------------------------
digest_of() { shasum -a 256 "$1" | awk '{print $1}'; }

declare -a TARGET_ABS=() WORKTREE_DIGEST_BEFORE=() STATUS_BEFORE=()
for rel in "${TARGET_FILES[@]}"; do
    TARGET_ABS+=("$PROJECT_ROOT/$rel")
    WORKTREE_DIGEST_BEFORE+=("$(digest_of "$PROJECT_ROOT/$rel")")
    STATUS_BEFORE+=("$(git status --porcelain -- "$rel")")
done

WORK="$(mktemp -d "${TMPDIR:-/tmp}/negctl-vloop-defect4.XXXXXX")"
cleanup() { rm -rf "$WORK"; }
trap cleanup EXIT INT TERM

say "negctl_vloop_defect4: defect $DEFECT_ID negative control"
say "  project root : $PROJECT_ROOT"
say "  baseline     : $BASELINE ($BASELINE_SUBJECT)"
say "  target file  : ${TARGET_FILES[*]}"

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
#: 与快照只差这一个文件，RED 与 GREEN 是一次干净的 A/B；``cmp``/``shasum``
#: 比的也是同一个目录里的两份文件，不受外部时序影响。
PRISTINE_DIR="$WORK/pristine"
mkdir -p "$PRISTINE_DIR"
declare -a PRISTINE_DIGEST=()
for i in "${!TARGET_FILES[@]}"; do
    rel="${TARGET_FILES[$i]}"
    mkdir -p "$PRISTINE_DIR/$(dirname "$rel")"
    cp "$WORK/$rel" "$PRISTINE_DIR/$rel" \
      || cannot_run "cannot keep the pristine $rel"
    PRISTINE_DIGEST+=("$(digest_of "$PRISTINE_DIR/$rel")")
done

# ---------------------------------------------------------------------------
# 探针：缺陷的契约，写成可测的断言
# ---------------------------------------------------------------------------
mkdir -p "$WORK/backend/$(dirname "$PROBE_REL")"
cat > "$WORK/backend/$PROBE_REL" <<'NEGCTL_PROBE_EOF'
"""缺陷 4 的契约：读数不可读不算恢复，等待窗口是恢复的硬性最早时间。

背景
----
``quota_recovered``（``backend/quota_resume.py``）只问 ``exhausted`` 标志。而
CC Switch 对「读不到计量」的 provider 上报的正是 ``exhausted=False``（预算没有
被**证明**用尽 ≠ 预算没用尽）。于是不可读的读数被当成「有空」，停放的计划
立刻复活、下一 tick 再次撞墙 —— 现场是 ``wait_sec=49530`` 却在 32 秒后
resume、06:00–10:00 空转 8 次。

修复之后（缺陷 4）：

* 不可读的读数一律不算恢复证据（``unreadable`` 标志与 ``unreadable`` 形状
  各自独立判定）；
* 停放的计划带上自己的等待窗口（``wait_sec`` / ``parked_at``），窗口是恢复的
  **硬性最早时间**，到点才恢复。

这个探针是负控脚本自己写进副本的：它只用**修复前后都存在**的 API，所以它能
在坏代码上真的红（而不是收集不到、什么也测不到）。
"""

from __future__ import annotations

import dataclasses
import sys
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Dict, List

# ``backend/`` 与仓库根都进 sys.path：``import quota_resume`` 需要前者
# （同级模块）。
_BACKEND_DIR = Path(__file__).resolve().parents[2]
_REPO_ROOT = _BACKEND_DIR.parent
for _entry in (_BACKEND_DIR, _REPO_ROOT):
    if str(_entry) not in sys.path:
        sys.path.insert(0, str(_entry))

import quota_resume  # noqa: E402


def _unreadable() -> SimpleNamespace:
    """一个读不到计量的 provider —— 它报的 ``exhausted`` 是 False。"""
    return SimpleNamespace(exhausted=False, unreadable=True, shape="unreadable")


def _open_window() -> SimpleNamespace:
    """一个真的读到了、且预算没花完的 provider。"""
    return SimpleNamespace(exhausted=False)


def _parked_plan(**overrides: Any) -> Any:
    """一个停放的验证轮 —— 字段按当前 ``ParkedPlan`` 的形状裁剪。

    裁剪是有意的：基线上的 ``ParkedPlan`` 还没有等待窗口这两个字段，硬塞会
    变成 TypeError（那是**报错**，不是**红**）。裁掉之后基线上得到的是一个
    「没有窗口」的计划，于是它会被立刻复活 —— 探针的断言正好红在那里。
    """
    fields: Dict[str, Any] = {
        "plan_id": "p1",
        "kind": "verification",
        "round": 1,
        "reason": "waiting_for_quota",
    }
    fields.update(overrides)
    known = {f.name for f in dataclasses.fields(quota_resume.ParkedPlan)}
    return quota_resume.ParkedPlan(
        **{key: value for key, value in fields.items() if key in known}
    )


def test_an_unreadable_reading_is_not_a_recovery():
    """读不到计量的读数不是「有空」—— 它什么也没说。

    修复前：``exhausted=False`` 被读成「还有额度」，停放的计划被立刻复活。
    """
    reading = _unreadable()

    assert quota_resume.quota_recovered({"deepseek": reading}) is False, (
        "不可读的读数被当成了恢复证据 —— 预算没有被证明用尽，不等于预算没用尽"
    )
    assert quota_resume.quota_recovered(
        {"deepseek": reading}, providers=["deepseek"],
    ) is False, (
        "限定 provider 之后，不可读的读数同样不是恢复证据"
    )


def test_a_readable_reading_still_counts_as_a_recovery():
    """守卫：真的读到了、预算没花完 → 仍然是恢复（修复前后都绿）。"""
    reading = _open_window()

    assert quota_resume.quota_recovered(
        {"deepseek": reading}, providers=["deepseek"],
    ) is True


def test_the_parked_plan_can_carry_its_own_wait():
    """停放的计划带得上自己的等待窗口 —— 否则窗口无从算起。"""
    known = {f.name for f in dataclasses.fields(quota_resume.ParkedPlan)}

    assert "wait_sec" in known, (
        "停放的计划带不上「等了多久」—— 等待没有被记下来"
    )
    assert "parked_at" in known, (
        "停放的计划带不上「什么时候停的」—— 窗口无从算起"
    )


def test_a_plan_inside_its_wait_window_stays_parked(monkeypatch):
    """窗口是硬性最早时间：读数说有空，窗口没过也不许复活。

    修复前：``wait_sec=49530`` 的计划 32 秒后就被复活了。
    """
    plan = _parked_plan(wait_sec=60.0, parked_at=1000.0)
    monkeypatch.setattr(
        quota_resume, "read_parked_plans", lambda conn: [plan], raising=False,
    )
    revived: List[str] = []

    def resume_verification_fn(parked: Any) -> bool:
        revived.append(parked.plan_id)
        return True

    resumed = quota_resume.run_resume_sweep(
        conn=None,
        probe=lambda: {"p1": _open_window()},
        now=1059.0,
        resume_verification_fn=resume_verification_fn,
    )

    assert resumed == [], (
        "等待窗口没过，计划却被复活了：{}".format(resumed)
    )
    assert revived == [], (
        "等待窗口没过，复活动作却被尝试了：{}".format(revived)
    )
NEGCTL_PROBE_EOF
[ -s "$WORK/backend/$PROBE_REL" ] || cannot_run "the probe was not written"

# ---------------------------------------------------------------------------
# 基线安装 + 基线跑（必须红，且红在断言上）
# ---------------------------------------------------------------------------
declare -a BASELINE_DIGEST=()
for i in "${!TARGET_FILES[@]}"; do
    rel="${TARGET_FILES[$i]}"
    git show "$BASELINE:$rel" > "$WORK/$rel" \
      || cannot_run "cannot read $rel at $BASELINE"
    BASELINE_DIGEST+=("$(digest_of "$WORK/$rel")")
    EXPECTED_DIGEST="$(git show "$BASELINE:$rel" | shasum -a 256 | awk '{print $1}')"
    [ "${BASELINE_DIGEST[$i]}" = "$EXPECTED_DIGEST" ] \
      || check_failed "the baseline was not installed byte-for-byte ($rel)"
done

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
RED_ERRORS="$(grep -c '^ERROR ' "$RED_LOG" 2>/dev/null || true)"
if [ "${RED_ERRORS:-0}" -ge 1 ]; then
    say "  NOTE: the baseline also produced ${RED_ERRORS} error(s) —"
    say "        the pre-fix module has no park-reason ledger, so the sweep"
    say "        cases cannot even run.  The assertion-level red comes from"
    say "        the probe and from the parked-plan round-trip cases."
fi

# ---------------------------------------------------------------------------
# 恢复：装回副本自己的当前版本，并核对哈希
# ---------------------------------------------------------------------------
head1 "restore (expect byte-identical)"
for i in "${!TARGET_FILES[@]}"; do
    rel="${TARGET_FILES[$i]}"
    cp "$PRISTINE_DIR/$rel" "$WORK/$rel" \
      || check_failed "cannot restore $rel"
    cmp -s "$WORK/$rel" "$PRISTINE_DIR/$rel" \
      || check_failed "the restored file is not byte-identical to the pristine copy (cmp): $rel"

    RESTORED_DIGEST="$(digest_of "$WORK/$rel")"
    [ "$RESTORED_DIGEST" = "${PRISTINE_DIGEST[$i]}" ] \
      || check_failed "the restored digest differs from the pristine copy's (shasum -a 256): $rel"
    [ "$RESTORED_DIGEST" != "${BASELINE_DIGEST[$i]}" ] \
      || check_failed "the restored file is still the baseline — either the restore did not happen or the tree still carries the defect: $rel"
done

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
for i in "${!TARGET_FILES[@]}"; do
    rel="${TARGET_FILES[$i]}"
    abs="${TARGET_ABS[$i]}"
    [ -f "$abs" ] \
      || check_failed "the working tree's $rel disappeared"
    [ -s "$abs" ] \
      || check_failed "the working tree's $rel is empty"
    [ "$(digest_of "$abs")" != "${BASELINE_DIGEST[$i]}" ] \
      || check_failed "the working tree's $rel holds the baseline — the defective code leaked into the tree"
    if [ "$(digest_of "$abs")" = "${WORKTREE_DIGEST_BEFORE[$i]}" ] \
       && [ "$(git status --porcelain -- "$rel")" = "${STATUS_BEFORE[$i]}" ]; then
        say "  sha256 unchanged, git status unchanged: $rel"
    else
        say "  NOTICE: $rel changed in the working tree during the run —"
        say "          another session is editing this worktree.  This control"
        say "          writes only inside its own temp dir: the file does not hold"
        say "          the baseline, and nothing this control wrote is in the tree."
    fi
done
if [ -e "$PROJECT_ROOT/backend/$PROBE_REL" ]; then
    check_failed "the probe leaked into the working tree"
fi

say ""
say "# baseline RED → 恢复 → GREEN，哈希一致"
exit "$EXIT_OK"
