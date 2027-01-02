"""The deterministic audit gates, and the two places they are wired in.

What these gates are
--------------------

The execution-time audit chain has exactly two steps that spend a model:
the inline spec/code review and the second-pass adversarial review.
Both fail open -- a network error or an unparsable reply lets the task
through.  The defects they keep catching, though, are a narrow and
repetitive class: a file that does not parse, a test file that lost its
tests, a binary artefact replaced by a text stub, a commit the answer
claims and the repository does not have, an answer that hands the
verification back to the user.

``backend/execution_audit_gates.py`` states each of those as a rule, and
these tests pin the rules: one case that fires and one that does not,
for every rule, plus the fail-open cases (no tree, no git) that must
NOT turn a gate into a wall.

The two wiring cases drive the real ``_execute_task_with_retry`` against
a real (tmp) git repository.  A gate that only exists in a copy of the
branch cannot be observed -- the same lesson
``test_undeclared_write_gate_enforced.py`` records for the undeclared
write, and ``test_audit_second_pass.py`` for the audit veto.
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

from execution_audit_gates import (  # noqa: E402
    run_change_set_gates,
    run_evidence_gates,
)


# ---------------------------------------------------------------------------
# The repository the rules are read against
# ---------------------------------------------------------------------------


def _git(repo: Path, *args: str) -> str:
    proc = subprocess.run(
        ["git", *args],
        cwd=str(repo),
        check=True,
        capture_output=True,
        text=True,
    )
    return proc.stdout.strip()


@pytest.fixture()
def repo(tmp_path: Path) -> Path:
    """A tiny git repository with one source file and one test file."""
    root = tmp_path / "repo"
    (root / "src").mkdir(parents=True)
    (root / "tests").mkdir(parents=True)
    (root / "src" / "app.py").write_text(
        "def value():\n    return 1\n", encoding="utf-8"
    )
    (root / "tests" / "test_app.py").write_text(
        "def test_one():\n    assert True\n\n\n"
        "def test_two():\n    assert True\n",
        encoding="utf-8",
    )
    (root / "notes.md").write_text("plain notes\n", encoding="utf-8")
    # A real PNG: the signature plus enough bytes that a text stub is
    # unambiguously smaller than it.
    (root / "shot.png").write_bytes(b"\x89PNG\r\n\x1a\n" + b"0" * 4096)
    _git(root, "init", "-q")
    _git(root, "config", "user.email", "gates@example.com")
    _git(root, "config", "user.name", "mechanical audit gates")
    _git(root, "add", "-A")
    _git(root, "commit", "-q", "-m", "base")
    return root


@pytest.fixture()
def baseline(repo: Path) -> str:
    """The commit the repository sits on -- the attempt's baseline."""
    return _git(repo, "rev-parse", "HEAD")


def _gates(blocks) -> list[str]:
    """The names of the rules that fired."""
    return [block.gate for block in blocks]


# ---------------------------------------------------------------------------
# R1 -- syntax
# ---------------------------------------------------------------------------


def test_a_file_that_does_not_parse_is_blocked(repo, baseline):
    """The shape a test suite cannot even collect."""
    (repo / "src" / "app.py").write_text("def value(:\n", encoding="utf-8")

    blocks = run_change_set_gates(
        repo, ["src/app.py"], baseline, ""
    )

    assert "syntax" in _gates(blocks)
    assert "src/app.py" in blocks[0].paths


def test_a_file_that_parses_is_not_blocked(repo, baseline):
    """The control: the same file, still valid."""
    (repo / "src" / "app.py").write_text(
        "def value():\n    return 2\n", encoding="utf-8"
    )

    blocks = run_change_set_gates(
        repo, ["src/app.py"], baseline, ""
    )

    assert blocks == []


