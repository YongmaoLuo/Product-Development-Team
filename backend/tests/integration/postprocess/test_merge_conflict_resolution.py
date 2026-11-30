"""The finishing stage resolves a real upstream-merge conflict by itself.

Why this file exists
--------------------
A plan's ``git merge origin/main`` step can stop on a genuine content
conflict.  The first attempt fails, and without a resolution the stage is
stuck for two reasons: the report says ``postprocess_failed``, and — worse —
the working tree is left with ``MERGE_HEAD`` set, so every later resume
re-runs a merge git refuses.  The stage is therefore supposed to resolve the
conflict the way an agent would, under a written-down scope, and to believe
none of it until git agrees.

What is real and what is injected
---------------------------------
Real: temporary git repositories with a real ``origin`` remote, a real
two-sided conflict, the real ``CommandRunner``, the real judge, the real
orchestrator, and the real manifest/evidence writers.

Injected: the resolution **agent** (a fake coding tool that either edits the
conflicted files and finishes the merge, or does nothing) and the
notification sink.  A model call is not what these cases are about; the
hand-off, the machine checks and the rollback are.

The cases
---------
* ``test_conflict_is_resolved_and_the_merge_commit_verified`` — the happy
  path: item PASS, ``MERGE_HEAD`` gone, HEAD is the merge commit, manifest on
  disk.
* ``test_agent_that_does_nothing_fails_and_the_worktree_is_aborted`` — the
  first negative control: FAIL, and the pre-merge tree is back.
* ``test_resume_aborts_a_stale_merge_before_running`` — the second negative
  control: a killed run's ``MERGE_HEAD`` is aborted first, and the audit is
  in this round's evidence.
* ``test_a_commit_that_is_not_a_merge_does_not_pass`` — the verification is
  not satisfied by "the agent said it committed".
* ``test_attempt_limit_can_be_raised_for_one_run`` — attempts are bounded and
  the bound is configurable.
* ``test_a_non_merge_failure_never_consults_the_resolver`` and
  ``test_declared_squash_item_keeps_its_porcelain_exemption`` — the third
  negative control: everything that was not the upstream merge keeps its
  old semantics.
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


def conflicting_worktree(tmp_path: Path) -> Path:
    """A clone whose ``origin/main`` conflicts with its local HEAD.

    Two files are changed on both sides, so the manifest has two files and
    two conflict blocks — one per file.
    """
    remote = tmp_path / "remote.git"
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

    work = tmp_path / "work"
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
    _commit(work, "backend/module.py", MODULE_LOCAL, "local module")
    _commit(work, "backend/other.py", OTHER_LOCAL, "local other")

    upstream = tmp_path / "upstream"
    subprocess.run(
        ["git", "clone", "--quiet", "-b", "main", str(remote), str(upstream)],
        check=True,
        capture_output=True,
        text=True,
    )
    for key, value in (
        ("user.email", "gate@example.invalid"),
        ("user.name", "gate"),
        ("commit.gpgsign", "false"),
    ):
        _git(upstream, "config", key, value)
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
# The fake resolution agent
# ---------------------------------------------------------------------------


class FakeResolutionAgent:
    """A coding tool double: edits the files, stages them, commits the merge.

    ``resolve_after`` delays the edit by that many calls, so a case can
    watch the attempt limit without another fake.  ``act=False`` is the
    "agent returned without doing anything" negative control.
    """

    def __init__(
        self,
        workspace: Path,
        resolutions: Dict[str, str],
        *,
        act: bool = True,
        resolve_after: int = 1,
        commit_as: str = "merge",
    ) -> None:
        self.workspace = Path(workspace)
        self.resolutions = dict(resolutions)
        self.act = act
        self.resolve_after = resolve_after
        self.commit_as = commit_as
        self.calls: List[str] = []

    def query(self, prompt: str, *, timeout: Optional[int] = None, **_: Any) -> str:
        """Answer as the real tool would: do the work, then report."""
        self.calls.append(prompt)
        if not self.act or len(self.calls) < self.resolve_after:
            return "nothing done yet"
        if self.commit_as == "merge":
            for relative, text in self.resolutions.items():
                _write(self.workspace, relative, text)
            _git(
                self.workspace,
                "add",
                "--",
                *self.resolutions.keys(),
            )
            _git(self.workspace, "commit", "--no-edit")
        else:
            # The "agent committed, but not as a merge commit" shape: it
            # abandons the merge state and commits the edits itself.
            _git(self.workspace, "merge", "--abort", check=False)
            for relative, text in self.resolutions.items():
                _write(self.workspace, relative, text)
            _git(self.workspace, "add", "--", *self.resolutions.keys())
            # ``--allow-empty`` keeps a second attempt from failing for the
            # uninteresting reason "nothing to commit"; the shape under test
            # is the commit's parent count, not its diff.
            _git(
                self.workspace,
                "commit",
                "--quiet",
                "--allow-empty",
                "-m",
                "not a merge",
            )
        return "resolved the conflict"


class ExplodingResolver:
    """A resolver that must never be consulted, and records it if it is."""

    def __init__(self) -> None:
        self.calls = 0

    def resolve(self, **_: Any) -> Any:
        """Fail the case loudly if the runner ever reaches this."""
        self.calls += 1
        raise AssertionError("the resolver must not run for this item")


def _runner(
    plan_dir: Path,
    workspace: Path,
    agent: Optional[FakeResolutionAgent],
) -> CommandRunner:
    """The real executor over the real repository, with an injected agent."""
    frozen = freeze(load_spec(plan_dir))
    resolver = None
    if agent is not None:
        resolver = MergeConflictResolver(
            plan_id=PLAN_ID,
            plan_dir=plan_dir,
            agent_factory=lambda _workspace: agent,
        )
    return CommandRunner(
        frozen, workspace=workspace, conflict_resolver=resolver
    )


def _orchestrator(plan_dir: Path, executor: CommandRunner) -> PostProcessOrchestrator:
    """The real orchestrator — real judge, real progress/report writers."""
    return PostProcessOrchestrator(
        PLAN_ID,
        plan_dir=plan_dir,
        executor=executor,
        sink=FakeNotifier(),
    )


# ---------------------------------------------------------------------------
# The happy path
# ---------------------------------------------------------------------------


def test_conflict_is_resolved_and_the_merge_commit_verified(
    tmp_path: Path, plan_dir: Path
) -> None:
    """A real conflict is resolved; the item passes on git's own evidence."""
    work = conflicting_worktree(tmp_path)
    local_head = _git_out(work, "rev-parse", "HEAD")
    upstream = _git_out(work, "rev-parse", "origin/main")
    write_book(plan_dir, [merge_item()])

    agent = FakeResolutionAgent(work, RESOLUTIONS)
    report = _orchestrator(plan_dir, _runner(plan_dir, work, agent)).start()

    entry = _entry(report, "merge-origin-main")
    assert report["terminal_status"] == "completed", report
    assert entry["verdict"] == "PASS", entry
    assert "resolved=true" in entry["evidence_excerpt"], entry["evidence_excerpt"]
    assert "conflict manifest" in entry["evidence_excerpt"], entry["evidence_excerpt"]

    assert "git commit --no-edit" in agent.calls[0], (
        "the brief must tell the agent how to finish the merge"
    )
    assert "backend/module.py" in agent.calls[0]

    assert not pending_merge(subprocess.run, work), "MERGE_HEAD must be gone"
    assert unmerged_paths(subprocess.run, work) == []

    head = _git_out(work, "rev-parse", "HEAD")
    parents = _git_out(work, "rev-list", "--parents", "-n", "1", head).split()[1:]
    assert parents == [local_head, upstream], (
        "HEAD must be a new merge commit whose parents are the pre-merge "
        f"HEAD and origin/main; got {parents!r}"
    )

    artifacts = sorted(plan_dir.glob("postprocess_conflicts_*.json"))
    assert len(artifacts) == 1, artifacts
    document = json.loads(artifacts[0].read_text(encoding="utf-8"))
    assert document["total_files"] == 2, document
    assert document["total_hunks"] == 2, document
    assert document["resolution"]["resolved"] is True, document["resolution"]


