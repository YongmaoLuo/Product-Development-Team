"""The scheduler's browser cases consume the shared gate -- and only it.

Why this file exists
--------------------
The gate that decides "this browser cannot be driven" now lives in one
place: ``backend/tests/e2e/plan_scheduler/_playwright_gate.py``.  On CI
a browser that cannot be driven is a **failure**; anywhere else it is a
skip whose reason says out loud that the case is not evidence.  Three
browser cases go through it.

A rule that only the helper keeps is a rule nothing enforces, so the
static gate (``tests/static_gates/test_scheduler_e2e_skips_go_through_the_ci_gate.py``)
forbids a bare ``pytest.skip`` in that directory.  But that gate stops
one shape of the defect and leaves the other one open.  The bare skip
can simply be **deleted**: the module then does not skip at all, it
does not call the shared gate either, and it rewrites its own
judgment -- "no interpreter, carry on" -- or quietly returns and lets
the case pass over a panel that was never opened.  A CI run without a
browser comes back green again, and the green says more than it earned.

So the thing that has to be pinned is not "no ``pytest.skip`` appears"
but the **consumption relation**: each of the three browser cases
imports the shared gate and calls it, and none of them carries a
judgment of its own.  A module that calls the gate cannot drift away
from it, and a module that calls nothing from the gate cannot pass
silently.

What is pinned here
-------------------
1. **The three cases import and call the shared gate.**  Both helpers
   are checked -- the one that finds an interpreter and the one that
   judges a failed browser run -- and each is checked for where it
   came from, so a look-alike of the same name imported from somewhere
   else does not pass.
2. **None of the three carries a skip of its own.**  No ``pytest.skip``,
   no ``pytest.skipif``, no ``pytest.mark.skip``, no ``pytest.xfail``,
   no ``unittest.skipIf``, no skip imported straight from ``pytest`` --
   and no function of the module's own that is itself the judgment.
3. **A failure names the file.**  A reader looking at three modules has
   to be told which one is the offender.

Scope
-----
This file asserts the *consumption relation* only.  What the gate
decides -- the environment combinations, the markers, the sentence it
says -- is the policy test's business
(``tests/unit/plan_scheduler/test_playwright_gate_policy.py``), and
which files may not call ``pytest.skip`` is the static gate's business.
Restating either of them here would be a second copy of a rule that
already has an owner, and a second copy is a second thing to keep
right.

Nothing here starts a browser, and nothing here imports Playwright:
the cases are read as **source**, which is the only thing needed to
ask whether they go through the gate.
"""

from __future__ import annotations

import ast
from pathlib import Path
from typing import Dict, List, Set, Tuple

import pytest

pytestmark = pytest.mark.unit


# ---------------------------------------------------------------------------
# Where the three browser cases are, and what the shared gate is called
# ---------------------------------------------------------------------------

#: The directory the scheduler's browser cases live in.
E2E_DIR: Path = Path(__file__).resolve().parents[2] / "e2e" / "plan_scheduler"

#: The shared gate module, by the name it is imported under.
GATE_MODULE: str = "tests.e2e.plan_scheduler._playwright_gate"

#: The last segment of the gate module's name.  An import has to end
#: with this for the helper to be *the* gate and not a look-alike.
GATE_MODULE_NAME: str = "_playwright_gate"

#: The two helpers the gate exports.  The first answers "which
#: interpreter can drive a browser"; the second answers "what is a
#: failed browser run worth".  A case that calls neither is not going
#: through the gate at all.
GATE_HELPERS: Tuple[str, ...] = (
    "interpreter_or_skip",
    "browser_failure_or_skip",
)

#: The three browser cases this file is about.  The names are fixed:
#: these are the cases that drive the scheduler panel in a real
#: browser, and every one of them has to answer the missing-browser
#: question the same way.
BROWSER_MODULES: Tuple[str, ...] = (
    "test_scheduler_operator_e2e.py",
    "test_scheduler_panel_ux_e2e.py",
    "test_scheduler_ui_auto_refresh_e2e.py",
)

#: The names that mean "this case is not going to run".  A module that
#: uses one of them decides for itself that the case is skipped, which
#: is the judgment the shared gate owns.
SKIP_FAMILY: frozenset = frozenset(
    {
        "skip",
        "skipif",
        "importorskip",
        "xfail",
        "skipIf",
        "skipUnless",
        "expectedFailure",
        "skipTest",
    }
)

#: The names that mean "this case has reached a verdict of its own".
#: ``fail`` is in here because it is the *other* half of the gate's
#: judgment: on CI a browser that cannot be driven fails the run, and
#: a module that writes that failure down itself is drifting away from
#: the one place the drift is watched.
VERDICT_FAMILY: frozenset = SKIP_FAMILY | {"fail"}

