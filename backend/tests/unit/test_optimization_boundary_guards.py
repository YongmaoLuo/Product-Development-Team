"""Boundary guards for the optimization round: the edges this round must not move.

Why this file exists
--------------------
An optimization round changes a handful of modules and leaves the rest of the
repository alone.  The "rest of the repository" is the part nobody writes
down, so the next round cannot tell a deliberate change from an accident:

* a second, parallel way to refuse reuse quietly reappearing beside the
  scope, so the two answer "should this verdict still hold?" differently;
* a frozen metric renamed, so two reports stop being comparable;
* a process-level measurement dependency leaking into a module that owns a
  different concern;
* a dead module deleted because it looked unused, taking a caller with it;
* a phase skeleton dropped because it still raises ``NotImplementedError``;
* the package facade re-pointed, so the server's import stops resolving to
  the orchestrator.

Every one of those accidents reads like a cleanup.  Every one of them also
turns the next round's report into a comparison between two different
things, and that comparison is the deliverable.  This file is what makes each
accident a red test at the moment it happens instead of a surprise two rounds
later.

What is guarded
---------------
1. **The reuse predicate.**  The predicate must still permit reuse when the
   change set is outside the declared scope, and refuse it when the change
   set lands inside it.  (2027-01-02: the "shared surface" list this file
   used to freeze is gone — a change to ``backend/prompts.py`` no longer
   forces a full re-run on its own; the scope alone decides.)
2. **The frozen vocabulary.**  The effect report's metric set, the
   source-comment rule and the manifest/lock agreement are *executed* here,
   not assumed.
3. **The dependency edge.**  The modules this round owns must not acquire
   ``psutil`` / ``getrusage`` / ``ru_maxrss``.
4. **The dead modules, the phase skeletons and the import surface.**  They
   must still be there, and the facade and the server must still resolve to
   them.

Scope
-----
Read-only.  Every guard here reads the tree or runs it; nothing writes to it.
"""

from __future__ import annotations

import ast
import importlib
import subprocess
import sys
from pathlib import Path

import pytest

#: Repository root.  This file sits at ``backend/tests/unit/``, so the root is
#: three parents up.
REPO_ROOT: Path = Path(__file__).resolve().parents[3]

#: The backend package directory.  It goes on ``sys.path`` so the modules
#: below can be imported the way the rest of the suite imports them.
BACKEND_DIR: Path = REPO_ROOT / "backend"

if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))

import verification_round_scope  # noqa: E402


# ---------------------------------------------------------------------------
# 1. The reuse predicate
# ---------------------------------------------------------------------------

#: A change set that is outside the declared scope, so the predicate is free
#: to say "reuse" -- which is what keeps the refusal below from being
#: vacuous.
ORDINARY_CHANGE = "backend/verify_budget.py"

#: A change set that lands inside the declared scope.
IN_SCOPE_CHANGE = "backend/agent.py"


def test_a_change_outside_the_scope_permits_reuse() -> None:
    """The counterweight: the refusal below is not a constant.

    A predicate that always answers "no" would satisfy every other test in
    this file.  This one says "yes" for a change set outside the declared
    scope.
    """
    assert verification_round_scope.may_reuse(
        "PASSED",
        ["backend/agent.py"],
        [ORDINARY_CHANGE],
    ) is True, (
        "an ordinary change set outside the declared scope must still permit "
        "reuse; the refusal below is not a constant refusal."
    )


def test_a_change_inside_the_scope_refuses_reuse() -> None:
    """A change set that lands inside the declared scope refuses the verdict."""
    assert verification_round_scope.may_reuse(
        "PASSED",
        ["backend/agent.py"],
        [IN_SCOPE_CHANGE],
    ) is False, (
        "a change inside the declared scope must not reuse the previous verdict."
    )


