"""Whose committed work may a task roll back?

The accident
------------

Two sibling repair tasks — ``repair-20`` and ``repair-21`` — are two
INDEPENDENT tasks that happen to share a name prefix. The undeclared-write
gate answers "is this path another task's work?" by comparing *lineages*,
and every repair task's lineage collapsed onto the same string. A sibling's
committed path was therefore read as this task's own write, the change set
kept it, and the rollback that followed undid work that had already been
committed.

What the ids look like
----------------------

* A refiner breakdown names its children ``<parent id>-<n>``. The prompt
  that asks for them says so: "use hierarchical IDs like
  ``<failed task id>-1``, ``<failed task id>-2``". A child of ``3`` is
  ``3-1``; a child of ``repair-20`` is ``repair-20-1``.
* A repair task is named by the repair generator: ``repair-<seq>``.

So ``repair-20`` (a task) and ``repair-20-1`` (its child) carry the SAME
string shape as ``3`` (a task) and ``3-1`` (its child). The shape cannot
tell them apart — what tells them apart is whether a task row with the
prefix actually exists. That is the rule the ownership lineage uses: the
lineage of a task is the chain of ancestors that exist as task rows, and
the task itself when none of them does.

What this file pins
-------------------

* two sibling repair tasks are two lineages, and a sibling's committed path
  is not this task's undeclared write — the core assertion;
* a refiner breakdown (``3`` -> ``3-2``) is still ONE lineage, so the gate
  still sees through a breakdown;
* the failure-counting lineage is untouched: ``_note_failure`` counts
  repeats per family exactly as it did before the two lineages were split.
"""

from __future__ import annotations

import subprocess
import sys
import tempfile
import uuid
from pathlib import Path
from unittest.mock import MagicMock

import pytest

BACKEND_DIR = Path(__file__).resolve().parents[2]
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))

from agent import AutonomousAgent  # noqa: E402
from git_manager import GitManager  # noqa: E402
from task import SubTask  # noqa: E402

#: The file this task declares and is allowed to touch.
DECLARED = "own.py"

#: The file that belongs to the sibling repair task.
SIBLING_FILE = "sibling_task.py"


def _git(repo: Path, *args: str) -> str:
    result = subprocess.run(
        ["git", *args],
        cwd=str(repo),
        check=True,
        capture_output=True,
        text=True,
    )
    return result.stdout.strip()


@pytest.fixture()
def repo(tmp_path: Path) -> Path:
    """A tiny git repository with one committed baseline."""
    root = tmp_path / "repo"
    root.mkdir(parents=True)
    (root / DECLARED).write_text("original\n", encoding="utf-8")
    _git(root, "init", "-q")
    _git(root, "config", "user.email", "gate@example.com")
    _git(root, "config", "user.name", "lineage ownership")
    _git(root, "add", DECLARED)
    _git(root, "commit", "-q", "-m", "base")
    return root


def _commit(repo: Path, rel: str, message: str, content: str = "new\n") -> None:
    """Commit a new file with ``message`` as the commit subject."""
    (repo / rel).write_text(content, encoding="utf-8")
    _git(repo, "add", rel)
    _git(repo, "commit", "-q", "-m", message)


def _make_task(task_id: str, declared: tuple = (DECLARED,)):
    """A task that declares exactly ``declared``."""
    return SubTask(
        id=task_id,
        title="Do the declared thing",
        description="Touch only the declared file.",
        test_command="",
        files_to_modify=list(declared),
    )


def _make_agent(repo: Path, *, tasks=(), broker=None):
    """A minimal ``AutonomousAgent`` skeleton over ``repo``.

    Built with ``__new__`` on purpose: the production constructor is
    heavyweight, and the filter under test needs nothing but the
    project dir, a logger, a lock broker and the plan's task list.
    """
    agent = AutonomousAgent.__new__(AutonomousAgent)
    agent.project_dir = repo
    agent.logger = MagicMock()
    agent._fake_broker = broker
    agent._active_lock_broker = lambda: agent._fake_broker
    agent._all_tasks = list(tasks)
    return agent


class FakeBroker:
    """Stands in for :class:`FileLockBroker` — only ``holders()`` matters."""

    def __init__(self, holders: dict[str, list[str]]):
        self._holders = holders

    def holders(self) -> dict[str, list[str]]:
        return dict(self._holders)


# ---------------------------------------------------------------------------
# The lineage rule itself
# ---------------------------------------------------------------------------


def test_sibling_repair_tasks_have_different_lineages():
    """``repair-20`` and ``repair-21`` are two lineages, not one."""
    agent = _make_agent(
        Path("/tmp"),
        tasks=[_make_task("repair-20"), _make_task("repair-21")],
    )

    assert agent._ownership_lineage_id("repair-20") != agent._ownership_lineage_id(
        "repair-21"
    )


def test_a_refiner_breakdown_stays_one_lineage():
    """``3`` and ``3-2`` are one lineage: the gate sees through a breakdown."""
    agent = _make_agent(Path("/tmp"), tasks=[_make_task("3"), _make_task("3-2")])

    assert agent._ownership_lineage_id("3") == agent._ownership_lineage_id("3-2")
    assert agent._ownership_lineage_id("3-2") == "3"


