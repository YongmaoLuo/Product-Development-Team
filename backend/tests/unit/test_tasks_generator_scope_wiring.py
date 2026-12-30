"""TDD tests for the scope estimate inside the task generation (R2.1/R2.4).

Background
----------
R2.1 asked *which files* a piece of work touches before the tasks that
touch them were written, and R2.2 put that estimate into the prompt
that produces the task list.  Both are halves of a stage: until the
generator actually *asks* for the estimate and hands the answer to the
prompt builder, the scope map is a function nobody calls.

This module covers the wiring:

* the estimate is asked **before** the synthesis, and both run in the
  **same** conversation — the model has already read the upstream
  material when it answers the second question, and an estimate that
  arrived after the task list would bound nothing;
* the estimate's verdict is recorded on the list itself
  (``tasks.json``'s top-level ``scope_estimate``) — ``"ok"`` when the
  list was written under a scope map, ``"skipped"`` when the estimate
  failed and the generation fell back to a single stage (R2.4).  A
  silent fallback would be a silent pretend that the check happened;
* the fast lane (import mode) asks too.  It brings its own material
  and its own checkout, but the executor holds its task list to the
  same ``files_to_modify`` promise — so a fast-lane plan that never
  estimated was a plan whose declaration nobody could check, and whose
  out-of-scope writes reached the undeclared-write gate as failures
  that no task could have prevented.

TDD spec
--------
1. ``test_scope_estimate_runs_before_synthesis_in_the_same_session``
2. ``test_tasks_json_records_scope_estimate_ok``
3. ``test_tasks_json_records_scope_estimate_skipped_on_bad_json``
4. ``test_import_mode_estimates_before_the_synthesis``
5. ``test_import_mode_carries_the_scope_map_into_the_task_list``
6. ``test_import_mode_records_the_estimate_verdict``
7. ``test_import_mode_falls_back_when_the_estimate_fails``
8. ``test_import_mode_rewrites_a_task_that_reaches_outside_the_scope``
"""

import copy
import json
import os
import shutil
import sys
import tempfile
from pathlib import Path
from typing import Any, Dict, List

import pytest

BACKEND_DIR = Path(__file__).resolve().parents[2] \
    if not os.environ.get("PDT_DEV_REPO") \
    else Path(os.environ["PDT_DEV_REPO"]) / "backend"
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))


import tasks_generator as _tg  # noqa: E402
from coding_tool import current_json_session  # noqa: E402


#: The estimate's answer: a scope map the task list can be written
#: under.
SCOPES_REPLY: Dict[str, Any] = {
    "scopes": [
        {"scope_key": "T1", "files": ["backend/tests/integration/"]},
        {"scope_key": "T2", "files": ["backend/routes/"]},
    ],
}

#: The same question, answered with a reply that is not JSON — the
#: model cut off mid-object.
INVALID_SCOPES_REPLY = (
    '{"scopes": [{"scope_key": "T1", "files": ["backend/routes/"]]'
)

#: The synthesis's answer: a two-task plan that touches no
#: user-facing surface, so the E2E gate does not apply to it.
#:
#: Every task names the scope it belongs to (R2.2), and every file it
#: declares is covered by that scope — R2.3 checks both, so a list
#: that left the scope out would be rewritten rather than written.
TASKS_REPLY: Dict[str, Any] = {
    "requirement": "adjust the pause semantics inside the stop flow",
    "tasks": [
        {
            "id": "T-1",
            "scope_key": "T1",
            "title": "update the test",
            "description": "update the integration test expectations",
            "files_to_modify": ["backend/tests/integration/api/test_x.py"],
            "depends_on": [],
            "test_command": "pytest backend/tests/integration/api/test_x.py",
        },
        {
            "id": "T-2",
            "scope_key": "T2",
            "title": "wire the route module",
            "description": "adjust the stop flow implementation",
            "files_to_modify": ["backend/routes/verification.py"],
            "depends_on": [],
            "test_command": "pytest backend/tests/unit",
        },
    ],
}


