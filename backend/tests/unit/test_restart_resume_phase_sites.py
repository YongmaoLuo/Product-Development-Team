"""Every phase that talks to the model records its session **before** the
dispatch — so a cut-off agent is resumed instead of restarted.

The defect this file nails
--------------------------
Nine dispatch sites recorded the session id **after** the dispatch
returned, or not at all:

* ``prd_generator`` / ``arch_generator`` / ``test_design_generator``
  opened a bare ``JsonSession()`` and persisted it after the answer;
* ``tasks_generator`` persisted nothing at all;
* ``repair_generator``'s repair-content call persisted after the answer,
  and the repair step's "fill in the acceptance command" sub-dispatch
  had no record of its own at all;
* the verification round's planning and the merge audit passed **no**
  session;
* the postprocess conflict resolver passed no session either.

For every one of them, an agent that was cut off mid-dispatch left
nothing behind, so the next entry into that phase started from nothing
and the whole context was paid for twice.

What this pins, per site
------------------------
1. **The record exists before the dispatch goes out.**  The site is
   driven with a tool that raises at the dispatch; the assertion is
   made against the sidecar *as the dispatch saw it* — the tool reads
   the sidecar at dispatch time, so "before" is a fact about the order
   of the two operations, not about a later read.
2. **The next entry resumes the same session.**  The second call's
   dispatch carries a session id (not a pinned one) and it is the id
   the interrupted dispatch was running under.
3. **A finished operation does not leak into the next one.**  After the
   operation completes there is no in-flight record, so the next entry
   is a new conversation.

The tool double
---------------
A coding-tool double, not the real CLI: these cases are about *which
session the handle carries when the dispatch happens*, and the real
CLI's argv is already pinned by
``tests/unit/test_session_reuse_planning_phases.py``.  The double
emulates the one behaviour the resume contract depends on — the real
tool writes the id it used back onto the handle at every dispatch
(``coding_tool._remember``) — because a double that skipped that would
make every "the next call resumes" assertion vacuous.
"""

from __future__ import annotations

import json
import sys
from pathlib import Path
from typing import Any, Dict, List, Optional

import pytest

_BACKEND_DIR = Path(__file__).resolve().parents[2]
if str(_BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(_BACKEND_DIR))

from coding_tool import current_json_session  # noqa: E402
from merge_audit import MergeAudit, PathAudit  # noqa: E402
from plan_sessions import (  # noqa: E402
    KEY_ARCH,
    KEY_MERGE_AUDIT,
    KEY_PRD,
    KEY_POSTPROCESS_CONFLICT,
    KEY_REPAIR_COMMAND_FILL,
    KEY_TASKS,
    KEY_TEST_DESIGN,
    KEY_VERIFICATION_PLANNING,
    load_inflight,
    load_inflight_record,
)


# ---------------------------------------------------------------------------
# The tool double
# ---------------------------------------------------------------------------


class _FakeTool:
    """A coding-tool double that records what the sidecar looked like
    **at dispatch time**.

    ``error`` makes the dispatch raise — that is how a cut-off dispatch
    is simulated: the code after it never runs, which is exactly what a
    kill does.

    ``fail_from`` is the 1-based index of the dispatch that starts
    failing, so a case can let the first dispatch answer and have the
    **second** one cut off — which is what the repair step's two calls
    (the content call, then the acceptance-command fill) need.
    """

    def __init__(
        self,
        plan_dir: Path,
        *,
        replies: Optional[List[Any]] = None,
        error: Optional[BaseException] = None,
        fail_from: int = 1,
    ) -> None:
        self.plan_dir = Path(plan_dir)
        self.replies = list(replies or [])
        self.error = error
        self.fail_from = int(fail_from)
        self.dispatches: List[Dict[str, Any]] = []

    def _record(self, kind: str, prompt: Any) -> Dict[str, Any]:
        handle = current_json_session()
        row = {
            "kind": kind,
            "session_id": getattr(handle, "session_id", None),
            "pinned_session_id": getattr(handle, "pinned_session_id", None),
            "stage": getattr(handle, "stage", None),
            # The sidecar as the dispatch saw it.  This is what makes
            # "recorded before the dispatch" a fact rather than a hope.
            "inflight": load_inflight(self.plan_dir),
        }
        self.dispatches.append(row)
        if self.error is not None and len(self.dispatches) >= self.fail_from:
            raise self.error
        if handle is not None and not handle.session_id:
            # What the real tool does at every dispatch.
            handle.session_id = (
                handle.pinned_session_id or f"fake-session-{len(self.dispatches)}"
            )
        return row

    def _reply(self, kind: str) -> Any:
        if self.replies:
            return self.replies.pop(0)
        return {} if kind == "json" else ""

    def query_json(self, prompt: Any = None, **kwargs: Any) -> Any:
        self._record("json", prompt)
        return self._reply("json")

    def query(self, prompt: Any = None, **kwargs: Any) -> Any:
        self._record("text", prompt)
        return self._reply("text")


