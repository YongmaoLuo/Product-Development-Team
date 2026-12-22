#!/usr/bin/env bash
#
# 负控：缺陷 7 —— 修复重入的轮次被无参调用归零
#
# 缺陷
# ----
# ``_make_repair_on_complete`` 的重入做错了顺序：
#
#   1. 先 ``ps.begin_verification()`` —— **不带参数**。``begin_verification``
#      把 ``round_n=None`` 读成“没人指定轮次”，于是把 ``round = 0`` 写进
#      权威的 ``plan_verification`` 行；
#   2. 然后才去读当前行、问 ``_plan_next_round`` 下一轮是几。
#
# 第 1 步毁掉了第 2 步需要的那个数：读到的行说 round 0，下一轮于是永远是
# 1 —— 无论这个计划已经跑过多少轮。
#
# 修复之后：先读当前轮，只写一次，而且明确写出下一轮
# （``round_n = current + 1``）。
#
# 覆盖
# ----
# 这一份负控没有额外的探针：缺陷的契约就写在回归用例里 ——
# ``test_round_reentry_vloop_fixes.py`` 断言重入**恰好写一次**轮次、且
# 写的是下一轮（基线上它写的是 ``[None, 1]``：``None`` 就是那次无参调用），
# 集成用例 ``test_repair_reentry_round_integration.py`` 用真的 SQLite 把
# 同一条链再走一遍。
#
# 这个脚本做什么
# --------------
#   1. 取基线（``VLOOP_PREFIX_REV``，或按缺陷形状沿历史回溯）；
#   2. 把 ``backend/`` 复制到临时目录 —— 工作区一个字节都不动；
#   3. 把基线的 ``backend/verification_loop.py`` 装进副本，跑重入用例 ——
#      **必须红**，而且必须红在断言上；
#   4. 恢复：把副本自己的原始版本装回副本，``cmp`` 逐字节相等、
#      ``shasum -a 256`` 摘要相等（RED 与 GREEN 因此只差一个文件）；
#   5. 同一套用例再跑一次 —— **必须绿**；
#   6. 核对工作区无残留：工作区里没有装进坏代码；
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
#   bash scripts/negctl_vloop_defect7.sh
#   VLOOP_PREFIX_REV=<pre-fix-sha> bash scripts/negctl_vloop_defect7.sh

set -uo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
PROJECT_ROOT="$(cd "$SCRIPT_DIR/.." && pwd)"

DEFECT_ID=7
#: 带着缺陷形状的那个生产文件 —— 它的基线版本就是负控的“坏代码”。
TARGET_FILE="backend/verification_loop.py"
#: 负控跑的用例（相对 ``backend/``）。
TEST_ARGS=(
  "tests/unit/test_round_reentry_vloop_fixes.py"
  "tests/integration/test_repair_reentry_round_integration.py"
)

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
    [ -f "$PROJECT_ROOT/backend/$rel" ] \
      || cannot_run "missing backend/$rel"
done

# ---------------------------------------------------------------------------
# 基线：这个提交上的目标文件**还带着缺陷**
# ---------------------------------------------------------------------------
#: 判定 7 的形状：一次**不带参数**的 ``.begin_verification()`` 调用。
#: 修复之后就没有这种调用了 —— 重入只写一次，而且明确写出轮次。
#:
#: 这条形状必须认得出“调用”和“注释”：修复后的源码里仍然有一行注释提到
#: ``begin_verification()``，但它以 ``#`` 开头，匹配不上这条形状。
DEFECT_SHAPE='^[[:space:]]*[A-Za-z_][A-Za-z0-9_]*\.begin_verification\(\)[[:space:]]*(#.*)?$'

is_pre_fix() {
    local rev="$1" content
    content="$(git show "$rev:$TARGET_FILE" 2>/dev/null)" || return 1
    # 用 here-string 而不是管道：管道 + ``grep -q`` 在 ``pipefail`` 下会被
    # SIGPIPE 误判成“没匹配”。
    if grep -qE -- "$DEFECT_SHAPE" <<< "$content"; then
        return 0   # 还带着无参归零 —— 是基线
    fi
    return 1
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
            printf 'ERROR: VLOOP_PREFIX_REV=%s does not carry the no-argument reset; a baseline without the defect would make this control vacuous\n' "$rev" >&2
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

WORK="$(mktemp -d "${TMPDIR:-/tmp}/negctl-vloop-defect7.XXXXXX")"
cleanup() { rm -rf "$WORK"; }
trap cleanup EXIT INT TERM

say "negctl_vloop_defect7: defect $DEFECT_ID negative control"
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
#: 恢复装的是**副本自己的原始版本**（见上面 pristine_target），不是运行期间
#: 可能被别人改过的工作区文件：恢复之后的副本与快照只差一个文件，RED 与
#: GREEN 是一次干净的 A/B，而且 cmp/shasum 比的是同一个目录里的两份文件 ——
#: 不受外部时序影响。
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
#: 残留核对只对这个负控自己写得到的地方是硬的：目标文件本身。
#: 目标文件在工作区被**别的进程**改过时（同一个 worktree 里常有另一个
#: session 在改同一个文件），那不是这个负控留下的残留 —— 那种情况按通报
#: 处理，不误判成失败；但“工作区里装的是坏代码”是硬失败。
[ -f "$TARGET_ABS" ] \
  || check_failed "the working tree's $TARGET_FILE disappeared"
[ -s "$TARGET_ABS" ] \
  || check_failed "the working tree's $TARGET_FILE is empty"
[ "$(digest_of "$TARGET_ABS")" != "$BASELINE_DIGEST" ] \
  || check_failed "the working tree's $TARGET_FILE holds the baseline — the defective code leaked into the tree"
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
