"""Does a task's declaration cover the files its own test commands produce?

The incident this rule was written for (2026-12-30): a task's
``test_command`` re-ran a pipeline that rewrote eleven files under
``rounds/round36/`` — three rendered PNGs among them — while the task's
``files_to_modify`` named five entries and none of the PNGs.  The
execution-time undeclared-write gate (``agent.excess_declared_paths``)
judged the PNGs out of bounds, rolled the attempt back, and the task
failed *after* doing all the work.

The failure was not found at generation time because nothing compared a
task's declaration with the paths its own commands name.  This file pins
that comparison, in the two places it has to be real:

1. **the rule** — a path a command names that is absent from the
   checkout is a path the task is expected to produce, and the task's
   ``files_to_modify`` has to cover it (a file claim, or a directory
   claim ``dir/`` — the same coverage rule the execution gate uses);
2. **the two lanes** — the generated lane (``POST /api/tasks/{id}/
   generate``) and the fast lane (``POST /api/plan/import``) both run
   the same gate, and both turn a gap into a 422.

The rule is deliberately conservative.  A path that is already on disk is
an INPUT, not something the task produces, so it is never reported; a
command token that is not a project-relative path (a flag, a URL, an
absolute path, a variable, a quoted program) is not a candidate at all;
and a path the runtime owns (``plans/``, ``tmp/``, a virtualenv, a cache
directory) is never a deliverable.
"""

from __future__ import annotations

import json
import sys
from pathlib import Path
from typing import Any, Dict, List, Optional

import pytest

_BACKEND_DIR = Path(__file__).resolve().parents[2]
if str(_BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(_BACKEND_DIR))

import task_declared_coverage  # noqa: E402
from tasks_generator import TasksGenerationError, TasksGenerator  # noqa: E402


# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------


@pytest.fixture
def repo(tmp_path: Path) -> Path:
    """A checkout with one source file, one README and an empty output
    directory."""
    root = tmp_path / "checkout"
    (root / "backend").mkdir(parents=True)
    (root / "backend" / "agent.py").write_text("# x\n", encoding="utf-8")
    (root / "README.md").write_text("# readme\n", encoding="utf-8")
    (root / "out").mkdir()
    return root


def _task(**overrides: Any) -> Dict[str, Any]:
    task: Dict[str, Any] = {
        "id": "2-1",
        "title": "render the face",
        "description": "render the face canvas",
        "test_command": "",
        "files_to_modify": [],
        "depends_on": [],
    }
    task.update(overrides)
    return task


def _gaps(repo: Path, *tasks: Dict[str, Any]) -> List[Any]:
    """The coverage gaps of ``tasks``, all against ``repo``."""
    return task_declared_coverage.declared_coverage_gaps(
        list(tasks),
        project_dir_of=lambda _task: str(repo),
    )


# ---------------------------------------------------------------------------
# (a) an uncovered artefact is reported
# ---------------------------------------------------------------------------


def test_an_uncovered_artefact_is_reported(repo: Path) -> None:
    """The command names a file the task is expected to produce, and the
    declaration does not cover it."""
    gaps = _gaps(repo, _task(
        files_to_modify=["out/a.txt"],
        test_command="test -s out/b.png",
    ))

    assert [g.path for g in gaps] == ["out/b.png"]
    assert gaps[0].task_id == "2-1"
    assert "out/" in gaps[0].suggestion, (
        "the report has to say what to do about it — add the file, or "
        "declare the directory"
    )
    # The sentence a caller reads names the task, the path and the fix.
    assert "task 2-1" in gaps[0].message
    assert "out/b.png" in gaps[0].message
    assert "files_to_modify" in gaps[0].message


def test_a_declared_artefact_is_not_reported(repo: Path) -> None:
    """Same command, same checkout: only the declaration differs."""
    gaps = _gaps(repo, _task(
        files_to_modify=["out/b.png"],
        test_command="test -s out/b.png",
    ))

    assert gaps == []


