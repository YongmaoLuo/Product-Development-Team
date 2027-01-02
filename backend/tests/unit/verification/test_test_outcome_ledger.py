"""测试结果账本 —— 同一棵树上跑过并通过的用例可以复用（2027-01-02）。

为什么要有这个
--------------
一个验证计划会把同一批测试跑不止一次：一条验证点查一个切片，另一条查整个
模块，而「整个模块」里含着那个切片。每一次重跑都在为已经绿过的用例再付一次
时间。

账本记住「哪些 node 在哪棵树上通过过」，下一次选到同一个 node 时就不用再跑
一遍。

这份文件钉住的行为
--------------------
* **记录只在计划目录里**，绝不写进被测树 —— 被测树正是被测量的对象。
* **最后一次记录生效**：passed 之后 invalidated 就是没通过；invalidated 之后
  passed 又是通过。
* **坏行容错**：一行坏 JSON 只丢那一行，其余行照读；整个文件读不出来就是空
  账本（fail closed）。
* **树状态是复用的第一判据**：改了已跟踪文件、新增/修改未跟踪文件、新 commit
  —— 三者都会换掉树 key，因此不复用。
* **读不出树的 key → 没有 key**：不是 git 树、还没有 commit、git 失败，一律
  不复用。

另外两条边界钉在 :mod:`test_test_outcome_plugin`（真 subprocess pytest）与
:mod:`test_test_outcome_injection`（注入点）。
"""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

import pytest

BACKEND_DIR = Path(__file__).resolve().parents[3]
REPO_ROOT = BACKEND_DIR.parent
for _entry in (BACKEND_DIR, REPO_ROOT):
    if str(_entry) not in sys.path:
        sys.path.insert(0, str(_entry))

from verification_test_outcome_ledger import (  # noqa: E402
    LEDGER_DIR_NAME,
    PLUGIN_MODULE_NAME,
    install_plugin,
    ledger_dir,
    ledger_env,
    passed_nodes,
    record_invalidated,
    record_passed,
    tree_key,
)


def _git(root: Path, *args: str) -> str:
    result = subprocess.run(
        ["git", "-C", str(root), *args],
        capture_output=True,
        text=True,
        check=True,
    )
    return result.stdout


@pytest.fixture
def git_tree(tmp_path: Path) -> Path:
    """A git checkout with one commit, outside the plan directory."""
    root = tmp_path / "tree"
    root.mkdir()
    _git(root, "init", "-q")
    _git(
        root,
        "-c", "user.email=ledger@example.com",
        "-c", "user.name=Ledger",
        "-c", "commit.gpgsign=false",
        "commit", "-q", "--allow-empty", "-m", "init",
    )
    return root


@pytest.fixture
def plan_dir(tmp_path: Path) -> Path:
    """The plan directory — outside the tree, like every plan directory."""
    root = tmp_path / "plan"
    root.mkdir()
    return root


def _records(plan: Path) -> list:
    path = ledger_dir(plan) / "outcomes.jsonl"
    if not path.is_file():
        return []
    return [
        json.loads(line)
        for line in path.read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]


# ---------------------------------------------------------------------------
# Reading and writing
# ---------------------------------------------------------------------------


