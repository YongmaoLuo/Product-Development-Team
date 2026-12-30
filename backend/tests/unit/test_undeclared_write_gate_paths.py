"""The git-level change set must not contain paths the task never declared.

Material R1 asks the executor to compare the ACTUAL change set (what git
says changed) against the task's ``files_to_modify`` before the task is
allowed to complete. The existing tool guard cannot answer that
question: :meth:`AutonomousAgent._take_undeclared_writes` only reads the
Edit/Write refusal marker, so a write performed by a shell command never
reaches it at all.

This file pins the pure RULE that comparison needs — no git, no IO:

* a path that changed but was not declared is reported;
* an unusable declaration (``None`` / empty / either sentinel) disables
  the check entirely, because "no declaration" is not "a declaration of
  the empty set";
* runtime artefacts (plan bookkeeping, scratch space, lock and log
  files) are NOT undeclared writes — flagging them would make the gate
  fire on the runtime's own bookkeeping and get it switched off;
* the tools' own caches count as runtime artefacts too: a repository
  without a ``.gitignore`` lists every byte-compiled module as an
  untracked file, and a task that merely *ran* the test suite would
  then be failed for having run it.

The caller (a later task) wires this to the real git change set; this
file only fixes the rule.
"""

from __future__ import annotations

import sys
from pathlib import Path

import pytest

_BACKEND_DIR = Path(__file__).resolve().parents[2]
if str(_BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(_BACKEND_DIR))

from agent import _is_runtime_artifact, excess_declared_paths  # noqa: E402


def test_excess_paths_are_reported():
    """A changed-but-undeclared path is named; declared ones are not."""
    excess = excess_declared_paths(
        ["backend/agent.py", "scripts/ci_gate.sh", "plans/P-1/tasks.json"],
        ["backend/agent.py"],
    )
    assert excess == ["scripts/ci_gate.sh"]


def test_excess_paths_are_empty_when_nothing_changed():
    """No change set means nothing to report."""
    assert excess_declared_paths([], ["backend/agent.py"]) == []


@pytest.mark.parametrize(
    "declaration",
    [
        pytest.param(None, id="none"),
        pytest.param([], id="empty-list"),
        pytest.param(["__UNKNOWN_MODIFICATIONS__"], id="unknown-sentinel"),
        pytest.param(["__NO_FILE_CHANGES__"], id="no-changes-sentinel"),
    ],
)
def test_missing_or_empty_declaration_disables_the_check(declaration):
    """An unusable declaration disables the check — it flags nothing.

    "The task declared nothing" and "the task declared the empty set"
    are different statements, and only the second one would make every
    changed path an excess path. Treating them the same would make the
    gate fire on every task whose ``files_to_modify`` was never filled
    in — which is exactly the task shape the runtime already treats as
    read-only.
    """
    assert excess_declared_paths(["backend/agent.py"], declaration) == []


def test_plan_and_tmp_artifacts_are_excluded():
    """Plan bookkeeping and scratch space are runtime artefacts."""
    assert (
        excess_declared_paths(
            ["plans/P-1/tasks.json", "tmp/x.py", ".pdt/state.json"],
            ["backend/agent.py"],
        )
        == []
    )


def test_locks_and_logs_are_excluded():
    """Lock and log files are runtime artefacts whatever their directory."""
    assert (
        excess_declared_paths(
            ["tasks.lock", "run.log", "backend/agent.py.lock"],
            ["backend/agent.py"],
        )
        == []
    )


def test_paths_are_normalised_and_deduplicated():
    """``./a.py`` and ``a.py`` are one path, and ``\\`` is a separator."""
    assert excess_declared_paths(["./a.py", "a.py", "b.py"], ["a.py"]) == ["b.py"]
    assert excess_declared_paths(["a\\b.py"], ["a/b.py"]) == []


# ---------------------------------------------------------------------------
# The tools' caches
# ---------------------------------------------------------------------------
#
# A repository without a ``.gitignore`` lists every byte-compiled
# module as an untracked file, and the undeclared-write gate reads
# untracked files.  So a task that merely *ran* the test suite —
# importing a module, compiling it, caching the result — produced
# ``pipeline/__pycache__/__init__.cpython-311.pyc`` and was failed for
# it: the gate fired on the tools' bookkeeping, and a gate that always
# fires is a gate that gets switched off.


@pytest.mark.parametrize(
    "path",
    [
        pytest.param("pipeline/__pycache__/__init__.cpython-311.pyc", id="pycache"),
        pytest.param(
            "tests/unit/__pycache__/test_x.cpython-311-pytest-9.0.3.pyc",
            id="pytest-cache-entry",
        ),
        pytest.param("backend/__pycache__/cameras.cpython-311.pyc", id="nested"),
        pytest.param("mod.cpython-311.pyo", id="pyo-suffix"),
        pytest.param(".pytest_cache/v/cache/lastfailed", id="pytest-cache"),
        pytest.param("backend/.pytest_cache/CACHEDIR.TAG", id="nested-pytest-cache"),
        pytest.param(".benchmarks/results.json", id="benchmarks"),
        pytest.param(".mypy_cache/3.11/builtins.data.json", id="mypy-cache"),
        pytest.param("backend/.ruff_cache/0.1.0/manifest.json", id="ruff-cache"),
    ],
)
def test_tool_caches_are_runtime_artifacts(path):
    """The caches the tools write are the tools' bookkeeping."""
    assert _is_runtime_artifact(path) is True


@pytest.mark.parametrize(
    "path",
    [
        pytest.param("pipeline/cameras.py", id="source"),
        pytest.param("backend/agent.py", id="backend-source"),
        pytest.param("backend/tests/unit/test_x.py", id="test-source"),
        pytest.param("reports/renders/01.png", id="artifact"),
    ],
)
def test_source_files_and_deliverables_are_not_runtime_artifacts(path):
    """The rule must not swallow a real deliverable.

    ``pipeline/cameras.py`` is a source file; the ``__pycache__``
    directory beside it is not.  A gate that cannot tell the two apart
    is a gate that either fires on everything or on nothing.
    """
    assert _is_runtime_artifact(path) is False


def test_tool_caches_are_not_excess_paths():
    """A task that ran the test suite did not make an undeclared write."""
    assert (
        excess_declared_paths(
            [
                "pipeline/__pycache__/__init__.cpython-311.pyc",
                "tests/unit/__pycache__/test_x.cpython-311-pytest-9.0.3.pyc",
                ".pytest_cache/v/cache/lastfailed",
                "backend/.ruff_cache/0.1.0/manifest.json",
            ],
            ["backend/agent.py"],
        )
        == []
    )


def test_an_undeclared_source_file_is_still_excess():
    """The cache rule does not soften the rule it sits next to.

    A source file nobody declared is still an undeclared write — that
    is the whole point of the gate, and the caches are an exception,
    not a general amnesty.
    """
    assert (
        excess_declared_paths(
            ["pipeline/cameras.py", "pipeline/__pycache__/cameras.cpython-311.pyc"],
            ["backend/agent.py"],
        )
        == ["pipeline/cameras.py"]
    )
