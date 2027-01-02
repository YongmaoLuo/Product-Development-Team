"""账本插件的端到端行为 —— 真 subprocess pytest（2027-01-02）。

为什么要有这个
--------------
账本的复用发生在**被测树里**的 pytest 进程里：插件在收集阶段把账本说已经
通过的用例移出这次运行，在报告阶段把这次跑过的用例写回账本。这两件事只有
真跑一次 pytest 才算数 —— 直接调内部方法断言，等于没验「它接上了活路径」。

这份文件钉住的行为
--------------------
* **第一次跑完记账**；**第二次跑时已通过的用例不再跑**，跑了的那个照跑，
  退出码 0，摘要看得见。
* **全部被复用 → 退出码 0**，不是 pytest 的「没收集到用例」（5）。
* **树变了 → 不复用**（改了文件、新 commit、未跟踪文件的内容变了）。
* **失败 / 跳过 → 从通过集里去掉**；被作废的用例下一次要真跑。
* **主机属性的 marker（time_sensitive 等）→ 不记不复用**。
* **失败仍然是失败**：插件不许把红变绿（负控）。
* **环境变量缺失 → 插件完全不介入**，普通 pytest 一模一样。

被测树自己的 ``pytest.ini`` 带 ``-p no:cacheprovider``（本仓两个配置都有这一
行），所以「插件在 cacheprovider 关掉的情况下仍然生效」是每一条用例的默认
前提，不是额外的一条。
"""

from __future__ import annotations

import os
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
    ledger_dir,
    ledger_env,
    passed_nodes,
    record_invalidated,
    tree_key,
)

#: The environment variable that makes one test fail.  It is read by the
#: test itself, so it changes the outcome **without** changing the tree —
#: which is what lets a failure be observed on a tree the ledger already
#: knows.
FAIL_ENV = "PDT_LEDGER_TEST_FAIL"

#: The environment variable that makes one test skip.
SKIP_ENV = "PDT_LEDGER_TEST_SKIP"

_PYTEST_INI = """\
[pytest]
addopts = -p no:cacheprovider
markers =
    time_sensitive: a test whose conclusion is about the host, not the tree
"""

_TEST_MODULE = '''\
def test_one():
    assert True


def test_two():
    assert True
'''

_TEST_OUTCOMES = '''\
import os

import pytest


def test_fails_when_asked():
    if os.environ.get("PDT_LEDGER_TEST_FAIL"):
        assert False, "asked to fail"


def test_skips_when_asked():
    if os.environ.get("PDT_LEDGER_TEST_SKIP"):
        pytest.skip("asked to skip")
'''

_TEST_MARKED = """\
import pytest


@pytest.mark.time_sensitive
def test_host_dependent():
    assert True
"""

_TEST_ALWAYS_FAILS = """\
def test_always_fails():
    assert False, "this test is always red"
"""


def _git(root: Path, *args: str) -> str:
    result = subprocess.run(
        ["git", "-C", str(root), *args],
        capture_output=True,
        text=True,
        check=True,
    )
    return result.stdout


@pytest.fixture
def tree(tmp_path: Path) -> Path:
    """A git checkout with a small pytest suite in it."""
    root = tmp_path / "tree"
    (root / "tests").mkdir(parents=True)
    (root / "pytest.ini").write_text(_PYTEST_INI, encoding="utf-8")
    (root / "tests" / "test_module.py").write_text(_TEST_MODULE, encoding="utf-8")
    (root / "tests" / "test_outcomes.py").write_text(
        _TEST_OUTCOMES, encoding="utf-8"
    )
    (root / "tests" / "test_marked.py").write_text(_TEST_MARKED, encoding="utf-8")
    (root / "tests" / "test_always_fails.py").write_text(
        _TEST_ALWAYS_FAILS, encoding="utf-8"
    )
    _git(root, "init", "-q")
    _git(root, "add", "-A")
    _git(
        root,
        "-c", "user.email=ledger@example.com",
        "-c", "user.name=Ledger",
        "-c", "commit.gpgsign=false",
        "commit", "-q", "-m", "init",
    )
    return root


@pytest.fixture
def plan(tmp_path: Path) -> Path:
    root = tmp_path / "plan"
    root.mkdir()
    return root


def _run(tree: Path, plan: Path, *args: str, extra_env=None):
    """Run pytest in the tree, with the ledger armed."""
    env = dict(os.environ)
    for key in [key for key in env if key.startswith("PDT_TEST_OUTCOME")]:
        env.pop(key)
    env.pop("PYTEST_ADDOPTS", None)
    env.update(ledger_env(plan, tree, source="test"))
    if extra_env:
        env.update(extra_env)
    return subprocess.run(
        [sys.executable, "-m", "pytest", *args],
        cwd=str(tree),
        env=env,
        capture_output=True,
        text=True,
    )


def _run_bare(tree: Path, *args: str):
    """Run pytest in the tree, with no ledger at all."""
    env = dict(os.environ)
    for key in [key for key in env if key.startswith("PDT_TEST_OUTCOME")]:
        env.pop(key)
    env.pop("PYTEST_ADDOPTS", None)
    env.pop("PYTHONPATH", None)
    return subprocess.run(
        [sys.executable, "-m", "pytest", *args],
        cwd=str(tree),
        env=env,
        capture_output=True,
        text=True,
    )