def test_a_test_file_that_cannot_be_collected_is_blocked(repo, baseline):
    """A file can parse and still fail to import.

    The syntax rule alone cannot see this one: the name it imports does
    not exist.  Only a collection sees it.
    """
    (repo / "tests" / "test_app.py").write_text(
        "import a_module_that_does_not_exist\n\n\n"
        "def test_one():\n    assert True\n",
        encoding="utf-8",
    )

    blocks = run_change_set_gates(
        repo, ["tests/test_app.py"], baseline, ""
    )

    assert "syntax" in _gates(blocks)


def test_a_test_file_that_collects_is_not_blocked(repo, baseline):
    """The control for the collection check."""
    (repo / "tests" / "test_app.py").write_text(
        "def test_one():\n    assert True\n\n\n"
        "def test_two():\n    assert True\n",
        encoding="utf-8",
    )

    blocks = run_change_set_gates(
        repo, ["tests/test_app.py"], baseline, ""
    )

    assert blocks == []


def test_the_collection_check_leaves_nothing_behind(repo, baseline):
    """The gate runs inside the attempt's tree, and the tree is staged
    right after.  A ``.pytest_cache`` or a ``__pycache__`` left behind
    would ride into the checkpoint commit.
    """
    (repo / "tests" / "test_app.py").write_text(
        "def test_one():\n    assert True\n", encoding="utf-8"
    )

    run_change_set_gates(repo, ["tests/test_app.py"], baseline, "")

    leftovers = [
        p for p in repo.rglob("*")
        if p.name in {"__pycache__", ".pytest_cache"}
    ]
    assert leftovers == []


# ---------------------------------------------------------------------------
# R2 -- test shrinkage
# ---------------------------------------------------------------------------


def test_a_test_file_that_lost_a_test_is_blocked(repo, baseline):
    """The shape: a suite whose coverage was quietly deleted."""
    (repo / "tests" / "test_app.py").write_text(
        "def test_one():\n    assert True\n", encoding="utf-8"
    )

    blocks = run_change_set_gates(
        repo, ["tests/test_app.py"], baseline, ""
    )

    assert "test_shrink" in _gates(blocks)
    assert "2 -> 1" in blocks[0].reason


def test_a_test_file_that_kept_its_tests_is_not_blocked(repo, baseline):
    """The control: the same file with one more test, not one fewer."""
    (repo / "tests" / "test_app.py").write_text(
        "def test_one():\n    assert True\n\n\n"
        "def test_two():\n    assert True\n\n\n"
        "def test_three():\n    assert True\n",
        encoding="utf-8",
    )

    blocks = run_change_set_gates(
        repo, ["tests/test_app.py"], baseline, ""
    )

    assert blocks == []


def test_without_a_baseline_the_shrinkage_rule_says_nothing(repo):
    """No baseline means no "before" to compare against.

    A rule that cannot answer must not become a rule that blocks.
    """
    (repo / "tests" / "test_app.py").write_text(
        "def test_one():\n    assert True\n", encoding="utf-8"
    )

    blocks = run_change_set_gates(repo, ["tests/test_app.py"], "", "")

    assert "test_shrink" not in _gates(blocks)


# ---------------------------------------------------------------------------
# R3 -- diff text written into a file
# ---------------------------------------------------------------------------


def test_diff_text_written_into_a_source_file_is_blocked(repo, baseline):
    """The shape: the patch pasted over the file it was meant to change."""
    (repo / "src" / "app.js").write_text(
        "export const value = 1;\n\n@@ -1,3 +1,7 @@\n+ added line\n",
        encoding="utf-8",
    )

    blocks = run_change_set_gates(
        repo, ["src/app.js"], baseline, ""
    )

    assert "diff_text_in_source" in _gates(blocks)
    assert "src/app.js" in blocks[0].paths


def test_a_source_file_that_already_held_diff_text_is_not_blocked(repo, baseline):
    """The control: the baseline held the same markers.

    A file that legitimately contains a diff -- a fixture, a test case
    for a diff parser -- is not a defect.
    """
    (repo / "src" / "app.js").write_text(
        "export const value = 1;\n\n@@ -1,3 +1,7 @@\n+ added line\n",
        encoding="utf-8",
    )
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", "fixture with diff text")
    new_baseline = _git(repo, "rev-parse", "HEAD")

    blocks = run_change_set_gates(
        repo, ["src/app.js"], new_baseline, ""
    )

    assert "diff_text_in_source" not in _gates(blocks)


