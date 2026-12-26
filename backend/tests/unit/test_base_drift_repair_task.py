"""The repair task a base-drift conflict turns into.

A verification round that stands on a branch the base has moved past
does not need *more* analysis — it needs the conflict resolved.  The
``repair`` mode turns the conflict report into exactly one executable
task, and that task has to survive two gates:

* the **id shape** the executor recognises (``repair-<seq>``).
  A task whose id falls outside that shape is a task the executor
  never picks up: the round reports "the repair batch drained" while
  the repair is still sitting in the queue.
* the **field allow-list** of ``state.db``.  ``add_task`` *rejects* a
  payload carrying a field it does not know — it does not filter it out
  — so a task with one stray key is a task that cannot be written at
  all.

The builder is a **pure function**: it turns a report into a dict and
stops there.  Writing the task to the database belongs to the repair
channel that already exists, not to this module — a module that both
builds the task and writes it would have two owners for one row.
"""

from __future__ import annotations

import re
import sys
from pathlib import Path

BACKEND_DIR = Path(__file__).resolve().parents[2]
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))

import base_drift  # noqa: E402
from base_drift import (  # noqa: E402
    STATUS_CONFLICTS,
    BaseDriftReport,
    build_conflict_repair_task,
)
from state_machine.repositories.plan_task_repository import (  # noqa: E402
    ALLOWED_STATIC_TASK_FIELDS,
)

PLAN_ID = "p1"
PROJECT_DIR = Path("/tmp/wt")
BASE_SHA = "1a2b3c4d5e6f"


def _report(**over):
    """A conflicting base-drift report, with the given fields replaced."""
    payload = {
        "status": STATUS_CONFLICTS,
        "base_ref": "origin/main",
        "base_sha": BASE_SHA,
        "behind": 2,
        "conflict_files": [{"path": "app.py", "conflict_blocks": 1}],
        "mode": "repair",
    }
    payload.update(over)
    return BaseDriftReport(**payload)


def _task(report=None, **over):
    """Build one repair task from ``report`` (a conflicting one by default)."""
    kwargs = {
        "plan_id": PLAN_ID,
        "project_dir": PROJECT_DIR,
        "round_number": 3,
        "seq": 1,
    }
    kwargs.update(over)
    return build_conflict_repair_task(
        report if report is not None else _report(), **kwargs
    )


def test_task_id_group_and_round():
    """The id is the shape the executor picks up; the group says why.

    ``repair-01`` is the id the repair round writes and the id
    ``verification_loop._is_repair_task_id`` recognises.  The group
    starts with ``repair`` for the same reason — it is the fallback
    marker for rows whose id shape is unusual.

    The id carries the **number**, not the round (2026-11-02): the
    round counter resets, and a reset round reissued the ids the plan
    already owned — the upsert kept their runtime state, so the fresh
    task was born ``completed`` and the round idled.  The round still
    travels with the task, in its own ``round`` field.
    """
    task = _task()

    assert task["id"] == "repair-01"
    assert re.fullmatch(r"repair-\d{2}", task["id"]), task["id"]
    assert task["task_group"] == "repair"
    assert task["round"] == 3
    assert task["failed_vp_id"] == "__base_drift__"
    assert task["priority"] == "P0"


def test_files_to_modify_are_conflict_paths():
    """The change scope is exactly the paths the merge left unmerged.

    A task whose scope names a file nobody has to touch sends the
    executor off to change code that was never in conflict; a task that
    omits a conflicting file leaves the conflict in place and the next
    round reports the very same drift again.
    """
    report = _report(
        conflict_files=[
            {"path": "app.py", "conflict_blocks": 1},
            {"path": "other.py", "conflict_blocks": 2},
        ]
    )

    task = _task(report=report)

    assert task["files_to_modify"] == ["app.py", "other.py"]


