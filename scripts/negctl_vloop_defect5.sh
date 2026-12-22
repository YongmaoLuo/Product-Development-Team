#!/usr/bin/env bash
#
# 负控：缺陷 5 —— 判定轮次的 prompt 被 compact 层硬截断
#
# 缺陷
# ----
# 一个判定轮次的结果加起来约 540K 字符，整轮却作为**一个** prompt 发出。
# compact 层的第三层（``backend/coding_tool.py`` 的硬截断，阈值
# ``MAX_PROMPT_TOKENS * 3``）保留头尾、丢掉中段，于是住在中段的 FAILED
# 条目一起消失，轮次在一份红色交付物上给出全绿。
#
# 这个脚本做什么
# --------------
# 它是**负控**：证明回归用例真的能抓住这个缺陷，而不是在坏代码上也给绿。
#
#   1. 取基线（``VLOOP_PREFIX_REV``，或按缺陷形状沿历史回溯）；
#   2. 把 ``backend/`` 复制到临时目录 —— 工作区一个字节都不动；
#   3. 把基线的 ``backend/verification_agent.py`` 装进副本，跑判定分片用例
#      + 探针 —— **必须红**，而且必须红在断言上（只有收集错误不算）；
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
#   bash scripts/negctl_vloop_defect5.sh
#   VLOOP_PREFIX_REV=<pre-fix-sha> bash scripts/negctl_vloop_defect5.sh
#
# ``VLOOP_PREFIX_REV`` 显式给了就必须是**修复前**的提交：脚本会检查它确实
# 带着缺陷的形状，给了一个修复后的提交会直接退出 2（否则这个负控就是在
# 坏代码上假绿）。不给就沿历史回溯，找最近一个还带着缺陷形状的提交。
# 变量被设成空串同样算“基线缺失”，退出 2。

set -uo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
PROJECT_ROOT="$(cd "$SCRIPT_DIR/.." && pwd)"

DEFECT_ID=5
#: 带着缺陷形状的那个生产文件 —— 它的基线版本就是负控的“坏代码”。
TARGET_FILE="backend/verification_agent.py"
#: 负控跑的用例（相对 ``backend/``）。
TEST_ARGS=(
  "tests/unit/test_judgment_sharding_vloop_fixes.py"
  "tests/unit/test_judgment_merge_completeness_vloop_fixes.py"
  "tests/unit/test_negctl_vloop_defect5_probe.py"
)
#: 探针在副本里的落点。
PROBE_REL="tests/unit/test_negctl_vloop_defect5_probe.py"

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
#: 判定 5 的形状：修复之后 ``verification_agent`` 才有的分片函数。
FIX_SHAPE='def _shard_judgment_items('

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

WORK="$(mktemp -d "${TMPDIR:-/tmp}/negctl-vloop-defect5.XXXXXX")"
cleanup() { rm -rf "$WORK"; }
trap cleanup EXIT INT TERM

say "negctl_vloop_defect5: defect $DEFECT_ID negative control"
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
"""The judgment prompt of a round that does not fit the budget.

The incident (defect 5): a round whose results add up to ~540K characters
went out as ONE judgment prompt.  The compact layer's Layer 3 — the
last-resort hard truncation in ``backend/coding_tool.py`` — keeps the
head and the tail of such a prompt and omits the middle, so the FAILED
entries that lived in the middle went with it and the round came back
green over a red deliverable.

This probe is the defect's contract, stated so that it can be measured
against the code BEFORE the fix and the code AFTER it:

  * every judgment prompt the round sends must fit the compact layer's
    budget — a prompt that does not is a prompt the middle of which
    will be cut away;
  * every result of the round must reach a prompt, exactly once — a
    lost id is a lost verdict;
  * a FAILED result must reach a prompt WHOLE — the sharding is not
    allowed to buy its budget with the round's failures.

The third one is a guard, not the measurement: it is GREEN on both
sides of the fix, and it is here so that a "fix" which shards by
dropping the failures cannot pass the probe.
"""

from __future__ import annotations

from typing import Any, Dict, List, Tuple

from coding_tool import ClaudeCodingTool
from verification_agent import Orchestrator

#: The compact layer's own budget for one prompt: Layer 3 cuts at
#: ``MAX_PROMPT_TOKENS * 3`` characters (``backend/coding_tool.py``).
BUDGET = ClaudeCodingTool.MAX_PROMPT_TOKENS * 3

#: How big one result's text is.
ENTRY_CHARS = 60_000

#: How many results the round carries.  Twelve of them add up to more
#: than the budget, so the round cannot go out as one prompt.
ENTRY_COUNT = 12