#: A module that skipped behind the gate's back -- the shape of the
#: defect this file exists to catch.  It finds no interpreter, decides
#: for itself that this is a skip, and never mentions the shared gate.
SYNTHETIC_MODULE_WITHOUT_GATE: str = '''\
import pytest


def _playwright_interpreter():
    return None


def test_a_browser_case():
    interpreter = _playwright_interpreter()
    if interpreter is None:
        pytest.skip("no chromium on this machine")
    assert interpreter
'''


# ---------------------------------------------------------------------------
# Reading a module's source
# ---------------------------------------------------------------------------


def _dotted_name(node: ast.AST) -> str:
    """The dotted name of *node*: ``pytest.mark.skip`` and friends.

    An empty string comes back for anything that has no name to report
    -- a subscript, a literal, a call -- because "some expression" is
    not something a failure message can point at.
    """
    parts: List[str] = []
    while isinstance(node, ast.Attribute):
        parts.append(node.attr)
        node = node.value
    if not isinstance(node, ast.Name):
        return ""
    parts.append(node.id)
    return ".".join(reversed(parts))


def _gate_local_names(tree: ast.Module) -> Dict[str, str]:
    """The gate helpers *tree* imports, mapped to the names it calls them by.

    The key is the local name and the value is the name the helper was
    imported under, so an aliased import is still recognised.  Only
    imports that come from the shared gate module count: a helper of
    the same name imported from somewhere else is not the gate.
    """
    local_names: Dict[str, str] = {}
    for node in ast.walk(tree):
        if not isinstance(node, ast.ImportFrom):
            continue
        module = node.module or ""
        if module.split(".")[-1] != GATE_MODULE_NAME:
            continue
        for alias in node.names:
            local_names[alias.asname or alias.name] = alias.name
    return local_names


def _called_names(tree: ast.Module) -> Set[str]:
    """The local names *tree* calls."""
    called: Set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Call):
            name = _dotted_name(node.func)
            if name:
                called.add(name.split(".")[-1])
    return called


# ---------------------------------------------------------------------------
# The two checks
# ---------------------------------------------------------------------------


def gate_consumption_problems(path: Path) -> List[str]:
    """Every way *path* fails to consume the shared gate.

    The source is **parsed**, not searched, so the check can tell an
    import from a mention of the same name in a comment, and a call
    from a mention of the same name in a docstring.  A gate that could
    be broken by a comment would be broken by its own explanation.

    Every problem names the file it is about: there are three modules
    to look at, and a reader who is not told which one is wrong cannot
    do anything with the message.
    """
    if not path.is_file():
        return [
            f"{path.name}: the module is not in {path.parent}; the case that "
            "was supposed to drive a browser is not here at all"
        ]

    tree = ast.parse(path.read_text(encoding="utf-8"))
    local_names = _gate_local_names(tree)
    called = _called_names(tree)
    imported = set(local_names.values())

    problems: List[str] = []
    for helper in GATE_HELPERS:
        if helper not in imported:
            problems.append(
                f"{path.name}: {helper} is not imported from {GATE_MODULE}, "
                "so the missing-browser judgment is not the shared gate's"
            )
            continue
        locals_for_helper = [
            local for local, original in local_names.items() if original == helper
        ]
        if not any(local in called for local in locals_for_helper):
            problems.append(
                f"{path.name}: {helper} is imported from the shared gate but "
                "never called, so the gate is not deciding anything"
            )
    return problems