def test_a_breakdown_child_of_a_repair_task_belongs_to_its_parent():
    """``repair-20-1`` is the child of ``repair-20``, not of a task ``repair``."""
    agent = _make_agent(Path("/tmp"), tasks=[_make_task("repair-20")])

    assert agent._ownership_lineage_id("repair-20-1") == "repair-20"


def test_an_unknown_ancestor_is_not_a_family():
    """No task row means no family: the task is its own lineage."""
    agent = _make_agent(Path("/tmp"), tasks=[_make_task("repair-20")])

    # There is no task called ``repair``, so ``repair-21`` is its own root.
    assert agent._ownership_lineage_id("repair-21") == "repair-21"


def test_a_task_without_a_known_plan_is_its_own_lineage():
    """Degraded mode keeps every task apart — the safe direction.

    When the plan's task list cannot be read, the ownership lineage
    cannot resolve an ancestor. It then answers "its own root", which
    never attributes another task's commit to this task. The opposite
    answer would attribute a sibling's work to this task and let the
    rollback undo it.
    """
    agent = _make_agent(Path("/tmp"), tasks=())

    assert agent._ownership_lineage_id("3-2") == "3-2"
    assert agent._ownership_lineage_id("repair-21") == "repair-21"


# ---------------------------------------------------------------------------
# The core assertion: a sibling's committed work is not this task's write
# ---------------------------------------------------------------------------


def test_sibling_repair_commit_is_not_my_undeclared_write(repo: Path):
    """A sibling repair task's committed path is not this task's write."""
    baseline = _git(repo, "rev-parse", "HEAD")
    _commit(repo, SIBLING_FILE, "[task-repair-20] the sibling's file")

    agent = _make_agent(
        repo,
        tasks=[_make_task("repair-20"), _make_task("repair-21")],
    )
    mine = _make_task("repair-21")

    excess = agent._undeclared_writes_this_attempt(mine, baseline)

    assert SIBLING_FILE not in excess


def test_a_siblings_committed_path_is_not_rolled_back(repo: Path):
    """The sibling's work is still on disk after the gate has run."""
    baseline = _git(repo, "rev-parse", "HEAD")
    _commit(repo, SIBLING_FILE, "[task-repair-20] the sibling's file")

    agent = _make_agent(
        repo,
        tasks=[_make_task("repair-20"), _make_task("repair-21")],
    )
    mine = _make_task("repair-21")

    excess = agent._undeclared_writes_this_attempt(mine, baseline)
    agent._rollback_undeclared_writes(mine, baseline, excess, attempt=1)

    assert (repo / SIBLING_FILE).exists(), (
        "the rollback undid a sibling repair task's committed work"
    )


def test_a_path_locked_by_a_sibling_repair_task_is_not_my_write(repo: Path):
    """A lock held by a sibling repair task is another task's lock."""
    baseline = _git(repo, "rev-parse", "HEAD")
    (repo / "locked_by_sibling.py").write_text("in progress\n", encoding="utf-8")

    broker = FakeBroker({"repair-20": ["locked_by_sibling.py"]})
    agent = _make_agent(
        repo,
        tasks=[_make_task("repair-20"), _make_task("repair-21")],
        broker=broker,
    )
    mine = _make_task("repair-21")

    excess = agent._undeclared_writes_this_attempt(mine, baseline)

    assert "locked_by_sibling.py" not in excess


def test_the_siblings_commit_is_attributed_to_the_sibling(repo: Path):
    """The whole reproduction, stated so the tests above cannot pass by accident.

    With one lineage for every repair task, the sibling's path is
    attributed to this task and the rollback undoes it. Here the commit
    IS attributed to the sibling ...
    """
    baseline = _git(repo, "rev-parse", "HEAD")
    _commit(repo, SIBLING_FILE, "[task-repair-20] the sibling's file")

    agent = _make_agent(
        repo,
        tasks=[_make_task("repair-20"), _make_task("repair-21")],
    )
    mine = _make_task("repair-21")

    other = agent._paths_owned_by_other_tasks(
        mine, baseline, agent._changed_paths_since(mine, baseline)
    )

    assert SIBLING_FILE in other
    # ... and therefore it is NOT in this task's undeclared writes.
    assert SIBLING_FILE not in agent._undeclared_writes_this_attempt(mine, baseline)


# ---------------------------------------------------------------------------
# The regression pins
# ---------------------------------------------------------------------------


def test_a_parent_familys_commit_is_not_another_tasks_work(repo: Path):
    """A breakdown family is one lineage: the parent's commit is its own.

    This is what "the gate sees through a breakdown" means in practice:
    the parent's commit is the family's work, so it stays in the child's
    change set instead of being written off as another task's.
    """
    baseline = _git(repo, "rev-parse", "HEAD")
    _commit(repo, "parent_work.py", "[task-3] the parent family's work")

    agent = _make_agent(repo, tasks=[_make_task("3"), _make_task("3-2")])
    child = _make_task("3-2")

    other = agent._paths_owned_by_other_tasks(
        child, baseline, agent._changed_paths_since(child, baseline)
    )

    assert "parent_work.py" not in other


