"""TDD tests for the scope check on the self-review write path (R2.3).

Background
----------
The generation pipeline checks the task list against the scope map
before it writes ``tasks.json`` (R2.3) — but the mandatory second-pass
self-review writes ``tasks.json`` **again**, and that write path had no
check on it.  The self-review is a model too, and its prompt even
invites it to move a task's files from one path to another; when it
moved one out of the scope map, the violating list landed on disk
unchecked.  The boundary the plan was estimated under was, in effect,
optional for the last writer.

The contract
------------
* The list the self-review is about to write is checked against the
  same scope map the first pass was checked against — a violation
  fails the round and nothing is written.
* The self-review prompt carries the scope map, so the model can see
  the boundary it has to stay inside, and ``scope_key`` is listed as a
  field it must not rewrite.
* No scope map means no check and no scope section in the prompt: the
  fast lane (import) and the R2.4 fallback keep the semantics they had.

TDD spec
--------
1. ``test_self_review_out_of_scope_rewrite_fails_the_round``
2. ``test_out_of_scope_rewrite_never_reaches_tasks_json``
3. ``test_compliant_self_review_rewrite_still_reaches_disk``
4. ``test_self_review_prompt_carries_the_scope_map``
5. ``test_self_review_prompt_protects_scope_key``
6. ``test_self_review_prompt_without_scopes_carries_no_scope_section``
7. ``test_without_a_scope_map_nothing_is_judged``
8. ``test_the_write_point_itself_rejects_an_out_of_scope_rewrite``
9. ``test_falsifiability_round_does_not_write_an_out_of_scope_rewrite``
"""

import copy
import json
import os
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

#: An estimate that cannot be used — the R2.4 fallback: no scope map,
#: nothing to judge the list against.
UNUSABLE_SCOPES_REPLY: Dict[str, Any] = {"scopes": []}

#: The file the violating list reaches outside of its scope.
OUT_OF_SCOPE_FILE = "frontend/app.js"


def _task_list(files: List[str], title: str = "接线路由模块") -> Dict[str, Any]:
    """One task list, in the shape the generator emits."""
    return {
        "requirement": "调整停止流程的语义",
        "tasks": [
            {
                "id": "1",
                "scope_key": "T1",
                "title": title,
                "description": "调整停止流程的实现",
                "files_to_modify": list(files),
                "depends_on": [],
                "test_command": "pytest backend/tests/unit",
            },
        ],
    }


#: A list that stays inside the scope map — what the first pass writes.
COMPLIANT_TASKS: Dict[str, Any] = _task_list(["backend/agent.py"])

#: The same work, with the file moved outside the scope map — what the
#: self-review can hand back.
OUT_OF_SCOPE_TASKS: Dict[str, Any] = _task_list([OUT_OF_SCOPE_FILE])

#: A rewrite that stays inside the scope map and changes something else.
REWRITTEN_TASKS: Dict[str, Any] = _task_list(
    ["backend/agent.py"], title="接线路由模块（已复核）",
)


