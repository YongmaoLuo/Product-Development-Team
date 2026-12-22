#!/usr/bin/env bash
#
# 负控：缺陷 3 —— 新计划的验证点可以不带范围（缺 covers）
#
# 缺陷
# ----
# 一条验证点能不能在下一轮复用，取决于它声明的范围（``covers_paths``）。
# 生成端此前允许产出 ``covers_paths=[]`` 的验证点：作者没声明、任务也派生不
# 出时，``_attach_covers_paths`` 就写一个空列表了事。
#
# 后果：那条验证点**永远**没有范围 —— 读侧按「没有范围」处理，每轮重跑，
# 跨轮复用因此从未发生（现场：目标计划的 87 条验证点里有 28 条落在这条路上）。
# 与此同时，复用被拒的原因（「缺范围」）也读不出来 —— 它混在「不可复用」
# 一句话里，执行器与日志都答不出「为什么」。
#
# 修复之后（缺陷 3）：
#
#   * 生成端 **fail closed**：作者声明 → 由 ``source_task_ids`` 推导目录前缀
#     → 都不行就在**持久化前**拒绝（计划不落盘，抛
#     :class:`CoversPathsContractError`）；
#   * 读侧给出可读理由 ``covers_missing``（``covers_missing_reason``）。
#
# 这个脚本做什么
# --------------
# 它是**负控**：证明回归用例真的能抓住这个缺陷，而不是在坏代码上也给绿。
#
#   1. 取基线（``VLOOP_PREFIX_REV``，或按缺陷形状沿历史回溯）；
#   2. 把 ``backend/`` 复制到临时目录 —— 工作区一个字节都不动；
#   3. 把基线的三个生产文件（生成端 + 读侧）装进副本，跑回归用例 + 探针 ——
#      **必须红**；
#   4. 恢复：把副本自己的原始版本装回副本，``cmp`` 逐字节相等、
#      ``shasum -a 256`` 摘要相等（RED 与 GREEN 因此只差这三个文件）；
#   5. 同一套用例再跑一次 —— **必须绿**；
#   6. 核对工作区无残留：工作区里没有装进坏代码、探针没有漏进工作区。
#
# 关于基线上的「红」
# ----------------
# 缺陷 3 的修复**新增了 API**（``CoversPathsContractError``、
# ``covers_missing_reason``、``COVERS_MISSING_REASON``）。基线上这些符号根本
# 不存在，所以两条真实回归用例在基线上是**收集错误**（连导入都做不到）——
# 那是缺陷更重的一种表现。为了让「红」落在**断言**上，脚本自己往副本里写
# 一份探针：探针只用**修复前后都存在**的 API，因此在基线上真的红在断言上，
# 在当前树上真的绿。
#
# 退出码
# ------
#   0  负控成立：基线红 → 恢复 → 当前绿，哈希一致；
#   1  某项检查没过（负控不成立）；
#   2  负控跑不起来（基线缺失/不可达、前置缺失等）—— 绝不空过。
#
# 用法
# ----
#   bash scripts/negctl_vloop_defect3.sh
#   VLOOP_PREFIX_REV=<pre-fix-sha> bash scripts/negctl_vloop_defect3.sh
#
# ``VLOOP_PREFIX_REV`` 显式给了就必须是**修复前**的提交：脚本会检查它确实
# 带着缺陷的形状，给了一个修复后的提交会直接退出 2（否则这个负控就是在
# 坏代码上假绿）。不给就沿历史回溯，找最近一个还带着缺陷形状的提交。
# 变量被设成空串同样算「基线缺失」，退出 2。

set -uo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
PROJECT_ROOT="$(cd "$SCRIPT_DIR/.." && pwd)"