def _summary(result) -> str:
    return result.stdout + result.stderr


# ---------------------------------------------------------------------------
# The ledger remembers, and the next run does not repeat
# ---------------------------------------------------------------------------


class TestReuse:
    def test_the_first_run_records_what_passed(self, tree: Path, plan: Path):
        result = _run(tree, plan, "tests/test_module.py::test_one")

        assert result.returncode == 0, _summary(result)
        assert passed_nodes(plan, tree_key(tree)) == {
            "tests/test_module.py::test_one"
        }

    def test_the_second_run_does_not_run_what_already_passed(
        self, tree: Path, plan: Path
    ):
        _run(tree, plan, "tests/test_module.py::test_one")

        result = _run(tree, plan, "tests/test_module.py")

        assert result.returncode == 0, _summary(result)
        # The one that passed was not run again; the other one ran.
        assert "1 deselected" in _summary(result)
        assert "1 passed" in _summary(result)
        assert "pdt_test_outcome_ledger: 1 tests already passed" in _summary(result)
        assert "(reused), 1 run" in _summary(result)

    def test_a_run_in_which_everything_was_reused_is_a_success(
        self, tree: Path, plan: Path
    ):
        _run(tree, plan, "tests/test_module.py")

        result = _run(tree, plan, "tests/test_module.py")

        assert result.returncode == 0, _summary(result)
        # pytest says "no tests collected" with exit code 5 when nothing
        # ran.  That is not what happened: everything passed, earlier.
        assert result.returncode != 5
        assert "pdt_test_outcome_ledger: 2 tests already passed" in _summary(result)
        assert "(reused), 0 run" in _summary(result)

    def test_the_ledger_does_not_change_the_command(self, tree: Path, plan: Path):
        """The command is not rewritten — the tests that are left are the
        tests that had not been run yet."""
        _run(tree, plan, "tests/test_module.py::test_one")

        result = _run(tree, plan, "tests/test_module.py")

        # The whole file was selected; the one that had not run ran, and
        # the one that had run did not.
        assert "1 passed" in _summary(result)
        assert "1 deselected" in _summary(result)


class TestAParallelRun:
    """A gate that runs pytest with xdist collects in its workers and
    finishes in its controller — the two are separate processes, and the
    controller is the one that decides the exit code."""

    def test_a_parallel_run_does_not_run_what_already_passed(
        self, tree: Path, plan: Path
    ):
        _run(tree, plan, "tests/test_module.py::test_one")

        result = _run(tree, plan, "tests/test_module.py", "-n", "2")

        assert result.returncode == 0, _summary(result)
        # A parallel run does not report a deselected count of its own —
        # the ledger's own line is what says what happened.
        assert "pdt_test_outcome_ledger: 1 tests already passed" in _summary(result)
        assert "(reused), 1 run" in _summary(result)
        assert "1 passed" in _summary(result)

    def test_a_parallel_run_in_which_everything_was_reused_is_a_success(
        self, tree: Path, plan: Path
    ):
        _run(tree, plan, "tests/test_module.py")

        result = _run(tree, plan, "tests/test_module.py", "-n", "2")

        assert result.returncode == 0, _summary(result)
        assert result.returncode != 5
        assert "pdt_test_outcome_ledger: 2 tests already passed" in _summary(result)
        assert "(reused), 0 run" in _summary(result)

    def test_a_parallel_run_that_fails_still_fails(self, tree: Path, plan: Path):
        result = _run(tree, plan, "tests/test_always_fails.py", "-n", "2")

        assert result.returncode == 1, _summary(result)


class TestTheTreeIsPartOfTheKey:
    def test_an_edited_file_means_no_reuse(self, tree: Path, plan: Path):
        _run(tree, plan, "tests/test_module.py::test_one")

        (tree / "tests" / "test_module.py").write_text(
            _TEST_MODULE + "\n# a change\n", encoding="utf-8"
        )

        result = _run(tree, plan, "tests/test_module.py::test_one")

        assert result.returncode == 0, _summary(result)
        assert "deselected" not in _summary(result)
        assert "1 passed" in _summary(result)

    def test_a_new_commit_means_no_reuse(self, tree: Path, plan: Path):
        _run(tree, plan, "tests/test_module.py::test_one")

        (tree / "extra.py").write_text("x = 1\n", encoding="utf-8")
        _git(tree, "add", "-A")
        _git(
            tree,
            "-c", "user.email=ledger@example.com",
            "-c", "user.name=Ledger",
            "-c", "commit.gpgsign=false",
            "commit", "-q", "-m", "change",
        )

        result = _run(tree, plan, "tests/test_module.py::test_one")

        assert result.returncode == 0, _summary(result)
        assert "deselected" not in _summary(result)

    def test_another_tree_does_not_reuse_this_one(self, tree: Path, plan: Path):
        _run(tree, plan, "tests/test_module.py::test_one")

        other = tree.parent / "other-tree"
        other.mkdir()
        _git(other, "init", "-q")
        (other / "tests").mkdir()
        (other / "tests" / "test_module.py").write_text(_TEST_MODULE, encoding="utf-8")
        (other / "pytest.ini").write_text(_PYTEST_INI, encoding="utf-8")
        _git(other, "add", "-A")
        _git(
            other,
            "-c", "user.email=ledger@example.com",
            "-c", "user.name=Ledger",
            "-c", "commit.gpgsign=false",
            "commit", "-q", "-m", "init",
        )

        result = _run(other, plan, "tests/test_module.py::test_one")

        assert result.returncode == 0, _summary(result)
        assert "deselected" not in _summary(result)


