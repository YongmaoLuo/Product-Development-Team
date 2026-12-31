"""The generation-time environment probe for a task list's test commands.

What is under test
------------------
A task's completion verdict is the cross-verification of the
subagent's ``TEST_RESULT`` claim and the exit code of its
``test_command``.  That second signal only means something when the
command can run *in the executor's environment*.  When it cannot — the
interpreter has no ``numpy``, the runner binary is not installed — every
round of the task fails for a reason no repair can fix.

The generation-time gates asked every question about the task list
*structurally* (is the shape right, is the workspace declared, is the
task runnable) and never asked the operational one: **can the command
run at all?**  These cases pin the answer to that question, at the
place the answer has to be given — before the executor sees the list.

The distinction these cases hold the line on
--------------------------------------------
At generation time the feature does not exist yet, so a failing command
is the *normal* state of a task list.  A probe that reported every
failure would reject every valid plan, so the probe reports only
failures that name the **environment**:

  * reported — a module the interpreter cannot find, a binary the shell
    cannot find, a file that cannot be executed;
  * not reported — a plain non-zero exit, a timeout, an artifact the
    plan has not written yet, a module this plan itself will create.

Every case below drives the **real** probe entry point
(``task_command_probe.probe_task_commands``) with **real** commands.
A fixture double would prove nothing about the thing that is easy to get
wrong: which failures the probe is allowed to call environmental.

The last case drives ``TasksGenerator.generate()`` itself, so the probe
is pinned to the path every door (the generated lane, the fast lane's
import, the fast lane's revise) goes through.
"""

import json
import subprocess
import sys
from pathlib import Path

import pytest

_BACKEND_DIR = Path(__file__).resolve().parent.parent.parent
if str(_BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(_BACKEND_DIR))

import task_command_probe  # noqa: E402
from task_command_probe import probe_task_commands  # noqa: E402
from tasks_generator import TasksGenerationError, TasksGenerator  # noqa: E402


# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------


@pytest.fixture
def workspace(tmp_path):
    """A checkout the probe may run commands in.

    It is a plain directory outside the plan's own — the probe refuses
    to run in the plan's directory, because the plan's documents live
    there and a command that writes is allowed to write anywhere but
    there.
    """
    path = tmp_path / "workspace"
    path.mkdir()
    return path


@pytest.fixture
def plan_dir(tmp_path):
    """A plan directory.  ``prd.md`` is what the generator reads."""
    path = tmp_path / "plan"
    path.mkdir()
    (path / "prd.md").write_text(
        "# PRD\nMinimal PRD for the probe unit test.\n", encoding="utf-8"
    )
    return path


def _tasks(workspace: Path, command: str, **extra):
    """A one-task list whose command is ``command``."""
    task = {
        "id": "T-1",
        "title": "probe task",
        "description": "probe",
        "status": "pending",
        "project_dir": str(workspace),
        "test_command": command,
    }
    task.update(extra)
    return {"requirement": "probe", "tasks": [task]}


# ---------------------------------------------------------------------------
# (a) A module the environment does not have
# ---------------------------------------------------------------------------


def test_a_missing_third_party_module_is_reported(workspace, tmp_path):
    """A module the interpreter cannot find is an environment failure.

    This is the failure the probe was written for: the plan's command
    needs a package the executor's interpreter does not carry, and
    without the probe the plan is structurally perfect and
    environmentally impossible — a fact the executor discovers one
    retry at a time.
    """
    report = probe_task_commands(
        _tasks(workspace, 'python3 -c "import definitely_no_such_module_xyz"'),
        plan_dir=tmp_path / "plan",
    )

    assert len(report["failures"]) == 1, report
    failure = report["failures"][0]
    assert failure["matched_signature"] == "module_not_found", failure
    assert "definitely_no_such_module_xyz" in failure["detail"], failure
    assert "ModuleNotFoundError" in failure["output_tail"], failure
    assert failure["task_id"] == "T-1", failure