DEFECT_ID=3
#: 带着缺陷形状的那三个生产文件 —— 它们的基线版本就是负控的“坏代码”。
TARGET_FILES=(
  "backend/verification_agent.py"
  "backend/verification_round_scope.py"
  "backend/verification_executor.py"
)
#: 每个目标文件的「修复后形状」标记，与 TARGET_FILES 一一对应：
#: 基线上的那份文件**必须没有**它 —— 有它就说明基线已经修好了，
#: 拿它当基线会让这个负控在坏代码上假绿。
MARKERS=(
  "CoversPathsContractError"
  "covers_missing_reason"
  "_covers_missing_reason_for_vp"
)
#: 负控跑的用例（相对 ``backend/``）。
TEST_ARGS=(
  "tests/unit/test_covers_generation_vloop_fixes.py"
  "tests/unit/test_covers_fail_closed_vloop_fixes.py"
  "tests/unit/test_negctl_vloop_defect3_probe.py"
)
#: 探针在副本里的落点（脚本自己写进去的）。
PROBE_REL="tests/unit/test_negctl_vloop_defect3_probe.py"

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

WORK="$(mktemp -d "${TMPDIR:-/tmp}/negctl-vloop-defect3.XXXXXX")"
cleanup() { rm -rf "$WORK"; }
trap cleanup EXIT INT TERM

say "negctl_vloop_defect3: defect $DEFECT_ID negative control"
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
#: 与快照只差这三个文件，RED 与 GREEN 是一次干净的 A/B；``cmp``/``shasum``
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
"""缺陷 3 的契约：新验证点必须带非空范围，缺范围时在落盘前拒绝。

背景
----
一条验证点能不能在下一轮复用，取决于它声明的范围（``covers_paths``）。生成端
此前允许产出 ``covers_paths=[]`` 的验证点：作者没声明、任务也派生不出时，
``_attach_covers_paths`` 就写一个空列表了事。那条验证点于是**永远**没有范围
—— 读侧按「没有范围」处理，每轮重跑，跨轮复用从未发生。

修复之后（缺陷 3）：

* 作者声明 → 由 ``source_task_ids`` 推导目录前缀 → 都不行就在**持久化前**
  拒绝（计划不落盘）；
* 复用被拒的原因读得出来（``covers_missing``），不再静默降级成「普通重跑」。

这个探针是负控脚本自己写进副本的：它只用**修复前后都存在**的 API，所以它能
在坏代码上真的红（而不是收集不到、什么也测不到）。
"""

from __future__ import annotations

import json
import sys
from pathlib import Path
from typing import Any, Dict, Optional
from unittest.mock import Mock

# ``backend/`` 与仓库根都进 sys.path：``import verification_agent`` 需要前者
# （同级模块），``prompts`` 里的 ``backend.framework.prompts`` 需要后者。
_BACKEND_DIR = Path(__file__).resolve().parents[2]
_REPO_ROOT = _BACKEND_DIR.parent
for _entry in (_BACKEND_DIR, _REPO_ROOT):
    if str(_entry) not in sys.path:
        sys.path.insert(0, str(_entry))

import verification_round_scope  # noqa: E402
from verification_agent import VerificationAgent  # noqa: E402


def _llm_vp(**extra: Any) -> Dict[str, Any]:
    """一条最小可用的验证点（模型生成的那种形状）。"""
    vp: Dict[str, Any] = {
        "id": "VP-001",
        "title": "验证点",
        "related_prd_criteria": "验收标准 1",
        "verification_method": "code_review",
        "verification_phase": 1,
        "priority": "high",
        "expected_result": "验证通过",
    }
    vp.update(extra)
    return vp


