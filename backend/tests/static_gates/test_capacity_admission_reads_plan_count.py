"""Static gate — the admission decision reads ``plan_count``, never the ledger.

Why this gate exists
--------------------
Two numbers say "how full is the machine", and they are not the same
number:

* ``plan_count`` — how many plans are **working** right now.  A plan is
  working when something is running in it, whether the scheduler started
  it or not.
* ``ledger_used`` — how many slots the scheduler's own ledger handed
  out.  The ledger only knows about the plans that went through
  *admission*, so a plan started by ``start_all``, by a verification
  round started directly, or adopted after a restart is working and is
  not in the ledger.

The admission decision decides whether one more plan may start.  If it
counts the ledger, it counts the wrong set: the machine can be full
while the ledger says there is room, and the next plan walks in
silently.  That failure has **no symptom in the unit tests**: nothing
raises, nothing slows down, the arithmetic is still correct for the
number it is given.  The only thing that notices is the situation the
number was wrong about.

So the shape of the decision is pinned here, by a static gate, on
purpose.  A behavioural test cannot tell the two counts apart without
building the world where they differ; this gate reads the code and says
which number the decision is written against.

What this file pins
-------------------
1. **The admission function does not read the ledger count.**  No
   ``ledger_used``, no ``ledger.used()``, no ledger-shaped slot count
   under any other name, and the function does not even *take* it as an
   argument — an admission that is handed the ledger count is one
   refactor away from reading it.
2. **The admission function does read ``plan_count``.**  Without this
   half, "no ledger read" is satisfied by a function that reads nothing
   at all, which is the same silence in a different shape.
3. **The gate is not vacuous.**  The detector is fed a synthetic
   admission that reads the ledger and must flag it; it is fed a
   synthetic admission that reads ``plan_count`` and must accept it.
   A missing target is a failure, never a pass — otherwise renaming the
   function would turn the gate into a no-op that reports success.

Where the gate is allowed to be lenient
---------------------------------------
``ledger_used`` is still allowed to exist, and to be *shown*: the fleet
projection carries it as a diagnosis of how far the ledger's own count
has drifted from the number of working plans.  The allowance is
deliberately narrow — a diagnostic line or a serialised label may name
the ledger count, a decision may not — because the diagnostic is exactly
where the number belongs now: it is no longer the number that decides
anything.
"""

from __future__ import annotations

import ast
import os
from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path
from typing import List, Optional, Set, Tuple

#: ``backend/tests/static_gates`` is two levels below ``backend/``.
BACKEND_DIR = Path(__file__).resolve().parents[2]

#: The module that owns the admission decision.  It is named by its
#: **module name**, not by its path: the gate has to keep working when
#: the module is moved one directory deeper, and a path would turn that
#: move into a silent pass.
ADMISSION_MODULE_NAME = "capacity"

#: The stable export name of the admission decision.  A *name* is stable
#: in a way a line number is not, and the name is what callers import.
ADMISSION_FUNCTION_NAME = "admit_plan"

#: The module that carries out the operator's commands.  The gate above
#: watches the **decision**; this one watches the **caller** — the
#: explicit start, which is the other way a plan may take a slot.
COMMAND_MODULE_NAME = "commands"

#: The method that carries out an explicit start.
START_METHOD_NAME = "_do_start"

#: Identifiers that name **the ledger's own slot count**.  The gate is
#: not written against one spelling: the point of the rule is that the
#: decision stops depending on that number, however it is spelled.
LEDGER_COUNT_NAMES: frozenset[str] = frozenset({
    "ledger_used",
    "ledger_count",
    "ledger_slots",
    "ledger_slot_count",
    "used_slots",
    "slots_used",
})

#: Method names that read a count off a ledger object.  Only a call on
#: something whose chain mentions a ledger is a hit — ``metrics.used()``
#: is not the ledger.
LEDGER_SLOT_METHODS: frozenset[str] = frozenset({
    "used",
    "slot_count",
    "used_slots",
    "slots_used",
})

#: Identifiers that name **the number of plans that are working** — the
#: number the decision is supposed to be written against.
PLAN_COUNT_NAMES: frozenset[str] = frozenset({"plan_count"})