def test_description_carries_evidence():
    """The description carries everything the fixer needs, and no more.

    The base ref and SHA say *what* is being merged in, ``behind`` says
    how far the branch drifted, every conflicting file is named with the
    number of conflict blocks in it, and the steps say what a correct
    resolution looks like — merge the base, resolve block by block, keep
    both sides' intent, run the affected tests.

    A description that leaves out the SHA leaves the fixer guessing
    which commit to merge; one that leaves out the block counts leaves
    it guessing how much conflict there is.
    """
    report = _report(
        conflict_files=[
            {"path": "app.py", "conflict_blocks": 1},
            {"path": "other.py", "conflict_blocks": 3},
        ]
    )

    description = _task(report=report)["description"]

    assert "base_ref: origin/main" in description
    assert f"base_sha: {BASE_SHA}" in description
    assert "behind: 2" in description
    assert "app.py 冲突块 1" in description
    assert "other.py 冲突块 3" in description
    # The steps: merge the base, resolve block by block, keep both
    # sides' intent, run the affected tests.
    assert f"git merge {BASE_SHA}" in description
    assert "逐块解决" in description
    assert "保留双方意图" in description
    assert "跑受影响测试" in description


def test_description_names_plan_id():
    """The plan id lands on the first line of the description, and only there.

    The repair task is written into a plan's task queue; a fixer that
    does not know which plan the conflict belongs to cannot report the
    outcome anywhere.  The description is the only place the plan id
    may appear — the task row has no column for it.
    """
    description = _task()["description"]

    lines = description.splitlines()
    assert lines[0] == f"plan={PLAN_ID}", description
    assert description.count(PLAN_ID) == 1, description


def test_only_allowlisted_fields():
    """Every key the builder emits is a key the task table accepts.

    ``add_task`` raises on a payload carrying an unknown field, so a
    single extra key (``status`` is the classic one — it is a runtime
    mirror field owned by ``update_task``) makes the task unwritable.
    """
    task = _task()

    assert set(task).issubset(ALLOWED_STATIC_TASK_FIELDS), sorted(
        set(task) - ALLOWED_STATIC_TASK_FIELDS
    )
    assert "status" not in task


def test_no_conflict_files_returns_none():
    """A report without conflicting files produces no task.

    There is nothing to repair: a task without a change scope sends the
    executor off to "fix" files that were never in conflict.
    """
    assert _task(report=_report(conflict_files=[])) is None


def test_the_builder_never_touches_the_database():
    """This module builds the task; the repair channel writes it.

    The persistence layer has one owner.  A builder that also opened a
    connection would be a second one, and the row it wrote would not
    go through the same validation the repair channel applies.
    """
    source = (BACKEND_DIR / "base_drift.py").read_text(encoding="utf-8")

    for forbidden in ("PlanTaskRepository", "sqlite3", "connection.open"):
        assert forbidden not in source, forbidden


def test_the_description_teaches_the_fixer_how_to_read_a_conflict():
    """The steps say how to *read* a conflict, not only that there is one.

    A fixer that opens a conflicted file sees two sides and no base:
    ``<<<<<<< ours`` above theirs and ``=======`` below, with no
    trace of what the two sides started from.  Without the base it
    cannot tell an intentional change from an accident, and it picks a
    side.  The three index stages (``:1:`` base, ``:2:`` ours, ``:3:``
    theirs), the ``zdiff3`` conflict file that puts the base back
    between the two sides, and ``git log --merge`` are the three ways
    to get that base — and each of them is a command, so each of them
    is named.
    """
    description = _task()["description"]

    assert ":1:<path>" in description
    assert ":2:<path>" in description
    assert ":3:<path>" in description
    assert "zdiff3" in description
    assert "git log --merge -p" in description
    # The stages are named for what they are, not just numbered.
    assert "base" in description and "ours" in description and "theirs" in description