# ---------------------------------------------------------------------------
# (b) a directory claim covers the whole subtree
# ---------------------------------------------------------------------------


def test_a_directory_claim_covers_the_artefact(repo: Path) -> None:
    """``out/`` covers ``out/b.png`` — the same coverage rule the
    execution-time undeclared-write gate applies."""
    gaps = _gaps(repo, _task(
        files_to_modify=["out/"],
        test_command="test -s out/b.png",
    ))

    assert gaps == []


def test_a_directory_claim_does_not_cover_a_sibling_tree(repo: Path) -> None:
    """The boundary is the path separator, not a bare prefix."""
    gaps = _gaps(repo, _task(
        files_to_modify=["out/"],
        test_command="test -s out2/b.png",
    ))

    assert [g.path for g in gaps] == ["out2/b.png"]


# ---------------------------------------------------------------------------
# (c) a path that is already on disk is an input
# ---------------------------------------------------------------------------


def test_an_existing_path_is_an_input_not_a_gap(repo: Path) -> None:
    """``README.md`` exists, so the command reads it — the task does not
    produce it and owes nothing for it."""
    gaps = _gaps(repo, _task(
        files_to_modify=["backend/agent.py"],
        test_command="test -f README.md",
    ))

    assert gaps == []


def test_an_existing_directory_is_an_input_not_a_gap(repo: Path) -> None:
    """A directory that exists is not something the task has to declare."""
    gaps = _gaps(repo, _task(
        files_to_modify=["backend/agent.py"],
        test_command="ls backend",
    ))

    assert gaps == []


# ---------------------------------------------------------------------------
# (d) a declared path is never a gap, present or absent
# ---------------------------------------------------------------------------


def test_a_declared_path_is_never_a_gap(repo: Path) -> None:
    """Declared and absent: the task is expected to create it, and it said
    so.  Declared and present: it said so either way."""
    absent = _gaps(repo, _task(
        files_to_modify=["backend/new_module.py"],
        test_command="test -s backend/new_module.py",
    ))
    present = _gaps(repo, _task(
        files_to_modify=["backend/agent.py"],
        test_command="test -s backend/agent.py",
    ))

    assert absent == []
    assert present == []


# ---------------------------------------------------------------------------
# (e) a glob is judged by the directory it names
# ---------------------------------------------------------------------------


def test_a_glob_covered_by_a_directory_claim_is_not_reported(
    repo: Path,
) -> None:
    """``rounds/round36/*.png`` names files in ``rounds/round36/``; a
    directory claim over that directory covers them."""
    gaps = _gaps(repo, _task(
        files_to_modify=["rounds/round36/"],
        test_command="test -s rounds/round36/*.png",
    ))

    assert gaps == []


def test_a_glob_with_no_covering_claim_is_reported(repo: Path) -> None:
    """The same glob, uncovered: the directory it names has to be
    declared."""
    gaps = _gaps(repo, _task(
        files_to_modify=["model.py"],
        test_command="test -s rounds/round36/*.png",
    ))

    assert [g.path for g in gaps] == ["rounds/round36"]
    assert "rounds/round36/" in gaps[0].suggestion


def test_a_glob_that_matches_existing_files_is_an_input(repo: Path) -> None:
    """A glob that already matches files on disk reads them — it does not
    ask the task to produce anything."""
    (repo / "renders").mkdir()
    (repo / "renders" / "a.png").write_bytes(b"x")

    gaps = _gaps(repo, _task(
        files_to_modify=["backend/agent.py"],
        test_command="test -s renders/*.png",
    ))

    assert gaps == []


