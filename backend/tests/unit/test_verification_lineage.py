"""T1–T7：轮次血统断裂 = **错误状态**（检测 → 诊断 → 自愈 → 上报）。

背景
----
变更集是"这一轮相对上一轮改了什么"的唯一来源，而它只有在两棵树**同源**
时才说得出来。``git diff A B`` 在 A、B 互不相干时**不会失败** —— 它把两棵
树整个比一遍，于是变更集变成"每个文件都改了"，复用被整片否决，而且
**看不出**为什么。

这个文件钉住七件事：

1. **T1** —— 没有共同祖先时，变更集计算**抛**，不返回空元组。
2. **T2** —— 有共同祖先时，普通场景的结果**逐条不变**；分叉时用三点语义。
3. **T3** —— 基线只在**同血统**的候选里选。
4. **T4** —— 一个同血统的候选都没有时，是**错误态**，不是 ``None``。
5. **T5** —— 账本记错了基线 → 诊断 → 自愈找回同血统基线 → 变更集变小且正确。
6. **T6** —— worktree 起点不在基线上 → 诊断 → **阻断**这一轮并上报。
7. **T7** —— 血统错误**不被**通用的 ``except Exception`` 吞掉。

每一条都带**负控**：撤掉对应的改动，这条必须变红。
"""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path

import pytest

BACKEND_DIR = Path(__file__).resolve().parents[2]
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))

from verification_lineage import (  # noqa: E402
    EVENT_LINEAGE_FOREIGN,
    EVENT_LINEAGE_REPAIRED,
    EVENT_LINEAGE_UNREPAIRABLE,
    LINEAGE_FOREIGN,
    LINEAGE_STATUSES,
    LINEAGE_UNVERIFIED,
    LINEAGE_VERIFIED,
    REASON_LEDGER_PREV_WRONG,
    REASON_NO_SAME_LINEAGE_BASELINE,
    REASON_UNRELATED_HISTORY,
    REASON_WORKTREE_ORIGIN_WRONG,
    GitUnavailableError,
    LineageUnrepairableError,
    UnrelatedHistoryError,
    ancestry_map,
    backfill_lineage_status,
    diagnose_lineage,
    has_common_ancestor,
    merge_base,
    repair_lineage,
    select_baseline,
)
from verification_round_scope import (  # noqa: E402
    changed_files,
    load_round_instances,
    record_round_scope,
)


# ---------------------------------------------------------------------------
# 辅助：一个真的 git 仓库，外加一条**不相干**的历史
# ---------------------------------------------------------------------------


