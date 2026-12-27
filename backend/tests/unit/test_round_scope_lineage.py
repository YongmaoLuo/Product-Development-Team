"""T8 / T9：账本里的血统 —— 迁移不搬异血统的基线，绑定时批量标出异血统。

背景
----
轮次账本 (``plans/<id>/verification_round_scope.json``) **跟着 plan 目录
走**，而 worktree 可以换。换仓之后账本里的 ``head_sha`` 可能属于**另一条
血统**（别的仓库，或别的历史）。

两个地方会把这样的基线钉死：

* **迁移**（v1 → v2）—— v1 按轮次号记基线，而轮次号不是身份，搬家之后
  同号轮次会查到旧记录；那条记录里的基线于是是另一条血统的 commit。
* **"已带基线就保留"** —— 一次重写把那份基线永久留下。

这个文件钉住：

1. **T8** —— 迁移**不搬**异血统的基线；那个实例标成 ``foreign``。
2. **T9** —— 绑定 worktree 时批量标记：12 对异血统的实例全部标出来，
   其余实例不受影响。
3. 账本记录**带着血统状态**，而只有 ``verified`` 的基线被"幂等保留"。
"""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

BACKEND_DIR = Path(__file__).resolve().parents[2]
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))

from verification_lineage import (  # noqa: E402
    LINEAGE_FOREIGN,
    LINEAGE_UNVERIFIED,
    LINEAGE_VERIFIED,
    backfill_lineage_status,
)
from verification_round_scope import (  # noqa: E402
    SCOPE_FILE_NAME,
    load_round_instances,
    record_round_scope,
)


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


def _orphan_commit(repo: Path, branch: str) -> str:
    _git(repo, "checkout", "--orphan", branch)
    _git(repo, "rm", "-rf", "--ignore-unmatch", ".")
    sha = _commit(repo, f"orphan {branch}", f"{branch}.py", "orphan\n")
    _git(repo, "checkout", "main")
    return sha


def _write_legacy_ledger(plan_dir: Path, rounds) -> None:
    """Write a v1 ledger: one record per ROUND NUMBER."""
    plan_dir.mkdir(parents=True, exist_ok=True)
    (plan_dir / SCOPE_FILE_NAME).write_text(
        json.dumps({"version": 1, "rounds": rounds}, indent=2),
        encoding="utf-8",
    )


# ---------------------------------------------------------------------------
# T8 —— 迁移不搬异血统的基线
# ---------------------------------------------------------------------------


def test_the_migration_does_not_carry_a_foreign_baseline(tmp_path):
    """v1 账本里的基线在异血统上 → 迁移后**不搬**，实例标 ``foreign``。"""
    repo = _make_repo(tmp_path)
    head = _commit(repo, "first", "a.py", "print(1)\n")
    orphan = _orphan_commit(repo, "other")

    plan_dir = tmp_path / "plan"
    _write_legacy_ledger(
        plan_dir,
        {
            "1": {"round": 1, "head_sha": head, "prev_head_sha": orphan},
            "2": {"round": 2, "head_sha": head, "prev_head_sha": head},
        },
    )

    instances = load_round_instances(plan_dir, repo_root=repo)

    foreign = instances[1]
    assert foreign["lineage"] == LINEAGE_FOREIGN, foreign
    assert "prev_head_sha" not in foreign, (
        f"the foreign baseline was carried across: {foreign!r}"
    )
    # 同血统的那一条照搬。
    assert instances[2]["lineage"] == LINEAGE_VERIFIED, instances[2]
    assert instances[2]["prev_head_sha"] == head, instances[2]


def test_the_migration_without_a_repository_keeps_the_baseline_unverified(
    tmp_path,
):
    """问不了血统（没有仓库可问）→ 基线照搬，状态是**未验证**。

    "不知道"不等于"异血统"：把不知道说成知道是错的，就是一次误报。
    """
    plan_dir = tmp_path / "plan"
    _write_legacy_ledger(
        plan_dir,
        {"1": {"round": 1, "head_sha": "sha-1", "prev_head_sha": "sha-0"}},
    )

    instances = load_round_instances(plan_dir)

    assert instances[1]["lineage"] == LINEAGE_UNVERIFIED, instances[1]
    assert instances[1]["prev_head_sha"] == "sha-0", instances[1]


