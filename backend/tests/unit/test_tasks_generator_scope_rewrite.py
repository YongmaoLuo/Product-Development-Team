"""TDD tests for the scope-containment check and its one rewrite (R2.3).

Background
----------
R2.1 estimated the file scope of each piece of work; R2.2 put that map
in the generation prompt so the task list would stay inside it.  A
prompt is a request, not a guarantee: the model can — and does —
declare a ``files_to_modify`` entry that no scope covers.  When it
does, the executor later meets a write it was never told about, and
the round is lost to an ``undeclared_write`` failure.

R2.3 is the deterministic half.  After the task list comes back it is
checked against the scope map *without asking a model anything*, and:

* a compliant list is written as it is — no extra model call at all;
* a violating list is rewritten **once**, with the violation list and
  the complete task list in the rewrite prompt;
* a list that is still violating after that one rewrite fails the
  round with ``TasksGenerationError`` — and nothing is written to
  ``tasks.json``.

The contract
------------
* The scope check decides; the generator obeys.  The decision is seen
  from the outside: the list is written as it is, or one rewrite is
  asked for — and the rewrite prompt names the task and the path that
  went out of bounds.
* Exactly **one** rewrite: a second attempt would be a second chance
  for a model that already had one, and a plan that cannot be brought
  inside its own scope map is not a plan.
* A failed rewrite fails the round loudly.  It never writes a task
  list that nobody checked.
* The gates that already existed keep their order: the preflight
  cross-document check still runs before any model call.

TDD spec
--------
1. ``test_compliant_list_is_not_rewritten``
2. ``test_violation_triggers_exactly_one_rewrite``
3. ``test_persistent_violation_raises_before_writing_tasks_json``
4. ``test_backfilled_description_path_outside_scope_triggers_one_rewrite``
5. ``test_backfilled_violation_that_survives_the_rewrite_fails_the_round``
6. ``test_task_with_no_files_gets_the_sentinel_and_is_not_a_violation``
7. ``test_failed_rewrite_request_fails_the_round_without_writing``
8. ``test_rewrite_reply_without_a_task_list_fails_the_round_without_writing``
"""

import copy
import json
import os
import re
import shutil
import sys
import tempfile
from pathlib import Path
from typing import Any, Dict, List, Optional

import pytest

BACKEND_DIR = Path(__file__).resolve().parents[2] \
    if not os.environ.get("PDT_DEV_REPO") \
    else Path(os.environ["PDT_DEV_REPO"]) / "backend"
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))


import tasks_generator as _tg  # noqa: E402


#: The scope map the estimate stage produces: one scope, covering the
#: backend tree.
SCOPES_REPLY: Dict[str, Any] = {
    "scopes": [
        {"scope_key": "T1", "files": ["backend/"]},
    ],
}

#: A task list that stays inside the scope map.
COMPLIANT_TASKS: Dict[str, Any] = {
    "requirement": "调整停止流程的语义",
    "tasks": [
        {
            "id": "1",
            "scope_key": "T1",
            "title": "接线路由模块",
            "description": "调整停止流程的实现",
            "files_to_modify": ["backend/routes/verification.py"],
            "depends_on": [],
            "test_command": "pytest backend/tests/unit",
        },
        {
            "id": "2",
            "scope_key": "T1",
            "title": "补一条集成测试",
            "description": "为停止流程补一条集成测试",
            "files_to_modify": ["backend/tests/integration/test_stop.py"],
            "depends_on": [],
            "test_command": "pytest backend/tests/integration",
        },
    ],
}

#: The same work, with one task that declares a file no scope covers.
VIOLATING_TASKS: Dict[str, Any] = {
    "requirement": "调整停止流程的语义",
    "tasks": [
        {
            "id": "1",
            "scope_key": "T1",
            "title": "接线路由模块",
            "description": "调整停止流程的实现",
            "files_to_modify": ["frontend/app.js"],
            "depends_on": [],
            "test_command": "pytest backend/tests/unit",
        },
        {
            "id": "2",
            "scope_key": "T1",
            "title": "补一条集成测试",
            "description": "为停止流程补一条集成测试",
            "files_to_modify": ["backend/tests/integration/test_stop.py"],
            "depends_on": [],
            "test_command": "pytest backend/tests/integration",
        },
    ],
}