#: Call names that make an occurrence a *diagnostic* rather than a
#: decision.  A ledger count reported in a log line is allowed; a ledger
#: count compared against a threshold is not.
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
    "serialize",
    "warn",
    "warning",
})

#: Directory names that never hold the module the gate is looking for.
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
class AdmissionAnalysis:
    """What the detector found in one admission function.

    Attributes:
        found: whether the admission function was found at all.  A
            missing function is a failure of the gate, not a pass.
        ledger_reads: ``(line number, offending line)`` pairs for every
            place the body reads the ledger's own slot count.
        plan_count_reads: the same, for every place the body reads the
            number of working plans.
    """

    found: bool
    ledger_reads: Tuple[Tuple[int, str], ...] = ()
    plan_count_reads: Tuple[Tuple[int, str], ...] = ()

    @property
    def violation(self) -> bool:
        """Whether this admission decision breaks the rule.

        Three ways to break it, and none of them is a pass:

        * the function is not there (the target moved away);
        * the function reads the ledger's count;
        * the function reads no working-plan count at all, so "no ledger
          read" is true for a decision that never decided anything.
        """
        if not self.found:
            return True
        return bool(self.ledger_reads) or not self.plan_count_reads


def _call_name(func: ast.AST) -> str:
    """The last name of a call target — ``logger.info`` is ``info``."""
    if isinstance(func, ast.Attribute):
        return func.attr
    if isinstance(func, ast.Name):
        return func.id
    return ""


def _diagnostic_nodes(function: ast.AST) -> Set[int]:
    """The ids of the nodes that sit inside a diagnostic / logging call.

    A ledger count that is *reported* is allowed: the fleet projection
    carries it, and a log line may carry it too.  What is not allowed is
    a ledger count that is *read to decide*.  The two are told apart by
    position — an occurrence under a logging call is a report.
    """
    marked: Set[int] = set()
    for node in ast.walk(function):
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


def _dict_key_nodes(function: ast.AST) -> Set[int]:
    """The ids of the nodes that are a dict key.

    ``{"ledger_used": count}`` is a *label* — the shape of a serialised
    diagnosis.  The name is allowed there; the value it carries is not
    exempt by virtue of sitting next to it.
    """
    marked: Set[int] = set()
    for node in ast.walk(function):
        if isinstance(node, ast.Dict):
            for key in node.keys:
                if key is not None:
                    marked.add(id(key))
    return marked


def _mentions_ledger(node: ast.AST) -> bool:
    """Whether the expression rooted at *node* mentions a ledger.

    ``ledger.used()``, ``self._ledger.used()`` and ``capacity_ledger
    .used()`` all have to be caught, so the whole attribute chain is
    looked at rather than only its first link.
    """
    for sub in ast.walk(node):
        if isinstance(sub, ast.Name) and "ledger" in sub.id.lower():
            return True
        if isinstance(sub, ast.Attribute) and "ledger" in sub.attr.lower():
            return True
    return False


def _is_docstring(statement: ast.stmt) -> bool:
    """Whether *statement* is a docstring rather than code."""
    return (
        isinstance(statement, ast.Expr)
        and isinstance(statement.value, ast.Constant)
        and isinstance(statement.value.value, str)
    )


def _find_function(
    tree: ast.Module, function_name: str
) -> Optional[ast.FunctionDef | ast.AsyncFunctionDef]:
    """The function called *function_name*, module-level or a method."""
    for node in ast.walk(tree):
        if (
            isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
            and node.name == function_name
        ):
            return node
    return None