def _interview(plan_dir: Path) -> None:
    """A complete enough interview for the generators to ask the model."""
    (plan_dir / "interview.json").write_text(
        json.dumps({
            "plan_id": "plan-a",
            "product_form": "software",
            "dimensions": {
                "background": "背景",
                "goals": "目标",
                "scope": {"in": ["backend/"], "out": []},
                "constraints": "约束",
                "acceptance": "验收",
            },
            "chat_history": [{"role": "user", "content": "做一个东西"}],
        }, ensure_ascii=False),
        encoding="utf-8",
    )


def _prd(plan_dir: Path) -> None:
    """The upstream document the arch generator reads."""
    (plan_dir / "prd.md").write_text("# PRD\n\n做一件事。", encoding="utf-8")


def _assert_recorded_before_dispatch(
    plan_dir: Path, tool: _FakeTool, key: str,
) -> str:
    """The dispatch saw its own session id on disk, and it is named."""
    assert tool.dispatches, "the site never dispatched"
    seen = tool.dispatches[0]["inflight"]
    assert key in seen, (
        f"the {key!r} session id must be on disk BEFORE the dispatch "
        f"goes out; the dispatch saw {sorted(seen)!r}"
    )
    record = load_inflight_record(plan_dir, key)
    assert record is not None and record["session_id"], (
        "the in-flight record must name the session"
    )
    return record["session_id"]


# ---------------------------------------------------------------------------
# 1. PRD generation
# ---------------------------------------------------------------------------


def test_the_prd_generation_records_its_session_before_the_dispatch(tmp_path):
    from prd_generator import PRDGenerator

    plan_dir = tmp_path / "plan"
    plan_dir.mkdir()
    _interview(plan_dir)
    tool = _FakeTool(plan_dir, error=RuntimeError("the dispatch was killed"))

    with pytest.raises(RuntimeError):
        PRDGenerator(tool, plan_dir, self_review_enabled=False).generate()

    pinned = _assert_recorded_before_dispatch(plan_dir, tool, KEY_PRD)

    # The next entry into the phase resumes the same conversation.
    second = _FakeTool(plan_dir, replies=[{"title": "T", "decision_points": []}])
    PRDGenerator(second, plan_dir, self_review_enabled=False).generate()

    assert second.dispatches[0]["stage"] == "resumed"
    assert second.dispatches[0]["session_id"] == pinned
    assert second.dispatches[0]["pinned_session_id"] is None


def test_a_finished_prd_generation_leaves_no_record(tmp_path):
    from prd_generator import PRDGenerator

    plan_dir = tmp_path / "plan"
    plan_dir.mkdir()
    _interview(plan_dir)
    tool = _FakeTool(plan_dir, replies=[{"title": "T", "decision_points": []}])

    PRDGenerator(tool, plan_dir, self_review_enabled=False).generate()

    assert load_inflight_record(plan_dir, KEY_PRD) is None, (
        "a finished generation must not look interrupted"
    )