# ---------------------------------------------------------------------------
# Negative control 1: the agent does nothing
# ---------------------------------------------------------------------------


def test_agent_that_does_nothing_fails_and_the_worktree_is_aborted(
    tmp_path: Path, plan_dir: Path
) -> None:
    """No resolution → FAIL, and the pre-merge working tree is restored."""
    work = conflicting_worktree(tmp_path)
    local_head = _git_out(work, "rev-parse", "HEAD")
    local_module = (work / "backend/module.py").read_text(encoding="utf-8")
    write_book(plan_dir, [merge_item()])

    agent = FakeResolutionAgent(work, RESOLUTIONS, act=False)
    report = _orchestrator(plan_dir, _runner(plan_dir, work, agent)).start()

    entry = _entry(report, "merge-origin-main")
    assert report["terminal_status"] == "postprocess_failed", report
    assert entry["verdict"] == "FAIL", entry
    assert "resolved=false" in entry["evidence_excerpt"], entry["evidence_excerpt"]
    assert "[postprocess] abort:" in entry["evidence_excerpt"], entry["evidence_excerpt"]

    artifacts = sorted(plan_dir.glob("postprocess_conflicts_*.json"))
    assert artifacts, "the failed attempt must leave its manifest on disk"
    document = json.loads(artifacts[0].read_text(encoding="utf-8"))
    assert document["resolution"]["resolved"] is False, document["resolution"]
    assert document["resolution"]["abort"]["ok"] is True, document["resolution"]
    assert document["resolution"]["verification"]["merge_head_absent"] is False

    assert not pending_merge(subprocess.run, work), (
        "the failed resolution must abort the merge — MERGE_HEAD left behind "
        "is what makes the resume entry point dead"
    )
    assert unmerged_paths(subprocess.run, work) == []
    assert _git_out(work, "rev-parse", "HEAD") == local_head, (
        "the working tree must be back at the pre-merge commit"
    )
    assert (
        work / "backend/module.py"
    ).read_text(encoding="utf-8") == local_module, (
        "the conflict markers must not be left in the restored file"
    )
    assert len(agent.calls) == 2, (
        "the first round and the retry round each dispatch one attempt: "
        f"{len(agent.calls)}"
    )