def test_the_description_says_a_resolution_must_be_proved():
    """"已解决" is not evidence; the commands are.

    The failure this prevents is a fixer that resolves a conflict,
    writes "已解决" in the report, and moves on — with one side's
    change silently dropped, or a conflict block still in the file.
    Nothing in the base-drift acceptance condition sees either: the
    merge happened, nothing is unmerged, and the tree is green.  So
    the description names the checks that *do* see them: the leftover
    marker check, the unmerged-index check, the per-block
    ``--remerge-diff`` count against the block count the task states,
    and the two parent-to-result diffs that show each side's change
    survived.
    """
    description = _task()["description"]

    assert "解完必须自证" in description
    assert "git diff --check" in description
    assert "git ls-files -u" in description
    assert "remerge-diff" in description
    assert "grep -cE '^-<<<<<<< '" in description
    assert "git diff <ours> HEAD -- <path>" in description
    assert "git diff <theirs> HEAD -- <path>" in description
    # The generator's own check, for the files a generator owns.
    assert "--check" in description
    # The scope of the testing, so the fixer does not run the suite.
    assert "不跑全仓" in description


def test_the_description_forbids_whole_file_side_picking():
    """Block by block, or the side that lost wins by default.

    Taking one side of the whole file is the resolution that silently
    drops the other side's work — and it is what a fixer does when
    it does not know how to read the conflict.  The description says
    to choose per block, to keep both where both belong, and to stop
    with the conflict text in the report when the two sides are
    semantically exclusive — which is a far better outcome than a
    coin flip.
    """
    description = _task()["description"]

    assert "逐块解决" in description
    assert "保留双方意图" in description
    assert "不许整文件选边" in description
    assert "第三份内容" in description
    assert "语义互斥" in description


