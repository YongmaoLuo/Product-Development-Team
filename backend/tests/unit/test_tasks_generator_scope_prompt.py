"""TDD tests for the scope constraint in the main task-generation prompt (R2.2).

Background
----------
R2.1 splits task generation in two: the model first estimates a coarse
file scope for each piece of work ("this work touches these files"),
and the task list that follows is supposed to stay inside that scope.
Without R2.2 the estimate is decoration — the second stage never sees
it, so the model declares ``files_to_modify`` freely and the executor
finds an ``undeclared_write`` for a file nobody ever scoped.

R2.2 puts the scopes into the prompt that produces the task list, on
both sides:

* the **user** prompt carries the scope map itself, as JSON, under a
  named heading;
* the **system** prompt carries the rules the task list must obey:
  every task names the scope it belongs to (``scope_key``), and its
  ``files_to_modify`` is a subset of that scope's files.

The contract
------------
* ``_build_plan_prompts(scopes=...)`` — the scopes reach the prompt.
* ``_build_plan_prompts()`` / ``scopes=None`` — the prompt is byte for
  byte the one this method has always sent.  A plan whose estimate
  failed must not silently get a *different* prompt: the fallback is
  "generate as before", not "generate under a different contract".
* The import lane (the fast lane) carries the scope map too.  It
  brings its own material, but the executor holds its task list to the
  same ``files_to_modify`` promise — a fast-lane plan whose declaration
  nobody could check is a plan whose out-of-scope writes reach the
  undeclared-write gate as failures no task could have prevented.  So
  ``_build_import_prompts(scopes=...)`` grows the same scope section
  and the same rules, and ``scopes=None`` stays byte for byte what it
  was.

TDD spec
--------
1. ``test_scope_block_is_in_the_user_prompt``
2. ``test_scope_key_rule_is_in_the_system_prompt``
3. ``test_without_scopes_the_prompt_is_unchanged``
4. ``test_the_import_prompt_carries_the_scope_map``
5. ``test_the_import_system_prompt_carries_the_scope_rules``
6. ``test_the_import_prompt_without_scopes_is_unchanged``
"""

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
from llm_prompts import append_json_output_contract  # noqa: E402


#: The scope map R2.1 produces, handed straight to the prompt builder.
SCOPES: List[Dict[str, Any]] = [
    {"scope_key": "T1", "files": ["backend/routes/"]},
]

#: The prompt a fresh plan got before the scope constraint existed,
#: frozen byte for byte.  "The prompt must not change when there are
#: no scopes" is only checkable against the old bytes — asserting the
#: absence of the new text would pass even if the prompt were rewritten
#: in some other way.
BASELINE_USER_PROMPT = (
    "\n\nRead the upstream docs in the order listed above and emit a valid JSON task plan."
    "\n\n仓库事实核验（CRITICAL）：\n"
    "【仓库事实核验义务】凡引用仓库事实（pytest 标记、文件路径、Python 版本、函数/行号），"
    "必须先用 Read/Grep 核实，并在文中标注 file:line；无法核实的不得写成事实（宁可不写）。"
    "文档写盘前会由确定性检查器复核这些引用，与仓库不符的引用会被判为 high 级问题并要求改写。"
)

#: The matching system prompt: the task prompt, the workspace clause
#: and the JSON output contract, in the order the builder puts them.
BASELINE_SYSTEM_PROMPT = append_json_output_contract(
    f"{_tg.TASKS_SYSTEM_PROMPT}\n\n{_tg.NO_WORKSPACE_PROMPT}"
)

#: The fast lane's own prompt bytes, frozen the same way.  The import
#: lane's user prompt is the import material's reference (absent when
#: there is no ``import.json`` on disk) followed by the import
#: instruction, and its system prompt is the import preamble, the task
#: schema, the workspace clause and the JSON output contract — in that
#: order.  A fast lane that grew or lost anything here would be a
#: fast lane answering to a different schema.
BASELINE_IMPORT_USER_PROMPT = _tg.IMPORT_MODE_USER_PROMPT.strip()

BASELINE_IMPORT_SYSTEM_PROMPT = append_json_output_contract(
    f"{_tg.IMPORT_MODE_SYSTEM_PREAMBLE}\n\n"
    f"{_tg.TASKS_SYSTEM_PROMPT}\n\n{_tg.NO_WORKSPACE_PROMPT}"
)


class _StubTool:
    """A coding tool that answers nothing — the prompt is built without
    any dispatch, so the collaborator only has to exist."""

    def query(self, *args, **kwargs):  # pragma: no cover — unused
        return ""

    def query_json(self, *args, **kwargs):  # pragma: no cover — unused
        return {}


@pytest.fixture
def plan_dir():
    """A fresh plan directory — no PRD, no review, no workspaces."""
    d = Path(tempfile.mkdtemp(prefix="ac-tasks-scope-prompt-"))
    try:
        yield d
    finally:
        shutil.rmtree(d, ignore_errors=True)


def _generator(plan_dir: Path, import_mode: bool = False) -> "_tg.TasksGenerator":
    return _tg.TasksGenerator(
        coding_tool=_StubTool(),
        plan_dir=plan_dir,
        self_review_enabled=False,
        import_mode=import_mode,
    )