def analyze_admission(
    source: str,
    function_name: str = ADMISSION_FUNCTION_NAME,
) -> AdmissionAnalysis:
    """Analyse the admission decision written in *source*.

    Args:
        source: the text of a Python module.
        function_name: the name of the admission function inside it.

    Returns:
        An :class:`AdmissionAnalysis`.  A source that does not define
        the function yields ``found=False`` — and that is a violation,
        because a gate that cannot find its target would pass on
        everything.
    """
    tree = ast.parse(source)
    function = _find_function(tree, function_name)
    if function is None:
        return AdmissionAnalysis(found=False)

    lines = source.splitlines()
    diagnostic_ids = _diagnostic_nodes(function)
    dict_key_ids = _dict_key_nodes(function)

    ledger_reads: List[Tuple[int, str]] = []
    plan_count_reads: List[Tuple[int, str]] = []

    def record(
        hits: List[Tuple[int, str]], node: ast.AST, label: str
    ) -> None:
        lineno = getattr(node, "lineno", 0) or 0
        text = lines[lineno - 1].strip() if 0 < lineno <= len(lines) else ""
        hits.append((lineno, f"{label}: {text}"))

    # An admission that is *handed* the ledger count is already reading
    # it — one refactor away from comparing it.
    arguments = function.args
    every_argument = (
        list(arguments.posonlyargs)
        + list(arguments.args)
        + list(arguments.kwonlyargs)
    )
    for argument in every_argument:
        if argument.arg in LEDGER_COUNT_NAMES:
            record(ledger_reads, argument, "parameter")

    body = list(function.body)
    # The docstring is prose.  A docstring that *explains* that the
    # ledger does not take part is documentation, not a decision, and
    # flagging it would punish the one comment worth writing.
    if body and _is_docstring(body[0]):
        body = body[1:]

    for statement in body:
        for node in ast.walk(statement):
            if id(node) in diagnostic_ids or id(node) in dict_key_ids:
                continue

            if isinstance(node, ast.Name) and isinstance(node.ctx, ast.Load):
                if node.id in LEDGER_COUNT_NAMES:
                    record(ledger_reads, node, "name")
                elif node.id in PLAN_COUNT_NAMES:
                    record(plan_count_reads, node, "name")
                continue

            if isinstance(node, ast.Attribute):
                if node.attr in LEDGER_COUNT_NAMES:
                    record(ledger_reads, node, "attribute")
                elif (
                    node.attr in LEDGER_SLOT_METHODS
                    and _mentions_ledger(node.value)
                ):
                    record(ledger_reads, node, "ledger namespace")
                elif node.attr in PLAN_COUNT_NAMES:
                    record(plan_count_reads, node, "attribute")
                continue

            if isinstance(node, ast.Subscript):
                key = node.slice
                if isinstance(key, ast.Constant) and isinstance(key.value, str):
                    if key.value in LEDGER_COUNT_NAMES:
                        record(ledger_reads, node, "subscript")
                    elif key.value in PLAN_COUNT_NAMES:
                        record(plan_count_reads, node, "subscript")
                continue

            if (
                isinstance(node, ast.keyword)
                and node.arg is not None
                and node.arg in LEDGER_COUNT_NAMES
            ):
                record(ledger_reads, node, "keyword argument")

    return AdmissionAnalysis(
        found=True,
        ledger_reads=tuple(sorted(set(ledger_reads))),
        plan_count_reads=tuple(sorted(set(plan_count_reads))),
    )


# ---------------------------------------------------------------------------
# The caller of the admission
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class StartAdmissionAnalysis:
    """What the detector found in one explicit start.

    Attributes:
        found: whether the start was found at all.  A missing start is a
            failure of the gate, not a pass.
        admission_calls: ``(line number, offending line)`` pairs for
            every place the start asks the admission function whether
            there is room.
        ledger_reads: the same, for every place the start reads the
            ledger's own slot count.
    """

    found: bool
    admission_calls: Tuple[Tuple[int, str], ...] = ()
    ledger_reads: Tuple[Tuple[int, str], ...] = ()

    @property
    def violation(self) -> bool:
        """Whether the explicit start breaks the rule.

        Two ways to break it, and none of them is a pass:

        * the start is not there (the target moved away);
        * the start decides on the ledger's count — whether it asks the
          admission function or not.
        """
        if not self.found:
            return True
        return bool(self.ledger_reads) or not self.admission_calls


