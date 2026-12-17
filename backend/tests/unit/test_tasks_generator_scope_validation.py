"""Behaviour tests for the deterministic scope-containment check (R2.3).

Background
----------
R2.1 estimated the file scope of each piece of work; R2.2 put that
map in the generation prompt so the task list would stay inside it.
A prompt is a request, not a guarantee: the model can — and does —
declare a ``files_to_modify`` entry that no scope covers.  When it
does, the executor later meets a write it was never told about, and
the round is lost to an ``undeclared_write`` failure.

R2.3 is the deterministic half: after the task list comes back, check
it against the scope map *without asking a model anything*.  The check
decides, and the decision is visible from outside: the generator either
writes the list as it is, or asks the model once to bring it back
inside the map.

The contract
------------
* A list that stays inside the scope map is written as it is — no
  extra model call at all.  Three kinds of coverage count: the exact
  file, a directory that contains it, and a wildcard that matches it.
* A list that reaches outside the map buys exactly **one** rewrite,
  and the rewrite prompt names the task and the path that went out of
  bounds — the model cannot fix what it is not shown.
* A task that names no scope — or names a scope the map does not have
  — is out of bounds in the same way, and the prompt says which of the
  two mistakes it was.
* A task that declares no files is not a violation: there is nothing
  to be out of bounds.
* The framework's own marker (``__UNKNOWN_MODIFICATIONS__``) names no
  file, so there is nothing for a scope to cover: a list that carries
  only the marker is inside the map, and the marker never hides a real
  path beside it.

How these tests see it
----------------------
Everything here goes through the public entry point
(``TasksGenerator.generate()``) and reads what the outside world can
see: how many model calls were made, what the rewrite prompt said,
and what ``tasks.json`` ended up holding.  The check itself is a
private implementation detail; the behaviour it produces is not — and
a test that pins a private function's return value pins nothing the
executor or the operator can rely on.

TDD spec
--------
1. ``test_exact_file_passes``
2. ``test_directory_scope_covers_files_below_it``
3. ``test_glob_scope_covers_matching_files``
4. ``test_file_outside_scope_is_a_violation``
5. ``test_missing_scope_key_is_a_violation``
6. ``test_unknown_scope_key_is_a_violation``
7. ``test_empty_files_list_passes``
8. ``test_sentinel_is_not_a_scope_violation``
9. ``test_sentinel_does_not_hide_an_out_of_scope_file``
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


#: The framework's marker for "this task names no file".  It is not a
#: path — it names no file on disk, so there is nothing for a scope to
#: cover.
SENTINEL = "__UNKNOWN_MODIFICATIONS__"

#: The requirement every fixture list carries.  It names no
#: user-facing surface, so the end-to-end task gate — which asks for a
#: Playwright task when a plan touches a UI, an API or a data source —
#: does not apply to these lists and cannot colour what they show.
REQUIREMENT = "调整停止流程的语义"

#: A file inside the scope map the fixtures use.
IN_SCOPE_FILE = "backend/routes/phases.py"

#: A file no scope in the fixtures covers.
OUT_OF_SCOPE_FILE = "backend/server.py"


class FakeCodingTool:
    """A coding tool that answers the estimate, the synthesis, the rewrite.

    The stages are told apart by the system instruction they go out
    with — the same constants the production code passes — so a stage
    that asked with the wrong instruction gets the wrong answer and
    fails the test rather than quietly passing.
    """

    def __init__(
        self,
        estimate_reply: Any,
        synthesis_reply: Any,
        rewrite_reply: Any = None,
    ):
        self.estimate_reply = estimate_reply
        self.synthesis_reply = synthesis_reply
        self.rewrite_reply = rewrite_reply
        self.calls: List[Dict[str, Any]] = []

    def query(self, *args, **kwargs) -> str:  # pragma: no cover — unused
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
        # A *copy* every time: the pipeline edits the reply in place, so
        # handing back the same object twice would let one stage's edits
        # land in the next stage's answer.
        return copy.deepcopy(reply)

    @property
    def stages(self) -> List[str]:
        """The stages that ran, in order."""
        return [call["stage"] for call in self.calls]

    @property
    def rewrite_prompts(self) -> List[str]:
        """The prompts of the rewrite calls, in order."""
        return [
            call["prompt"] for call in self.calls
            if call["stage"] == "rewrite"
        ]


@pytest.fixture
def plan_dir():
    """A fresh plan directory."""
    d = Path(tempfile.mkdtemp(prefix="ac-tasks-scope-validation-"))
    try:
        yield d
    finally:
        shutil.rmtree(d, ignore_errors=True)


@pytest.fixture(autouse=True)
def _stub_preflight(monkeypatch):
    """The preflight gate is a second conversation of its own.

    This module is about the scope check; the preflight reviewer is
    stubbed so the tests do not depend on a PRD that the fixture plan
    directory does not have.
    """
    monkeypatch.setattr(
        _tg.TasksGenerator, "_run_preflight_gate", lambda self: None,
    )


def _scopes(*scopes: Any) -> Dict[str, Any]:
    """The estimate reply: a scope map, in the shape R2.1 produces."""
    return {
        "scopes": [
            {"scope_key": key, "files": list(files)}
            for key, files in scopes
        ],
    }


def _task(
    task_id: str = "1",
    scope_key: Optional[str] = "T1",
    files: Optional[List[str]] = None,
) -> Dict[str, Any]:
    """One task, in the shape the generator emits."""
    task: Dict[str, Any] = {
        "id": task_id,
        "title": "调整停止流程的实现",
        "description": "按估计的文件范围实现停止流程的调整",
        "files_to_modify": list(files or []),
        "depends_on": [],
        "test_command": "pytest backend/tests/unit",
    }
    if scope_key is not None:
        task["scope_key"] = scope_key
    return task


def _task_list(*tasks: Dict[str, Any]) -> Dict[str, Any]:
    """A task list, in the shape the generator emits."""
    return {"requirement": REQUIREMENT, "tasks": list(tasks)}


def _generator(tool: FakeCodingTool, plan_dir: Path) -> "_tg.TasksGenerator":
    return _tg.TasksGenerator(
        coding_tool=tool,
        plan_dir=plan_dir,
        self_review_enabled=False,
        import_mode=False,
    )


def _written(plan_dir: Path) -> Dict[str, Any]:
    """What the generator left on disk."""
    return json.loads((plan_dir / "tasks.json").read_text(encoding="utf-8"))


def _written_files(plan_dir: Path) -> List[str]:
    """Every file the written list declares."""
    return [
        path
        for task in (_written(plan_dir).get("tasks") or [])
        if isinstance(task, dict)
        for path in (task.get("files_to_modify") or [])
    ]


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
# 1. A list that stays inside its scope map costs nothing.
# ---------------------------------------------------------------------------

def test_exact_file_passes(plan_dir):
    """A scope naming the file itself covers it."""
    tool = FakeCodingTool(
        _scopes(("T1", [IN_SCOPE_FILE])),
        _task_list(_task(files=[IN_SCOPE_FILE])),
        rewrite_reply=_task_list(_task(files=[IN_SCOPE_FILE])),
    )
    gen = _generator(tool, plan_dir)

    gen.generate()

    assert tool.stages == ["estimate", "synthesis"], (
        "a list that stays inside its scope must not cost a rewrite; got: "
        f"{tool.stages}"
    )
    assert _written_files(plan_dir) == [IN_SCOPE_FILE], (
        "the list must reach disk as it is; got: "
        f"{_written_files(plan_dir)}"
    )


def test_directory_scope_covers_files_below_it(plan_dir):
    """A directory in the scope covers every file under it."""
    tool = FakeCodingTool(
        _scopes(("T1", ["backend/routes/"])),
        _task_list(_task(files=[IN_SCOPE_FILE])),
        rewrite_reply=_task_list(_task(files=[IN_SCOPE_FILE])),
    )
    gen = _generator(tool, plan_dir)

    gen.generate()

    assert tool.stages == ["estimate", "synthesis"], (
        "a file under a directory the scope names must not cost a "
        f"rewrite; got: {tool.stages}"
    )
    assert _written_files(plan_dir) == [IN_SCOPE_FILE], (
        "the list must reach disk as it is; got: "
        f"{_written_files(plan_dir)}"
    )


def test_glob_scope_covers_matching_files(plan_dir):
    """A wildcard in the scope covers the files it matches."""
    matched = "backend/tests/unit/test_foo.py"
    tool = FakeCodingTool(
        _scopes(("T1", ["backend/tests/unit/test_*.py"])),
        _task_list(_task(files=[matched])),
        rewrite_reply=_task_list(_task(files=[matched])),
    )
    gen = _generator(tool, plan_dir)

    gen.generate()

    assert tool.stages == ["estimate", "synthesis"], (
        "a file a wildcard in the scope matches must not cost a rewrite; "
        f"got: {tool.stages}"
    )
    assert _written_files(plan_dir) == [matched], (
        "the list must reach disk as it is; got: "
        f"{_written_files(plan_dir)}"
    )


# ---------------------------------------------------------------------------
# 2. A list that reaches outside the map buys exactly one rewrite.
# ---------------------------------------------------------------------------

def test_file_outside_scope_is_a_violation(plan_dir):
    """A file no scope covers is a violation, and it is named.

    The violation costs one rewrite — one, not a loop — and the rewrite
    prompt names the task and the path that went out of bounds: the
    model can only bring the list back inside the map if it is shown
    what left it.
    """
    tool = FakeCodingTool(
        _scopes(("T1", ["backend/routes/"])),
        _task_list(_task(task_id="7", files=[OUT_OF_SCOPE_FILE])),
        rewrite_reply=_task_list(_task(task_id="7", files=[IN_SCOPE_FILE])),
    )
    gen = _generator(tool, plan_dir)

    gen.generate()

    assert tool.stages == ["estimate", "synthesis", "rewrite"], (
        "a violation must cost exactly one extra call — the rewrite; got: "
        f"{tool.stages}"
    )
    assert tool.stages.count("rewrite") == 1, (
        f"the rewrite happens once, not in a loop; got: {tool.stages}"
    )

    naming = _lines_naming(tool.rewrite_prompts[0], "7", OUT_OF_SCOPE_FILE)
    assert naming, (
        "the rewrite prompt must name the task and the path that went out "
        "of bounds — the model cannot fix what it is not shown; got: "
        f"{tool.rewrite_prompts[0]!r}"
    )

    assert OUT_OF_SCOPE_FILE not in _written_files(plan_dir), (
        "the out-of-scope file must not survive into the written list; "
        f"got: {_written_files(plan_dir)}"
    )


def test_missing_scope_key_is_a_violation(plan_dir):
    """A task that names no scope is a violation.

    A task that names no scope has claimed no boundary, so there is
    nothing to judge it against — which is a violation in its own
    right, and the rewrite prompt has to say so: the model cannot
    guess which of the two mistakes it made.
    """
    tool = FakeCodingTool(
        _scopes(("T1", ["backend/routes/"])),
        _task_list(_task(task_id="3", scope_key=None,
                         files=[IN_SCOPE_FILE])),
        rewrite_reply=_task_list(_task(task_id="3", files=[IN_SCOPE_FILE])),
    )
    gen = _generator(tool, plan_dir)

    gen.generate()

    assert tool.stages == ["estimate", "synthesis", "rewrite"], (
        "a task that names no scope must cost exactly one rewrite; got: "
        f"{tool.stages}"
    )
    assert tool.stages.count("rewrite") == 1, (
        f"the rewrite happens once, not in a loop; got: {tool.stages}"
    )

    naming = _lines_naming(
        tool.rewrite_prompts[0], "3", "missing scope_key",
    )
    assert naming, (
        "the rewrite prompt must name the task that named no scope, and "
        "say that the scope key is missing; got: "
        f"{tool.rewrite_prompts[0]!r}"
    )


def test_unknown_scope_key_is_a_violation(plan_dir):
    """A task that names a scope the map does not have is a violation.

    A scope key nobody estimated names a boundary that does not exist,
    so the task has claimed nothing — and the rewrite prompt has to
    name the key that does not exist, so the model can re-hang the task
    on one that does.
    """
    tool = FakeCodingTool(
        _scopes(("T1", ["backend/routes/"])),
        _task_list(_task(task_id="4", scope_key="T9",
                         files=[IN_SCOPE_FILE])),
        rewrite_reply=_task_list(_task(task_id="4", files=[IN_SCOPE_FILE])),
    )
    gen = _generator(tool, plan_dir)

    gen.generate()

    assert tool.stages == ["estimate", "synthesis", "rewrite"], (
        "a task that names an unknown scope must cost exactly one "
        f"rewrite; got: {tool.stages}"
    )
    assert tool.stages.count("rewrite") == 1, (
        f"the rewrite happens once, not in a loop; got: {tool.stages}"
    )

    naming = _lines_naming(
        tool.rewrite_prompts[0], "4", "unknown scope_key",
    )
    assert naming, (
        "the rewrite prompt must name the task whose scope key is "
        "unknown, and say the key is unknown; got: "
        f"{tool.rewrite_prompts[0]!r}"
    )


# ---------------------------------------------------------------------------
# 3. A task that names no file is not a violation.
# ---------------------------------------------------------------------------

def test_empty_files_list_passes(plan_dir):
    """A task that declares no files has nothing to be out of bounds.

    The backfill gives such a task the framework's marker, and the
    marker names no file — so the list is written as it is, without a
    rewrite and without a scope violation.
    """
    tool = FakeCodingTool(
        _scopes(("T1", ["backend/routes/"])),
        _task_list(_task(files=[])),
        rewrite_reply=_task_list(_task(files=[])),
    )
    gen = _generator(tool, plan_dir)

    gen.generate()

    assert tool.stages == ["estimate", "synthesis"], (
        "a task that names no file must not cost a rewrite; got: "
        f"{tool.stages}"
    )
    assert _written_files(plan_dir) == [SENTINEL], (
        "a task that named no file is written with the framework's "
        f"marker; got: {_written_files(plan_dir)}"
    )


# ---------------------------------------------------------------------------
# 4. The framework's own marker is not a path.
# ---------------------------------------------------------------------------

def test_sentinel_is_not_a_scope_violation(plan_dir):
    """``__UNKNOWN_MODIFICATIONS__`` names no file, so no scope covers it.

    The marker is the framework's way of saying "this task names no
    file".  It is not a path on disk, so there is nothing for a scope
    to cover — judging it as one would turn every plan with an unnamed
    file into a scope violation.
    """
    tool = FakeCodingTool(
        _scopes(("T1", ["backend/routes/"])),
        _task_list(_task(files=[SENTINEL])),
        rewrite_reply=_task_list(_task(files=[SENTINEL])),
    )
    gen = _generator(tool, plan_dir)

    gen.generate()

    assert tool.stages == ["estimate", "synthesis"], (
        "the marker must not cost a rewrite; got: " f"{tool.stages}"
    )
    assert _written_files(plan_dir) == [SENTINEL], (
        "the marker is what the list is written with; got: "
        f"{_written_files(plan_dir)}"
    )


def test_sentinel_does_not_hide_an_out_of_scope_file(plan_dir):
    """Exempting the marker must not exempt the real path beside it.

    The exemption is for the marker alone.  A task that carries the
    marker *and* a file no scope covers has still reached outside its
    scope, and the file — not the marker — is what the violation names.
    """
    tool = FakeCodingTool(
        _scopes(("T1", ["backend/routes/"])),
        _task_list(_task(files=[SENTINEL, OUT_OF_SCOPE_FILE])),
        rewrite_reply=_task_list(_task(files=[SENTINEL])),
    )
    gen = _generator(tool, plan_dir)

    gen.generate()

    assert tool.stages == ["estimate", "synthesis", "rewrite"], (
        "the real path beside the marker must still cost one rewrite; "
        f"got: {tool.stages}"
    )
    assert tool.stages.count("rewrite") == 1, (
        f"the rewrite happens once, not in a loop; got: {tool.stages}"
    )

    naming = _lines_naming(
        tool.rewrite_prompts[0], "1", OUT_OF_SCOPE_FILE,
    )
    assert naming, (
        "the rewrite prompt must name the real path, not the marker; got: "
        f"{tool.rewrite_prompts[0]!r}"
    )
    for line in naming:
        assert SENTINEL not in line, (
            "the marker names no file — it must not be what the violation "
            f"names; got: {line!r}"
        )

    assert OUT_OF_SCOPE_FILE not in _written_files(plan_dir), (
        "the out-of-scope file must not survive into the written list; "
        f"got: {_written_files(plan_dir)}"
    )