def test_a_second_prd_generation_is_a_new_conversation(tmp_path):
    """The refine's contract and the regeneration's right to start fresh
    are two different records; the second one is this."""
    from prd_generator import PRDGenerator

    plan_dir = tmp_path / "plan"
    plan_dir.mkdir()
    _interview(plan_dir)
    first = _FakeTool(plan_dir, replies=[{"title": "T", "decision_points": []}])
    PRDGenerator(first, plan_dir, self_review_enabled=False).generate()

    second = _FakeTool(plan_dir, replies=[{"title": "T2", "decision_points": []}])
    PRDGenerator(second, plan_dir, self_review_enabled=False).generate()

    assert second.dispatches[0]["stage"] == "pinned", (
        "a regeneration is a new conversation, not a continuation"
    )
    assert second.dispatches[0]["pinned_session_id"] != (
        first.dispatches[0]["pinned_session_id"]
    )


# ---------------------------------------------------------------------------
# 2. Architecture generation
# ---------------------------------------------------------------------------


def test_the_arch_generation_records_its_session_before_the_dispatch(tmp_path):
    from arch_generator import ArchGenerator

    plan_dir = tmp_path / "plan"
    plan_dir.mkdir()
    _interview(plan_dir)
    _prd(plan_dir)
    # A design on disk without the principles heading is the "legacy"
    # shape, which skips the hard gate — the gate is not what this case
    # is about.
    (plan_dir / "arch-design.md").write_text("# old", encoding="utf-8")
    tool = _FakeTool(plan_dir, error=RuntimeError("the dispatch was killed"))

    with pytest.raises(RuntimeError):
        ArchGenerator(tool, plan_dir, self_review_enabled=False).generate()

    pinned = _assert_recorded_before_dispatch(plan_dir, tool, KEY_ARCH)

    second = _FakeTool(plan_dir, replies=["# new arch"])
    ArchGenerator(second, plan_dir, self_review_enabled=False).generate()

    assert second.dispatches[0]["stage"] == "resumed"
    assert second.dispatches[0]["session_id"] == pinned


def test_a_finished_arch_generation_leaves_no_record(tmp_path):
    from arch_generator import ArchGenerator

    plan_dir = tmp_path / "plan"
    plan_dir.mkdir()
    _prd(plan_dir)
    (plan_dir / "arch-design.md").write_text("# old", encoding="utf-8")
    tool = _FakeTool(plan_dir, replies=["# new arch"])

    ArchGenerator(tool, plan_dir, self_review_enabled=False).generate()

    assert load_inflight_record(plan_dir, KEY_ARCH) is None


# ---------------------------------------------------------------------------
# 3. Test-design generation
# ---------------------------------------------------------------------------


def test_the_test_design_generation_records_its_session_before_the_dispatch(
    tmp_path,
):
    from test_design_generator import TestDesignGenerator

    plan_dir = tmp_path / "plan"
    plan_dir.mkdir()
    _interview(plan_dir)
    tool = _FakeTool(plan_dir, error=RuntimeError("the dispatch was killed"))

    with pytest.raises(RuntimeError):
        TestDesignGenerator(tool, plan_dir, self_review_enabled=False).generate()

    pinned = _assert_recorded_before_dispatch(plan_dir, tool, KEY_TEST_DESIGN)

    second = _FakeTool(plan_dir, replies=["# new test design"])
    TestDesignGenerator(second, plan_dir, self_review_enabled=False).generate()

    assert second.dispatches[0]["stage"] == "resumed"
    assert second.dispatches[0]["session_id"] == pinned


def test_a_finished_test_design_generation_leaves_no_record(tmp_path):
    from test_design_generator import TestDesignGenerator

    plan_dir = tmp_path / "plan"
    plan_dir.mkdir()
    _interview(plan_dir)
    tool = _FakeTool(plan_dir, replies=["# new test design"])

    TestDesignGenerator(tool, plan_dir, self_review_enabled=False).generate()

    assert load_inflight_record(plan_dir, KEY_TEST_DESIGN) is None


