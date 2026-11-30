#!/usr/bin/env bash
# scripts/negctl_scheduler_plan_count.sh — the negative control for the
# admission caliber (准入口径).
#
# The bug this control is about
# -----------------------------
# Whether a plan may take a slot used to be decided by the **ledger's own
# row count** — the number of slots the capacity ledger had handed out.
# The ledger records the plans that went through *admission*, so the plans
# that were started without the scheduler's help (``start_all``, a
# verification round started directly, a plan adopted after a restart) are
# working and are not in it.  A ledger-only count therefore says "there is
# room" while the machine is full, and the next plan walks in silently:
# ``used`` on the panel reads 4, the machine runs 6 plans, and the
# admission lets a seventh in.
#
# The caliber that replaced it is the number of plans that are **working**
# — ``plan_count``, the same number the panel draws as "used" — so the
# panel and the admission cannot disagree about how full the machine is.
#
# Why a control is needed at all
# ------------------------------
# "The fix works" is only half of the claim, and it is the easy half: the
# behavioural suite shows that a plan-count-full scheduler refuses the
# next plan, and that a ledger-full one would have let it in.
#
# The other half is "the bug was there".  Without it the fix could be a
# no-op and the behavioural suite would still be green — a suite that
# passes on both the broken and the fixed code measures nothing about the
# fix.  That half is what a negative control is for, and this script is it:
#
#   RED   — the PRE-FIX source (read out of git, never out of the working
#           tree) really did decide the admission on the ledger's own
#           count;
#   GREEN — the current source decides it on the plan count, and does not
#           read the ledger's count on the way;
#   GREEN — ``capacity.admit_plan`` reads ``plan_count`` and reads no
#           ledger count at all;
#   GREEN — the behavioural suite for the caliber passes.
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
#   1. ``SCHED_PLAN_COUNT_PREFIX_REV`` — an explicit revision, used as
#      given.  This is how CI pins the control to one commit (see
#      ``.github/workflows/ci.yml``), and it is the only way to point the
#      control at a baseline that is not in this repository's history.
#
#   2. The history of ``backend/plan_scheduler/engine.py``: the most
#      recent revision whose tick still assigned the used count from the
#      ledger's own count.  That revision is the pre-fix source by
#      definition — it is the last state of the file in which the shape
#      the fix removed was still there.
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
#   bash scripts/negctl_scheduler_plan_count.sh
#   SCHED_PLAN_COUNT_PREFIX_REV=<rev> bash scripts/negctl_scheduler_plan_count.sh
#
# ``SCHED_PLAN_COUNT_PREFIX_REV`` names the revision that holds the
# PRE-FIX source.  When it is set, that revision is the baseline; when it
# is not set, the script finds one (see "Choosing the baseline" above).
# When the baseline cannot be resolved (no git, unknown ref, the file
# missing at that ref) the script exits non-zero and says why.  It never
# skips a check silently: a skipped control reads exactly like a passed
# one.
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
#: copy are the same path, at two different revisions.  It is the engine
#: because the engine is where the decision is made: ``capacity.py`` holds
#: the pure function, but the tick is what decides.
TARGET_REL="backend/plan_scheduler/engine.py"

#: The module that holds the admission decision itself.  The control
#: asserts that its body reads the working-plan count and reads no
#: ledger count — the caliber, stated where it is written down.
CAPACITY_REL="backend/plan_scheduler/capacity.py"

#: The behavioural suites for the caliber, relative to ``backend/``
#: (pytest is invoked with ``cwd=backend/``, which is where
#: ``backend/pytest.ini`` and the venv live).  Three layers, because
#: they can each go red on their own: the unit truth table, the
#: four-path integration suite (whose parameterised ``ledger`` branch is
#: the standing permanent negative control), and the static gate.
TEST_RELS=(
    "tests/unit/plan_scheduler/test_capacity_admission.py"
    "tests/integration/plan_scheduler/test_fleet_four_paths.py"
    "tests/static_gates/test_capacity_admission_reads_plan_count.py"
)