class RecordingCodingTool:
    """A coding tool that answers the estimate, the synthesis, the rewrite.

    Every call is recorded together with the session that was bound to
    it, so a test can see *which* call opened the conversation and
    which ones ran inside it.  The replies are told apart by the system
    instruction the stage goes out with — the same constants the
    production code passes, so a stage that asked with the wrong
    instruction gets the wrong answer and fails the test rather than
    quietly passing.
    """

    def __init__(
        self,
        events: List[str],
        estimate_reply: Any,
        tasks_reply: Any,
        rewrite_reply: Any = None,
    ):
        self.events = events
        self.estimate_reply = estimate_reply
        self.tasks_reply = tasks_reply
        self.rewrite_reply = rewrite_reply
        self.calls: List[Dict[str, Any]] = []

    def query(self, *args, **kwargs):  # pragma: no cover — unused
        return ""

    def query_json(self, *args, **kwargs) -> Any:
        prompt = kwargs.get("prompt") or (args[0] if args else "")
        system_instruction = kwargs.get("system_instruction") or (
            args[1] if len(args) > 1 else ""
        )
        if system_instruction == _tg.SCOPE_ESTIMATE_SYSTEM_INSTRUCTION:
            stage, reply = "estimate", self.estimate_reply
        elif system_instruction == _tg.SCOPE_REWRITE_SYSTEM_INSTRUCTION:
            stage, reply = "rewrite", self.rewrite_reply
        else:
            stage, reply = "synthesis", self.tasks_reply
        self.events.append(stage)
        self.calls.append({
            "stage": stage,
            "prompt": prompt,
            "system_instruction": system_instruction,
            "session": current_json_session(),
        })
        # A *copy* every time: the pipeline edits the reply in place (it
        # fills in ``status``, rewrites ``tasks``, and records the
        # estimate's verdict on the list), so handing back the same
        # object twice would let one test's edits land in the next
        # test's answer.
        return copy.deepcopy(reply)


@pytest.fixture
def events(monkeypatch):
    """The ordered list of stages that ran, and the preflight stub.

    The preflight reviewer is a second conversation of its own; what
    this wiring has to show is where it sits relative to the estimate,
    so the gate is replaced by a recorder instead of an LLM call.
    """
    recorded: List[str] = []

    def _record_preflight(self):
        recorded.append("preflight")

    monkeypatch.setattr(
        _tg.TasksGenerator, "_run_preflight_gate", _record_preflight,
    )
    return recorded


@pytest.fixture
def plan_dir():
    """A fresh plan directory."""
    d = Path(tempfile.mkdtemp(prefix="ac-tasks-scope-wiring-"))
    try:
        yield d
    finally:
        shutil.rmtree(d, ignore_errors=True)


def _generator(
    tool: RecordingCodingTool,
    plan_dir: Path,
    import_mode: bool = False,
) -> "_tg.TasksGenerator":
    return _tg.TasksGenerator(
        coding_tool=tool,
        plan_dir=plan_dir,
        self_review_enabled=False,
        import_mode=import_mode,
    )


def _read_tasks(plan_dir: Path) -> Dict[str, Any]:
    return json.loads((plan_dir / "tasks.json").read_text(encoding="utf-8"))


# ---------------------------------------------------------------------------
# 1. The estimate comes first, and both stages share one conversation.
# ---------------------------------------------------------------------------

def test_scope_estimate_runs_before_synthesis_in_the_same_session(plan_dir, events):
    """The estimate is asked first, and the synthesis answers in the
    same conversation.

    Two questions about the same requirement, one conversation: the
    model has already read the upstream material when it answers the
    second question, so it does not read it twice.  The *order* matters
    as much as the sharing — the task list is written **under** the
    estimate, so an estimate that arrived after the list would bound
    nothing.

    The preflight sits before both: it is its own conversation, and
    the generation's conversation opens with the estimate.
    """
    tool = RecordingCodingTool(events, SCOPES_REPLY, TASKS_REPLY)
    gen = _generator(tool, plan_dir)

    gen.generate()

    assert events[:3] == ["preflight", "estimate", "synthesis"], (
        "the estimate must be asked before the synthesis, and after the "
        f"preflight; got: {events}"
    )

    estimate_call, synthesis_call = tool.calls[0], tool.calls[1]
    assert estimate_call["system_instruction"] == (
        _tg.SCOPE_ESTIMATE_SYSTEM_INSTRUCTION
    ), "the first model call must be the estimate"
    assert synthesis_call["system_instruction"] != (
        _tg.SCOPE_ESTIMATE_SYSTEM_INSTRUCTION
    ), "the second model call must be the synthesis"
    assert estimate_call["session"] is not None, (
        "the estimate must run in a conversation — a bare call would "
        "make the model read the upstream material a second time"
    )
    assert estimate_call["session"] is synthesis_call["session"], (
        "the estimate and the synthesis must share ONE conversation; "
        "the second question is a follow-up, not a fresh interview"
    )
    assert "文件范围（CRITICAL）" in synthesis_call["prompt"], (
        "the estimate must reach the synthesis prompt — an estimate the "
        "task list is never shown bounds nothing"
    )


# ---------------------------------------------------------------------------
# 2. A list written under a scope map says so.
# ---------------------------------------------------------------------------