def own_skip_policy_problems(source: str, filename: str) -> List[str]:
    """Every way *source* carries a verdict of its own.

    *source* is the text of one module and *filename* is the name to
    report it under -- every problem carries that name, so a failure
    says which file to open.

    Three shapes are looked for:

    * a skip or a fail of the module's own -- ``pytest.skip``,
      ``pytest.skipif``, ``pytest.mark.skip``, ``pytest.xfail``,
      ``unittest.skipIf`` and the rest of the family;
    * a skip imported straight from ``pytest`` or ``unittest``;
    * a function of the module's own that is itself the judgment -- one
      whose name says it is about skipping or gating.

    The last shape is the one that matters most.  A module can comply
    with every call-shaped rule and still keep a policy of its own
    behind a name of its own choosing; a name that says "skip" or
    "gate" is where that policy lives.
    """
    tree = ast.parse(source)
    problems: List[str] = []
    reported: Set[str] = set()

    def report(detail: str) -> None:
        if detail not in reported:
            reported.add(detail)
            problems.append(f"{filename}: {detail}")

    # 1. A skip or a fail written in the module itself.
    called_dotteds: Set[str] = set()
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call):
            continue
        dotted = _dotted_name(node.func)
        if not dotted:
            continue
        called_dotteds.add(dotted)
        last = dotted.split(".")[-1]
        if last not in VERDICT_FAMILY:
            continue
        if dotted.split(".")[0] not in {"pytest", "unittest"}:
            continue
        if last in SKIP_FAMILY:
            report(f"`{dotted}(...)` is a skip of the module's own")
        else:
            report(f"`{dotted}(...)` is a verdict of the module's own")

    # 2. A mark of the module's own: ``@pytest.mark.skip``.
    for node in ast.walk(tree):
        if not isinstance(node, ast.Attribute):
            continue
        dotted = _dotted_name(node)
        if dotted in called_dotteds:
            continue
        if not dotted.startswith("pytest.mark."):
            continue
        if dotted.split(".")[-1] in VERDICT_FAMILY:
            report(f"`{dotted}` marks the case by a rule of the module's own")

    # 3. A skip imported straight from the framework.
    for node in ast.walk(tree):
        if not isinstance(node, ast.ImportFrom):
            continue
        module = node.module or ""
        if module not in {"pytest", "unittest"}:
            continue
        for alias in node.names:
            if alias.name in VERDICT_FAMILY:
                report(
                    f"`from {module} import {alias.name}` brings in a verdict "
                    "of the module's own"
                )

    # 4. A function of the module's own that is itself the judgment.
    for node in tree.body:
        if not isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            continue
        lowered = node.name.lower()
        if "skip" in lowered or "gate" in lowered:
            report(
                f"`{node.name}()` is a judgment of the module's own; the one "
                "judgment belongs to the shared gate"
            )

    return problems


def assert_consumes_the_shared_gate(path: Path) -> None:
    """Assert *path* goes through the shared gate and owns no verdict.

    Both halves are checked at once, so the message says everything
    that is wrong with the module in one go -- and every line of it
    names the file.
    """
    problems = gate_consumption_problems(path)
    if path.is_file():
        problems = problems + own_skip_policy_problems(
            path.read_text(encoding="utf-8"), path.name
        )
    assert not problems, "\n".join(problems)


def _read_module(path: Path) -> str:
    """The source of *path* -- and an assertion that says which file."""
    assert path.is_file(), (
        f"{path.name}: the module is not in {path.parent}; the case that was "
        "supposed to drive a browser is not here at all"
    )
    return path.read_text(encoding="utf-8")


# ---------------------------------------------------------------------------
# 1. The three cases import and call the shared gate
# ---------------------------------------------------------------------------


def test_three_modules_import_shared_gate() -> None:
    """Each of the three browser cases imports and calls the shared gate.

    Importing is not enough: a module that imports the gate and never
    calls it has the same defect as one that never imported it.  So
    both halves are checked -- where the helper came from, and whether
    it is called -- and the helper has to be the shared gate's, not a
    look-alike of the same name.
    """
    for name in BROWSER_MODULES:
        path = E2E_DIR / name
        source = _read_module(path)

        assert "interpreter_or_skip" in source, (
            f"{name}: the module does not mention `interpreter_or_skip` at "
            "all, so the missing-browser judgment is nobody's but its own"
        )

        problems = gate_consumption_problems(path)
        assert not problems, "\n".join(problems)


# ---------------------------------------------------------------------------
# 2. None of the three carries a skip of its own
# ---------------------------------------------------------------------------


def test_no_module_defines_own_skip_policy() -> None:
    """None of the three browser cases carries a skip judgment of its own.

    The judgment belongs to the shared gate.  A module that keeps one
    of its own has two policies, and the two drift: the gate fails on
    CI while the module skips, or the module skips for a reason the
    gate never agreed to.  Either way the run is green over a panel
    nobody opened.
    """
    for name in BROWSER_MODULES:
        path = E2E_DIR / name
        source = _read_module(path)

        problems = own_skip_policy_problems(source, name)
        assert not problems, "\n".join(problems)


# ---------------------------------------------------------------------------
# 3. A failure names the file
# ---------------------------------------------------------------------------


def test_failure_names_the_file(tmp_path: Path) -> None:
    """A module that does not go through the gate fails by name.

    There are three modules to look at, so a failure that does not say
    which one is wrong is a failure nobody can act on.
    """
    name = "test_scheduler_operator_e2e.py"
    synthetic = tmp_path / name
    synthetic.write_text(SYNTHETIC_MODULE_WITHOUT_GATE, encoding="utf-8")

    with pytest.raises(AssertionError) as excinfo:
        assert_consumes_the_shared_gate(synthetic)

    assert name in str(excinfo.value), (
        "the failure did not say which file was wrong: "
        f"{str(excinfo.value)!r}"
    )