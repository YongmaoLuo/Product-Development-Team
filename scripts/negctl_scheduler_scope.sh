#!/usr/bin/env bash
# scripts/negctl_scheduler_scope.sh — the negative control for the
# scheduler's scope criterion (过滤判据).
#
# The bug this control is about
# -----------------------------
# The scheduler page used to show six leftover plans — test residue with a
# creation phase, no tasks, no execution and no verification.  The
# criterion that hides them is a pure function of **data facts**: a plan
# is in scope when it carries a task, an execution or a verification —
# any one of the three is enough — or when its phase is not a creation
# phase.
#
# The clause that is easy to drop is ``task_count``.  It is the one that
# looks redundant next to the other two: a plan whose tasks were
# generated but which has not started yet carries no execution row and no
# verification row, so an implementer who reads ``plan_tasks`` and finds
# it empty may conclude the plan has no work and delete the clause.
#
# The consequence is **silent hiding**: the plans the scheduler is about
# to pick up — the ones sitting in ``tasks_generation`` or
# ``test_approved``, or whose phase was rolled back to ``prd_review`` —
# simply do not appear on the page.  Nothing raises, nothing is slower,
# and the panel still looks plausible.
#
# Why a control is needed at all
# ------------------------------
# "The fix works" is only half of the claim, and it is the easy half: the
# truth table shows that a plan with a task and nothing else is in scope.
#
# The other half is "the bug was there".  Without it the criterion could
# be a no-op and the truth table would still be green — a suite that
# passes on both the broken and the fixed code measures nothing about the
# fix.  That half is what a negative control is for, and this script is
# it:
#
#   RED   — the PRE-FIX source (read out of git, never out of the working
#           tree) really did have no ``task_count`` clause in its scope
#           criterion;
#   GREEN — the current source's criterion reads all three facts, and
#           combines them with "or";
#   GREEN — the current read model really applies the criterion;
#   GREEN — the behavioural suite for the criterion passes.
#
# A control that cannot fail is not a control.  If the baseline no longer
# shows the pre-fix shape, this script exits non-zero and says so instead
# of reporting a vacuous PASS — and the same holds for a baseline it
# cannot read at all.
#
# Choosing the baseline
# ----------------------
# The baseline is the PRE-FIX source, and the control is only worth
# anything if that source really is the pre-fix source.  There are two
# ways to get one, in the order they are tried:
#
#   1. ``SCHED_SCOPE_PREFIX_REV`` — an explicit revision, used as given.
#      This is how CI pins the control to one commit (see
#      ``.github/workflows/ci.yml``), and it is the only way to point the
#      control at a baseline that is not in this repository's history.
#
#   2. The history of ``backend/plan_scheduler/snapshot.py``: the most
#      recent revision whose scope criterion does not read
#      ``task_count``.  That revision is the pre-fix source by definition
#      — it is the last state of the file in which the clause the fix
#      depends on was not there.
#
#      A moving ref cannot do this job.  ``origin/main`` stops holding the
#      pre-fix source the moment the fix is merged, so a control pinned to
#      it would start failing on merge day for a reason that has nothing
#      to do with the claim it is making.
#
# There is no third way.  A control that cannot find a baseline cannot
# run, and it says so and exits non-zero.  A control that quietly fell
# back to "there was nothing to check" would read exactly like a control
# that passed.
#
# Usage
# -----
#   bash scripts/negctl_scheduler_scope.sh
#   SCHED_SCOPE_PREFIX_REV=<rev> bash scripts/negctl_scheduler_scope.sh
#
# ``SCHED_SCOPE_PREFIX_REV`` names the revision that holds the PRE-FIX
# source.  When it is set, that revision is the baseline; when it is not
# set, the script finds one (see "Choosing the baseline" above).  When
# the baseline cannot be resolved (no git, unknown ref, the file missing
# at that ref) the script exits non-zero and says why.  It never skips a
# check silently: a skipped control reads exactly like a passed one.
#
# Exit contract
# -------------
#   * exit 0 — the control is established (RED, three GREENs, PASS)
#   * exit 1 — a check fired (the control is vacuous, or the fix regressed)
#   * exit 2 — the control could not run (no git / unknown rev / no python)
#
# Boundary: read-only
# --------------------
# The baseline is read with ``git show <rev>:<path>`` into a temporary
# directory, and that directory is removed on every exit path.  The
# working tree is never written to and no ref is created or moved.  The
# only thing this script writes is inside its own ``mktemp -d``
# directory.

