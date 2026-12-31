"""The empty-diff gate must see a deliverable the sub-agent COMMITTED.

Background
----------
2026-12-22: the content-hub plan (``20261221-content-hub-1.-RESTf``) failed
at 02:15 with an empty diff.  The sub-agent had done the work and
COMMITTED it — so the working tree was clean, ``get_changed_files()``
(which reports *uncommitted* changes only) answered "nothing", and the
executor called a finished task a task that "produced nothing".

Two facts were invisible to the gate:

1. **A committed change is not an uncommitted one.**
   :meth:`git_manager.GitManager.get_changed_files` reports
   ``index.diff(None)`` plus ``untracked_files`` — the working tree, not
   the history.  The question the gate should have asked is "what
   changed since this attempt's baseline", which counts a commit too.

2. **A refused-write marker outlives its attempt.**  The Edit/Write
   guard records every refused path in a per-TASK file under the system
   temp dir, and the executor reads that file back when it classifies a
   failure.  The FILE is per task; the FACT it carries is per attempt.
   A marker left by attempt 1 was therefore read back as attempt 2's
   own fact, and the task was classified as an undeclared write it
   never made — with the retry hint pointing at the wrong mistake.

These tests drive the REAL ``_execute_task_with_retry`` against a REAL
(tmp) git repository, because a gate that only exists in a copy of the
branch cannot be observed — the same lesson
``test_undeclared_write_gate_enforced.py`` records for the
undeclared-write gate.
"""

from __future__ import annotations

import json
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


def _git(repo: Path, *args: str) -> None:
    subprocess.run(
        ["git", *args],
        cwd=str(repo),
        check=True,
        capture_output=True,
        text=True,
    )


@pytest.fixture()
def repo(tmp_path: Path) -> Path:
    """A tiny git repository holding one committed file."""
    root = tmp_path / "repo"
    root.mkdir()
    (root / "README.md").write_text("base\n", encoding="utf-8")
    _git(root, "init", "-q")
    _git(root, "config", "user.email", "gate@example.com")
    _git(root, "config", "user.name", "empty diff gate")
    _git(root, "add", "README.md")
    _git(root, "commit", "-q", "-m", "base")
    return root


def _make_task(task_id: str, declaration=None):
    """A task with a unique id.

    The id is unique per run because the refused-write marker is keyed by
    task id and lives in the system temp dir — a fixed id would let one
    run's marker leak into the next one's diagnosis.
    """
    from task import SubTask

    return SubTask(
        id=task_id,
        title="example",
        description="example description",
        test_command="",
        files_to_modify=[] if declaration is None else list(declaration),
    )


def _make_agent(repo: Path, *, on_query, real_commit: bool = False):
    """An ``AutonomousAgent`` skeleton whose sub-agent is ``on_query``.

    Everything around the gate under test is neutralised so that a
    failure can only come from the gate.  The parts that ARE the gate
    stay real: the working tree, the git history, the change-set
    computation and the empty-diff decision itself.

    ``real_commit=True`` leaves ``_commit_task_changes`` real as well,
    so the completion path's own side effect on the repository — the
    checkpoint commit — is observed instead of mocked away.
    """
    from agent import AutonomousAgent
    from git_manager import GitManager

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
    # The plan state lives OUTSIDE the repository under test, so the
    # runtime's own bookkeeping never shows up in the change set.
    agent.task_manager.tasks_file = (
        Path(tempfile.mkdtemp(prefix="pdt-empty-diff-gate-")) / "tasks.json"
    )
    agent.task_manager.record_task_superseded.return_value = False
    agent.plan_id = "pdt-empty-diff-gate"
    agent.rollback_manager = MagicMock()
    # The production method assembles the checkpoint message from the
    # task; a bare mock returns a MagicMock, which the message scrub
    # cannot read, and a FIXED string would not carry the task's own id
    # — so the executor's checkpoint commit could not be told apart from
    # the sub-agent's own commit.
    agent.rollback_manager.create_task_commit.side_effect = lambda **kw: (
        f"[task-{kw.get('task_id')}] {kw.get('title', '')}\n"
        f"\nTask ID: {kw.get('task_id')}\n"
    )
    agent._session_task_completed_counts = {}
    agent._failure_occurrences = {}
    agent._refinement_count = 0

    # A REAL git manager over the tmp repository: the executor's own
    # "which files did the sub-agent change" answer has to come from the
    # repository, not from a fixture that agrees with the expectation.
    agent.git_manager = GitManager(str(repo))

    agent.coding_tool = MagicMock()
    agent.coding_tool.query.side_effect = on_query

    agent._preflight_test_command_skip = MagicMock(return_value=False)
    agent._parse_test_result = MagicMock(return_value=(True, ""))
    agent._cross_verify_test_result = MagicMock(return_value=(True, ""))
    agent._get_git_diff_stat_for_review = MagicMock(return_value="")
    agent._refine_after_failure = MagicMock()
    agent._persist_task_status = MagicMock()
    if not real_commit:
        agent._commit_task_changes = MagicMock()
    agent._audit_task_second_pass = MagicMock(return_value=(True, ""))
    # The audit and clean-tree branches have their own rules and their
    # own tests; here they must not swallow the empty-diff verdict.
    agent._looks_like_audit_task = MagicMock(return_value=False)
    agent._expects_clean_tree = MagicMock(return_value=False)
    return agent