#: The revision that holds the pre-fix source.  Set from the environment
#: when the caller pins one; empty means "the script finds the baseline
#: itself" (see "Choosing the baseline" in the header).  An env var that
#: is set but empty is an error, not an invitation to guess: the caller
#: said which revision it meant and named nothing.
if [ "${SCHED_PLAN_COUNT_PREFIX_REV+x}" = "x" ]; then
    PREFIX_REV="$SCHED_PLAN_COUNT_PREFIX_REV"
    if [ -z "$PREFIX_REV" ]; then
        echo "ERROR: SCHED_PLAN_COUNT_PREFIX_REV is empty — it must name the revision that holds the pre-fix source" >&2
        exit 2
    fi
else
    PREFIX_REV=""
fi

# ---------------------------------------------------------------------------
# Scratch space — everything this script writes lives here, and the trap
# removes it on every exit path (including the failure paths).
# ---------------------------------------------------------------------------

WORK_DIR="$(mktemp -d "${TMPDIR:-/tmp}/negctl_scheduler_plan_count.XXXXXX")" || {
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

CURRENT_CAPACITY="$PROJECT_ROOT/$CAPACITY_REL"
if [ ! -f "$CURRENT_CAPACITY" ]; then
    echo "ERROR: the current source is missing: $CAPACITY_REL" >&2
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
# It answers two questions about the scheduler's own source:
#
#   * where does the tick's used count come from — the ledger's own count
#     or the number of working plans; and does the admission decision
#     compare that count against the capacity;
#   * does the admission function read the working-plan count, and does it
#     read any ledger count.
#
# It prints ``key=value`` facts; the shell above reads them.  The walk is
# by AST, not by text: a text match would also fire on a mention in a
# docstring or a log line, and the ledger's count IS allowed to appear in
# a diagnostic line — it is only forbidden in the decision.
# ---------------------------------------------------------------------------

ANALYSER="$WORK_DIR/analyse_scheduler_caliber.py"

cat > "$ANALYSER" <<'PYEOF'
#!/usr/bin/env python3
"""Locate the admission caliber in the scheduler's own source.

Prints ``key=value`` facts on stdout; the shell wrapper reads them.

Usage
-----
    analyse_scheduler_caliber.py engine <engine.py>
    analyse_scheduler_caliber.py capacity <capacity.py>

Facts for ``engine``
--------------------
``used_assignments``
    How many statements assign the tick's ``state["used"]``.
``used_from_ledger``
    How many of those read the ledger's own count — the ledger-only
    caliber this control is about.
``used_from_plan_source``
    How many of those read the number of working plans — the count of
    the live plan set, or a projection named after it.
``admission_compares_used``
    1 when a comparison reads ``state["used"]`` and ``state["capacity"]``
    — the admission decision itself.
``admission_compares_ledger_used``
    1 when a comparison reads ``state["ledger_used"]`` — the decision
    made on the ledger's count.

Facts for ``capacity``
----------------------
``admit_plan_found``
    1 when the module defines ``admit_plan``.
``admit_reads_plan_count``
    1 when its body reads the working-plan count.
``admit_reads_ledger``
    1 when its body reads the ledger's own count.
``admit_ledger_names``
    The offending names, comma separated — for the failure message.
"""

import ast
import sys

#: Identifiers that name **the ledger's own slot count**.  The control is
#: not written against one spelling: the point of the rule is that the
#: decision stops depending on that number, however it is spelled.
LEDGER_COUNT_NAMES = frozenset(
    {
        "ledger_used",
        "ledger_count",
        "ledger_slots",
        "ledger_slot_count",
        "used_slots",
        "slots_used",
    }
)

#: Method names that read a count off a ledger object.  Only a call on
#: something whose chain mentions a ledger is a hit — ``metrics.used()``
#: is not the ledger.
LEDGER_SLOT_METHODS = frozenset(
    {"used", "slot_count", "used_slots", "slots_used"}
)

#: Identifiers that name **the number of plans that are working** — the
#: number the decision is supposed to be written against.
PLAN_COUNT_NAMES = frozenset({"plan_count"})

#: The owners whose count is the ledger's own.
LEDGER_OWNERS = frozenset({"ledger", "_ledger"})

#: Words that mark a collection as the set of working plans.  A plan
#: count is the size of the live plan set, so the name of the thing being
#: counted says so.
LIVE_PLAN_WORDS = ("live", "plan")


def _call_name(node):
    """The last name of a call target — ``ledger.used`` is ``used``."""
    if isinstance(node, ast.Attribute):
        return node.attr
    if isinstance(node, ast.Name):
        return node.id
    return ""


def _const_key(node):
    """The constant string key of a subscript, or None."""
    if isinstance(node, ast.Subscript) and isinstance(node.slice, ast.Constant):
        if isinstance(node.slice.value, str):
            return node.slice.value
    return None


def _is_ledger_owner(node):
    """True for an expression that names the ledger."""
    if isinstance(node, ast.Name):
        return node.id in LEDGER_OWNERS
    if isinstance(node, ast.Attribute):
        return node.attr in LEDGER_OWNERS
    return False


def _is_state_subscript(node, key):
    """True for ``state["key"]`` — on a name called state, or an attribute."""
    if not isinstance(node, ast.Subscript):
        return False
    if _const_key(node) != key:
        return False
    base = node.value
    if isinstance(base, ast.Name):
        return base.id == "state"
    if isinstance(base, ast.Attribute):
        return base.attr == "state" or base.attr.endswith("_state")
    return False


def _reads_state_key(node, key):
    """True when the subtree reads ``state["key"]``."""
    for sub in ast.walk(node):
        if _is_state_subscript(sub, key):
            return True
    return False


def _ledger_names_in(node):
    """Every name in the subtree that reads the ledger's own count."""
    names = set()
    for sub in ast.walk(node):
        if isinstance(sub, ast.Name) and sub.id in LEDGER_COUNT_NAMES:
            names.add(sub.id)
        elif isinstance(sub, ast.Attribute) and sub.attr in LEDGER_COUNT_NAMES:
            names.add(sub.attr)
        elif isinstance(sub, ast.Subscript):
            key = _const_key(sub)
            if key in LEDGER_COUNT_NAMES:
                names.add(key)
        elif (
            isinstance(sub, ast.Call)
            and isinstance(sub.func, ast.Attribute)
            and sub.func.attr in LEDGER_SLOT_METHODS
            and _is_ledger_owner(sub.func.value)
        ):
            names.add(sub.func.attr)
    return sorted(names)


def _reads_ledger_count(node):
    """True when the subtree reads the ledger's own slot count."""
    return bool(_ledger_names_in(node))


def _reads_plan_count(node):
    """True when the subtree reads the working-plan count."""
    for sub in ast.walk(node):
        if isinstance(sub, ast.Name) and sub.id in PLAN_COUNT_NAMES:
            return True
        if isinstance(sub, ast.Attribute) and sub.attr in PLAN_COUNT_NAMES:
            return True
        if isinstance(sub, ast.Subscript) and _const_key(sub) in PLAN_COUNT_NAMES:
            return True
    return False


def _mentions_live_plan(name):
    """True for a name that says "the set of working plans"."""
    lowered = name.lower()
    return any(word in lowered for word in LIVE_PLAN_WORDS)


def _bound_names(function):
    """Map a local name to the expression it is bound to, in *function*."""
    bound = {}
    for node in ast.walk(function):
        if isinstance(node, ast.Assign):
            for target in node.targets:
                if isinstance(target, ast.Name):
                    bound[target.id] = node.value
    return bound


def _is_plan_source(value, bound):
    """True when *value* reads the number of working plans.

    Two shapes count: the size of the live plan set (``len(live_ids)``)
    and a projection named after it (``fleet.plan_count``).  The set is
    recognised through the name it is bound to, so a rename of the local
    variable does not make the control blind.
    """
    if isinstance(value, ast.Call):
        name = _call_name(value.func)
        if name == "len":
            argument = value.args[0] if value.args else None
            if argument is None:
                return False
            if isinstance(argument, ast.Name):
                if _mentions_live_plan(argument.id):
                    return True
                bound_value = bound.get(argument.id)
                if bound_value is not None and _mentions_live_plan(
                    _call_name(bound_value.func)
                    if isinstance(bound_value, ast.Call)
                    else ""
                ):
                    return True
                return False
            return _mentions_live_plan(_call_name(argument.func)) if isinstance(
                argument, ast.Call
            ) else False
        if _mentions_live_plan(name) and "count" in name.lower():
            return True
    if isinstance(value, ast.Attribute):
        return value.attr in PLAN_COUNT_NAMES
    if isinstance(value, ast.Name):
        return value.id in PLAN_COUNT_NAMES
    return False


def _engine_facts(tree):
    facts = {
        "used_assignments": 0,
        "used_from_ledger": 0,
        "used_from_plan_source": 0,
        "admission_compares_used": 0,
        "admission_compares_ledger_used": 0,
    }

    for function in ast.walk(tree):
        if not isinstance(function, (ast.FunctionDef, ast.AsyncFunctionDef)):
            continue
        bound = _bound_names(function)
        for node in ast.walk(function):
            if isinstance(node, ast.Assign):
                for target in node.targets:
                    if not _is_state_subscript(target, "used"):
                        continue
                    facts["used_assignments"] += 1
                    if _reads_ledger_count(node.value):
                        facts["used_from_ledger"] += 1
                    elif _is_plan_source(node.value, bound):
                        facts["used_from_plan_source"] += 1
            elif isinstance(node, ast.Compare):
                operands = [node.left] + list(node.comparators)
                if any(_reads_state_key(op, "used") for op in operands) and any(
                    _reads_state_key(op, "capacity") for op in operands
                ):
                    facts["admission_compares_used"] = 1
                if any(_reads_state_key(op, "ledger_used") for op in operands):
                    facts["admission_compares_ledger_used"] = 1

    return facts


def _capacity_facts(tree):
    facts = {
        "admit_plan_found": 0,
        "admit_reads_plan_count": 0,
        "admit_reads_ledger": 0,
        "admit_ledger_names": "",
    }

    for node in ast.walk(tree):
        if not isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            continue
        if node.name != "admit_plan":
            continue
        facts["admit_plan_found"] = 1
        body = ast.Module(body=node.body, type_ignores=[])
        facts["admit_reads_plan_count"] = 1 if _reads_plan_count(body) else 0
        names = _ledger_names_in(body)
        facts["admit_reads_ledger"] = 1 if names else 0
        facts["admit_ledger_names"] = ",".join(names)
        break

    return facts


def main(argv):
    if len(argv) != 3:
        sys.stderr.write(
            "usage: analyse_scheduler_caliber.py <engine|capacity> <file>\n"
        )
        return 2

    mode, path = argv[1], argv[2]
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

    if mode == "engine":
        facts = _engine_facts(tree)
    elif mode == "capacity":
        facts = _capacity_facts(tree)
    else:
        sys.stderr.write("unknown mode: %s\n" % mode)
        return 2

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
    ANALYZER_FACTS="$("$PYTHON_CMD" "$ANALYSER" "$1" "$2" 2> "$WORK_DIR/analyse.err")"
    local rc=$?
    if [ "$rc" -ne 0 ]; then
        echo "ERROR: could not analyse $2 ($1)" >&2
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
#   1. ``SCHED_PLAN_COUNT_PREFIX_REV`` — an explicit revision.
#   2. The history of the engine: the most recent revision whose tick
#      still assigned the used count from the ledger's own count.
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
    local out="$WORK_DIR/baseline_engine.py"

    if ! git -C "$PROJECT_ROOT" rev-parse --verify --quiet "${rev}^{commit}" >/dev/null 2>&1; then
        echo "ERROR: baseline revision not found: $rev" >&2
        echo "       set SCHED_PLAN_COUNT_PREFIX_REV to a revision that holds the pre-fix source" >&2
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

#: The most recent revision of the engine that still decided the used
#: count on the ledger's own count.
#:
#: The revisions are visited newest first, and the first one that carries
#: the pre-fix shape is the answer.  "Carries the shape" is decided by
#: the analyser — by the AST, which is where the decision is — and not by
#: a text match: a text match would also fire on the diagnostic line that
#: reports the ledger's count beside the real one, which is allowed.
find_baseline_in_history() {
    local rev candidate ledger_count

    while read -r rev; do
        [ -n "$rev" ] || continue
        candidate="$WORK_DIR/history_candidate.py"

        if ! git -C "$PROJECT_ROOT" show "${rev}:${TARGET_REL}" > "$candidate" 2>/dev/null; then
            continue
        fi

        if ! analyse engine "$candidate" 2>/dev/null; then
            continue
        fi

        ledger_count="$(fact used_from_ledger)"
        case "$ledger_count" in
            ''|*[!0-9]*) continue ;;
        esac

        if [ "$ledger_count" -ge 1 ]; then
            read_baseline_from_revision "$rev"
            BASELINE_LABEL="revision $rev ($(git -C "$PROJECT_ROOT" rev-parse --short "${rev}^{commit}")) — the most recent revision of $TARGET_REL that still decided the used count on the ledger's own count"
            return 0
        fi
    done < <(git -C "$PROJECT_ROOT" log --format=%H -- "$TARGET_REL")

    return 1
}

