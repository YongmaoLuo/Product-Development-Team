"""Unit tests for the coding-tool cwd resolution chain (plan task 2).

Why this file exists
--------------------

The three generation endpoints (``generate_arch`` /
``generate_test_design`` / ``generate_tasks``) run BEFORE the plan is
started.  The execution state therefore usually has no ``project_dir``
yet, and the tool's root fell back to the plan's own directory — a
directory that holds no source at all, so the agent's Read/Grep/Glob
saw nothing and the generation had no repository to ground itself in.

The chain the plan's own documents declare is:

    explicit ``project_dir``
      → the plan's DECLARED workspace (the first one that exists)
      → the execution state's ``project_dir``
      → the plan's own directory

Each rung is pinned by one test below.  The declared-workspace rung is
read from the plan's real ``prd.json`` — the same file the rest of the
backend reads the declaration from — so these tests write one rather
than stubbing the lookup.
"""

import json
from pathlib import Path


def _server_and_phases():
    """``server`` first, then ``routes.phases``.

    ``server`` seeds ``sys.modules`` and imports ``routes.phases`` itself
    at the bottom, so the other order would re-enter a half-initialised
    module.
    """
    import server  # noqa: F401
    from routes import phases

    return server, phases


def _write_prd(plan_dir: Path, constraints) -> None:
    """Write the plan's ``prd.json`` carrying the given ``constraints``."""
    plan_dir.mkdir(parents=True, exist_ok=True)
    (plan_dir / "prd.json").write_text(
        json.dumps({"title": "plan under test", "constraints": constraints}),
        encoding="utf-8",
    )


def test_explicit_project_dir_wins(monkeypatch, tmp_path):
    """An explicit ``project_dir`` beats the declaration and the state.

    The caller naming a tree is the strongest statement there is; the
    declared workspace and the execution state only fill a gap the
    caller left open.
    """
    server, phases = _server_and_phases()

    plan_dir = tmp_path / "plan"
    declared = tmp_path / "declared"
    declared.mkdir()
    _write_prd(plan_dir, {"target_project_dir": str(declared)})
    execution = tmp_path / "execution"
    execution.mkdir()
    monkeypatch.setattr(server, "_get_project_dir", lambda plan_id: execution)

    explicit = tmp_path / "explicit"
    explicit.mkdir()

    resolved = phases._coding_tool_cwd("plan-x", plan_dir, explicit)

    assert resolved == str(explicit), (
        "an explicit project_dir is the tree the tool runs in; got "
        f"{resolved!r}"
    )


def test_first_existing_declared_workspace_wins_over_execution_state(
    monkeypatch, tmp_path
):
    """The first declared workspace that EXISTS wins over the state.

    A declaration is a claim, not a fact: one that points at a directory
    which is not there is skipped, and the next declared workspace is
    the answer.  When several of them are there, the declared order
    decides.
    """
    server, phases = _server_and_phases()

    plan_dir = tmp_path / "plan"
    missing = tmp_path / "missing"
    existing = tmp_path / "existing"
    existing.mkdir()
    execution = tmp_path / "execution"
    execution.mkdir()
    monkeypatch.setattr(server, "_get_project_dir", lambda plan_id: execution)

    # Two declared workspaces; the first one does not exist on disk.
    # The ";"-delimited string is the shape the PRD generator writes.
    _write_prd(
        plan_dir,
        f"target_project_dir={missing}; primary_project_dir={existing}",
    )

    resolved = phases._coding_tool_cwd("plan-x", plan_dir)

    assert Path(resolved).samefile(existing), (
        "the first declared workspace that exists is the tree; got "
        f"{resolved!r}"
    )

    # Both declared workspaces exist: the declared order decides.
    first = tmp_path / "first"
    first.mkdir()
    second = tmp_path / "second"
    second.mkdir()
    _write_prd(
        plan_dir,
        {"target_project_dir": str(first), "primary_project_dir": str(second)},
    )

    resolved = phases._coding_tool_cwd("plan-x", plan_dir)

    assert Path(resolved).samefile(first), (
        "the first declared workspace wins over a later one; got "
        f"{resolved!r}"
    )


def test_missing_declared_workspace_falls_back_to_execution_state(
    monkeypatch, tmp_path
):
    """A declaration that points nowhere falls through to the state."""
    server, phases = _server_and_phases()

    plan_dir = tmp_path / "plan"
    missing = tmp_path / "missing"
    execution = tmp_path / "execution"
    execution.mkdir()
    monkeypatch.setattr(server, "_get_project_dir", lambda plan_id: execution)

    _write_prd(plan_dir, {"target_project_dir": str(missing)})

    resolved = phases._coding_tool_cwd("plan-x", plan_dir)

    assert Path(resolved).samefile(execution), (
        "a declared workspace that does not exist is skipped, and the "
        f"execution state's project_dir is the answer; got {resolved!r}"
    )


def test_no_declared_workspace_and_no_execution_falls_back_to_plan_dir(
    monkeypatch, tmp_path
):
    """Nothing declared and nothing in the state: the plan's own directory."""
    server, phases = _server_and_phases()

    plan_dir = tmp_path / "plan"
    plan_dir.mkdir()
    monkeypatch.setattr(server, "_get_project_dir", lambda plan_id: None)

    resolved = phases._coding_tool_cwd("plan-x", plan_dir)

    assert resolved == str(plan_dir), (
        "a plan that declares no workspace and has no execution state owns "
        f"only its own directory; got {resolved!r}"
    )


def test_relative_declared_workspace_is_skipped(monkeypatch, tmp_path):
    """A relative declaration is not resolved against the server's own tree.

    The backend server's working directory is the one tree a tool's
    root must never be: a relative declaration would be resolved
    against it, so a claim that does not name an absolute checkout is
    skipped instead of obeyed.

    The server's working directory is moved onto a directory that
    *does* contain the declared path, so an implementation that obeyed
    the relative claim would land on it — and be caught.
    """
    server, phases = _server_and_phases()

    plan_dir = tmp_path / "plan"
    execution = tmp_path / "execution"
    execution.mkdir()
    monkeypatch.setattr(server, "_get_project_dir", lambda plan_id: execution)

    # The server's own working directory, with the declared path inside it.
    monkeypatch.chdir(tmp_path)
    (tmp_path / "relative" / "checkout").mkdir(parents=True)

    _write_prd(plan_dir, {"target_project_dir": "relative/checkout"})

    resolved = phases._coding_tool_cwd("plan-x", plan_dir)

    assert Path(resolved).samefile(execution), (
        "a relative declaration must not become the tool's root; got "
        f"{resolved!r}"
    )


def test_generation_request_models_accept_optional_project_dir():
    """The three generation bodies carry an optional ``project_dir``.

    The body is optional on purpose: a caller that says nothing keeps
    the old behaviour, and the plan's own documents decide.
    """
    _, phases = _server_and_phases()

    for model in (
        phases.GenerateArchRequest,
        phases.GenerateTestDesignRequest,
        phases.GenerateTasksRequest,
    ):
        assert model().project_dir is None, (
            f"{model.__name__} must default to no project_dir; got "
            f"{model().project_dir!r}"
        )