def test_the_audit_repair_description_teaches_the_same_self_proof():
    """A merge that failed the audit gets the proof, too.

    The audit-failed fixer starts from a different place — the merge
    is done and its *content* is wrong — but it lands in the same
    place: a rewritten file that has to hold both sides.  So it gets
    the same checks, pointed at the three blobs the audit compared:
    the two parent-to-result diffs, the leftover-marker check against
    the audited merge, the per-block count, and the generator's own
    check.
    """
    report = {
        "status": STATUS_CONFLICTS,
        "base_ref": "origin/main",
        "base_sha": "1234567890abcdef",
        "behind": 1,
        "conflict_files": [{"path": "app.py", "conflict_blocks": 0}],
        "mode": "repair",
        "merge_audit": {
            "merge_sha": "abcdef1234567890",
            "parents": ["p1", "p2"],
            "base": "1234567890abcdef",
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

    description = _task(report=report)["description"]

    # The wording that tells the fixer what kind of task this is.
    assert "不是 git 冲突标记问题" in description
    assert "不要重新 merge" in description
    assert "不要凭空造内容" in description
    assert "问题: " in description
    # The proof.
    assert "改完必须自证" in description
    assert "git diff <ours> HEAD -- <path>" in description
    assert "git diff <theirs> HEAD -- <path>" in description
    assert "git diff --check" in description
    assert "git ls-files -u" in description
    assert "remerge-diff" in description
    assert "不跑全仓" in description


# ---------------------------------------------------------------------------
# What "the affected tests" means
# ---------------------------------------------------------------------------


def _audit_report():
    """A report whose merge was **rejected by the audit**.

    The same builder serves the other repair path, so the audit-failed
    fixer is reached the way production reaches it — through
    ``build_conflict_repair_task``, not by calling the description
    helper directly.
    """
    return {
        "status": STATUS_CONFLICTS,
        "base_ref": "origin/main",
        "base_sha": BASE_SHA,
        "behind": 1,
        "conflict_files": [{"path": "app.py", "conflict_blocks": 0}],
        "mode": "repair",
        "merge_audit": {
            "merge_sha": "abcdef1234567890",
            "parents": ["p1", "p2"],
            "base": BASE_SHA,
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


def test_the_description_defines_what_counts_as_affected():
    """「受影响」has three named classes — not "the whole directory".

    "只跑受影响的测试/门禁，不跑全仓" was a slogan, and the agents
    that ran these repair tasks read it as "run the directory": one of
    them ran ``pytest tests/static_gates/`` twice (177 files, 1500+
    cases, 10-25 minutes each), hit the 60-minute hard timeout and
    spent 130 minutes on a five-file conflict; another ran
    ``tests/static_gates`` (1504 passed) *and* the whole
    ``backend/tests/unit`` (14756 passed) in its first attempt.

    A fixer cannot enumerate "affected" from a slogan, so the
    description now names the three classes it accepts — the conflict
    files themselves, the tests that cover them, and the task's own
    ``test_command`` — and says how to find the second class
    (``grep -rl`` against the static gates).  It also bounds a run
    (5 minutes, 50 collected cases) and forbids the polling loop that
    turns "run the tests" into "wait for the suite".
    """
    description = _task()["description"]

    # The three classes, each named.
    assert "「受影响」" in description
    assert "三类" in description
    assert "冲突文件本身" in description
    assert "直接覆盖冲突文件的测试" in description
    assert "本任务的 `test_command`" in description
    # How the second class is found — and the fact that it is narrow.
    assert "grep -rl <冲突文件路径> backend/tests/static_gates/" in description
    assert "177" in description
    # The bound on a single run.
    assert "5 分钟" in description
    assert "50 条" in description
    # No polling loop in front of a suite that takes 10-25 minutes.
    assert "不许写轮询循环" in description
    # A red light outside this merge is reported, not chased.
    assert "不在本次合并范围内" in description
    assert "baseline A/B" in description


def test_the_description_names_the_whole_directory_runs_that_are_forbidden():
    """The forbidden commands are named one by one, with the reason.

    "不跑全仓" says what must not happen without saying which command
    *is* the whole repository — and the fixer in question ran exactly
    one of them.  So the description enumerates them: the whole
    ``static_gates`` directory, the whole ``unit`` and ``integration``
    directories, the whole test tree, bare ``pytest``, the test
    script, the full CI.  The reason is there too, because a fixer
    that believes the whole suite is cheap will run it.
    """
    description = _task()["description"]

    for command in (
        "`pytest backend/tests/static_gates`",
        "`pytest backend/tests/unit`",
        "`pytest backend/tests/integration`",
        "`pytest backend/tests`",
        "`pytest`",
        "`scripts/run_tests.sh`",
    ):
        assert command in description, command
    assert "完整 CI" in description
    # The reason the whole suite is not run for a merge.
    assert "10–25 分钟" in description
    assert "60 分钟硬超时" in description


def test_both_repair_descriptions_carry_the_same_affected_test_block():
    """Both repair paths get the same criterion, from the same list.

    The ordinary conflict description and the audit-failed one are
    two step-lists in one module, and the sentence they used to share
    was duplicated by hand — which is how the two drift apart.  The
    criterion now lives in one list that both descriptions extend, so
    a fixer who gets the conflict repair and a fixer who gets the
    audit repair are told the same thing.

    The list has a floor on its size: an empty list would satisfy
    "every line is in both descriptions" without saying anything, so
    the floor is what keeps this test from being a tautology.
    """
    block = getattr(base_drift, "_AFFECTED_TEST_SCOPE_LINES", None)

    assert isinstance(block, list), (
        "the affected-test criterion is not a shared list — the two "
        "descriptions would drift apart again"
    )
    assert len(block) >= 8, f"the criterion block is too small to be one: {block}"

    conflict_description = _task()["description"]
    audit_description = _task(report=_audit_report())["description"]

    for line in block:
        assert line in conflict_description, line
        assert line in audit_description, line


def test_both_repair_descriptions_keep_the_judgement_strings():
    """The old wording survives — the criterion is added, not swapped.

    "跑受影响测试" and "不跑全仓" are the strings the existing checks
    read, and they are still the right summary: the criterion block
    says what those words mean, so the words stay.
    """
    for description in (
        _task()["description"],
        _task(report=_audit_report())["description"],
    ):
        assert "跑受影响测试" in description
        assert "不跑全仓" in description
