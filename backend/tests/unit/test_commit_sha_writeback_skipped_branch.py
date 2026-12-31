"""``commit_sha`` must be written back when the SUB-AGENT committed the work.

Background
----------
2026-12-26: the plan ``20261214-Perpetual-Selection`` finished 27 repair
tasks, and 24 of their rows in ``plan_tasks`` carried
``commit_sha IS NULL`` — while the git history held a one-to-one
``[task-<id>]`` commit for every one of them (e.g. ``repair-24`` →
``72bd2702``).  The commits were there; the rows said nothing.

Why the rows were empty
-----------------------
``_commit_task_changes`` ends with ``rev_parse("HEAD")`` →
``update_task_commit_sha(task.id, sha)``.  That is the ONLY place the
writeback happened in the whole codebase — and a sub-agent that commits
its own deliverable never reaches it: the working tree is clean, so the
completion path takes the ``elif not self._has_uncommitted_changes````
branch and skips the checkpoint commit (on purpose — an empty commit
would only add a tree-equal entry to the history).  Skipping the commit
also skipped the SHA writeback that came with it.

So the rule this file pins down is:

* a task whose deliverable the sub-agent committed itself still gets its
  ``commit_sha`` written — taken from the HISTORY, from the newest commit
  whose subject STARTS with ``[task-<id>]``;
* when the sub-agent's own commit does NOT carry that tag, the executor
  writes a tagged checkpoint commit of its own for that work — so the
  row names a commit that belongs to THIS task.  The sub-agent's
  untagged commit is still not this task's commit: its own SHA is never
  written back as the task's ``commit_sha``;
* and nothing else is written: a task that committed nothing at all keeps
  a NULL ``commit_sha``, and a checkpoint commit is not invented for it.

The tests drive the REAL ``_execute_task_with_retry`` against a REAL
(tmp) git repository, because a writeback that only exists in a copy of
the branch cannot be observed — the same lesson
``test_empty_diff_sees_committed_work.py`` records for the empty-diff
gate.  ``_commit_task_changes`` is left REAL as well, so the test can
tell the two possible sources of a SHA apart: an empty checkpoint commit
of our own (which must NOT be created) versus the sub-agent's commit
(which is the one that has to be recorded).

Why the tagged checkpoint commit exists at all (2026-12-31)
-----------------------------------------------------------
A sub-agent that commits its own deliverable does not always tag the
commit the way the executor tags its own: the subject was written by
whoever wrote the commit, and a subject like ``implement the feature``
leaves the task's row with no ``commit_sha`` at all.  A row with no
``commit_sha`` and no other output evidence is what the restart audit
reads as ``completed_empty`` — so the task is dispatched again, and a
task that has already delivered is delivered again, and again.

The fix is at the completion path, where the executor already knows that
the working tree is clean BECAUSE the sub-agent committed: when no
``[task-<id>]`` commit is in the history but the attempt did commit
something, the executor writes one checkpoint commit of its own that
carries the tag and names the commit it found.
"""

from __future__ import annotations

import shutil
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
    _git(root, "config", "user.email", "writeback@example.com")
    _git(root, "config", "user.name", "commit sha writeback")
    _git(root, "add", "README.md")
    _git(root, "commit", "-q", "-m", "base")
    return root


def _make_task(task_id: str, declaration=None, project_dir=None):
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
        project_dir=project_dir,
    )


