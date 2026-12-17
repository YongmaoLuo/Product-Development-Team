"""The two-stage generation's call order, pinned (R2.1).

Background
----------
Task generation is **two stages**: the model is first asked which files
the work will touch, and the task list is written under that answer.
The two stages are one conversation, so the upstream material is read
once instead of twice.

What this pins
--------------
1. **The estimate comes first, and it opens the session.**  The task
   list is written *under* the estimate, so the estimate has to be
   asked before it; and because the two stages share one conversation,
   the estimate is the call that CREATES that conversation.
2. **The synthesis still carries the ``files_to_modify`` contract.**
   The estimate is a different question with a different system prompt,
   so a test that reads "the first system prompt" is now reading the
   estimate's -- and finds no task-list contract there.  The contract
   has to be looked up by content.
3. **Every call after the first re-opens the session the first one
   created**, under the same id: one conversation for the whole
   generation, not one per stage.

Asserted at the argv
---------------------
``--session-id`` vs ``--resume`` is decided inside ``coding_tool.py``,
so a test that only checked "a handle was passed down" would pass on
code that reuses nothing.  Every assertion here reads the real spawn,
through the real launcher.

Scope
-----
The preflight gate and the self-review's own LLM call are stubbed out:
this file is about the order the stages run in, and neither is part of
it.  The self-review's *position* is still recorded, so "estimate, then
synthesis, then the review" can be pinned without pinning the review's
internals.
"""

import json
import os
import sys
from pathlib import Path
from typing import Any, Dict, List
from unittest.mock import MagicMock

import pytest

BACKEND_DIR = Path(__file__).resolve().parents[2] \
    if not os.environ.get("PDT_DEV_REPO") \
    else Path(os.environ["PDT_DEV_REPO"]) / "backend"
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))


import coding_tool as ct  # noqa: E402
import tasks_generator as _tg  # noqa: E402
from coding_tool import ClaudeCodingTool  # noqa: E402


#: The endpoint these dispatches are pinned to.  The provider layer
#: fails closed on a call with no endpoint of its own, and the mocked
#: ``Popen`` is what answers.
_TEST_BASE_URL = "https://test.invalid/anthropic"
_TEST_AUTH_TOKEN = "test-token"

#: The checkout these dispatches run in.  A coding tool cannot be born
#: without one, and a root that is not named runs the child in the
#: backend server's own directory instead.
_REPO_ROOT = Path(__file__).resolve().parents[3]


#: The estimate's answer: one scope, one file.  The map only has to be
#: *usable* for the pin to hold -- the contract under test is the call
#: order, not the map.
SCOPES: Dict[str, Any] = {
    "scopes": [{"scope_key": "T1", "files": ["backend/app.py"]}],
}

#: The task list the synthesis answers with.  It names the scope it
#: belongs to and stays inside it, so the list the synthesis produced
#: is one the scope contract accepts: the pin is about the order the
#: stages ran in, not about a list that reached outside its boundary.
TASKS: Dict[str, Any] = {
    "requirement": "call order pin",
    "tasks": [
        {
            "id": "1",
            "title": "写接口",
            "description": "支持新增",
            "scope_key": "T1",
            "files_to_modify": ["backend/app.py"],
            "test_command": "echo ok",
        },
    ],
}

#: The ask that identifies the synthesis.  The estimate's prompt asks
#: for a scope map and says nothing about a task plan, so the marker
#: tells the two stages apart without relying on their position.
_SYNTHESIS_MARKER = "emit a valid JSON task plan"


# ---------------------------------------------------------------------------
# argv capture -- the real spawn, no subprocess
# ---------------------------------------------------------------------------


