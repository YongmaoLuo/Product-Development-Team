"""TDD tests for the tasks generator's repository-fact wiring (R1.4).

Background
----------
A generated task list cites repository facts — a pytest marker, a file
with a line number — and nobody checked them.  A task that told the
executor to run ``pytest.mark.nightly_cloud`` (a marker the repository
does not register) or to edit ``backend/missing.py:12`` (a file that
does not exist) reached ``tasks.json`` unnoticed.

``backend.repo_fact_check`` (task 1) resolves exactly those references
against a real checkout.  This module wires it into the tasks
generation:

  1. ``TasksGenerator(..., repo_root=...)`` names the checkout the
     references are relative to.
  2. ``generate()`` runs the check on the **final** task list.
  3. Only ``description`` and the two command fields are read — the
     other fields carry no repository facts worth judging.
  4. The outcome is persisted to ``plan_dir/repo_fact_report.json``
     under the ``"tasks"`` key.

Boundaries
----------
* No usable repository root ⇒ no check, and the report records
  ``skipped_reason="no_repo_root"``.
* Findings never fail the generation: they are recorded in the report
  and in the execution log, and the task list is handed back as it is.
* The root is resolved in a fixed order: the constructor's argument,
  then the import request's ``project_dir``, then the plan's first
  declared workspace that exists on disk.

TDD spec
--------
1. ``test_task_descriptions_and_commands_are_checked``
2. ``test_repo_fact_report_is_written_for_tasks``
3. ``test_absent_repo_root_records_the_skip_reason``
"""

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


#: A pytest marker the fake repository does not register.
BAD_MARKER = "pytest.mark.nightly_cloud"

#: A citation to a file that does not exist in the fake repository.
BAD_REFERENCE = "backend/does_not_exist.py:12"

#: A citation that resolves inside the fake repository.
GOOD_REFERENCE = "backend/real.py:2"

#: A pytest.ini body registering one marker — the registry the checker
#: reads.  ``nightly_cloud`` is deliberately absent.
FAKE_PYTEST_INI = (
    "[pytest]\n"
    "markers =\n"
    "    unit: Pure unit tests.\n"
)


class MockCodingTool:
    """A coding tool that answers nothing — the check never calls one."""

    def query(self, *args, **kwargs):  # pragma: no cover — unused
        return ""

    def query_json(self, *args, **kwargs):  # pragma: no cover — unused
        return {}


def _task(
    description: str = "",
    command: str = "",
    commands: Optional[List[str]] = None,
    title: str = "a task",
) -> Dict[str, Any]:
    """One task in the shape the generator hands around."""
    task: Dict[str, Any] = {
        "id": "1",
        "title": title,
        "description": description,
        "status": "pending",
    }
    if command:
        task["test_command"] = command
    if commands is not None:
        task["test_commands"] = list(commands)
    return task


def _tasks_data(*tasks: Dict[str, Any]) -> Dict[str, Any]:
    return {"tasks": list(tasks)}


@pytest.fixture
def plan_dir():
    """A fresh plan directory."""
    d = Path(tempfile.mkdtemp(prefix="ac-tasks-repo-fact-"))
    try:
        yield d
    finally:
        shutil.rmtree(d, ignore_errors=True)


@pytest.fixture
def repo_root():
    """A fresh fake repository: one pytest.ini, one resolvable file."""
    d = Path(tempfile.mkdtemp(prefix="ac-tasks-repo-root-"))
    (d / "pytest.ini").write_text(FAKE_PYTEST_INI, encoding="utf-8")
    (d / "backend").mkdir()
    (d / "backend" / "real.py").write_text(
        "a = 1\nb = 2\nc = 3\n", encoding="utf-8"
    )
    try:
        yield d
    finally:
        shutil.rmtree(d, ignore_errors=True)


@pytest.fixture
def plans_dir(monkeypatch):
    """Redirect the plans root so the execution log stays in /tmp."""
    d = Path(tempfile.mkdtemp(prefix="ac-tasks-repo-fact-plans-"))
    monkeypatch.setenv("PDT_PLANS_DIR", str(d))
    try:
        yield d
    finally:
        shutil.rmtree(d, ignore_errors=True)