# ---------------------------------------------------------------------------
# Negative control 2: a killed run left MERGE_HEAD behind
# ---------------------------------------------------------------------------


def test_resume_aborts_a_stale_merge_before_running(
    tmp_path: Path, plan_dir: Path, caplog: pytest.LogCaptureFixture
) -> None:
    """Resume clears the leftover merge first, and the audit is evidence."""
    work = conflicting_worktree(tmp_path)

    # Simulate the killed run: the merge ran, conflicted, and died there.
    merged = subprocess.run(
        ["git", "-C", str(work), "merge", "origin/main"],
        capture_output=True,
        text=True,
        env=_git_env(),
    )
    assert merged.returncode != 0, merged.stdout + merged.stderr
    assert pending_merge(subprocess.run, work), (
        "the scenario needs the killed run's MERGE_HEAD"
    )

    write_book(plan_dir, [merge_item()])
    agent = FakeResolutionAgent(work, RESOLUTIONS)
    orchestrator = _orchestrator(plan_dir, _runner(plan_dir, work, agent))

    with caplog.at_level("WARNING", logger="postprocess.orchestrator"):
        report = orchestrator.resume()

    assert report["terminal_status"] == "completed", report
    assert _entry(report, "merge-origin-main")["verdict"] == "PASS"

    cleanup = orchestrator._evidence["merge-origin-main"][0]
    assert cleanup.command == ["git", "merge", "--abort"], (
        "the stale-merge abort must be this round's first evidence record"
    )
    assert cleanup.exit_code == 0, cleanup
    assert '"ok":true' in cleanup.stdout, cleanup.stdout
    assert "aborted a stale merge" in caplog.text, caplog.text
    assert not pending_merge(subprocess.run, work)


# ---------------------------------------------------------------------------
# The machine checks are not an agent's self-report
# ---------------------------------------------------------------------------


def test_a_commit_that_is_not_a_merge_does_not_pass(
    tmp_path: Path, plan_dir: Path
) -> None:
    """An agent that commits the edits as a normal commit still fails."""
    work = conflicting_worktree(tmp_path)
    write_book(plan_dir, [merge_item()])

    agent = FakeResolutionAgent(work, RESOLUTIONS, commit_as="normal")
    report = _orchestrator(plan_dir, _runner(plan_dir, work, agent)).start()

    entry = _entry(report, "merge-origin-main")
    assert report["terminal_status"] == "postprocess_failed", report
    assert entry["verdict"] == "FAIL", entry
    assert "new_merge_commit" in entry["evidence_excerpt"], entry["evidence_excerpt"]


# ---------------------------------------------------------------------------
# The attempt limit
# ---------------------------------------------------------------------------


def test_attempt_limit_can_be_raised_for_one_run(
    tmp_path: Path,
    plan_dir: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """One failed attempt would fail by default; with two, the second passes."""
    monkeypatch.setenv("PDT_POSTPROCESS_CONFLICT_ATTEMPTS", "2")
    work = conflicting_worktree(tmp_path)
    write_book(plan_dir, [merge_item()])

    agent = FakeResolutionAgent(work, RESOLUTIONS, resolve_after=2)
    report = _orchestrator(plan_dir, _runner(plan_dir, work, agent)).start()

    entry = _entry(report, "merge-origin-main")
    assert report["terminal_status"] == "completed", report
    assert entry["verdict"] == "PASS", entry
    assert len(agent.calls) == 2, agent.calls
    assert "attempts=2" in entry["evidence_excerpt"], entry["evidence_excerpt"]


# ---------------------------------------------------------------------------
# Negative control 3: everything else keeps its old semantics
# ---------------------------------------------------------------------------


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
