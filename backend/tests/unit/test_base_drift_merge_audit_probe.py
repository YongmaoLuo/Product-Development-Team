"""The audit repair's probe must ask the **audit's** verdict, not "is the merge in?".

**The failure this file exists to prevent** (2026-12-27).  A merge
whose *result* the merge-result audit rejected became a repair task
through the same channel as an ordinary conflict repair — and it was
given the same probe:

    git merge-base --is-ancestor <base> HEAD && test -z "$(git ls-files -u)"

That probe answers "is the merge done?".  For an **audit** repair the
merge was already done **when the task was born**: the base was in and
nothing was left unmerged.  So the probe was green on the very tree the
task had to fix, the pre-flight
(``agent.py::_preflight_test_command_skip``) read green as "already
done", skipped the subagent, and the next round built the very same
repair task again.  Production: 123 rounds of "the merge is done" on a
merge whose result was wrong, from 00:29 to 00:47 on 2026-12-27.

What is pinned here:

* the audit repair's probe is **red** when the audit's own record says
  the current HEAD failed — so the pre-flight cannot skip the task;
* it is **green** only when the record says the current HEAD passed;
* it is **red** when the record has no entry for the current HEAD, and
  when the record cannot be read at all — fail closed, because a probe
  that cannot read its evidence must not say "done";
* the **conflict** repair's probe is unchanged — the two tasks are not
  the same task and must not be given the same criterion;
* an audit repair with **no plan directory** carries no probe at all,
  which is the safe side: a task with no ``test_command`` is never
  skipped by the pre-flight.

The probe is run for real, in a real temporary git repository: it is a
shell command, and a probe that only looks right on paper is exactly
the kind of probe that is wrong in production.
"""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

_BACKEND_DIR = Path(__file__).resolve().parent.parent.parent
if str(_BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(_BACKEND_DIR))

import base_drift  # noqa: E402
from base_drift import STATUS_CONFLICTS, BaseDriftReport  # noqa: E402


PLAN_ID = "plan-1"
BASE_REF = "origin/main"

#: The conflict repair's probe — unchanged by this work, and pinned
#: here so that the audit probe cannot quietly take its place.
CONFLICT_PROBE = (
    'git merge-base --is-ancestor abc123 HEAD && test -z "$(git ls-files -u)"'
)


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _git(repo: Path, *args: str) -> str:
    proc = subprocess.run(
        ["git", *args], cwd=str(repo), capture_output=True, text=True,
        check=True,
    )
    return (proc.stdout or "").strip()


def _repo_with_a_merge(tmp_path: Path) -> tuple[Path, str, str]:
    """A repository with one merge in it.

    Returns ``(repo, base_sha, head_sha)``: the commit the base was
    merged in at, and the HEAD the merge left behind.
    """
    repo = tmp_path / "repo"
    repo.mkdir(parents=True, exist_ok=True)
    _git(repo, "init", "-q", "-b", "main")
    _git(repo, "config", "user.email", "t@example.com")
    _git(repo, "config", "user.name", "t")
    (repo / "f.txt").write_text("base\n", encoding="utf-8")
    _git(repo, "add", "f.txt")
    _git(repo, "commit", "-qm", "base")
    base_sha = _git(repo, "rev-parse", "HEAD")
    _git(repo, "checkout", "-qb", "feature")
    (repo / "f.txt").write_text("feature\n", encoding="utf-8")
    _git(repo, "commit", "-qam", "feature")
    _git(repo, "checkout", "-q", "main")
    (repo / "g.txt").write_text("main\n", encoding="utf-8")
    _git(repo, "add", "g.txt")
    _git(repo, "commit", "-qm", "main")
    _git(repo, "checkout", "-q", "feature")
    _git(repo, "merge", "--no-ff", "-m", "Merge main into feature", "main")
    return repo, base_sha, _git(repo, "rev-parse", "HEAD")


def _audit_report(base_sha: str = "abc123") -> dict:
    """A report whose merge was **rejected by the audit**.

    The same shape production produces: the merge is done, and what is
    wrong is its content.
    """
    return {
        "status": STATUS_CONFLICTS,
        "base_ref": BASE_REF,
        "base_sha": base_sha,
        "behind": 1,
        "conflict_files": [{"path": "app.py", "conflict_blocks": 0}],
        "mode": "repair",
        "merge_audit": {
            "merge_sha": "abcdef1234567890",
            "parents": ["p1", "p2"],
            "base": base_sha,
            "head": "head1",
            "verdict": "fail",
            "reason": "review_failed",
            "summary": "the merge replaced a curated list",
            "files": [{
                "path": "app.py",
                "category": "synthesized",
                "problems": ["the result is content neither side wrote"],
                "evidence": "diff base→result has 1261 entries",
            }],
        },
    }


def _conflict_report() -> dict:
    """A report of an ordinary merge conflict."""
    return {
        "status": STATUS_CONFLICTS,
        "base_ref": BASE_REF,
        "base_sha": "abc123",
        "behind": 1,
        "conflict_files": [{"path": "app.py", "conflict_blocks": 1}],
        "mode": "repair",
    }


def _task(report, plan_dir=None):
    kwargs = {
        "plan_id": PLAN_ID,
        "project_dir": Path("/repo"),
        "round_number": 1,
        "seq": 1,
    }
    if plan_dir is not None:
        kwargs["plan_dir"] = plan_dir
    return base_drift.build_conflict_repair_task(report, **kwargs)