def _install_generation_stubs(monkeypatch, gen, tasks_data):
    """Make ``generate()`` run the pipeline's tail and nothing else.

    The LLM call, the preflight reviewer and the prompt builder are
    replaced; everything after them — the fact check and the report —
    is the production code under test.
    """
    monkeypatch.setattr(gen, "_run_preflight_gate", lambda: None)
    # The prompt builder now takes the scope estimate (``scopes``); the
    # stub accepts it and ignores it — this module is about the fact
    # check that follows, not about the prompt.
    monkeypatch.setattr(
        gen, "_build_plan_prompts", lambda *a, **k: ("prompt", "system")
    )
    monkeypatch.setattr(
        gen, "_generate_with_prompt", lambda *a, **k: tasks_data
    )


def _read_report(plan_dir: Path) -> Dict[str, Any]:
    report_path = plan_dir / "repo_fact_report.json"
    assert report_path.exists(), (
        f"{report_path} was not written by the tasks generation"
    )
    return json.loads(report_path.read_text(encoding="utf-8"))


# ---------------------------------------------------------------------------
# 1. The descriptions and the commands are checked.
# ---------------------------------------------------------------------------

def test_task_descriptions_and_commands_are_checked(plan_dir, repo_root):
    """A marker in the description and a path in the command are judged.

    Both are the references a task actually carries: the description
    tells the executor which marker to use, the command says which
    file to run.  Neither resolves ⇒ the check reports both.
    """
    gen = _tg.TasksGenerator(
        MockCodingTool(), plan_dir, repo_root=repo_root,
    )

    findings = gen._check_tasks_repo_facts(_tasks_data(
        _task(
            description="给这个用例加上 %s 标记" % BAD_MARKER,
            commands=["pytest %s -v" % BAD_REFERENCE],
        )
    ))

    kinds = {finding.kind for finding in findings}
    assert "pytest_marker" in kinds, (
        f"the unregistered marker must be reported; got: {findings}"
    )
    assert "path_reference" in kinds, (
        f"the unresolvable citation must be reported; got: {findings}"
    )

    marker = next(f for f in findings if f.kind == "pytest_marker")
    assert marker.reference == BAD_MARKER
    assert marker.severity == "high"

    reference = next(f for f in findings if f.kind == "path_reference")
    assert reference.reference == BAD_REFERENCE
    assert reference.severity == "high"


def test_a_resolvable_reference_is_not_reported(plan_dir, repo_root):
    """A citation that resolves inside the repository ⇒ no finding."""
    gen = _tg.TasksGenerator(
        MockCodingTool(), plan_dir, repo_root=repo_root,
    )

    findings = gen._check_tasks_repo_facts(_tasks_data(
        _task(
            description="改 %s" % GOOD_REFERENCE,
            commands=["pytest backend/tests/unit/test_x.py -v"],
        )
    ))

    assert findings == [], (
        f"a resolvable citation must not be reported; got: {findings}"
    )


def test_only_descriptions_and_commands_are_checked(plan_dir, repo_root):
    """The other fields are not repository facts and are not judged.

    A title that happens to carry a citation is prose: the checker
    only reads the fields that instruct the executor.
    """
    gen = _tg.TasksGenerator(
        MockCodingTool(), plan_dir, repo_root=repo_root,
    )

    findings = gen._check_tasks_repo_facts(_tasks_data(
        _task(
            title="改 %s" % BAD_REFERENCE,
            description="做一件事",
            commands=["pytest backend/tests/unit/test_x.py -v"],
        )
    ))

    assert findings == [], (
        f"a title is not a repository fact; got: {findings}"
    )


# ---------------------------------------------------------------------------
# 2. The report is written, under the "tasks" key.
# ---------------------------------------------------------------------------