# ---------------------------------------------------------------------------
# T9 —— 绑定时批量标记
# ---------------------------------------------------------------------------


def test_binding_marks_every_foreign_instance_and_leaves_the_rest(tmp_path):
    """12 对异血统的实例全部标 ``foreign``；同血统的那些不受影响。"""
    repo = _make_repo(tmp_path)
    head = _commit(repo, "first", "a.py", "print(1)\n")

    plan_dir = tmp_path / "plan"
    plan_dir.mkdir()

    foreign_heads = []
    for index in range(12):
        orphan = _orphan_commit(repo, f"other-{index}")
        foreign_heads.append(orphan)
        record_round_scope(
            plan_dir, index + 1, instance=index + 1, head_sha=orphan,
            lineage=LINEAGE_VERIFIED,
        )
    # 三条同血统的记录：不该被标。
    for index in range(3):
        record_round_scope(
            plan_dir, 100 + index, instance=100 + index, head_sha=head,
            lineage=LINEAGE_VERIFIED,
        )

    summary = backfill_lineage_status(plan_dir, repo)

    assert sorted(summary["marked_foreign"]) == list(range(1, 13)), summary
    assert summary["already_foreign"] == [], summary
    assert summary["inspected"] == 15, summary

    instances = load_round_instances(plan_dir)
    for index in range(1, 13):
        assert instances[index]["lineage"] == LINEAGE_FOREIGN, instances[index]
    for index in range(100, 103):
        assert instances[index]["lineage"] == LINEAGE_VERIFIED, instances[index]


def test_a_foreign_instance_is_no_longer_a_baseline_source(tmp_path):
    """标成 foreign 的实例**不得**再作基线来源。"""
    repo = _make_repo(tmp_path)
    head = _commit(repo, "first", "a.py", "print(1)\n")
    orphan = _orphan_commit(repo, "other")

    plan_dir = tmp_path / "plan"
    plan_dir.mkdir()
    record_round_scope(
        plan_dir, 1, instance=1, head_sha=orphan, lineage=LINEAGE_VERIFIED,
    )
    backfill_lineage_status(plan_dir, repo)

    # 本轮不给基线 → 基线不能落到那条异血统的记录上。
    record_round_scope(plan_dir, 2, instance=2, head_sha=head)

    scope = load_round_instances(plan_dir)[2]
    assert scope.get("prev_head_sha") != orphan, scope


def test_the_backfill_leaves_the_ledger_alone_when_git_cannot_answer(tmp_path):
    """问不出来 → **不动**账本：说不出来不等于判成了异血统。"""
    plan_dir = tmp_path / "plan"
    plan_dir.mkdir()
    record_round_scope(
        plan_dir, 1, instance=1, head_sha="sha-1", lineage=LINEAGE_VERIFIED,
    )

    plain = tmp_path / "not-a-repo"
    plain.mkdir()
    summary = backfill_lineage_status(plan_dir, plain)

    assert summary["git_unavailable"] is True, summary
    assert summary["marked_foreign"] == [], summary
    instances = load_round_instances(plan_dir)
    assert instances[1]["lineage"] == LINEAGE_VERIFIED, instances[1]


# ---------------------------------------------------------------------------
# 账本记录带着血统状态
# ---------------------------------------------------------------------------


def test_the_record_carries_the_lineage_status(tmp_path):
    """每条记录都带着血统状态 —— 读的人不必猜。"""
    plan_dir = tmp_path / "plan"
    plan_dir.mkdir()

    record_round_scope(
        plan_dir, 1, head_sha="sha-1", prev_head_sha="sha-0",
        lineage=LINEAGE_VERIFIED,
    )

    document = json.loads(
        (plan_dir / SCOPE_FILE_NAME).read_text(encoding="utf-8")
    )
    assert document["instances"]["1"]["lineage"] == LINEAGE_VERIFIED, document
    assert document["rounds"]["1"]["lineage"] == LINEAGE_VERIFIED, document