def _make_agent(repo: Path, *, on_query):
    """An ``AutonomousAgent`` skeleton whose sub-agent is ``on_query``.

    Everything around the branch under test is neutralised so that a
    failure can only come from the branch.  The parts that ARE the branch
    stay real: the working tree, the git history, the commit-message
    prefix rule and the decision itself.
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
        Path(tempfile.mkdtemp(prefix="pdt-commit-sha-writeback-")) / "tasks.json"
    )
    agent.task_manager.record_task_superseded.return_value = False
    agent.plan_id = "pdt-commit-sha-writeback"
    agent.rollback_manager = MagicMock()
    # The production method assembles the checkpoint message from the
    # task; a bare mock returns a MagicMock, which the message scrub
    # cannot read as a string.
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
    # ``_commit_task_changes`` stays REAL: it is the OTHER source of a
    # ``commit_sha``, and the point of the positive test is that the SHA
    # recorded is the sub-agent's commit and not an empty checkpoint
    # commit of our own.
    agent._audit_task_second_pass = MagicMock(return_value=(True, ""))
    # The audit and clean-tree branches have their own rules and their
    # own tests; here they must not swallow the verdict.
    agent._looks_like_audit_task = MagicMock(return_value=False)
    agent._expects_clean_tree = MagicMock(return_value=False)
    return agent


def _committing_query(repo: Path, files: dict[str, str], *messages: str):
    """A fake sub-agent that writes ``files`` and COMMITS them.

    This is what a sub-agent that runs ``git commit`` itself looks like
    from the executor's side: the files are in the history and the
    working tree is clean.

    ``messages`` is passed to ``git commit -m`` one after another: the
    first is the subject, the rest are body paragraphs.
    """
    def _query(*_args, **_kwargs) -> str:
        for rel, content in files.items():
            target = repo / rel
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(content, encoding="utf-8")
        if files:
            _git(repo, "add", "-A")
            args = ["commit", "-q"]
            for message in messages:
                args += ["-m", message]
            _git(repo, *args)
        return "Done.\nTEST_RESULT: PASSED"

    return _query


def _completed(agent, task) -> bool:
    """Whether the run marked ``task`` ``completed``."""
    return any(
        call.args[:2] == (task.id, "completed")
        for call in agent.task_manager.update_task_status.call_args_list
    )


def _logged_events(agent) -> list[str]:
    """Every logger event name the run emitted, in order."""
    events: list[str] = []
    for call in agent.logger.info.call_args_list:
        if call.args and isinstance(call.args[0], str):
            events.append(call.args[0])
    for call in agent.logger.warning.call_args_list:
        if call.args and isinstance(call.args[0], str):
            events.append(call.args[0])
    return events


def _written_shas(agent) -> list[tuple]:
    """Every ``(task_id, sha)`` pair handed to ``update_task_commit_sha``."""
    return [
        call.args[:2]
        for call in agent.task_manager.update_task_commit_sha.call_args_list
    ]


def _recorded_sha(agent, task_id: str) -> str:
    """The single SHA written back for ``task_id``."""
    written = [sha for written_id, sha in _written_shas(agent) if written_id == task_id]
    assert len(written) == 1, (
        f"expected exactly one writeback for {task_id}, got {_written_shas(agent)!r}"
    )
    return written[0]


def _foreign_sha(repo: Path, subject: str) -> str:
    """The SHA of the commit whose subject is exactly ``subject``."""
    matches = [sha for sha, seen in _history(repo) if seen == subject]
    assert len(matches) == 1, (
        f"expected exactly one commit with subject {subject!r}, got {matches!r}"
    )
    return matches[0]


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


def _commit_count(repo: Path) -> int:
    """How many commits the repository's history holds."""
    proc = subprocess.run(
        ["git", "rev-list", "--count", "HEAD"],
        cwd=str(repo),
        check=True,
        capture_output=True,
        text=True,
    )
    return int(proc.stdout.strip())


def _history(repo: Path) -> list[tuple[str, str]]:
    """The repository's commits as ``(sha, subject)``, newest first.

    The same view the executor's own lookup takes: ``%H`` and ``%s``,
    separated by a NUL, one commit per line.
    """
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


def _commit_fields(repo: Path, sha: str) -> tuple[str, str, str]:
    """The tree, the subject and the body of one commit."""
    proc = subprocess.run(
        ["git", "show", "--format=%T%x00%s%x00%b", "-s", sha],
        cwd=str(repo),
        check=True,
        capture_output=True,
        text=True,
    )
    tree, _, rest = proc.stdout.partition("\x00")
    subject, _, body = rest.partition("\x00")
    return tree.strip(), subject, body


# ---------------------------------------------------------------------------
# 1 — the positive case: the sub-agent committed, so its commit is recorded
# ---------------------------------------------------------------------------


def test_a_sub_agent_commit_is_written_back_as_the_tasks_commit_sha(repo: Path):
    """The sub-agent committed the deliverable; the row must say so.

    Before the fix the SHA writeback lived at the tail of
    ``_commit_task_changes`` and nowhere else — so a task whose
    deliverable the sub-agent committed itself (and whose checkpoint
    commit was therefore skipped on purpose) kept a NULL
    ``commit_sha`` while the commit sat in the history.
    """
    task_id = f"writeback-committed-{uuid.uuid4().hex[:10]}"
    agent = _make_agent(
        repo,
        on_query=_committing_query(
            repo,
            {"src/feature.py": "print('hi')\n"},
            f"[task-{task_id}] implement the feature",
        ),
    )
    task = _make_task(task_id)

    ok = agent._execute_task_with_retry(task, max_retries=1)

    assert ok is True, (
        "the sub-agent committed its deliverable, so the task must still be "
        "completed — the empty-diff gate has to see the committed work"
    )
    assert _completed(agent, task)

    # The branch under test really was taken.
    assert "task_checkpoint_commit_skipped" in _logged_events(agent), (
        "the completion path did not take the clean-tree branch, so this "
        "test did not exercise the writeback it claims to exercise: "
        f"{_logged_events(agent)!r}"
    )

    expected = _head_sha(repo)
    assert _written_shas(agent) == [(task_id, expected)], (
        "the SHA of the sub-agent's own commit was not written back: "
        f"{_written_shas(agent)!r} (expected {(task_id, expected)!r})"
    )

    # And no empty checkpoint commit of our own was appended — the skip
    # that caused the bug is preserved.
    assert _commit_count(repo) == 2, (
        "the clean tree must still be left alone: an empty checkpoint "
        "commit would only add a tree-equal entry to the history"
    )


