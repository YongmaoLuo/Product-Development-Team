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
import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

_BACKEND_DIR = Path(__file__).resolve().parent.parent.parent
if str(_BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(_BACKEND_DIR))

import task_command_probe  # noqa: E402
import tasks_generator  # noqa: E402
from task_command_probe import probe_task_commands  # noqa: E402
from tasks_generator import TasksGenerationError, TasksGenerator  # noqa: E402


# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------


#: The two traceback styles pytest writes a failure in.
#:
#: The style decides the **shape** of the line the interpreter's
#: complaint is written on: three spaces of gutter under ``--tb=short``,
#: and as wide as the quoted source is indented under the default
#: (long) traceback.  Every case in this file that runs a nested pytest
#: pins the style, so no case of this file answers to the traceback
#: style the machine that runs it happens to have configured — which is
#: how a case could be green on a laptop (whose ``/tmp`` carries a
#: ``pytest.ini`` with ``--tb=short``) and red on the runner (whose
#: ``/tmp`` carries none, and whose pytest therefore writes the long
#: traceback).
_TB_STYLES = ("short", "long")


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


# ---------------------------------------------------------------------------
# The failures the probe must not invent
# ---------------------------------------------------------------------------
#
# A report refuses the plan.  So every wrong report costs a plan that
# was perfectly fine, and three kinds of wrong report cost the most:
#
#   * a command that **ran** — its exit code says so, and whatever it
#     printed is its own business;
#   * a file the plan has **not produced yet** — a data file it will
#     write, a script it will write — reported as a missing binary;
#   * a test that fails because **the feature is not written yet**, and
#     whose failure text quotes the very words the environment's errors
#     use ("Permission denied", "command not found").
#
# The last one is the case the whole design is about: the unimplemented
# feature must never be read as a broken environment.


def test_a_command_that_succeeded_is_not_reported(workspace, tmp_path):
    """A command that ran cannot be an environment failure.

    The exit code says the command ran, so whatever its output says it
    says nothing about the environment.  A command that prints
    "Permission denied" as data is a command that worked.
    """
    report = probe_task_commands(
        _tasks(workspace, "python3 -c \"print('Permission denied')\""),
        plan_dir=tmp_path / "plan",
    )

    assert report["failures"] == [], report


def test_a_successful_command_that_prints_a_module_error_is_not_reported(
    workspace, tmp_path,
):
    """Even the module signature is not a verdict on a successful run."""
    report = probe_task_commands(
        _tasks(
            workspace,
            """python3 -c 'print("ModuleNotFoundError: No module named requests")'""",
        ),
        plan_dir=tmp_path / "plan",
    )

    assert report["failures"] == [], report


def test_a_successful_command_that_prints_a_shell_complaint_is_not_reported(
    workspace, tmp_path,
):
    """Even the shell's "command not found" is not a verdict on a success."""
    report = probe_task_commands(
        _tasks(workspace, "echo 'bash: foo: command not found'"),
        plan_dir=tmp_path / "plan",
    )

    assert report["failures"] == [], report


def test_a_data_file_the_plan_has_not_produced_is_not_reported(
    workspace, tmp_path,
):
    """A missing data file is the plan's future, not a missing binary.

    ``cat data/missing.csv`` fails because the artifact is not built
    yet.  Reporting that as a missing *executable* refuses a plan for
    the file it is about to produce.
    """
    report = probe_task_commands(
        _tasks(workspace, "cat data/missing.csv"),
        plan_dir=tmp_path / "plan",
    )

    assert report["failures"] == [], report


def test_an_output_file_the_plan_has_not_produced_is_not_reported(
    workspace, tmp_path,
):
    """The same holds for an artifact of the plan's own output."""
    report = probe_task_commands(
        _tasks(workspace, "cat out/report.json"),
        plan_dir=tmp_path / "plan",
    )

    assert report["failures"] == [], report


def test_a_script_the_plan_has_not_written_is_not_reported(workspace, tmp_path):
    """A script the shell is handed is the plan's future too.

    ``bash scripts/run`` names a file for *bash* to run; the shell was
    asked to run bash, and bash is there.  The file is the plan's.
    """
    report = probe_task_commands(
        _tasks(workspace, "bash scripts/run"),
        plan_dir=tmp_path / "plan",
    )

    assert report["failures"] == [], report


def test_a_binary_in_command_position_is_still_reported(workspace, tmp_path):
    """The rule above must not swallow the binary that is really missing.

    A path the shell was asked to *execute* — and that no data or
    script extension excuses — is the environment's: the program is
    not installed.
    """
    report = probe_task_commands(
        _tasks(workspace, "/opt/pdt_missing_tool_xyz --flag"),
        plan_dir=tmp_path / "plan",
    )

    assert len(report["failures"]) == 1, report
    failure = report["failures"][0]
    # The shell's spelling differs: dash says "not found", bash says
    # "No such file or directory".  What matters is that the missing
    # binary is still reported and still named.
    assert failure["matched_signature"] in {
        "executable_not_found", "command_not_found",
    }, failure
    assert "/opt/pdt_missing_tool_xyz" in failure["detail"], failure


def test_an_assertion_that_mentions_a_signature_is_not_reported(
    workspace, tmp_path, monkeypatch,
):
    """A failing test that *quotes* an environment error is not one.

    This is the unimplemented feature: the test asserts that the
    feature answers with "Permission denied", the feature is not
    written yet, the assertion fails — and the failure text carries the
    very words the environment's errors use.  Reading that as an
    environment defect would refuse every plan whose task is an
    error path.
    """
    monkeypatch.delenv("PYTEST_ADDOPTS", raising=False)
    monkeypatch.delenv("PYTEST_PLUGINS", raising=False)
    (workspace / "test_auth.py").write_text(
        "def test_forbidden():\n"
        '    assert False, "expected Permission denied"\n',
        encoding="utf-8",
    )

    report = probe_task_commands(
        _tasks(
            workspace,
            f"{sys.executable} -m pytest -q --tb=short test_auth.py",
        ),
        plan_dir=tmp_path / "plan",
    )

    assert report["failures"] == [], report