#: The file the violating list reaches outside of its scope.
OUT_OF_SCOPE_FILE = "frontend/app.js"

#: A task that declares only an in-scope file, but names an
#: out-of-scope real repository file in its ``## 修改位置`` section.
#: The backfill merges that path into ``files_to_modify`` — so the list
#: that reaches disk reaches outside the scope map even though the
#: model itself never declared the path.
BACKFILL_VIOLATING_TASKS: Dict[str, Any] = {
    "requirement": "调整停止流程的语义",
    "tasks": [
        {
            "id": "1",
            "scope_key": "T1",
            "title": "接线路由模块",
            "description": (
                "调整停止流程的实现\n\n"
                "## 修改位置\n"
                "- backend/agent.py\n"
                "- docs/development/project-rules.md\n"
            ),
            "files_to_modify": ["backend/agent.py"],
            "depends_on": [],
            "test_command": "pytest backend/tests/unit",
        },
    ],
}

#: The repair of the list above.  The mention is gone from the
#: description too: the backfill reads the description, so a repair
#: that only dropped the entry from ``files_to_modify`` would have it
#: merged straight back.
BACKFILL_REPAIRED_TASKS: Dict[str, Any] = {
    "requirement": "调整停止流程的语义",
    "tasks": [
        {
            "id": "1",
            "scope_key": "T1",
            "title": "接线路由模块",
            "description": (
                "调整停止流程的实现\n\n"
                "## 修改位置\n"
                "- backend/agent.py\n"
            ),
            "files_to_modify": ["backend/agent.py"],
            "depends_on": [],
            "test_command": "pytest backend/tests/unit",
        },
    ],
}

#: The file the description names outside the scope map.
BACKFILL_OUT_OF_SCOPE_FILE = "docs/development/project-rules.md"

#: A task that names no file at all: no ``files_to_modify``, and a
#: description that names no path either.
NO_FILES_TASKS: Dict[str, Any] = {
    "requirement": "调整停止流程的语义",
    "tasks": [
        {
            "id": "1",
            "scope_key": "T1",
            "title": "接线路由模块",
            "description": "调整停止流程的实现",
            "files_to_modify": [],
            "depends_on": [],
            "test_command": "pytest backend/tests/unit",
        },
    ],
}


class FakeCodingTool:
    """A coding tool that answers the estimate, the synthesis, the rewrite.

    The three stages are told apart by the system instruction they go
    out with — the same constants the production code passes, so a
    stage that asked with the wrong instruction gets the wrong answer
    and fails the test rather than quietly passing.
    """

    def __init__(
        self,
        estimate_reply: Any,
        synthesis_reply: Any,
        rewrite_reply: Optional[Any] = None,
        rewrite_error: Optional[BaseException] = None,
    ):
        self.estimate_reply = estimate_reply
        self.synthesis_reply = synthesis_reply
        self.rewrite_reply = rewrite_reply
        #: When set, the rewrite request *blows up* instead of
        #: answering — the request failed, so no repair was attempted.
        self.rewrite_error = rewrite_error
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
            stage, reply = "synthesis", self.synthesis_reply
        self.calls.append({
            "stage": stage,
            "prompt": prompt,
            "system_instruction": system_instruction,
        })
        if stage == "rewrite" and self.rewrite_error is not None:
            raise self.rewrite_error
        # A *copy* every time: the pipeline edits the reply in place, so
        # handing back the same object twice would let one stage's edits
        # land in the next stage's answer.
        return copy.deepcopy(reply)

    @property
    def stages(self) -> List[str]:
        """The stages that ran, in order."""
        return [call["stage"] for call in self.calls]