# ---------------------------------------------------------------------------
# 4. Task-list generation
# ---------------------------------------------------------------------------


def test_the_tasks_generation_records_its_session_before_the_dispatch(
    tmp_path,
):
    """The task generation persisted **nothing** before this change."""
    from tasks_generator import TasksGenerator

    plan_dir = tmp_path / "plan"
    plan_dir.mkdir()
    _interview(plan_dir)
    tool = _FakeTool(plan_dir, error=RuntimeError("the dispatch was killed"))

    with pytest.raises(RuntimeError):
        TasksGenerator(tool, plan_dir, self_review_enabled=False).generate()

    pinned = _assert_recorded_before_dispatch(plan_dir, tool, KEY_TASKS)


def test_the_tasks_generation_resumes_after_an_interruption(tmp_path):
    from tasks_generator import TasksGenerator

    plan_dir = tmp_path / "plan"
    plan_dir.mkdir()
    _interview(plan_dir)
    killed = _FakeTool(plan_dir, error=RuntimeError("the dispatch was killed"))
    with pytest.raises(RuntimeError):
        TasksGenerator(killed, plan_dir, self_review_enabled=False).generate()

    pinned = load_inflight_record(plan_dir, KEY_TASKS)["session_id"]
    second = _FakeTool(plan_dir, replies=[
        {},  # the scope estimate is best-effort
        {"tasks": [{
            "id": "T-1",
            "title": "做一件事",
            "description": "描述",
            "files_to_modify": ["backend/x.py"],
        }]},
    ])
    TasksGenerator(second, plan_dir, self_review_enabled=False).generate()

    assert second.dispatches[0]["stage"] == "resumed"
    assert second.dispatches[0]["session_id"] == pinned


# ---------------------------------------------------------------------------
# 5. Repair content
# ---------------------------------------------------------------------------


def test_the_repair_content_call_records_its_session_before_the_dispatch(
    tmp_path,
):
    """The repair-content conversation is meant to span rounds, so its id
    is derived from the plan — and it was recorded only *after* the
    answer came back."""
    from repair_generator import repair_content_session

    plan_dir = tmp_path / "plan"
    plan_dir.mkdir()
    session = repair_content_session(plan_dir)

    record = load_inflight_record(plan_dir, "repair_content")
    assert record is not None, (
        "the repair-content session id must be recorded before the "
        "dispatch goes out"
    )
    assert record["session_id"] == session.pinned_session_id


def test_an_interrupted_repair_content_call_is_resumed(tmp_path):
    from repair_generator import (
        _REPAIR_CONTENT_SESSIONS,
        repair_content_session,
    )

    plan_dir = tmp_path / "plan"
    plan_dir.mkdir()
    first = repair_content_session(plan_dir)
    pinned = first.pinned_session_id
    # A new process: the in-process cache is gone, and only the sidecar
    # is left.
    _REPAIR_CONTENT_SESSIONS.clear()
    second = repair_content_session(plan_dir)

    assert second.session_id == pinned, (
        "an interrupted repair-content call must be re-opened, not "
        "restarted"
    )
    assert second.stage == "resumed"


# ---------------------------------------------------------------------------
# 5b. The repair step's "fill in the acceptance command" sub-dispatch
# ---------------------------------------------------------------------------


def _repair_generator(plan_dir: Path, tool: Any) -> Any:
    from repair_generator import RepairTaskGenerator

    project_dir = plan_dir / "project"
    project_dir.mkdir(parents=True, exist_ok=True)
    return RepairTaskGenerator(tool, plan_dir, project_dir)


def _fill_arguments() -> tuple:
    """One content row with no acceptance command, and its VP."""
    contents = [{
        "failed_vp_id": "VP-001",
        "test_command": "",
        "test_command_source": "",
    }]
    failed_vps = [{"id": "VP-001"}]
    return contents, failed_vps