def test_the_predicate_has_no_shared_surface_bypass() -> None:
    """There is no second, parallel way to refuse reuse.

    2027-01-02: the "shared surface" list is gone.  A change to a file that
    used to be on that list is judged by the scope alone -- so
    ``backend/prompts.py`` is an ordinary change now.
    """
    leftover = [
        name for name in dir(verification_round_scope)
        if "shared" in name.lower()
    ]
    assert not leftover, (
        "a second, parallel criterion came back beside the scope: "
        f"{leftover!r}"
    )
    assert verification_round_scope.may_reuse(
        "PASSED",
        ["backend/agent.py"],
        ["backend/prompts.py"],
    ) is True, (
        "a change to backend/prompts.py is an ordinary change now: it is "
        "outside the declared scope, so the verdict may be reused."
    )


# ---------------------------------------------------------------------------
# 2. The frozen vocabulary
# ---------------------------------------------------------------------------

#: The gates that hold the frozen wording.  Each one is run as its own
#: pytest process, so a failure inside the gate is a failure of the gate
#: rather than a failure of this file's import.
FROZEN_VOCABULARY_GATES: tuple[str, ...] = (
    "backend/tests/static_gates/test_effect_report_metrics_frozen.py",
    "backend/tests/static_gates/test_source_comments_carry_no_local_measurements.py",
    "backend/tests/static_gates/test_dependency_manifest_and_lock_agree.py",
)


def _run_gate(relative_path: str) -> subprocess.CompletedProcess[str]:
    """Run one gate file under the interpreter that is running this file.

    ``sys.executable`` rather than a bare interpreter name: the bare name
    resolves to whatever the host happens to put on PATH, and that one does
    not necessarily carry pytest.  The working directory is pinned to the
    repository root so the gate resolves the same configuration the rest of
    the suite resolves.
    """
    return subprocess.run(
        [sys.executable, "-m", "pytest", relative_path, "-q"],
        cwd=str(REPO_ROOT),
        capture_output=True,
        text=True,
        timeout=600,
    )


@pytest.mark.parametrize("relative_path", FROZEN_VOCABULARY_GATES)
def test_the_frozen_vocabulary_gate_still_passes(relative_path: str) -> None:
    """Each frozen-wording gate is executed here and has to pass.

    The gate is run, not imported: a gate that is merely imported proves
    that it parses, not that the wording it holds is still the wording in
    the tree.
    """
    completed = _run_gate(relative_path)
    assert completed.returncode == 0, (
        f"{relative_path} did not pass (exit code {completed.returncode}).\n"
        f"{completed.stdout}\n{completed.stderr}"
    )


# ---------------------------------------------------------------------------
# 3. The dependency edge
# ---------------------------------------------------------------------------

#: The modules this round owns.  Their set is written out here so that a
#: module that moves out of the round's scope cannot quietly leave the scan.
CHANGED_SURFACE_MODULES: tuple[str, ...] = (
    "backend/executor_facts.py",
    "backend/verification_worker.py",
    "backend/routes/verification.py",
    "backend/verification/failure_history.py",
    "backend/repair_generator.py",
    "backend/verify_budget.py",
    "backend/agent.py",
    "backend/verification_checkpoint.py",
    "backend/verification_loop.py",
    "backend/verification_agent.py",
    "scripts/generate_framework_map.py",
)

#: The names a process-level measurement would arrive under.
FORBIDDEN_DEPENDENCY_NAMES: frozenset[str] = frozenset({"getrusage", "ru_maxrss"})

#: The module that would bring one in.
FORBIDDEN_DEPENDENCY_MODULE = "psutil"


def _dependency_hits(relative_path: str) -> list[str]:
    """Every forbidden dependency reference in one module.

    The scan is syntactic: an import of the module, a name reference, and an
    attribute access are each reported.  A string that merely mentions one
    of these names is not a dependency and is not reported.
    """
    path = REPO_ROOT / relative_path
    tree = ast.parse(path.read_text(encoding="utf-8"))
    hits: list[str] = []

    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                if alias.name.split(".")[0] == FORBIDDEN_DEPENDENCY_MODULE:
                    hits.append(f"{relative_path}: imports {alias.name}")
        elif isinstance(node, ast.ImportFrom):
            root = (node.module or "").split(".")[0]
            if root == FORBIDDEN_DEPENDENCY_MODULE:
                hits.append(f"{relative_path}: imports from {node.module}")
            for alias in node.names:
                if alias.name in FORBIDDEN_DEPENDENCY_NAMES:
                    hits.append(f"{relative_path}: imports {alias.name}")
        elif isinstance(node, ast.Name) and node.id in FORBIDDEN_DEPENDENCY_NAMES:
            hits.append(f"{relative_path}: references {node.id}")
        elif isinstance(node, ast.Attribute) and node.attr in FORBIDDEN_DEPENDENCY_NAMES:
            hits.append(f"{relative_path}: references {node.attr}")

    return hits


