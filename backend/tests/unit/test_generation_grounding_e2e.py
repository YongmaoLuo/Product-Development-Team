"""End-to-end acceptance for the generation-grounding work.

Three changes were landed by the tasks before this one, and this file
is their acceptance — driven the way an operator drives them: a JSON
body posted to the real FastAPI route, and the artefacts the route
leaves on the plan's own directory read back afterwards.

1. **The checkout comes from the request** (R1.1).  The generation
   phases run before the plan is started, so the execution state has no
   ``project_dir`` yet and the agent's Read/Grep/Glob used to land in
   the plan's own directory — a directory that holds no source at all.
   ``POST /api/tasks/{plan_id}/generate`` now takes ``project_dir`` in
   the body, and that is the tree the coding tool is rooted in.

2. **The generation records what it did** (R1.4 / R2.1 / R2.4).  Two
   artefacts, both on the plan's directory: ``tasks.json`` carries the
   verdict of the scope estimate (``scope_estimate="ok"``), and
   ``repo_fact_report.json`` carries the repository references the
   final task list cites.  A reader can therefore tell whether the
   ground was established — an estimate that failed says so instead of
   pretending it happened.

3. **A derived repair command is held to the RED probe** (R3.1).  A
   command that comes from ``verification_plan.json`` was written
   *before* the repair, so it may already be green on the tree the
   repair is judged against — and a green criterion cannot tell a
   correct fix from no change at all.  Such a command is discarded, and
   the resolution ends at ``missing``.

No model is called anywhere in this file: the coding tool is replaced by
a scripted double, and the RED probe is replaced by an answer.  No
browser is involved either — none of the three changes is visible in
the UI, so the evidence is the artefacts on disk and the pytest output,
not a screenshot.

The three tests below are independent: each sets up the world it needs
and asserts one of the three contracts.
"""

from __future__ import annotations

import json
import sys
from pathlib import Path
from typing import Any, Dict, List, Tuple

import pytest
from fastapi.testclient import TestClient

_BACKEND_DIR = Path(__file__).resolve().parents[2]
if str(_BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(_BACKEND_DIR))

# ``server`` first: it seeds ``sys.modules`` and imports the route
# modules itself, so the other order would re-enter a half-initialised
# module.
import server  # noqa: E402
import repair_generator as rg  # noqa: E402
from routes import phases  # noqa: E402
from tasks_generator import SCOPE_ESTIMATE_SYSTEM_INSTRUCTION  # noqa: E402
from verification.verification_report_reader import (  # noqa: E402
    extract_vp_test_commands,
)


client = TestClient(server.app)


#: The plan the requests are addressed to.
PLAN_ID = "P-1"

#: The scope map the model answers the estimate request with.  One
#: scope, one file — coarse, which is what the estimate asks for.
SCOPE_REPLY: Dict[str, Any] = {
    "scopes": [{"scope_key": "S1", "files": ["backend/helper.py"]}],
}

#: A pytest marker the fake repository does **not** register.  The task
#: list cites it on purpose: a report that says "nothing was found"
#: would be indistinguishable from a report written by a checker that
#: never looked at the repository, so the acceptance needs a reference
#: that is *wrong* and must be reported.
UNREGISTERED_MARKER = "pytest.mark.nightly_cloud"

#: The task list the model answers the synthesis request with.  It is
#: inside the scope map above (``scope_key`` + ``files_to_modify``),
#: which is what the scope containment check demands of a list written
#: under an estimate.
TASK_REPLY: Dict[str, Any] = {
    "requirement": "add a helper that returns one",
    "tasks": [
        {
            "id": "T1",
            "scope_key": "S1",
            "title": "add the helper",
            "description": (
                "## 目标\n"
                f"给这个用例加上 {UNREGISTERED_MARKER} 标记"
            ),
            "files_to_modify": ["backend/helper.py"],
            # ``pytest`` is named through ``sys.executable`` — the
            # interpreter that has it — rather than through the bare
            # ``pytest`` on PATH: the generation-time environment probe
            # runs this command for real, in the executor's environment,
            # where that bare binary does not exist.  The relative path
            # the command names is the one the fake repository below
            # answers to, and the fact checker still reads it as a
            # repository reference.
            "test_command": (
                f"{sys.executable} -m pytest -q backend/tests/test_helper.py"
            ),
        },
    ],
}