def _completed(agent, task) -> bool:
    """Whether the run marked ``task`` ``completed``."""
    return any(
        call.args[:2] == (task.id, "completed")
        for call in agent.task_manager.update_task_status.call_args_list
    )


def _recorded_texts(agent) -> list[str]:
    """Every failure text the run recorded, in the order it recorded them."""
    texts: list[str] = []
    for call in agent.task_manager.record_task_failure.call_args_list:
        if len(call.args) >= 2 and isinstance(call.args[1], str):
            texts.append(call.args[1])
    for call in agent.retry_manager.record_attempt.call_args_list:
        if len(call.args) >= 2 and isinstance(call.args[1], str):
            texts.append(call.args[1])
    return texts


# ---------------------------------------------------------------------------
# 1 — a committed deliverable is not an empty diff
# ---------------------------------------------------------------------------


def _committing_query(repo: Path, files: dict[str, str], message: str):
    """A fake sub-agent that writes ``files`` and COMMITS them.

    This is what a sub-agent that runs ``git commit`` itself looks like
    from the executor's side: the files are in the history and the
    working tree is clean.
    """
    calls = {"n": 0}

    def _query(*_args, **_kwargs) -> str:
        calls["n"] += 1
        for rel, content in files.items():
            target = repo / rel
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(content, encoding="utf-8")
        if files:
            _git(repo, "add", "-A")
            _git(repo, "commit", "-q", "-m", message)
        return "Done.\nTEST_RESULT: PASSED"

    _query.calls = calls
    return _query


def test_a_committed_deliverable_is_not_an_empty_diff(repo: Path):
    """The sub-agent committed the work; the gate must see it.

    Before the fix the working tree was clean (the commit had taken
    every change with it), ``get_changed_files()`` answered "nothing",
    and the task was failed as an empty diff — with the deliverable
    sitting in the history all along.
    """
    agent = _make_agent(
        repo,
        on_query=_committing_query(
            repo, {"src/feature.py": "print('hi')\n"}, "implement the feature"
        ),
    )
    # A task that declares nothing concrete: its deliverable is
    # whatever it produced, and the gate has to look at the history to
    # find out whether it produced anything.
    task = _make_task(f"empty-diff-committed-{uuid.uuid4().hex[:10]}")

    ok = agent._execute_task_with_retry(task, max_retries=1)

    assert ok is True, (
        "the sub-agent committed its deliverable and the task was still "
        "reported as an empty diff — the change set since the attempt's "
        "baseline is not being counted"
    )
    assert _completed(agent, task), (
        "a task whose deliverable is committed must be marked completed"
    )
    assert not any(
        text.startswith("empty_diff_no_changes") for text in _recorded_texts(agent)
    ), f"the task was classified as an empty diff: {_recorded_texts(agent)!r}"