# ---------------------------------------------------------------------------
# The tokens that are not project-relative paths
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "command",
    [
        "pytest --verbose -k test_name",
        "pytest --cov=backend/app",
        "curl -s https://example.com/data.json",
        "pytest /abs/path/tests/test_x.py",
        "pytest $HOME/tests/test_x.py",
        "pytest ${OUT_DIR}/result.json",
        "python3 -c \"import json; print(json.load(open('out/b.png')))\"",
    ],
    ids=[
        "flag", "flag-with-value", "url", "absolute", "variable",
        "braced-variable", "quoted-program",
    ],
)
def test_a_token_that_is_not_a_project_path_is_not_a_candidate(
    repo: Path, command: str
) -> None:
    """Only a project-relative path can be a candidate.  Everything else
    a command carries — flags, URLs, absolute paths, variables, a quoted
    program — is not one, and reporting it would be a false alarm."""
    gaps = _gaps(repo, _task(
        files_to_modify=["backend/agent.py"],
        test_command=command,
    ))

    assert gaps == [], f"{command!r} produced {gaps!r}"


def test_a_directory_the_task_writes_in_is_covered_by_a_file_in_it(
    repo: Path,
) -> None:
    """A command naming a directory says where the task works, not which
    file in there it writes — so a declaration that reaches INTO that
    directory is enough."""
    gaps = _gaps(repo, _task(
        files_to_modify=["tests/test_new.py"],
        test_command="pytest tests/",
    ))

    assert gaps == []


def test_a_directory_nobody_declared_is_reported(repo: Path) -> None:
    """The other half of the rule: a directory the task works in, with
    nothing of the task's inside it, is a gap."""
    gaps = _gaps(repo, _task(
        files_to_modify=["backend/agent.py"],
        test_command="pytest tests/",
    ))

    assert [g.path for g in gaps] == ["tests/"]


def test_a_command_that_cd_s_resolves_against_that_directory(
    repo: Path,
) -> None:
    """``cd frontend-app && pytest tests/x.spec.ts`` — the path is relative
    to the directory the command changed into, not to the checkout root."""
    (repo / "frontend-app").mkdir()
    (repo / "frontend-app" / "tests").mkdir()

    gaps = _gaps(repo, _task(
        files_to_modify=["backend/agent.py"],
        test_command="cd frontend-app && pytest tests/x.spec.ts",
    ))

    assert [g.path for g in gaps] == ["frontend-app/tests/x.spec.ts"]


# ---------------------------------------------------------------------------
# The directory a command moves into
# ---------------------------------------------------------------------------


def test_the_directory_a_command_moves_into_is_not_a_candidate(
    repo: Path,
) -> None:
    """``cd backend/app && pytest tests/test_x.py`` — the directory the
    command moves into is where it RUNS, not a path the task produces.

    Counting it as a candidate reported it twice — once as itself and once
    joined onto the directory it names — and the second spelling,
    ``backend/app/backend/app``, exists nowhere.  A legal task was
    refused with a gap on a path no one ever wrote.
    """
    app = repo / "backend" / "app"
    (app / "tests").mkdir(parents=True)
    (app / "tests" / "test_x.py").write_text("# x\n", encoding="utf-8")

    gaps = _gaps(repo, _task(
        files_to_modify=["backend/app/agent.py"],
        test_command="cd backend/app && pytest tests/test_x.py",
    ))

    assert gaps == [], f"the cd target was judged a candidate: {gaps!r}"


def test_a_cd_target_with_a_trailing_slash_names_the_same_directory(
    repo: Path,
) -> None:
    """``cd backend/ && pytest tests/test_chart.py`` — the trailing slash
    does not make it a different directory."""
    gaps = _gaps(repo, _task(
        files_to_modify=["backend/tests/test_chart.py"],
        test_command="cd backend/ && pytest tests/test_chart.py",
    ))

    assert gaps == []


def test_a_cd_target_spelled_with_a_dot_slash_names_the_same_directory(
    repo: Path,
) -> None:
    """``cd ./backend && pytest tests/test_chart.py`` — ``./backend`` and
    ``backend`` are one directory, and the path under it is one path."""
    gaps = _gaps(repo, _task(
        files_to_modify=["backend/tests/test_chart.py"],
        test_command="cd ./backend && pytest tests/test_chart.py",
    ))

    assert gaps == []