def analyze_start_admission(
    source: str,
    method_name: str = START_METHOD_NAME,
) -> StartAdmissionAnalysis:
    """Analyse the explicit start written in *source*.

    The explicit start is the second way a plan may take a slot, and it
    is not the tick's way.  The tick decides against the live-plan set,
    so the start has to decide against the same set — and through the
    same admission function, so that there is one decision and not two.

    Args:
        source: the text of a Python module.
        method_name: the name of the method that carries out the start.

    Returns:
        A :class:`StartAdmissionAnalysis`.  A source that does not
        define the start yields ``found=False`` — and that is a
        violation, because a gate that cannot find its target would
        pass on everything.
    """
    tree = ast.parse(source)
    method = _find_function(tree, method_name)
    if method is None:
        return StartAdmissionAnalysis(found=False)

    lines = source.splitlines()
    admission_calls: List[Tuple[int, str]] = []
    ledger_reads: List[Tuple[int, str]] = []

    def record(
        hits: List[Tuple[int, str]], node: ast.AST, label: str
    ) -> None:
        lineno = getattr(node, "lineno", 0) or 0
        text = lines[lineno - 1].strip() if 0 < lineno <= len(lines) else ""
        hits.append((lineno, f"{label}: {text}"))

    for statement in method.body:
        for node in ast.walk(statement):
            if isinstance(node, ast.Call):
                name = _call_name(node.func)
                if name == ADMISSION_FUNCTION_NAME:
                    record(admission_calls, node, "admission")
                    continue
                if (
                    name in LEDGER_SLOT_METHODS
                    and _mentions_ledger(node.func)
                ):
                    record(ledger_reads, node, "ledger namespace")
                continue
            if isinstance(node, ast.Name) and node.id in LEDGER_COUNT_NAMES:
                record(ledger_reads, node, "name")
                continue
            if (
                isinstance(node, ast.Attribute)
                and node.attr in LEDGER_COUNT_NAMES
            ):
                record(ledger_reads, node, "attribute")

    return StartAdmissionAnalysis(
        found=True,
        admission_calls=tuple(sorted(set(admission_calls))),
        ledger_reads=tuple(sorted(set(ledger_reads))),
    )


# ---------------------------------------------------------------------------
# Finding the real module
# ---------------------------------------------------------------------------