if [ -n "$PREFIX_REV" ]; then
    read_baseline_from_revision "$PREFIX_REV"
elif ! find_baseline_in_history; then
    echo "ERROR: no revision in the history of $TARGET_REL decides the used count on the ledger's own count," >&2
    echo "       and no baseline was pinned with SCHED_PLAN_COUNT_PREFIX_REV" >&2
    echo "       the control has no baseline to check — it cannot run" >&2
    exit 2
fi

# ---------------------------------------------------------------------------
# The control.
# ---------------------------------------------------------------------------

echo "=== negctl scheduler plan-count — negative control for the admission caliber"
echo "=== baseline: $BASELINE_LABEL"
echo

# --- RED: the pre-fix source really did decide on the ledger's count ------

if ! analyse engine "$BASELINE_FILE"; then
    exit 2
fi

BASE_USED_LEDGER="$(fact used_from_ledger)"
BASE_USED_PLAN="$(fact used_from_plan_source)"
BASE_COMPARES="$(fact admission_compares_used)"

if [ "$BASE_USED_LEDGER" = "0" ] || [ "$BASE_USED_PLAN" != "0" ]; then
    echo "FAIL: the baseline ($BASELINE_LABEL) does NOT decide the tick's used count on the ledger's own count" >&2
    echo "      (ledger-sourced assignments: $BASE_USED_LEDGER, plan-sourced: $BASE_USED_PLAN)" >&2
    echo "      the ledger-only caliber this control is meant to prove is not there — the control would be vacuous" >&2
    echo "      pick a baseline revision that predates the plan-count caliber" >&2
    exit 1