def test_a_cd_into_the_project_root_resolves_to_the_checkout_root(
    repo: Path,
) -> None:
    """``cd . && pytest backend/tests/test_chart.py`` — ``.`` is the
    project root, so the path is the one the declaration names."""
    gaps = _gaps(repo, _task(
        files_to_modify=["backend/tests/test_chart.py"],
        test_command="cd . && pytest backend/tests/test_chart.py",
    ))

    assert gaps == []


def test_a_path_under_a_cd_ed_directory_is_still_reported_when_uncovered(
    repo: Path,
) -> None:
    """The negative control: dropping the cd target must not silence a
    real gap.  The path the command names is reported — once, under the
    directory it resolves against."""
    (repo / "backend" / "app").mkdir(parents=True)

    gaps = _gaps(repo, _task(
        files_to_modify=["backend/agent.py"],
        test_command="cd backend/app && pytest tests/test_x.py",
    ))

    assert [g.path for g in gaps] == ["backend/app/tests/test_x.py"]


def test_a_glob_is_covered_by_a_file_claim_inside_the_directory_it_names(
    repo: Path,
) -> None:
    """``pytest tests/*.py`` names a directory, and a declaration that
    reaches INTO that directory covers it — the same criterion the plain
    directory branch applies."""
    gaps = _gaps(repo, _task(
        files_to_modify=["tests/test_new.py"],
        test_command="pytest tests/*.py",
    ))

    assert gaps == []


def test_a_cd_without_a_target_leaves_the_next_path_alone(repo: Path) -> None:
    """``cd && tests/run.sh`` — a ``cd`` with no target has no target to
    drop, so the path that follows it is still read."""
    gaps = _gaps(repo, _task(
        files_to_modify=["backend/agent.py"],
        test_command="cd && tests/run.sh",
    ))

    assert [g.path for g in gaps] == ["tests/run.sh"]


def test_a_flag_without_its_program_does_not_swallow_the_next_segment(
    repo: Path,
) -> None:
    """``python -c && out/result.json`` — the ``-c`` has no program, so
    the path in the next segment is still read."""
    gaps = _gaps(repo, _task(
        files_to_modify=["backend/agent.py"],
        test_command="python -c && out/result.json",
    ))

    assert [g.path for g in gaps] == ["out/result.json"]


# ---------------------------------------------------------------------------
# The directory the command runs in, when the command arrives with a prefix
# ---------------------------------------------------------------------------


#: The command the pipeline really sends: the venv injection
#: (``tasks_generator._rewrite_cmd``) puts ``source <venv> && `` in front of
#: the task's own command, and both doors run ``validate_workspace`` before
#: ``harden_for_execution`` — so the ``cd`` is in the SECOND segment.
PREFIXED_COMMAND = (
    "source /proj/venv1/bin/activate && cd backend && "
    "pytest tests/test_chart.py"
)


def test_a_cd_behind_a_prefix_resolves_the_paths_under_it(repo: Path) -> None:
    """``source <venv> && cd backend && pytest tests/test_chart.py`` — the
    path is ``backend/tests/test_chart.py``, because that is where the
    command runs.

    Reading the directory off the head of the command alone resolved the
    path against the checkout root and reported a gap on
    ``tests/test_chart.py`` — a false alarm on a legal task.
    """
    gaps = _gaps(repo, _task(
        files_to_modify=["backend/tests/"],
        test_command=PREFIXED_COMMAND,
    ))

    assert gaps == [], f"the prefixed command produced {gaps!r}"