def test_a_document_may_show_a_diff(repo, baseline):
    """The other control: the rule judges source files, not documents.

    A changelog entry, a guide that explains a patch, a note that
    quotes one -- refusing those would block honest work on the
    shape of the accident the rule was written for.
    """
    (repo / "notes.md").write_text(
        "plain notes\n\n@@ -1,3 +1,7 @@\n+ added line\n", encoding="utf-8"
    )

    blocks = run_change_set_gates(
        repo, ["notes.md"], baseline, ""
    )

    assert blocks == []


# ---------------------------------------------------------------------------
# R4 -- binary integrity
# ---------------------------------------------------------------------------


def test_a_png_replaced_by_a_text_stub_is_blocked(repo, baseline):
    """The shape: the picture is gone and a description of it is in its
    place.  A repository check that only asks whether the file exists is
    answered by the stub.
    """
    (repo / "shot.png").write_bytes(b"(binary PNG,1536x816)")

    blocks = run_change_set_gates(
        repo, ["shot.png"], baseline, ""
    )

    assert "binary_integrity" in _gates(blocks)
    assert "shot.png" in blocks[0].paths


def test_a_real_png_is_not_blocked(repo, baseline):
    """The control: the same file, still a PNG."""
    (repo / "shot.png").write_bytes(
        b"\x89PNG\r\n\x1a\n" + b"0" * 4096 + b"1" * 16
    )

    blocks = run_change_set_gates(
        repo, ["shot.png"], baseline, ""
    )

    assert blocks == []


# ---------------------------------------------------------------------------
# R5 / R11 -- a claimed commit
# ---------------------------------------------------------------------------


def test_a_claimed_commit_that_is_not_there_is_blocked(repo, baseline):
    """The shape: the answer names a commit the repository never had."""
    blocks = run_change_set_gates(
        repo,
        ["src/app.py"],
        baseline,
        "Done. The fix is in commit `2596ce4ab`.",
    )

    assert "claimed_exists" in _gates(blocks)
    assert "2596ce4ab" in blocks[0].reason


def test_a_claimed_commit_that_is_there_is_not_blocked(repo, baseline):
    """The control: the answer names a commit that exists."""
    blocks = run_change_set_gates(
        repo,
        ["src/app.py"],
        baseline,
        f"Done. The fix is in commit `{baseline}`.",
    )

    assert blocks == []


def test_a_sha_that_is_not_a_commit_is_not_blocked(repo, baseline):
    """The rule asks "is this a commit?".

    A sha that names some other object -- a blob, say -- is a
    different claim, and this rule does not judge it.  Without this
    case, any answer quoting a content hash would be refused.
    """
    blob = _git(repo, "rev-parse", "HEAD:src/app.py")
    assert blob != baseline

    blocks = run_change_set_gates(
        repo, ["src/app.py"], baseline, f"the file hashes to `{blob}`"
    )

    assert blocks == []


# ---------------------------------------------------------------------------
# Fail open
# ---------------------------------------------------------------------------


def test_a_tree_that_is_not_there_blocks_nothing(tmp_path):
    """No tree, no judgement."""
    blocks = run_change_set_gates(
        tmp_path / "not-a-tree", ["src/app.py"], "abc1234", "commit `deadbee`"
    )

    assert blocks == []


def test_a_tree_git_cannot_read_blocks_nothing(tmp_path):
    """A directory that is not a repository: the rules that need git say
    nothing, and the ones that do not still say what they can.
    """
    plain = tmp_path / "plain"
    plain.mkdir()
    (plain / "app.py").write_text("def value():\n    return 1\n", "utf-8")

    blocks = run_change_set_gates(
        plain, ["app.py"], "abc1234", "the fix is in commit `deadbee`"
    )

    assert blocks == []