fi

if [ "$BASE_COMPARES" != "1" ]; then
    echo "FAIL: the baseline ($BASELINE_LABEL) has no comparison of state['used'] against state['capacity']" >&2
    echo "      the admission decision cannot be located — the control would be measuring nothing" >&2
    exit 1
fi

echo "RED: the pre-fix engine decided the used count on the ledger's own count (state['ledger_used'] beside it)"

# --- GREEN 1: the current engine decides on the plan count ----------------

if ! analyse engine "$CURRENT_FILE"; then
    exit 2
fi

CUR_USED_LEDGER="$(fact used_from_ledger)"
CUR_USED_PLAN="$(fact used_from_plan_source)"
CUR_COMPARES="$(fact admission_compares_used)"
CUR_COMPARES_LEDGER="$(fact admission_compares_ledger_used)"

if [ "$CUR_USED_LEDGER" != "0" ]; then
    echo "FAIL: $TARGET_REL still assigns the tick's used count from the ledger's own count" >&2
    echo "      the ledger records only the plans that went through admission, so a ledger-only count" >&2
    echo "      says 'there is room' while the machine is full" >&2
    exit 1
fi

if [ "$CUR_USED_PLAN" = "0" ]; then
    echo "FAIL: $TARGET_REL does not assign the tick's used count from the number of working plans" >&2
    echo "      neither the ledger's count nor the plan count — the caliber cannot be located" >&2
    exit 1
