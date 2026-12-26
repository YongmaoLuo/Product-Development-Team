"""A merge's inherited changes are not this task's undeclared writes.

The accident
------------

The base-drift conflict repair task merges ``origin/main`` into the
plan's branch and resolves the conflicts.  The merge is a normal merge
commit, and the plan declares only the **conflicting** files — the task
is "resolve these N files", not "rewrite the repository".

But a merge does not only bring the conflicts.  It brings the upstream
branch's own commits since the two branches diverged, and those commits
touch files the task never opened.  So the tree after the merge differs
from the attempt's baseline in

* the declared conflict files, and
* the upstream files that came along with the merge.

The undeclared-write gate compared "everything that differs from the
baseline" against the declaration, so the second group was judged as
the task's overstep: the task was failed for a merge it was asked to
make, and the rollback checked the upstream's files back to the
baseline content while ``HEAD`` stayed on the merge commit — a working
tree out of step with its own history.

The fix
-------

``AutonomousAgent._paths_inherited_from_merge`` answers a separate
question from the gate: "did this change come in with a merge, or did
the task write it?"  A path is only excused when the upstream side
really changed it since the branch point **and** its content is still
exactly what the **merge commit** produced for it.  The task's own
edit on top of the merge differs from the merge commit, so it stays in
the change set and is judged exactly as before.

The merge commit — not the upstream parent — is the right yardstick,
because the merge commit is what the merge *made*.  A file **both**
sides changed is not the upstream parent's content: it is the blend
``git merge`` produced out of the two sides, and that blend is the
merge's own work.  Measured against the upstream parent, the blend
looked like the task's overstep: the task was failed for a merge it was
asked to make, and the rollback put the file back to its pre-merge
content while ``HEAD`` stayed on the merge commit — a working tree out
of step with its own history.  The three shapes the merge commit
produced all count as inherited: the upstream's own change, the blend
of a file both sides changed, and a conflict the merge resolved.

Why every test that drives the gate needs a negative control
-------------------------------------------------------------

A test that only asserts the happy path — "the merge is not blamed"
— passes for the wrong reason just as easily as for the right one: a
gate that returned ``[]`` unconditionally, a filter that excused
everything, or a change set that was computed wrongly and happened to
be empty, would all satisfy it.  The accident this file pins is
exactly a gate that *did* return a non-empty list — so the proof that
the fix works has to be paired with the proof that the gate still
fires.  Every case below that drives
``_undeclared_writes_this_attempt`` is therefore paired with a case
that must still be reported: the task's own undeclared write, the
task's own edit on top of a merged file, and the task's own edit on
top of a file the merge added.  If the whole gate went quiet, those
cases go red.

The negative control for the fix itself is run outside this file: the
merge-inheritance wiring is removed from
``_undeclared_writes_this_attempt``, and the positive case below is
required to go red.
"""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path
from unittest.mock import MagicMock

import pytest

BACKEND_DIR = Path(__file__).resolve().parents[2]
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))

from agent import AutonomousAgent  # noqa: E402
from task import SubTask  # noqa: E402

#: The file the task declares, and the file the two branches conflict on.
CONFLICT = "conflict.txt"

#: A file the upstream branch changed and the task never declared.
UPSTREAM_ONLY = "upstream_only.py"

#: A file the upstream branch added and the task never declared.
UPSTREAM_NEW = "upstream_new.py"

#: A file **both** branches changed, without conflicting — git merges
#: the two changes into a blend that is neither side's content.
BOTH_SIDES = "both_sides.py"

#: The content of :data:`BOTH_SIDES` at the three points of the
#: fixture.  Each side changes a **different** line, so ``git merge``
#: blends them automatically instead of conflicting — the file has to
#: merge cleanly, or the fixture is not the accident it claims to be.
BOTH_SIDES_BASE = "base\nshared\ntail\n"
BOTH_SIDES_UPSTREAM = "upstream change\nshared\ntail\n"
BOTH_SIDES_FEAT = "base\nshared\nfeat change\n"

