"""The post-merge re-verify: the tree the finishing stage delivers is the
tree that was verified.

What this file witnesses
------------------------
The finishing stage delivers a tree.  That tree has to be the one the
verification round verified — a merge that changed the tree after the
verification makes the delivered tree a **different** tree, and pushing it
is pushing something nobody checked.

1. ``test_the_reverify_is_skipped_when_the_tree_did_not_change`` — the
   heads are the same → **no gate runs**, and the evidence says why
   ("无需重验（树未变）");
2. ``test_the_reverify_runs_between_the_merge_and_the_push`` — the order:
   merge → re-verify → push;
3. ``test_a_green_gate_lets_the_push_happen`` — the tree changed, the gate
   came out green → the stage goes on and pushes;
4. ``test_a_red_gate_stops_the_push`` — the tree changed, the gate came out
   red → **the push item never runs** and the stage fails;
5. ``test_no_declared_gate_skips_the_reverify_without_failing`` — a plan
   that declares no ``full_ci`` entry → the re-verify is skipped, the reason
   is recorded, and nothing fails;
6. ``test_an_unknown_verified_head_runs_the_gate`` — "don't know" is not
   "nothing changed": the gate runs.

The helpers are witnessed against the **real data shapes** (7–13): the
round scope file's ``rounds`` is a **dict**, and a real ``ci_entry`` is a
**shell command line** (``&&``, ``source``) — not an argv.

And the execution path itself (14–15): the executor really runs the gate
through the verification round's own runner, so a compound entry works and
the verdict is the exit code.

Test command::

    pytest backend/tests/unit/postprocess/test_postmerge_reverify.py -v
"""

from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Dict, List, Optional, Sequence

import pytest

from postprocess import progress as progress_module
from postprocess.executor import CommandRunner, ReverifyOutcome
from postprocess.models import AuditRecord, EvidenceRecord
from postprocess.orchestrator import PostProcessOrchestrator
from postprocess.report import TERMINAL_STATUS_COMPLETED, TERMINAL_STATUS_FAILED
from postprocess.reverify import (
    DEFAULT_CI_TIMEOUT_SECONDS,
    OUTCOME_CHANGED,
    OUTCOME_UNCHANGED,
    OUTCOME_UNKNOWN,
    TREE_UNCHANGED_REASON,
    UNKNOWN_GIT_HEAD,
    decide_reverify,
    load_ci_entry,
    split_entry,
    verification_git_head,
)
from tests.fixtures.postprocess.builders import FakeNotifier, make_item


#: The plan every case runs under.
PLAN_ID = "p1"

#: The commit the verification round verified.
VERIFIED_HEAD = "1111111111111111111111111111111111111111"

#: The commit the tree is on after the merge.
MERGED_HEAD = "2222222222222222222222222222222222222222"

#: The gate the plan declares — a real ``ci_entry`` is a **shell command
#: line**: 31 of the 139 real plans chain with ``&&`` and 4 activate a venv
#: with ``source``.
DECLARED_ENTRY = "source venv1/bin/activate && bash scripts/run_tests.sh"

#: The gate's own budget — the key the verification round reads.
DECLARED_TIMEOUT = 5400


# ---------------------------------------------------------------------------
# The environment
# ---------------------------------------------------------------------------


@pytest.fixture
def plans_root(tmp_path, monkeypatch) -> Path:
    """A private plans tree, so no case writes into the live one."""
    root = tmp_path / "plans"
    root.mkdir()
    monkeypatch.setenv("PDT_PLANS_DIR", str(root))
    monkeypatch.setattr(progress_module, "PLANS_DIR", root)
    return root


@pytest.fixture
def plan_dir(plans_root) -> Path:
    """The plan's own directory — where the requirement book lives."""
    directory = plans_root / PLAN_ID
    directory.mkdir()
    return directory


# ---------------------------------------------------------------------------
# The shapes
# ---------------------------------------------------------------------------