def test_only_a_verified_baseline_survives_a_rewrite(tmp_path):
    """幂等保留只对 ``verified`` 生效 —— 别的基线会被重写掉。"""
    plan_dir = tmp_path / "plan"
    plan_dir.mkdir()

    record_round_scope(
        plan_dir, 1, head_sha="sha-1", prev_head_sha="verified-base",
        lineage=LINEAGE_VERIFIED,
    )
    record_round_scope(plan_dir, 1, head_sha="sha-1")
    assert (
        load_round_instances(plan_dir)[1]["prev_head_sha"] == "verified-base"
    )

    record_round_scope(
        plan_dir, 2, head_sha="sha-2", prev_head_sha="unchecked-base",
        lineage=LINEAGE_UNVERIFIED,
    )
    record_round_scope(plan_dir, 2, head_sha="sha-2")
    assert (
        load_round_instances(plan_dir)[2].get("prev_head_sha")
        != "unchecked-base"
    )


# ---------------------------------------------------------------------------
# 候选实例在另一条血统上 → 不复用，**带证据**
# ---------------------------------------------------------------------------


def _executor(repo: Path, plan_dir: Path, events: list):
    from verification_executor import VerificationExecutor

    return VerificationExecutor(
        verification_plan={"vps": []},
        plan_id="plan-lineage",
        plan_dir=plan_dir,
        sub_agent_runner=None,
        verif_repo=None,
        round_no=2,
        round_instance=2,
        project_dir=repo,
        event_logger=lambda vp_id, event_type, data: events.append(
            (event_type, data)
        ),
    )


def test_a_candidate_on_another_lineage_is_not_reused_and_says_why(tmp_path):
    """候选实例在异血统上 → 不复用，理由是"异血统"，不是"没有基线"。"""
    from verification_executor import REUSE_REASON_LINEAGE_UNRELATED

    repo = _make_repo(tmp_path)
    head = _commit(repo, "first", "a.py", "print(1)\n")
    orphan = _orphan_commit(repo, "other")

    plan_dir = tmp_path / "plan"
    plan_dir.mkdir()
    record_round_scope(
        plan_dir, 1, instance=1, head_sha=orphan, lineage=LINEAGE_VERIFIED,
    )
    record_round_scope(
        plan_dir, 2, instance=2, head_sha=head, lineage=LINEAGE_VERIFIED,
    )

    events: list = []
    ex = _executor(repo, plan_dir, events)

    records = ex._reuse_instance_records()
    scope = ex._candidate_change_set(1, 2, records)

    assert scope is None, "the candidate was judged against another tree"
    evidence = ex._candidate_lineage_evidence(1)
    assert evidence is not None, "the untrustworthy candidate left no evidence"
    assert evidence["prev_head_sha"] == orphan, evidence
    assert evidence["head_sha"] == head, evidence
    kinds = [event for event, _ in events]
    assert "round_scope_lineage_foreign" in kinds, kinds

    decision = ex._reuse_decision(
        "VP-1", current=2, candidates=[1], current_bucket={}, reused=set(),
    )
    assert decision[0] == "rerun", decision
    assert decision[1] == REUSE_REASON_LINEAGE_UNRELATED, decision


def test_a_candidate_on_the_same_lineage_is_still_reused(tmp_path):
    """同血统的候选不受影响 —— 复用照旧（这是这套改动的目的）。"""
    repo = _make_repo(tmp_path)
    head = _commit(repo, "first", "a.py", "print(1)\n")

    plan_dir = tmp_path / "plan"
    plan_dir.mkdir()
    record_round_scope(
        plan_dir, 1, instance=1, head_sha=head, lineage=LINEAGE_VERIFIED,
    )
    record_round_scope(
        plan_dir, 2, instance=2, head_sha=head, lineage=LINEAGE_VERIFIED,
    )

    events: list = []
    ex = _executor(repo, plan_dir, events)

    records = ex._reuse_instance_records()
    scope = ex._candidate_change_set(1, 2, records)

    assert scope is not None, "a same-lineage candidate was refused"
    changed, shared_hit = scope
    assert isinstance(changed, tuple)
    assert shared_hit is False