set -uo pipefail

# ---------------------------------------------------------------------------
# Path resolution — the script lives at ``<project_root>/scripts/`` so the
# project root is the parent of its own directory.  ``BASH_SOURCE`` rather
# than ``$0`` so an absolute, a relative and a ``sh``-style invocation all
# resolve the same way.
# ---------------------------------------------------------------------------

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
PROJECT_ROOT="$(cd "$SCRIPT_DIR/.." && pwd)"
BACKEND_DIR="$PROJECT_ROOT/backend"
VENV_PY="$BACKEND_DIR/.venv/bin/python3"

#: The file the control reads — the pre-fix baseline and the working-tree
#: copy are the same path, at two different revisions.  It is the read
#: model, because the read model is where the criterion is written down
#: and where it is applied.
TARGET_REL="backend/plan_scheduler/snapshot.py"

#: The behavioural suites for the criterion, relative to ``backend/``
#: (pytest is invoked with ``cwd=backend/``, which is where
#: ``backend/pytest.ini`` and the venv live).  Three layers, because they
#: can each go red on their own: the unit truth table, the integration
#: suite (which puts a residual-looking name on a plan that has facts),
#: and the static gate that forbids the criterion from reading plan
#: names.
TEST_RELS=(
    "tests/unit/plan_scheduler/test_in_scheduler_scope.py"
    "tests/integration/plan_scheduler/test_scheduler_scope_filter.py"
    "tests/static_gates/test_scheduler_scope_has_no_plan_name_hardcoding.py"
)

#: The revision that holds the pre-fix source.  Set from the environment
#: when the caller pins one; empty means "the script finds the baseline
#: itself" (see "Choosing the baseline" in the header).  An env var that
#: is set but empty is an error, not an invitation to guess: the caller
#: said which revision it meant and named nothing.
if [ "${SCHED_SCOPE_PREFIX_REV+x}" = "x" ]; then
    PREFIX_REV="$SCHED_SCOPE_PREFIX_REV"
    if [ -z "$PREFIX_REV" ]; then
        echo "ERROR: SCHED_SCOPE_PREFIX_REV is empty — it must name the revision that holds the pre-fix source" >&2
        exit 2
    fi
else
    PREFIX_REV=""
fi

# ---------------------------------------------------------------------------
# Scratch space — everything this script writes lives here, and the trap
# removes it on every exit path (including the failure paths).
# ---------------------------------------------------------------------------

WORK_DIR="$(mktemp -d "${TMPDIR:-/tmp}/negctl_scheduler_scope.XXXXXX")" || {
    echo "ERROR: could not create a temporary directory" >&2
    exit 2
}

cleanup() { rm -rf "$WORK_DIR"; }
trap cleanup EXIT INT TERM

# ---------------------------------------------------------------------------
# Pre-flight — exit 2 rather than 1, so a caller can tell "the control
# found a problem" apart from "the control could not run".
# ---------------------------------------------------------------------------

if ! command -v git >/dev/null 2>&1; then
    echo "ERROR: git is not on PATH — the pre-fix baseline cannot be read" >&2
    exit 2
fi

if ! git -C "$PROJECT_ROOT" rev-parse --verify --quiet HEAD >/dev/null 2>&1; then
    echo "ERROR: no HEAD commit in $PROJECT_ROOT — nothing to compare against" >&2
    exit 2
fi

CURRENT_FILE="$PROJECT_ROOT/$TARGET_REL"
if [ ! -f "$CURRENT_FILE" ]; then
    echo "ERROR: the current source is missing: $TARGET_REL" >&2
    exit 2
fi

# The behavioural suite must run on the project venv (CLAUDE.md: never run
# pytest on the system interpreter), so a missing venv is a setup error and
# not a fallback — and since the suite is mandatory, the analyser uses the
# same interpreter rather than carrying a second, unreachable code path.
if [ ! -x "$VENV_PY" ]; then
    echo "ERROR: the project venv python is missing: $VENV_PY" >&2
    echo "       create it per CLAUDE.md — the behavioural check must not run on the system interpreter" >&2
    exit 2