def test_repo_fact_report_is_written_for_tasks(
    plan_dir, repo_root, monkeypatch
):
    """After the generation, the report carries the tasks key."""
    gen = _tg.TasksGenerator(
        MockCodingTool(), plan_dir, repo_root=repo_root,
    )
    _install_generation_stubs(monkeypatch, gen, _tasks_data(
        _task(
            description="给这个用例加上 %s 标记" % BAD_MARKER,
            commands=["pytest backend/tests/unit/test_x.py -v"],
        )
    ))

    gen.generate()

    report = _read_report(plan_dir)
    assert "tasks" in report, (
        f"the report must carry a 'tasks' key; got: {sorted(report)}"
    )
    tasks = report["tasks"]
    assert tasks["doc_type"] == "tasks"
    assert tasks["findings_count"] == 1, (
        f"the unregistered marker must be reported; got: {tasks}"
    )
    assert tasks["findings"][0]["reference"] == BAD_MARKER
    assert tasks["findings"][0]["severity"] == "high"
    assert tasks["skipped"] is False
    assert tasks["skipped_reason"] is None


def test_a_clean_task_list_writes_an_empty_report(
    plan_dir, repo_root, monkeypatch
):
    """A task list whose references all resolve ⇒ an empty report."""
    gen = _tg.TasksGenerator(
        MockCodingTool(), plan_dir, repo_root=repo_root,
    )
    _install_generation_stubs(monkeypatch, gen, _tasks_data(
        _task(
            description="改 %s" % GOOD_REFERENCE,
            commands=["pytest backend/tests/unit/test_x.py -v"],
        )
    ))

    gen.generate()

    tasks = _read_report(plan_dir)["tasks"]
    assert tasks["findings"] == []
    assert tasks["findings_count"] == 0
    assert tasks["skipped"] is False


def test_findings_do_not_fail_the_generation(
    plan_dir, repo_root, monkeypatch
):
    """A finding is recorded, not raised: the list is still handed back."""
    gen = _tg.TasksGenerator(
        MockCodingTool(), plan_dir, repo_root=repo_root,
    )
    _install_generation_stubs(monkeypatch, gen, _tasks_data(
        _task(description="给这个用例加上 %s 标记" % BAD_MARKER)
    ))

    out = gen.generate()  # must not raise

    assert out.get("tasks"), "generate() must still return the task list"
    assert _read_report(plan_dir)["tasks"]["findings_count"] == 1


def test_findings_are_recorded_in_the_execution_log(
    plan_dir, repo_root, monkeypatch, plans_dir
):
    """The findings reach the execution log — the operator's audit trail."""
    gen = _tg.TasksGenerator(
        MockCodingTool(), plan_dir, repo_root=repo_root,
    )
    _install_generation_stubs(monkeypatch, gen, _tasks_data(
        _task(description="给这个用例加上 %s 标记" % BAD_MARKER)
    ))

    gen.generate()

    log_path = plans_dir / plan_dir.name / "execution.log"
    assert log_path.exists(), (
        f"the findings must be recorded in the execution log; {log_path} "
        f"does not exist"
    )
    log_text = log_path.read_text(encoding="utf-8")
    assert "tasks_repo_fact" in log_text, (
        f"the execution log must record the findings; got: {log_text!r}"
    )
    assert BAD_MARKER in log_text


# ---------------------------------------------------------------------------
# 3. No usable repository root ⇒ the check is skipped, and says so.
# ---------------------------------------------------------------------------

def test_absent_repo_root_records_the_skip_reason(plan_dir, monkeypatch):
    """No root at all ⇒ no check, and the report says why."""
    gen = _tg.TasksGenerator(MockCodingTool(), plan_dir)
    _install_generation_stubs(monkeypatch, gen, _tasks_data(
        _task(description="给这个用例加上 %s 标记" % BAD_MARKER)
    ))

    gen.generate()

    tasks = _read_report(plan_dir)["tasks"]
    assert tasks["skipped"] is True, (
        f"a missing repo root must mark the check as skipped; got: {tasks}"
    )
    assert tasks["skipped_reason"] == "no_repo_root"
    assert tasks["findings"] == []
    assert tasks["findings_count"] == 0