# ---------------------------------------------------------------------------
# A test that stops passing stops counting
# ---------------------------------------------------------------------------


class TestInvalidation:
    def test_a_failed_test_is_not_in_the_passed_set(self, tree: Path, plan: Path):
        result = _run(
            tree,
            plan,
            "tests/test_outcomes.py::test_fails_when_asked",
            extra_env={FAIL_ENV: "1"},
        )

        assert result.returncode == 1, _summary(result)
        assert passed_nodes(plan, tree_key(tree)) == set()

    def test_a_skipped_test_is_not_in_the_passed_set(self, tree: Path, plan: Path):
        result = _run(
            tree,
            plan,
            "tests/test_outcomes.py::test_skips_when_asked",
            extra_env={SKIP_ENV: "1"},
        )

        assert result.returncode == 0, _summary(result)
        assert passed_nodes(plan, tree_key(tree)) == set()

    def test_an_invalidated_test_runs_again(self, tree: Path, plan: Path):
        """A test that no longer counts as passing is not reused."""
        _run(tree, plan, "tests/test_module.py::test_one")
        assert passed_nodes(plan, tree_key(tree)) == {
            "tests/test_module.py::test_one"
        }

        record_invalidated(plan, tree_key(tree), "tests/test_module.py::test_one")

        result = _run(tree, plan, "tests/test_module.py::test_one")

        assert result.returncode == 0, _summary(result)
        assert "deselected" not in _summary(result)
        assert "1 passed" in _summary(result)


# ---------------------------------------------------------------------------
# The tests that are about the host
# ---------------------------------------------------------------------------


class TestHostDependentTests:
    def test_a_host_dependent_test_is_not_recorded(self, tree: Path, plan: Path):
        result = _run(tree, plan, "tests/test_marked.py")

        assert result.returncode == 0, _summary(result)
        assert passed_nodes(plan, tree_key(tree)) == set()

    def test_a_host_dependent_test_is_not_reused(self, tree: Path, plan: Path):
        _run(tree, plan, "tests/test_marked.py")

        result = _run(tree, plan, "tests/test_marked.py")

        assert result.returncode == 0, _summary(result)
        assert "deselected" not in _summary(result)
        assert "1 passed" in _summary(result)

    def test_a_host_dependent_test_does_not_hold_back_the_others(
        self, tree: Path, plan: Path
    ):
        """One marked test in the file does not stop the rest being reused."""
        _run(tree, plan, "tests/test_module.py", "tests/test_marked.py")

        result = _run(tree, plan, "tests/test_module.py", "tests/test_marked.py")

        assert result.returncode == 0, _summary(result)
        assert "2 deselected" in _summary(result)
        assert "1 passed" in _summary(result)


# ---------------------------------------------------------------------------
# The negative controls
# ---------------------------------------------------------------------------


class TestTheRunStillFailsWhenItShould:
    def test_a_failing_test_still_fails_the_run(self, tree: Path, plan: Path):
        """The plugin must never turn a red run green."""
        result = _run(tree, plan, "tests/test_always_fails.py")

        assert result.returncode == 1, _summary(result)

    def test_a_failure_is_not_hidden_by_a_reuse(self, tree: Path, plan: Path):
        """A run that reuses one test and fails another still fails."""
        first = _run(
            tree,
            plan,
            "tests/test_module.py::test_one",
            "tests/test_always_fails.py::test_always_fails",
        )
        assert first.returncode == 1, _summary(first)

        second = _run(
            tree,
            plan,
            "tests/test_module.py::test_one",
            "tests/test_always_fails.py::test_always_fails",
        )

        assert second.returncode == 1, _summary(second)
        assert "deselected" in _summary(second)

    def test_without_the_ledger_nothing_is_recorded_and_nothing_is_deselected(
        self, tree: Path, plan: Path
    ):
        _run(tree, plan, "tests/test_module.py::test_one")

        result = _run_bare(tree, "tests/test_module.py::test_one")

        assert result.returncode == 0, _summary(result)
        assert "deselected" not in _summary(result)
        assert "pdt_test_outcome_ledger" not in _summary(result)

    def test_a_run_without_the_ledger_writes_no_ledger(self, tree: Path, plan: Path):
        result = _run_bare(tree, "tests/test_module.py")

        assert result.returncode == 0, _summary(result)
        assert not (ledger_dir(plan) / "outcomes.jsonl").exists()