fi
PYTHON_CMD="$VENV_PY"

# ---------------------------------------------------------------------------
# The analyser — written into the scratch directory, not into the tree.
#
# It answers three questions about the read model's own source:
#
#   * is there a scope criterion, and which facts does it read;
#   * are those facts combined with "or" or with "and";
#   * does the read model apply the criterion at all.
#
# It prints ``key=value`` facts; the shell above reads them.  The walk is
# by AST, not by text: a text match would also fire on the docstring that
# explains the clause, and the explanation is not the criterion.
# ---------------------------------------------------------------------------

ANALYSER="$WORK_DIR/analyse_scheduler_scope.py"

cat > "$ANALYSER" <<'PYEOF'
#!/usr/bin/env python3
"""Locate the scheduler's scope criterion in the read model's own source.

Prints ``key=value`` facts on stdout; the shell wrapper reads them.

Usage
-----
    analyse_scheduler_scope.py <file>

Facts
-----
``scope_function_found``
    1 when the module defines the scope criterion.
``scope_reads_task_count``
    1 when the criterion reads ``task_count`` — the clause that keeps a
    plan whose tasks were generated but which has not started yet on the
    page.
``scope_reads_execution``
    1 when the criterion reads ``has_execution``.
``scope_reads_verification``
    1 when the criterion reads ``has_verification``.
``scope_or_facts``
    The largest number of distinct facts combined by a single ``or``.
    Three is the answer the criterion is written to give; one means the
    criterion is not the "or" it claims to be, and ``and`` would hide
    more than it should.
``scope_or_reads_task_count``
    1 when one of those ``or``s reads ``task_count``.  This is the
    clause's own check: a criterion that still *reads* the fact but no
    longer combines it with the others has lost the clause, and that is
    the degradation this control is about.
``scope_filters_rows``
    1 when the criterion is used as a **filter** — the test of a
    comprehension over the plan rows.  A criterion that is defined and
    never filters hides nothing, and hides nothing it should.
``scope_called``
    1 when the criterion is called at all.
``module_reads_task_count``
    1 when the module reads ``task_count`` anywhere at all — used only to
    describe a baseline that has no criterion of its own.
"""

import ast
import sys

#: The name of the scope criterion.  A *name* is stable in a way a line
#: number is not, and the name is what callers import.
SCOPE_FUNCTION_NAME = "in_scheduler_scope"

#: The facts the criterion is allowed to read.
FACT_NAMES = {
    "task_count": "task_count",
    "has_execution": "has_execution",
    "has_verification": "has_verification",
}


def _reads_fact(node, fact):
    """True when the subtree reads *fact* — by name, attribute or key."""
    for sub in ast.walk(node):
        if isinstance(sub, ast.Name) and sub.id == fact:
            return True
        if isinstance(sub, ast.Attribute) and sub.attr == fact:
            return True
        if (
            isinstance(sub, ast.Subscript)
            and isinstance(sub.slice, ast.Constant)
            and sub.slice.value == fact
        ):
            return True
    return False


def _facts_read(node):
    """The set of facts the subtree reads."""
    return {fact for fact in FACT_NAMES if _reads_fact(node, fact)}


def _scope_function(tree):
    """The scope criterion of the module, or None."""
    for node in ast.walk(tree):
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            if node.name == SCOPE_FUNCTION_NAME:
                return node
    return None


def _or_facts(function):
    """The largest number of distinct facts one ``or`` combines."""
    best = 0
    for node in ast.walk(function):
        if isinstance(node, ast.BoolOp) and isinstance(node.op, ast.Or):
            facts = set()
            for value in node.values:
                facts |= _facts_read(value)
            best = max(best, len(facts))
    return best


def _or_reads_task_count(function):
    """Whether one ``or`` that combines two facts or more reads the count.

    This is the clause's own check, and it is deliberately not the same
    as "the function reads ``task_count``": a criterion that still reads
    the fact into a local and then leaves it out of the decision has lost
    the clause, and that is exactly the degradation this control is
    about.
    """
    for node in ast.walk(function):
        if not (isinstance(node, ast.BoolOp) and isinstance(node.op, ast.Or)):
            continue
        facts = set()
        for value in node.values:
            facts |= _facts_read(value)
        if len(facts) >= 2 and "task_count" in facts:
            return 1
    return 0