def _write_record(plan_dir: Path, *, head: str, status: str) -> None:
    plan_dir.mkdir(parents=True, exist_ok=True)
    (plan_dir / "merge_audit.json").write_text(
        json.dumps({
            "schema_version": 1,
            "merges": {
                "m1": {
                    "merge_sha": "m1",
                    "head": head,
                    "status": status,
                },
            },
        }),
        encoding="utf-8",
    )


def _run_probe(command: str, repo: Path) -> int:
    """Run the probe the way the pre-flight runs it: in the work tree."""
    proc = subprocess.run(
        command, cwd=str(repo), shell=True, capture_output=True, text=True,
    )
    return proc.returncode


# ---------------------------------------------------------------------------
# The conflict repair is untouched
# ---------------------------------------------------------------------------


def test_the_conflict_repair_keeps_its_own_probe(tmp_path):
    """A conflict repair is done when the merge is in and nothing is left
    unmerged — that is the whole of its criterion.

    The audit probe must not take its place: the audit's verdict says
    nothing about a conflict.
    """
    task = _task(_conflict_report())

    assert task["test_command"] == CONFLICT_PROBE


def test_a_conflict_repair_needs_no_plan_directory(tmp_path):
    """The conflict probe reads no record, so it needs no plan directory."""
    task = _task(_conflict_report())

    assert task["test_command"] == CONFLICT_PROBE


# ---------------------------------------------------------------------------
# The audit repair's probe
# ---------------------------------------------------------------------------


def test_the_audit_repair_carries_a_probe_of_its_own(tmp_path):
    """The audit repair's probe asks more than the conflict probe does.

    It is the conflict probe **and** the audit's verdict on the current
    HEAD — the two facts that make up this task's own criterion.
    """
    plan_dir = tmp_path / "plan"
    task = _task(_audit_report(), plan_dir=plan_dir)

    command = task["test_command"]
    assert command.startswith(CONFLICT_PROBE)
    assert str(plan_dir / "merge_audit.json") in command


def test_the_audit_probe_is_red_while_the_audit_says_the_head_failed(tmp_path):
    """The task is born with a failed audit on this HEAD → the probe is red.

    A green probe here is what made the pre-flight skip the task: the
    task was declared done on the very tree it had to fix, and the round
    built it again — 123 times.
    """
    repo, base_sha, head_sha = _repo_with_a_merge(tmp_path)
    plan_dir = tmp_path / "plan"
    _write_record(plan_dir, head=head_sha, status="review_failed")

    task = _task(_audit_report(base_sha), plan_dir=plan_dir)

    assert _run_probe(task["test_command"], repo) != 0


def test_the_audit_probe_is_green_once_the_audit_passed_this_head(tmp_path):
    """The audit approved the tree that is on disk → the task is done.

    The entry is keyed by the HEAD it was reviewed against, so the probe
    looks the current HEAD up: a pass on this HEAD is the only thing
    that can say "this merge's result is right".
    """
    repo, base_sha, head_sha = _repo_with_a_merge(tmp_path)
    plan_dir = tmp_path / "plan"
    _write_record(plan_dir, head=head_sha, status="review_passed")

    task = _task(_audit_report(base_sha), plan_dir=plan_dir)

    assert _run_probe(task["test_command"], repo) == 0


def test_the_audit_probe_is_red_when_the_record_has_no_entry_for_this_head(
    tmp_path,
):
    """A pass on some *other* HEAD says nothing about this one.

    The fixer commits, so the HEAD moves; the old pass is about a tree
    that is no longer on disk.  Fail closed.
    """
    repo, base_sha, head_sha = _repo_with_a_merge(tmp_path)
    plan_dir = tmp_path / "plan"
    _write_record(plan_dir, head="0" * 40, status="review_passed")

    task = _task(_audit_report(base_sha), plan_dir=plan_dir)

    assert _run_probe(task["test_command"], repo) != 0


def test_the_audit_probe_is_red_when_the_record_cannot_be_read(tmp_path):
    """No record at all → red.

    A probe that cannot read its evidence must not say "done": that is
    the one answer that would let the round skip the work again.
    """
    repo, base_sha, head_sha = _repo_with_a_merge(tmp_path)
    plan_dir = tmp_path / "plan"
    plan_dir.mkdir(parents=True, exist_ok=True)

    task = _task(_audit_report(base_sha), plan_dir=plan_dir)

    assert _run_probe(task["test_command"], repo) != 0


def test_the_audit_probe_is_red_when_the_audit_could_not_settle_it(tmp_path):
    """``inconclusive`` is not a pass — the audit failed to answer."""
    repo, base_sha, head_sha = _repo_with_a_merge(tmp_path)
    plan_dir = tmp_path / "plan"
    _write_record(plan_dir, head=head_sha, status="inconclusive")

    task = _task(_audit_report(base_sha), plan_dir=plan_dir)

    assert _run_probe(task["test_command"], repo) != 0


def test_an_audit_repair_without_a_plan_directory_carries_no_probe(tmp_path):
    """No plan directory → no record to read → **no probe**.

    A probe that could not be built must not be replaced by one that
    always passes.  A task with no ``test_command`` is never skipped by
    the pre-flight, which is the safe side: the work gets done.
    """
    task = _task(_audit_report())

    assert "test_command" not in task


def test_the_record_file_name_is_the_one_the_audit_writes(tmp_path):
    """The probe reads the file the audit actually writes.

    Two modules that must not import each other (``merge_audit`` imports
    ``base_drift``) cannot share the constant by import — so the names
    are asserted to be the same string instead.
    """
    import merge_audit

    assert base_drift.MERGE_AUDIT_RECORD_FILENAME == merge_audit.RECORD_FILENAME