def test_tasks_json_records_scope_estimate_ok(plan_dir, events):
    """``scope_estimate`` is ``"ok"`` when the estimate was usable.

    The field is the plan's record of whether the list was written
    under a scope constraint.  Whoever reads the list later — the
    executor, the operator, the next round — has to be able to tell
    that apart from a list that was written without one.
    """
    tool = RecordingCodingTool(events, SCOPES_REPLY, TASKS_REPLY)
    gen = _generator(tool, plan_dir)

    gen.generate()

    written = _read_tasks(plan_dir)
    assert written.get("scope_estimate") == "ok", (
        "a generation that ran under a scope map must record that; "
        f"got: {written.get('scope_estimate')!r}"
    )
    assert written.get("tasks"), "the generation must still produce a list"


# ---------------------------------------------------------------------------
# 3. A failed estimate falls back — and says so.
# ---------------------------------------------------------------------------

def test_tasks_json_records_scope_estimate_skipped_on_bad_json(plan_dir, events):
    """A reply that is not JSON ⇒ ``"skipped"``, and the list is still
    written.

    R2.4: the estimate is a question, not a gate.  When the answer
    cannot be used, the generation falls back to a single stage — but
    it must *say* so.  A silent fallback would leave the plan looking
    as if its file scope had been checked, which is exactly the
    pretend this field exists to prevent.
    """
    tool = RecordingCodingTool(events, INVALID_SCOPES_REPLY, TASKS_REPLY)
    gen = _generator(tool, plan_dir)

    gen.generate()

    written = _read_tasks(plan_dir)
    assert written.get("scope_estimate") == "skipped", (
        "a failed estimate must be recorded as skipped, not as ok and "
        f"not as silence; got: {written.get('scope_estimate')!r}"
    )
    assert written.get("tasks"), (
        "the fallback is a single-stage generation — the list must "
        "still be produced"
    )
    assert "synthesis" in events, (
        "the synthesis must still run after a failed estimate"
    )


# ---------------------------------------------------------------------------
# 4. The fast lane asks too.
# ---------------------------------------------------------------------------

#: The fast lane's estimate: a scope map its task list can be written
#: under.
IMPORT_SCOPES_REPLY: Dict[str, Any] = {
    "scopes": [
        {"scope_key": "T1", "files": ["backend/routes/"]},
    ],
}

#: A fast-lane task list that stays inside that map.
#:
#: The requirement is worded so it touches no user-facing surface: the
#: E2E gate would otherwise want an end-to-end task as the last one,
#: and this module is about the scope contract, not about that gate.
IMPORT_TASKS_REPLY: Dict[str, Any] = {
    "requirement": "adjust the pause semantics inside the stop flow",
    "tasks": [
        {
            "id": "T-1",
            "scope_key": "T1",
            "title": "wire the stop flow",
            "description": "adjust the stop flow implementation",
            "files_to_modify": ["backend/routes/verification.py"],
            "depends_on": [],
            "test_command": "pytest backend/tests/unit",
        },
    ],
}

#: The same list, reaching outside the map — ``backend/agent.py`` is
#: not under ``backend/routes/``.
OUT_OF_SCOPE_IMPORT_TASKS_REPLY: Dict[str, Any] = {
    "requirement": "adjust the pause semantics inside the stop flow",
    "tasks": [
        {
            "id": "T-1",
            "scope_key": "T1",
            "title": "wire the stop flow",
            "description": "adjust the stop flow implementation",
            "files_to_modify": ["backend/agent.py"],
            "depends_on": [],
            "test_command": "pytest backend/tests/unit",
        },
    ],
}


def test_import_mode_estimates_before_the_synthesis(plan_dir, events):
    """The fast lane asks for the estimate first, like the generated one.

    The fast lane brings its own material and its own checkout, but the
    executor holds *its* task list to the same ``files_to_modify``
    promise.  A fast-lane plan that never estimated was a plan whose
    declaration nobody could check — and whose out-of-scope writes
    reached the undeclared-write gate as failures no task could have
    prevented.

    There is no preflight here: import mode has no cross-document set
    to disagree, so the estimate is the first thing that runs.
    """
    tool = RecordingCodingTool(events, IMPORT_SCOPES_REPLY, IMPORT_TASKS_REPLY)
    gen = _generator(tool, plan_dir, import_mode=True)

    gen.generate()

    assert events[:2] == ["estimate", "synthesis"], (
        "the fast lane must estimate before it synthesises, in the same "
        f"conversation; got: {events}"
    )
    estimate_call, synthesis_call = tool.calls[0], tool.calls[1]
    assert estimate_call["system_instruction"] == (
        _tg.SCOPE_ESTIMATE_SYSTEM_INSTRUCTION
    ), "the first model call must be the estimate"
    assert estimate_call["session"] is synthesis_call["session"], (
        "the estimate and the synthesis must share ONE conversation — "
        "the second question is a follow-up, not a fresh interview"
    )