# ---------------------------------------------------------------------------
# (b) Commands that run
# ---------------------------------------------------------------------------


def test_a_command_that_runs_is_not_reported(workspace, tmp_path):
    """A command that succeeds is not a finding."""
    report = probe_task_commands(
        _tasks(workspace, 'python3 -c "import sys"'),
        plan_dir=tmp_path / "plan",
    )
    assert report["failures"] == [], report


def test_a_trivial_success_is_not_reported(workspace, tmp_path):
    """``true`` succeeds, and a success is not a finding."""
    report = probe_task_commands(
        _tasks(workspace, "true"),
        plan_dir=tmp_path / "plan",
    )
    assert report["failures"] == [], report


# ---------------------------------------------------------------------------
# (c) The work that is not done yet
# ---------------------------------------------------------------------------


def test_an_unbuilt_artifact_is_not_reported(workspace, tmp_path):
    """A failing precondition on a file the plan has not written is not a
    finding.

    At generation time the artifact does not exist, so the command
    fails — and that failure says nothing about the environment.  A
    probe that reported it would reject every plan whose command checks
    its own output before running.
    """
    report = probe_task_commands(
        _tasks(workspace, "test -s out/not_built_yet.png"),
        plan_dir=tmp_path / "plan",
    )
    assert report["failures"] == [], report


def test_a_plain_assertion_failure_is_not_reported(workspace, tmp_path):
    """An ordinary non-zero exit is not a finding either."""
    report = probe_task_commands(
        _tasks(workspace, "python3 -c \"import sys; sys.exit(3)\""),
        plan_dir=tmp_path / "plan",
    )
    assert report["failures"] == [], report


def test_a_module_this_plan_creates_is_not_reported(workspace, tmp_path):
    """A module the plan itself will write is not an environment failure.

    The plan declares the file in ``files_to_modify``, so the import
    failing is the *task*, not the environment.  Reporting it would
    reject a plan for the thing it is about to do.
    """
    report = probe_task_commands(
        _tasks(
            workspace,
            'python3 -c "import rounds.round36.model"',
            files_to_modify=["rounds/round36/model.py"],
        ),
        plan_dir=tmp_path / "plan",
    )
    assert report["failures"] == [], report


# ---------------------------------------------------------------------------
# (d) A binary the environment does not have
# ---------------------------------------------------------------------------


def test_a_missing_binary_is_reported(workspace, tmp_path):
    """A binary the shell cannot find is an environment failure.

    The shell answers with "command not found" and exits 127.  Both
    facts are reported, because the exit code alone is what a command
    that fails for another reason also carries.
    """
    report = probe_task_commands(
        _tasks(workspace, "definitely_no_such_binary_xyz --flag"),
        plan_dir=tmp_path / "plan",
    )

    assert len(report["failures"]) == 1, report
    failure = report["failures"][0]
    assert failure["matched_signature"] in {
        "command_not_found", "exit_127",
    }, failure
    assert failure["exit_code"] == 127, failure


# ---------------------------------------------------------------------------
# (e) A command that runs out of time
# ---------------------------------------------------------------------------


def test_a_timeout_is_a_warning_and_not_a_failure(workspace, tmp_path):
    """A timeout is the probe's budget running out, not a verdict.

    The command may be perfectly fine; the probe simply did not wait
    long enough.  Reporting it would reject plans whose commands are
    slow rather than broken.
    """
    report = probe_task_commands(
        _tasks(workspace, "sleep 30"),
        plan_dir=tmp_path / "plan",
        timeout=1,
    )

    assert report["failures"] == [], report
    assert report["warnings"], report
    assert any(
        "running" in str(w.get("detail", "")) for w in report["warnings"]
    ), report


# ---------------------------------------------------------------------------
# (f) The switch
# ---------------------------------------------------------------------------