def _calls_scope(node):
    """True when *node* contains a call of the criterion."""
    for sub in ast.walk(node):
        if not isinstance(sub, ast.Call):
            continue
        func = sub.func
        name = None
        if isinstance(func, ast.Name):
            name = func.id
        elif isinstance(func, ast.Attribute):
            name = func.attr
        if name == SCOPE_FUNCTION_NAME:
            return True
    return False


def _scope_filters_rows(tree):
    """Whether the criterion is used as a filter over a collection."""
    for node in ast.walk(tree):
        if isinstance(node, ast.comprehension):
            for condition in node.ifs:
                if _calls_scope(condition):
                    return 1
    return 0


def main(argv):
    if len(argv) != 2:
        sys.stderr.write("usage: analyse_scheduler_scope.py <file>\n")
        return 2

    path = argv[1]
    try:
        with open(path, encoding="utf-8") as handle:
            source = handle.read()
    except OSError as exc:
        sys.stderr.write("could not read %s: %s\n" % (path, exc))
        return 2

    try:
        tree = ast.parse(source)
    except SyntaxError as exc:
        sys.stderr.write("could not parse %s: %s\n" % (path, exc))
        return 2

    facts = {
        "scope_function_found": 0,
        "scope_reads_task_count": 0,
        "scope_reads_execution": 0,
        "scope_reads_verification": 0,
        "scope_or_facts": 0,
        "scope_or_reads_task_count": 0,
        "scope_called": 0,
        "scope_filters_rows": 0,
        "module_reads_task_count": 0,
    }

    if _reads_fact(tree, "task_count"):
        facts["module_reads_task_count"] = 1

    function = _scope_function(tree)
    if function is not None:
        facts["scope_function_found"] = 1
        facts["scope_reads_task_count"] = 1 if _reads_fact(function, "task_count") else 0
        facts["scope_reads_execution"] = (
            1 if _reads_fact(function, "has_execution") else 0
        )
        facts["scope_reads_verification"] = (
            1 if _reads_fact(function, "has_verification") else 0
        )
        facts["scope_or_facts"] = _or_facts(function)
        facts["scope_or_reads_task_count"] = _or_reads_task_count(function)

    facts["scope_called"] = 1 if _calls_scope(tree) else 0
    facts["scope_filters_rows"] = _scope_filters_rows(tree)

    for key in sorted(facts):
        sys.stdout.write("%s=%s\n" % (key, facts[key]))
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
PYEOF

# ---------------------------------------------------------------------------
# Running the analyser.  ``analyse`` stores the facts in ANALYZER_FACTS and
# returns the analyser's exit code; ``fact`` reads one of them.
# ---------------------------------------------------------------------------

ANALYZER_FACTS=""

analyse() {
    ANALYZER_FACTS="$("$PYTHON_CMD" "$ANALYSER" "$1" 2> "$WORK_DIR/analyse.err")"
    local rc=$?
    if [ "$rc" -ne 0 ]; then
        echo "ERROR: could not analyse $1" >&2
        sed 's/^/       /' "$WORK_DIR/analyse.err" >&2
    fi
    return "$rc"
}

fact() {
    printf '%s\n' "$ANALYZER_FACTS" | grep -E "^$1=" | head -n 1 | sed "s/^$1=//"
}

# ---------------------------------------------------------------------------
# Choosing the baseline.
#
# Two ways to get one, in the order they are tried (see the header for why
# each of them exists):
#
#   1. ``SCHED_SCOPE_PREFIX_REV`` — an explicit revision.
#   2. The history of the read model: the most recent revision whose
#      scope criterion does not read ``task_count``.
#
# Whatever the source, the baseline goes through the same analyser and the
# same assertions — the RED check below is what decides whether the
# baseline really carries the pre-fix shape.
# ---------------------------------------------------------------------------

#: The file the baseline was read into, and a description of where it came
#: from (used in the report and in the failure messages).
BASELINE_FILE=""
BASELINE_LABEL=""