def test_a_committed_runtime_artefact_is_not_a_deliverable(repo: Path):
    """The runtime's own bookkeeping never counts as a deliverable.

    ``plans/``, ``tmp/`` and the plan's ``tasks.json`` are what the
    framework writes to itself; a change set made of them is not a task
    that changed a file.
    """
    agent = _make_agent(
        repo,
        on_query=_committing_query(
            repo,
            {
                "plans/20261221-example/tasks.json": '{"tasks": []}\n',
                "tmp/scratch.log": "noise\n",
                "tasks.json": '{"tasks": []}\n',
            },
            "runtime bookkeeping",
        ),
    )
    task = _make_task(f"empty-diff-runtime-{uuid.uuid4().hex[:10]}")

    ok = agent._execute_task_with_retry(task, max_retries=1)

    assert ok is False, (
        "a change set made of runtime artefacts only is not a deliverable — "
        "the task must still be judged as an empty diff"
    )
    assert any(
        text.startswith("empty_diff_no_changes") for text in _recorded_texts(agent)
    ), (
        "the empty diff was not reported as one: "
        f"{_recorded_texts(agent)!r}"
    )


# ---------------------------------------------------------------------------
# 2 — a task that already committed its deliverable may re-run
# ---------------------------------------------------------------------------


def test_a_prior_task_commit_makes_an_empty_diff_a_legit_no_op(repo: Path):
    """A task with a ``[task-id]`` checkpoint commit may re-run empty.

    The deliverable is committed — that is the durable record that the
    work was done — so an empty diff is a no-op re-run, not a failure.
    The declared path is deliberately ABSENT: the question is not "is
    the file on disk right now" but "did this task already deliver".
    """
    task_id = f"empty-diff-prior-{uuid.uuid4().hex[:10]}"
    (repo / "deliverable.md").write_text("done\n", encoding="utf-8")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", f"[task-{task_id}] deliver the thing")

    agent = _make_agent(repo, on_query=lambda *_a, **_k: "Done.\nTEST_RESULT: PASSED")
    task = _make_task(task_id, declaration=["never-created.py"])

    ok = agent._execute_task_with_retry(task, max_retries=1)

    assert ok is True, (
        "the task already committed its deliverable, so an empty diff is a "
        "legitimate no-op re-run — it must not be failed as an empty output"
    )
    assert _completed(agent, task)


def test_without_a_prior_commit_an_empty_diff_is_still_a_failure(repo: Path):
    """Without a prior commit the strict behaviour must not change.

    This is the negative half of the rule above: the escape hatch is for
    a task that already delivered, and it must not become a way for a
    first-run task to complete having produced nothing.
    """
    agent = _make_agent(repo, on_query=lambda *_a, **_k: "Done.\nTEST_RESULT: PASSED")
    task = _make_task(
        f"empty-diff-no-prior-{uuid.uuid4().hex[:10]}",
        declaration=["never-created.py"],
    )

    ok = agent._execute_task_with_retry(task, max_retries=1)

    assert ok is False, (
        "a first-run task with an empty diff and no prior commit must still "
        "be failed as an empty output"
    )
    assert not _completed(agent, task)
    assert any(
        text.startswith("empty_diff_no_changes") for text in _recorded_texts(agent)
    ), f"the empty diff was not reported as one: {_recorded_texts(agent)!r}"


def test_the_prior_commit_survives_a_reset_and_a_new_baseline(repo: Path):
    """The verdict comes from the HISTORY, not from the baseline.

    A re-run after a reset is judged by the commits that are still in
    the history: the working tree is reset, the attempt baseline is
    captured anew, and the task still has to be recognised as one that
    already delivered.
    """
    task_id = f"empty-diff-reset-{uuid.uuid4().hex[:10]}"
    (repo / "deliverable.md").write_text("done\n", encoding="utf-8")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", f"[task-{task_id}] deliver the thing")
    # A dirty tree, then a reset of it: the deliverable is committed, so
    # the reset does not take it away.
    (repo / "README.md").write_text("dirty\n", encoding="utf-8")
    _git(repo, "reset", "--hard", "HEAD")

    agent = _make_agent(repo, on_query=lambda *_a, **_k: "Done.\nTEST_RESULT: PASSED")
    task = _make_task(task_id, declaration=["never-created.py"])

    ok = agent._execute_task_with_retry(task, max_retries=1)

    assert ok is True, (
        "a task whose deliverable is still in the history must be accepted "
        "after a reset, even when the declared path is not on disk"
    )
    assert _completed(agent, task)


# ---------------------------------------------------------------------------
# 3 — a stale refused-write marker belongs to the attempt that made it
# ---------------------------------------------------------------------------