class _ArgvRecorder:
    """Stands in for ``subprocess.Popen`` and records each ``claude`` argv.

    The prompt reaches the CLI on stdin rather than in argv, so stdin is
    captured too: the record carries what was asked as well as how it
    was asked.
    """

    def __init__(self, reply_for):
        self.calls: List[Dict[str, Any]] = []
        self._prompt_chunks: List[List[str]] = []
        self._reply_for = reply_for

    @staticmethod
    def _flag_value(cmd, flag):
        return cmd[cmd.index(flag) + 1] if flag in cmd else None

    def popen(self, cmd, *args, **kwargs):
        cmd = list(cmd)
        call = {
            "cmd": cmd,
            "system_instruction": self._flag_value(
                cmd, "--append-system-prompt",
            ),
            "session_flag": (
                "--resume" if "--resume" in cmd
                else "--session-id" if "--session-id" in cmd
                else None
            ),
            "session_id": (
                self._flag_value(cmd, "--resume")
                or self._flag_value(cmd, "--session-id")
            ),
        }
        self.calls.append(call)
        chunks: List[str] = []
        self._prompt_chunks.append(chunks)
        proc = MagicMock()
        # A ``result`` event is what ends the read loop; the tool reads
        # the assistant text out of it.
        proc.stdout = iter([
            json.dumps({"type": "result", "result": self._reply_for(call)}) + "\n",
        ])
        proc.stdin = MagicMock()
        proc.stdin.write.side_effect = chunks.append
        proc.stderr = MagicMock()
        return proc

    def records(self) -> List[Dict[str, Any]]:
        """The recorded spawns, each with the prompt it carried."""
        out: List[Dict[str, Any]] = []
        for call, chunks in zip(self.calls, self._prompt_chunks):
            record = dict(call)
            record["prompt"] = "".join(chunks)
            out.append(record)
        return out


@pytest.fixture
def recorder(monkeypatch):
    """Install an argv recorder for the duration of one test."""
    def _install(reply_for):
        rec = _ArgvRecorder(reply_for)
        monkeypatch.setattr(ct.subprocess, "Popen", rec.popen)
        return rec
    return _install


def _reply_for(call: Dict[str, Any]) -> str:
    """Answer each stage with what that stage asked for.

    The two stages are told apart by their system prompt: the estimate
    asks for a scope map, the synthesis for a task list.
    """
    system = call["system_instruction"] or ""
    if _tg.SCOPE_ESTIMATE_SYSTEM_INSTRUCTION[:40] in system:
        return json.dumps(SCOPES, ensure_ascii=False)
    if _tg.TASKS_SYSTEM_PROMPT[:40] in system:
        return json.dumps(TASKS, ensure_ascii=False)
    return json.dumps({"tasks": TASKS["tasks"], "findings": []},
                      ensure_ascii=False)


# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------


@pytest.fixture
def plan_dir(tmp_path):
    """A minimal plan directory: the PRD the estimate points the model at."""
    pd = tmp_path / "plans" / "P-1"
    pd.mkdir(parents=True)
    (pd / "prd.md").write_text(
        "# PRD\nMinimal PRD for the call-order pin.\n", encoding="utf-8",
    )
    return pd


class _Run:
    """One ``generate()`` run, with everything the pin looks at."""

    def __init__(self, generator, recorder, self_reviews):
        self.generator = generator
        self.recorder = recorder
        #: How many dispatches had happened when each self-review ran.
        self.self_reviews = self_reviews
        self._records: List[Dict[str, Any]] = []

    def generate(self) -> "_Run":
        self.generator.generate()
        self._records = self.recorder.records()
        return self

    @property
    def records(self) -> List[Dict[str, Any]]:
        """The dispatches of the run, in order."""
        return self._records

    @property
    def estimate(self) -> List[int]:
        """The positions of the scope-estimate dispatches."""
        marker = _tg.SCOPE_ESTIMATE_SYSTEM_INSTRUCTION[:40]
        return [i for i, r in enumerate(self._records)
                if marker in (r["system_instruction"] or "")]

    @property
    def synthesis(self) -> List[int]:
        """The positions of the task-list dispatches.

        Found by the ask that identifies it rather than by position:
        the estimate now comes first, so "the first dispatch" is no
        longer the synthesis.
        """
        return [i for i, r in enumerate(self._records)
                if _SYNTHESIS_MARKER in r["prompt"]]