class FakeCodingTool:
    """A coding tool that answers the estimate, the synthesis, the review.

    The stages are told apart by the system instruction they go out
    with — the same constants the production code passes — so a stage
    that asked with the wrong instruction gets the wrong answer and
    fails the test rather than quietly passing.  The self-review is the
    one stage that asks in plain text, and its prompt is recorded: the
    scope map it carries is part of what this module has to show.
    """

    def __init__(
        self,
        estimate_reply: Any,
        synthesis_reply: Any,
        self_review_reply: Any,
        rewrite_reply: Optional[Any] = None,
    ):
        self.estimate_reply = estimate_reply
        self.synthesis_reply = synthesis_reply
        #: One reply, or a list of them — one per self-review pass, in
        #: order.  The falsifiability round is a *second* pass, so it
        #: can answer differently from the first one.
        self.self_review_replies = (
            list(self_review_reply)
            if isinstance(self_review_reply, list)
            else [self_review_reply]
        )
        self.rewrite_reply = rewrite_reply
        self.calls: List[Dict[str, Any]] = []
        self.self_review_prompts: List[str] = []

    def query(self, *args, **kwargs) -> str:
        prompt = kwargs.get("prompt") or (args[0] if args else "")
        self.self_review_prompts.append(prompt)
        self.calls.append({"stage": "self_review", "prompt": prompt})
        index = min(
            len(self.self_review_prompts) - 1,
            len(self.self_review_replies) - 1,
        )
        return json.dumps(self.self_review_replies[index], ensure_ascii=False)

    def query_json(self, *args, **kwargs) -> Any:
        prompt = kwargs.get("prompt") or (args[0] if args else "")
        system_instruction = kwargs.get("system_instruction") or (
            args[1] if len(args) > 1 else ""
        )
        if system_instruction == _tg.SCOPE_ESTIMATE_SYSTEM_INSTRUCTION:
            stage, reply = "estimate", self.estimate_reply
        elif system_instruction == _tg.SCOPE_REWRITE_SYSTEM_INSTRUCTION:
            stage, reply = "rewrite", self.rewrite_reply or self.synthesis_reply
        else:
            stage, reply = "synthesis", self.synthesis_reply
        self.calls.append({
            "stage": stage,
            "prompt": prompt,
            "system_instruction": system_instruction,
        })
        # A *copy* every time: the pipeline edits the reply in place, so
        # handing back the same object twice would let one stage's edits
        # land in the next stage's answer.
        return copy.deepcopy(reply)

    @property
    def stages(self) -> List[str]:
        """The stages that ran, in order."""
        return [call["stage"] for call in self.calls]


@pytest.fixture
def plan_dir():
    """A fresh plan directory."""
    d = Path(tempfile.mkdtemp(prefix="ac-tasks-scope-self-review-"))
    try:
        yield d
    finally:
        shutil.rmtree(d, ignore_errors=True)


@pytest.fixture(autouse=True)
def _stub_preflight(monkeypatch):
    """The preflight gate is a second conversation of its own.

    This module is about the scope check on the self-review write path;
    the preflight reviewer is stubbed so the tests do not depend on a
    PRD that the fixture plan directory does not have.
    """
    monkeypatch.setattr(
        _tg.TasksGenerator, "_run_preflight_gate", lambda self: None,
    )
    monkeypatch.setenv("PDT_DISABLE_FALSIFIABILITY_PROBE", "1")


def _generator(tool: FakeCodingTool, plan_dir: Path) -> "_tg.TasksGenerator":
    return _tg.TasksGenerator(
        coding_tool=tool,
        plan_dir=plan_dir,
        self_review_enabled=True,
        import_mode=False,
    )


def _read_tasks(plan_dir: Path) -> Dict[str, Any]:
    return json.loads((plan_dir / "tasks.json").read_text(encoding="utf-8"))


def _declared_files(written: Optional[Dict[str, Any]]) -> List[str]:
    if not written:
        return []
    return [
        path
        for task in (written.get("tasks") or [])
        if isinstance(task, dict)
        for path in (task.get("files_to_modify") or [])
    ]


# ---------------------------------------------------------------------------
# 1. A rewrite that reaches outside the scope map fails the round.
# ---------------------------------------------------------------------------

def test_self_review_out_of_scope_rewrite_fails_the_round(plan_dir):
    """The self-review cannot write a list no scope covers.

    The first pass was checked; the second pass was not.  A model that
    moves a task's file out of the scope map therefore had the last
    word on the boundary — the one writer of ``tasks.json`` nobody
    checked.  Now the same deterministic check runs on the list the
    self-review is about to write, and a violation ends the round.
    """
    tool = FakeCodingTool(SCOPES_REPLY, COMPLIANT_TASKS, OUT_OF_SCOPE_TASKS)
    gen = _generator(tool, plan_dir)

    with pytest.raises(_tg.TasksGenerationError) as excinfo:
        gen.generate()

    message = str(excinfo.value)
    assert "scope violation" in message, (
        f"the error must say what went wrong; got: {message!r}"
    )
    assert OUT_OF_SCOPE_FILE in message, (
        "the error must name the file that went out of bounds; got: "
        f"{message!r}"
    )
    assert message.startswith(
        "scope violation: id=1 -> frontend/app.js",
    ), f"the error must name the task and the file; got: {message!r}"