def test_the_writeback_is_a_full_sha_not_a_short_one(repo: Path):
    """The row has to carry the full 40-character SHA.

    A short SHA is ambiguous the moment the history grows, and the
    column is what an audit joins on.
    """
    task_id = f"writeback-full-sha-{uuid.uuid4().hex[:10]}"
    agent = _make_agent(
        repo,
        on_query=_committing_query(
            repo,
            {"src/feature.py": "print('hi')\n"},
            f"[task-{task_id}] implement the feature",
        ),
    )
    task = _make_task(task_id)

    agent._execute_task_with_retry(task, max_retries=1)

    written = _written_shas(agent)
    assert len(written) == 1, f"expected exactly one writeback, got {written!r}"
    sha = written[0][1]
    assert len(sha) == 40, f"the SHA written back is not a full SHA: {sha!r}"
    assert all(c in "0123456789abcdef" for c in sha), (
        f"the SHA written back is not a hex SHA: {sha!r}"
    )


def test_the_newest_task_commit_is_the_one_written_back(repo: Path):
    """Two commits carry the tag; the newer one is the task's commit.

    ``git log`` lists newest first, so the FIRST match is the answer.
    """
    task_id = f"writeback-newest-{uuid.uuid4().hex[:10]}"
    older = repo / "older.py"
    newer = repo / "newer.py"
    older.write_text("print('older')\n", encoding="utf-8")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", f"[task-{task_id}] the first attempt")
    older_sha = _head_sha(repo)
    newer.write_text("print('newer')\n", encoding="utf-8")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", f"[task-{task_id}] the second attempt")
    newest_sha = _head_sha(repo)
    assert older_sha != newest_sha

    # The sub-agent changes nothing further and leaves the tree clean.
    agent = _make_agent(
        repo, on_query=lambda *_a, **_k: "Done.\nTEST_RESULT: PASSED"
    )
    task = _make_task(task_id)

    agent._execute_task_with_retry(task, max_retries=1)

    assert _written_shas(agent) == [(task_id, newest_sha)], (
        "the newest tagged commit is the task's commit, so that is the SHA "
        f"that has to be written back: {_written_shas(agent)!r}"
    )


def test_the_commit_is_looked_for_in_the_tasks_own_project_dir(
    repo: Path, tmp_path: Path
):
    """``task.project_dir`` wins over the agent's own directory.

    A repair task runs against the repository it names, which is not
    always the directory the agent was pointed at — the plan row carries
    the target repo.  The writeback has to look in the same place the
    empty-diff gate looks.
    """
    task_id = f"writeback-project-dir-{uuid.uuid4().hex[:10]}"
    other = tmp_path / "other-repo"
    other.mkdir()
    (other / "README.md").write_text("base\n", encoding="utf-8")
    _git(other, "init", "-q")
    _git(other, "config", "user.email", "writeback@example.com")
    _git(other, "config", "user.name", "commit sha writeback")
    _git(other, "add", "README.md")
    _git(other, "commit", "-q", "-m", "base")
    (other / "delivered.py").write_text("print('delivered')\n", encoding="utf-8")
    _git(other, "add", "-A")
    _git(other, "commit", "-q", "-m", f"[task-{task_id}] deliver in the other repo")
    expected = _head_sha(other)

    # The agent works in ``repo``; the task names ``other``.
    agent = _make_agent(
        repo, on_query=lambda *_a, **_k: "Done.\nTEST_RESULT: PASSED"
    )
    task = _make_task(task_id, project_dir=str(other))

    agent._execute_task_with_retry(task, max_retries=1)

    assert _written_shas(agent) == [(task_id, expected)], (
        "the commit has to be looked for in the task's own project_dir: "
        f"{_written_shas(agent)!r}"
    )


# ---------------------------------------------------------------------------
# 2 — the negative controls: nothing else may be written
# ---------------------------------------------------------------------------