def test_scope_block_is_in_the_user_prompt(plan_dir):
    """The scopes must reach the model as data, in the user prompt.

    The scope map is what the task list is measured against later
    (R2.3), so it has to be in the prompt in a form the model can read
    — a named section carrying the scopes as JSON.
    """
    generator = _generator(plan_dir)

    prompt, _system = generator._build_plan_prompts(scopes=SCOPES)

    assert "文件范围（CRITICAL）" in prompt, (
        "the scope map must arrive as its own named section, so the model "
        "reads it as a constraint and not as part of the numbered list"
    )
    assert json.dumps(
        {"scopes": SCOPES}, ensure_ascii=False, indent=2,
    ) in prompt, (
        "the scopes must reach the model as the JSON the estimate produced"
    )


def test_scope_key_rule_is_in_the_system_prompt(plan_dir):
    """The rules live in the system prompt: every task names its scope,
    and its files stay inside it."""
    generator = _generator(plan_dir)

    _prompt, system = generator._build_plan_prompts(scopes=SCOPES)

    assert "每个任务必须带 scope_key" in system, (
        "the task list must name the scope every task belongs to"
    )
    assert "子集" in system, (
        "the rule that bounds files_to_modify must be stated as a "
        "containment rule (a subset of the scope's files)"
    )


def test_without_scopes_the_prompt_is_unchanged(plan_dir):
    """No scopes → the prompt is byte for byte what it always was.

    The fallback when the estimate fails is "generate as before", so the
    no-scopes path must not grow a scope section, a scope rule, or any
    other difference.
    """
    generator = _generator(plan_dir)

    prompt, system = generator._build_plan_prompts(scopes=None)

    assert prompt == BASELINE_USER_PROMPT
    assert system == BASELINE_SYSTEM_PROMPT
    # The default call is the same door: passing None explicitly must
    # not differ from not passing anything at all.
    assert generator._build_plan_prompts() == (prompt, system)


def test_a_new_test_file_must_be_written_into_the_scope(plan_dir):
    """Adding a test file is allowed — the scope has to cover it.

    A scope that covers ``backend/tests/unit/`` lets the task claim a
    test file that does not exist yet; a scope that does not, does not.
    The difference is only expressible if the prompt says so.
    """
    generator = _generator(plan_dir)

    _prompt, system = generator._build_plan_prompts(scopes=SCOPES)

    assert "新增测试文件" in system, (
        "the prompt must say that a new test file is allowed"
    )
    assert "对应 scope" in system, (
        "the prompt must say that the new test file has to be written "
        "into the corresponding scope's files"
    )


def test_the_import_prompt_carries_the_scope_map(plan_dir):
    """The fast lane's task list is written under a scope map too.

    The import lane brings its own material, but the executor holds
    its task list to the same ``files_to_modify`` promise — so the
    scope map has to reach its prompt as well.  Without it the estimate
    is decoration in this lane exactly as it was in the generated one:
    the model declares ``files_to_modify`` freely and the executor
    finds an ``undeclared_write`` for a file nobody scoped.
    """
    generator = _generator(plan_dir, import_mode=True)

    prompt, _system = generator._build_import_prompts(scopes=SCOPES)

    assert "文件范围（CRITICAL）" in prompt, (
        "the scope map must arrive as its own named section, so the model "
        "reads it as a constraint and not as part of the import material"
    )
    assert json.dumps(
        {"scopes": SCOPES}, ensure_ascii=False, indent=2,
    ) in prompt, (
        "the scopes must reach the model as the JSON the estimate produced"
    )


def test_the_import_system_prompt_carries_the_scope_rules(plan_dir):
    """The same rules, on the same side, for the fast lane.

    The data travels in the user prompt; the contract travels in the
    system prompt.  The fast lane gets the same contract — every task
    names its scope, and its ``files_to_modify`` stays inside it — and
    the contract is added *before* the JSON output contract, which has
    to stay the last instruction.
    """
    generator = _generator(plan_dir, import_mode=True)

    _prompt, system = generator._build_import_prompts(scopes=SCOPES)

    assert _tg.SCOPE_CONSTRAINT_SYSTEM_PROMPT in system, (
        "the fast lane's task list is bound by the same scope rules as "
        "the generated lane's"
    )
    assert "每个任务必须带 scope_key" in system, (
        "the task list must name the scope every task belongs to"
    )
    assert "子集" in system, (
        "the rule that bounds files_to_modify must be stated as a "
        "containment rule (a subset of the scope's files)"
    )
    assert system.index(_tg.SCOPE_CONSTRAINT_SYSTEM_PROMPT) < system.index(
        "## 输出契约"
    ), (
        "the scope contract has to be added before the JSON output "
        "contract — that one has to stay the last instruction"
    )


def test_the_import_prompt_without_scopes_is_unchanged(plan_dir):
    """No scopes → the fast lane's prompt is byte for byte what it was.

    An import whose estimate failed falls back to generating as
    before, not to generating under a different contract.  The check is
    on the BYTES, not on the absence of the new text: a prompt
    rewritten in some other way would pass an absence check and fail
    this one.
    """
    generator = _generator(plan_dir, import_mode=True)

    prompt, system = generator._build_import_prompts()

    assert prompt == BASELINE_IMPORT_USER_PROMPT
    assert system == BASELINE_IMPORT_SYSTEM_PROMPT
    # The default call is the same door: passing None explicitly must
    # not differ from not passing anything at all.
    assert generator._build_import_prompts(scopes=None) == (prompt, system)
    assert generator._build_import_prompts() == (prompt, system)
    # An EMPTY scope map is the same absence: there is no scope to
    # write down, and a section that says "the scopes are: none" would
    # be a different contract, not an absent one.
    assert generator._build_import_prompts(scopes=[]) == (prompt, system)
