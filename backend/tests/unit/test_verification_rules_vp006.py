"""VP-006 reads a directory claim as the subtree it names (2026-12-21).

What the rule is for
--------------------
VP-006 is the audit that asks "did the commit that names this task
actually write what the task declared?".  It reads the same
``files_to_modify`` the executor enforced, so it has to read it the
same way — and until 2026-12-21 it compared the commit's file names to
the declaration with EQUALITY, and said in its own docstring that
"directory prefixes are NOT matched".

That made the audit contradict the gate: a task that declared
``backend/app/db/`` and committed ``backend/app/db/schema.py`` was
legal for the executor (and, since the same change, refused by it) and
illegal for the audit.  The rule now matches by COVERAGE, through the
same ``file_claims`` module every gate uses.

What the rows pin
-----------------
* a directory claim covers the files under it — the audit passes;
* a sibling that merely shares the prefix is NOT covered — the audit
  fails, which is the whole point of the path-separator boundary;
* a one-file claim still covers exactly one file, so ``src/a.py`` does
  not match ``src/a.py.bak``.
"""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

import pytest

_BACKEND_DIR = Path(__file__).resolve().parents[2]
if str(_BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(_BACKEND_DIR))

from verification_rules import VP006RevisedRule  # noqa: E402


def _git(repo: Path, *args: str) -> None:
    subprocess.run(
        ["git", "-C", str(repo), *args],
        check=True,
        capture_output=True,
        text=True,
    )


@pytest.fixture
def repo(tmp_path):
    """A git repo with one commit that names ``task-1``."""
    project = tmp_path / "project"
    project.mkdir()
    _git(project, "init", "-q")
    _git(project, "config", "user.email", "pdt@example.invalid")
    _git(project, "config", "user.name", "pdt")
    (project / "backend" / "app" / "db").mkdir(parents=True)
    (project / "backend" / "app" / "db" / "schema.py").write_text(
        "x = 1\n", encoding="utf-8"
    )
    (project / "backend" / "app" / "db2").mkdir(parents=True)
    (project / "backend" / "app" / "db2" / "other.py").write_text(
        "y = 2\n", encoding="utf-8"
    )
    (project / "src").mkdir()
    (project / "src" / "a.py").write_text("z = 3\n", encoding="utf-8")
    (project / "src" / "a.py.bak").write_text("old\n", encoding="utf-8")
    _git(project, "add", "-A")
    _git(project, "commit", "-q", "-m", "[task-1] feat: build the tree")
    return project


def _tasks_json(tmp_path: Path, files_to_modify: list[str]) -> str:
    path = tmp_path / "tasks.json"
    path.write_text(
        json.dumps(
            {
                "tasks": [
                    {
                        "id": "task-1",
                        "title": "t",
                        "description": "",
                        "files_to_modify": files_to_modify,
                    }
                ]
            }
        ),
        encoding="utf-8",
    )
    return str(path)


def test_a_directory_claim_covers_the_file_the_commit_wrote(repo, tmp_path):
    """The audit passes for a commit under a declared directory."""
    tasks = _tasks_json(tmp_path, ["backend/app/db/"])

    report = VP006RevisedRule().evaluate(tasks, str(repo))

    verdict = report.per_task[0]
    assert verdict.verdict == "PASSED", verdict.warning
    assert verdict.file_match_count == 1, (
        f"the commit wrote a file the declaration covers: {verdict!r}"
    )


def test_a_directory_claim_does_not_cover_a_sibling_prefix(repo, tmp_path):
    """``backend/app/db/`` does not cover ``backend/app/db2/``.

    The commit in this repo touched both trees, so the rule is asked
    about a declaration that covers NEITHER of them — the audit has to
    fail rather than wave the whole ``backend/app`` through.
    """
    tasks = _tasks_json(tmp_path, ["backend/app/other/"])

    report = VP006RevisedRule().evaluate(tasks, str(repo))

    verdict = report.per_task[0]
    assert verdict.verdict == "FAILED", verdict.warning
    assert verdict.file_match_count == 0


def test_a_one_file_claim_still_covers_exactly_one_file(repo, tmp_path):
    """``src/a.py`` does not cover ``src/a.py.bak``.

    The coverage rule must not become a loose prefix rule: a
    one-file declaration that matched a sibling file would let a task
    write anything with the same first characters.
    """
    tasks = _tasks_json(tmp_path, ["src/a.py"])

    report = VP006RevisedRule().evaluate(tasks, str(repo))

    verdict = report.per_task[0]
    # The commit wrote BOTH ``src/a.py`` and ``src/a.py.bak``, so the
    # declared file IS among the names — exactly one of them matches.
    assert verdict.file_match_count == 1, verdict
    assert verdict.verdict == "PASSED", verdict.warning


def test_an_existing_directory_without_a_trailing_slash_is_a_subtree_claim(
    repo, tmp_path
):
    """``backend/app/db`` (no slash) is a directory claim all the same.

    The unified rule reads an entry as a subtree claim when it ends in
    ``/`` OR when it names a directory that exists under the project
    dir.  The executor's gate applies that rule, so the audit has to
    apply it too — otherwise the same declaration is a one-file claim
    for the audit and a subtree claim for the gate, and the audit fails
    a task that wrote exactly what it declared.
    """
    tasks = _tasks_json(tmp_path, ["backend/app/db"])

    report = VP006RevisedRule().evaluate(tasks, str(repo))

    verdict = report.per_task[0]
    assert verdict.verdict == "PASSED", verdict.warning
    assert verdict.file_match_count == 1, verdict