def test_a_real_permission_error_is_still_reported(workspace, tmp_path):
    """The anchored shape must not lose the genuine article.

    A file that is there and cannot be run is the environment's: the
    operating system's own complaint, on a shell's line.
    """
    script = workspace / "not_executable.sh"
    script.write_text("#!/bin/sh\necho hi\n", encoding="utf-8")
    script.chmod(0o644)

    report = probe_task_commands(
        _tasks(workspace, "./not_executable.sh"),
        plan_dir=tmp_path / "plan",
    )

    assert len(report["failures"]) == 1, report
    failure = report["failures"][0]
    assert failure["matched_signature"] == "not_executable", failure
    assert "Permission denied" in failure["detail"], failure


@pytest.mark.parametrize("tb_style", _TB_STYLES)
def test_a_missing_module_inside_a_test_is_still_reported(
    workspace, tmp_path, monkeypatch, tb_style,
):
    """A test that cannot even import is the environment's after all.

    The interpreter wrote the line itself, so the signature stands —
    the plan's test needs a package the environment does not carry.

    The traceback style is **pinned**, because it decides the shape of
    the line the complaint is written on, and a probe that reads only
    one shape of it answers differently on different machines: the
    short traceback writes ``E   ModuleNotFoundError: …`` and the long
    one writes the same line in a gutter as wide as the source it
    quotes is indented.  Both are the interpreter's own line, and both
    are reported.
    """
    monkeypatch.delenv("PYTEST_ADDOPTS", raising=False)
    monkeypatch.delenv("PYTEST_PLUGINS", raising=False)
    (workspace / "test_broken.py").write_text(
        "def test_missing_module():\n"
        "    import definitely_no_such_module_xyz\n",
        encoding="utf-8",
    )

    report = probe_task_commands(
        _tasks(
            workspace,
            f"{sys.executable} -m pytest -q --tb={tb_style} test_broken.py",
        ),
        plan_dir=tmp_path / "plan",
    )

    assert len(report["failures"]) == 1, report
    failure = report["failures"][0]
    assert failure["matched_signature"] == "module_not_found", failure
    assert "definitely_no_such_module_xyz" in failure["detail"], failure


# ---------------------------------------------------------------------------
# The spellings: the shell's, the wrapper's, the interpreter's
# ---------------------------------------------------------------------------
#
# The same question — *is this the environment's fault?* — arrives in
# three different shapes, and a probe that reads one of them and not the
# others is a probe that answers differently on different machines:
#
# * the shell's spelling of a missing binary: dash says
#   ``/bin/sh: 1: /opt/tool: not found``, bash says
#   ``bash: /opt/tool: No such file or directory``;
# * the wrapper's spelling: ``env: tool: No such file or directory``,
#   ``timeout: failed to run command 'tool': No such file or directory``;
# * the interpreter's spelling of a missing module:
#   ``/usr/bin/python3: No module named tool``.
#
# The cases below pin all three, and the two things they must not cost:
# a file the command only *reads* is still the plan's own, and a
# sentence an assertion quotes is still the test's own.


def test_the_dash_spelling_names_the_missing_binary():
    """dash puts an absolute path in front of the phrase.

    ``/bin/sh: 1: /opt/pdt_missing_tool_xyz: not found`` — a pattern
    that only accepts a name starting with a letter or a digit captures
    nothing at all, and the finding then says "the shell reports
    'command not found'" without ever saying *what* is missing.  The
    shell that spells it that way is the one Linux runs, so the finding
    that was worth nothing on a laptop was the one that mattered.
    """
    signature = task_command_probe._classify(
        "/bin/sh: 1: /opt/pdt_missing_tool_xyz: not found",
        127,
        command="/opt/pdt_missing_tool_xyz --flag",
        planned=set(),
        roots=[],
    )

    assert signature is not None, "the dash complaint was not read at all"
    assert signature["signature"] == "command_not_found", signature
    assert signature["binary"] == "/opt/pdt_missing_tool_xyz", signature


def test_a_missing_binary_behind_env_is_still_reported(workspace, tmp_path):
    """A wrapper does not make a missing binary the plan's business.

    ``env definitely_no_such_binary_xyz`` names the binary the shell was
    asked to run and exits 127.  A probe that treats every "No such file
    or directory" as the plan's own file lets that command through, and
    the task then fails at execution time for a reason no repair can
    fix — which is the whole thing this probe exists to catch.
    """
    report = probe_task_commands(
        _tasks(workspace, "env definitely_no_such_binary_xyz"),
        plan_dir=tmp_path / "plan",
    )

    assert len(report["failures"]) == 1, report
    failure = report["failures"][0]
    assert failure["matched_signature"] in {
        "exit_127", "command_not_found",
    }, failure


def test_a_missing_binary_behind_nohup_is_still_reported(workspace, tmp_path):
    """The same holds for ``nohup``."""
    report = probe_task_commands(
        _tasks(workspace, "nohup definitely_no_such_binary_xyz"),
        plan_dir=tmp_path / "plan",
    )

    assert len(report["failures"]) == 1, report
    failure = report["failures"][0]
    assert failure["matched_signature"] in {
        "exit_127", "command_not_found",
    }, failure


def test_a_missing_binary_behind_timeout_is_still_reported():
    """``timeout`` complains in its own words, and they must be read.

    ``timeout: failed to run command 'tool': No such file or
    directory`` — the name is quoted, the wrapper is not a shell, and
    the exit code is 127.  The command is spelled here rather than run,
    because ``timeout`` is not a POSIX program and a machine without it
    would silently test nothing.  Both quote spellings are in the list
    because the two coreutils disagree: GNU quotes the name with
    apostrophes, the newer one with typographic quotes.
    """
    for spelling in (
        "timeout: failed to run command 'definitely_no_such_binary_xyz':"
        " No such file or directory",
        "timeout: failed to run command \u2018definitely_no_such_binary_xyz\u2019:"
        " No such file or directory",
    ):
        signature = task_command_probe._classify(
            spelling,
            127,
            command="timeout 5 definitely_no_such_binary_xyz",
            planned=set(),
            roots=[],
        )

        assert signature is not None, spelling
        assert signature["signature"] == "exit_127", (spelling, signature)


def test_a_missing_binary_behind_xargs_is_still_reported():
    """``xargs`` is the same case: the program it was asked to run.

    The command it runs sits in command position behind the wrapper,
    so the wrapper's own complaint must not be read as the plan's file.
    """
    signature = task_command_probe._classify(
        "xargs: definitely_no_such_binary_xyz: No such file or directory",
        127,
        command="xargs definitely_no_such_binary_xyz",
        planned=set(),
        roots=[],
    )

    assert signature is not None, "the xargs complaint was not read"
    assert signature["signature"] == "exit_127", signature