def test_a_report_task_with_a_prior_commit_still_needs_its_report(
    repo: Path, tmp_path: Path
):
    """A report task's deliverable is a FILE, and a prior commit is no file.

    The prior-commit escape opens the HARD-FAIL branch, not the report
    branch: a report task that committed something earlier and then wrote
    no report has still not delivered its report, and completing it would
    mark a task ``completed`` with nothing in it.
    """
    from task import SubTask

    task_id = f"empty-diff-report-{uuid.uuid4().hex[:10]}"
    (repo / "deliverable.md").write_text("done\n", encoding="utf-8")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", f"[task-{task_id}] deliver the thing")

    missing = tmp_path / "never-written.md"
    agent = _make_agent(repo, on_query=lambda *_a, **_k: "Done.\nTEST_RESULT: PASSED")
    task = SubTask(
        id=task_id,
        title="裁定某件事是否可行",
        description="读代码与文档，给出裁定与证据。",
        test_command="echo ok",
        files_to_modify=["never-created.py"],
        deliverable="report",
        report_path=str(missing),
        project_dir=str(repo),
    )

    ok = agent._execute_task_with_retry(task, max_retries=1)

    assert ok is False, (
        "a report task that wrote no report must not be completed, not even "
        "when it has a prior checkpoint commit"
    )
    assert not _completed(agent, task)
    texts = _recorded_texts(agent)
    assert any(
        text.startswith("report file missing or empty at ") for text in texts
    ), (
        "the failure must name the missing report the way the report gate "
        f"does: {texts!r}"
    )


def test_a_stale_undeclared_marker_is_not_this_attempts_fact(
    repo: Path, tmp_path: Path, monkeypatch
):
    """Attempt 1's refusal must not be re-reported as attempt 2's.

    The guard's marker file is keyed by TASK, so attempt 1's refusal is
    still on disk when attempt 2 starts.  If it is not dropped at the
    start of the attempt, attempt 2's classification reads it back and
    reports an undeclared write the attempt never made.
    """
    import tempfile as tempfile_mod

    marker_dir = tmp_path / "pdt-undeclared-writes"
    monkeypatch.setattr(
        tempfile_mod, "gettempdir", lambda: str(tmp_path), raising=True
    )

    task_id = f"empty-diff-marker-{uuid.uuid4().hex[:10]}"
    safe = "".join(ch if ch.isalnum() or ch in "-_" else "_" for ch in task_id)
    marker_path = marker_dir / f"{safe}.jsonl"
    calls = {"n": 0}

    def _query(*_args, **_kwargs) -> str:
        calls["n"] += 1
        if calls["n"] == 1:
            # The guard refuses a write the task never declared and
            # records it.  Attempt 1 only.
            marker_dir.mkdir(parents=True, exist_ok=True)
            with open(marker_path, "w", encoding="utf-8") as fh:
                fh.write(
                    json.dumps(
                        {
                            "task": task_id,
                            "path": "tests/__init__.py",
                            "attempted_path": "tests/__init__.py",
                            "lineage": task_id.split("-", 1)[0],
                        }
                    )
                    + "\n"
                )
        # The sub-agent produces no file changes at all.
        return "Done.\nTEST_RESULT: PASSED"

    agent = _make_agent(repo, on_query=_query)
    task = _make_task(task_id, declaration=["never-created.py"])

    ok = agent._execute_task_with_retry(task, max_retries=2)

    assert calls["n"] >= 2, (
        "the run never reached a second attempt, so the stale-marker "
        "scenario was not exercised"
    )
    assert ok is False, (
        "the task produced nothing in either attempt, so it must still fail"
    )
    texts = _recorded_texts(agent)
    assert not any(
        text.startswith("undeclared_write:") for text in texts
    ), (
        "a refusal made by attempt 1 was reported as attempt 2's own "
        f"undeclared write: {texts!r}"
    )
    assert any(
        text.startswith("empty_diff_no_changes") for text in texts
    ), (
        "the failure should be the empty diff it actually was: "
        f"{texts!r}"
    )


# ---------------------------------------------------------------------------
# 4 — a sibling task's commit is not this task's deliverable
# ---------------------------------------------------------------------------


def _head_sha(repo: Path) -> str:
    """The commit the repository is sitting on."""
    proc = subprocess.run(
        ["git", "rev-parse", "HEAD"],
        cwd=str(repo),
        check=True,
        capture_output=True,
        text=True,
    )
    return proc.stdout.strip()