def test_an_untagged_commit_is_never_written_back_as_its_own_sha(repo: Path):
    """An untagged commit is not this task's commit — but the task is.

    The commit is real and the tree is clean, so the branch under test
    IS taken.  The commit carries no task tag, so its SHA is somebody
    else's work and must never be recorded as this task's
    ``commit_sha``.

    The task still has to end up with a commit of its own: the sub-agent
    delivered the work, and a row with no ``commit_sha`` is what the
    restart audit reads as ``completed_empty`` — a delivered task, read
    as a task that produced nothing, and dispatched again.

    So the executor writes a checkpoint commit of its own, tagged with
    this task's id, naming the commit it found.
    """
    task_id = f"writeback-untagged-{uuid.uuid4().hex[:10]}"
    agent = _make_agent(
        repo,
        on_query=_committing_query(
            repo,
            {"src/feature.py": "print('hi')\n"},
            "implement the feature",
        ),
    )
    task = _make_task(task_id)

    ok = agent._execute_task_with_retry(task, max_retries=1)

    assert ok is True
    assert _completed(agent, task)
    assert "task_checkpoint_commit_skipped" in _logged_events(agent), (
        "the clean-tree branch was not taken, so this test did not exercise "
        f"the case it claims to exercise: {_logged_events(agent)!r}"
    )

    foreign = [
        sha for sha, subject in _history(repo) if subject == "implement the feature"
    ]
    assert foreign, (
        "the sub-agent's own commit is missing from the history: "
        f"{_history(repo)!r}"
    )
    foreign_sha = foreign[0]

    written = _written_shas(agent)
    assert len(written) == 1, (
        f"the task committed work, so exactly one SHA has to be written: {written!r}"
    )
    recorded = written[0][1]
    assert recorded != foreign_sha, (
        "the sub-agent's untagged commit is somebody else's work and must "
        f"not be written back as this task's commit: {written!r}"
    )

    tree, subject, body = _commit_fields(repo, recorded)
    assert subject.lstrip().lower().startswith(f"[task-{task_id}]".lower()), (
        "the commit that is written back has to be this task's own "
        f"checkpoint commit: {subject!r}"
    )
    assert foreign_sha in body or foreign_sha in subject, (
        "the checkpoint commit has to name the commit it stands for, or a "
        f"reader cannot find the work: {body!r}"
    )
    foreign_tree, _, _ = _commit_fields(repo, foreign_sha)
    assert tree == foreign_tree, (
        "the checkpoint commit records the work; it must not change "
        f"anything by itself: {tree!r} != {foreign_tree!r}"
    )


def test_a_sibling_commit_after_a_stale_baseline_records_no_commit_sha(
    repo: Path,
):
    """A sibling task's commit is not this task's work.

    The task's baseline is recorded ONCE per task and reused across
    attempts and restarts, so the range it names holds every commit
    made in the repository since the task's first attempt — and tasks
    in one micro-layer run concurrently, so that range holds a SIBLING
    task's commits too.

    This task committed nothing.  The commit in its range belongs to a
    sibling, so there is nothing of this task's to record: no
    checkpoint commit, and no ``commit_sha``.  A checkpoint commit that
    named the sibling's commit would stamp a delivered task with
    another task's work as its evidence — the same misattribution the
    whole mechanism exists to prevent, in the opposite direction.
    """
    task_id = f"writeback-sibling-{uuid.uuid4().hex[:10]}"
    agent = _make_agent(
        repo, on_query=lambda *_a, **_k: "Done.\nTEST_RESULT: PASSED"
    )
    task = _make_task(task_id, declaration=["README.md"])

    # This task's baseline is recorded now — its first attempt's HEAD.
    agent._capture_attempt_baseline(task)
    # A SIBLING task commits into the same repository, tagged as its own.
    (repo / "src").mkdir(exist_ok=True)
    (repo / "src" / "sibling.py").write_text(
        "print('sibling')\n", encoding="utf-8"
    )
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", "[task-sibling-other] sibling deliverable")

    ok = agent._execute_task_with_retry(task, max_retries=1)

    assert ok is True, (
        "the task's declared deliverable is on disk, so the task completes — "
        "the checkpoint commit is not what makes it complete"
    )
    assert _completed(agent, task)
    assert _written_shas(agent) == [], (
        "a sibling task's commit must not become this task's commit_sha: "
        f"{_written_shas(agent)!r}"
    )
    assert _commit_count(repo) == 2, (
        "no checkpoint commit may be written for a task that committed "
        f"nothing of its own: {_commit_count(repo)} commits in the history"
    )
    subjects = [subject for _sha, subject in _history(repo)]
    assert not any(
        subject.startswith(f"[task-{task_id}]") for subject in subjects
    ), f"a checkpoint commit was written for a task that committed nothing: {subjects!r}"


def test_an_untagged_sibling_commit_after_a_stale_baseline_records_no_sha(
    repo: Path,
):
    """An untagged sibling commit is not this task's work either.

    The same situation, with the sibling's commit carrying no task tag.
    An untagged commit is never taken away from anybody — that is the
    rule the change-set gate follows, and it is why the sibling's paths
    are still in this task's change set.  What separates the two commits
    here is WHEN: the sibling's commit landed before this attempt
    started, and an untagged commit from an earlier attempt is only
    this task's when it touched a path this task DECLARES.  This task
    declares nothing, so nothing in that range is its own.
    """
    task_id = f"writeback-untagged-sibling-{uuid.uuid4().hex[:10]}"
    agent = _make_agent(
        repo, on_query=lambda *_a, **_k: "Done.\nTEST_RESULT: PASSED"
    )
    task = _make_task(task_id)

    agent._capture_attempt_baseline(task)
    (repo / "src").mkdir(exist_ok=True)
    (repo / "src" / "sibling.py").write_text(
        "print('sibling')\n", encoding="utf-8"
    )
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", "implement the feature")

    ok = agent._execute_task_with_retry(task, max_retries=1)

    assert ok is True
    assert _completed(agent, task)
    assert _written_shas(agent) == [], (
        "an untagged commit that landed before this attempt started is not "
        f"this task's commit: {_written_shas(agent)!r}"
    )
    assert _commit_count(repo) == 2, (
        "no checkpoint commit may be written for a task that committed "
        f"nothing of its own: {_commit_count(repo)} commits in the history"
    )


