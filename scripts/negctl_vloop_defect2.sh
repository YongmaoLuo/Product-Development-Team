#!/usr/bin/env bash
#
# 负控：缺陷 2 —— worker 级跨轮复用从未生效
#
# 缺陷
# ----
# 跨轮复用两端同时不满足，于是**一次也没有发生过**：
#
#   * **数据面**：``FactVerifRepo``（``backend/verification_worker.py``）读
#     侧边结论时按 ``entry_round != round_no`` 过滤，``summary()`` 也只暴露
#     当前轮 —— 上一轮的结论根本到不了执行器手里；
#   * **执行面**：``backend/verification_executor.py`` 装载已落盘的结论时
#     不按轮次分桶，``_seed_reused_verdicts`` 的守卫因此永远不满足，
#     **静默 return**。
#
# 现场：1818 条结论里 ``reused_from_round`` 全是 0 —— 每一轮都把全部验证点
# 重跑一遍。
#
# 修复之后：worker 提供保留原始轮次的**跨轮历史**（``_load_all_verdicts``），
# 执行器按轮分桶并给复用结论盖章（``reused_from_round``）。
#
# 这个脚本做什么
# --------------
# 它是**负控**：证明回归用例真的能抓住这个缺陷，而不是在坏代码上也给绿。
#
#   1. 取基线（``VLOOP_PREFIX_REV``，或按缺陷形状沿历史回溯）；
#   2. 把 ``backend/`` 复制到临时目录 —— 工作区一个字节都不动；
#   3. 把基线的 ``backend/verification_worker.py`` 与
#      ``backend/verification_executor.py`` 装进副本，跑跨轮复用的回归用例
#      —— **必须红**，而且必须红在断言上（只有收集错误不算）；
#   4. 恢复：把副本自己的原始版本装回副本，``cmp`` 逐字节相等、
#      ``shasum -a 256`` 摘要相等（RED 与 GREEN 因此只差这两个文件）；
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
#   bash scripts/negctl_vloop_defect2.sh
#   VLOOP_PREFIX_REV=<pre-fix-sha> bash scripts/negctl_vloop_defect2.sh
#
# ``VLOOP_PREFIX_REV`` 显式给了就必须是**修复前**的提交：脚本会检查它确实
# 带着缺陷的形状，给了一个修复后的提交会直接退出 2（否则这个负控就是在
# 坏代码上假绿）。不给就沿历史回溯，找最近一个还带着缺陷形状的提交。
# 变量被设成空串同样算“基线缺失”，退出 2。

set -uo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
PROJECT_ROOT="$(cd "$SCRIPT_DIR/.." && pwd)"

DEFECT_ID=2
#: 带着缺陷形状的那两个生产文件 —— 它们的基线版本就是负控的“坏代码”。
TARGET_FILES=(
  "backend/verification_worker.py"
  "backend/verification_executor.py"
)
#: 每个目标文件的「修复后形状」标记，与 TARGET_FILES 一一对应：
#: 基线上的那份文件**必须没有**它 —— 有它就说明基线已经修好了，
#: 拿它当基线会让这个负控在坏代码上假绿。
MARKERS=(
  "_load_all_verdicts"
  "_loaded_verdict_entries"
)
#: 负控跑的用例（相对 ``backend/``）。
TEST_ARGS=(
  "tests/unit/test_worker_reuse_vloop_fixes.py"
  "tests/unit/test_executor_reuse_vloop_fixes.py"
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

for rel in "${TARGET_FILES[@]}"; do
    [ -f "$PROJECT_ROOT/$rel" ] \
      || cannot_run "missing $rel"
done

for rel in "${TEST_ARGS[@]}"; do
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

WORK="$(mktemp -d "${TMPDIR:-/tmp}/negctl-vloop-defect2.XXXXXX")"
cleanup() { rm -rf "$WORK"; }
trap cleanup EXIT INT TERM

say "negctl_vloop_defect2: defect $DEFECT_ID negative control"
say "  project root : $PROJECT_ROOT"
say "  baseline     : $BASELINE ($BASELINE_SUBJECT)"
say "  target files : ${TARGET_FILES[*]}"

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
#: 与快照只差这两个文件，RED 与 GREEN 是一次干净的 A/B；``cmp``/``shasum``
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
#: 残留核对只对这个负控自己写得到的地方是硬的：目标文件本身。
#: 目标文件在工作区被**别的进程**改过时（同一个 worktree 里常有另一个
#: session 在改同一个文件），那不是这个负控留下的残留 —— 那种情况按通报
#: 处理，不误判成失败；但“工作区里装的是坏代码”是硬失败。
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

say ""
say "# baseline RED → 恢复 → GREEN，哈希一致"
exit "$EXIT_OK"
