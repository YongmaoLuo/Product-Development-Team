"""TDD tests for the tasks generator's scope-estimate stage (R2.1).

Background
----------
A generated task list declares ``files_to_modify`` — the files a task
may touch — and the executor treats that declaration as a hard
boundary: a write outside it is an ``undeclared_write`` failure that
costs a whole round.  But the list was produced in one shot, so the
declaration was invented at the same moment the work was described:
nothing had ever asked *which files* the work touches before the tasks
that touch them were written.

R2.1 splits the generation in two.  The first half asks the model for a
coarse scope map — "this piece of work touches these files" — and the
second half (the task list) is bounded by it.  This module covers the
first half only: the estimate request and its parser.

The contract
------------
* One request, one reply, parsed as ``{"scopes": [...]}``.
* The reply may be bare JSON or wrapped in a ```` ```json ```` fence.
* A reply that cannot be used — illegal JSON, no ``scopes`` key, an
  empty ``scopes`` list — yields ``None``.  ``None`` and ``[]`` are
  different answers: the first means "the estimate failed, the caller
  falls back to single-stage generation", the second would be a scope
  map that scopes nothing.
* The estimate stage writes nothing and touches no task.

TDD spec
--------
1. ``test_estimate_parses_a_bare_scopes_json``
2. ``test_estimate_parses_fenced_scopes_json``
3. ``test_invalid_json_returns_none``
4. ``test_empty_scopes_returns_none``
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


#: The reply a model gives when it answers the question directly.
BARE_REPLY = (
    '{"scopes": [{"scope_key": "T1", "files": ["backend/routes/"]}]}'
)

#: The same reply, wrapped in the fence models reach for when asked
#: for JSON.
FENCED_REPLY = (
    "```json\n"
    '{"scopes": [{"scope_key": "T1", "files": ["backend/routes/"]}]}\n'
    "```"
)

#: A reply cut off mid-object — illegal JSON.
INVALID_REPLY = '{"scopes": [{"scope_key": "T1", "files": ["backend/routes/"]]'

#: A well-formed reply that scopes nothing.
EMPTY_REPLY = '{"scopes": []}'

#: A well-formed reply that never carries a ``scopes`` key.
MISSING_SCOPES_REPLY = '{"notes": "no scopes in this one"}'

#: The scopes both good replies carry — what the caller must get back.
EXPECTED_SCOPES = [{"scope_key": "T1", "files": ["backend/routes/"]}]


class RecordingCodingTool:
    """A coding tool that answers the estimate request and records it.

    The reply is handed back verbatim — a string, the way a raw model
    reply looks — so the stage's own parsing is what is under test.
    """

    def __init__(self, reply: Any):
        self.reply = reply
        self.calls: List[Dict[str, Any]] = []

    def query(self, *args, **kwargs):  # pragma: no cover — unused
        return ""

    def query_json(self, *args, **kwargs) -> Any:
        self.calls.append(dict(kwargs))
        return self.reply


@pytest.fixture
def plan_dir():
    """A fresh plan directory."""
    d = Path(tempfile.mkdtemp(prefix="ac-tasks-scope-estimate-"))
    try:
        yield d
    finally:
        shutil.rmtree(d, ignore_errors=True)


def _generator(tool: RecordingCodingTool, plan_dir: Path) -> "_tg.TasksGenerator":
    """A generator whose only collaborator is the fake tool."""
    return _tg.TasksGenerator(
        coding_tool=tool,
        plan_dir=plan_dir,
        self_review_enabled=False,
    )


def test_estimate_parses_a_bare_scopes_json(plan_dir):
    tool = RecordingCodingTool(BARE_REPLY)
    gen = _generator(tool, plan_dir)

    scopes = gen._estimate_file_scopes(_tg.JsonSession())

    assert scopes == EXPECTED_SCOPES


def test_estimate_parses_fenced_scopes_json(plan_dir):
    tool = RecordingCodingTool(FENCED_REPLY)
    gen = _generator(tool, plan_dir)

    scopes = gen._estimate_file_scopes(_tg.JsonSession())

    assert scopes == EXPECTED_SCOPES


def test_invalid_json_returns_none(plan_dir):
    tool = RecordingCodingTool(INVALID_REPLY)
    gen = _generator(tool, plan_dir)

    assert gen._estimate_file_scopes(_tg.JsonSession()) is None


def test_empty_scopes_returns_none(plan_dir):
    tool = RecordingCodingTool(EMPTY_REPLY)
    gen = _generator(tool, plan_dir)

    assert gen._estimate_file_scopes(_tg.JsonSession()) is None


def test_missing_scopes_returns_none(plan_dir):
    """A reply without the ``scopes`` key is not a scope map."""
    tool = RecordingCodingTool(MISSING_SCOPES_REPLY)
    gen = _generator(tool, plan_dir)

    assert gen._estimate_file_scopes(_tg.JsonSession()) is None


def test_a_mapping_reply_is_accepted_too(plan_dir):
    """The real coding tool parses the reply and hands back a mapping.

    ``CodingTool.query_json`` returns the parsed object, so the stage
    has to read that shape as readily as the raw text.
    """
    tool = RecordingCodingTool(json.loads(BARE_REPLY))
    gen = _generator(tool, plan_dir)

    assert gen._estimate_file_scopes(_tg.JsonSession()) == EXPECTED_SCOPES


def test_estimate_asks_once_and_writes_nothing(plan_dir):
    """One request, and nothing on disk afterwards.

    The estimate is a question, not a step: it must not write a file,
    and it must not ask twice — a second ask is a second conversation
    with a model that already answered.
    """
    tool = RecordingCodingTool(BARE_REPLY)
    gen = _generator(tool, plan_dir)

    gen._estimate_file_scopes(_tg.JsonSession())

    assert len(tool.calls) == 1
    # The request asks for the shape the stage parses.
    assert "scopes" in tool.calls[0]["system_instruction"]
    assert "scopes" in tool.calls[0]["prompt"]
    # Nothing was written: the plan directory still holds no file.
    assert list(plan_dir.iterdir()) == []