read_baseline_from_revision() {
    local rev="$1"
    local out="$WORK_DIR/baseline_snapshot.py"

    if ! git -C "$PROJECT_ROOT" rev-parse --verify --quiet "${rev}^{commit}" >/dev/null 2>&1; then
        echo "ERROR: baseline revision not found: $rev" >&2
        echo "       set SCHED_SCOPE_PREFIX_REV to a revision that holds the pre-fix source" >&2
        exit 2
    fi

    if ! git -C "$PROJECT_ROOT" show "${rev}:${TARGET_REL}" > "$out" 2> "$WORK_DIR/show.err"; then
        echo "ERROR: could not read ${rev}:${TARGET_REL}" >&2
        sed 's/^/       /' "$WORK_DIR/show.err" >&2
        exit 2
    fi

    if [ ! -s "$out" ]; then
        echo "ERROR: the baseline ${rev}:${TARGET_REL} is empty" >&2
        exit 2
    fi

    BASELINE_FILE="$out"
    BASELINE_LABEL="revision $rev ($(git -C "$PROJECT_ROOT" rev-parse --short "${rev}^{commit}"))"
}

#: The most recent revision of the read model whose scope criterion does
#: not read ``task_count``.
#:
#: The revisions are visited newest first, and the first one that carries
#: the pre-fix shape is the answer.  "Carries the shape" is decided by
#: the analyser — by the AST, which is where the criterion is — and not by
#: a text match: a text match would also fire on the docstring that
#: explains the clause.
find_baseline_in_history() {
    local rev candidate

    while read -r rev; do
        [ -n "$rev" ] || continue
        candidate="$WORK_DIR/history_candidate.py"

        if ! git -C "$PROJECT_ROOT" show "${rev}:${TARGET_REL}" > "$candidate" 2>/dev/null; then
            continue
        fi

        if ! analyse "$candidate" 2>/dev/null; then
            continue
        fi

        # A revision whose criterion reads the clause is not a pre-fix
        # revision; a revision without a criterion of its own is.
        if [ "$(fact scope_function_found)" = "0" ] \
           || [ "$(fact scope_reads_task_count)" = "0" ]; then
            read_baseline_from_revision "$rev"
            BASELINE_LABEL="revision $rev ($(git -C "$PROJECT_ROOT" rev-parse --short "${rev}^{commit}")) — the most recent revision of $TARGET_REL whose scope criterion does not read task_count"
            return 0
        fi
    done < <(git -C "$PROJECT_ROOT" log --format=%H -- "$TARGET_REL")

    return 1
}

if [ -n "$PREFIX_REV" ]; then
    read_baseline_from_revision "$PREFIX_REV"
elif ! find_baseline_in_history; then
    echo "ERROR: no revision in the history of $TARGET_REL has a scope criterion without the task_count clause," >&2
    echo "       and no baseline was pinned with SCHED_SCOPE_PREFIX_REV" >&2
    echo "       the control has no baseline to check — it cannot run" >&2
    exit 2
fi

# ---------------------------------------------------------------------------
# The control.
# ---------------------------------------------------------------------------

echo "=== negctl scheduler scope — negative control for the scope criterion"
echo "=== baseline: $BASELINE_LABEL"
echo

# --- RED: the pre-fix source really had no task_count clause --------------

if ! analyse "$BASELINE_FILE"; then
    exit 2
fi

BASE_FOUND="$(fact scope_function_found)"
BASE_TASK="$(fact scope_reads_task_count)"
BASE_MODULE_TASK="$(fact module_reads_task_count)"

if [ "$BASE_FOUND" = "0" ]; then
    echo "RED: the pre-fix read model had no scope criterion of its own (task_count read anywhere: $BASE_MODULE_TASK)"
elif [ "$BASE_TASK" = "0" ]; then
    echo "RED: the pre-fix scope criterion did not read task_count"
else
    echo "FAIL: the baseline ($BASELINE_LABEL) DOES read task_count in its scope criterion" >&2
    echo "      the clause this control is meant to prove was absent is there — the control would be vacuous" >&2
    echo "      pick a baseline revision that predates the task_count clause" >&2
    exit 1
fi

# --- GREEN 1: the current criterion reads all three facts -----------------

if ! analyse "$CURRENT_FILE"; then
    exit 2
fi

