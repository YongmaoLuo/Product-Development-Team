"""收尾阶段不再合并上游：它核验基准是不是已经对齐。

Why this file exists
--------------------
2026-12-01（基准对齐归验证、收尾只交付不合并）：事故的形状是 —— 验证
在分支树 A 上全绿，上游是在**收尾阶段**才合进去的，交付出去的树 B 从来
没有被验证过。

所以合入上游这件事搬到了**验证收口**（那里合完会重新验证一遍），收尾
阶段只负责**核验**「基准已经对齐」这一事实：它执行 ``git fetch origin``
与 ``git merge-base --is-ancestor origin/main HEAD``，**一条 ``git merge``
都不跑**。

对齐了 → 判 PASS（证据里写着「基准对齐已在验证收口完成，收尾阶段不合并」
与两个 sha）；没对齐 → 判 FAIL（证据里写着落后/领先多少），这一轮
**到此为止**：后面那条 squash / commit / push / PR 一项都不许跑。

What is real and what is injected
---------------------------------
Real: temporary git repositories with a real ``origin`` remote, the real
``CommandRunner``, the real judge, the real orchestrator, and the real
manifest/evidence writers.

Injected: nothing in the cases below — the alignment check runs real git
commands against a real repository, and a spy around ``subprocess.run``
records every argv so that "no ``git merge`` ran" is a fact, not a claim.

The cases
---------
* ``test_an_aligned_base_passes_and_nothing_is_merged`` — the happy
  path: the item PASSes, HEAD is untouched, no merge commit appears.
* ``test_a_branch_behind_the_base_fails_and_nothing_is_merged`` — the
  item FAILs, HEAD is untouched, the upstream content is **not** in the
  tree.
* ``test_the_items_after_the_merge_item_do_not_run`` — the stage stops
  there: the later item never ran (its tag was never created).
* ``test_a_conflicting_worktree_is_left_untouched`` — the merge is never
  attempted, so no conflict, no ``MERGE_HEAD``, no ``abort``.
* ``test_a_non_merge_failure_never_consults_the_resolver`` and
  ``test_declared_squash_item_keeps_its_porcelain_exemption`` — everything
  that was not the upstream merge keeps its old semantics.
"""

from __future__ import annotations

import json
import os
import subprocess
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Tuple

import pytest

from postprocess import progress as progress_module
from postprocess.conflict_resolve import (
    MergeConflictResolver,
    pending_merge,
    unmerged_paths,
)
from postprocess.executor import CommandRunner, product_diff_guard
from postprocess.orchestrator import PostProcessOrchestrator
from postprocess.spec import freeze, load_spec
from tests.fixtures.postprocess.builders import FakeNotifier


#: This file writes real repositories and real plan artifacts.
pytestmark = pytest.mark.integration


PLAN_ID = "p1"

MERGE_ARGV: List[str] = ["git", "merge", "origin/main"]

MODULE_BASE = "def alpha():\n    return 1\n"
MODULE_LOCAL = "def alpha():\n    return 10\n"
MODULE_UPSTREAM = "def alpha():\n    return 100\n"
MODULE_RESOLVED = "def alpha():\n    return 110\n"

OTHER_BASE = "def beta():\n    return 2\n"
OTHER_LOCAL = "def beta():\n    return 20\n"
OTHER_UPSTREAM = "def beta():\n    return 200\n"
OTHER_RESOLVED = "def beta():\n    return 220\n"

RESOLUTIONS = {
    "backend/module.py": MODULE_RESOLVED,
    "backend/other.py": OTHER_RESOLVED,
}


# ---------------------------------------------------------------------------
# The environment
# ---------------------------------------------------------------------------