def test_import_mode_carries_the_scope_map_into_the_task_list(plan_dir, events):
    """The estimate reaches the fast lane's synthesis prompt.

    An estimate the task list is never shown bounds nothing — so the
    scope map has to be in the prompt that produces the list, and the
    rules that bind the list to it have to be in the system prompt.
    """
    tool = RecordingCodingTool(events, IMPORT_SCOPES_REPLY, IMPORT_TASKS_REPLY)
    gen = _generator(tool, plan_dir, import_mode=True)

    gen.generate()

    synthesis_call = tool.calls[1]
    assert "文件范围（CRITICAL）" in synthesis_call["prompt"], (
        "the estimate must reach the synthesis prompt — an estimate the "
        "task list is never shown bounds nothing"
    )
    assert "backend/routes/" in synthesis_call["prompt"], (
        "the scope map itself must be in the prompt, not just its heading"
    )
    assert _tg.SCOPE_CONSTRAINT_SYSTEM_PROMPT in (
        synthesis_call["system_instruction"]
    ), (
        "the fast lane's task list is bound by the same scope rules as "
        "the generated lane's"
    )


def test_import_mode_records_the_estimate_verdict(plan_dir, events):
    """The fast lane's list says whether it was written under a scope map.

    The same honesty as the generated lane: a list written under no
    scope constraint and a list written under one have to be tellable
    apart, or the plan looks as if its file scope had been checked when
    it had not.
    """
    tool = RecordingCodingTool(events, IMPORT_SCOPES_REPLY, IMPORT_TASKS_REPLY)
    gen = _generator(tool, plan_dir, import_mode=True)

    gen.generate()

    written = _read_tasks(plan_dir)
    assert written.get("scope_estimate") == "ok", (
        "a fast-lane generation that ran under a scope map must record "
        f"that; got: {written.get('scope_estimate')!r}"
    )
    assert written.get("tasks"), "the generation must still produce a list"


def test_import_mode_falls_back_when_the_estimate_fails(plan_dir, events):
    """A failed estimate ⇒ the list is still written, and says so.

    R2.4: the estimate is a question, not a gate.  A fast-lane import
    whose estimate could not be used falls back to a single stage —
    and it must not be *blocked* by a scope check against a map that
    does not exist.
    """
    tool = RecordingCodingTool(
        events, INVALID_SCOPES_REPLY, IMPORT_TASKS_REPLY,
    )
    gen = _generator(tool, plan_dir, import_mode=True)

    gen.generate()

    written = _read_tasks(plan_dir)
    assert written.get("scope_estimate") == "skipped", (
        "a failed estimate must be recorded as skipped, not as ok and "
        f"not as silence; got: {written.get('scope_estimate')!r}"
    )
    assert written.get("tasks"), (
        "the fallback is a single-stage generation — the list must "
        "still be produced"
    )
    synthesis_call = tool.calls[1]
    assert "文件范围（CRITICAL）" not in synthesis_call["prompt"], (
        "without a scope map there is no scope section to show; got: "
        f"{synthesis_call['prompt']!r}"
    )
    assert _tg.SCOPE_CONSTRAINT_SYSTEM_PROMPT not in (
        synthesis_call["system_instruction"]
    ), (
        "without a scope map there is no scope rule to give; got: "
        f"{synthesis_call['system_instruction']!r}"
    )


def test_import_mode_rewrites_a_task_that_reaches_outside_the_scope(
    plan_dir, events,
):
    """A fast-lane list that leaves the map is rewritten, like any other.

    The deterministic check (R2.3) is what makes the map binding, and
    it has to bind in the fast lane too: a task that declares a file
    no scope covers is repaired once, and the repaired list is the one
    that reaches the executor.
    """
    tool = RecordingCodingTool(
        events,
        IMPORT_SCOPES_REPLY,
        OUT_OF_SCOPE_IMPORT_TASKS_REPLY,
        rewrite_reply={"tasks": IMPORT_TASKS_REPLY["tasks"]},
    )
    gen = _generator(tool, plan_dir, import_mode=True)

    gen.generate()

    assert "rewrite" in events, (
        "a fast-lane task that reached outside the scope map must be "
        f"rewritten; got: {events}"
    )
    written = _read_tasks(plan_dir)
    assert written.get("tasks"), "the repaired list must still be written"
    assert "backend/agent.py" not in json.dumps(written.get("tasks")), (
        "the repaired list must not keep the out-of-scope file; got: "
        f"{written.get('tasks')!r}"
    )