class TestRecordAndRead:
    def test_a_pass_is_written_and_read_back(self, plan_dir: Path):
        assert record_passed(plan_dir, "tree-1", "tests/test_a.py::test_one")

        assert passed_nodes(plan_dir, "tree-1") == {"tests/test_a.py::test_one"}

    def test_the_ledger_lives_under_the_plan_and_not_in_the_tree(
        self, plan_dir: Path, git_tree: Path
    ):
        record_passed(plan_dir, "tree-1", "tests/test_a.py::test_one")

        assert (ledger_dir(plan_dir) / "outcomes.jsonl").is_file()
        assert ledger_dir(plan_dir).is_relative_to(plan_dir)
        # Nothing was written into the tree that is being measured.
        assert not (git_tree / LEDGER_DIR_NAME).exists()
        assert not list(git_tree.rglob("outcomes.jsonl"))

    def test_a_record_for_another_tree_is_not_read(self, plan_dir: Path):
        record_passed(plan_dir, "tree-1", "tests/test_a.py::test_one")

        assert passed_nodes(plan_dir, "tree-2") == set()

    def test_the_last_record_for_a_node_counts(self, plan_dir: Path):
        """A pass that is later invalidated is not a pass any more."""
        record_passed(plan_dir, "tree-1", "tests/test_a.py::test_one")
        record_invalidated(plan_dir, "tree-1", "tests/test_a.py::test_one")

        assert passed_nodes(plan_dir, "tree-1") == set()

    def test_a_pass_after_an_invalidation_is_a_pass(self, plan_dir: Path):
        record_invalidated(plan_dir, "tree-1", "tests/test_a.py::test_one")
        record_passed(plan_dir, "tree-1", "tests/test_a.py::test_one")

        assert passed_nodes(plan_dir, "tree-1") == {"tests/test_a.py::test_one"}

    def test_a_node_is_judged_on_its_own_last_record(self, plan_dir: Path):
        record_passed(plan_dir, "tree-1", "tests/test_a.py::test_one")
        record_passed(plan_dir, "tree-1", "tests/test_a.py::test_two")
        record_invalidated(plan_dir, "tree-1", "tests/test_a.py::test_two")

        assert passed_nodes(plan_dir, "tree-1") == {"tests/test_a.py::test_one"}


class TestDamage:
    def test_a_damaged_line_is_dropped_and_the_rest_is_read(self, plan_dir: Path):
        record_passed(plan_dir, "tree-1", "tests/test_a.py::test_one")
        path = ledger_dir(plan_dir) / "outcomes.jsonl"
        with path.open("a", encoding="utf-8") as handle:
            handle.write("{not json at all\n")

        assert passed_nodes(plan_dir, "tree-1") == {"tests/test_a.py::test_one"}

    def test_a_ledger_of_nonsense_is_an_empty_ledger(self, plan_dir: Path):
        path = ledger_dir(plan_dir) / "outcomes.jsonl"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("garbage\nmore garbage\n", encoding="utf-8")

        assert passed_nodes(plan_dir, "tree-1") == set()

    def test_a_ledger_that_cannot_be_read_is_an_empty_ledger(self, plan_dir: Path):
        """A ledger that is a directory, not a file, is not a ledger."""
        path = ledger_dir(plan_dir) / "outcomes.jsonl"
        path.mkdir(parents=True)

        assert passed_nodes(plan_dir, "tree-1") == set()

    def test_a_ledger_that_does_not_exist_is_an_empty_ledger(self, plan_dir: Path):
        assert passed_nodes(plan_dir, "tree-1") == set()


# ---------------------------------------------------------------------------
# The tree key
# ---------------------------------------------------------------------------


class TestTreeKey:
    def test_a_clean_tree_has_a_key(self, git_tree: Path):
        assert tree_key(git_tree)

    def test_a_tree_that_is_not_a_git_checkout_has_no_key(self, tmp_path: Path):
        assert tree_key(tmp_path / "not-a-tree") is None

    def test_a_tree_without_a_commit_has_no_key(self, tmp_path: Path):
        root = tmp_path / "empty"
        root.mkdir()
        _git(root, "init", "-q")

        assert tree_key(root) is None

    def test_an_edited_tracked_file_changes_the_key(self, git_tree: Path):
        before = tree_key(git_tree)
        (git_tree / "module.py").write_text("x = 1\n", encoding="utf-8")
        _git(git_tree, "add", "-A")

        assert tree_key(git_tree) != before

    def test_a_new_commit_changes_the_key(self, git_tree: Path):
        before = tree_key(git_tree)
        (git_tree / "module.py").write_text("x = 1\n", encoding="utf-8")
        _git(git_tree, "add", "-A")
        _git(
            git_tree,
            "-c", "user.email=ledger@example.com",
            "-c", "user.name=Ledger",
            "-c", "commit.gpgsign=false",
            "commit", "-q", "-m", "change",
        )

        assert tree_key(git_tree) != before

    def test_an_untracked_file_changes_the_key(self, git_tree: Path):
        before = tree_key(git_tree)
        (git_tree / "untracked.txt").write_text("hello\n", encoding="utf-8")

        assert tree_key(git_tree) != before

    def test_an_edited_untracked_file_changes_the_key(self, git_tree: Path):
        """``git status`` names an untracked file but not what is in it."""
        untracked = git_tree / "untracked.txt"
        untracked.write_text("hello\n", encoding="utf-8")
        before = tree_key(git_tree)
        untracked.write_text("goodbye\n", encoding="utf-8")

        assert tree_key(git_tree) != before

    def test_a_tree_key_does_not_depend_on_the_plan(self, git_tree: Path):
        """The key is a fact about the tree, not about who is asking."""
        assert tree_key(git_tree) == tree_key(git_tree)