def test_a_sibling_tasks_path_is_not_counted_as_this_tasks_deliverable(
    repo: Path,
):
    """A path another task owns does not belong to this task's change set.

    Tasks in one micro-layer run concurrently, so a sibling that commits
    after this task's baseline puts its file into this task's change set
    — the comparison is against the working tree, and the working tree
    holds the sibling's commit.  Counted, that makes a task which
    produced nothing at all look productive, and the empty-diff gate
    waves it through.
    """
    task_a = _make_task(f"empty-diff-owner-a-{uuid.uuid4().hex[:10]}")
    task_b = _make_task(f"empty-diff-owner-b-{uuid.uuid4().hex[:10]}")

    baseline = _head_sha(repo)
    # The sibling commits a real file, tagged with its own task id.
    (repo / "sibling.py").write_text("print('sibling')\n", encoding="utf-8")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", f"[task-{task_b.id}] the sibling's work")

    agent = _make_agent(
        repo, on_query=lambda *_a, **_k: "Done.\nTEST_RESULT: PASSED"
    )

    changed = agent._changed_paths_since_baseline(task_a, baseline)

    assert changed == [], (
        "a path a sibling task demonstrably owns must not be counted as "
        f"this task's deliverable: {changed!r}"
    )


def test_a_task_that_produced_nothing_is_not_waved_through_by_a_siblings_commit(
    repo: Path,
):
    """The end-to-end half of the sibling-ownership rule.

    Task A produces nothing.  Task B, running beside it in the same
    micro-layer, commits a file after A's baseline.  A must still be
    failed as an empty diff: B's commit is B's work, and a task that
    produced nothing has not delivered.
    """
    task_b = _make_task(f"empty-diff-sibling-{uuid.uuid4().hex[:10]}")

    def _query(*_args, **_kwargs) -> str:
        # The sibling's commit lands while this attempt is running.
        (repo / "sibling.py").write_text("print('sibling')\n", encoding="utf-8")
        _git(repo, "add", "-A")
        _git(repo, "commit", "-q", "-m", f"[task-{task_b.id}] the sibling's work")
        # This task produces nothing of its own.
        return "Done.\nTEST_RESULT: PASSED"

    agent = _make_agent(repo, on_query=_query)
    task = _make_task(f"empty-diff-lonely-{uuid.uuid4().hex[:10]}")

    ok = agent._execute_task_with_retry(task, max_retries=1)

    assert ok is False, (
        "a task that produced nothing must not be waved through because a "
        "sibling task committed something after its baseline"
    )
    assert not _completed(agent, task)
    assert any(
        text.startswith("empty_diff_no_changes") for text in _recorded_texts(agent)
    ), f"the task was not reported as an empty diff: {_recorded_texts(agent)!r}"


# ---------------------------------------------------------------------------
# 5 — a committed deliverable leaves no empty checkpoint commit
# ---------------------------------------------------------------------------


def _subjects(repo: Path) -> list[str]:
    """Every commit subject in the repository's history, newest first."""
    proc = subprocess.run(
        ["git", "log", "--format=%s"],
        cwd=str(repo),
        check=True,
        capture_output=True,
        text=True,
    )
    return [line for line in proc.stdout.splitlines() if line.strip()]


def _history(repo: Path) -> list[tuple[str, str]]:
    """The repository's commits as ``(sha, subject)``, newest first."""
    proc = subprocess.run(
        ["git", "log", "--format=%H%x00%s"],
        cwd=str(repo),
        check=True,
        capture_output=True,
        text=True,
    )
    commits: list[tuple[str, str]] = []
    for line in proc.stdout.split("\n"):
        sha, sep, subject = line.partition("\x00")
        if sep and sha.strip():
            commits.append((sha.strip(), subject))
    return commits


def _empty_commits(repo: Path) -> list[str]:
    """The commits whose tree equals their parent's — the empty ones.

    ``git log`` lists newest first, so the entry below a commit is its
    first parent; two adjacent commits with the same tree are a commit
    that changed nothing.
    """
    proc = subprocess.run(
        ["git", "log", "--format=%H %T"],
        cwd=str(repo),
        check=True,
        capture_output=True,
        text=True,
    )
    rows = [line.split() for line in proc.stdout.splitlines() if line.strip()]
    return [
        sha
        for (sha, tree), (_parent_sha, parent_tree) in zip(rows, rows[1:])
        if tree == parent_tree
    ]