#: Which result is the FAILED one — the middle of the round, which is
#: exactly where the compact layer's cut falls.
FAILED_INDEX = 5


def _result(index: int) -> Dict[str, Any]:
    """One execution result."""
    status = "FAILED" if index == FAILED_INDEX else "PASSED"
    return {
        "id": "VP-{:03d}".format(index + 1),
        "status": status,
        "actual_result": ("r{:03d} ".format(index)) * (ENTRY_CHARS // 5),
        "evidence": "",
    }


def _envelope(results: List[Dict[str, Any]]) -> Dict[str, Any]:
    """The round envelope the judgment phase is handed."""
    return {
        "verification_points": [
            {
                "id": result["id"],
                "title": "t",
                "related_prd_criteria": "c",
                "verification_method": "m",
                "priority": "P0",
                "expected_result": "e",
            }
            for result in results
        ],
        "execution_results": results,
    }


def _prompts(
    agent: Orchestrator, envelope: Dict[str, Any],
) -> List[Tuple[str, List[str]]]:
    """The judgment prompts this round sends, with the ids each one carries.

    The round's own code answers this — ``_judgment_batches`` once the
    sharding exists.  Before the fix there is no such method, and the
    round sent ONE prompt with every result in it; that is the fallback
    below, and it is what the probe measures the defect against.
    """
    batches = getattr(agent, "_judgment_batches", None)
    if callable(batches):
        return [(str(prompt), [str(i) for i in ids]) for prompt, ids in batches(envelope)]
    ids = [str(result.get("id")) for result in envelope["execution_results"]]
    return [(str(agent._build_judgment_prompt(envelope)), ids)]


def test_an_over_budget_round_never_sends_an_oversized_prompt(tmp_path):
    """A round that does not fit the budget is sent in pieces that do.

    Before the fix the round went out as one prompt of ~720K characters
    and the compact layer cut the middle out of it — which is where the
    FAILED entry lives.
    """
    plan_dir = tmp_path / "plan"
    project_dir = tmp_path / "project"
    plan_dir.mkdir(parents=True, exist_ok=True)
    project_dir.mkdir(parents=True, exist_ok=True)

    agent = Orchestrator(plan_dir=plan_dir, project_dir=project_dir)

    results = [_result(index) for index in range(ENTRY_COUNT)]
    envelope = _envelope(results)
    batches = _prompts(agent, envelope)

    assert batches, "the round sent no judgment prompt at all"

    for prompt, _ids in batches:
        assert len(prompt) <= BUDGET, (
            "a judgment prompt of {} characters does not fit the compact "
            "layer's budget of {} — the layer cuts the middle out of it, "
            "and the middle is where the round's failures live".format(
                len(prompt), BUDGET,
            )
        )


def test_an_over_budget_round_carries_every_result_exactly_once(tmp_path):
    """Sharding the round may not lose a result.

    A lost id is a lost verdict, and a lost FAILED verdict is the
    incident this probe exists for.
    """
    plan_dir = tmp_path / "plan"
    project_dir = tmp_path / "project"
    plan_dir.mkdir(parents=True, exist_ok=True)
    project_dir.mkdir(parents=True, exist_ok=True)

    agent = Orchestrator(plan_dir=plan_dir, project_dir=project_dir)

    results = [_result(index) for index in range(ENTRY_COUNT)]
    envelope = _envelope(results)
    batches = _prompts(agent, envelope)

    carried = [vp_id for _prompt, ids in batches for vp_id in ids]
    expected = [str(result["id"]) for result in results]
    assert sorted(carried) == sorted(expected), (
        "the round carried {} ids and was supposed to carry {} — a "
        "result that goes out to nobody is a verdict nobody reads".format(
            len(carried), len(expected),
        )
    )


def test_the_failed_entry_reaches_a_prompt_whole(tmp_path):
    """The round's red light is never the thing that gets cut.

    This one is GREEN on both sides of the fix — it is the guard that
    says the sharding is not allowed to buy its budget with the round's
    failures.
    """
    plan_dir = tmp_path / "plan"
    project_dir = tmp_path / "project"
    plan_dir.mkdir(parents=True, exist_ok=True)
    project_dir.mkdir(parents=True, exist_ok=True)

    agent = Orchestrator(plan_dir=plan_dir, project_dir=project_dir)

    results = [_result(index) for index in range(ENTRY_COUNT)]
    envelope = _envelope(results)
    batches = _prompts(agent, envelope)

    failed = results[FAILED_INDEX]
    failed_text = failed["actual_result"]
    assert any(
        failed_text in prompt for prompt, _ids in batches
    ), (
        "the FAILED entry did not reach a judgment prompt whole — the "
        "round's red light was cut away"
    )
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