def _count_spawns(monkeypatch):
    """Record every child process the code under test starts.

    The count is the evidence, the way the integration lane's count is:
    a rule that has nothing to judge must not start a process, and the
    only way to know that is to watch for one.
    """
    started = []
    real_popen = subprocess.Popen

    def _counting_popen(*args, **kwargs):
        argv = args[0] if args else kwargs.get("args")
        started.append(argv)
        return real_popen(*args, **kwargs)

    monkeypatch.setattr(subprocess, "Popen", _counting_popen)
    return started


def test_nothing_is_spawned_when_there_is_nothing_to_judge(repo, baseline, monkeypatch):
    """An answer that claims no commit needs no git call at all.

    Not even the "is this a repository" one: the rule has no question
    to ask until the answer names a commit.  A task that ends is
    exactly where the executor is trying to start nothing, and a
    ``git rev-parse --git-dir`` spawned for every task that ends is a
    process spent on a question nobody asked.
    """
    started = _count_spawns(monkeypatch)

    run_change_set_gates(repo, ["src/app.py"], baseline, "All done.")
    run_evidence_gates(
        "All done.", repo, has_runnable_command=False, is_report=False
    )

    assert started == [], (
        f"the gates started a process for an answer that claims nothing: "
        f"{started!r}"
    )


def test_git_is_asked_when_the_answer_claims_a_commit(repo, baseline, monkeypatch):
    """The other half: a claimed commit IS a question, and it is asked.

    The short-circuit above must not become a rule that never asks.
    """
    started = _count_spawns(monkeypatch)

    blocks = run_change_set_gates(
        repo, ["src/app.py"], baseline, f"the fix is in `{baseline}`"
    )

    assert started, "a claimed commit has to be asked about"
    assert blocks == []


def test_a_file_of_unknown_format_is_the_one_case_git_is_asked_about(
    repo, baseline, monkeypatch
):
    """The binary rule asks git only about files whose format it does not know.

    A change set of text files cannot hold a binary artefact this
    module cannot already recognise, so asking git about it spends a
    process for nothing.
    """
    (repo / "assets").mkdir()
    (repo / "assets" / "blob.dat").write_bytes(b"\x00\x01\x02" * 100)
    started = _count_spawns(monkeypatch)

    run_change_set_gates(repo, ["assets/blob.dat"], baseline, "")

    assert started, (
        "a file whose format this module does not know may still be "
        "binary, so git has to be asked about it"
    )


def test_a_missing_file_is_not_a_defect(repo, baseline):
    """A path in the change set that is not on disk any more -- a deleted
    file -- has no content to judge.
    """
    blocks = run_change_set_gates(
        repo, ["src/gone.py"], baseline, ""
    )

    assert blocks == []


# ---------------------------------------------------------------------------
# R8 / R9 / R10 -- the evidence in the room
# ---------------------------------------------------------------------------


def test_an_answer_without_terminal_output_is_blocked():
    """The shape: the work is claimed, never shown."""
    blocks = run_evidence_gates(
        "All done, everything works.\nTEST_RESULT: PASSED",
        None,
        has_runnable_command=False,
        is_report=False,
    )

    assert "terminal_output" in _gates(blocks)


def test_an_answer_with_terminal_output_is_not_blocked_for_that():
    """The control: the command and what it printed."""
    answer = (
        "Fixed in src/app.py:42.\n\n"
        "```\n"
        "$ pytest tests/test_app.py -q\n"
        "3 passed in 0.12s\n"
        "```\n"
    )
    blocks = run_evidence_gates(
        answer, None, has_runnable_command=False, is_report=False
    )

    assert "terminal_output" not in _gates(blocks)
    assert "reference_present" not in _gates(blocks)


def test_an_answer_that_names_no_file_is_blocked():
    """The shape: nothing in the answer that can be checked."""
    blocks = run_evidence_gates(
        "It is all correct.\n", None,
        has_runnable_command=True, is_report=False,
    )

    assert "reference_present" in _gates(blocks)