def test_a_sibling_commit_during_the_attempt_records_no_commit_sha(
    repo: Path,
):
    """A sibling committing CONCURRENTLY is not this task's work either.

    Tasks in one micro-layer run at the same time, so a sibling can
    commit while this task's sub-agent is running.  Its commit carries
    the sibling's own tag, which is what says it is not this task's
    commit — the same signal the change-set gate uses to keep the
    sibling's paths out of this task's change set.
    """
    task_id = f"writeback-concurrent-sibling-{uuid.uuid4().hex[:10]}"
    agent = _make_agent(
        repo,
        on_query=_committing_query(
            repo,
            {"src/sibling.py": "print('sibling')\n"},
            "[task-sibling-other] sibling deliverable",
        ),
    )
    task = _make_task(task_id, declaration=["README.md"])

    ok = agent._execute_task_with_retry(task, max_retries=1)

    assert ok is True
    assert _completed(agent, task)
    assert _written_shas(agent) == [], (
        "a concurrent sibling's tagged commit must not become this task's "
        f"commit_sha: {_written_shas(agent)!r}"
    )
    assert _commit_count(repo) == 2, (
        "no checkpoint commit may be written for a task that committed "
        f"nothing of its own: {_commit_count(repo)} commits in the history"
    )


def test_a_task_that_committed_nothing_records_no_commit_sha(repo: Path):
    """Nothing was committed → nothing is written.

    The negative control for the tagged checkpoint commit: a task whose
    sub-agent produced nothing has no work to record, so the executor
    writes no SHA and invents no commit.  A checkpoint commit that
    records nothing would put a ``commit_sha`` on a row that has no
    deliverable — output evidence for a task that produced none, which
    is the same lie the restart audit is meant to catch, in the other
    direction.
    """
    task_id = f"writeback-no-commit-{uuid.uuid4().hex[:10]}"
    agent = _make_agent(
        repo, on_query=lambda *_a, **_k: "Done.\nTEST_RESULT: PASSED"
    )
    # The deliverable the task declares is already on disk and already
    # committed, so the task passes the empty-output gate and REACHES
    # the completion path — which is where the writeback lives.  The
    # sub-agent committed nothing, and that is what this test is about.
    task = _make_task(task_id, declaration=["README.md"])

    ok = agent._execute_task_with_retry(task, max_retries=1)

    assert ok is True
    assert _completed(agent, task)
    assert "task_checkpoint_commit_skipped" in _logged_events(agent), (
        "the clean-tree branch was not taken, so this test did not exercise "
        f"the case it claims to exercise: {_logged_events(agent)!r}"
    )
    assert _written_shas(agent) == [], (
        "a task that committed nothing must keep an empty commit_sha: "
        f"{_written_shas(agent)!r}"
    )
    assert _commit_count(repo) == 1, (
        "no checkpoint commit may be invented for a task that committed "
        f"nothing: {_commit_count(repo)} commits in the history"
    )


def test_the_recorded_commit_is_evidence_the_restart_audit_can_see(repo: Path):
    """The repaired row is no longer judged ``completed_empty``.

    This is the failure the whole change is about: a completed task
    whose row carries no ``commit_sha`` is read by the restart audit as
    a task that produced nothing, and is dispatched again.  The
    classification is made by ``retry_ledger.classify_terminal_state``
    — the real one, on the real evidence — so this test states the
    outcome in the ledger's own words.
    """
    from retry_ledger import (
        STATE_COMPLETED,
        STATE_COMPLETED_EMPTY,
        TaskEvidence,
        classify_terminal_state,
    )

    task_id = f"writeback-audit-{uuid.uuid4().hex[:10]}"
    agent = _make_agent(
        repo,
        on_query=_committing_query(
            repo,
            {"src/feature.py": "print('hi')\n"},
            "implement the feature",
        ),
    )
    task = _make_task(task_id)

    agent._execute_task_with_retry(task, max_retries=1)

    written = _written_shas(agent)
    assert written, "the task committed work, so a SHA has to be recorded"

    # Without the SHA the ledger reads the task as one that produced
    # nothing — the state that re-dispatches it.
    without_sha = classify_terminal_state(
        TaskEvidence(task_id=task_id, commit_sha=None, ever_dispatched=True)
    )
    assert without_sha.state == STATE_COMPLETED_EMPTY, (
        "the ledger must read a row with no commit_sha as completed_empty: "
        f"{without_sha.state!r}"
    )

    # With it, the task is what it is: completed, with output evidence.
    with_sha = classify_terminal_state(
        TaskEvidence(
            task_id=task_id, commit_sha=written[0][1], ever_dispatched=True
        )
    )
    assert with_sha.state == STATE_COMPLETED, (
        "the repaired row must not be judged completed_empty any more: "
        f"{with_sha.state!r} ({with_sha.reason!r})"
    )