def test_the_command_fill_records_its_session_before_the_dispatch(tmp_path):
    """The fill is a separate operation from the repair-content call.

    It runs after that call's answer has landed and that call's
    in-flight record has been cleared, so without a record of its own
    a process killed during it leaves nothing on disk at all.
    """
    plan_dir = tmp_path / "plan"
    plan_dir.mkdir()
    tool = _FakeTool(plan_dir, error=RuntimeError("the dispatch was killed"))
    generator = _repair_generator(plan_dir, tool)
    contents, failed_vps = _fill_arguments()

    generator._fill_missing_test_commands(contents, failed_vps, 1)

    assert tool.dispatches, "the fill never dispatched"
    seen = tool.dispatches[0]["inflight"]
    assert KEY_REPAIR_COMMAND_FILL in seen, (
        "the fill's session id must be on disk BEFORE its dispatch goes "
        f"out; the dispatch saw {sorted(seen)!r}"
    )
    record = load_inflight_record(plan_dir, KEY_REPAIR_COMMAND_FILL)
    assert record is not None and record["session_id"]
    # The failed dispatch keeps its record, so the next round continues
    # the same conversation.
    assert record is not None


def test_the_command_fill_resumes_after_an_interruption(tmp_path):
    plan_dir = tmp_path / "plan"
    plan_dir.mkdir()
    killed = _FakeTool(plan_dir, error=RuntimeError("the dispatch was killed"))
    generator = _repair_generator(plan_dir, killed)
    contents, failed_vps = _fill_arguments()
    generator._fill_missing_test_commands(contents, failed_vps, 1)

    pinned = load_inflight_record(plan_dir, KEY_REPAIR_COMMAND_FILL)[
        "session_id"
    ]

    second = _FakeTool(plan_dir, replies=[{}])
    generator = _repair_generator(plan_dir, second)
    contents, failed_vps = _fill_arguments()
    generator._fill_missing_test_commands(contents, failed_vps, 1)

    assert second.dispatches[0]["stage"] == "resumed"
    assert second.dispatches[0]["session_id"] == pinned


def test_a_finished_command_fill_leaves_no_record(tmp_path):
    plan_dir = tmp_path / "plan"
    plan_dir.mkdir()
    tool = _FakeTool(plan_dir, replies=[{}])
    generator = _repair_generator(plan_dir, tool)
    contents, failed_vps = _fill_arguments()

    generator._fill_missing_test_commands(contents, failed_vps, 1)

    assert load_inflight_record(plan_dir, KEY_REPAIR_COMMAND_FILL) is None, (
        "a fill that reached its end must not look interrupted"
    )


def test_the_command_fill_is_reached_from_the_repair_content_entry(tmp_path):
    """The fill is a step **inside** the repair-content operation.

    The three cases above drive the fill directly: they say what the
    record means, not that the path the product runs reaches it.  This
    one enters through the public ``generate_repair_contents`` — the
    content call answers, the fill is cut off — so the record is proved
    on the live path.
    """
    plan_dir = tmp_path / "plan"
    plan_dir.mkdir()
    tool = _FakeTool(
        plan_dir,
        replies=[{
            "tasks": [{
                "failed_vp_id": "VP-001",
                "title": "修好这个点",
                "description": "描述",
                "acceptance_criteria": "验收",
            }],
        }],
        error=RuntimeError("the dispatch was killed"),
        # The content call (dispatch 1) answers; the fill (dispatch 2)
        # is the one that gets cut off.
        fail_from=2,
    )
    generator = _repair_generator(plan_dir, tool)
    failed_vps = [{
        "id": "VP-001",
        "title": "某个验证点",
        "actual_result": "failed",
        "evidence": "backend/x.py::test_y failed",
    }]

    generator.generate_repair_contents(failed_vps, 1)

    assert len(tool.dispatches) == 2, (
        f"the fill never dispatched; the dispatches were "
        f"{[d['kind'] for d in tool.dispatches]!r}"
    )
    fill_dispatch = tool.dispatches[1]
    assert KEY_REPAIR_COMMAND_FILL in fill_dispatch["inflight"], (
        "the fill's session id must be on disk BEFORE its dispatch goes "
        f"out; the dispatch saw {sorted(fill_dispatch['inflight'])!r}"
    )
    # The content call finished, so its own record is gone: the fill is
    # a separate operation, not a continuation of the content call's.
    assert load_inflight_record(plan_dir, "repair_content") is None
    record = load_inflight_record(plan_dir, KEY_REPAIR_COMMAND_FILL)
    assert record is not None and record["session_id"]