def test_repo_root_equal_to_plan_dir_records_the_skip_reason(
    plan_dir, monkeypatch
):
    """The plan directory is not a repository — the check must skip."""
    gen = _tg.TasksGenerator(
        MockCodingTool(), plan_dir, repo_root=plan_dir,
    )
    _install_generation_stubs(monkeypatch, gen, _tasks_data(
        _task(description="给这个用例加上 %s 标记" % BAD_MARKER)
    ))

    gen.generate()

    tasks = _read_report(plan_dir)["tasks"]
    assert tasks["skipped"] is True
    assert tasks["skipped_reason"] == "no_repo_root"
    assert tasks["findings"] == []


# ---------------------------------------------------------------------------
# The root is resolved in a fixed order.
# ---------------------------------------------------------------------------

def test_the_import_project_dir_is_the_second_root(plan_dir, repo_root):
    """No constructor root ⇒ the import request's checkout is used."""
    gen = _tg.TasksGenerator(
        MockCodingTool(), plan_dir, import_project_dir=str(repo_root),
    )

    assert gen._repo_root_for_fact_check() == repo_root


def test_the_declared_workspace_is_the_third_root(
    plan_dir, repo_root
):
    """No constructor root, no import dir ⇒ the plan's declaration."""
    (plan_dir / "prd.json").write_text(
        json.dumps({
            "constraints": {
                "primary_project_dir": str(repo_root),
            },
        }),
        encoding="utf-8",
    )
    gen = _tg.TasksGenerator(MockCodingTool(), plan_dir)

    assert gen._repo_root_for_fact_check() == repo_root


def test_the_constructor_root_wins_over_the_import_project_dir(
    plan_dir, repo_root
):
    """The caller said which tree the list is about — it wins."""
    other = Path(tempfile.mkdtemp(prefix="ac-tasks-repo-other-"))
    try:
        gen = _tg.TasksGenerator(
            MockCodingTool(), plan_dir,
            repo_root=repo_root,
            import_project_dir=str(other),
        )

        assert gen._repo_root_for_fact_check() == repo_root
    finally:
        shutil.rmtree(other, ignore_errors=True)


def test_a_declared_workspace_that_does_not_exist_is_not_used(plan_dir):
    """A declaration that does not resolve is not a root."""
    (plan_dir / "prd.json").write_text(
        json.dumps({
            "constraints": {
                "primary_project_dir": str(plan_dir / "nowhere"),
            },
        }),
        encoding="utf-8",
    )
    gen = _tg.TasksGenerator(MockCodingTool(), plan_dir)

    assert gen._repo_root_for_fact_check() is None


# ---------------------------------------------------------------------------
# The route hands the generator the checkout to check against.
# ---------------------------------------------------------------------------

class _StubState:
    """The plan state the route reads and advances.

    The route builds the state twice — once to read the current
    phase and once to confirm the advance landed — so the phase
    lives on the class rather than on the instance: the second,
    freshly built instance has to see what the first one wrote.

    The class also keeps the transition log — every
    ``transition_to`` call, with the phase it started from — so a
    test can pin the *advance* (test_approved ⇒ tasks_generation)
    instead of the phase that merely happens to be there when the
    run is over.
    """

    #: The phase of every plan this double has seen.
    phases: Dict[str, str] = {}

    #: Every ``transition_to`` call this double has seen, in order.
    transitions: List[Dict[str, Any]] = []

    def __init__(self, plan_dir_arg):
        self._plan_dir = plan_dir_arg
        self._phase = self.phases.get(str(plan_dir_arg), "")

    def is_self_review_enabled(self):
        return True

    def get_state(self):
        return {"current_phase": self._phase}

    def transition_to(self, phase):
        self.transitions.append({
            "plan_dir": str(self._plan_dir),
            "from_phase": self._phase,
            "phase": phase,
        })
        self._phase = phase
        self.phases[str(self._plan_dir)] = phase