def merge_item() -> Dict[str, Any]:
    """The upstream-merge entry — the one the re-verify follows."""
    item = make_item(
        id="merge-origin-main",
        action="把 origin/main 合入工作分支",
        acceptance_predicate={"kind": "exit_code", "equals": 0},
        external=True,
    )
    item["command"] = ["git", "merge", "origin/main"]
    item["target"] = "origin/main"
    return item


def push_item() -> Dict[str, Any]:
    """The push entry — the one that must not run after a red gate."""
    item = make_item(
        id="push-land-branch",
        action="推送落地分支",
        acceptance_predicate={"kind": "exit_code", "equals": 0},
        external=True,
    )
    item["command"] = ["git", "push", "origin", "HEAD:refs/heads/land/x"]
    item["target"] = "origin"
    return item


def write_book(plan_dir: Path) -> Path:
    """Write the requirement book: a merge, then a push."""
    path = plan_dir / "postprocess.json"
    path.write_text(
        json.dumps({"items": [merge_item(), push_item()]}, ensure_ascii=False),
        encoding="utf-8",
    )
    return path


def write_round_scope(plan_dir: Path, head: str = VERIFIED_HEAD) -> Path:
    """Write the round scope file in its **real** shape.

    ``rounds`` is a **dict** keyed by the round number as a string — the
    shape the framework itself writes (``verification_round_scope``).
    """
    path = plan_dir / "verification_round_scope.json"
    path.write_text(
        json.dumps(
            {
                "version": 1,
                "rounds": {
                    "1": {"round": 1, "head_sha": "0" * 40},
                    "2": {
                        "round": 2,
                        "head_sha": head,
                        "prev_head_sha": "0" * 40,
                    },
                },
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )
    return path


def write_machine_plan(plan_dir: Path, entry: str = DECLARED_ENTRY) -> Path:
    """Write the machine plan that declares the whole-repo gate."""
    path = plan_dir / "verification_plan.json"
    path.write_text(
        json.dumps(
            {
                "verification_points": [
                    {
                        "id": "VP-001",
                        "title": "整仓门禁",
                        "verification_method": "full_ci",
                        "ci_entry": entry,
                        "ci_timeout_seconds": DECLARED_TIMEOUT,
                    }
                ]
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )
    return path


class RecordingExecutor:
    """An executor that records what it was asked to do.

    The point of the stand-in is that "the push ran" is a fact about a
    recorded call, not an inference from the absence of an error.  The
    events are recorded in **one** list so the order of the merge, the
    re-verify and the push can be asserted as a sequence.
    """

    def __init__(
        self,
        *,
        head: str = MERGED_HEAD,
        reverify_exit_code: int = 0,
    ) -> None:
        self.events: List[str] = []
        self.reverify_entries: List[Any] = []
        self._head = head
        self._reverify_exit_code = reverify_exit_code

    # -- the executor's surface ----------------------------------------

    def run_item(self, item: Any, *, approved_command: Any = None) -> Any:
        """Record the item and answer with a passing evidence record."""
        item_id = item["id"] if isinstance(item, dict) else item.id
        command = list(
            (item.get("command") if isinstance(item, dict) else item.command) or []
        )
        self.events.append(f"item:{item_id}")
        return (
            EvidenceRecord(
                item_id=item_id,
                command=command,
                exit_code=0,
                stdout="merged",
                stderr="",
            ),
            AuditRecord(action="merge", command=command, target="origin/main"),
        )

    def current_head(self) -> str:
        """The head the tree is on right now."""
        return self._head

    def run_reverify(self, entry: Any, *, plan_dir: Any = None) -> ReverifyOutcome:
        """Record the re-verify and answer with the configured verdict."""
        self.events.append("reverify")
        self.reverify_entries.append(entry)
        green = self._reverify_exit_code == 0
        return ReverifyOutcome(
            ran=True,
            exit_code=self._reverify_exit_code,
            stdout="gate: green" if green else "gate: red",
            stderr="",
            status="PASSED" if green else "FAILED",
            reason="重验通过" if green else "重验失败：门禁未通过",
        )


def stage(
    plan_dir: Path,
    executor: Any,
) -> PostProcessOrchestrator:
    """The finishing stage over one plan."""
    return PostProcessOrchestrator(
        PLAN_ID,
        plan_dir=plan_dir,
        executor=executor,
        notify=lambda *args, **kwargs: {},
        sink=FakeNotifier(),
    )


# ---------------------------------------------------------------------------
# The helpers: the real data shapes
# ---------------------------------------------------------------------------


def test_split_entry_keeps_a_compound_entry_whole() -> None:
    """A ``&&`` chain is a shell command line — it is handed to the shell."""
    argv, env = split_entry(
        "bash scripts/grep_guard.sh && bash scripts/run_tests.sh"
    )

    assert argv == [
        "bash",
        "-c",
        "bash scripts/grep_guard.sh && bash scripts/run_tests.sh",
    ], (
        "a compound entry split into argv cannot be executed: the ``&&`` "
        "would become a literal argument"
    )
    assert env == {}


def test_split_entry_hands_a_venv_activation_to_the_shell() -> None:
    """``source`` is a shell builtin — only a shell can run it."""
    argv, env = split_entry("source venv1/bin/activate && python scripts/ci_local.py")

    assert argv[0:2] == ["bash", "-c"], (
        "activating a venv is the shell's job; an argv array cannot do it"
    )
    assert argv[2] == "source venv1/bin/activate && python scripts/ci_local.py"
    assert env == {}


def test_split_entry_keeps_a_plain_entry_as_argv() -> None:
    """A plain entry is still an argv — no shell is borrowed for nothing."""
    argv, env = split_entry("bash scripts/run_tests.sh")

    assert argv == ["bash", "scripts/run_tests.sh"]
    assert env == {}


def test_split_entry_reads_a_leading_env_assignment() -> None:
    """``CI=true cmd`` — the assignment is an environment variable."""
    argv, env = split_entry("CI=true bash scripts/run_tests.sh")

    assert argv == ["bash", "scripts/run_tests.sh"]
    assert env == {"CI": "true"}


def test_verification_git_head_reads_the_last_round(plan_dir: Path) -> None:
    """The verified head is the **last** round's ``head_sha`` (rounds: dict)."""
    write_round_scope(plan_dir)

    assert verification_git_head(plan_dir) == VERIFIED_HEAD, (
        "the verified head is the last round's head_sha — the rounds are "
        "keyed by the round number, not by position"
    )


def test_verification_git_head_is_unknown_without_a_scope_file(plan_dir: Path) -> None:
    """No scope file → "unknown", never a made-up sha."""

    assert verification_git_head(plan_dir) == UNKNOWN_GIT_HEAD


def test_verification_git_head_falls_back_to_the_artifact_copy(plan_dir: Path) -> None:
    """The per-round forensic copy is the fallback source."""
    artifacts = plan_dir / "vp_artifacts" / "VP-001"
    artifacts.mkdir(parents=True)
    (artifacts / "ci_output.round-2.json").write_text(
        json.dumps({"vp_id": "VP-001", "git_head": "3" * 40}),
        encoding="utf-8",
    )

    assert verification_git_head(plan_dir) == "3" * 40


def test_load_ci_entry_reads_the_full_ci_declaration(plan_dir: Path) -> None:
    """The gate entry is the ``full_ci`` point's own ``ci_entry``."""
    write_machine_plan(plan_dir)

    entry = load_ci_entry(plan_dir)

    assert entry is not None
    assert entry.entry == DECLARED_ENTRY
    assert entry.vp_id == "VP-001"
    assert entry.timeout_seconds == DECLARED_TIMEOUT, (
        "the budget is the key the verification round reads "
        "(``ci_timeout_seconds``)"
    )
    assert tuple(entry.argv[0:2]) == ("bash", "-c"), (
        "a compound entry is handed to the shell whole"
    )


def test_load_ci_entry_is_none_without_a_full_ci_point(plan_dir: Path) -> None:
    """A plan that declares no ``full_ci`` has no gate to run."""
    (plan_dir / "verification_plan.json").write_text(
        json.dumps(
            {
                "verification_points": [
                    {"id": "VP-001", "verification_method": "code_review"}
                ]
            }
        ),
        encoding="utf-8",
    )

    assert load_ci_entry(plan_dir) is None


# ---------------------------------------------------------------------------
# The decision
# ---------------------------------------------------------------------------


def test_the_decision_says_unchanged_when_the_heads_match(plan_dir: Path) -> None:
    """Same head → no re-verify: the tree did not change."""
    write_round_scope(plan_dir)

    decision = decide_reverify(plan_dir, VERIFIED_HEAD)

    assert decision.outcome == OUTCOME_UNCHANGED
    assert not decision.should_run
    assert TREE_UNCHANGED_REASON in decision.reason


def test_the_decision_says_changed_when_the_heads_differ(plan_dir: Path) -> None:
    """Different head → the tree is not the verified one."""
    write_round_scope(plan_dir)

    decision = decide_reverify(plan_dir, MERGED_HEAD)

    assert decision.outcome == OUTCOME_CHANGED
    assert decision.should_run


def test_the_decision_says_changed_when_the_merge_moved_the_head(plan_dir: Path) -> None:
    """A merge that moved the head changed the tree — no scope file needed."""
    write_round_scope(plan_dir)

    decision = decide_reverify(
        plan_dir, MERGED_HEAD, head_before=VERIFIED_HEAD,
    )

    assert decision.outcome == OUTCOME_CHANGED, (
        "the merge moved the head — the tree is not the verified one, and "
        "that fact does not depend on any file"
    )


def test_the_decision_is_unknown_without_a_verified_head(plan_dir: Path) -> None:
    """No scope file → unknown → the gate runs ("don't know" is not "fine")."""

    decision = decide_reverify(plan_dir, MERGED_HEAD)

    assert decision.outcome == OUTCOME_UNKNOWN
    assert decision.should_run, (
        "an unknown verified head is not a green light: the gate runs"
    )


# ---------------------------------------------------------------------------
# The stage: the re-verify runs between the merge and the push
# ---------------------------------------------------------------------------


def test_the_reverify_is_skipped_when_the_tree_did_not_change(
    plan_dir: Path,
) -> None:
    """Same head → no gate runs, and the evidence says why."""
    write_book(plan_dir)
    write_round_scope(plan_dir, head=MERGED_HEAD)
    executor = RecordingExecutor(head=MERGED_HEAD)

    report = stage(plan_dir, executor).start()

    assert executor.reverify_entries == [], (
        "the tree did not change — running the gate again would be work "
        "without a reason"
    )
    assert executor.events == ["item:merge-origin-main", "item:push-land-branch"], (
        "the stage goes on: the merge, then the push"
    )
    excerpt = report["items"][0]["evidence_excerpt"]
    assert TREE_UNCHANGED_REASON in excerpt, (
        "the evidence says **why** the re-verify was skipped — a reader of "
        "the report must not have to guess"
    )
    assert report["terminal_status"] == TERMINAL_STATUS_COMPLETED


def test_the_reverify_runs_between_the_merge_and_the_push(
    plan_dir: Path,
) -> None:
    """The order is the whole point: merge → re-verify → push."""
    write_book(plan_dir)
    write_round_scope(plan_dir)
    write_machine_plan(plan_dir)
    executor = RecordingExecutor(head=MERGED_HEAD)

    stage(plan_dir, executor).start()

    assert executor.events == [
        "item:merge-origin-main",
        "reverify",
        "item:push-land-branch",
    ], (
        "the re-verify runs after the merge and before the push — a gate "
        "that runs after the push is a gate that runs too late"
    )


def test_a_green_gate_lets_the_push_happen(plan_dir: Path) -> None:
    """The tree changed, the gate came out green → the stage goes on."""
    write_book(plan_dir)
    write_round_scope(plan_dir)
    write_machine_plan(plan_dir)
    executor = RecordingExecutor(head=MERGED_HEAD, reverify_exit_code=0)

    report = stage(plan_dir, executor).start()

    assert executor.reverify_entries, "the gate ran"
    assert "item:push-land-branch" in executor.events, (
        "a green gate lets the push happen"
    )
    assert report["terminal_status"] == TERMINAL_STATUS_COMPLETED
    assert [entry["verdict"] for entry in report["items"]] == ["PASS", "PASS"]


def test_a_red_gate_stops_the_push(plan_dir: Path) -> None:
    """The tree changed, the gate came out red → the push never runs."""
    write_book(plan_dir)
    write_round_scope(plan_dir)
    write_machine_plan(plan_dir)
    executor = RecordingExecutor(head=MERGED_HEAD, reverify_exit_code=1)

    report = stage(plan_dir, executor).start()

    assert "item:push-land-branch" not in executor.events, (
        "a red gate must stop the push — that is the whole reason the gate "
        "is run at all"
    )
    assert report["terminal_status"] == TERMINAL_STATUS_FAILED, (
        "the stage fails: the tree it would deliver is not the verified one"
    )
    verdicts = {entry["id"]: entry["verdict"] for entry in report["items"]}
    assert verdicts["merge-origin-main"] == "FAIL", (
        "the item the gate belongs to reports the failure"
    )


def test_no_declared_gate_skips_the_reverify_without_failing(
    plan_dir: Path,
) -> None:
    """A plan that declares no gate → the re-verify is skipped, nothing fails."""
    write_book(plan_dir)
    write_round_scope(plan_dir)
    # No verification_plan.json at all.
    executor = RecordingExecutor(head=MERGED_HEAD)

    report = stage(plan_dir, executor).start()

    assert executor.reverify_entries == [], (
        "there is no gate to run — the stage does not go looking for one"
    )
    assert "item:push-land-branch" in executor.events, (
        "a missing declaration is not a failure"
    )
    assert report["terminal_status"] == "completed"


def test_an_unknown_verified_head_runs_the_gate(plan_dir: Path) -> None:
    """"Don't know" is not "nothing changed" — the gate runs."""
    write_book(plan_dir)
    write_machine_plan(plan_dir)
    # No round scope file: the verified head is unknown.
    executor = RecordingExecutor(head=MERGED_HEAD)

    stage(plan_dir, executor).start()

    assert executor.reverify_entries, (
        "an unknown verified head is not a green light: the gate runs"
    )


# ---------------------------------------------------------------------------
# The execution path: the real runner
# ---------------------------------------------------------------------------


def test_the_executor_runs_a_compound_entry_the_way_the_round_does(
    tmp_path: Path,
    plan_dir: Path,
) -> None:
    """A compound entry really runs — through the verification round's runner."""
    write_machine_plan(plan_dir, entry="true && true")
    runner = CommandRunner({"items": []}, workspace=tmp_path)

    entry = load_ci_entry(plan_dir)
    outcome = runner.run_reverify(entry, plan_dir=plan_dir)

    assert outcome.ran, (
        "the gate really ran — a compound entry is executed by the same "
        "runner the verification round uses"
    )
    assert outcome.passed, (
        f"the gate's exit code is the verdict (exit={outcome.exit_code}, "
        f"reason={outcome.reason})"
    )


def test_the_executor_reports_a_red_gate(
    tmp_path: Path,
    plan_dir: Path,
) -> None:
    """A gate that fails is a non-zero exit code, not an exception."""
    write_machine_plan(plan_dir, entry="false")
    runner = CommandRunner({"items": []}, workspace=tmp_path)

    entry = load_ci_entry(plan_dir)
    outcome = runner.run_reverify(entry, plan_dir=plan_dir)

    assert outcome.ran
    assert not outcome.passed, "a red gate is not a pass"
    assert outcome.exit_code != 0