def test_a_file_the_command_only_reads_is_not_reported(workspace, tmp_path):
    """A file the command only reads is still the plan's own.

    ``cat missing_noext`` — the name is bare, but the shell was asked
    to run ``cat``, not to run the file.  This is the other half of the
    wrapper case: the missing name is the plan's future here, and the
    probe must not turn it into a missing program.
    """
    report = probe_task_commands(
        _tasks(workspace, "cat missing_noext"),
        plan_dir=tmp_path / "plan",
    )

    assert report["failures"] == [], report


def test_a_missing_module_behind_dash_m_is_reported(workspace, tmp_path):
    """``python3 -m <missing>`` speaks in the interpreter's own voice.

    CPython does not raise ``ModuleNotFoundError`` for ``-m``: it prints
    ``/usr/bin/python3: No module named <name>`` and exits 1.  A probe
    that only knows the exception's spelling misses exactly the command
    form the repository's own fixtures use — ``python3 -m pytest -q`` in
    an environment whose interpreter has no pytest.
    """
    report = probe_task_commands(
        _tasks(
            workspace,
            f"{sys.executable} -m definitely_no_such_module_runner_xyz",
        ),
        plan_dir=tmp_path / "plan",
    )

    assert len(report["failures"]) == 1, report
    failure = report["failures"][0]
    assert failure["matched_signature"] == "module_not_found", failure
    assert "definitely_no_such_module_runner_xyz" in failure["detail"], failure


def test_the_interpreter_line_of_a_missing_module_is_reported():
    """The interpreter's line is read whatever the interpreter is called.

    Spelled here rather than run, so the case does not depend on the
    name of the interpreter on the machine that runs it.
    """
    signature = task_command_probe._classify(
        "/usr/bin/python3: No module named definitely_no_such_module_xyz",
        1,
        command="python3 -m definitely_no_such_module_xyz",
        planned=set(),
        roots=[],
    )

    assert signature is not None, "the interpreter's line was not read"
    assert signature["signature"] == "module_not_found", signature
    assert signature["module"] == "definitely_no_such_module_xyz", signature


def test_an_assertion_that_quotes_the_module_error_is_not_reported():
    """An exception whose *message* quotes the phrase is not the truth.

    ``AssertionError: No module named 'requests'`` is a sentence the
    test asserts, not a line the interpreter wrote.  Reading it as the
    environment's complaint refuses every plan whose task is an error
    path — the case the whole design is about.
    """
    signature = task_command_probe._classify(
        "AssertionError: No module named 'requests'",
        1,
        command="pytest -q",
        planned=set(),
        roots=[],
    )

    assert signature is None, signature


@pytest.mark.parametrize("tb_style", _TB_STYLES)
def test_a_multiline_assertion_that_mentions_a_module_error_is_not_reported(
    workspace, tmp_path, monkeypatch, tb_style,
):
    """The continuation of a multi-line assertion is the test's text.

    pytest indents the second line of a multi-line assertion message
    deeper than the exception line (``E     ModuleNotFoundError: …``
    against ``E   ModuleNotFoundError: …``), and that difference is the
    whole difference between the environment's complaint and the
    sentence the test asserts.  The width of the gutter moves with the
    traceback style — three spaces under ``--tb=short``, as wide as the
    quoted source is indented under the long one — but the *order* does
    not: the exception is the shallowest line of its block and the
    continuation is deeper.  So the continuation stays the test's text
    in either style.
    """
    monkeypatch.delenv("PYTEST_ADDOPTS", raising=False)
    monkeypatch.delenv("PYTEST_PLUGINS", raising=False)
    (workspace / "test_multiline.py").write_text(
        "def test_multiline():\n"
        '    assert False, "expected stderr\\n'
        "ModuleNotFoundError: No module named 'requests'\\n\"\n",
        encoding="utf-8",
    )

    report = probe_task_commands(
        _tasks(
            workspace,
            f"{sys.executable} -m pytest -q --tb={tb_style} test_multiline.py",
        ),
        plan_dir=tmp_path / "plan",
    )

    assert report["failures"] == [], report


@pytest.mark.parametrize("tb_style", _TB_STYLES)
def test_a_collection_error_is_still_reported(
    workspace, tmp_path, monkeypatch, tb_style,
):
    """The real thing keeps its verdict: a module the test cannot import.

    pytest writes the exception of a collection error on a line of its
    own (``E   ModuleNotFoundError: No module named 'x'`` — the
    collection error section writes that line three spaces wide in
    either style).  Narrowing the assertion's continuation must not
    take that line with it.
    """
    monkeypatch.delenv("PYTEST_ADDOPTS", raising=False)
    monkeypatch.delenv("PYTEST_PLUGINS", raising=False)
    (workspace / "test_collect.py").write_text(
        "import definitely_no_such_collection_module_xyz\n",
        encoding="utf-8",
    )

    report = probe_task_commands(
        _tasks(
            workspace,
            f"{sys.executable} -m pytest -q --tb={tb_style} test_collect.py",
        ),
        plan_dir=tmp_path / "plan",
    )

    assert len(report["failures"]) == 1, report
    failure = report["failures"][0]
    assert failure["matched_signature"] == "module_not_found", failure
    assert "definitely_no_such_collection_module_xyz" in failure["detail"], failure


# ---------------------------------------------------------------------------
# The width of the gutter
# ---------------------------------------------------------------------------
#
# The output of a failing test, copied from a real run in each of the
# two traceback styles (the trailing timing line is dropped — it says
# nothing).  The styles differ in the **width** of the gutter pytest
# writes the exception in, and in the source pytest quotes above it:
#
#   --tb=short   ``E   ModuleNotFoundError: …``      (three spaces)
#   --tb=long    ``E       ModuleNotFoundError: …``  (seven spaces, and
#                fifteen for a statement nested three levels deep)
#
# What the styles do **not** differ in is the order: the exception is
# the shallowest line of its block, and the continuation of a
# multi-line assertion message is one level deeper than it.

_SHORT_TB_FAILURE = "\n".join([
    "=================================== FAILURES ===================================",
    "_____________________________ test_missing_module ______________________________",
    "test_broken.py:2: in test_missing_module",
    "    import definitely_no_such_module_xyz",
    "E   ModuleNotFoundError: No module named 'definitely_no_such_module_xyz'",
    "=========================== short test summary info ============================",
    "FAILED test_broken.py::test_missing_module - ModuleNotFoundError: No module n...",
])