def _install_route_recorder(monkeypatch, plan_dir, repo_root):
    """Make the tasks route run against a stub generator."""
    import routes.phases as phases

    recorded: List[Dict[str, Any]] = []

    class _StubGenerator:
        def __init__(self, coding_tool, plan_dir_arg, **kwargs):
            recorded.append({
                "coding_tool": coding_tool,
                "plan_dir": plan_dir_arg,
                "kwargs": kwargs,
            })

        def generate(self):
            return {"tasks": []}

        def validate_workspace(self, tasks_data, **kwargs):
            return tasks_data

        def harden_for_execution(self, tasks_data):
            return tasks_data

    # A fresh double per test: neither the phases nor the transition
    # log of an earlier test may leak into this one.
    _StubState.phases.clear()
    _StubState.transitions.clear()

    monkeypatch.setattr(phases, "TasksGenerator", _StubGenerator)
    monkeypatch.setattr(
        phases._server, "_plan_dir", lambda plan_id: plan_dir
    )
    monkeypatch.setattr(
        phases, "_reject_if_placeholder_prd", lambda *a, **k: None
    )
    monkeypatch.setattr(
        phases._server, "create_coding_tool", lambda **kwargs: kwargs
    )
    monkeypatch.setattr(phases._server, "PlanState", _StubState)
    monkeypatch.setattr(
        phases._server, "_get_project_dir", lambda plan_id: repo_root
    )
    return recorded


def test_generate_tasks_route_passes_the_cwd_as_repo_root(
    plan_dir, repo_root, monkeypatch
):
    """The generation endpoint checks the list against the tree it reads."""
    import routes.phases as phases

    recorded = _install_route_recorder(monkeypatch, plan_dir, repo_root)

    phases.generate_tasks("plan-repo-fact", None)

    assert len(recorded) == 1, "the route must build exactly one generator"
    passed = recorded[0]["kwargs"].get("repo_root")
    assert passed is not None, (
        "the route must hand the generator the checkout to check against"
    )
    assert Path(passed) == repo_root
    # The checked tree is the very tree the generation agent was
    # created in — the agent reads one checkout, the facts of the task
    # list are judged against that same checkout, not a second one.
    coding_tool = recorded[0]["coding_tool"]
    assert "cwd" in coding_tool, (
        "the route must tell the coding tool which tree to run in"
    )
    assert Path(passed) == Path(coding_tool["cwd"]), (
        "the checkout the facts are checked against must be the very "
        f"tree the generation agent reads; the agent reads "
        f"{coding_tool['cwd']!r}, the facts are checked against "
        f"{passed!r}"
    )


def test_generate_tasks_route_advances_the_phase_to_tasks_generation(
    plan_dir, repo_root, monkeypatch
):
    """After the generation the phase has moved to ``tasks_generation``.

    The route may only leave a phase that has an edge to
    ``tasks_generation``; ``test_approved`` has one
    (``plan_state.PHASE_TRANSITIONS``), so the recorded advance is the
    product of that edge and not of a plan that started out with no
    phase at all.
    """
    import routes.phases as phases

    _install_route_recorder(monkeypatch, plan_dir, repo_root)
    # Start from a phase the route is allowed to leave.
    _StubState.phases[str(plan_dir)] = "test_approved"
    # Only this run's transitions may be on record.
    _StubState.transitions.clear()

    phases.generate_tasks("plan-repo-fact-phase", None)

    assert _StubState.transitions, (
        "the route must advance the phase after the generation"
    )
    advance = _StubState.transitions[-1]
    assert advance["phase"] == "tasks_generation", (
        "the phase must have been moved to tasks_generation; got: "
        f"{_StubState.transitions}"
    )
    assert advance["from_phase"] == "test_approved", (
        "the advance must start from the phase the plan was in; got: "
        f"{advance}"
    )
    assert _StubState.phases[str(plan_dir)] == "tasks_generation", (
        "the phase must have landed on tasks_generation; got: "
        f"{_StubState.phases[str(plan_dir)]!r}"
    )