# ---------------------------------------------------------------------------
# 6. Verification-round planning
# ---------------------------------------------------------------------------


def _orchestrator(plan_dir: Path, tool: Any) -> Any:
    """A real verification orchestrator over a plan directory.

    Constructed through the production constructor rather than by
    hand-setting attributes: the attributes this case needs
    (``plan_dir``, ``verification_plan_file``, ``coding_tool``) are the
    constructor's, and a hand-built object could miss one of them and
    make the case pass for the wrong reason.
    """
    from verification_agent import Orchestrator

    project_dir = plan_dir / "project"
    project_dir.mkdir(parents=True, exist_ok=True)
    return Orchestrator(
        plan_dir, project_dir, coding_tool=tool,
    )


def test_the_verification_planning_records_its_session_before_the_dispatch(
    tmp_path,
):
    """The planning call passed **no** session before this change."""
    plan_dir = tmp_path / "plan"
    plan_dir.mkdir()
    tool = _FakeTool(plan_dir, error=RuntimeError("the dispatch was killed"))
    agent = _orchestrator(plan_dir, tool)

    # The planning catches its own failures and falls back to a minimal
    # plan, so the dispatch does not raise out of the phase.  What
    # matters is that the record survives the failure: the phase never
    # reached its terminal state, so the next entry has to resume it.
    agent.generate_verification_plan(retry_llm=1)

    _assert_recorded_before_dispatch(
        plan_dir, tool, KEY_VERIFICATION_PLANNING,
    )


def test_the_verification_planning_resumes_after_an_interruption(tmp_path):
    plan_dir = tmp_path / "plan"
    plan_dir.mkdir()
    killed = _FakeTool(plan_dir, error=RuntimeError("the dispatch was killed"))
    agent = _orchestrator(plan_dir, killed)

    agent.generate_verification_plan(retry_llm=1)

    pinned = load_inflight_record(plan_dir, KEY_VERIFICATION_PLANNING)[
        "session_id"
    ]

    second = _FakeTool(plan_dir, replies=[{"verification_points": []}])
    second_agent = _orchestrator(plan_dir, second)

    try:
        second_agent.generate_verification_plan(retry_llm=1)
    except Exception:
        # The plan itself may fail its own gates; what matters is the
        # session the dispatch ran under.
        pass

    assert second.dispatches, "the planning never dispatched"
    assert second.dispatches[0]["stage"] == "resumed"
    assert second.dispatches[0]["session_id"] == pinned


# ---------------------------------------------------------------------------
# 7. Merge audit
# ---------------------------------------------------------------------------


def test_the_merge_audit_records_its_session_before_the_dispatch(tmp_path):
    plan_dir = tmp_path / "plan"
    plan_dir.mkdir()
    tool = _FakeTool(plan_dir, error=RuntimeError("the dispatch was killed"))
    agent = _orchestrator(plan_dir, tool)

    audit = MergeAudit(
        merge_sha="abc123",
        paths=[PathAudit(path="a.py", category="both_modified")],
    )

    verdict, error = agent._merge_audit_ask(audit, tmp_path)

    assert verdict is None, "a killed dispatch produces no verdict"
    assert "the dispatch was killed" in error
    key = "{}:abc123".format(KEY_MERGE_AUDIT)
    _assert_recorded_before_dispatch(plan_dir, tool, key)