fi

if [ "$CUR_COMPARES" != "1" ] || [ "$CUR_COMPARES_LEDGER" = "1" ]; then
    echo "FAIL: $TARGET_REL does not compare the plan count against the capacity" >&2
    echo "      (compares the used count: $CUR_COMPARES, compares the ledger's count: $CUR_COMPARES_LEDGER)" >&2
    exit 1
fi

echo "GREEN: current $TARGET_REL decides the admission on the number of working plans"

# --- GREEN 2: the admission function reads the plan count ----------------

if ! analyse capacity "$CURRENT_CAPACITY"; then
    exit 2
fi

CUR_ADMIT_FOUND="$(fact admit_plan_found)"
CUR_ADMIT_PLAN="$(fact admit_reads_plan_count)"
CUR_ADMIT_LEDGER="$(fact admit_reads_ledger)"
CUR_ADMIT_NAMES="$(fact admit_ledger_names)"

if [ "$CUR_ADMIT_FOUND" != "1" ]; then
    echo "FAIL: $CAPACITY_REL does not define admit_plan" >&2
    echo "      the admission decision has no function to locate — the control cannot check its caliber" >&2
    exit 1
fi

if [ "$CUR_ADMIT_PLAN" != "1" ]; then
    echo "FAIL: admit_plan in $CAPACITY_REL does not read the working-plan count" >&2
    echo "      a decision that reads no plan count decides nothing, and 'no ledger read' would be true of it" >&2
    exit 1
fi

if [ "$CUR_ADMIT_LEDGER" = "1" ]; then
    echo "FAIL: admit_plan in $CAPACITY_REL reads the ledger's own count ($CUR_ADMIT_NAMES)" >&2
    echo "      the caliber is the number of working plans, not the number of slots the ledger handed out" >&2
    exit 1
fi

echo "GREEN: admit_plan in $CAPACITY_REL reads plan_count and reads no ledger count"

# --- GREEN 3: the behavioural suite for the caliber passes ----------------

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
    echo "FAIL: the behavioural suites for the admission caliber failed (pytest exit $PYTEST_RC)" >&2
    echo "      suites: ${TEST_RELS[*]}" >&2
    tail -n 40 "$PYTEST_OUT" >&2
    exit 1
fi

PYTEST_SUMMARY="$(grep -E '[0-9]+ (passed|failed|error)' "$PYTEST_OUT" | tail -n 1)"
echo "=== pytest ${TEST_RELS[*]} -> ${PYTEST_SUMMARY:-no summary line} (exit $PYTEST_RC)"
echo "GREEN: the admission-caliber behavioural suites passed"

echo
echo "PASS: negctl-scheduler-plan-count"
exit 0