#: What the merge produces out of the two sides' changes.
BOTH_SIDES_MERGED = "upstream change\nshared\nfeat change\n"

#: The task id the plan uses for a base-drift conflict repair task.
TASK_ID = "repair-97"


def _git(repo: Path, *args: str) -> str:
    result = subprocess.run(
        ["git", *args],
        cwd=str(repo),
        check=True,
        capture_output=True,
        text=True,
    )
    return result.stdout.strip()


def _merge(repo: Path, branch: str, message: str) -> None:
    """Merge ``branch`` into the current branch, expecting a conflict.

    The merge is expected to conflict — that is the situation the
    fixture is about, and ``git merge`` exits non-zero when it does.
    The conflict is expected on :data:`CONFLICT` **and nowhere else**:
    the file both sides changed has to merge automatically, or the
    fixture is not the accident it claims to be.
    """
    result = subprocess.run(
        ["git", "merge", branch, "-m", message],
        cwd=str(repo),
        check=False,
        capture_output=True,
        text=True,
    )
    assert result.returncode != 0, (
        "the fixture must produce a conflict on "
        f"{CONFLICT}: git merge said {result.stdout.strip()}"
    )
    conflicted = [
        line.strip()
        for line in _git(repo, "diff", "--name-only", "--diff-filter=U").splitlines()
        if line.strip()
    ]
    assert conflicted == [CONFLICT], (
        f"only {CONFLICT} may conflict in this fixture; git also "
        f"conflicted on {conflicted}"
    )


def _make_task(task_id: str = TASK_ID):
    """A task that declares exactly the conflict file."""
    return SubTask(
        id=task_id,
        title="Merge origin/main and resolve the conflicts",
        description="Resolve the conflicting files; touch nothing else.",
        test_command="",
        files_to_modify=[CONFLICT],
    )


def _make_agent(repo: Path):
    """A minimal ``AutonomousAgent`` skeleton over ``repo``.

    Built with ``__new__`` on purpose: the production constructor is
    heavyweight, and the filters under test need nothing but the
    project dir, a logger and a lock broker.
    """
    agent = AutonomousAgent.__new__(AutonomousAgent)
    agent.project_dir = repo
    agent.logger = MagicMock()
    agent._active_lock_broker = lambda: None
    return agent


def _build_repo(root: Path) -> None:
    """Build the two branches the accident happens on.

    * the base commit holds the files both branches start from;
    * the ``upstream`` branch holds the upstream's own work — one file
      changed, one file added, a conflicting edit to the declared
      file, and its own edit to the file both sides change;
    * the current branch holds **our** work — a conflicting edit to the
      declared file, and our own edit to the same both-sides file.
      That commit is the attempt's baseline.
    """
    (root / CONFLICT).write_text("base\n", encoding="utf-8")
    (root / UPSTREAM_ONLY).write_text("base\n", encoding="utf-8")
    (root / BOTH_SIDES).write_text(BOTH_SIDES_BASE, encoding="utf-8")
    _git(root, "add", "-A")
    _git(root, "commit", "-q", "-m", "base")

    _git(root, "checkout", "-q", "-b", "upstream")
    (root / CONFLICT).write_text("upstream conflict\n", encoding="utf-8")
    (root / UPSTREAM_ONLY).write_text("upstream changed\n", encoding="utf-8")
    (root / UPSTREAM_NEW).write_text("new\n", encoding="utf-8")
    (root / BOTH_SIDES).write_text(BOTH_SIDES_UPSTREAM, encoding="utf-8")
    _git(root, "add", "-A")
    _git(root, "commit", "-q", "-m", "upstream work")

    _git(root, "checkout", "-q", "-")
    (root / CONFLICT).write_text("feat conflict\n", encoding="utf-8")
    (root / BOTH_SIDES).write_text(BOTH_SIDES_FEAT, encoding="utf-8")
    _git(root, "add", "-A")
    _git(root, "commit", "-q", "-m", "feat work")