def test_a_cd_behind_a_prefix_is_not_hidden_by_a_claim_on_the_wrong_root(
    repo: Path,
) -> None:
    """The negative control for the same command: the declaration has to
    name the directory the command runs in.

    A claim on ``tests/`` covers a file at ``tests/test_chart.py``; the
    command runs in ``backend/``, so the file it names is
    ``backend/tests/test_chart.py`` and the claim does not cover it.  The
    gap has to name the file the command really writes.
    """
    gaps = _gaps(repo, _task(
        files_to_modify=["tests/"],
        test_command=PREFIXED_COMMAND,
    ))

    assert [g.path for g in gaps] == ["backend/tests/test_chart.py"]


@pytest.mark.parametrize("cd_form", ["cd -P backend", "cd -- backend"])
def test_a_cd_flag_is_not_the_directory(repo: Path, cd_form: str) -> None:
    """``cd -P backend`` / ``cd -- backend`` — the flag says how the shell
    resolves the directory, not which directory it is.

    Reading the flag as the directory produced a path like
    ``-P/tests/test_chart.py``, which exists nowhere.
    """
    gaps = _gaps(repo, _task(
        files_to_modify=["backend/tests/"],
        test_command=f"{cd_form} && pytest tests/test_chart.py",
    ))

    assert gaps == [], f"{cd_form!r} produced {gaps!r}"


# ---------------------------------------------------------------------------
# A cd this rule cannot place must not void the command
# ---------------------------------------------------------------------------


def test_a_cd_back_to_the_root_does_not_void_the_paths_before_it(
    repo: Path,
) -> None:
    """``cd backend && pytest tests/test_chart.py && cd ..`` — the path
    the command named is still reported.

    A ``cd`` this rule cannot place used to void the WHOLE command: the
    paths already resolved were discarded and the ones after it were
    never judged, so a task whose command names an undeclared path was
    let through — the incident this rule was written for.
    """
    gaps = _gaps(repo, _task(
        files_to_modify=["backend/agent.py"],
        test_command="cd backend && pytest tests/test_chart.py && cd ..",
    ))

    assert [g.path for g in gaps] == ["backend/tests/test_chart.py"]


def test_a_cd_up_one_level_resolves_against_the_running_base(
    repo: Path,
) -> None:
    """``cd backend && cd ../ && pytest tests/test_chart.py`` — ``..`` out
    of ``backend`` is the project root, so the path is the one the
    declaration would have to name."""
    gaps = _gaps(repo, _task(
        files_to_modify=["backend/agent.py"],
        test_command="cd backend && cd ../ && pytest tests/test_chart.py",
    ))

    assert [g.path for g in gaps] == ["tests/test_chart.py"]


def test_a_cd_up_and_across_resolves_against_the_running_base(
    repo: Path,
) -> None:
    """``cd backend && cd ../frontend-app && npx vitest run
    tests/x.spec.ts`` — the directory is ``frontend-app``, and the path
    under it is the one the declaration would have to name."""
    gaps = _gaps(repo, _task(
        files_to_modify=["backend/agent.py"],
        test_command=(
            "cd backend && cd ../frontend-app && npx vitest run "
            "tests/x.spec.ts"
        ),
    ))

    assert [g.path for g in gaps] == ["frontend-app/tests/x.spec.ts"]


# ---------------------------------------------------------------------------
# A subshell is a scope
# ---------------------------------------------------------------------------


def test_a_subshell_does_not_move_the_shell_that_ran_it(repo: Path) -> None:
    """``(cd backend && pytest tests/test_chart.py) && pytest
    tests/test_other.py`` — the subshell's ``cd`` is its own; the second
    pytest runs at the root.

    The directory used to leak past the closing parenthesis, and the
    path the command really named at the root was never judged.
    """
    gaps = _gaps(repo, _task(
        files_to_modify=["backend/tests/"],
        test_command=(
            "(cd backend && pytest tests/test_chart.py) && "
            "pytest tests/test_other.py"
        ),
    ))

    assert [g.path for g in gaps] == ["tests/test_other.py"]