_LONG_TB_FAILURE = "\n".join([
    "=================================== FAILURES ===================================",
    "_____________________________ test_missing_module ______________________________",
    "",
    "    def test_missing_module():",
    ">       import definitely_no_such_module_xyz",
    "E       ModuleNotFoundError: No module named 'definitely_no_such_module_xyz'",
    "",
    "test_broken.py:2: ModuleNotFoundError",
    "=========================== short test summary info ============================",
    "FAILED test_broken.py::test_missing_module - ModuleNotFoundError: No module n...",
])

_SHORT_TB_MULTILINE = "\n".join([
    "=================================== FAILURES ===================================",
    "___________________________________ test_ml ____________________________________",
    "test_multiline.py:2: in test_ml",
    '    assert False, "expected stderr\\nModuleNotFoundError: No module named \'requests\'\\n"',
    "E   AssertionError: expected stderr",
    "E     ModuleNotFoundError: No module named 'requests'",
    "E     ",
    "E   assert False",
    "=========================== short test summary info ============================",
    "FAILED test_multiline.py::test_ml - AssertionError: expected stderr",
])

_LONG_TB_MULTILINE = "\n".join([
    "=================================== FAILURES ===================================",
    "___________________________________ test_ml ____________________________________",
    "",
    "    def test_ml():",
    '>       assert False, "expected stderr\\nModuleNotFoundError: No module named \'requests\'\\n"',
    "E       AssertionError: expected stderr",
    "E         ModuleNotFoundError: No module named 'requests'",
    "E         ",
    "E       assert False",
    "",
    "test_multiline.py:2: AssertionError",
    "=========================== short test summary info ============================",
    "FAILED test_multiline.py::test_ml - AssertionError: expected stderr",
])

_SHORT_TB_IMPORT = "\n".join([
    "=================================== FAILURES ===================================",
    "______________________________ test_cannot_import ______________________________",
    "test_importname.py:3: in test_cannot_import",
    "    from os import definitely_no_such_name_xyz",
    "E   ImportError: cannot import name 'definitely_no_such_name_xyz' from 'os' (/usr/lib/os.py)",
    "=========================== short test summary info ============================",
    "FAILED test_importname.py::test_cannot_import - ImportError: cannot import na...",
])

_LONG_TB_IMPORT = "\n".join([
    "=================================== FAILURES ===================================",
    "______________________________ test_cannot_import ______________________________",
    "",
    "    def test_cannot_import():",
    ">       from os import definitely_no_such_name_xyz",
    "E       ImportError: cannot import name 'definitely_no_such_name_xyz' from 'os' (/usr/lib/os.py)",
    "",
    "test_importname.py:3: ImportError",
    "=========================== short test summary info ============================",
    "FAILED test_importname.py::test_cannot_import - ImportError: cannot import na...",
])


@pytest.mark.parametrize(
    "output, expected",
    [
        (_SHORT_TB_FAILURE, "module_not_found"),
        (_LONG_TB_FAILURE, "module_not_found"),
        (_SHORT_TB_MULTILINE, None),
        (_LONG_TB_MULTILINE, None),
    ],
    ids=[
        "short-exception", "long-exception",
        "short-continuation", "long-continuation",
    ],
)
def test_the_two_traceback_styles_are_read_the_same_way(output, expected):
    """One verdict, whatever width the traceback writes the line in.

    The interpreter's own line is the environment's complaint in both
    styles, and the continuation of a multi-line assertion is the
    test's own text in both.  These two outputs are the ones the
    machine that ran them produced; they are spelled out here so the
    verdict does not depend on the machine that runs the case.
    """
    signature = task_command_probe._classify(
        output,
        1,
        command="pytest -q",
        planned=set(),
        roots=[],
    )

    if expected is None:
        assert signature is None, signature
    else:
        assert signature is not None, "the exception was not read at all"
        assert signature["signature"] == expected, signature
        assert "definitely_no_such_module_xyz" in signature["detail"], signature


@pytest.mark.parametrize(
    "output, expected",
    [
        (_SHORT_TB_IMPORT, "import_name_missing"),
        (_LONG_TB_IMPORT, "import_name_missing"),
    ],
    ids=["short", "long"],
)
def test_the_import_branch_reads_both_traceback_styles(output, expected):
    """The second branch of the same rule, in both styles.

    ``cannot import name 'y' from 'x'`` is read off the line pytest
    wrote it on, and that line is written in the gutter of the style
    in force — so the branch that reads it has to read it in either
    width, or the finding it makes depends on the machine that ran
    the test.
    """
    signature = task_command_probe._classify(
        output,
        1,
        command="pytest -q",
        planned=set(),
        roots=[],
    )

    assert signature is not None, "the import error was not read at all"
    assert signature["signature"] == expected, signature
    assert "definitely_no_such_name_xyz" in signature["detail"], signature


@pytest.mark.parametrize("tb_style", _TB_STYLES)
@pytest.mark.parametrize(
    "source",
    [
        # A method of a class: pytest quotes the source four spaces in,
        # so the long traceback writes the exception seven spaces wide.
        "class TestThing:\n"
        "    def test_in_class(self):\n"
        "        import definitely_no_such_module_xyz\n",
        # A statement nested three levels deep: the long traceback
        # writes the exception fifteen spaces wide, not seven.
        "def test_deep():\n"
        "    for _ in range(1):\n"
        "        if True:\n"
        "            import definitely_no_such_module_xyz\n",
    ],
    ids=["class-method", "deeply-nested"],
)
def test_the_gutter_of_the_exception_line_is_not_a_fixed_width(
    workspace, tmp_path, monkeypatch, tb_style, source,
):
    """The line's shape is not a fixed number of spaces.

    The long traceback writes the exception in a gutter as wide as the
    source it quotes is indented, so the same failure arrives in
    different shapes: seven spaces for a statement in a function body,
    fifteen for one nested three levels deep.  A probe that reads one
    width reads one machine's traceback and misses another's — and the
    machine it misses is the one that runs the tests.
    """
    monkeypatch.delenv("PYTEST_ADDOPTS", raising=False)
    monkeypatch.delenv("PYTEST_PLUGINS", raising=False)
    (workspace / "test_shape.py").write_text(source, encoding="utf-8")

    report = probe_task_commands(
        _tasks(
            workspace,
            f"{sys.executable} -m pytest -q --tb={tb_style} test_shape.py",
        ),
        plan_dir=tmp_path / "plan",
    )

    assert len(report["failures"]) == 1, report
    failure = report["failures"][0]
    assert failure["matched_signature"] == "module_not_found", failure
    assert "definitely_no_such_module_xyz" in failure["detail"], failure