def test_out_of_scope_rewrite_never_reaches_tasks_json(plan_dir):
    """The violating list is not on disk — not even next to a good one.

    The compliant first-pass list may already be there; what must not
    be there is a task declaring the out-of-scope file.  The executor
    treats ``files_to_modify`` as a promise, so a list that breaks it
    has to fail the round rather than reach the executor.
    """
    tool = FakeCodingTool(SCOPES_REPLY, COMPLIANT_TASKS, OUT_OF_SCOPE_TASKS)
    gen = _generator(tool, plan_dir)

    with pytest.raises(_tg.TasksGenerationError):
        gen.generate()

    tasks_file = plan_dir / "tasks.json"
    if tasks_file.exists():
        written = _read_tasks(plan_dir)
        assert OUT_OF_SCOPE_FILE not in _declared_files(written), (
            "the out-of-scope file must never reach tasks.json; got: "
            f"{_declared_files(written)}"
        )


# ---------------------------------------------------------------------------
# 2. A rewrite that stays inside the scope map still lands.
# ---------------------------------------------------------------------------

def test_compliant_self_review_rewrite_still_reaches_disk(plan_dir):
    """The second pass keeps applying its rewrite.

    The check is a gate, not a veto: a rewrite that stays inside the
    scope map is written as it always was, and the change it made is
    what the plan ends up with.
    """
    tool = FakeCodingTool(SCOPES_REPLY, COMPLIANT_TASKS, REWRITTEN_TASKS)
    gen = _generator(tool, plan_dir)

    gen.generate()

    written = _read_tasks(plan_dir)
    titles = [
        task.get("title")
        for task in (written.get("tasks") or [])
        if isinstance(task, dict)
    ]
    assert "接线路由模块（已复核）" in titles, (
        "the compliant rewrite is what has to reach disk; got: "
        f"{titles}"
    )
    assert OUT_OF_SCOPE_FILE not in _declared_files(written)


# ---------------------------------------------------------------------------
# 3. The self-review is shown the scope map.
# ---------------------------------------------------------------------------

def test_self_review_prompt_carries_the_scope_map(plan_dir):
    """The prompt tells the model which files each scope covers.

    The second pass was asked to keep the list correct without being
    shown the map it had to keep it inside — so it could only guess.
    The map now travels with the prompt, in the same shape the first
    pass saw it.
    """
    tool = FakeCodingTool(SCOPES_REPLY, COMPLIANT_TASKS, REWRITTEN_TASKS)
    gen = _generator(tool, plan_dir)

    gen.generate()

    assert tool.self_review_prompts, (
        "the self-review must have been asked; got no plain-text call"
    )
    prompt = tool.self_review_prompts[0]
    assert "文件范围" in prompt, (
        "the self-review prompt must carry a scope section; got: "
        f"{prompt!r}"
    )
    assert '"scopes"' in prompt, (
        "the self-review prompt must carry the scope map itself; got: "
        f"{prompt!r}"
    )
    assert "backend/" in prompt, (
        "the self-review prompt must carry the files each scope covers; "
        f"got: {prompt!r}"
    )


def test_self_review_prompt_protects_scope_key(plan_dir):
    """``scope_key`` is a field the self-review must not rewrite.

    The scope key is what binds a task to its boundary; a rewrite that
    renames it (or drops it) leaves the task outside any scope, and the
    check cannot judge it.  So the prompt lists it next to the other
    fields the rewrite has to preserve.
    """
    tool = FakeCodingTool(SCOPES_REPLY, COMPLIANT_TASKS, REWRITTEN_TASKS)
    gen = _generator(tool, plan_dir)

    gen.generate()

    prompt = tool.self_review_prompts[0]
    assert "**scope_key**" in prompt, (
        "the self-review prompt must protect scope_key as a field it may "
        f"not rewrite; got: {prompt!r}"
    )


# ---------------------------------------------------------------------------
# 4. No scope map, no scope section.
# ---------------------------------------------------------------------------

def test_self_review_prompt_without_scopes_carries_no_scope_section(plan_dir):
    """Without a scope map the prompt is the prompt it always was.

    The fast lane (import) estimates nothing, and an estimate that
    cannot be used falls back to a single stage (R2.4).  There is no
    map to show in either case, so nothing is shown — and, in
    particular, no invented constraint about a scope that does not
    exist.
    """
    tool = FakeCodingTool(
        UNUSABLE_SCOPES_REPLY, COMPLIANT_TASKS, REWRITTEN_TASKS,
    )
    gen = _generator(tool, plan_dir)

    gen.generate()

    assert tool.self_review_prompts, (
        "the self-review must have been asked; got no plain-text call"
    )
    prompt = tool.self_review_prompts[0]
    assert "**scope_key**" not in prompt, (
        "without a scope map there is no scope_key rule to give; got: "
        f"{prompt!r}"
    )
    assert "文件范围" not in prompt, (
        "without a scope map there is no scope section to show; got: "
        f"{prompt!r}"
    )