CUR_FOUND="$(fact scope_function_found)"
CUR_TASK="$(fact scope_reads_task_count)"
CUR_EXEC="$(fact scope_reads_execution)"
CUR_VER="$(fact scope_reads_verification)"
CUR_OR="$(fact scope_or_facts)"
CUR_OR_TASK="$(fact scope_or_reads_task_count)"
CUR_APPLIED="$(fact scope_filters_rows)"
CUR_CALLED="$(fact scope_called)"

if [ "$CUR_FOUND" != "1" ]; then
    echo "FAIL: $TARGET_REL does not define the scope criterion (in_scheduler_scope)" >&2
    echo "      the criterion cannot be located — the control cannot check it" >&2
    exit 1
fi

if [ "$CUR_TASK" != "1" ]; then
    echo "FAIL: the scope criterion in $TARGET_REL does not read task_count" >&2
    echo "      without that clause a plan whose tasks were generated but which has not started" >&2
    echo "      yet is hidden from the page, and the hiding is silent" >&2
    exit 1
fi

if [ "$CUR_OR_TASK" != "1" ]; then
    echo "FAIL: the task_count clause is no longer part of the criterion's 'or' in $TARGET_REL" >&2
    echo "      the fact is still read into a local, but the decision no longer combines it" >&2
    echo "      with the other two — a plan whose tasks were generated but which has not" >&2
    echo "      started yet is hidden from the page, and the hiding is silent" >&2
    exit 1
fi

if [ "$CUR_EXEC" != "1" ] || [ "$CUR_VER" != "1" ]; then
    echo "FAIL: the scope criterion in $TARGET_REL does not read all three facts" >&2
    echo "      (has_execution: $CUR_EXEC, has_verification: $CUR_VER, task_count: $CUR_TASK)" >&2
    echo "      the criterion is an 'or' over the three, and a clause that is missing hides plans" >&2
    exit 1
fi

if [ "$CUR_OR" -lt 2 ] 2>/dev/null; then
    echo "FAIL: the scope criterion in $TARGET_REL does not combine the facts with 'or'" >&2
    echo "      (facts combined by one 'or': $CUR_OR)" >&2
    echo "      an 'and' hides every plan that has only one of the three facts" >&2
    exit 1
fi

echo "GREEN: the current scope criterion reads task_count, has_execution and has_verification, combined with 'or'"

# --- GREEN 2: the read model applies the criterion ------------------------

if [ "$CUR_CALLED" != "1" ]; then
    echo "FAIL: nothing in $TARGET_REL calls the scope criterion" >&2
    echo "      a criterion that is never called hides nothing — and hides nothing it should" >&2
    exit 1
fi

if [ "$CUR_APPLIED" != "1" ]; then
    echo "FAIL: the scope criterion in $TARGET_REL is not used as a filter over the plan rows" >&2
    echo "      a criterion that is called but does not filter is a criterion that hides nothing" >&2
    exit 1
fi

echo "GREEN: the current read model filters the plan rows with the scope criterion"

# --- GREEN 3: the behavioural suite for the criterion passes --------------

PYTEST_OUT="$WORK_DIR/pytest.log"
(
    cd "$BACKEND_DIR" || exit 2
    # The outer pytest session's environment must not leak into this one:
    # PYTEST_ADDOPTS would inject options, and COVERAGE_FILE would point
    # two pytest runs at one coverage file.
    unset PYTEST_ADDOPTS PYTEST_CURRENT_TEST PYTEST_PLUGINS COVERAGE_FILE
    "$VENV_PY" -m pytest "${TEST_RELS[@]}" -p no:cacheprovider
) > "$PYTEST_OUT" 2>&1
PYTEST_RC=$?

if [ "$PYTEST_RC" -ne 0 ]; then
    echo "FAIL: the behavioural suites for the scope criterion failed (pytest exit $PYTEST_RC)" >&2
    echo "      suites: ${TEST_RELS[*]}" >&2
    tail -n 40 "$PYTEST_OUT" >&2
    exit 1
fi

PYTEST_SUMMARY="$(grep -E '[0-9]+ (passed|failed|error)' "$PYTEST_OUT" | tail -n 1)"
echo "=== pytest ${TEST_RELS[*]} -> ${PYTEST_SUMMARY:-no summary line} (exit $PYTEST_RC)"
echo "GREEN: the scope-criterion behavioural suites passed"

echo
echo "PASS: negctl-scheduler-scope"
exit 0