# ---------------------------------------------------------------------------
# The guard that promises a directory
# ---------------------------------------------------------------------------


def test_a_directory_guard_is_relaxed(workspace, tmp_path):
    """``test -d`` is relaxed like the other guards.

    The module's own docstring promises ``test -s/-f/-e/-d``; the
    guard pattern allowed only the first three, so a defect behind a
    directory guard was never seen.
    """
    report = probe_task_commands(
        _tasks(
            workspace,
            'test -d out/dir && '
            'python3 -c "import definitely_no_such_module_xyz"',
        ),
        plan_dir=tmp_path / "plan",
    )

    assert len(report["failures"]) == 1, report
    failure = report["failures"][0]
    assert failure["matched_signature"] == "module_not_found", failure


# ---------------------------------------------------------------------------
# The report on the success path
# ---------------------------------------------------------------------------


def test_the_success_path_reports_the_probe_at_warning_level(
    workspace, plan_dir, monkeypatch,
):
    """What the probe did is said at warning level, not at info.

    When the probe refuses a list, the paths its commands created
    travel in the payload.  When it refuses nothing, they travel in the
    log — and a log line nobody reads as a warning is not a warning,
    so the level is what makes the report visible.
    """
    calls = []

    class _Recorder:
        def __getattr__(self, level):
            def _record(event, message, **kwargs):
                calls.append((level, event, kwargs))
            return _record

    monkeypatch.setattr(
        tasks_generator, "get_logger", lambda plan_id=None: _Recorder()
    )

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
                "test_command": "echo T-1",
            }
        ],
    }
    gen = TasksGenerator(coding_tool=_StubCodingTool(response), plan_dir=plan_dir)

    result = gen.generate()

    assert result["tasks"][0]["id"] == "T-1"
    levels = {
        level for level, event, _kwargs in calls
        if event == "tasks_command_probe"
    }
    assert levels == {"warning"}, calls
    kwargs = next(
        kwargs for _level, event, kwargs in calls
        if event == "tasks_command_probe"
    )
    assert "side_effects" in kwargs.get("data", {}), kwargs


# ---------------------------------------------------------------------------
# A wrapper's own options
# ---------------------------------------------------------------------------
#
# A wrapper's option is not the program the command runs — and neither
# is the option's **argument**.  A probe that cannot tell ``nice -n 10
# pytest`` from ``nice -n10 pytest`` calls the argument the program.
# The missing binary is then "not in command position", the probe reads
# it as the plan's own future, and the wrapper hides the environment's
# defect — the one thing a wrapper must not do, because a wrapper runs
# the program the command names.


def test_a_wrapper_option_does_not_become_the_program():
    """The program behind a wrapper's options is the program.

    Every spelling of an option is here: the argument as a separate
    token (``nice -n 10``), attached (``nice -n10``), and after an
    equals sign (``nice --adjustment=10``) — plus the two options that
    take a **name** rather than a number (``timeout -s KILL``,
    ``env -u FOO``).
    """
    cases = (
        # the shapes that hid the binary
        "timeout -s KILL 5 definitely_no_such_binary_xyz -q tests",
        "timeout -s TERM 5 definitely_no_such_binary_xyz",
        "nice -n10 definitely_no_such_binary_xyz",
        "env -uFOO definitely_no_such_binary_xyz",
        "sh -c 'echo x | xargs -n1 definitely_no_such_binary_xyz'",
        # the spellings that were already right
        "env definitely_no_such_binary_xyz",
        "nohup definitely_no_such_binary_xyz",
        "timeout 5 definitely_no_such_binary_xyz",
        "timeout -k 1 2 definitely_no_such_binary_xyz",
        "timeout --signal=KILL 5 definitely_no_such_binary_xyz",
        "nice -n 10 definitely_no_such_binary_xyz",
        "env -u FOO definitely_no_such_binary_xyz",
        "env --unset=FOO definitely_no_such_binary_xyz",
        "sudo --user=root definitely_no_such_binary_xyz",
    )

    for command in cases:
        heads = task_command_probe._command_heads(command)
        assert "definitely_no_such_binary_xyz" in heads, (command, heads)

    # the head of the segment itself, where the command is one segment
    for command in cases:
        if "|" in command:
            continue
        assert task_command_probe._head_token(command) == (
            "definitely_no_such_binary_xyz"
        ), command


def test_a_missing_binary_behind_a_wrapper_option_is_still_reported(
    workspace, tmp_path,
):
    """A wrapper does not hide a program it could not run.

    ``nice``, ``env`` and ``xargs`` are POSIX programs, so the shell's
    own verdict is the one the executor will get — and it is the
    verdict the probe has to reach.
    """
    for command in (
        "nice -n10 definitely_no_such_binary_xyz",
        "env -uFOO definitely_no_such_binary_xyz",
        "echo x | xargs -n1 definitely_no_such_binary_xyz",
    ):
        report = probe_task_commands(
            _tasks(workspace, command),
            plan_dir=tmp_path / "plan",
        )

        assert len(report["failures"]) == 1, (command, report)
        failure = report["failures"][0]
        assert failure["matched_signature"] in {
            "exit_127", "command_not_found",
        }, (command, failure)


def test_a_missing_binary_behind_a_timeout_with_a_signal_is_still_reported(
    workspace, tmp_path,
):
    """``timeout -s KILL 5 cmd`` — the signal is not the program.

    ``timeout`` takes its signal as a separate token, and the name of
    that signal is neither an option nor a duration.  A parser that
    knows only those two words stops on ``KILL`` and calls it the
    program the command runs — and the binary that is really missing
    is then "not in command position", so the exit code is read as the
    plan's own business.
    """
    command = "timeout -s KILL 5 definitely_no_such_binary_xyz -q tests"

    assert task_command_probe._head_token(command) == (
        "definitely_no_such_binary_xyz"
    ), task_command_probe._command_heads(command)

    signature = task_command_probe._classify(
        "timeout: failed to run command 'definitely_no_such_binary_xyz':"
        " No such file or directory",
        127,
        command=command,
        planned=set(),
        roots=[],
    )
    assert signature is not None, "the timeout complaint was not read"
    assert signature["signature"] == "exit_127", signature

    if not shutil.which("timeout"):
        # ``timeout`` is not a POSIX program: where the machine has
        # none there is nothing to run, and the complaint it makes is
        # the one spelled above.
        return

    report = probe_task_commands(
        _tasks(workspace, command),
        plan_dir=tmp_path / "plan",
    )
    assert len(report["failures"]) == 1, report
    failure = report["failures"][0]
    assert failure["matched_signature"] in {
        "exit_127", "command_not_found",
    }, failure