#: The case that failed the verification round, and the derived command
#: that selects it.  The command comes from the plan, so it is the one
#: shape the RED probe has to judge.  It names its interpreter the same
#: way the generated list does: a plan whose command is a bare
#: ``pytest`` is refused by the generation-time probe before the repair
#: round ever sees it, so a command that reaches the repair round is one
#: the executor's environment can actually run.
FAILED_CASE_ID = "backend/tests/test_helper.py::test_helper"
DERIVED_COMMAND = (
    f"{sys.executable} -m pytest backend/tests/test_helper.py::test_helper -q"
)


class _ScriptedCodingTool:
    """The coding tool the generation talks to — scripted, never a model.

    Two requests reach it: the scope estimate and the synthesis.  They
    are told apart by the system instruction each one carries — the
    estimate is sent the production constant
    :data:`SCOPE_ESTIMATE_SYSTEM_INSTRUCTION` and nothing else, while
    the synthesis is sent the task schema (which also mentions
    ``scope_key``, because the scope rules ride in the system prompt).

    ``query`` raises: a plain-text reply is what the self-review asks
    for, and the plan this file drives has that review switched off.
    A call to it means the pipeline grew a step, and the acceptance
    should fail loudly rather than quietly script around it.
    """

    def __init__(self) -> None:
        self.calls: List[Dict[str, Any]] = []

    def query_json(
        self,
        prompt: str = "",
        system_instruction: str = "",
        **kwargs: Any,
    ) -> Any:
        self.calls.append({
            "prompt": prompt,
            "system_instruction": system_instruction,
        })
        if system_instruction == SCOPE_ESTIMATE_SYSTEM_INSTRUCTION:
            return SCOPE_REPLY
        return TASK_REPLY

    def query(self, prompt: str = "", **kwargs: Any) -> str:
        raise AssertionError(
            "the generation must not ask for a plain-text reply: the "
            "self-review is switched off for this plan"
        )


class _StubTasksGenerator:
    """A generator that answers without a model.

    Used by the first test only, where the question is what the *route*
    hands the coding tool — not what the generator does with it.  The
    route calls three methods on the generator, and all three are
    answered here so the route runs to its end.
    """

    #: Every instance the route built, in order.
    built: List["_StubTasksGenerator"] = []

    def __init__(self, coding_tool: Any, plan_dir: Path, **kwargs: Any):
        self.coding_tool = coding_tool
        self.plan_dir = plan_dir
        self.kwargs = kwargs
        type(self).built.append(self)

    def generate(self, session: Any = None) -> Dict[str, Any]:
        return json.loads(json.dumps(TASK_REPLY))

    def validate_workspace(
        self,
        tasks_data: Dict[str, Any],
        search_dirs: Any = None,
        formal_repo_dir: Any = None,
    ) -> Dict[str, Any]:
        return tasks_data

    def harden_for_execution(self, tasks_data: Dict[str, Any]) -> Dict[str, Any]:
        return tasks_data


class _Probe:
    """A ``check_falsifiable`` double: one answer, and a record of the calls.

    The record matters.  A test that only checks the outcome cannot
    tell "the probe rejected the command" from "the probe was never
    asked and the command went away for some other reason" — and the
    second reading would pass a test whose subject is the probe.
    """

    def __init__(self, answer: Tuple[bool, str]) -> None:
        self.answer = answer
        self.calls: List[str] = []

    def __call__(self, command: str, **kwargs: Any) -> Tuple[bool, str]:
        self.calls.append(command)
        return self.answer


@pytest.fixture
def repo(tmp_path: Path) -> Path:
    """A checkout the generation can be pointed at.

    It carries the file the task list declares, the test file the task
    list's command names, and a ``pytest.ini`` whose ``markers``
    section registers one marker and deliberately not the one the task
    list cites — the marker registry is what the fact checker reads, so
    the report can only say "this marker is not registered" if the
    checker really read this file.
    """
    root = (tmp_path / "repo").resolve()
    (root / "backend" / "tests").mkdir(parents=True)
    (root / "backend" / "helper.py").write_text(
        "def helper():\n    return 1\n", encoding="utf-8",
    )
    (root / "backend" / "tests" / "test_helper.py").write_text(
        "def test_helper():\n    assert True\n", encoding="utf-8",
    )
    (root / "pytest.ini").write_text(
        "[pytest]\nmarkers =\n    unit: Pure unit tests.\n", encoding="utf-8",
    )
    return root