def test_the_switch_off_runs_no_command_at_all(workspace, tmp_path, monkeypatch):
    """``PDT_TASK_GEN_PROBE=0`` stops the probe before it starts anything.

    Not one process is launched: the switch is checked before the
    first command is looked at, so "off" means off and not "off after
    the first execution".
    """
    monkeypatch.setenv(task_command_probe.PROBE_SWITCH_ENV, "0")

    def _explode(*args, **kwargs):  # pragma: no cover - must not run
        raise AssertionError("the probe ran a command while switched off")

    monkeypatch.setattr(task_command_probe, "run_bounded", _explode)

    report = probe_task_commands(
        _tasks(workspace, "definitely_no_such_binary_xyz --flag"),
        plan_dir=tmp_path / "plan",
    )

    assert report["enabled"] is False, report
    assert report["failures"] == [], report
    assert report["probed"] == 0, report


def test_the_switch_is_on_by_default(workspace, tmp_path, monkeypatch):
    """An unset switch leaves the probe on: the probe is the default."""
    monkeypatch.delenv(task_command_probe.PROBE_SWITCH_ENV, raising=False)
    assert task_command_probe.probe_enabled() is True


# ---------------------------------------------------------------------------
# The precondition that stands in the way
# ---------------------------------------------------------------------------


def test_a_guard_that_short_circuits_is_relaxed(workspace, tmp_path):
    """A command that stops at a precondition still gets probed.

    A command usually opens with a precondition on an artifact the
    plan has not written yet, and the chain stops there — so the part
    that would have shown the environment defect never runs.  The probe
    runs the command once more with that one precondition relaxed, and
    the defect surfaces.
    """
    report = probe_task_commands(
        _tasks(
            workspace,
            'test -s rounds/round36/model.py && '
            'python3 -c "import definitely_no_such_module_xyz"',
        ),
        plan_dir=tmp_path / "plan",
    )

    assert len(report["failures"]) == 1, report
    failure = report["failures"][0]
    assert failure["matched_signature"] == "module_not_found", failure
    assert "definitely_no_such_module_xyz" in failure["detail"], failure


def test_a_guard_inside_a_shell_wrapper_is_relaxed(workspace, tmp_path):
    """The wrapper the executor's commands use is preserved.

    The guard lives inside ``bash -c '…'``, so the relaxation has to
    happen inside the script and the wrapper has to be rebuilt around
    it — a relaxation that dropped the wrapper would run a different
    command than the executor runs.
    """
    report = probe_task_commands(
        _tasks(
            workspace,
            "bash -c 'test -s rounds/round36/model.py && "
            'python3 -c "import definitely_no_such_module_xyz"\'',
        ),
        plan_dir=tmp_path / "plan",
    )

    assert len(report["failures"]) == 1, report
    failure = report["failures"][0]
    assert failure["matched_signature"] == "module_not_found", failure


# ---------------------------------------------------------------------------
# (g) The path the probe runs on
# ---------------------------------------------------------------------------


class _StubCodingTool:
    """A coding tool that answers with one fixed task list."""

    def __init__(self, response: dict):
        self._response = response
        self.calls: list = []

    def query_json(self, prompt: str, system_instruction: str = "") -> dict:
        self.calls.append({"prompt": prompt})
        return self._response


@pytest.fixture(autouse=True)
def _stub_the_self_review(monkeypatch):
    """Silence the second-pass self-review.

    The probe is not the self-review's business, and the review needs
    a model this test does not have.
    """
    monkeypatch.setattr(
        TasksGenerator,
        "_run_tasks_self_review",
        lambda self, tasks_data, falsifiability=None, **_ignored: None,
    )