def _git(repo: Path, *args: str) -> str:
    proc = subprocess.run(
        ["git", *args],
        cwd=str(repo),
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert proc.returncode == 0, f"git {' '.join(args)} failed:\n{proc.stderr}"
    return proc.stdout


def _commit(repo: Path, message: str, name: str, body: str) -> str:
    (repo / name).write_text(body, encoding="utf-8")
    _git(repo, "add", "-A")
    _git(
        repo,
        "-c", "user.email=scope@example.invalid",
        "-c", "user.name=Scope",
        "-c", "commit.gpgsign=false",
        "commit", "-m", message,
    )
    return _git(repo, "rev-parse", "HEAD").strip()


def _make_repo(tmp_path: Path, name: str = "repo") -> Path:
    repo = tmp_path / name
    repo.mkdir()
    _git(repo, "init", "-b", "main")
    _git(repo, "config", "user.email", "scope@example.invalid")
    _git(repo, "config", "user.name", "Scope")
    _git(repo, "config", "commit.gpgsign", "false")
    return repo


def _orphan_commit(repo: Path, branch: str = "other") -> str:
    """A commit with **no** common ancestor with the main branch."""
    _git(repo, "checkout", "--orphan", branch)
    _git(repo, "rm", "-rf", "--ignore-unmatch", ".")
    sha = _commit(repo, f"orphan {branch}", "orphan.py", "orphan\n")
    _git(repo, "checkout", "main")
    return sha


def _publish_origin_main(repo: Path, sha: str) -> None:
    """Make ``origin/main`` resolve to ``sha`` (a remote-tracking ref)."""
    _git(repo, "update-ref", "refs/remotes/origin/main", sha)


def _agent(repo: Path, plan_dir: Path):
    from verification_agent import VerificationAgent

    return VerificationAgent(
        plan_dir=plan_dir, project_dir=repo, coding_tool=None,
    )


# ---------------------------------------------------------------------------
# T1 —— 没有共同祖先 = 错误状态，不是空元组
# ---------------------------------------------------------------------------


def test_the_change_set_refuses_two_unrelated_commits(tmp_path):
    """两个 commit 没有共同祖先 → 抛，带可复跑的证据字段。"""
    repo = _make_repo(tmp_path)
    _commit(repo, "first", "a.py", "print(1)\n")
    _commit(repo, "second", "b.py", "print(2)\n")
    orphan = _orphan_commit(repo)

    with pytest.raises(UnrelatedHistoryError) as raised:
        changed_files(repo, orphan, _git(repo, "rev-parse", "HEAD").strip())

    error = raised.value
    assert error.reason == REASON_UNRELATED_HISTORY, error.reason
    assert error.prev_head_sha == orphan
    assert error.head_sha == _git(repo, "rev-parse", "HEAD").strip()
    assert error.merge_base is None, (
        "the evidence must say 'no common ancestor', not omit the field"
    )
    assert error.repo_root == str(repo)
    assert error.base_ref == "origin/main"


def test_the_change_set_does_not_answer_with_an_empty_tuple(tmp_path):
    """负控：返回空元组就是"不知道变了什么" —— 那个读法让错误潜伏好几天。

    撤掉 merge-base 检查，这条必然变红（函数不再抛）。
    """
    repo = _make_repo(tmp_path)
    _commit(repo, "first", "a.py", "print(1)\n")
    orphan = _orphan_commit(repo)
    head = _git(repo, "rev-parse", "HEAD").strip()

    outcome = None
    with pytest.raises(UnrelatedHistoryError):
        outcome = changed_files(repo, orphan, head)
    assert outcome is None


def test_a_commit_from_another_repository_is_unrelated_too(tmp_path):
    """账本里的基线来自**别的仓库** → 同样没有共同祖先 → 同样是错误。"""
    other = _make_repo(tmp_path, "other")
    foreign = _commit(other, "foreign", "x.py", "x\n")
    repo = _make_repo(tmp_path, "repo")
    head = _commit(repo, "first", "a.py", "print(1)\n")

    with pytest.raises(UnrelatedHistoryError) as raised:
        changed_files(repo, foreign, head)
    assert raised.value.reason == REASON_UNRELATED_HISTORY


# ---------------------------------------------------------------------------
# T2 —— 有共同祖先：普通场景逐条不变，分叉时用三点语义
# ---------------------------------------------------------------------------


def test_the_change_set_of_a_shared_ancestry_is_unchanged(tmp_path):
    """普通场景（基线是 HEAD 的祖先）：变更集与两点 diff **逐条相同**。"""
    repo = _make_repo(tmp_path)
    first = _commit(repo, "first", "a.py", "print(1)\n")
    _commit(repo, "second", "b.py", "print(2)\n")
    head = _git(repo, "rev-parse", "HEAD").strip()

    changed = changed_files(repo, first, head)

    assert "b.py" in changed, changed
    assert "a.py" not in changed, changed


def test_the_change_set_is_measured_from_the_merge_base(tmp_path):
    """分叉时用三点语义：基线**自己**的改动不算进本轮。

    两点 diff 会把基线那一侧的改动也算进来 —— 那些改动上一轮就已经测过
    了，算进来等于让这一轮白跑。
    """
    repo = _make_repo(tmp_path)
    base = _commit(repo, "base", "a.py", "print(1)\n")
    _git(repo, "checkout", "-b", "side")
    side = _commit(repo, "side only", "side.py", "side\n")
    _git(repo, "checkout", "main")
    head = _commit(repo, "main only", "main.py", "main\n")

    changed = changed_files(repo, side, head)

    assert "main.py" in changed, changed
    assert "side.py" not in changed, (
        f"the baseline's own change was counted against this round: {changed!r}"
    )
    # The two-point diff would have said otherwise.
    two_point = subprocess.run(
        ["git", "diff", "--no-renames", "--name-only", side, head],
        cwd=str(repo), capture_output=True, text=True, timeout=60,
    ).stdout.split()
    assert "side.py" in two_point, (
        "the fixture no longer diverges: the two-point diff would have said "
        "the same thing"
    )


# ---------------------------------------------------------------------------
# T3 / T4 —— 基线只在同血统里选；选不出来是错误态
# ---------------------------------------------------------------------------


def test_the_baseline_is_only_taken_from_the_same_lineage():
    """三个候选，两个异血统 → 只选同血统的那个。"""
    candidates = [(1, "sha-1"), (2, "sha-2"), (3, "sha-3")]
    ancestry = {1: False, 2: True, 3: False}

    instance, head = select_baseline(candidates, "current", ancestry)

    assert (instance, head) == (2, "sha-2"), (
        f"the baseline came from another lineage: {(instance, head)!r}"
    )


def test_the_nearest_same_lineage_candidate_wins():
    """同血统之内按实例号降序：时间上最近的那个优先。"""
    candidates = [(1, "sha-1"), (2, "sha-2"), (3, "sha-3")]
    ancestry = {1: True, 2: True, 3: False}

    instance, head = select_baseline(candidates, "current", ancestry)

    assert (instance, head) == (2, "sha-2"), (instance, head)


def test_no_same_lineage_baseline_is_an_error_not_an_empty_answer():
    """一个合格的候选都没有 → 抛 ``no_same_lineage_baseline``，**不**返回 None。

    ``None`` 在下游读成"基线未知 → 安全侧 → 全量重跑" —— 那正是让这个
    缺陷潜伏下去的读法。
    """
    candidates = [(1, "sha-1"), (2, "sha-2")]
    ancestry = {1: False, 2: False}

    with pytest.raises(UnrelatedHistoryError) as raised:
        select_baseline(candidates, "current", ancestry)

    assert raised.value.reason == REASON_NO_SAME_LINEAGE_BASELINE
    assert raised.value.merge_base is None


# ---------------------------------------------------------------------------
# T5 —— 账本记错了基线 → 诊断 → 自愈
# ---------------------------------------------------------------------------


def test_a_wrong_ledger_baseline_is_diagnosed_and_recovered(tmp_path):
    """账本的基线在异血统上 → 诊断 ``ledger_prev_wrong`` → 找回同血统基线。"""
    repo = _make_repo(tmp_path)
    good = _commit(repo, "good", "a.py", "print(1)\n")
    _commit(repo, "good2", "b.py", "print(2)\n")
    head = _git(repo, "rev-parse", "HEAD").strip()
    orphan = _orphan_commit(repo)
    _publish_origin_main(repo, good)

    plan_dir = tmp_path / "plan"
    plan_dir.mkdir()
    # 实例 1 在同血统上，实例 2 在异血统上。
    record_round_scope(
        plan_dir, 1, instance=1, head_sha=good, lineage=LINEAGE_VERIFIED,
    )
    record_round_scope(
        plan_dir, 2, instance=2, head_sha=orphan, lineage=LINEAGE_VERIFIED,
    )
    # 本轮自己的记录带着一条**异血统**的基线（迁移钉死的那种）。
    record_round_scope(
        plan_dir, 3, instance=3, head_sha=head, prev_head_sha=orphan,
        lineage=LINEAGE_VERIFIED,
    )

    diagnosis = diagnose_lineage(repo, orphan, head)
    assert diagnosis["kind"] == REASON_LEDGER_PREV_WRONG, diagnosis

    repair = repair_lineage(
        repo,
        prev_head_sha=orphan,
        head_sha=head,
        plan_dir=plan_dir,
        instance=3,
    )

    assert repair["repaired"] is True, repair
    assert repair["new_prev_head_sha"] == good, repair
    assert repair["repair"] == "recovered_same_lineage_baseline", repair

    # 修好之后变更集算得出来，而且**小** —— 不是整棵树。
    changed = changed_files(repo, repair["new_prev_head_sha"], head)
    assert "b.py" in changed, changed
    assert "orphan.py" not in changed, changed

    # 旧记录留着（审计留痕），但标成 foreign，不再作基线来源。
    instances = load_round_instances(plan_dir)
    assert instances[2]["lineage"] == LINEAGE_FOREIGN, instances[2]
    assert instances[3]["prev_head_sha"] == good, instances[3]


def test_a_baseline_nobody_can_recover_is_reported_not_guessed(tmp_path):
    """同血统的基线一个都找不到 → 不猜，报上去。"""
    repo = _make_repo(tmp_path)
    good = _commit(repo, "good", "a.py", "print(1)\n")
    head = _git(repo, "rev-parse", "HEAD").strip()
    orphan = _orphan_commit(repo)
    _publish_origin_main(repo, good)

    plan_dir = tmp_path / "plan"
    plan_dir.mkdir()
    record_round_scope(
        plan_dir, 2, instance=2, head_sha=orphan, lineage=LINEAGE_VERIFIED,
    )

    repair = repair_lineage(
        repo,
        prev_head_sha=orphan,
        head_sha=head,
        plan_dir=plan_dir,
        instance=3,
    )

    assert repair["repaired"] is False, repair
    assert repair["repair"] == "no_same_lineage_baseline", repair


# ---------------------------------------------------------------------------
# T6 —— worktree 起点不在基线上 → 诊断 → 阻断并上报
# ---------------------------------------------------------------------------


def test_a_worktree_off_the_base_is_diagnosed_as_such(tmp_path):
    """HEAD 与基线没有共同祖先 → ``worktree_origin_wrong``（不是账本的错）。"""
    repo = _make_repo(tmp_path)
    good = _commit(repo, "good", "a.py", "print(1)\n")
    _publish_origin_main(repo, good)
    orphan = _orphan_commit(repo)
    _git(repo, "checkout", "other")
    head = _git(repo, "rev-parse", "HEAD").strip()

    diagnosis = diagnose_lineage(repo, orphan, head)

    assert diagnosis["kind"] == REASON_WORKTREE_ORIGIN_WRONG, diagnosis
    assert diagnosis["merge_base"] is None, diagnosis


def test_a_worktree_off_the_base_blocks_the_round_and_is_reported(tmp_path):
    """轮首血统自检：树不在基线上 → 这一轮**不开始**，并留下审计事件。

    这条走**生产入口**（轮首 preflight），不是直接调内部方法 —— 自检装在
    preflight 里，绕过去调它就证明不了"这一轮真的被挡住了"。
    """
    repo = _make_repo(tmp_path)
    good = _commit(repo, "good", "a.py", "print(1)\n")
    _publish_origin_main(repo, good)
    _orphan_commit(repo)
    _git(repo, "checkout", "other")

    plan_dir = tmp_path / "plan"
    plan_dir.mkdir()
    agent = _agent(repo, plan_dir)
    events = []
    agent._safe_log_freshness_event = (
        lambda vp_id, event_type, data: events.append((event_type, data))
    )

    blocked = agent._run_base_drift_preflight()

    assert blocked is not None, "the round went on with the wrong tree"
    assert blocked["overall_status"] == "BLOCKED"
    assert blocked["stop_reason"] == "lineage_unrelated_history"
    assert blocked["verification_results"] == []
    assert events, "the detection left no audit event"
    assert events[0][0] == EVENT_LINEAGE_FOREIGN, events


def test_git_that_cannot_answer_is_not_a_lineage_break(tmp_path):
    """基线 ref 根本不在仓库里 → **不知道**，不是"起点错了"。"""
    repo = _make_repo(tmp_path)
    head = _commit(repo, "first", "a.py", "print(1)\n")

    diagnosis = diagnose_lineage(repo, head, head)

    assert diagnosis["kind"] == "git_unavailable", diagnosis


# ---------------------------------------------------------------------------
# T7 —— 血统错误不被吞掉
# ---------------------------------------------------------------------------


def test_the_lineage_error_is_not_swallowed_by_the_generic_handler(tmp_path):
    """D1：``UnrelatedHistoryError`` 豁免于通用 except → 走诊断/自愈/上报。

    负控：把它放回通用 ``except Exception``，这条必然变红（不再抛
    ``LineageUnrepairableError``，而是记一条 warning 就走）。
    """
    repo = _make_repo(tmp_path)
    good = _commit(repo, "good", "a.py", "print(1)\n")
    head = _git(repo, "rev-parse", "HEAD").strip()
    orphan = _orphan_commit(repo)
    _publish_origin_main(repo, good)

    plan_dir = tmp_path / "plan"
    plan_dir.mkdir()
    # 账本里只有一条异血统的记录 → 找不回同血统的基线 → 修不好。
    record_round_scope(
        plan_dir, 1, instance=1, head_sha=orphan, lineage=LINEAGE_VERIFIED,
    )

    agent = _agent(repo, plan_dir)
    events = []
    agent._safe_log_freshness_event = (
        lambda vp_id, event_type, data: events.append((event_type, data))
    )

    with pytest.raises(LineageUnrepairableError) as raised:
        agent._record_round_scope(2, 2)

    assert raised.value.blocked_report["overall_status"] == "BLOCKED"
    kinds = [event for event, _ in events]
    assert EVENT_LINEAGE_FOREIGN in kinds, kinds
    assert EVENT_LINEAGE_UNREPAIRABLE in kinds, kinds


def test_a_repaired_lineage_leaves_an_audit_trail(tmp_path):
    """自愈成功 → 写一条 ``round_scope_lineage_repaired`` 事件。"""
    repo = _make_repo(tmp_path)
    good = _commit(repo, "good", "a.py", "print(1)\n")
    head = _git(repo, "rev-parse", "HEAD").strip()
    orphan = _orphan_commit(repo)
    _publish_origin_main(repo, good)

    plan_dir = tmp_path / "plan"
    plan_dir.mkdir()
    record_round_scope(
        plan_dir, 1, instance=1, head_sha=good, lineage=LINEAGE_VERIFIED,
    )
    record_round_scope(
        plan_dir, 3, instance=3, head_sha=head, prev_head_sha=orphan,
        lineage=LINEAGE_VERIFIED,
    )

    agent = _agent(repo, plan_dir)
    events = []
    agent._safe_log_freshness_event = (
        lambda vp_id, event_type, data: events.append((event_type, data))
    )

    agent._record_round_scope(3, 3)

    kinds = [event for event, _ in events]
    assert EVENT_LINEAGE_REPAIRED in kinds, kinds
    instances = load_round_instances(plan_dir)
    assert instances[3]["prev_head_sha"] == good, instances[3]


# ---------------------------------------------------------------------------
# 词表：状态值不是自由字符串
# ---------------------------------------------------------------------------


def test_the_lineage_vocabulary_is_a_closed_set():
    """``lineage`` 的取值只有三个 —— 按状态值判定，不按字符串判定。"""
    assert LINEAGE_STATUSES == ("verified", "unverified", "foreign")
    assert LINEAGE_VERIFIED == "verified"
    assert LINEAGE_UNVERIFIED == "unverified"
    assert LINEAGE_FOREIGN == "foreign"


def test_git_unavailable_is_not_unrelated_history():
    """"git 问不出来"与"知道是错的"**不混同**。"""
    assert not issubclass(GitUnavailableError, UnrelatedHistoryError)
    assert REASON_UNRELATED_HISTORY != "git_unavailable"