def test_a_tag_in_the_body_only_does_not_count(repo: Path):
    """The tag has to be at the START of the subject.

    This is the same rule the empty-diff gate uses: ``git log --grep``
    matches anywhere in the message, the body included, and a substring
    match is too much authority to hand to "did this task already
    commit?".  The writeback has to answer the SAME question, so it
    reads the subject (``%s`` — the first line) and nothing else.
    """
    task_id = f"writeback-body-only-{uuid.uuid4().hex[:10]}"
    agent = _make_agent(
        repo,
        on_query=_committing_query(
            repo,
            {"src/feature.py": "print('hi')\n"},
            "implement the feature",
            f"this body mentions [task-{task_id}] but the subject does not",
        ),
    )
    task = _make_task(task_id)

    ok = agent._execute_task_with_retry(task, max_retries=1)

    assert ok is True
    assert _completed(agent, task)
    recorded = _recorded_sha(agent, task_id)
    assert recorded != _foreign_sha(repo, "implement the feature"), (
        "a task tag that appears only in the commit BODY is not a task "
        f"checkpoint commit: {_written_shas(agent)!r}"
    )
    _, subject, _ = _commit_fields(repo, recorded)
    assert subject.lstrip().lower().startswith(f"[task-{task_id}]".lower()), (
        "what is written back has to be this task's own tagged checkpoint "
        f"commit: {subject!r}"
    )


def test_a_task_tag_that_is_not_a_prefix_does_not_count(repo: Path):
    """``[task-<id>]`` has to be a PREFIX, not a word inside the subject.

    ``repair-1`` must not match a commit tagged ``[task-repair-10]``:
    the tag is a prefix of the subject, and the ids are prefixes of each
    other.

    The commit belongs to the OTHER task — the change-set attribution
    gives it to the task that tagged it — so this task never reaches
    the completion path at all, and there is nothing for it to record.
    """
    task_id = f"writeback-prefix-{uuid.uuid4().hex[:10]}"
    other_id = f"{task_id}-extra"
    agent = _make_agent(
        repo,
        on_query=_committing_query(
            repo,
            {"src/feature.py": "print('hi')\n"},
            f"[task-{other_id}] a different task's commit",
        ),
    )
    task = _make_task(task_id)

    agent._execute_task_with_retry(task, max_retries=1)

    assert _written_shas(agent) == [], (
        "another task's tagged commit must not be recorded as this task's "
        f"commit: {_written_shas(agent)!r}"
    )


def test_a_non_git_project_dir_does_not_write_back_and_does_not_raise(
    repo: Path, tmp_path: Path
):
    """A directory that is not a repository → no writeback, no exception.

    The task still completes: the SHA is a record, not a verdict, and a
    git failure must never turn a delivered task into a failed one.
    """
    task_id = f"writeback-non-git-dir-{uuid.uuid4().hex[:10]}"
    not_a_repo = tmp_path / "not-a-repo"
    not_a_repo.mkdir()
    # The declared deliverable is on disk — the task HAS delivered, so
    # the empty-diff gate lets it through and the completion path runs.
    (not_a_repo / "delivered.py").write_text(
        "print('delivered')\n", encoding="utf-8"
    )

    agent = _make_agent(
        repo, on_query=lambda *_a, **_k: "Done.\nTEST_RESULT: PASSED"
    )
    task = _make_task(
        task_id,
        declaration=["delivered.py"],
        project_dir=str(not_a_repo),
    )

    ok = agent._execute_task_with_retry(task, max_retries=1)

    assert ok is True, (
        "a directory that is not a repository must not fail the task — the "
        "deliverable is on disk and the task is done"
    )
    assert _completed(agent, task)
    assert "task_checkpoint_commit_skipped" in _logged_events(agent), (
        "the clean-tree branch was not taken, so this test did not exercise "
        f"the case it claims to exercise: {_logged_events(agent)!r}"
    )
    assert _written_shas(agent) == [], (
        "nothing may be written when the history cannot be read: "
        f"{_written_shas(agent)!r}"
    )


# ---------------------------------------------------------------------------
# 3 — the helper on its own
# ---------------------------------------------------------------------------


def _bare_agent(repo: Path):
    """An agent skeleton with only what the helper reads."""
    from agent import AutonomousAgent

    agent = AutonomousAgent.__new__(AutonomousAgent)
    agent.project_dir = repo
    agent.logger = MagicMock()
    return agent


def test_the_helper_returns_none_for_a_repository_without_the_task(
    repo: Path,
):
    """No tagged commit → ``None``."""
    agent = _bare_agent(repo)
    task = _make_task(f"helper-missing-{uuid.uuid4().hex[:10]}")

    assert agent._latest_task_commit_sha(task) is None