@pytest.fixture
def plan_dir() -> Path:
    """The plan's own directory, with the documents the route reads.

    The plan declares **no** workspace.  That is the situation the
    change is about: the generation phases run before the plan is
    started, so nothing else names a checkout yet — the execution state
    has no ``project_dir``, and the plan's own documents name none
    either.  A plan that declared one would make this test
    indistinguishable from the fallback, because the declared tree and
    the requested tree would then be the same answer.

    ``plan_state.json`` switches the two gates that would otherwise ask
    a model for something (the cross-document preflight and the
    self-review).  Both are production switches, not test-only ones: the
    plan says "do not run these", and the pipeline obeys.
    """
    directory = server.PLANS_DIR / PLAN_ID
    directory.mkdir(parents=True, exist_ok=True)
    (directory / "prd.json").write_text(
        json.dumps({
            "title": "plan under test",
            "requirement": "add a helper that returns one",
        }),
        encoding="utf-8",
    )
    (directory / "plan_state.json").write_text(
        json.dumps({
            "flags": {
                "preflight_enabled": False,
                "self_review_enabled": False,
            },
        }),
        encoding="utf-8",
    )
    return directory


@pytest.fixture
def no_pipeline_subprocess(monkeypatch: pytest.MonkeyPatch) -> None:
    """Keep the *generation* pipeline from running a real command.

    The generation's own RED probe executes the task list's commands;
    in this repository that would mean a nested pytest run.  The
    switch is the production one.

    It is requested by the two generation tests only, and not made
    automatic: the repair segment reads the same variable to decide
    whether to run its probe at all, and the third test is *about*
    that probe — a switch left on there would answer the question
    without asking it.
    """
    monkeypatch.setenv("PDT_DISABLE_FALSIFIABILITY_PROBE", "1")


# ---------------------------------------------------------------------------
# 1. The request's checkout reaches the coding tool.
# ---------------------------------------------------------------------------

def test_the_generate_request_project_dir_reaches_the_coding_tool(
    monkeypatch: pytest.MonkeyPatch, plan_dir: Path, repo: Path,
    no_pipeline_subprocess: None,
) -> None:
    """``project_dir`` in the body is the tree the tool is rooted in.

    The generation phases run before the plan is started, so nothing
    else names a checkout at this point: without the body the tool
    falls back to the plan's own directory, and the agent reads a
    directory that holds no source.  The route is asked here, over HTTP,
    with a body — the way an operator asks.
    """
    recorded: Dict[str, Any] = {}

    def _fake_create_coding_tool(**kwargs: Any) -> Any:
        recorded["cwd"] = kwargs.get("cwd")
        recorded["scene"] = kwargs.get("scene")
        return _ScriptedCodingTool()

    monkeypatch.setattr(server, "create_coding_tool", _fake_create_coding_tool)
    monkeypatch.setattr(phases, "TasksGenerator", _StubTasksGenerator)
    _StubTasksGenerator.built.clear()

    response = client.post(
        f"/api/tasks/{PLAN_ID}/generate",
        json={"project_dir": str(repo)},
    )

    assert response.status_code == 200, response.text
    assert recorded["cwd"] == str(repo), (
        "the checkout named in the request body must be the tree the "
        f"coding tool runs in; got {recorded['cwd']!r}"
    )
    assert recorded["scene"] == "tasks_generation"
    # The same checkout is the one the repository facts are checked
    # against — the generation's ground and the tool's root are one
    # tree, not two.
    assert _StubTasksGenerator.built, "the route must build a generator"
    assert _StubTasksGenerator.built[0].kwargs["repo_root"] == repo


# ---------------------------------------------------------------------------
# 2. The chain records the scope estimate and the repository facts.
# ---------------------------------------------------------------------------