@pytest.fixture()
def merged_repo(tmp_path: Path):
    """A repo where the task merged the upstream branch into its own.

    Yields the repo and the attempt's baseline — the commit on our own
    side that the merge was made on top of.
    """
    root = tmp_path / "repo"
    root.mkdir(parents=True)
    _git(root, "init", "-q")
    _git(root, "config", "user.email", "gate@example.com")
    _git(root, "config", "user.name", "merge inheritance")
    _build_repo(root)
    baseline = _git(root, "rev-parse", "HEAD")

    _merge(root, "upstream", f"[task-{TASK_ID}] merge")
    (root / CONFLICT).write_text("resolved\n", encoding="utf-8")
    _git(root, "add", CONFLICT)
    _git(root, "commit", "-q", "-m", f"[task-{TASK_ID}] merge")

    return root, baseline


@pytest.fixture()
def plain_repo(tmp_path: Path):
    """A repo with no merge in it at all — the baseline for the
    negative controls that must keep firing."""
    root = tmp_path / "repo"
    root.mkdir(parents=True)
    _git(root, "init", "-q")
    _git(root, "config", "user.email", "gate@example.com")
    _git(root, "config", "user.name", "merge inheritance")
    _build_repo(root)
    return root, _git(root, "rev-parse", "HEAD")


# ---------------------------------------------------------------------------
# The accident, reproduced.
# ---------------------------------------------------------------------------


def test_the_merge_is_not_blamed_for_the_files_it_brought_in(merged_repo):
    """The upstream's files came with the merge; the task wrote neither.

    This is the accident: the task did exactly what it was asked
    (merge, resolve the conflict) and was failed for the upstream's
    files.  Without the merge-inheritance filter the gate reports
    ``upstream_only.py`` and ``upstream_new.py``.
    """
    repo, baseline = merged_repo
    agent = _make_agent(repo)
    task = _make_task()

    excess = agent._undeclared_writes_this_attempt(task, baseline)

    assert excess == [], (
        "a merge's inherited changes were judged as this task's "
        f"undeclared writes: {excess}"
    )


def test_a_file_both_sides_changed_is_the_merge_s_own_work(merged_repo):
    """The merge's blend is the merge's work, not the task's overstep.

    Both branches changed ``both_sides.py`` without conflicting, so
    ``git merge`` blended the two changes into content that is neither
    the upstream parent's nor this branch's.  That blend is what the
    merge commit produced, so it is inherited: the task never opened
    the file, and the gate must not fail the task for it.
    """
    repo, baseline = merged_repo
    agent = _make_agent(repo)
    task = _make_task()

    content = (repo / BOTH_SIDES).read_text(encoding="utf-8")
    assert content == BOTH_SIDES_MERGED, (
        "the fixture must produce git's blend of the two sides' changes, "
        f"not {content!r}"
    )

    changed = agent._changed_paths_since(task, baseline)
    inherited = agent._paths_inherited_from_merge(task, baseline, changed)

    assert BOTH_SIDES in inherited, (
        "a file both sides changed was not recognised as the merge's "
        f"own content: {inherited}"
    )

    excess = agent._undeclared_writes_this_attempt(task, baseline)

    assert excess == [], (
        "a file both sides changed was judged as this task's undeclared "
        f"writes: {excess}"
    )


def test_the_inherited_set_names_what_the_merge_commit_produced(merged_repo):
    """The filter separates "came in with the merge" from "the task wrote it".

    The upstream's own changed and added files are inherited, and so is
    the file both sides changed — all three are what the merge commit
    produced.  The conflicting file is inherited too: the merge commit
    carries the resolution the task committed together with the merge,
    and the working tree still holds that content, so the file is the
    merge's rather than an overstep.  What the task wrote *after* the
    merge is not inherited — the negative control below pins that.
    """
    repo, baseline = merged_repo
    agent = _make_agent(repo)
    task = _make_task()
    changed = agent._changed_paths_since(task, baseline)

    inherited = agent._paths_inherited_from_merge(task, baseline, changed)

    assert UPSTREAM_ONLY in inherited, inherited
    assert UPSTREAM_NEW in inherited, inherited
    assert BOTH_SIDES in inherited, inherited
    assert CONFLICT in inherited, (
        "the resolved conflict is what the merge commit produced, so it "
        "stays inherited until the task edits it again"
    )