# ---------------------------------------------------------------------------
# Arming a run
# ---------------------------------------------------------------------------


class TestLedgerEnv:
    def test_the_environment_names_the_ledger_and_the_tree(
        self, plan_dir: Path, git_tree: Path
    ):
        env = ledger_env(plan_dir, git_tree)

        assert env["PDT_TEST_OUTCOME_LEDGER_DIR"] == str(
            ledger_dir(plan_dir)
        )
        assert env["PDT_TEST_OUTCOME_PROJECT_DIR"] == str(git_tree.resolve())
        assert env["PDT_TEST_OUTCOME_TREE_KEY"] == tree_key(git_tree)

    def test_the_plugin_copy_lands_in_the_plan_directory(
        self, plan_dir: Path, git_tree: Path
    ):
        env = ledger_env(plan_dir, git_tree)

        hooks = Path(env["PYTHONPATH"].split(":")[0])
        assert hooks == ledger_dir(plan_dir) / "hooks"
        assert (hooks / (PLUGIN_MODULE_NAME + ".py")).is_file()
        # Nothing was installed into the tree under test.
        assert not (git_tree / PLUGIN_MODULE_NAME).exists()

    def test_the_plugin_flag_is_appended_to_what_was_already_there(
        self, plan_dir: Path, git_tree: Path, monkeypatch
    ):
        monkeypatch.setenv("PYTEST_ADDOPTS", "-x --tb=short")

        env = ledger_env(plan_dir, git_tree)

        assert env["PYTEST_ADDOPTS"] == (
            "-x --tb=short -p " + PLUGIN_MODULE_NAME
        )

    def test_the_hooks_directory_is_prepended_to_the_python_path(
        self, plan_dir: Path, git_tree: Path, monkeypatch
    ):
        monkeypatch.setenv("PYTHONPATH", "/somewhere/else")

        env = ledger_env(plan_dir, git_tree)

        entries = env["PYTHONPATH"].split(":")
        assert entries[0] == str(ledger_dir(plan_dir) / "hooks")
        assert "/somewhere/else" in entries

    def test_nothing_is_armed_for_a_tree_that_cannot_be_keyed(
        self, plan_dir: Path, tmp_path: Path
    ):
        assert ledger_env(plan_dir, tmp_path / "not-a-tree") == {}

    def test_nothing_is_armed_without_a_plan_directory(self, git_tree: Path):
        assert ledger_env(None, git_tree) == {}

    def test_the_installed_copy_is_the_source_copy(self, plan_dir: Path):
        """The copy in the plan is the module this repository ships."""
        hooks = install_plugin(plan_dir)

        assert hooks is not None
        source = BACKEND_DIR / (PLUGIN_MODULE_NAME + ".py")
        assert (hooks / (PLUGIN_MODULE_NAME + ".py")).read_text(
            encoding="utf-8"
        ) == source.read_text(encoding="utf-8")


# ---------------------------------------------------------------------------
# The directory the ledger lives in
# ---------------------------------------------------------------------------


def test_the_ledger_directory_has_its_own_name():
    assert LEDGER_DIR_NAME == "verification_test_outcomes"