# ---------------------------------------------------------------------------
# The forms a cd hides behind
# ---------------------------------------------------------------------------


def test_an_assignment_in_front_of_a_cd_does_not_hide_it(repo: Path) -> None:
    """``FOO=1 cd backend && pytest tests/test_chart.py`` — the shell runs
    the command with the variable set, and the command still moves."""
    gaps = _gaps(repo, _task(
        files_to_modify=["backend/tests/"],
        test_command="FOO=1 cd backend && pytest tests/test_chart.py",
    ))

    assert gaps == [], f"the assignment hid the cd: {gaps!r}"


def test_a_cd_to_the_previous_directory_is_not_a_false_gap(repo: Path) -> None:
    """``cd backend && cd - && pytest backend/tests/test_chart.py`` — the
    previous directory is not knowable here, so the paths after it are
    not judged rather than judged against the wrong root.

    Reading ``-`` as a flag left the base where it was and produced
    ``backend/backend/tests/test_chart.py``.
    """
    gaps = _gaps(repo, _task(
        files_to_modify=["backend/tests/"],
        test_command="cd backend && cd - && pytest backend/tests/test_chart.py",
    ))

    assert gaps == [], f"the cd to the previous directory produced {gaps!r}"


def test_a_runtime_path_is_never_a_deliverable(repo: Path) -> None:
    """The runtime's own directories are not the task's output."""
    gaps = _gaps(repo, _task(
        files_to_modify=["backend/agent.py"],
        test_command="cat plans/some-plan/tasks.json",
    ))

    assert gaps == []


def test_a_task_without_a_usable_declaration_is_not_checked(
    repo: Path,
) -> None:
    """A sentinel declaration claims nothing, so there is nothing to
    compare against — and a read-only task that reads a file is fine."""
    gaps = _gaps(repo, _task(
        files_to_modify=["__UNKNOWN_MODIFICATIONS__"],
        test_command="test -s out/b.png",
    ))

    assert gaps == []


# ---------------------------------------------------------------------------
# The shared gate both lanes run
# ---------------------------------------------------------------------------


def _declared_task(repo: Path, **overrides: Any) -> Dict[str, Any]:
    task = _task(
        files_to_modify=["backend/agent.py"],
        test_command="test -s out/b.png",
        project_dir=str(repo),
    )
    task.update(overrides)
    return task


def test_the_shared_gate_refuses_a_list_with_a_coverage_gap(
    repo: Path,
) -> None:
    """``harden_for_execution`` is the gate both lanes run; it refuses a
    list whose declaration does not cover what the commands produce."""
    generator = TasksGenerator.__new__(TasksGenerator)
    data = {"tasks": [_declared_task(repo)]}

    with pytest.raises(TasksGenerationError) as excinfo:
        generator.harden_for_execution(data)

    payload = excinfo.value.error_payload
    assert payload["error_type"] == "declared_coverage_gap"
    assert payload["gaps"][0]["task_id"] == "2-1"
    assert payload["gaps"][0]["path"] == "out/b.png"


def test_the_shared_gate_accepts_a_covered_list(repo: Path) -> None:
    """The positive control: the same list with the artefact declared
    passes the gate."""
    generator = TasksGenerator.__new__(TasksGenerator)
    data = {"tasks": [_declared_task(
        repo,
        files_to_modify=["backend/agent.py", "out/b.png"],
    )]}

    out = generator.harden_for_execution(data)

    assert out["tasks"][0]["id"] == "2-1"


# ---------------------------------------------------------------------------
# (f) both lanes run the gate
# ---------------------------------------------------------------------------