def test_the_task_own_edit_on_the_resolved_conflict_is_not_inherited(
    merged_repo,
):
    """Editing the conflict file after the merge is the task's own write.

    The conflict file is inherited while it still holds the merge
    commit's content.  The moment the task edits it on top of the
    merge, it is the task's content again.
    """
    repo, baseline = merged_repo
    (repo / CONFLICT).write_text("resolved again\n", encoding="utf-8")
    agent = _make_agent(repo)
    task = _make_task()
    changed = agent._changed_paths_since(task, baseline)

    inherited = agent._paths_inherited_from_merge(task, baseline, changed)

    assert CONFLICT not in inherited, (
        "the task's own edit on top of the merge was excused: "
        f"{inherited}"
    )
    # The file is declared, so the gate does not call it undeclared —
    # it is simply no longer the merge's own content.
    excess = agent._undeclared_writes_this_attempt(task, baseline)
    assert CONFLICT not in excess, excess


def test_the_inheritance_is_logged(merged_repo):
    """The exclusion is written down, so a reader can see what was let go."""
    repo, baseline = merged_repo
    agent = _make_agent(repo)
    task = _make_task()

    agent._undeclared_writes_this_attempt(task, baseline)

    events = [
        call.args[0]
        for call in agent.logger.info.call_args_list
        if call.args
    ]
    assert "task_undeclared_write_inherited_from_merge" in events, events


# ---------------------------------------------------------------------------
# The negative controls: the gate still has to fire.
# ---------------------------------------------------------------------------


def test_the_task_own_edit_on_a_merged_file_is_still_undeclared(merged_repo):
    """Editing an upstream file on top of the merge is the task's write.

    The upstream's file is excused only while its content is exactly
    the upstream parent's.  The moment the task edits it, the content
    differs and the path goes back into the change set.
    """
    repo, baseline = merged_repo
    (repo / UPSTREAM_ONLY).write_text("the task's own edit\n", encoding="utf-8")
    agent = _make_agent(repo)
    task = _make_task()

    excess = agent._undeclared_writes_this_attempt(task, baseline)

    assert UPSTREAM_ONLY in excess, (
        "the task's own edit on top of a merged file was excused: "
        f"{excess}"
    )
    # The file the task did NOT touch is still excused — the filter
    # excuses the path, not the whole merge.
    assert UPSTREAM_NEW not in excess, excess


def test_the_task_own_edit_on_a_file_both_sides_changed_is_still_undeclared(
    merged_repo,
):
    """Editing the merge's blend on top of the merge is the task's write.

    The blend is inherited while it is still what the merge commit
    produced.  An edit on top of it — in the working tree, not yet
    committed — is the task's own write, and the gate has to say so.
    """
    repo, baseline = merged_repo
    (repo / BOTH_SIDES).write_text("the task's own edit\n", encoding="utf-8")
    agent = _make_agent(repo)
    task = _make_task()

    excess = agent._undeclared_writes_this_attempt(task, baseline)

    assert BOTH_SIDES in excess, (
        "the task's own edit on top of a both-sides-changed file was "
        f"excused: {excess}"
    )


def test_the_task_own_commit_on_a_file_both_sides_changed_is_still_undeclared(
    merged_repo,
):
    """Same rule when the task's edit is committed and the tree is clean.

    A clean working tree is not evidence that nobody wrote: the edit
    can be committed.  The comparison is against the merge commit, so a
    commit made after the merge still differs from it and the path is
    the task's own write.
    """
    repo, baseline = merged_repo
    (repo / BOTH_SIDES).write_text("the task's own edit\n", encoding="utf-8")
    _git(repo, "add", BOTH_SIDES)
    _git(repo, "commit", "-q", "-m", f"[task-{TASK_ID}] my own edit")
    agent = _make_agent(repo)
    task = _make_task()

    excess = agent._undeclared_writes_this_attempt(task, baseline)

    assert BOTH_SIDES in excess, (
        "the task's own commit on top of a both-sides-changed file was "
        f"excused: {excess}"
    )


