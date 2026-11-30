"""Static gate — the scheduler's scope may not be decided by a plan's name.

Why this gate exists
--------------------
The scheduler page is supposed to show the plans the scheduler is
working on, and to leave out the leftovers — the plans that never got
past their own first phase and never did anything.  The criterion that
decides "leftover" is a question about **facts**: does the plan carry a
task, an execution, a verification?  A creation phase with none of the
three is a leftover, and nothing else is.

The tempting shortcut is to recognise the leftovers by their **names**.
Six names are known to be leftovers from earlier runs, and a filter
over six names is a filter that is easy to read and easy to write.  It
is also wrong in a way that is not visible on the page it is written
for:

* the next test run invents a new leftover, and the new leftover is
  shown, because the filter never heard of its name;
* a real plan that happens to carry one of the six names is hidden —
  and a hidden real plan is worse than a shown leftover, because the
  scheduler may be working on it;
* the filter is a *second* criterion.  The day the facts criterion
  changes, the name filter still says something different, and the page
  shows the disagreement as a card that should not be there or is
  missing one that should be.

So the rule is: the scope is decided by facts, and the names never
appear in the decision.  This gate says so about the code, because the
page cannot say it about itself — a name filter that hides a plan is
indistinguishable from a plan that does not exist.

How a name is told apart from a word
------------------------------------
Two of the six names — ``plan`` and ``start`` — are ordinary English
words, so the rule cannot be "the text mentions these words".  It is
about **tokens**: a name is a maximal run of characters that could
belong to a plan id.  ``plan_tasks`` is one such run and is not the
name ``plan``; ``plan_id`` is one such run and is not either.  That is
also what keeps the SQL honest: the facts query reads the ``plan_tasks``
table, and the table name is not a plan.

The rule has two exemptions, and both are about **prose** rather than
about code:

* a **docstring** is an explanation, not a decision — a module that
  explains why the names are not used may name them;
* a **log or warning message** is a report, not a decision.

Everything else — a comparison, a tuple of leftovers, a ``WHERE`` clause
in the facts query — is code, and code that names a leftover is the
shortcut this gate exists to stop.

What this file pins
-------------------
1. **None of the six residual plan names appears in the scope code** —
   neither as a whole literal (``"p1"``), nor as a token inside a
   larger one (``IN ('smoke-e2e-20260926')``), nor as the beginning of
   one (``"smoke-"``).
2. **No name-prefix judgement.**  ``plan_id.startswith("smoke-")`` is
   the same shortcut with a different spelling.
3. **The gate is not vacuous.**  The scanner is fed a synthetic source
   carrying a residual name and a synthetic source carrying a prefix
   filter, and must flag both; the modules it reads must exist and must
   define the functions the gate names.
"""

from __future__ import annotations

import ast
import os
import re
from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path
from typing import List, Set, Tuple

#: ``backend/tests/static_gates`` is two levels below ``backend/``.
BACKEND_DIR = Path(__file__).resolve().parents[2]

#: The plan names that are known leftovers from earlier runs.  They are
#: listed here so that the gate can say "none of these appears" — not
#: because the list is a rule the production code may follow.  The
#: production code may not know any of them.
RESIDUAL_PLAN_NAMES: Tuple[str, ...] = (
    "p1",
    "plan",
    "start",
    "vp-probe",
    "smoke-e2e-20260926",
    "smoke-degraded-20260926",
)

#: The shortest literal that may count as a *prefix* of a residual name.
#: Below this length the rule would fire on ordinary one- and
#: two-letter tokens ("s", "vp"), which says nothing about plans.
MIN_PREFIX_LENGTH = 3

#: A **token** is a maximal run of characters that could belong to a
#: plan id.  The underscore is inside the run on purpose: ``plan_tasks``
#: is one token and is not the name ``plan``.  The dot is outside it on
#: purpose: ``r.plan_id`` is a column reference, and the part that
#: matters is ``plan_id``.
TOKEN_PATTERN = re.compile(r"[A-Za-z0-9_\-]+")

#: Methods that judge a name by its beginning or its end.
PREFIX_METHODS: frozenset[str] = frozenset({"startswith", "endswith"})

#: Call names whose arguments are **messages**, not decisions.
DIAGNOSTIC_CALL_NAMES: frozenset[str] = frozenset({
    "critical",
    "debug",
    "diagnostics",
    "dump",
    "emit",
    "error",
    "exception",
    "info",
    "log",
    "logger",
    "logging",
    "print",
    "warn",
    "warning",
})