def test_the_merge_audit_resumes_after_an_interruption(tmp_path):
    plan_dir = tmp_path / "plan"
    plan_dir.mkdir()
    killed = _FakeTool(plan_dir, error=RuntimeError("the dispatch was killed"))
    agent = _orchestrator(plan_dir, killed)

    audit = MergeAudit(
        merge_sha="abc123",
        paths=[PathAudit(path="a.py", category="both_modified")],
    )
    agent._merge_audit_ask(audit, tmp_path)

    key = "{}:abc123".format(KEY_MERGE_AUDIT)
    pinned = load_inflight_record(plan_dir, key)["session_id"]

    second = _FakeTool(plan_dir, replies=[{}])
    second_agent = _orchestrator(plan_dir, second)

    second_agent._merge_audit_ask(audit, tmp_path)

    assert second.dispatches[0]["stage"] == "resumed"
    assert second.dispatches[0]["session_id"] == pinned


# ---------------------------------------------------------------------------
# 8. Postprocess conflict resolution
# ---------------------------------------------------------------------------


def _conflicted_repo(root: Path, marker: str = "base") -> Path:
    """A repository with a real merge conflict in progress.

    The resolver's own gates are git's: it collects the unmerged paths
    and verifies the merge afterwards, so a case that wants to reach
    the agent call has to hand it a real conflict.

    ``marker`` makes the repository's content (and therefore its merge
    head) different from another one's — two conflicts that share a
    merge head would share a session key, which is the thing the
    per-conflict key exists to prevent.
    """
    import subprocess

    repo = root / "repo"
    repo.mkdir(parents=True)

    def git(*args: str) -> None:
        subprocess.run(
            ["git", *args], cwd=repo, check=True,
            capture_output=True, text=True,
        )

    git("init", "-b", "main")
    git("config", "user.email", "test@example.invalid")
    git("config", "user.name", "PDT Test")
    (repo / "module.py").write_text(f"{marker}\n", encoding="utf-8")
    git("add", ".")
    git("commit", "-m", "base")
    git("checkout", "-b", "feature")
    (repo / "module.py").write_text(f"{marker}-feature\n", encoding="utf-8")
    git("commit", "-am", "feature")
    git("checkout", "main")
    (repo / "module.py").write_text(f"{marker}-main\n", encoding="utf-8")
    git("commit", "-am", "main")
    # This one conflicts, and leaves the merge in progress.
    subprocess.run(
        ["git", "merge", "feature"], cwd=repo,
        capture_output=True, text=True,
    )
    return repo


def _merge_head(repo: Path) -> str:
    """The sha the conflicted merge is bringing in.

    It has to be read while the merge is still in progress: the
    resolver aborts the merge it could not finish, and ``git merge
    --abort`` takes ``MERGE_HEAD`` with it.
    """
    import subprocess

    out = subprocess.run(
        ["git", "rev-parse", "--verify", "MERGE_HEAD"],
        cwd=repo, capture_output=True, text=True,
    )
    return out.stdout.strip()


def _conflict_key(repo: Path) -> str:
    """The sidecar key one conflict's session is recorded under."""
    return "{}:{}".format(KEY_POSTPROCESS_CONFLICT, _merge_head(repo))


def _restart_conflict(repo: Path) -> None:
    """Put the conflicted merge back in progress.

    The resolver aborts the merge it could not finish, and the abort
    clears ``MERGE_HEAD``.  A retry runs the same merge again: the same
    commit comes in, so the conflict keeps its identity — and the
    session it was running under is still the one to resume.
    """
    import subprocess

    subprocess.run(
        ["git", "merge", "feature"], cwd=repo,
        capture_output=True, text=True,
    )