def _first_party_modules(module_name: str) -> List[Path]:
    """Every first-party file whose name is *module_name*.

    The search is by file name, over the whole backend, skipping the
    test tree: the gate follows the module wherever it lives, and a
    copy of the module inside ``tests/`` is not the module under
    review.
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


def locate_admission_module() -> Tuple[Path, str]:
    """Return the path and the source of the module owning the admission.

    Raises:
        AssertionError: when no module of that name exists, or when none
            of them defines the admission function.  Both are failures
            of the gate: a gate that cannot find its target would pass
            on every version of the code, including the broken ones.
    """
    candidates = _first_party_modules(ADMISSION_MODULE_NAME)
    if not candidates:
        raise AssertionError(
            f"no first-party module named {ADMISSION_MODULE_NAME!r} was "
            f"found under {BACKEND_DIR} — the admission gate has no "
            "target and would pass on everything"
        )

    sources = {path: path.read_text(encoding="utf-8") for path in candidates}
    defining = [
        path
        for path, source in sources.items()
        if _find_function(ast.parse(source), ADMISSION_FUNCTION_NAME)
        is not None
    ]
    if not defining:
        raise AssertionError(
            f"no module named {ADMISSION_MODULE_NAME!r} defines "
            f"{ADMISSION_FUNCTION_NAME!r}() — the admission decision was "
            "renamed or removed, and a gate that lost its target would "
            "pass on everything"
        )
    if len(defining) > 1:
        raise AssertionError(
            "more than one module defines "
            f"{ADMISSION_FUNCTION_NAME!r}(): "
            + ", ".join(str(path) for path in defining)
            + " — the gate cannot tell which one is the admission"
        )

    path = defining[0]
    return path, sources[path]


@lru_cache(maxsize=1)
def admission_analysis() -> AdmissionAnalysis:
    """The analysis of the real admission function."""
    _path, source = locate_admission_module()
    return analyze_admission(source)


def locate_command_module() -> Tuple[Path, str]:
    """Return the path and the source of the module owning the commands.

    Raises:
        AssertionError: when no module of that name exists, or when none
            of them carries out the start.  Both are failures of the
            gate: a gate that cannot find its target would pass on every
            version of the code, including the broken ones.
    """
    candidates = _first_party_modules(COMMAND_MODULE_NAME)
    if not candidates:
        raise AssertionError(
            f"no first-party module named {COMMAND_MODULE_NAME!r} was "
            f"found under {BACKEND_DIR} — the caller gate has no target "
            "and would pass on everything"
        )

    sources = {path: path.read_text(encoding="utf-8") for path in candidates}
    defining = [
        path
        for path, source in sources.items()
        if _find_function(ast.parse(source), START_METHOD_NAME) is not None
    ]
    if not defining:
        raise AssertionError(
            f"no module named {COMMAND_MODULE_NAME!r} defines "
            f"{START_METHOD_NAME!r}() — the explicit start was renamed or "
            "removed, and a gate that lost its target would pass on "
            "everything"
        )
    if len(defining) > 1:
        raise AssertionError(
            "more than one module defines "
            f"{START_METHOD_NAME!r}(): "
            + ", ".join(str(path) for path in defining)
            + " — the gate cannot tell which one carries out the start"
        )

    path = defining[0]
    return path, sources[path]


@lru_cache(maxsize=1)
def start_admission_analysis() -> StartAdmissionAnalysis:
    """The analysis of the real explicit start."""
    _path, source = locate_command_module()
    return analyze_start_admission(source)


# ---------------------------------------------------------------------------
# The gate
# ---------------------------------------------------------------------------


def test_admission_body_does_not_read_ledger_used() -> None:
    """The admission decision must not read the ledger's own slot count.

    The ledger counts the plans that went through *admission*, so it
    misses every plan that was started any other way.  Deciding on that
    number lets one more plan in while the machine is already full —
    silently, because the arithmetic is right for the number it was
    given.
    """
    analysis = admission_analysis()
    assert analysis.found, (
        "the admission function was not found — the gate cannot check "
        "what it cannot find"
    )
    assert not analysis.ledger_reads, (
        "the admission decision reads the ledger's own slot count. The "
        "ledger only knows the plans that went through admission, so a "
        "ledger count says 'there is room' while the machine is full. "
        "Decide on plan_count — the number of plans that are working.\n"
        + "\n".join(
            f"  line {lineno}: {text}" for lineno, text in analysis.ledger_reads
        )
    )


def test_admission_body_reads_plan_count() -> None:
    """The admission decision must read the number of working plans.

    This is the half that keeps the gate honest: "reads no ledger" is
    also true of a decision that reads nothing, and such a decision
    would let every plan in.
    """
    analysis = admission_analysis()
    assert analysis.found, (
        "the admission function was not found — the gate cannot check "
        "what it cannot find"
    )
    assert analysis.plan_count_reads, (
        "the admission decision reads no working-plan count at all — "
        "'reads no ledger' is also true of a decision that reads "
        "nothing, and such a decision admits every plan. The decision "
        "must be written against plan_count (or the FleetMetrics "
        "projection that carries it)."
    )


def test_self_check_flags_ledger_source() -> None:
    """The detector must flag a synthetic admission that reads the ledger.

    Without this, a detector that matches nothing is indistinguishable
    from a clean tree: the gate would be a no-op that reports success.
    """
    source = (
        "def admit_plan(*, plan_count, capacity_total):\n"
        "    used = ledger_used\n"
        "    decision = used < capacity_total\n"
        "    return decision\n"
    )
    analysis = analyze_admission(source)
    assert analysis.found, "the synthetic source defines admit_plan()"
    assert analysis.violation is True, (
        "the detector accepted an admission that reads ledger_used — the "
        "gate cannot be trusted; it found "
        f"{analysis.ledger_reads!r}"
    )


def test_self_check_accepts_plan_count_source() -> None:
    """The detector must accept a synthetic admission that reads plan_count.

    The other half of the self-check: a detector that flags everything
    is as useless as one that flags nothing, and it would train whoever
    reads the failure to ignore it.
    """
    source = (
        "def admit_plan(*, plan_count, capacity_total):\n"
        "    decision = plan_count < capacity_total\n"
        "    return decision\n"
    )
    analysis = analyze_admission(source)
    assert analysis.found, "the synthetic source defines admit_plan()"
    assert analysis.violation is False, (
        "the detector rejected a clean admission that reads plan_count — "
        "the detector is too broad to be trusted; it found "
        f"{analysis.ledger_reads!r}"
    )


def test_a_missing_admission_function_is_a_violation() -> None:
    """A target that cannot be found must fail, not pass.

    A gate that resolves to 'nothing found' and reads that as 'nothing
    wrong' is how a check that checks nothing survives for years.
    """
    analysis = analyze_admission(
        "def some_other_function():\n    return 1\n"
    )
    assert analysis.found is False
    assert analysis.violation is True, (
        "a missing admission function was judged clean — the gate would "
        "pass on every version of the code that renames or removes it"
    )


def test_ledger_used_may_appear_in_a_diagnostic_line() -> None:
    """A ledger count may be *reported*; it may not *decide*.

    The fleet projection still carries ``ledger_used`` so an operator
    can see how far the ledger's count has drifted from the number of
    working plans. That is a diagnosis, and a diagnosis is allowed.
    """
    source = (
        "def admit_plan(*, plan_count, capacity_total):\n"
        "    logger.info('ledger_used=%s', ledger_used)\n"
        "    return plan_count < capacity_total\n"
    )
    analysis = analyze_admission(source)
    assert analysis.found, "the synthetic source defines admit_plan()"
    assert analysis.ledger_reads == (), (
        "a ledger count reported in a log line was judged a decision "
        f"read; found {analysis.ledger_reads!r}"
    )
    assert analysis.violation is False, (
        "an admission that reports the ledger count and decides on "
        "plan_count was judged a violation"
    )


def test_ledger_used_in_another_function_is_not_the_admission_business() -> None:
    """The gate judges the admission function, not the whole module.

    ``ledger_used`` still has a home: the diagnosis. The admission
    decision must not depend on it, and nothing else in the module may
    be dragged into that rule.
    """
    source = (
        "def diagnose(ledger_used):\n"
        "    return {'ledger_used': ledger_used}\n"
        "\n"
        "def admit_plan(*, plan_count, capacity_total):\n"
        "    return plan_count < capacity_total\n"
    )
    analysis = analyze_admission(source)
    assert analysis.found, "the synthetic source defines admit_plan()"
    assert analysis.ledger_reads == (), (
        "the ledger count of an unrelated function was charged to the "
        f"admission decision; found {analysis.ledger_reads!r}"
    )
    assert analysis.violation is False


def test_the_gate_reads_a_real_module_and_a_real_function() -> None:
    """The gate must be looking at something.

    This is the last non-vacuity check: the located module has to be a
    file in the tree, and the located function has to be a function in
    it. A gate pointed at a path that does not exist would read an
    empty string, find nothing, and pass.
    """
    path, source = locate_admission_module()
    assert path.is_file(), f"{path} is not a file"
    assert source.strip(), f"{path} is empty"
    assert f"def {ADMISSION_FUNCTION_NAME}" in source, (
        f"{path} does not define {ADMISSION_FUNCTION_NAME}()"
    )


# ---------------------------------------------------------------------------
# The gate: the caller of the admission
# ---------------------------------------------------------------------------


def test_the_explicit_start_asks_the_admission_function() -> None:
    """The explicit start has to go through the admission decision.

    The start is the second way a plan may take a slot, and it is not
    the tick's way.  A start that decides for itself is a second
    decision, and the two can disagree about how many plans are working
    — and the operator is looking at the panel's number.
    """
    analysis = start_admission_analysis()
    assert analysis.found, (
        "the explicit start was not found — the gate cannot check what it "
        "cannot find"
    )
    assert analysis.admission_calls, (
        "the explicit start does not ask the admission function whether "
        "there is room. It decides for itself, and the count it decides "
        "on is not the count the panel draws."
    )


def test_the_explicit_start_does_not_read_the_ledger_count() -> None:
    """The explicit start must not decide on the ledger's own count.

    The ledger records the plans that went through *admission*.  A plan
    that was started any other way is working and is not in it, so a
    ledger count says "there is room" while the machine is full — and
    the next plan walks in silently.  The ledger still names the
    candidates that may be interrupted; it does not say how many plans
    are working.
    """
    analysis = start_admission_analysis()
    assert analysis.found, (
        "the explicit start was not found — the gate cannot check what it "
        "cannot find"
    )
    assert not analysis.ledger_reads, (
        "the explicit start reads the ledger's own slot count to decide "
        "whether there is room. The ledger only knows the plans that "
        "went through admission, so a ledger count says 'there is room' "
        "while the machine is full.\n"
        + "\n".join(
            f"  line {lineno}: {text}" for lineno, text in analysis.ledger_reads
        )
    )


def test_the_detector_flags_a_ledger_count_in_the_start() -> None:
    """The detector must flag a start that decides on the ledger's count.

    Without this, a detector that matches nothing is indistinguishable
    from a clean tree: the gate would be a no-op that reports success.
    """
    source = (
        "class CommandExecutor:\n"
        "    def _do_start(self, plan_id):\n"
        "        capacity, min_runtime = self._current_settings()\n"
        "        if self._ledger.used() < capacity:\n"
        "            return STARTED, 'slot_free'\n"
        "        return BLOCKED_BY_CAPACITY, 'no_eligible_victim'\n"
    )
    analysis = analyze_start_admission(source)
    assert analysis.found, "the synthetic source defines _do_start()"
    assert analysis.ledger_reads, (
        "the detector did not see the ledger count in the start: "
        f"{analysis.ledger_reads!r}"
    )
    assert analysis.violation is True, (
        "a start that decides on the ledger's count was judged clean — the "
        "gate would pass on every version of the code that reads it"
    )


def test_the_detector_accepts_a_start_that_asks_the_admission() -> None:
    """The other half of the self-check: a clean start is not a violation.

    A detector that flags everything is as useless as one that flags
    nothing, and it would train whoever reads the failure to ignore it.
    """
    source = (
        "class CommandExecutor:\n"
        "    def _do_start(self, plan_id):\n"
        "        capacity, min_runtime = self._current_settings()\n"
        "        live_ids = self._live_plan_ids()\n"
        "        admitted = admit_plan(\n"
        "            plan_count=len(live_ids),\n"
        "            capacity_total=capacity,\n"
        "            requesting_plan_id=plan_id,\n"
        "            live_ids=live_ids,\n"
        "        )\n"
        "        if admitted:\n"
        "            return STARTED, 'slot_free'\n"
        "        return BLOCKED_BY_CAPACITY, 'no_eligible_victim'\n"
    )
    analysis = analyze_start_admission(source)
    assert analysis.found, "the synthetic source defines _do_start()"
    assert analysis.admission_calls, (
        "the detector did not see the admission call: "
        f"{analysis.admission_calls!r}"
    )
    assert analysis.violation is False, (
        "a start that asks the admission function was judged a violation; "
        f"found {analysis.ledger_reads!r}"
    )


def test_a_missing_start_is_a_violation() -> None:
    """A target that cannot be found must fail, not pass.

    A gate that resolves to "nothing found" and reads that as "nothing
    wrong" is how a check that checks nothing survives for years.
    """
    analysis = analyze_start_admission(
        "def some_other_function():\n    return 1\n"
    )
    assert analysis.found is False
    assert analysis.violation is True, (
        "a missing explicit start was judged clean — the gate would pass "
        "on every version of the code that renames or removes it"
    )


if __name__ == "__main__":  # pragma: no cover - convenience only
    _path, _source = locate_admission_module()
    _analysis = admission_analysis()
    print(
        f"admission module: {_path}\n"
        f"ledger reads: {list(_analysis.ledger_reads)}\n"
        f"plan_count reads: {list(_analysis.plan_count_reads)}\n"
        f"violation: {_analysis.violation}"
    )