@pytest.fixture
def events(monkeypatch):
    """The ordered list of stages that ran, and the preflight stub.

    The preflight reviewer is a second conversation of its own; what
    this module has to show is that it still sits *before* the
    generation, so the gate order does not change.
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
    d = Path(tempfile.mkdtemp(prefix="ac-tasks-scope-rewrite-"))
    try:
        yield d
    finally:
        shutil.rmtree(d, ignore_errors=True)


def _generator(tool: FakeCodingTool, plan_dir: Path) -> "_tg.TasksGenerator":
    return _tg.TasksGenerator(
        coding_tool=tool,
        plan_dir=plan_dir,
        self_review_enabled=False,
        import_mode=False,
    )


def _read_tasks(plan_dir: Path) -> Dict[str, Any]:
    return json.loads((plan_dir / "tasks.json").read_text(encoding="utf-8"))


def _lines_naming(prompt: str, task_id: str, *needles: str) -> List[str]:
    """The prompt lines that name ``task_id`` *and* every needle.

    The rewrite prompt carries the complete task list as JSON and the
    violation list as prose.  The JSON dump never puts the offending
    path and the offending task id on one line, so a line that names
    both is the violation line — which is what "the prompt names the
    task and the path" means, seen from the outside.

    The id is matched as a whole token: the scope key sits right next
    to the id in the same violation line, and a scope named ``T1`` is
    not a task named ``1``.
    """
    pattern = re.compile(
        r"(?<![0-9A-Za-z_])" + re.escape(task_id) + r"(?![0-9A-Za-z_])"
    )
    return [
        line for line in prompt.splitlines()
        if pattern.search(line) and all(needle in line for needle in needles)
    ]


# ---------------------------------------------------------------------------
# 1. A compliant list is not rewritten.
# ---------------------------------------------------------------------------

def test_compliant_list_is_not_rewritten(plan_dir, events):
    """A list that stays inside its scope is written as it is.

    The check is deterministic, so a compliant list costs nothing: the
    generator asks the model exactly as many times as it always did —
    once for the estimate, once for the task list — and writes the
    answer.  A rewrite here would be a model call spent on a list that
    was already right.
    """
    tool = FakeCodingTool(SCOPES_REPLY, COMPLIANT_TASKS)
    gen = _generator(tool, plan_dir)

    gen.generate()

    assert tool.stages == ["estimate", "synthesis"], (
        "a compliant list must not cost an extra model call; got: "
        f"{tool.stages}"
    )
    assert len(tool.calls) == 2, (
        f"the estimate plus the synthesis is the whole budget; got: "
        f"{len(tool.calls)} calls"
    )
    written = _read_tasks(plan_dir)
    assert written.get("tasks"), "the compliant list must still be written"
    assert events[:1] == ["preflight"], (
        "the preflight gate keeps its place — before every model call; "
        f"got: {events}"
    )


# ---------------------------------------------------------------------------
# 2. A violation buys exactly one rewrite.
# ---------------------------------------------------------------------------

def test_violation_triggers_exactly_one_rewrite(plan_dir, events):
    """A violating list is rewritten once, and the rewrite is written.

    The rewrite prompt carries both things the model needs: the list of
    violations (which file, which task, which scope) and the complete
    task list (so the tasks that were fine are kept as they are
    instead of being rewritten blind).

    One rewrite, not two: a model that had its chance and still reached
    outside the scope map does not get another one.
    """
    tool = FakeCodingTool(
        SCOPES_REPLY, VIOLATING_TASKS, rewrite_reply=COMPLIANT_TASKS,
    )
    gen = _generator(tool, plan_dir)

    gen.generate()

    assert tool.stages == ["estimate", "synthesis", "rewrite"], (
        "a violation must cost exactly one extra call — the rewrite; "
        f"got: {tool.stages}"
    )
    assert tool.stages.count("rewrite") == 1, (
        f"the rewrite happens once, not in a loop; got: {tool.stages}"
    )

    rewrite_prompt = tool.calls[-1]["prompt"]

    # The violation is in the prompt, and it names the task that reached
    # out and the path it reached for.  The prompt carries the complete
    # task list as JSON too, so the JSON dump alone cannot prove this:
    # the line that names the path *and* the task id is the violation
    # line.
    naming = _lines_naming(rewrite_prompt, "1", OUT_OF_SCOPE_FILE)
    assert naming, (
        "the rewrite prompt must carry the violation — the task id and "
        "the path that went out of bounds; the model cannot fix what it "
        f"is not shown; got: {rewrite_prompt!r}"
    )

    # The complete task list is in the prompt — not just the offending
    # task.  Both tasks' titles have to be there.
    for task in VIOLATING_TASKS["tasks"]:
        assert task["title"] in rewrite_prompt, (
            "the rewrite prompt must carry the complete task list; "
            f"missing the title of task {task['id']}"
        )

    # The compliant rewrite is what lands on disk.
    written = _read_tasks(plan_dir)
    assert written.get("tasks"), "the rewritten list must be written"
    for task in written["tasks"]:
        files = task.get("files_to_modify") or []
        assert OUT_OF_SCOPE_FILE not in files, (
            "the out-of-scope file must not survive into the written "
            f"list; got: {files}"
        )


# ---------------------------------------------------------------------------
# 3. A rewrite that does not help fails the round — and writes nothing.
# ---------------------------------------------------------------------------

def test_persistent_violation_raises_before_writing_tasks_json(plan_dir, events):
    """Still violating after the rewrite ⇒ ``TasksGenerationError``.

    The failure is loud and it is early: the round ends with an error
    that names the file that stayed out of bounds, and ``tasks.json``
    is *not* written.  A task list nobody checked must never reach the
    executor — the whole point of the check is that the executor can
    trust ``files_to_modify``.
    """
    tool = FakeCodingTool(
        SCOPES_REPLY, VIOLATING_TASKS, rewrite_reply=VIOLATING_TASKS,
    )
    gen = _generator(tool, plan_dir)

    with pytest.raises(_tg.TasksGenerationError) as excinfo:
        gen.generate()

    message = str(excinfo.value)
    assert "scope violation" in message, (
        f"the error must say what went wrong; got: {message!r}"
    )
    assert OUT_OF_SCOPE_FILE in message, (
        "the error must name the file that stayed out of bounds; got: "
        f"{message!r}"
    )
    assert message.startswith("scope violation: id=1 -> frontend/app.js"), (
        "the error must name the task and the file; got: " f"{message!r}"
    )

    assert tool.stages == ["estimate", "synthesis", "rewrite"], (
        "a persistent violation is still only one rewrite; got: "
        f"{tool.stages}"
    )
    assert not (plan_dir / "tasks.json").exists(), (
        "a list that failed the scope check must not be written — the "
        "executor would treat its files_to_modify as a promise"
    )


# ---------------------------------------------------------------------------
# 4. A path the *description* names is judged like any other declaration.
# ---------------------------------------------------------------------------

def test_backfilled_description_path_outside_scope_triggers_one_rewrite(
    plan_dir, events,
):
    """The check judges the list that reaches disk, not the one the
    model wrote.

    The model declared only ``backend/agent.py`` — inside the scope.
    But its ``## 修改位置`` section named a file outside it, and the
    backfill merges that path into ``files_to_modify``, which is the
    promise the executor checks writes against.  A path that arrives
    that way is a declaration like any other: it buys the one rewrite
    the scope contract allows, and the repaired list is what lands.
    """
    tool = FakeCodingTool(
        SCOPES_REPLY, BACKFILL_VIOLATING_TASKS,
        rewrite_reply=BACKFILL_REPAIRED_TASKS,
    )
    gen = _generator(tool, plan_dir)

    gen.generate()

    assert tool.stages == ["estimate", "synthesis", "rewrite"], (
        "a description-derived path outside the scope must cost exactly "
        f"one rewrite; got: {tool.stages}"
    )
    assert tool.stages.count("rewrite") == 1, (
        f"the rewrite happens once, not in a loop; got: {tool.stages}"
    )

    rewrite_prompt = tool.calls[-1]["prompt"]
    assert BACKFILL_OUT_OF_SCOPE_FILE in rewrite_prompt, (
        "the rewrite prompt must name the path that went out of bounds "
        "— the model cannot fix what it is not shown; got: "
        f"{rewrite_prompt!r}"
    )

    written = _read_tasks(plan_dir)
    assert written.get("tasks"), "the repaired list must be written"
    for task in written["tasks"]:
        files = task.get("files_to_modify") or []
        assert BACKFILL_OUT_OF_SCOPE_FILE not in files, (
            "the out-of-scope path must not survive into the written "
            f"list; got: {files}"
        )


def test_backfilled_violation_that_survives_the_rewrite_fails_the_round(
    plan_dir, events,
):
    """A rewrite that leaves the description-derived path in place fails.

    The repair has to remove the path from the *description* too: the
    backfill reads the description, so a list whose ``files_to_modify``
    was cleaned while its ``## 修改位置`` section still names the file
    gets the path merged straight back.  When that is what happens, the
    round fails loudly and writes nothing — the same contract the
    model's own violations get.
    """
    tool = FakeCodingTool(
        SCOPES_REPLY, BACKFILL_VIOLATING_TASKS,
        rewrite_reply=BACKFILL_VIOLATING_TASKS,
    )
    gen = _generator(tool, plan_dir)

    with pytest.raises(_tg.TasksGenerationError) as excinfo:
        gen.generate()

    message = str(excinfo.value)
    assert "scope violation" in message, (
        f"the error must say what went wrong; got: {message!r}"
    )
    assert BACKFILL_OUT_OF_SCOPE_FILE in message, (
        "the error must name the file that stayed out of bounds; got: "
        f"{message!r}"
    )
    assert tool.stages == ["estimate", "synthesis", "rewrite"], (
        "a persistent violation is still only one rewrite; got: "
        f"{tool.stages}"
    )
    assert not (plan_dir / "tasks.json").exists(), (
        "a list that failed the scope check must not be written — the "
        "executor would treat its files_to_modify as a promise"
    )


# ---------------------------------------------------------------------------
# 5. A task that names no file is not a violation.
# ---------------------------------------------------------------------------

def test_task_with_no_files_gets_the_sentinel_and_is_not_a_violation(
    plan_dir, events,
):
    """The framework's marker is not a path, so it is not a violation.

    The backfill gives a task that named no file the marker
    ``__UNKNOWN_MODIFICATIONS__``.  It names no file on disk, so there
    is nothing for a scope to cover — judging it as one would turn
    every plan with an unnamed file into a scope violation, and cost a
    rewrite for a declaration nobody made.
    """
    tool = FakeCodingTool(SCOPES_REPLY, NO_FILES_TASKS)
    gen = _generator(tool, plan_dir)

    gen.generate()

    assert tool.stages == ["estimate", "synthesis"], (
        "the marker must not cost a rewrite; got: " f"{tool.stages}"
    )
    written = _read_tasks(plan_dir)
    assert written.get("tasks"), "the list must still be written"
    files = written["tasks"][0].get("files_to_modify") or []
    assert files == ["__UNKNOWN_MODIFICATIONS__"], (
        "the task that named no file carries the marker; got: " f"{files}"
    )


# ---------------------------------------------------------------------------
# 6. A rewrite that could not be made fails the round — and says why.
# ---------------------------------------------------------------------------
#
# Two different failures used to travel the same road: a rewrite that
# was *made* and still left the list out of bounds, and a rewrite that
# was never made at all (the request blew up, or the answer carried no
# task list).  The second one was swallowed here and re-appeared at the
# caller's re-check as "still out of bounds" — the wrong owner, and the
# real cause (the request failed) stuck in a log line nobody reads.
#
# So the rewrite owns its own hard failure: if no repair could be
# made, the round fails *here*, and the error says so.

def test_failed_rewrite_request_fails_the_round_without_writing(
    plan_dir, events,
):
    """The request blew up ⇒ ``TasksGenerationError``, and nothing is written.

    A rewrite that could not be *attempted* is not a repair.  The round
    fails inside the rewrite, before the list is written, and the error
    says the rewrite itself failed — it must not claim the list is out
    of bounds, because that is a different failure with a different
    owner (the caller's re-check owns that one).
    """
    tool = FakeCodingTool(
        SCOPES_REPLY, VIOLATING_TASKS,
        rewrite_error=RuntimeError("the rewrite request failed"),
    )
    gen = _generator(tool, plan_dir)

    with pytest.raises(_tg.TasksGenerationError) as excinfo:
        gen.generate()

    message = str(excinfo.value)
    assert message.startswith("scope rewrite failed:"), (
        "the error must say the rewrite itself failed; got: " f"{message!r}"
    )
    assert not message.startswith("scope violation:"), (
        "a rewrite that never happened is not a 'still out of bounds' "
        f"failure; got: {message!r}"
    )

    payload = excinfo.value.error_payload
    assert payload.get("error_type") == "scope_rewrite_failed", (
        "the error type must tell a failed rewrite apart from the other "
        f"errors; got: {payload.get('error_type')!r}"
    )
    assert payload.get("error_type") != "scope_violation", (
        "'scope_violation' stays the type of 'the rewrite did not help'; "
        f"got: {payload.get('error_type')!r}"
    )
    assert payload.get("reason") == "request_failed", (
        "the payload must say the request failed; got: "
        f"{payload.get('reason')!r}"
    )
    assert payload.get("cause_type") == "RuntimeError", (
        "the cause must travel with the error instead of staying in the "
        f"log; got: {payload.get('cause_type')!r}"
    )

    assert tool.stages == ["estimate", "synthesis", "rewrite"], (
        "a failed rewrite is still only one attempt; got: " f"{tool.stages}"
    )
    assert not (plan_dir / "tasks.json").exists(), (
        "a round whose rewrite failed must not write a task list"
    )


def test_rewrite_reply_without_a_task_list_fails_the_round_without_writing(
    plan_dir, events,
):
    """An answer with no task list in it ⇒ ``TasksGenerationError``.

    A reply that carries no list of tasks is not a repair: there is
    nothing to re-check, so keeping the original list and letting the
    caller find the same violations again would only hide the fact that
    the rewrite never happened.  The round fails here instead — and the
    error says the rewrite produced no task list, which is a different
    fact from "the list is still out of bounds".
    """
    tool = FakeCodingTool(
        SCOPES_REPLY, VIOLATING_TASKS,
        rewrite_reply={"note": "there is no task list in this reply"},
    )
    gen = _generator(tool, plan_dir)

    with pytest.raises(_tg.TasksGenerationError) as excinfo:
        gen.generate()

    message = str(excinfo.value)
    assert message.startswith("scope rewrite failed:"), (
        "the error must say the rewrite itself failed; got: " f"{message!r}"
    )
    assert "no task list" in message, (
        "the error must say the answer carried no task list; got: "
        f"{message!r}"
    )
    assert not message.startswith("scope violation:"), (
        "a rewrite that never happened is not a 'still out of bounds' "
        f"failure; got: {message!r}"
    )

    payload = excinfo.value.error_payload
    assert payload.get("error_type") == "scope_rewrite_failed", (
        "the error type must tell a failed rewrite apart from the other "
        f"errors; got: {payload.get('error_type')!r}"
    )
    assert payload.get("reason") == "no_task_list", (
        "the payload must say the answer carried no task list; got: "
        f"{payload.get('reason')!r}"
    )

    assert tool.stages == ["estimate", "synthesis", "rewrite"], (
        "a failed rewrite is still only one attempt; got: " f"{tool.stages}"
    )
    assert not (plan_dir / "tasks.json").exists(), (
        "a round whose rewrite failed must not write a task list"
    )