def test_the_conflict_resolver_records_its_session_before_the_dispatch(
    tmp_path,
):
    """The conflict resolver passed no session before this change."""
    import subprocess

    from postprocess.conflict_resolve import MergeConflictResolver

    plan_dir = tmp_path / "plan"
    plan_dir.mkdir()
    repo = _conflicted_repo(tmp_path)
    # Read the conflict's identity while the merge is still in progress:
    # the resolver aborts it, and the abort clears MERGE_HEAD.
    key = _conflict_key(repo)
    tool = _FakeTool(plan_dir, error=RuntimeError("the dispatch was killed"))
    resolver = MergeConflictResolver(
        plan_id="plan-a",
        plan_dir=plan_dir,
        agent_factory=lambda root: tool,
    )

    result = resolver.resolve(
        item={"id": "merge-1", "command": ["git", "merge", "feature"]},
        workspace=repo,
        run=subprocess.run,
    )

    assert result.errors, "the failed attempt must be reported"
    _assert_recorded_before_dispatch(
        plan_dir, tool, key,
    )


def test_the_conflict_resolver_resumes_after_an_interruption(tmp_path):
    import subprocess

    from postprocess.conflict_resolve import MergeConflictResolver

    plan_dir = tmp_path / "plan"
    plan_dir.mkdir()
    repo = _conflicted_repo(tmp_path / "first")
    key = _conflict_key(repo)
    killed = _FakeTool(plan_dir, error=RuntimeError("the dispatch was killed"))
    resolver = MergeConflictResolver(
        plan_id="plan-a",
        plan_dir=plan_dir,
        agent_factory=lambda root: killed,
    )
    item = {"id": "merge-1", "command": ["git", "merge", "feature"]}
    resolver.resolve(item=item, workspace=repo, run=subprocess.run)

    pinned = load_inflight_record(plan_dir, key)["session_id"]

    # The retry runs the same merge again: the same commit comes in, so
    # the conflict keeps its identity and the session continues.
    _restart_conflict(repo)
    second = _FakeTool(plan_dir, replies=["resolved"])
    second_resolver = MergeConflictResolver(
        plan_id="plan-a",
        plan_dir=plan_dir,
        agent_factory=lambda root: second,
    )
    second_resolver.resolve(
        item=item, workspace=repo, run=subprocess.run,
    )

    assert second.dispatches[0]["stage"] == "resumed"
    assert second.dispatches[0]["session_id"] == pinned


def test_two_conflicts_do_not_share_one_session(tmp_path):
    """A plan can have several conflicts; one conflict's context must
    not become another's.

    The key names the conflict, so the second conflict opens its own
    conversation instead of continuing the first one's.
    """
    import subprocess

    from postprocess.conflict_resolve import MergeConflictResolver

    plan_dir = tmp_path / "plan"
    plan_dir.mkdir()
    item = {"id": "merge-1", "command": ["git", "merge", "feature"]}

    # The first conflict exhausts its attempts: the agent fails every
    # time, so its in-flight record stays behind.
    first_repo = _conflicted_repo(tmp_path / "one", "one")
    first_key = _conflict_key(first_repo)
    killed = _FakeTool(plan_dir, error=RuntimeError("the dispatch was killed"))
    MergeConflictResolver(
        plan_id="plan-a", plan_dir=plan_dir,
        agent_factory=lambda root: killed,
    ).resolve(
        item=item, workspace=first_repo, run=subprocess.run,
    )
    assert load_inflight_record(plan_dir, first_key)

    # A different conflict (a different merge head) must not inherit it.
    second_repo = _conflicted_repo(tmp_path / "two", "two")
    other = _FakeTool(plan_dir, replies=["resolved"])
    MergeConflictResolver(
        plan_id="plan-a", plan_dir=plan_dir,
        agent_factory=lambda root: other,
    ).resolve(
        item=item, workspace=second_repo, run=subprocess.run,
    )

    assert other.dispatches[0]["stage"] == "pinned", (
        "a different conflict must open its own conversation, not "
        "continue the previous conflict's"
    )
    assert other.dispatches[0]["session_id"] is None
    # The first conflict's record is still there, under its own key.
    assert load_inflight_record(plan_dir, first_key)