def test_the_failure_counting_lineage_is_unchanged(repo: Path):
    """``_note_failure`` still counts repeats per family, as it did before.

    The failure-counting lineage is a different question from the
    ownership lineage — "how many times has this family seen this
    failure?" — and it is answered by the root task id. The two repair
    siblings share that root here, exactly as they did before the two
    lineages were separated.
    """
    agent = _make_agent(repo)
    agent._failure_occurrences = {}
    agent._failure_history = {}

    _, first = agent._note_failure(_make_task("3"), "AssertionError: boom")
    _, second = agent._note_failure(_make_task("3-2"), "AssertionError: boom")
    _, sibling = agent._note_failure(
        _make_task("repair-21"), "AssertionError: boom"
    )
    _, other_sibling = agent._note_failure(
        _make_task("repair-22"), "AssertionError: boom"
    )

    assert first == 1
    assert second == 2, "a breakdown child must share its parent's count"
    assert sibling == 1, "the repair family starts its own count"
    assert other_sibling == 2, "repair siblings share the failure-counting lineage"


# ---------------------------------------------------------------------------
# The same accident, driven through the executor's own entry point
# ---------------------------------------------------------------------------


def _make_executor_agent(repo: Path, *, sibling_commit: str):
    """An agent whose sub-agent makes a SIBLING task's commit mid-run.

    The commit is made while the task runs, which is exactly the
    concurrent case: the sibling commits into the shared worktree between
    this task's baseline and the gate's check.
    """
    agent = AutonomousAgent.__new__(AutonomousAgent)
    agent.project_dir = repo
    agent.subagent_cfg = None
    agent.logger = MagicMock()
    agent.config = MagicMock()
    agent.config.executor_system_prompt = "fake prompt"
    agent.executor = MagicMock()
    agent.executor.had_previous_timeout.return_value = False
    agent.retry_manager = MagicMock()
    agent.retry_manager.get_retry_prompt_modifier.return_value = ""
    agent.task_manager = MagicMock()
    agent.task_manager.tasks_file = (
        Path(tempfile.mkdtemp(prefix="pdt-lineage-ownership-")) / "tasks.json"
    )
    agent.task_manager.record_task_superseded.return_value = False
    agent.plan_id = "pdt-lineage-ownership"
    agent.rollback_manager = MagicMock()
    agent._session_task_completed_counts = {}
    agent._failure_occurrences = {}
    agent._refinement_count = 0
    agent.git_manager = GitManager(str(repo))

    # The plan's task list: two sibling repair tasks.
    agent._all_tasks = [_make_task("repair-20"), _make_task("repair-21")]

    def _fake_query(*_args, **_kwargs) -> str:
        _commit(repo, sibling_commit, "[task-repair-20] the sibling's commit")
        return "Done.\nTEST_RESULT: PASSED"

    agent.coding_tool = MagicMock()
    agent.coding_tool.query.side_effect = _fake_query

    agent._preflight_test_command_skip = MagicMock(return_value=False)
    agent._parse_test_result = MagicMock(return_value=(True, ""))
    agent._cross_verify_test_result = MagicMock(return_value=(True, ""))
    agent._task_declared_files_exist = MagicMock(return_value=True)
    agent._get_git_diff_stat_for_review = MagicMock(return_value="")
    agent._refine_after_failure = MagicMock()
    agent._persist_task_status = MagicMock()
    agent._commit_task_changes = MagicMock()
    agent._audit_task_second_pass = MagicMock(return_value=(True, ""))
    agent._active_lock_broker = lambda: None
    return agent


def test_executor_keeps_a_sibling_repair_tasks_committed_work(repo: Path):
    """The executor's own gate must not undo a sibling's committed work.

    This is the production entry point: ``_execute_task_with_retry`` →
    ``_undeclared_writes_this_attempt`` → ``_rollback_undeclared_writes``.
    Without the fix the sibling's path lands in this task's change set,
    the rollback deletes it, and the task fails for a write it never made.
    """
    agent = _make_executor_agent(repo, sibling_commit=SIBLING_FILE)
    mine = _make_task("repair-21")

    ok = agent._execute_task_with_retry(mine, max_retries=1)

    assert ok is True, (
        "the executor failed a task for a file a sibling repair task "
        "committed — the change set is not attributed to the task that "
        "wrote it"
    )
    assert (repo / SIBLING_FILE).exists(), (
        "the executor rolled back a sibling repair task's committed work"
    )


def test_the_executor_task_id_is_not_the_one_that_matters(repo: Path):
    """The executor's own task id may carry a uuid suffix — still one task.

    The executor's own harness names the task ``<id>-<uuid>``. A uuid
    suffix is not a breakdown parent, so such a task is its own lineage
    and a sibling's commit is still another task's work.
    """
    agent = _make_executor_agent(repo, sibling_commit=SIBLING_FILE)
    mine = _make_task(f"repair-21-{uuid.uuid4().hex[:10]}")

    ok = agent._execute_task_with_retry(mine, max_retries=1)

    assert ok is True
    assert (repo / SIBLING_FILE).exists()