def test_the_changed_surface_modules_carry_no_measurement_dependency() -> None:
    """None of this round's modules may acquire a process-measurement dependency.

    The scan covers every module in the round's scope, and it fails if one
    of them is missing: a module that has moved would otherwise leave the
    scan one module short and the guard quietly weaker.
    """
    assert len(CHANGED_SURFACE_MODULES) == 11, (
        "the changed surface's module list is itself a contract: it says "
        "which modules this round owns"
    )

    scanned: list[str] = []
    hits: list[str] = []
    for relative_path in CHANGED_SURFACE_MODULES:
        path = REPO_ROOT / relative_path
        assert path.is_file(), (
            f"{relative_path} is not in the tree; the dependency scan would "
            "cover one module fewer than it claims to"
        )
        scanned.append(relative_path)
        hits.extend(_dependency_hits(relative_path))

    assert len(scanned) == len(CHANGED_SURFACE_MODULES), (
        "the dependency scan did not cover every module it lists"
    )
    assert not hits, (
        "a module in this round's scope acquired a process-level measurement "
        "dependency:\n  " + "\n  ".join(hits)
    )


# ---------------------------------------------------------------------------
# 4. The dead modules, the phase skeletons and the import surface
# ---------------------------------------------------------------------------

#: The dead modules.  They are not on any live path, and that is the point:
#: they are the modules a cleanup would delete, and deleting one changes the
#: tree in a way the round did not decide to change it.
DEAD_MODULES: tuple[str, ...] = (
    "backend/verification_orchestrator.py",
    "backend/verification_dag.py",
    "backend/verification_rules.py",
    "backend/watchdog_actions.py",
    "backend/stop_escalation.py",
    "backend/task_executor.py",
    "backend/client.py",
)

#: The phase skeletons.  Their bodies still raise ``NotImplementedError``,
#: which reads like unfinished work -- and is exactly why they are easy to
#: delete and hard to restore.
PHASE_SKELETONS: tuple[str, ...] = (
    "backend/verification/phases.py",
    "backend/verification/protocol.py",
    "backend/verification/base.py",
    "backend/verification/arch.py",
    "backend/verification/interview.py",
    "backend/verification/prd.py",
    "backend/verification/tasks.py",
    "backend/verification/test.py",
    "backend/verification/verification.py",
)

#: The facade's public names, in the order the facade lists them.
EXPECTED_FACADE_EXPORTS: tuple[str, ...] = (
    "base",
    "phases",
    "orchestrator",
    "interview",
    "prd",
    "arch",
    "test",
    "tasks",
    "verification",
    "VerificationOrchestrator",
)

#: The submodules the facade re-exports.
EXPECTED_FACADE_SUBMODULES: frozenset[str] = frozenset(
    {
        "arch",
        "base",
        "interview",
        "orchestrator",
        "phases",
        "prd",
        "tasks",
        "test",
        "verification",
    }
)

#: Where the facade's orchestrator class comes from.
FACADE_ORCHESTRATOR_SOURCE = "orchestrator"


def test_the_dead_modules_are_still_present() -> None:
    """Every dead module is still in the tree.

    Their absence would be a change of the tree's shape that no verdict in
    this round asked for.
    """
    missing = [relative_path for relative_path in DEAD_MODULES if not (REPO_ROOT / relative_path).is_file()]
    assert not missing, "these modules are no longer in the tree: " + ", ".join(missing)