def test_generate_rejects_a_command_the_environment_cannot_run(workspace, plan_dir):
    """``generate()`` refuses a list whose command the environment cannot run.

    This is the case the whole feature exists for: the list is
    structurally fine — a real task, a real command, a declared
    workspace — and the command needs a package the executor's
    interpreter does not have.  The generation fails loudly, with the
    reasons in the payload the routes hand to the caller, instead of
    shipping a plan that burns its retries against a wall.
    """
    response = {
        "requirement": "probe requirement",
        "tasks": [
            {
                "id": "T-1",
                "title": "probe task",
                "description": "probe",
                "status": "pending",
                "project_dir": str(workspace),
                "files_to_modify": ["core/widget.py"],
                "test_command": (
                    'python3 -c "import definitely_no_such_module_xyz"'
                ),
            }
        ],
    }
    gen = TasksGenerator(coding_tool=_StubCodingTool(response), plan_dir=plan_dir)

    with pytest.raises(TasksGenerationError) as excinfo:
        gen.generate()

    payload = excinfo.value.error_payload
    assert payload["error_type"] == "task_probe_env_failure", payload
    assert payload["failures"], payload
    failure = payload["failures"][0]
    assert failure["task_id"] == "T-1", failure
    assert failure["command"].startswith("python3"), failure
    assert failure["matched_signature"] == "module_not_found", failure
    assert "definitely_no_such_module_xyz" in failure["output_tail"], failure
    assert len(failure["output_tail"]) <= 500, (
        f"the output tail is not bounded: {len(failure['output_tail'])}"
    )


def test_generate_accepts_a_list_the_environment_can_run(workspace, plan_dir):
    """A list whose command runs is returned, not rejected.

    The gate must not fire on ordinary work: a command that fails
    because the feature is not implemented yet is the normal state of
    a generation.
    """
    response = {
        "requirement": "probe requirement",
        "tasks": [
            {
                "id": "T-1",
                "title": "probe task",
                "description": "probe",
                "status": "pending",
                "project_dir": str(workspace),
                "files_to_modify": ["core/widget.py"],
                "test_command": "test -s out/not_built_yet.png",
            }
        ],
    }
    gen = TasksGenerator(coding_tool=_StubCodingTool(response), plan_dir=plan_dir)

    result = gen.generate()

    assert result["tasks"][0]["id"] == "T-1"
    # The list was written, and it is the list the model produced.
    written = json.loads((plan_dir / "tasks.json").read_text(encoding="utf-8"))
    assert written["tasks"][0]["test_command"] == "test -s out/not_built_yet.png"


def test_generate_does_not_run_the_commands_when_switched_off(
    workspace, plan_dir, monkeypatch,
):
    """The switch reaches the generation path, not only the probe.

    The switch is checked inside ``generate()``'s gate, so a
    deployment that turns the probe off runs no command at all.
    """
    monkeypatch.setenv(task_command_probe.PROBE_SWITCH_ENV, "0")

    def _explode(*args, **kwargs):  # pragma: no cover - must not run
        raise AssertionError("the probe ran a command while switched off")

    monkeypatch.setattr(task_command_probe, "run_bounded", _explode)

    response = {
        "requirement": "probe requirement",
        "tasks": [
            {
                "id": "T-1",
                "title": "probe task",
                "description": "probe",
                "status": "pending",
                "project_dir": str(workspace),
                "files_to_modify": ["core/widget.py"],
                "test_command": (
                    'python3 -c "import definitely_no_such_module_xyz"'
                ),
            }
        ],
    }
    gen = TasksGenerator(coding_tool=_StubCodingTool(response), plan_dir=plan_dir)

    result = gen.generate()
    assert result["tasks"][0]["id"] == "T-1"


# ---------------------------------------------------------------------------
# What the probe did to the tree
# ---------------------------------------------------------------------------


def test_the_probe_names_the_files_its_commands_left_behind(workspace, tmp_path):
    """A command that writes leaves a trace, and the probe names it.

    The probe runs real commands, and a real command can write (a
    render script, a build).  The files it left behind are recorded —
    not rolled back, and not a failure: the plan's own commands belong
    to the plan, and the executor will run them again anyway.  But an
    operator has to be able to see what the probe did.
    """
    subprocess.run(
        ["git", "init", "-q", str(workspace)],
        check=False,
        capture_output=True,
    )

    report = probe_task_commands(
        _tasks(workspace, "echo written > out.txt"),
        plan_dir=tmp_path / "plan",
    )

    assert report["failures"] == [], report
    assert report["side_effects"], report
    assert any(
        "out.txt" in path
        for path in report["side_effects"][0]["paths"]
    ), report