#: The two halves of the scheduler's scope, named by module name and by
#: the function each module owns:
#:
#: * ``snapshot.in_scheduler_scope`` — the criterion: is this plan in
#:   the scheduler's scope?
#: * ``facts.PlanFactsReader.plan_facts`` — the facts it is given: one
#:   row per plan, with the task count and the execution / verification
#:   flags.
#:
#: Both are scanned **in full**, because a name filter could be written
#: in either.  They are also the whole surface, on purpose: other
#: modules of the scheduler legitimately carry the word "start" — as
#: the name of an action, not of a plan — and a gate that flagged those
#: would be wrong about the thing it is protecting.
SCOPE_MODULES: Tuple[Tuple[str, str], ...] = (
    ("snapshot", "in_scheduler_scope"),
    ("facts", "plan_facts"),
)

#: Directory names that never hold the modules the gate is looking for.
_EXCLUDED_DIR_NAMES: frozenset[str] = frozenset({
    ".git",
    ".venv",
    "__pycache__",
    "node_modules",
    "tests",
})


# ---------------------------------------------------------------------------
# The detector
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class ScopeScan:
    """What the scanner found in one source file.

    Attributes:
        name_literals: ``(line number, offending token)`` pairs for every
            residual plan name found in a string literal.  The **token**
            is reported, not the whole literal: a hit inside the facts
            query would otherwise print the entire statement, which
            tells the reader nothing about the one word that is wrong.
        prefix_judgments: ``(line number, source line)`` pairs for every
            ``startswith`` / ``endswith`` call that judges a name by its
            beginning or its end.
    """

    name_literals: Tuple[Tuple[int, str], ...] = ()
    prefix_judgments: Tuple[Tuple[int, str], ...] = ()

    @property
    def violation(self) -> bool:
        """Whether this source filters the scope by a plan's name."""
        return bool(self.name_literals) or bool(self.prefix_judgments)


def _call_name(func: ast.AST) -> str:
    """The last name of a call target — ``logger.info`` is ``info``."""
    if isinstance(func, ast.Attribute):
        return func.attr
    if isinstance(func, ast.Name):
        return func.id
    return ""


def _docstring_nodes(tree: ast.Module) -> Set[int]:
    """The ids of the nodes that are docstrings.

    A docstring is prose.  It may name a leftover in order to explain
    why the names are not used.
    """
    marked: Set[int] = set()
    for node in ast.walk(tree):
        if not isinstance(
            node,
            (ast.Module, ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef),
        ):
            continue
        body = node.body
        if not body:
            continue
        first = body[0]
        if (
            isinstance(first, ast.Expr)
            and isinstance(first.value, ast.Constant)
            and isinstance(first.value.value, str)
        ):
            marked.add(id(first.value))
    return marked


def _diagnostic_nodes(tree: ast.Module) -> Set[int]:
    """The ids of the nodes that sit inside a log or warning call.

    A message is a report.  ``log.warning("the queued plan %s is
    ignored")`` is prose that happens to contain a word; it is not a
    filter, and it must not be read as one.
    """
    marked: Set[int] = set()
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call):
            continue
        if _call_name(node.func) not in DIAGNOSTIC_CALL_NAMES:
            continue
        for argument in node.args:
            for sub in ast.walk(argument):
                marked.add(id(sub))
        for keyword in node.keywords:
            for sub in ast.walk(keyword.value):
                marked.add(id(sub))
    return marked


def _residual_tokens(literal: str) -> List[str]:
    """The tokens of *literal* that name a residual plan.

    A token names a residual plan when it **is** one of the six names,
    or when it **begins** one — ``"smoke-"`` is the beginning of
    ``smoke-e2e-20260926``, and a prefix filter is spelled that way.
    """
    hits: List[str] = []
    for token in TOKEN_PATTERN.findall(literal):
        if token in RESIDUAL_PLAN_NAMES:
            hits.append(token)
            continue
        if len(token) < MIN_PREFIX_LENGTH:
            continue
        if any(name.startswith(token) for name in RESIDUAL_PLAN_NAMES):
            hits.append(token)
    return hits