def test_the_wrapper_spellings_that_were_already_right_stay_right(
    workspace, tmp_path,
):
    """The forms that were right before must stay right.

    A parser that took the next token for *every* option would take
    the command itself as the option's argument, and the very programs
    the probe has always found would go quiet.
    """
    for command in (
        "env definitely_no_such_binary_xyz",
        "nohup definitely_no_such_binary_xyz",
        "nice -n 10 definitely_no_such_binary_xyz",
        "env -u FOO definitely_no_such_binary_xyz",
    ):
        report = probe_task_commands(
            _tasks(workspace, command),
            plan_dir=tmp_path / "plan",
        )
        assert len(report["failures"]) == 1, (command, report)
        failure = report["failures"][0]
        assert failure["matched_signature"] in {
            "exit_127", "command_not_found",
        }, (command, failure)

    # the two spellings of ``timeout``'s own options, spelled out
    # because ``timeout`` is not a POSIX program
    for command in (
        "timeout -k 1 2 definitely_no_such_binary_xyz",
        "timeout --signal=KILL 5 definitely_no_such_binary_xyz",
    ):
        signature = task_command_probe._classify(
            "timeout: failed to run command 'definitely_no_such_binary_xyz':"
            " No such file or directory",
            127,
            command=command,
            planned=set(),
            roots=[],
        )
        assert signature is not None, (command, signature)
        assert signature["signature"] == "exit_127", (command, signature)


# ---------------------------------------------------------------------------
# The wrapper that does not name its program
# ---------------------------------------------------------------------------
#
# uutils coreutils' ``timeout`` — the one GitHub's ubuntu-26.04 runner
# carries — does not say *which* program it could not run.  It writes
# ``timeout: failed to execute process: No such file or directory``:
# the word before the colon is the wrapper's own vocabulary, not the
# name of anything.  Read as a path it is a bare name in no command
# position, so the probe calls the missing program a file of the
# plan's own, and the wrapper hides the missing program — the one thing
# a wrapper must not do.


#: The complaint uutils coreutils' ``timeout`` writes.
_UUTILS_TIMEOUT_COMPLAINT = (
    "timeout: failed to execute process: No such file or directory"
)


def test_a_wrapper_that_does_not_name_its_program_is_still_the_environments():
    """The complaint that names nothing is still the environment's.

    The exit code says the program could not be run, and the wrapper
    does not contradict it: it names nothing that could belong to the
    plan.
    """
    command = "timeout -s KILL 5 definitely_no_such_binary_xyz -q tests"

    signature, explains_exit = task_command_probe._text_signature(
        _UUTILS_TIMEOUT_COMPLAINT,
        command=command,
        planned=set(),
        roots=[],
    )
    assert signature is None, signature
    assert explains_exit is False, (
        "the wrapper's own word must not take the exit code away"
    )

    verdict = task_command_probe._classify(
        _UUTILS_TIMEOUT_COMPLAINT,
        127,
        command=command,
        planned=set(),
        roots=[],
    )
    assert verdict is not None, "the wrapper's complaint was not read"
    assert verdict["signature"] == "exit_127", verdict


def test_the_program_the_wrapper_was_asked_to_run_is_the_plans_own():
    """The other side of the same complaint: the plan's own program.

    A wrapper that could not run a script the plan has not written yet
    is the plan's business — the answer GNU's spelling gives too.  The
    program is looked for in the segment the wrapper heads, so the head
    of another segment (``cd``) does not drown it.
    """
    for command, planned in (
        ("timeout 5 ./scripts/run.sh", set()),
        ("timeout 5 scripts/run.py", set()),
        ("timeout 5 model", {"model"}),
        ("cd /somewhere && timeout 5 ./run.sh", set()),
    ):
        verdict = task_command_probe._classify(
            _UUTILS_TIMEOUT_COMPLAINT,
            127,
            command=command,
            planned=planned,
            roots=[],
        )
        assert verdict is None, (command, verdict)


def test_the_gnu_spelling_is_read_the_same_in_both_quotes():
    """GNU's wrapper names the program — in whichever quotes it uses.

    The quotes are not part of the name, and the two spellings a
    program may use (``'name'`` and ``‘name’``) have to be read alike.
    """
    for opening, closing in (("'", "'"), ("‘", "’")):
        verdict = task_command_probe._classify(
            f"timeout: failed to run command {opening}"
            f"definitely_no_such_binary_xyz{closing}:"
            f" No such file or directory",
            127,
            command=(
                "timeout -s KILL 5 definitely_no_such_binary_xyz -q tests"
            ),
            planned=set(),
            roots=[],
        )
        assert verdict is not None, (opening, verdict)
        assert verdict["signature"] == "exit_127", (opening, verdict)


def _uutils_timeout(directory: Path) -> Path:
    """A ``timeout`` that complains the way uutils coreutils does.

    It takes the wrapper's own options and its duration, then runs the
    program — and when the program cannot be executed it says so
    **without naming it**, which is the spelling the probe has to read.
    The shell's own "not found" is swallowed, because uutils' says
    nothing either.
    """
    directory.mkdir(parents=True, exist_ok=True)
    path = directory / "timeout"
    path.write_text(
        "#!/bin/sh\n"
        "while [ $# -gt 0 ]; do\n"
        "  case \"$1\" in\n"
        "    -s|--signal|-k|--kill-after) shift 2 ;;\n"
        "    -*) shift ;;\n"
        "    *) break ;;\n"
        "  esac\n"
        "done\n"
        "shift\n"
        "\"$@\" 2>/dev/null\n"
        "status=$?\n"
        "if [ \"$status\" -eq 127 ]; then\n"
        "  echo 'timeout: failed to execute process:"
        " No such file or directory' >&2\n"
        "fi\n"
        "exit $status\n",
        encoding="utf-8",
    )
    path.chmod(0o755)
    return path