def _make_agent(tmp_path: Path, vp: Dict[str, Any], task_files: Any):
    """造一个只够跑 Phase-1 生成的 agent（模型是 mock）。"""
    plan_dir = tmp_path / "plan"
    plan_dir.mkdir(parents=True, exist_ok=True)
    project_dir = tmp_path / "project"
    project_dir.mkdir(parents=True, exist_ok=True)
    (plan_dir / "tasks.json").write_text(
        json.dumps(
            {"tasks": [{"id": "task-2", "title": "任务", "files_to_modify": task_files}]},
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )

    tool = Mock()
    tool.query_json.return_value = {"verification_points": [dict(vp)]}
    agent = VerificationAgent(
        plan_dir=plan_dir, project_dir=project_dir, coding_tool=tool,
    )
    return agent, plan_dir


def _generate(agent: VerificationAgent) -> Optional[BaseException]:
    """跑一次生成，把抛出的异常带回来（不抛就返回 ``None``）。"""
    try:
        agent.generate_verification_plan(retry_llm=1)
    except BaseException as exc:  # noqa: BLE001 — 任何拒绝都算拒绝
        return exc
    return None


def test_an_underivable_scope_is_rejected_before_the_plan_is_persisted(tmp_path):
    """作者没声明、任务也派生不出 → 拒绝，计划**不落盘**。

    修复前：生成端写一个空 ``covers_paths`` 就把计划存了下去 —— 那条验证点
    于是永远没有范围，每轮重跑。
    """
    agent, plan_dir = _make_agent(
        tmp_path, _llm_vp(source_task_ids=["task-2"]), [],
    )

    raised = _generate(agent)

    assert raised is not None, (
        "生成端接受了一条推不出范围的验证点 —— 它会带着空的 covers_paths "
        "落盘，而那条验证点从此每轮重跑"
    )
    text = str(raised)
    reason = getattr(raised, "reason", "")
    assert "covers" in text.lower() or reason == "covers_missing", (
        "生成端抛的不是「缺范围」这个理由，而是一个别的错误：{}".format(text)
    )
    assert not (plan_dir / "verification_plan.json").exists(), (
        "被拒绝的计划不许在盘上留一份"
    )


def test_a_derivable_scope_still_reaches_the_plan(tmp_path):
    """推得出范围 → 计划正常落盘（拒绝不是「一律不落盘」）。

    这条在修复前后都绿：它是那道守卫，说明上一条红的是**缺范围**这一条路，
    不是生成这条路本身坏了。
    """
    agent, plan_dir = _make_agent(
        tmp_path,
        _llm_vp(source_task_ids=["task-2"]),
        ["backend/verification/orchestrator.py"],
    )

    raised = _generate(agent)

    assert raised is None, "推得出范围时不该被拒绝：{}".format(raised)
    persisted = plan_dir / "verification_plan.json"
    assert persisted.exists(), "推得出范围时计划应当落盘"
    plan = json.loads(persisted.read_text(encoding="utf-8"))
    covers = plan["verification_points"][0].get("covers_paths") or []
    assert covers, "落盘的计划里这条验证点还是没有范围"
    assert any(str(item).startswith("backend/verification") for item in covers), covers


def test_a_missing_scope_has_a_readable_reason():
    """缺范围时拒绝的理由读得出来 —— 不再静默降级成「普通重跑」。

    修复前根本没有这个理由：复用被拒的原因混在「不可复用」一句话里，
    执行器与日志都答不出「为什么」。
    """
    reason_fn = getattr(verification_round_scope, "covers_missing_reason", None)
    assert callable(reason_fn), (
        "缺范围时没有可读的理由 —— 复用被拒的原因读不出来（covers_missing）"
    )
    reason = reason_fn("PASSED", [], ("backend/verification.py",), False)
    assert reason == "covers_missing", reason
    assert "covers_missing" in str(reason)


def test_an_empty_scope_is_never_reused():
    """守卫：空范围一律不复用（修复前后都绿）。"""
    assert verification_round_scope.may_reuse(
        "PASSED", [], ("backend/verification.py",), False,
    ) is False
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
    say "  NOTE: the baseline also produced ${RED_ERRORS} collection error(s) —"
    say "        the pre-fix code does not even have the new contract's API."
    say "        The assertion-level red comes from the probe."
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