def test_without_a_scope_map_nothing_is_judged(plan_dir):
    """No scope map means no check — the fallback keeps its semantics.

    R2.4 says the list was written under no scope constraint, and the
    list says so (``scope_estimate="skipped"``).  Inventing a
    violation out of a map that does not exist would turn the fallback
    into a failure.
    """
    tool = FakeCodingTool(
        UNUSABLE_SCOPES_REPLY, COMPLIANT_TASKS, OUT_OF_SCOPE_TASKS,
    )
    gen = _generator(tool, plan_dir)

    gen.generate()

    written = _read_tasks(plan_dir)
    assert written.get("scope_estimate") == "skipped", (
        "the list must say it was written under no scope constraint; got: "
        f"{written.get('scope_estimate')!r}"
    )
    assert OUT_OF_SCOPE_FILE in _declared_files(written), (
        "without a scope map the rewrite is written as it is; got: "
        f"{_declared_files(written)}"
    )


# ---------------------------------------------------------------------------
# 5. The check lives at the write point, so every path through it counts.
# ---------------------------------------------------------------------------

def test_the_write_point_itself_rejects_an_out_of_scope_rewrite(plan_dir):
    """The write point is where the boundary is enforced.

    The DP1 self-review and the falsifiability rounds are two callers
    of one write point; putting the check in a caller would leave the
    other one open.  So it is checked at the point where the list is
    about to become the file — and the only way to see that from the
    outside is to let the self-review hand back a list that reaches
    outside the scope map and look at what the round left on disk.

    What must not be there is the violating rewrite: the list on disk
    is still the first pass — the one that was checked and accepted.
    """
    tool = FakeCodingTool(SCOPES_REPLY, COMPLIANT_TASKS, OUT_OF_SCOPE_TASKS)
    gen = _generator(tool, plan_dir)

    with pytest.raises(_tg.TasksGenerationError) as excinfo:
        gen.generate()

    assert "scope violation" in str(excinfo.value)

    assert (plan_dir / "tasks.json").exists(), (
        "the first pass was checked and written; the round must not "
        "leave the plan without a list"
    )
    written = _read_tasks(plan_dir)
    assert OUT_OF_SCOPE_FILE not in _declared_files(written), (
        "the write point must not write a list that reaches outside the "
        f"scope map; got: {_declared_files(written)}"
    )
    assert _declared_files(written) == ["backend/agent.py"], (
        "what is on disk must still be the checked first-pass list; got: "
        f"{_declared_files(written)}"
    )


def test_falsifiability_round_does_not_write_an_out_of_scope_rewrite(
    plan_dir, monkeypatch,
):
    """The falsifiability round writes through the same gate.

    The round is a second self-review: it runs because the RED probe
    found a command that could not fail.  Its failure is contained —
    the round stops, the plan keeps the list that was already checked —
    and above all the violating list does not reach the disk.
    """
    monkeypatch.setattr(
        _tg.TasksGenerator,
        "probe_falsifiability",
        lambda self, tasks, *args, **kwargs: {
            "vacuous": [{"task_id": "1", "command": "pytest backend/tests/unit"}],
            "unreachable": [],
            "skipped": False,
        },
    )
    tool = FakeCodingTool(
        SCOPES_REPLY,
        COMPLIANT_TASKS,
        # First pass: compliant. Second pass (the falsifiability round):
        # the file moves out of the scope map.
        [REWRITTEN_TASKS, OUT_OF_SCOPE_TASKS],
    )
    gen = _generator(tool, plan_dir)

    gen.generate()

    written = _read_tasks(plan_dir)
    assert OUT_OF_SCOPE_FILE not in _declared_files(written), (
        "the falsifiability round must not write a list that reaches "
        f"outside the scope map; got: {_declared_files(written)}"
    )