def test_a_directory_that_is_not_a_checkout_records_no_side_effects(
    workspace, tmp_path,
):
    """A directory with no baseline to diff against records nothing.

    There is no ``git status`` to compare, so there is nothing to
    report — and a probe must not invent a baseline.
    """
    report = probe_task_commands(
        _tasks(workspace, "echo written > out.txt"),
        plan_dir=tmp_path / "plan",
    )

    assert report["failures"] == [], report
    assert report["side_effects"] == [], report


# ---------------------------------------------------------------------------
# The doors the probe has to cover
# ---------------------------------------------------------------------------

def test_the_revise_door_is_covered(workspace, plan_dir):
    """The fast lane's revise path is covered too.

    The revise path does not go through ``generate()`` — it reaches the
    shared pipeline directly — so a hook that lived in ``generate()``
    alone would have left this door able to ship a plan whose commands
    cannot run.  The plan's list is left untouched when the revision
    is refused: the finding is about the environment, not about the
    list the operator already had.
    """
    from coding_tool import JsonSession

    existing = {
        "requirement": "probe requirement",
        "tasks": [
            {
                "id": "T-1",
                "title": "probe task",
                "description": "probe",
                "status": "pending",
                "project_dir": str(workspace),
                "files_to_modify": ["core/widget.py"],
                "test_command": "echo T-1",
            }
        ],
    }
    (plan_dir / "tasks.json").write_text(
        json.dumps(existing, ensure_ascii=False), encoding="utf-8"
    )

    revised = {
        "requirement": "probe requirement",
        "tasks": [
            {
                "id": "T-1",
                "title": "probe task",
                "description": "probe",
                "status": "pending",
                "files_to_modify": ["core/widget.py"],
                "test_command": (
                    'python3 -c "import definitely_no_such_module_xyz"'
                ),
            }
        ],
    }
    gen = TasksGenerator(
        coding_tool=_StubCodingTool(revised),
        plan_dir=plan_dir,
        import_mode=True,
        import_project_dir=str(workspace),
    )

    with pytest.raises(TasksGenerationError) as excinfo:
        gen.revise_from_feedback(JsonSession(), "rework the list")

    payload = excinfo.value.error_payload
    assert payload["error_type"] == "task_probe_env_failure", payload
    assert payload["failures"], payload
    # The plan's own list is untouched: the revision was refused.
    on_disk = json.loads((plan_dir / "tasks.json").read_text(encoding="utf-8"))
    assert on_disk["tasks"][0]["test_command"] == "echo T-1", on_disk


def test_the_import_door_probes_in_the_requests_checkout(workspace, plan_dir):
    """The fast lane's import lane probes in the checkout it was given.

    The import lane tells the model not to name a directory — the
    request's own checkout is stamped on the list afterwards — so the
    probe has to be told where that checkout is or it would have
    nowhere to run and would see nothing.
    """
    response = {
        "requirement": "probe requirement",
        "tasks": [
            {
                "id": "T-1",
                "title": "probe task",
                "description": "probe",
                "status": "pending",
                "files_to_modify": ["core/widget.py"],
                "test_command": (
                    'python3 -c "import definitely_no_such_module_xyz"'
                ),
            }
        ],
    }
    gen = TasksGenerator(
        coding_tool=_StubCodingTool(response),
        plan_dir=plan_dir,
        import_mode=True,
        import_project_dir=str(workspace),
    )

    with pytest.raises(TasksGenerationError) as excinfo:
        gen.generate()

    payload = excinfo.value.error_payload
    assert payload["failures"], payload
    assert payload["failures"][0]["cwd"] == str(workspace.resolve()), payload