def _path_with_uutils_timeout(
    directory: Path, monkeypatch,
) -> None:
    """Put a uutils-shaped ``timeout`` first on the ``PATH``."""
    _uutils_timeout(directory)
    monkeypatch.setenv(
        "PATH",
        f"{directory}{os.pathsep}{os.environ.get('PATH', '')}",
    )


def test_the_runner_that_carries_the_uutils_timeout_is_read_the_same_way(
    workspace, tmp_path, monkeypatch,
):
    """The complaint of a real ``timeout``, on the real probe path.

    The wording is the only thing that differs between the two
    ``timeout`` programs, so the machine's own is put aside and one
    that speaks like uutils' takes its place.
    """
    _path_with_uutils_timeout(tmp_path / "bin", monkeypatch)

    report = probe_task_commands(
        _tasks(
            workspace,
            "timeout -s KILL 5 definitely_no_such_binary_xyz -q tests",
        ),
        plan_dir=tmp_path / "plan",
    )

    assert len(report["failures"]) == 1, report
    failure = report["failures"][0]
    assert failure["matched_signature"] == "exit_127", failure
    assert failure["exit_code"] == 127, failure
    assert "failed to execute process" in failure["output_tail"], failure


def test_the_uutils_timeout_does_not_refuse_a_plan_that_owns_its_script(
    workspace, tmp_path, monkeypatch,
):
    """The same complaint about the plan's own script is the plan's.

    The wrapper could not run a script the plan has not written yet —
    the plan's business, not the environment's.
    """
    _path_with_uutils_timeout(tmp_path / "bin", monkeypatch)

    report = probe_task_commands(
        _tasks(workspace, "timeout 5 ./scripts/run.sh"),
        plan_dir=tmp_path / "plan",
    )

    assert report["failures"] == [], report


# ---------------------------------------------------------------------------
# The complaint that names nothing, in a command of more than one wrapper
# ---------------------------------------------------------------------------
#
# A complaint that names nothing says that **a** program could not be run
# — not which one.  So the probe asks the command which programs its
# wrappers were asked to run and judges the complaint by those: the
# plan's own script is a possible answer, and a possible answer is
# enough to leave the exit code to the plan.  The command is read
# **through** its shell wrappers too, or the shell would be the only
# program the probe ever sees — and the shell is never what went missing.


def test_the_uutils_timeout_does_not_refuse_a_plan_whose_script_is_behind_another_wrapper(
    workspace, tmp_path, monkeypatch,
):
    """Two wrapped commands, one of them the plan's own script.

    ``timeout 5 python3 -c 'print(1)' && timeout 5 ./scripts/run.sh`` —
    the plan's script is missing, and the complaint that names nothing
    says only that *a* program could not be run.  The other wrapper runs
    a program of the environment, and it must not stand in for the
    plan's own script: chaining a setup step and a test step is the
    ordinary shape of a plan, and refusing it kills a plan that is
    fine.
    """
    _path_with_uutils_timeout(tmp_path / "bin", monkeypatch)

    for command in (
        "timeout 5 python3 -c 'print(1)' && timeout 5 ./scripts/run.sh",
        "timeout 5 ./scripts/run.sh && timeout 5 python3 -c 'print(1)'",
    ):
        report = probe_task_commands(
            _tasks(workspace, command),
            plan_dir=tmp_path / "plan",
        )

        assert report["failures"] == [], (command, report)


def test_the_nested_wrapper_of_a_plan_owned_script_is_the_plans_own(
    workspace, tmp_path, monkeypatch,
):
    """The wrapper inside a shell wrapper is read **through** the shell.

    ``timeout 5 bash -c 'timeout 5 ./run.sh'`` asks the outer wrapper for
    ``bash`` and the inner one for ``./run.sh``.  A probe that stops at
    the shell answers the complaint with the shell — a program that is
    there — and refuses a plan whose own script is missing.
    """
    _path_with_uutils_timeout(tmp_path / "bin", monkeypatch)

    for command in (
        "timeout 5 bash -c 'timeout 5 ./run.sh'",
        "env FOO=1 bash -c 'timeout 5 ./run.sh'",
    ):
        report = probe_task_commands(
            _tasks(workspace, command),
            plan_dir=tmp_path / "plan",
        )

        assert report["failures"] == [], (command, report)


def test_the_ambiguous_complaint_is_left_to_the_plan(
    workspace, tmp_path, monkeypatch,
):
    """The complaint that names nothing, with the plan's own program in it.

    The complaint does not say which wrapper's program went missing.
    When one of the programs a wrapper was asked to run is a name this
    plan owns, that program is a possible answer — and the gate refuses
    only what is **clearly** the environment's.  So the exit code is
    read as the plan's business.
    """
    _path_with_uutils_timeout(tmp_path / "bin", monkeypatch)

    report = probe_task_commands(
        _tasks(
            workspace,
            "timeout 5 python3 -c 'print(1)' && timeout 5 mytool",
            files_to_modify=["tools/mytool"],
        ),
        plan_dir=tmp_path / "plan",
    )

    assert report["failures"] == [], report


def test_the_complaint_that_leaves_no_plan_owned_candidate_is_the_environments(
    workspace, tmp_path, monkeypatch,
):
    """Every program a wrapper was asked to run is the environment's.

    The other side of the same line: when **all** of them are programs
    of the environment, whichever one went missing is the environment's,
    and the exit code says exactly that.  The complaint is read
    fail-open only where the plan's own program is a possible answer —
    which is the whole difference between the two spellings of this
    case.
    """
    _path_with_uutils_timeout(tmp_path / "bin", monkeypatch)

    report = probe_task_commands(
        _tasks(
            workspace,
            "timeout 5 python3 -c 'print(1)' &&"
            " timeout 5 definitely_no_such_binary_xyz",
        ),
        plan_dir=tmp_path / "plan",
    )

    assert len(report["failures"]) == 1, report
    failure = report["failures"][0]
    assert failure["matched_signature"] == "exit_127", failure