def test_an_answer_that_hands_the_work_back_is_blocked():
    """The shape: the verification is the user's job now."""
    blocks = run_evidence_gates(
        "I changed src/app.py:42. 请你确认 the result.\n",
        None,
        has_runnable_command=True,
        is_report=False,
    )

    assert "defers_to_user" in _gates(blocks)


def test_a_report_task_is_judged_on_its_own_text():
    """A report's deliverable is the file, so the answer it is judged on
    is the report -- and a report with no terminal output in it has not
    shown its work either.
    """
    blocks = run_evidence_gates(
        "The audit found nothing.\n", None,
        has_runnable_command=True, is_report=True,
    )

    assert "terminal_output" in _gates(blocks)


# ---------------------------------------------------------------------------
# The executor wiring
# ---------------------------------------------------------------------------


def _make_task(declaration=None, test_command: str = ""):
    """A task that declares the paths it is going to touch."""
    from task import SubTask

    return SubTask(
        # Unique per run: the Edit/Write guard's refusal marker is keyed
        # by task id and lives in the system temp dir, so a fixed id
        # would let one run's marker leak into the next one's diagnosis.
        id=f"mechanical-gate-{uuid.uuid4().hex[:10]}",
        title="Extend the module",
        description="Add a value() helper and its test.",
        test_command=test_command,
        files_to_modify=(
            ["src/app.py"] if declaration is None else list(declaration)
        ),
    )