def scan_source(source: str) -> ScopeScan:
    """Scan *source* for residual plan names and name-prefix judgements.

    Args:
        source: the text of a Python module.

    Returns:
        A :class:`ScopeScan` holding every hit.
    """
    tree = ast.parse(source)
    lines = source.splitlines()
    docstring_ids = _docstring_nodes(tree)
    diagnostic_ids = _diagnostic_nodes(tree)

    name_literals: List[Tuple[int, str]] = []
    prefix_judgments: List[Tuple[int, str]] = []

    for node in ast.walk(tree):
        if isinstance(node, ast.Constant) and isinstance(node.value, str):
            if id(node) in docstring_ids or id(node) in diagnostic_ids:
                continue
            for token in _residual_tokens(node.value):
                name_literals.append((node.lineno, token))
            continue

        if (
            isinstance(node, ast.Call)
            and isinstance(node.func, ast.Attribute)
            and node.func.attr in PREFIX_METHODS
        ):
            for argument in node.args:
                if (
                    isinstance(argument, ast.Constant)
                    and isinstance(argument.value, str)
                    and id(argument) not in docstring_ids
                    and id(argument) not in diagnostic_ids
                    and _residual_tokens(argument.value)
                ):
                    lineno = node.lineno
                    text = (
                        lines[lineno - 1].strip()
                        if 0 < lineno <= len(lines)
                        else ""
                    )
                    prefix_judgments.append((lineno, text))

    return ScopeScan(
        name_literals=tuple(sorted(set(name_literals))),
        prefix_judgments=tuple(sorted(set(prefix_judgments))),
    )


# ---------------------------------------------------------------------------
# Finding the real modules
# ---------------------------------------------------------------------------


def _first_party_modules(module_name: str) -> List[Path]:
    """Every first-party file whose name is *module_name*.

    The search is by file name over the whole backend, skipping the
    test tree: the gate follows the module wherever it lives, and a copy
    of the module inside ``tests/`` is not the module under review.
    """
    matches: List[Path] = []
    for root, directories, files in os.walk(BACKEND_DIR):
        directories[:] = [
            name for name in directories if name not in _EXCLUDED_DIR_NAMES
        ]
        candidate = f"{module_name}.py"
        if candidate in files:
            matches.append(Path(root) / candidate)
    return sorted(matches)


def _defines(source: str, function_name: str) -> bool:
    """Whether *source* defines a function called *function_name*."""
    for node in ast.walk(ast.parse(source)):
        if (
            isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
            and node.name == function_name
        ):
            return True
    return False


@lru_cache(maxsize=1)
def locate_scope_modules() -> Tuple[Tuple[Path, str], ...]:
    """The ``(path, source)`` pairs of the modules the gate scans.

    Raises:
        AssertionError: when a module is missing or does not define the
            function the gate names.  A gate that lost its target would
            pass on every version of the code, including the broken
            ones.
    """
    located: List[Tuple[Path, str]] = []
    for module_name, function_name in SCOPE_MODULES:
        candidates = _first_party_modules(module_name)
        if not candidates:
            raise AssertionError(
                f"no first-party module named {module_name!r} was found "
                f"under {BACKEND_DIR} — the scope gate has no target and "
                "would pass on everything"
            )
        sources = {
            path: path.read_text(encoding="utf-8") for path in candidates
        }
        defining = [
            path
            for path, source in sources.items()
            if _defines(source, function_name)
        ]
        if not defining:
            raise AssertionError(
                f"no module named {module_name!r} defines "
                f"{function_name!r}() — the scope rule was renamed or "
                "removed, and a gate that lost its target would pass on "
                "everything"
            )
        if len(defining) > 1:
            raise AssertionError(
                f"more than one module defines {function_name!r}(): "
                + ", ".join(str(path) for path in defining)
                + " — the gate cannot tell which one is the scope"
            )
        path = defining[0]
        located.append((path, sources[path]))
    return tuple(located)


# ---------------------------------------------------------------------------
# The gate
# ---------------------------------------------------------------------------


def test_no_hardcoded_residual_plan_names() -> None:
    """The scheduler's scope may not be filtered by a plan's name.

    A name filter is a second criterion that disagrees with the facts
    criterion: the new leftover is shown, the real plan that happens
    to share a name is hidden, and the page shows the disagreement as a
    card that should not be there, or as one that is missing.
    """
    for path, source in locate_scope_modules():
        scan = scan_source(source)
        assert not scan.name_literals, (
            f"{path} carries a residual plan name. The scheduler's scope "
            "is decided by facts — a task, an execution, a verification — "
            "and never by a plan's name: a name filter shows the next "
            "leftover and hides the next real plan.\n"
            + "\n".join(
                f"  line {lineno}: {token!r}"
                for lineno, token in scan.name_literals
            )
        )
        assert not scan.prefix_judgments, (
            f"{path} judges a plan's name by its beginning or its end. A "
            "prefix filter is the same shortcut with a different "
            "spelling.\n"
            + "\n".join(
                f"  line {lineno}: {text}"
                for lineno, text in scan.prefix_judgments
            )
        )