def test_a_missing_binary_behind_a_nested_wrapper_is_still_reported(
    workspace, tmp_path, monkeypatch,
):
    """The wrapper inside a shell wrapper still hides nothing.

    ``timeout 5 bash -c 'timeout 5 missing_tool'`` — the program the
    inner wrapper could not run is the environment's, and reading
    through the shell must not lose it.
    """
    _path_with_uutils_timeout(tmp_path / "bin", monkeypatch)

    report = probe_task_commands(
        _tasks(
            workspace,
            "timeout 5 bash -c 'timeout 5 definitely_no_such_binary_xyz'",
        ),
        plan_dir=tmp_path / "plan",
    )

    assert len(report["failures"]) == 1, report
    failure = report["failures"][0]
    assert failure["matched_signature"] == "exit_127", failure


def test_a_missing_binary_behind_an_assigned_wrapper_is_still_reported(
    workspace, tmp_path, monkeypatch,
):
    """``env FOO=1 timeout 5 missing_tool`` — the assignment is not it.

    The assignment is the wrapper's own argument and the missing binary
    is the program it was asked to run, so the exit code is the
    environment's.
    """
    _path_with_uutils_timeout(tmp_path / "bin", monkeypatch)

    report = probe_task_commands(
        _tasks(
            workspace,
            "env FOO=1 timeout 5 definitely_no_such_binary_xyz",
        ),
        plan_dir=tmp_path / "plan",
    )

    assert len(report["failures"]) == 1, report
    failure = report["failures"][0]
    assert failure["matched_signature"] == "exit_127", failure


def test_the_gnu_spelling_of_the_mixed_command_is_read_the_same_way():
    """GNU's ``timeout`` names the program; the mixed command reads alike.

    The two ``timeout`` programs disagree in their wording, and the
    probe has to give the same answer for both: the program GNU names is
    the plan's own script, so the plan is not refused.
    """
    verdict = task_command_probe._classify(
        "timeout: failed to run command './scripts/run.sh':"
        " No such file or directory",
        127,
        command=(
            "timeout 5 python3 -c 'print(1)' && timeout 5 ./scripts/run.sh"
        ),
        planned=set(),
        roots=[],
    )
    assert verdict is None, verdict


# ---------------------------------------------------------------------------
# The complaint a test captures
# ---------------------------------------------------------------------------
#
# A test run's output is the test's own text.  pytest prints what the
# test captured under a header of its own, and there the interpreter's
# line reads exactly like the interpreter's line — ``<python>: No
# module named <x>`` — so only pytest's **own** rendering may be read
# as a signature.


@pytest.mark.parametrize("tb_style", _TB_STYLES)
def test_the_complaint_a_test_captured_is_not_the_environment(
    workspace, tmp_path, monkeypatch, tb_style,
):
    """A failing test's captured output is the test's own text.

    A test that runs ``python -m <missing>`` and asserts on the result
    is an error path — the feature the plan is about.  pytest captures
    the subprocess's complaint and prints it under "Captured stderr
    call", where it reads exactly like the interpreter's own line.
    Reading that as the environment's complaint refuses the very plans
    that test an error path.

    The captured line carries no ``E`` in front of it in either
    traceback style, so it is the test's text in either style.
    """
    monkeypatch.delenv("PYTEST_ADDOPTS", raising=False)
    monkeypatch.delenv("PYTEST_PLUGINS", raising=False)
    (workspace / "test_captured.py").write_text(
        "import subprocess, sys\n"
        "\n"
        "def test_cli_reports_missing_plugin():\n"
        "    result = subprocess.run(\n"
        "        [sys.executable, '-m', 'definitely_no_such_plugin_xyz'],\n"
        "    )\n"
        "    assert result.returncode == 2\n",
        encoding="utf-8",
    )

    # The complaint really is in the output, and pytest really did mark
    # the run as a test run — otherwise the case below would pass for
    # the wrong reason.
    direct = subprocess.run(
        [
            sys.executable, "-m", "pytest", "-q", f"--tb={tb_style}",
            "test_captured.py",
        ],
        cwd=str(workspace), capture_output=True, text=True,
    )
    assert "Captured stderr call" in direct.stdout, direct.stdout
    assert "No module named definitely_no_such_plugin_xyz" in direct.stdout, (
        direct.stdout
    )

    report = probe_task_commands(
        _tasks(
            workspace,
            f"{sys.executable} -m pytest -q --tb={tb_style} test_captured.py",
        ),
        plan_dir=tmp_path / "plan",
    )

    assert report["probed"] == 1, report
    assert report["failures"] == [], report


def test_the_module_signatures_that_must_still_be_read(
    workspace, tmp_path, monkeypatch,
):
    """Three shapes, one rule: only pytest's own rendering counts.

    * a test that cannot import what it needs — pytest's ``E`` line;
    * a collection error — pytest's ``E`` line, in its own section;
    * ``python -m <missing>`` outside a test run — the interpreter's
      own line, which stands on its own.
    """
    monkeypatch.delenv("PYTEST_ADDOPTS", raising=False)
    monkeypatch.delenv("PYTEST_PLUGINS", raising=False)

    (workspace / "test_import.py").write_text(
        "def test_import():\n"
        "    import definitely_no_such_third_party_xyz\n",
        encoding="utf-8",
    )
    report = probe_task_commands(
        _tasks(
            workspace,
            f"{sys.executable} -m pytest -q --tb=long test_import.py",
        ),
        plan_dir=tmp_path / "plan",
    )
    assert len(report["failures"]) == 1, report
    failure = report["failures"][0]
    assert failure["matched_signature"] == "module_not_found", failure
    assert "definitely_no_such_third_party_xyz" in failure["detail"], failure

    (workspace / "test_collect.py").write_text(
        "import definitely_no_such_collection_module_xyz\n",
        encoding="utf-8",
    )
    report = probe_task_commands(
        _tasks(
            workspace,
            f"{sys.executable} -m pytest -q --tb=long test_collect.py",
        ),
        plan_dir=tmp_path / "plan",
    )
    assert len(report["failures"]) == 1, report
    failure = report["failures"][0]
    assert failure["matched_signature"] == "module_not_found", failure
    assert (
        "definitely_no_such_collection_module_xyz" in failure["detail"]
    ), failure

    report = probe_task_commands(
        _tasks(
            workspace,
            f"{sys.executable} -m definitely_no_such_module_runner_xyz",
        ),
        plan_dir=tmp_path / "plan",
    )
    assert len(report["failures"]) == 1, report
    failure = report["failures"][0]
    assert failure["matched_signature"] == "module_not_found", failure
    assert "definitely_no_such_module_runner_xyz" in failure["detail"], failure