def test_the_full_generation_chain_records_scope_and_fact_report(
    monkeypatch: pytest.MonkeyPatch, plan_dir: Path, repo: Path,
    no_pipeline_subprocess: None,
) -> None:
    """Estimate, synthesis, validation — and both artefacts on disk.

    The point of this test is the *chain*: the estimate is asked
    first, the task list is written under it, and the list's
    repository references are checked against the checkout before the
    plan's artefacts are written.  Each of the three leaves a trace:

    * ``tasks.json`` carries ``scope_estimate="ok"`` — the list was
      written under an estimate, and a reader can tell that;
    * ``repo_fact_report.json`` exists and carries the tasks key, and
      it names the marker the checker could not resolve — a report that
      said "nothing found" would be indistinguishable from a checker
      that never looked.
    """
    tool = _ScriptedCodingTool()
    monkeypatch.setattr(
        server, "create_coding_tool", lambda **kwargs: tool,
    )

    response = client.post(
        f"/api/tasks/{PLAN_ID}/generate",
        json={"project_dir": str(repo)},
    )

    assert response.status_code == 200, response.text

    # The estimate was asked before the synthesis — one conversation,
    # the scope map first.
    assert len(tool.calls) == 2, (
        f"the chain asks exactly two questions; got {len(tool.calls)}"
    )
    assert tool.calls[0]["system_instruction"] == (
        SCOPE_ESTIMATE_SYSTEM_INSTRUCTION
    ), "the first question must be the scope estimate"
    assert tool.calls[1]["system_instruction"] != (
        SCOPE_ESTIMATE_SYSTEM_INSTRUCTION
    ), "the second question must be the task list"

    tasks_on_disk = json.loads(
        (plan_dir / "tasks.json").read_text(encoding="utf-8")
    )
    assert tasks_on_disk["scope_estimate"] == "ok", (
        "the list was written under a scope estimate and must say so; "
        f"got {tasks_on_disk.get('scope_estimate')!r}"
    )

    report_path = plan_dir / "repo_fact_report.json"
    assert report_path.exists(), (
        f"{report_path} was not written by the generation"
    )
    report = json.loads(report_path.read_text(encoding="utf-8"))
    assert "tasks" in report, (
        f"the report must carry a 'tasks' key; got: {sorted(report)}"
    )
    tasks_report = report["tasks"]
    assert tasks_report["skipped"] is False, (
        f"the checkout was named, so the check must not be skipped; "
        f"got: {tasks_report}"
    )
    assert tasks_report["findings_count"] == 1, (
        f"the unregistered marker must be reported; got: {tasks_report}"
    )
    assert tasks_report["findings"][0]["reference"] == UNREGISTERED_MARKER
    assert tasks_report["findings"][0]["kind"] == "pytest_marker"


# ---------------------------------------------------------------------------
# 3. A vacuous derived repair command is discarded.
# ---------------------------------------------------------------------------

def test_a_vacuous_derived_repair_command_is_discarded_end_to_end(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    """A command from the plan that is already green cannot judge a repair.

    The command is read out of a real ``verification_plan.json`` by the
    production reader, so the derivation is the one the repair round
    actually performs.  The probe answers "it already exits 0 before
    the work is done", and the command is dropped: a rejection is not
    a third outcome, it reads as "this source had nothing to offer",
    so the resolution ends at ``missing`` and the assembler's own
    labelling takes over.
    """
    plan = (tmp_path / "plans" / PLAN_ID).resolve()
    plan.mkdir(parents=True, exist_ok=True)
    (plan / "verification_plan.json").write_text(
        json.dumps({
            "verification_points": [
                {
                    "id": "VP-007",
                    "name": "the helper returns one",
                    "test_command": DERIVED_COMMAND,
                },
            ],
        }),
        encoding="utf-8",
    )
    checkout = (tmp_path / "project").resolve()
    checkout.mkdir(parents=True, exist_ok=True)

    # The plan's own reader — the same one the repair round uses.
    derived = extract_vp_test_commands(plan / "verification_plan.json")
    assert derived == {"VP-007": DERIVED_COMMAND}, (
        f"the plan's command must be read from the plan; got {derived!r}"
    )

    # The round's own output: the case that failed, and the evidence
    # the resolver reads the case ids out of.
    failed_vps = [{
        "id": "VP-007",
        "test_command": DERIVED_COMMAND,
        "actual_result": "AssertionError: assert 1 == 2",
        "evidence": f"stdout:\nFAILED {FAILED_CASE_ID} - AssertionError\n",
    }]
    evidence_items = rg._evidence_items_from_failed_vps(failed_vps)

    probe = _Probe((False, "already exits 0 before the work is done"))
    monkeypatch.setattr(rg, "check_falsifiable", probe)
    # The kill switch that keeps the generation pipeline from running
    # real subprocesses also tells the repair segment to skip its probe
    # altogether — the question this test asks would then be answered
    # without asking it.  The probe is replaced by an answer above, so
    # no command is executed either way.
    monkeypatch.delenv(
        rg.RepairTaskGenerator.FALSIFIABILITY_PROBE_ENV, raising=False,
    )

    generator = rg.RepairTaskGenerator(
        coding_tool=object(),
        plan_dir=plan,
        project_dir=checkout,
    )

    command, source = generator._resolve_repair_test_command(
        {"vp_id": "VP-007"}, evidence_items,
    )

    assert probe.calls == [DERIVED_COMMAND], (
        "the derived command must be probed; got "
        f"{probe.calls!r}"
    )
    assert (command, source) == ("", "missing"), (
        "a vacuous derived command is discarded, and the resolution "
        f"ends at 'missing'; got {(command, source)!r}"
    )