@pytest.fixture
def generation(plan_dir, recorder, monkeypatch):
    """A generator whose only dispatches are the two stages.

    The preflight gate reads the plan's own documents in its own
    conversation, and the self-review audits the list in another one --
    neither is the subject here, so both are stubbed out.  The
    self-review's *position* is kept, because "estimate, then
    synthesis, then the review" is the order the pin is about.
    """
    rec = recorder(_reply_for)
    tool = ClaudeCodingTool(
        cwd=_REPO_ROOT,
        base_url=_TEST_BASE_URL,
        auth_token=_TEST_AUTH_TOKEN,
    )
    tool.EMPTY_RESPONSE_RETRY_BACKOFF_SEC = 0.0
    tool.logger = MagicMock()
    gen = _tg.TasksGenerator(tool, plan_dir, self_review_enabled=True)

    monkeypatch.setattr(gen, "_run_preflight_gate", lambda: None)
    monkeypatch.setattr(gen, "_enforce_e2e_task_gate", lambda data: None)
    # The RED probe runs the plan's own test commands; a skipped report
    # keeps the pin to the two stages without running anything.
    monkeypatch.setattr(
        gen, "probe_falsifiability",
        lambda tasks, **kwargs: {
            "skipped": True, "vacuous": [], "unreachable": [],
        },
    )

    self_reviews: List[int] = []

    def _self_review(tasks_data, falsifiability=None, **kwargs):
        self_reviews.append(len(rec.calls))
        return None

    monkeypatch.setattr(gen, "_run_tasks_self_review", _self_review)
    return _Run(gen, rec, self_reviews)


# ---------------------------------------------------------------------------
# The pin
# ---------------------------------------------------------------------------


def test_the_estimation_call_opens_the_session_before_synthesis(generation):
    """The estimate is asked first, and it is the call that opens the session.

    The task list is written under the estimate, so the estimate has to
    be asked before it.  The two stages share one conversation, so the
    estimate -- the first thing said -- is the call that creates it.
    """
    run = generation.generate()
    records = run.records

    assert len(run.estimate) == 1, (
        f"expected one scope-estimate dispatch, got {len(run.estimate)}"
    )
    assert len(run.synthesis) == 1, (
        f"expected one task-synthesis dispatch, got {len(run.synthesis)}"
    )

    estimate_at = run.estimate[0]
    synthesis_at = run.synthesis[0]
    assert estimate_at < synthesis_at, (
        "the estimate is asked before the task list is written; the list "
        "is bounded by the estimate, so the other order asks for a bound "
        "the list was written before it existed"
    )
    assert estimate_at == 0, (
        "the estimate is the first thing the generation says"
    )
    assert records[estimate_at]["session_flag"] == "--session-id", (
        "the estimate opens the session; the synthesis and the review "
        "re-open it rather than each re-reading the upstream material"
    )


def test_the_synthesis_call_keeps_the_files_to_modify_contract(generation):
    """The synthesis still describes ``files_to_modify``.

    The two stages carry different system prompts, and only the
    synthesis's describes the task list.  A test that read "the first
    system prompt" would now be reading the estimate's and would find
    no contract there -- so the contract is looked up on the synthesis,
    and it is asserted in full: the field name, the empty-list
    boundary case and the relative-path rule.
    """
    run = generation.generate()
    assert len(run.synthesis) == 1, (
        f"expected one task-synthesis dispatch, got {len(run.synthesis)}"
    )

    system_prompt = run.records[run.synthesis[0]]["system_instruction"]
    assert "files_to_modify" in system_prompt, (
        "prompt template missing files_to_modify field name"
    )
    assert "[]" in system_prompt, (
        "prompt template missing empty-list boundary example"
    )
    assert "相对路径" in system_prompt or "relative" in system_prompt.lower(), (
        "prompt template missing relative-path requirement"
    )


def test_every_call_after_the_first_resumes_the_same_session(generation):
    """One conversation for the whole generation.

    The first call opens the session; every call after it re-opens that
    same one, under the same id.  A second session would make the
    synthesis read the upstream material again -- the cost the shared
    conversation exists to avoid.
    """
    run = generation.generate()
    records = run.records
    assert len(records) >= 2, (
        f"expected the estimate and the synthesis, got {len(records)}"
    )

    first, rest = records[0], records[1:]
    assert first["session_flag"] == "--session-id", (
        "the first dispatch creates the session"
    )
    assert all(r["session_flag"] == "--resume" for r in rest), (
        "every later dispatch re-opens the session the first one created"
    )
    assert len({r["session_id"] for r in records}) == 1, (
        "one session for the whole generate(), not one per stage"
    )


def test_the_self_review_runs_after_the_two_stages(generation):
    """Estimate, then synthesis, then the review.

    The review audits the list, so it cannot come before the list
    exists -- and it audits it in the conversation the two stages
    already opened.
    """
    run = generation.generate()

    assert len(run.synthesis) == 1
    assert run.self_reviews == [run.synthesis[0] + 1], (
        "the self-review runs once, right after the synthesis was "
        f"dispatched; got {run.self_reviews}"
    )