def _make_agent(repo: Path, *, writes: dict[str, str], answer: str = ""):
    """An ``AutonomousAgent`` skeleton whose sub-agent writes ``writes``.

    The fake coding tool writes the files DIRECTLY (``Path.write_text``),
    which is what a shell redirection looks like from the executor's
    side: no Edit/Write tool call, so the tool guard never sees it.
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
    agent.task_manager.tasks_file = (
        Path(tempfile.mkdtemp(prefix="pdt-mechanical-gate-"))
        / "tasks.json"
    )
    agent.task_manager.record_task_superseded.return_value = False
    agent.plan_id = "pdt-mechanical-gate"
    agent.rollback_manager = MagicMock()
    agent._session_task_completed_counts = {}
    agent._failure_occurrences = {}
    agent._refinement_count = 0
    agent.git_manager = GitManager(str(repo))

    #: Every scene the coding tool was asked for, in order.  The
    #: sub-agent's own call carries no scene; the audit's carries
    #: ``audit_second_pass``; the inline review's carries ``execution``.
    agent.query_scenes: list[str] = []

    def _fake_query(*args, **kwargs) -> str:
        scene = kwargs.get("scene")
        agent.query_scenes.append(scene or "subagent")
        if scene == "audit_second_pass":
            return "AUDIT_VERDICT: PASSED"
        for rel, content in writes.items():
            target = repo / rel
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(content, encoding="utf-8")
        return answer or "Done.\nTEST_RESULT: PASSED"

    agent.coding_tool = MagicMock()
    agent.coding_tool.query.side_effect = _fake_query

    # Everything around the gates under test is neutralised so a failure
    # can only come from the gate itself.
    agent._preflight_test_command_skip = MagicMock(return_value=False)
    agent._parse_test_result = MagicMock(return_value=(True, ""))
    agent._cross_verify_test_result = MagicMock(return_value=(True, ""))
    agent._task_declared_files_exist = MagicMock(return_value=True)
    agent._get_git_diff_stat_for_review = MagicMock(
        return_value=" src/app.py | 2 +-\n"
    )
    agent._refine_after_failure = MagicMock()
    agent._persist_task_status = MagicMock()
    agent._commit_task_changes = MagicMock()
    agent._audit_task_second_pass = MagicMock(return_value=(True, ""))
    agent._inline_spec_code_review = MagicMock(
        return_value={
            "spec_compliance": "high",
            "code_quality": "high",
            "should_block": False,
            "reason": "",
        }
    )
    return agent


def _status_updates(agent) -> list[str]:
    """Every status the run wrote, in order."""
    return [
        call.args[1]
        for call in agent.task_manager.update_task_status.call_args_list
        if len(call.args) >= 2
    ]


def _gate_events(agent) -> list[dict]:
    """The payload of every ``mechanical_audit_gate_blocked`` event."""
    events = []
    for call in agent.logger.warning.call_args_list:
        if call.args and call.args[0] == "mechanical_audit_gate_blocked":
            events.append(call.kwargs.get("data") or {})
    return events


def test_a_broken_file_blocks_the_task_before_the_review(repo):
    """The gate runs BEFORE the review that spends a model.

    A file that does not parse is a verdict on its own, so the review
    is never asked about it.
    """
    agent = _make_agent(
        repo, writes={"src/app.py": "def value(:\n"},
    )
    task = _make_task()

    ok = agent._execute_task_with_retry(task, max_retries=1)

    assert ok is False, (
        "a change that does not parse must not complete the task"
    )
    assert "pending" in _status_updates(agent), (
        "a blocked task goes back to pending, the way a blocked review "
        "puts it back"
    )
    assert "completed" not in _status_updates(agent)
    assert agent._commit_task_changes.call_count == 0, (
        "no git checkpoint may be written for a task the gate refused"
    )
    assert agent._inline_spec_code_review.call_count == 0, (
        "the review that spends a model must not be asked about a case "
        "the rules already settled"
    )
    events = _gate_events(agent)
    assert events, "the blocked gate recorded no event"
    assert events[0]["gate"] == "syntax"
    assert events[0]["paths"] == ["src/app.py"]
    assert "src/app.py" in events[0]["reason"]


def test_a_sound_change_still_reaches_the_review(repo):
    """The control: the gate must not fire on a change that is fine."""
    agent = _make_agent(
        repo, writes={"src/app.py": "def value():\n    return 2\n"},
    )
    task = _make_task()

    ok = agent._execute_task_with_retry(task, max_retries=1)

    assert ok is True, "a sound change must still complete the task"
    assert agent._inline_spec_code_review.call_count == 1, (
        "the review is still the thing that judges a sound change"
    )
    assert _gate_events(agent) == []


def test_a_commandless_task_without_terminal_output_never_reaches_the_model(repo):
    """The second pass is asked "does this answer satisfy the spec?" --
    but an answer that shows no work is not a matter of opinion.
    """
    agent = _make_agent(
        repo,
        writes={"src/app.py": "def value():\n    return 2\n"},
        answer="All done, everything works.\nTEST_RESULT: PASSED",
    )
    agent._audit_task_second_pass = (
        agent.__class__._audit_task_second_pass.__get__(agent)
    )
    task = _make_task(test_command="")

    ok = agent._execute_task_with_retry(task, max_retries=1)

    assert ok is False, (
        "an answer that shows no terminal output must not complete a task "
        "that has no other second signal"
    )
    assert "audit_second_pass" not in agent.query_scenes, (
        "the model must not be asked about an answer the rules already "
        "refused"
    )
    events = _gate_events(agent)
    assert events, "the blocked gate recorded no event"
    assert events[0]["gate"] == "terminal_output"
    assert events[0]["stage"] == "second_pass"


def test_a_commandless_task_with_terminal_output_still_reaches_the_model(repo):
    """The control: an answer that shows its work goes on to the review."""
    answer = (
        "Fixed in src/app.py:42.\n\n"
        "```\n"
        "$ pytest tests/test_app.py -q\n"
        "3 passed in 0.12s\n"
        "```\n"
        "TEST_RESULT: PASSED\n"
    )
    agent = _make_agent(
        repo,
        writes={"src/app.py": "def value():\n    return 2\n"},
        answer=answer,
    )
    agent._audit_task_second_pass = (
        agent.__class__._audit_task_second_pass.__get__(agent)
    )
    task = _make_task(test_command="")

    agent._execute_task_with_retry(task, max_retries=1)

    assert "audit_second_pass" in agent.query_scenes, (
        "an answer that carries its evidence must still be judged by the "
        "reviewer"
    )
    assert _gate_events(agent) == []