def test_the_phase_skeletons_are_still_present() -> None:
    """Every phase skeleton is still in the tree."""
    missing = [relative_path for relative_path in PHASE_SKELETONS if not (REPO_ROOT / relative_path).is_file()]
    assert not missing, "these phase skeletons are no longer in the tree: " + ", ".join(missing)


def _facade_tree() -> ast.Module:
    """The parsed facade."""
    facade = REPO_ROOT / "backend" / "verification" / "__init__.py"
    return ast.parse(facade.read_text(encoding="utf-8"))


def _facade_exports(tree: ast.Module) -> tuple[str, ...]:
    """The names in the facade's ``__all__``, in order."""
    for node in ast.walk(tree):
        if (
            isinstance(node, ast.Assign)
            and len(node.targets) == 1
            and isinstance(node.targets[0], ast.Name)
            and node.targets[0].id == "__all__"
            and isinstance(node.value, (ast.List, ast.Tuple))
        ):
            return tuple(
                element.value
                for element in node.value.elts
                if isinstance(element, ast.Constant) and isinstance(element.value, str)
            )
    return ()


def _facade_submodules(tree: ast.Module) -> tuple[str, ...]:
    """The module names in the facade's ``from . import (...)``."""
    names: list[str] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom) and node.level == 1 and node.module is None:
            names.extend(alias.name for alias in node.names)
    return tuple(names)


def _facade_orchestrator_import(tree: ast.Module) -> tuple[str, ...]:
    """The names the facade imports from the orchestrator module."""
    for node in ast.walk(tree):
        if (
            isinstance(node, ast.ImportFrom)
            and node.level == 1
            and node.module == FACADE_ORCHESTRATOR_SOURCE
        ):
            return tuple(alias.name for alias in node.names)
    return ()


def test_the_facade_exports_are_frozen() -> None:
    """The facade's public surface is exactly what it is today.

    The export list, the set of re-exported submodules and the source of
    the orchestrator class are all read out of the parsed module, so a
    rename or a re-point is visible without matching the source text.
    """
    tree = _facade_tree()

    assert _facade_exports(tree) == EXPECTED_FACADE_EXPORTS, (
        "the facade's export list changed; the import surface other modules "
        "depend on is part of the contract"
    )
    assert set(_facade_submodules(tree)) == EXPECTED_FACADE_SUBMODULES, (
        "the facade no longer re-exports the same submodules"
    )
    assert "VerificationOrchestrator" in _facade_orchestrator_import(tree), (
        "the facade no longer re-exports the orchestrator from the "
        f"{FACADE_ORCHESTRATOR_SOURCE} module"
    )


def test_the_facade_resolves_to_the_package_and_the_orchestrator() -> None:
    """Importing the facade resolves to the package's own init and orchestrator.

    The check is the import itself: where the package actually comes from,
    and which module the class was defined in.
    """
    module = importlib.import_module("verification")

    resolved = Path(module.__file__).resolve()
    expected = (REPO_ROOT / "backend" / "verification" / "__init__.py").resolve()
    assert resolved == expected, (
        f"the verification package resolves to {resolved}, not the facade at "
        f"{expected}"
    )
    assert module.VerificationOrchestrator.__module__ == (
        f"verification.{FACADE_ORCHESTRATOR_SOURCE}"
    ), (
        "the orchestrator class no longer comes from the orchestrator module "
        "of the verification package"
    )


def test_the_server_imports_the_orchestrator_from_the_verification_package() -> None:
    """The server's import path for the orchestrator is unchanged.

    Read out of the parsed module: the import is present, it names the
    verification package, and it carries the orchestrator class.
    """
    server = REPO_ROOT / "backend" / "server.py"
    tree = ast.parse(server.read_text(encoding="utf-8"))

    matching = [
        node
        for node in ast.walk(tree)
        if isinstance(node, ast.ImportFrom)
        and node.level == 0
        and node.module == "verification"
        and any(alias.name == "VerificationOrchestrator" for alias in node.names)
    ]
    assert matching, (
        "the server no longer imports the orchestrator from the verification "
        "package"
    )