@pytest.fixture
def plans_root(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """An isolated plans root — progress and reports land here."""
    root = tmp_path / "plans"
    root.mkdir()
    monkeypatch.setenv("PDT_PLANS_DIR", str(root))
    monkeypatch.setattr(progress_module, "PLANS_DIR", root)
    return root


@pytest.fixture
def plan_dir(plans_root: Path) -> Path:
    """The plan's own directory — where the requirement book lives."""
    directory = plans_root / PLAN_ID
    directory.mkdir()
    return directory


def merge_item() -> Dict[str, Any]:
    """The requirement-book entry the production book declares."""
    return {
        "id": "merge-origin-main",
        "action": "把最新 origin/main 合入工作分支",
        "command": list(MERGE_ARGV),
        "acceptance_predicate": {"kind": "exit_code", "equals": 0},
        "evidence_requirement": {"kind": "exit_code"},
        "external": True,
        "target": "origin/main",
        "required": True,
        "wait": {"type": "none"},
    }


def tag_item(item_id: str = "later-item") -> Dict[str, Any]:
    """A second entry — one that leaves a fact behind when it runs."""
    return {
        "id": item_id,
        "action": "打一个标签（跑过的证据）",
        "command": ["git", "tag", "later-item-ran"],
        "acceptance_predicate": {"kind": "exit_code", "equals": 0},
        "evidence_requirement": {"kind": "exit_code"},
        "external": False,
        "target": "HEAD",
        "required": True,
        "wait": {"type": "none"},
    }


def write_book(plan_dir: Path, items: Sequence[Dict[str, Any]]) -> None:
    """Write the requirement book of one plan."""
    (plan_dir / "postprocess.json").write_text(
        json.dumps({"items": [dict(item) for item in items]}, ensure_ascii=False),
        encoding="utf-8",
    )


def _entry(report: Dict[str, Any], item_id: str) -> Dict[str, Any]:
    """One item's entry in the terminal report."""
    return next(entry for entry in report["items"] if entry["id"] == item_id)


# ---------------------------------------------------------------------------
# Git fixtures
# ---------------------------------------------------------------------------


def _git_env() -> Dict[str, str]:
    """An environment where no git command can open an editor."""
    environment = dict(os.environ)
    environment["GIT_MERGE_AUTOEDIT"] = "no"
    environment["GIT_EDITOR"] = "true"
    return environment


def _git(
    repo: Path,
    *args: str,
    check: bool = True,
) -> subprocess.CompletedProcess[str]:
    """Run one git command in ``repo``."""
    return subprocess.run(
        ["git", "-C", str(repo), *args],
        check=check,
        capture_output=True,
        text=True,
        env=_git_env(),
    )


def _git_out(repo: Path, *args: str) -> str:
    """One git command's stripped stdout."""
    return _git(repo, *args).stdout.strip()


def _init_repo(path: Path, initial_branch: str = "main") -> None:
    """A scratch repository with a local committing identity."""
    path.mkdir(parents=True, exist_ok=True)
    subprocess.run(
        ["git", "init", "--quiet", "-b", initial_branch, str(path)],
        check=True,
        capture_output=True,
        text=True,
    )
    for key, value in (
        ("user.email", "gate@example.invalid"),
        ("user.name", "gate"),
        ("commit.gpgsign", "false"),
    ):
        _git(path, "config", key, value)


def _write(repo: Path, relative: str, text: str) -> None:
    """Write one tracked file."""
    path = repo / relative
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")


def _commit(repo: Path, relative: str, text: str, message: str) -> str:
    """Write, stage and commit one file; return the new HEAD."""
    _write(repo, relative, text)
    _git(repo, "add", "--", relative)
    _git(repo, "commit", "--quiet", "-m", message)
    return _git_out(repo, "rev-parse", "HEAD")


def _remote_repo(tmp_path: Path) -> Path:
    """A bare remote with one commit on ``main``."""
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
    _write(seed, "backend/module.py", MODULE_BASE)
    _write(seed, "backend/other.py", OTHER_BASE)
    _git(seed, "add", "--", "backend/module.py", "backend/other.py")
    _git(seed, "commit", "--quiet", "-m", "base")
    _git(seed, "remote", "add", "origin", str(remote))
    _git(seed, "push", "--quiet", "origin", "main")
    return remote


def _clone(tmp_path: Path, remote: Path, name: str) -> Path:
    """A clone of ``remote`` with a local committing identity."""
    work = tmp_path / name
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
    return work


def aligned_worktree(tmp_path: Path) -> Path:
    """A clone whose ``origin/main`` is already in its history.

    The branch is one commit **ahead** of the base — the base is an
    ancestor of ``HEAD``, which is exactly what "aligned" means.
    """
    remote = _remote_repo(tmp_path)
    work = _clone(tmp_path, remote, "work")
    _commit(work, "backend/local.py", "LOCAL = 1\n", "local work")
    _git(work, "fetch", "--quiet", "origin")
    return work


def behind_worktree(tmp_path: Path) -> Path:
    """A clone whose ``origin/main`` moved ahead of it (no conflict)."""
    remote = _remote_repo(tmp_path)
    work = _clone(tmp_path, remote, "work")
    _commit(work, "backend/local.py", "LOCAL = 1\n", "local work")

    upstream = _clone(tmp_path, remote, "upstream")
    _commit(upstream, "backend/upstream.py", "UPSTREAM = 1\n", "upstream")
    _git(upstream, "push", "--quiet", "origin", "main")

    _git(work, "fetch", "--quiet", "origin")
    return work


def conflicting_worktree(tmp_path: Path) -> Path:
    """A clone whose ``origin/main`` conflicts with its local HEAD.

    Two files are changed on both sides, so a merge would leave two
    conflict blocks behind.
    """
    remote = _remote_repo(tmp_path)
    work = _clone(tmp_path, remote, "work")
    _commit(work, "backend/module.py", MODULE_LOCAL, "local module")
    _commit(work, "backend/other.py", OTHER_LOCAL, "local other")

    upstream = _clone(tmp_path, remote, "upstream")
    _commit(upstream, "backend/module.py", MODULE_UPSTREAM, "upstream module")
    _commit(upstream, "backend/other.py", OTHER_UPSTREAM, "upstream other")
    _git(upstream, "push", "--quiet", "origin", "main")

    _git(work, "fetch", "--quiet", "origin")
    return work


def simple_repo(tmp_path: Path) -> Path:
    """A one-commit repository, for cases that never merge anything."""
    repo = tmp_path / "repo"
    _init_repo(repo)
    _commit(repo, "backend/module.py", MODULE_BASE, "base")
    return repo


# ---------------------------------------------------------------------------
# The executor, with a spy on every command it runs
# ---------------------------------------------------------------------------


def _spy_run(recorded: List[List[str]]):
    """A ``subprocess.run`` that records every argv and really runs it."""

    def _run(argv: Any, **kwargs: Any) -> Any:
        recorded.append(list(argv))
        return subprocess.run(argv, **kwargs)

    return _run


def _runner(
    plan_dir: Path,
    workspace: Path,
    recorded: Optional[List[List[str]]] = None,
) -> CommandRunner:
    """The real executor over the real repository."""
    frozen = freeze(load_spec(plan_dir))
    run = _spy_run(recorded) if recorded is not None else subprocess.run
    return CommandRunner(frozen, workspace=workspace, run=run)


def _orchestrator(plan_dir: Path, executor: CommandRunner) -> PostProcessOrchestrator:
    """The real orchestrator — real judge, real progress/report writers."""
    return PostProcessOrchestrator(
        PLAN_ID,
        plan_dir=plan_dir,
        executor=executor,
        sink=FakeNotifier(),
    )


def _merges_run(recorded: List[List[str]]) -> List[List[str]]:
    """Every recorded argv that is a ``git merge``."""
    return [
        argv
        for argv in recorded
        if len(argv) >= 2 and argv[0] == "git" and argv[1] == "merge"
    ]


# ---------------------------------------------------------------------------
# The happy path — the base is already aligned
# ---------------------------------------------------------------------------


def test_an_aligned_base_passes_and_nothing_is_merged(
    tmp_path: Path, plan_dir: Path
) -> None:
    """基准已对齐 → 判 PASS，而且**一条 ``git merge`` 都没跑**。"""
    work = aligned_worktree(tmp_path)
    head_before = _git_out(work, "rev-parse", "HEAD")
    upstream = _git_out(work, "rev-parse", "origin/main")
    write_book(plan_dir, [merge_item()])

    recorded: List[List[str]] = []
    report = _orchestrator(plan_dir, _runner(plan_dir, work, recorded)).start()

    entry = _entry(report, "merge-origin-main")
    assert report["terminal_status"] == "completed", report
    assert entry["verdict"] == "PASS", entry
    assert "基准对齐已在验证收口完成，收尾阶段不合并" in entry["evidence_excerpt"], (
        entry["evidence_excerpt"]
    )
    assert f"HEAD={head_before}" in entry["evidence_excerpt"], (
        entry["evidence_excerpt"]
    )
    assert f"origin/main={upstream}" in entry["evidence_excerpt"], (
        entry["evidence_excerpt"]
    )

    # 没有合并：HEAD 没动，历史上没有合并提交，命令记录里没有 git merge
    assert _git_out(work, "rev-parse", "HEAD") == head_before, "HEAD moved"
    # 「sha + 一个父」= 不是合并提交（合并提交有两个父）
    parents = _git_out(work, "rev-list", "--parents", "-n", "1", "HEAD").split()
    assert len(parents) == 2, parents
    assert _merges_run(recorded) == [], recorded


# ---------------------------------------------------------------------------
# The negative control — the branch is behind the base
# ---------------------------------------------------------------------------


def test_a_branch_behind_the_base_fails_and_nothing_is_merged(
    tmp_path: Path, plan_dir: Path
) -> None:
    """落后上游 → 判 FAIL，而且收尾阶段**不替它合**。"""
    work = behind_worktree(tmp_path)
    head_before = _git_out(work, "rev-parse", "HEAD")
    write_book(plan_dir, [merge_item()])

    recorded: List[List[str]] = []
    report = _orchestrator(plan_dir, _runner(plan_dir, work, recorded)).start()

    entry = _entry(report, "merge-origin-main")
    assert report["terminal_status"] == "postprocess_failed", report
    assert entry["verdict"] == "FAIL", entry
    assert "分支落后 origin/main" in entry["evidence_excerpt"], (
        entry["evidence_excerpt"]
    )
    assert "基准对齐属于验证收口，请重跑验证" in entry["evidence_excerpt"], (
        entry["evidence_excerpt"]
    )

    # 什么都没合进来
    assert _git_out(work, "rev-parse", "HEAD") == head_before, "HEAD moved"
    assert not (work / "backend" / "upstream.py").exists(), (
        "the upstream content must not be in the tree"
    )
    assert _merges_run(recorded) == [], recorded


# ---------------------------------------------------------------------------
# The stage stops there — the later items do not run
# ---------------------------------------------------------------------------


def test_the_items_after_the_merge_item_do_not_run(
    tmp_path: Path, plan_dir: Path
) -> None:
    """基准没对齐 → 后面那条 squash / commit / push / PR 一项都不许跑。"""
    work = behind_worktree(tmp_path)
    write_book(plan_dir, [merge_item(), tag_item()])

    recorded: List[List[str]] = []
    report = _orchestrator(plan_dir, _runner(plan_dir, work, recorded)).start()

    assert report["terminal_status"] == "postprocess_failed", report
    assert _entry(report, "merge-origin-main")["verdict"] == "FAIL"

    later = _entry(report, "later-item")
    assert later["verdict"] == "WAITING", later

    # 那一条命令真的没有跑过（标签不存在）
    tags = _git(work, "tag", "--list", check=False).stdout.strip()
    assert tags == "", tags
    assert not any(
        argv[:2] == ["git", "tag"] for argv in recorded
    ), recorded


# ---------------------------------------------------------------------------
# A conflict is never met — the merge is never attempted
# ---------------------------------------------------------------------------


def test_a_conflicting_worktree_is_left_untouched(
    tmp_path: Path, plan_dir: Path
) -> None:
    """会冲突的树也一样：没有合并，就没有冲突，也没有残局。"""
    work = conflicting_worktree(tmp_path)
    head_before = _git_out(work, "rev-parse", "HEAD")
    module_before = (work / "backend/module.py").read_text(encoding="utf-8")
    write_book(plan_dir, [merge_item()])

    recorded: List[List[str]] = []
    report = _orchestrator(plan_dir, _runner(plan_dir, work, recorded)).start()

    entry = _entry(report, "merge-origin-main")
    assert report["terminal_status"] == "postprocess_failed", report
    assert entry["verdict"] == "FAIL", entry

    assert not pending_merge(subprocess.run, work), "MERGE_HEAD must be absent"
    assert unmerged_paths(subprocess.run, work) == []
    assert _git_out(work, "rev-parse", "HEAD") == head_before, "HEAD moved"
    assert (
        work / "backend/module.py"
    ).read_text(encoding="utf-8") == module_before, "the file was touched"
    assert _merges_run(recorded) == [], recorded


# ---------------------------------------------------------------------------
# Negative control: everything else keeps its old semantics
# ---------------------------------------------------------------------------


class ExplodingResolver:
    """A resolver that must never be consulted, and records it if it is."""

    def __init__(self) -> None:
        self.calls = 0

    def resolve(self, **_: Any) -> Any:
        """Fail the case loudly if the runner ever reaches this."""
        self.calls += 1
        raise AssertionError("the resolver must not run for this item")


def test_a_non_merge_failure_never_consults_the_resolver(tmp_path: Path) -> None:
    """A failing command that is not the upstream merge is left alone."""
    repo = simple_repo(tmp_path)
    item = merge_item()
    item["id"] = "probe"
    item["command"] = ["git", "rev-parse", "--verify", "refs/heads/missing"]
    item["target"] = "HEAD"
    resolver = ExplodingResolver()

    runner = CommandRunner(
        {"items": [dict(item)]},
        workspace=repo,
        conflict_resolver=resolver,
    )
    evidence, audit = runner.run_item(item)

    assert resolver.calls == 0, "a non-merge item must not reach the resolver"
    assert evidence.exit_code != 0, evidence
    assert audit.command == item["command"], audit


def test_declared_squash_item_keeps_its_porcelain_exemption(
    tmp_path: Path,
) -> None:
    """``git reset --soft origin/main`` still skips the porcelain check.

    The command is run for real: the second commit's content is unchanged
    by ``reset --soft``, so the product-code hash check still holds while
    the index/porcelain check must be exempted — exactly the old semantics.
    """
    repo = simple_repo(tmp_path)
    first = _git_out(repo, "rev-parse", "HEAD")
    _commit(repo, "backend/module.py", "def alpha():\n    return 2\n", "second")
    _git(repo, "update-ref", "refs/heads/origin/main", first)

    item = {
        "id": "squash",
        "action": "squash",
        "command": ["git", "reset", "--soft", "origin/main"],
        "target": "origin/main",
        "acceptance_predicate": {"kind": "exit_code"},
        "evidence_requirement": {"kind": "exit_code"},
        "external": True,
        "required": True,
        "wait": {"type": "none"},
    }

    # No exception: porcelain changed (staged diff), but that is exactly what
    # this item does; the hash check sees unchanged file contents.
    with product_diff_guard(item, repo=repo):
        subprocess.run(
            ["git", "-C", str(repo), "reset", "--soft", "origin/main"],
            check=True,
            capture_output=True,
            text=True,
            env=_git_env(),
        )

    assert _git_out(repo, "status", "--porcelain"), (
        "the scenario must leave a porcelain change, or the exemption is "
        "not being exercised"
    )
    assert (repo / "backend/module.py").read_text(encoding="utf-8") == (
        "def alpha():\n    return 2\n"
    )


def test_default_agent_factory_passes_no_stdlib_logger(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The agent must not get a stdlib logger (it calls logger.info(data=))."""
    import logging
    import coding_tool
    from postprocess import conflict_resolve
    captured: Dict[str, Any] = {}

    def fake_create_coding_tool(**kwargs: Any) -> Any:
        captured.update(kwargs)
        return object()

    monkeypatch.setattr(coding_tool, "create_coding_tool", fake_create_coding_tool)
    conflict_resolve._default_agent_factory(tmp_path)
    assert not isinstance(captured.get("logger"), logging.Logger), captured