def _written_shas(agent) -> list[tuple]:
    """Every ``(task_id, sha)`` pair handed to ``update_task_commit_sha``."""
    return [
        call.args[:2]
        for call in agent.task_manager.update_task_commit_sha.call_args_list
    ]


def test_a_tagged_committed_deliverable_leaves_no_empty_checkpoint_commit(
    repo: Path,
):
    """A deliverable committed WITH the task tag needs no commit of ours.

    ``GitManager.commit`` is ``git add -A`` + ``index.commit``: on a clean
    tree it does NOT fail — it writes a commit whose tree equals its
    parent's — and the executor wrote that commit's SHA back as the
    task's ``commit_sha``.  The deliverable is already in the history, so
    the checkpoint has nothing left to record: all it can add is an
    empty entry.

    When the sub-agent's own commit carries the task tag, that is the
    commit this task records, and the executor writes nothing at all.
    """
    task = _make_task(f"empty-diff-no-empty-commit-{uuid.uuid4().hex[:10]}")
    agent = _make_agent(
        repo,
        on_query=_committing_query(
            repo,
            {"src/feature.py": "print('hi')\n"},
            f"[task-{task.id}] implement the feature",
        ),
        real_commit=True,
    )

    ok = agent._execute_task_with_retry(task, max_retries=1)

    assert ok is True, (
        "the sub-agent committed its deliverable, so the task must still "
        "complete — the checkpoint commit is not what makes it complete"
    )
    subjects = _subjects(repo)
    tagged = [
        subject for subject in subjects if subject.startswith(f"[task-{task.id}]")
    ]
    assert len(tagged) == 1, (
        "the sub-agent's own tagged commit is the task's commit, so the "
        f"executor must not add another one: {subjects!r}"
    )
    assert _empty_commits(repo) == [], (
        "a commit whose tree equals its parent's was written into the "
        "history"
    )
    assert _written_shas(agent) == [(task.id, _head_sha(repo))], (
        "the commit recorded for the task is the sub-agent's own commit: "
        f"{_written_shas(agent)!r}"
    )


def test_an_untagged_committed_deliverable_leaves_one_named_checkpoint_commit(
    repo: Path,
):
    """A deliverable committed WITHOUT the task tag gets one commit of ours.

    This is the behaviour change of 2026-12-31, and it is a change of
    the CONTRACT, not of an implementation detail.

    A sub-agent that commits its own deliverable does not always write
    the subject the way the executor writes its own: ``implement the
    feature`` is a perfectly good subject and it carries no task tag.
    The history then holds no commit this task can name, the task's row
    keeps an empty ``commit_sha``, and the restart audit reads that row
    as a task that produced nothing — so a task that delivered is
    dispatched again, once per restart.

    So the executor writes ONE checkpoint commit of its own: tagged with
    the task's id, tree-equal to the commit it stands for (it RECORDS
    the work, it does not change anything), and naming that commit in
    its message so a reader can find the work.

    It is exactly ONE, and it is the only commit in the history that
    carries the tag — the sub-agent's own commit is still not this
    task's commit.
    """
    task = _make_task(f"empty-diff-named-checkpoint-{uuid.uuid4().hex[:10]}")
    agent = _make_agent(
        repo,
        on_query=_committing_query(
            repo, {"src/feature.py": "print('hi')\n"}, "implement the feature"
        ),
        real_commit=True,
    )

    ok = agent._execute_task_with_retry(task, max_retries=1)

    assert ok is True, (
        "the sub-agent committed its deliverable, so the task must still "
        "complete — the checkpoint commit is not what makes it complete"
    )
    subjects = _subjects(repo)
    tagged = [
        subject for subject in subjects if subject.startswith(f"[task-{task.id}]")
    ]
    assert len(tagged) == 1, (
        "exactly one commit carries the task's tag, and it is the "
        f"executor's checkpoint commit: {subjects!r}"
    )
    empty = _empty_commits(repo)
    assert len(empty) == 1, (
        "the checkpoint commit records the work without changing anything, "
        f"so it is the one tree-equal commit in the history: {empty!r}"
    )
    written = _written_shas(agent)
    assert len(written) == 1, (
        f"the task committed work, so exactly one SHA is recorded: {written!r}"
    )
    assert written[0][1] == empty[0], (
        "the SHA recorded for the task is the checkpoint commit of our "
        f"own, not the sub-agent's untagged commit: {written!r}"
    )
    message = subprocess.run(
        ["git", "show", "--format=%B", "-s", empty[0]],
        cwd=str(repo),
        check=True,
        capture_output=True,
        text=True,
    ).stdout
    foreign = [
        sha
        for sha, subject in _history(repo)
        if subject == "implement the feature"
    ]
    assert len(foreign) == 1, f"the sub-agent's commit is missing: {_history(repo)!r}"
    assert foreign[0] in message, (
        "the checkpoint commit has to name the commit it stands for: "
        f"{message!r}"
    )