def test_the_prompt_rule_reaches_both_lanes(tmp_path: Path) -> None:
    """The prompt channel: the rule that asks for the artefacts is in the
    system instruction BOTH doors send — the generated lane's and the
    import lane's.

    Asserted against the two prompt builders rather than against the
    constant, because a rule in the constant that one door does not send
    is a rule the model never reads.
    """
    generator = TasksGenerator(coding_tool=None, plan_dir=tmp_path)

    _prompt, plan_system = generator._build_plan_prompts(None)
    _prompt, import_system = generator._build_import_prompts(None)

    for label, system in (("plan", plan_system), ("import", import_system)):
        assert "files_to_modify" in system
        assert "undeclared_write" in system, (
            f"the {label} lane's prompt does not say why the artefacts have "
            f"to be declared"
        )
        assert "rounds/round36/" in system, (
            f"the {label} lane's prompt does not show the directory claim"
        )


def test_the_import_lane_refuses_a_list_with_a_coverage_gap(
    repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """``POST /api/plan/import`` runs the real generator and the real
    gate: a list whose declaration misses what its own command produces
    is a 422."""
    server = pytest.importorskip("server")
    from fastapi.testclient import TestClient

    from request_guard import REQUEST_HEADER, REQUEST_HEADER_VALUE

    class _FakeCodingTool:
        """Answers the generator's two questions with one task list."""

        def __init__(self) -> None:
            self._reply = {
                "requirement": "render the face canvas",
                "tasks": [{
                    "id": "T1",
                    "title": "render the face",
                    "description": "render the face canvas",
                    "files_to_modify": ["backend/agent.py"],
                    "test_command": "test -s out/b.png",
                }],
            }

        def query_json(self, prompt: str, system_instruction: str = "") -> dict:
            return self._reply

        def query(self, prompt: str) -> str:
            return json.dumps(
                {"findings": [], "fixed_content": self._reply},
                ensure_ascii=False,
            )

    monkeypatch.setenv("PDT_DISABLE_FALSIFIABILITY_PROBE", "1")
    monkeypatch.setattr(
        server, "create_coding_tool", lambda *a, **k: _FakeCodingTool()
    )

    client = TestClient(server.app)
    response = client.post(
        "/api/plan/import",
        json={"project_dir": str(repo), "content": "render the face"},
        headers={REQUEST_HEADER: REQUEST_HEADER_VALUE},
    )

    assert response.status_code == 422, response.text
    payload = response.json()["error_payload"]
    assert payload["error_type"] == "declared_coverage_gap"
    assert payload["gaps"][0]["path"] == "out/b.png"


def test_the_generate_lane_refuses_a_list_with_a_coverage_gap(
    repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """``POST /api/tasks/{plan_id}/generate`` runs the same gate: the
    generated lane is not a second door with a weaker contract.

    The generator is the real one — only ``generate()`` is replaced, so
    the gate that runs is the production gate.
    """
    server = pytest.importorskip("server")
    from fastapi.testclient import TestClient

    from routes import phases as phases_routes

    class _GapGenerator(TasksGenerator):
        """The real generator with the synthesis replaced."""

        def __init__(self, coding_tool, plan_dir, **kwargs) -> None:
            self.plan_dir = Path(plan_dir)

        def generate(self, session: Any = None) -> Dict[str, Any]:
            return {
                "requirement": "render the face canvas",
                "tasks": [{
                    "id": "T1",
                    "title": "render the face",
                    "description": "render the face canvas",
                    "files_to_modify": ["backend/agent.py"],
                    "test_command": "test -s out/b.png",
                    "project_dir": str(repo),
                }],
            }

    monkeypatch.setattr(phases_routes, "TasksGenerator", _GapGenerator)

    plan_id = "declared-coverage-plan"
    plan_dir = Path(server.PLANS_DIR) / plan_id
    plan_dir.mkdir(parents=True, exist_ok=True)

    client = TestClient(server.app)
    response = client.post(f"/api/tasks/{plan_id}/generate")

    assert response.status_code == 422, response.text
    payload = response.json()["error_payload"]
    assert payload["error_type"] == "declared_coverage_gap"
    assert payload["gaps"][0]["path"] == "out/b.png"