def test_the_task_own_edit_on_a_file_the_merge_added_is_still_undeclared(
    merged_repo,
):
    """Same rule for a file the upstream branch *added*.

    The upstream's added file is inherited as long as nobody touched
    it; editing it on top of the merge makes it the task's write.
    """
    repo, baseline = merged_repo
    (repo / UPSTREAM_NEW).write_text("the task's own edit\n", encoding="utf-8")
    agent = _make_agent(repo)
    task = _make_task()

    excess = agent._undeclared_writes_this_attempt(task, baseline)

    assert UPSTREAM_NEW in excess, (
        "the task's own edit on top of a merged-in file was excused: "
        f"{excess}"
    )


def test_a_new_undeclared_file_next_to_the_merge_is_still_undeclared(
    merged_repo,
):
    """A file the task wrote itself is still the task's overstep."""
    repo, baseline = merged_repo
    (repo / "stray.py").write_text("mine\n", encoding="utf-8")
    agent = _make_agent(repo)
    task = _make_task()

    excess = agent._undeclared_writes_this_attempt(task, baseline)

    assert "stray.py" in excess, excess


def test_a_plain_undeclared_write_without_any_merge_is_still_undeclared(
    plain_repo,
):
    """Without a merge there is nothing to inherit, so nothing is excused."""
    repo, baseline = plain_repo
    (repo / "undeclared_by_me.py").write_text("mine\n", encoding="utf-8")
    _git(repo, "add", "undeclared_by_me.py")
    _git(repo, "commit", "-q", "-m", f"[task-{TASK_ID}] my own stray write")
    agent = _make_agent(repo)
    task = _make_task()

    excess = agent._undeclared_writes_this_attempt(task, baseline)

    assert "undeclared_by_me.py" in excess, excess


# ---------------------------------------------------------------------------
# The filter's own answers.
# ---------------------------------------------------------------------------


def test_no_merge_commit_excludes_nothing(plain_repo):
    """A repository with no merge commit has nothing to inherit."""
    repo, baseline = plain_repo
    agent = _make_agent(repo)
    task = _make_task()

    inherited = agent._paths_inherited_from_merge(
        task, baseline, [UPSTREAM_ONLY, UPSTREAM_NEW]
    )

    assert inherited == set(), inherited


def test_no_baseline_excludes_nothing(merged_repo):
    """Without a baseline there is no range to look for merges in."""
    repo, _baseline = merged_repo
    agent = _make_agent(repo)
    task = _make_task()

    inherited = agent._paths_inherited_from_merge(
        task, "", [UPSTREAM_ONLY, UPSTREAM_NEW]
    )

    assert inherited == set(), inherited


def test_no_paths_excludes_nothing(merged_repo):
    """Nothing to look for, nothing to exclude."""
    repo, baseline = merged_repo
    agent = _make_agent(repo)
    task = _make_task()

    inherited = agent._paths_inherited_from_merge(task, baseline, [])

    assert inherited == set(), inherited


def test_a_path_the_upstream_never_changed_is_not_inherited(merged_repo):
    """Inheritance needs the upstream side to have changed the path.

    A file the task changed itself is not "inherited", even when a
    merge commit sits in the range: the upstream never touched it.
    """
    repo, baseline = merged_repo
    (repo / "task_own.py").write_text("mine\n", encoding="utf-8")
    agent = _make_agent(repo)
    task = _make_task()

    inherited = agent._paths_inherited_from_merge(
        task, baseline, ["task_own.py"]
    )

    assert "task_own.py" not in inherited, inherited