# ---------------------------------------------------------------------------
# 6 — the task tag has to START the commit message
# ---------------------------------------------------------------------------


def test_a_commit_that_only_mentions_the_task_tag_is_not_a_prior_commit(
    repo: Path,
):
    """A tag in the middle of a message is not this task's checkpoint.

    ``git log --grep`` matches anywhere in the commit message: the body
    as well as the subject, and a body line of its own.  This gate
    decides whether a task may complete with an empty diff, which is too
    much authority to hand to a substring — a commit that merely
    MENTIONS the tag says nothing about who produced the work.
    """
    task_id = f"empty-diff-mention-{uuid.uuid4().hex[:10]}"
    (repo / "deliverable.md").write_text("done\n", encoding="utf-8")
    _git(repo, "add", "-A")
    # The tag is in the BODY, and the subject does not start with it.
    _git(
        repo,
        "commit",
        "-q",
        "-m",
        "wip",
        "-m",
        f"[task-{task_id}] deliver the thing",
    )
    # And once more with the tag in the middle of the SUBJECT.
    (repo / "other.md").write_text("done\n", encoding="utf-8")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", f"fix the thing [task-{task_id}]")

    agent = _make_agent(
        repo, on_query=lambda *_a, **_k: "Done.\nTEST_RESULT: PASSED"
    )
    task = _make_task(task_id, declaration=["never-created.py"])

    ok = agent._execute_task_with_retry(task, max_retries=1)

    assert ok is False, (
        "a commit that merely mentions the task tag is not the task's "
        "checkpoint commit, so the empty diff must still be a failure"
    )
    assert not _completed(agent, task)
    assert any(
        text.startswith("empty_diff_no_changes") for text in _recorded_texts(agent)
    ), f"the task was not reported as an empty diff: {_recorded_texts(agent)!r}"


# ---------------------------------------------------------------------------
# 7 — every shape the runtime's own bookkeeping takes
# ---------------------------------------------------------------------------


def test_every_runtime_artefact_shape_is_not_a_deliverable(repo: Path):
    """The exclusions have to hold in every shape they can take.

    The gate excludes the plan's own state files by name and the
    runtime's own directories and file suffixes by shape, so each shape
    is checked: a nested plan directory, the ``.pdt/`` state root, a
    log file, a lock file, and the plan's lock next to its task file.
    A change set made of those alone is not a task that changed a file.
    """
    agent = _make_agent(
        repo,
        on_query=_committing_query(
            repo,
            {
                "plans/20261221-example/tasks.json": '{"tasks": []}\n',
                "plans/20261221-example/nested/deep/tasks.lock": "{}\n",
                ".pdt/attempt_baselines.json": "{}\n",
                ".pdt/state.db": "sqlite\n",
                "tmp/scratch.log": "noise\n",
                "tmp/nested/run.log": "noise\n",
                "backend/run.lock": "{}\n",
                "tasks.lock": "{}\n",
                "tasks.json": '{"tasks": []}\n',
            },
            "runtime bookkeeping",
        ),
    )
    task = _make_task(f"empty-diff-runtime-shapes-{uuid.uuid4().hex[:10]}")

    ok = agent._execute_task_with_retry(task, max_retries=1)

    assert ok is False, (
        "a change set made of runtime artefacts only is not a deliverable — "
        "the task must still be judged as an empty diff"
    )
    assert any(
        text.startswith("empty_diff_no_changes") for text in _recorded_texts(agent)
    ), (
        "the empty diff was not reported as one: "
        f"{_recorded_texts(agent)!r}"
    )