def test_the_helper_returns_none_for_a_directory_that_is_not_a_repository(
    tmp_path: Path,
):
    """A directory that is not a repository → ``None``, and no exception."""
    agent = _bare_agent(tmp_path)
    task = _make_task(f"helper-not-a-repo-{uuid.uuid4().hex[:10]}")

    assert agent._latest_task_commit_sha(task) is None


def test_the_helper_spawns_no_process_for_a_directory_that_is_not_a_repository(
    tmp_path: Path, monkeypatch
):
    """A directory that is not a repository → no process is started at all.

    The answer is the same (``None``), but the WAY it is reached matters:
    a directory that is not a repository root has no history to read, so
    there is nothing to ask git about.  Asking anyway spawns a process
    that can only report "not a repository" — and a caller that counts
    the processes it starts (the capacity-wait integration test counts
    them to prove the recovery path starts no work) would see a
    ``git log`` appear where there is no git log to make.

    This is why the check happens BEFORE the spawn: "is this a
    repository root?" is a file-system fact, and reading it costs
    nothing.
    """
    import subprocess as subprocess_module

    not_a_repo = tmp_path / "not-a-repo"
    not_a_repo.mkdir()

    # ``subprocess.Popen`` is what the capacity-wait integration test
    # counts, and ``subprocess.run`` spawns through it — so this counts
    # exactly what that test counts.
    spawned: list = []
    real_popen = subprocess_module.Popen

    def _counting_popen(*args, **kwargs):
        argv = args[0] if args else kwargs.get("args")
        spawned.append(argv)
        return real_popen(*args, **kwargs)

    monkeypatch.setattr(subprocess_module, "Popen", _counting_popen)

    agent = _bare_agent(not_a_repo)
    task = _make_task(f"helper-no-spawn-{uuid.uuid4().hex[:10]}")

    assert agent._latest_task_commit_sha(task) is None
    assert spawned == [], (
        "a directory that is not a repository must not spawn git: "
        f"{spawned!r}"
    )


def test_the_helper_spawns_no_process_for_a_missing_directory(
    tmp_path: Path, monkeypatch
):
    """A directory that does not exist → no process is started either."""
    import subprocess as subprocess_module

    spawned: list = []
    real_popen = subprocess_module.Popen

    def _counting_popen(*args, **kwargs):
        argv = args[0] if args else kwargs.get("args")
        spawned.append(argv)
        return real_popen(*args, **kwargs)

    monkeypatch.setattr(subprocess_module, "Popen", _counting_popen)

    agent = _bare_agent(tmp_path)
    task = _make_task(f"helper-missing-dir-{uuid.uuid4().hex[:10]}")

    assert (
        agent._latest_task_commit_sha(
            task, project_dir=tmp_path / "does-not-exist"
        )
        is None
    )
    assert spawned == [], (
        f"a directory that does not exist must not spawn git: {spawned!r}"
    )


def test_the_helper_returns_none_for_a_missing_directory(tmp_path: Path):
    """A directory that does not exist → ``None``, and no exception."""
    agent = _bare_agent(tmp_path)
    task = _make_task(f"helper-missing-dir-{uuid.uuid4().hex[:10]}")

    assert (
        agent._latest_task_commit_sha(
            task, project_dir=tmp_path / "does-not-exist"
        )
        is None
    )


def test_the_helper_returns_none_when_git_log_fails(tmp_path: Path):
    """``git log`` exiting non-zero → ``None``, and no exception.

    A repository whose object store cannot be read is still a directory
    with a readable ``HEAD`` — and ``git log`` on it fails.  The helper
    has to answer "no commit" rather than raise, because it is called
    from the completion path, where an exception would turn a delivered
    task into a failed one.
    """
    broken = tmp_path / "broken-repo"
    broken.mkdir()
    (broken / "README.md").write_text("base\n", encoding="utf-8")
    _git(broken, "init", "-q")
    _git(broken, "config", "user.email", "writeback@example.com")
    _git(broken, "config", "user.name", "commit sha writeback")
    _git(broken, "add", "README.md")
    _git(broken, "commit", "-q", "-m", "base")
    # The objects are unreadable from now on: ``git log`` cannot walk
    # the history, while ``HEAD`` still names a commit.
    shutil.rmtree(broken / ".git" / "objects")
    (broken / ".git" / "objects").mkdir()

    probe = subprocess.run(
        ["git", "log", "--format=%H%x00%s"],
        cwd=str(broken),
        capture_output=True,
        text=True,
    )
    assert probe.returncode != 0, (
        "this fixture is meant to be a repository git cannot read a history "
        f"from, but ``git log`` exited 0: {probe.stdout!r}"
    )

    agent = _bare_agent(broken)
    task = _make_task(f"helper-git-fails-{uuid.uuid4().hex[:10]}")

    assert agent._latest_task_commit_sha(task) is None