def test_the_gate_reads_both_halves_of_the_scope_decision() -> None:
    """The gate must be looking at something real.

    A gate pointed at a path that does not exist reads an empty string,
    finds nothing, and passes.  Both halves of the scope — the
    criterion and the facts — have to be there.
    """
    located = locate_scope_modules()
    assert len(located) == len(SCOPE_MODULES), (
        "the gate did not locate every module it scans"
    )
    for (path, source), (module_name, function_name) in zip(
        located, SCOPE_MODULES
    ):
        assert path.is_file(), f"{path} is not a file"
        assert source.strip(), f"{path} is empty"
        assert path.name == f"{module_name}.py", (
            f"{path} is not the {module_name!r} module"
        )
        assert f"def {function_name}" in source, (
            f"{path} does not define {function_name}()"
        )


def test_detector_flags_a_synthetic_plan_name_literal() -> None:
    """The scanner must flag a name literal — otherwise it flags nothing.

    Without this, a scanner that matches nothing is indistinguishable
    from a clean tree: the gate would be a no-op that reports success.
    """
    scan = scan_source(
        "def in_scheduler_scope(facts):\n"
        "    return facts['plan_id'] == 'p1'\n"
    )
    assert scan.name_literals, (
        "the scanner accepted a residual plan name as a literal — the "
        "gate cannot be trusted"
    )
    assert scan.violation is True


def test_detector_flags_a_synthetic_prefix_filter() -> None:
    """The scanner must flag a name-prefix judgement.

    ``startswith("smoke-")`` is the same shortcut with a different
    spelling, and it is the spelling that survives review most often.
    """
    scan = scan_source(
        "def in_scheduler_scope(plan_id):\n"
        "    return plan_id.startswith('smoke-')\n"
    )
    assert scan.prefix_judgments, (
        "the scanner accepted a name-prefix filter — the gate cannot be "
        "trusted"
    )
    assert scan.violation is True


def test_detector_flags_a_name_inside_a_sql_statement() -> None:
    """A leftover named in the facts query is still a name filter.

    The query is one long literal, so the name is not a literal of its
    own — it is a token inside one.  That is the shape a name filter
    takes when it is written in SQL, and it must be caught there too.
    """
    scan = scan_source(
        "SQL = (\n"
        "    \"SELECT plan_id FROM plan_routing \"\n"
        "    \"WHERE plan_id NOT IN ('smoke-e2e-20260926')\"\n"
        ")\n"
    )
    assert scan.name_literals, (
        "the scanner accepted a residual plan name inside a SQL "
        "statement — the gate cannot be trusted"
    )
    assert scan.violation is True


def test_detector_accepts_a_table_name() -> None:
    """A table name is not a plan name.

    ``plan_tasks`` is where the task count is counted from. It is
    spelled like a plan id only by coincidence — it is one token, and
    that token is not the name ``plan``.
    """
    scan = scan_source(
        'SQL = "SELECT plan_id FROM plan_tasks GROUP BY plan_id"\n'
    )
    assert not scan.name_literals, (
        "a table name was judged a residual plan name; found "
        f"{scan.name_literals!r}"
    )
    assert scan.violation is False


def test_detector_accepts_a_docstring_mentioning_a_plan_name() -> None:
    """A docstring is prose, not a decision.

    A module that explains *why* the names are not used is allowed to
    name them. The rule is about the literals the code acts on.
    """
    scan = scan_source(
        '"""Hide the leftover named p1 — by its facts, never by name."""\n'
        "def in_scheduler_scope(facts):\n"
        "    return bool(facts)\n"
    )
    assert not scan.name_literals, (
        "a docstring was judged a name literal; found "
        f"{scan.name_literals!r}"
    )
    assert scan.violation is False


def test_detector_accepts_a_log_message_mentioning_a_plan_name() -> None:
    """A log message is a report, not a decision.

    The facts reader warns that a queued plan has no directory. That
    message contains the word "plan", and it is not a filter.
    """
    scan = scan_source(
        "def warn(plan_id):\n"
        "    log.warning('queued plan %s is ignored', plan_id)\n"
    )
    assert not scan.name_literals, (
        "a log message was judged a name literal; found "
        f"{scan.name_literals!r}"
    )
    assert scan.violation is False


if __name__ == "__main__":  # pragma: no cover - convenience only
    for _path, _source in locate_scope_modules():
        _scan = scan_source(_source)
        print(
            f"{_path}\n"
            f"  name literals: {list(_scan.name_literals)}\n"
            f"  prefix judgements: {list(_scan.prefix_judgments)}\n"
            f"  violation: {_scan.violation}"
        )