def test_the_helper_survives_a_subject_that_is_not_utf8(tmp_path: Path):
    """A subject the strict decoder refuses → ``None``, and no exception.

    Git stores the bytes it was given: a repository can hold a commit
    subject that is not valid UTF-8, and ``subprocess`` with
    ``text=True`` raises ``UnicodeDecodeError`` on it — which is
    neither a timeout nor an ``OSError``.  The helper is called from the
    completion path, where an exception would turn a delivered task into
    a failed one, so it has to answer "no commit" instead of raising.
    """
    broken = tmp_path / "latin1-repo"
    broken.mkdir()
    (broken / "README.md").write_text("base\n", encoding="utf-8")
    _git(broken, "init", "-q")
    _git(broken, "config", "user.email", "writeback@example.com")
    _git(broken, "config", "user.name", "commit sha writeback")
    _git(broken, "add", "README.md")
    _git(broken, "commit", "-q", "-m", "base")
    # A commit object whose subject holds a raw 0xE9 byte.  ``git
    # commit`` would transcode it; writing the object directly does not.
    tree = subprocess.run(
        ["git", "write-tree"], cwd=str(broken), check=True, capture_output=True
    ).stdout.strip()
    raw = (
        b"tree " + tree
        + b"\nauthor T <t@t> 1700000000 +0000"
        + b"\ncommitter T <t@t> 1700000000 +0000"
        + b"\n\ncaf\xe9 subject\n"
    )
    sha = subprocess.run(
        ["git", "hash-object", "-t", "commit", "-w", "--stdin"],
        cwd=str(broken),
        check=True,
        input=raw,
        capture_output=True,
    ).stdout.strip().decode()
    subprocess.run(
        ["git", "update-ref", "HEAD", sha], cwd=str(broken), check=True
    )

    probe = subprocess.run(
        ["git", "log", "--format=%s"], cwd=str(broken), capture_output=True
    )
    assert b"\xe9" in probe.stdout, (
        "this fixture is meant to hold a subject that is not valid UTF-8, "
        f"but the raw subject was {probe.stdout!r}"
    )

    agent = _bare_agent(broken)
    task = _make_task(f"helper-latin1-{uuid.uuid4().hex[:10]}")

    assert agent._latest_task_commit_sha(task) is None


def test_the_helper_matches_the_gate_on_the_same_history(repo: Path):
    """``_task_has_prior_commit`` and ``_latest_task_commit_sha`` agree.

    They answer two questions about ONE commit, so they have to be
    driven by ONE criterion.  A commit that the gate recognises must be
    a commit the helper can name, and a commit the gate does not
    recognise must be one the helper cannot name either.
    """
    agent = _bare_agent(repo)
    task_id = f"helper-agrees-{uuid.uuid4().hex[:10]}"
    task = _make_task(task_id)

    assert agent._task_has_prior_commit(task) is False
    assert agent._latest_task_commit_sha(task) is None

    (repo / "delivered.py").write_text("print('delivered')\n", encoding="utf-8")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", f"[task-{task_id}] deliver the thing")

    assert agent._task_has_prior_commit(task) is True
    assert agent._latest_task_commit_sha(task) == _head_sha(repo)


def test_the_helper_ignores_a_commit_whose_tag_is_only_a_prefix_match(
    repo: Path,
):
    """``[task-<id>]`` must be the START of the subject.

    The gate and the helper share the criterion, so the helper must
    reject exactly what the gate rejects.
    """
    agent = _bare_agent(repo)
    task_id = f"helper-prefix-{uuid.uuid4().hex[:10]}"
    task = _make_task(task_id)

    (repo / "delivered.py").write_text("print('delivered')\n", encoding="utf-8")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", f"wip [task-{task_id}] later in the subject")

    assert agent._task_has_prior_commit(task) is False
    assert agent._latest_task_commit_sha(task) is None


def test_the_helper_ignores_a_tag_that_is_only_in_the_body(repo: Path):
    """A tag in the BODY is not a task checkpoint commit."""
    agent = _bare_agent(repo)
    task_id = f"helper-body-{uuid.uuid4().hex[:10]}"
    task = _make_task(task_id)

    (repo / "delivered.py").write_text("print('delivered')\n", encoding="utf-8")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", "wip", "-m", f"body mentions [task-{task_id}]")

    assert agent._task_has_prior_commit(task) is False
    assert agent._latest_task_commit_sha(task) is None


def test_the_helper_reads_the_tag_case_insensitively(repo: Path):
    """The tag is compared case-insensitively, like the gate's.

    The executor's own checkpoint commits are written by a rollback
    manager whose casing has changed over time; the gate accepts them
    either way, so the helper has to as well.
    """
    agent = _bare_agent(repo)
    task_id = f"helper-case-{uuid.uuid4().hex[:10]}"
    task = _make_task(task_id)

    (repo / "delivered.py").write_text("print('delivered')\n", encoding="utf-8")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", f"[TASK-{task_id}] deliver the thing")

    assert agent._task_has_prior_commit(task) is True
    assert agent._latest_task_commit_sha(task) == _head_sha(repo)
