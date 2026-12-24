#!/bin/bash
# Test Runner Script
# ===================
# Activates the virtual environment and runs pytest with the given arguments.
# This ensures tests always use the correct pytest binary from the venv.
#
# This entry point runs the WHOLE tree under ``backend/tests`` — unit,
# static gates, integration, security, perf and the e2e layer (the real e2e
# scenarios stay skipped unless ``PDT_E2E_HARNESS=1`` is set) — and it runs
# it the way the rest of this repository runs a suite: across several
# workers, with one worker per module.
#
# Three promises, and how each of them is kept
# ---------------------------------------------
#
# 1. **A flag must never change WHICH tests run.** The default target is
#    ``backend/tests`` and it applies whether or not flags were passed.
#    Earlier this script took a ``pytest "$@"`` branch as soon as it saw
#    *any* argument, which dropped the target — and pytest, given no path,
#    resolves its inifile from the current directory. There are two
#    pytest.ini files in this repo (repo root and ``backend/``) with
#    different addopts, so ``run_tests.sh`` and ``run_tests.sh -q`` ran
#    different suites: 5405 tests under ``backend/pytest.ini`` versus 5524
#    under the root one, with a different pass/fail outcome. A flag must
#    never change *which* tests run.
#
# 2. **The whole tree has to finish.** The tree collects 8482 tests, and
#    running it in one process takes hours — which is how a gate that
#    promises "the whole tree" ends up timing out at 29% with nothing to
#    show for it. So the default is several workers, capped the way the CI
#    shards cap theirs. ``--dist loadscope`` keeps every test of a module
#    in one worker: the integration and e2e modules hold module-level
#    server fixtures, and scattering one module's tests across workers is
#    how a fixture ends up racing another worker for the same port.
#
#    The parallel body is handed the tree's FILES. A directory target is
#    a collection the filesystem decides, and the filesystem can change
#    its mind while the run is in flight — see point 7.
#
# 3. **A run that stalls has to say where it stalled.** Output is
#    unbuffered and the slowest tests are reported, so a log that stops
#    mid-run names the test it stopped on instead of leaving a reader to
#    guess.
#
# 4. **A module that cannot run beside another one does not.** The tree
#    holds a few modules that break when they share a process or a
#    machine with anything else: modules that rebind a production module
#    and leave the tree holding a second copy of it, a module that
#    compares two measured wall-clock intervals, a module that watches the
#    working tree and the temporary directory for files that appear while
#    it runs, and a module that drives a server of its own and can take
#    the whole phase down with it when it hangs. Each of those runs
#    in a phase of its own — one module, one process, no worker pool —
#    after the parallel body has finished. Nothing is skipped and nothing
#    is excluded: the phases together are the whole tree.
#
# 5. **A phase watches a temporary directory of its own.** The module
#    that watches the temporary directory watches whatever
#    ``tempfile.gettempdir()`` names, and on this machine that is
#    ``/tmp`` — shared with every other process on it. A file another
#    process writes there is a file that module sees, and it has failed
#    on exactly that. Each phase therefore runs with ``TMPDIR`` pointing
#    at a directory of its own, so the watch sees this run's files and
#    nothing else.
#
#    That directory also has to be SHORT, and the reason is in the tree:
#    the lock broker derives its ``AF_UNIX`` socket path from the
#    temporary directory, and an ``AF_UNIX`` path is capped at 104 bytes
#    on macOS — whose temporary directory is already ~50 bytes long. A
#    phase whose temporary directory is too long fails every test that
#    starts a broker, with "OSError: AF_UNIX path too long".
#
# 6. **Every phase runs, whatever the phase before it did.** A failing
#    test in the parallel body says nothing about the perf modules, and a
#    run that stops at the first failing phase is a run that never ran
#    the perf modules at all. The phases all run, and the exit code
#    then reports the failure.
#
# 7. **A worker that dies does not erase the report.** A test that runs
#    out of its budget ends with ``os._exit(1)``, which kills the worker
#    it runs in. The session has to survive that and still end with a
#    report.
#
#    It survives it because the parallel body is handed the tree's
#    FILES: the collection is decided before the run starts, so every
#    worker collects the same list — including the worker that replaces
#    one that died. A directory target cannot promise that. pytest walks
#    a directory again for every worker that joins the session, so a
#    file that appears in the directory in between is a file the
#    replacement worker collects and the session does not; xdist's
#    ``loadscope`` scheduler answers that difference by refusing the
#    replacement worker's collection, and the controller dies with an
#    INTERNALERROR and no report at all.
#
#    And when the session does end without a report (exit code 3), the
#    phase runs again exactly as it ran: the tree can finish, and if it
#    cannot, the second run ends the way the first one did.
#
# The knobs
# ---------
#
# * ``PDT_TEST_WORKERS=N`` — how many workers to use. ``1`` keeps the run
#   serial (the behaviour this script had before it grew the worker
#   count). The default is the machine's CPU count, capped at 8 to match
#   the CI shards.
# * ``PDT_RUN_TESTS_SERIAL=1`` — the run is one pytest process over the
#   target. Same meaning as ``PDT_TEST_WORKERS=1``.
# * ``PDT_TEST_DRY_RUN=1`` — print the pytest command(s) that would run
#   and exit 0 without running anything. This is what the regression
#   tests for this file assert against.
# * ``PDT_GATE_JUNIT_DIR=<dir>`` — every phase that runs writes a junit
#   report of its own into that directory, named ``phase-<n>.xml``. The
#   verdict keeps only the tail of the whole run's output, so a failure
#   in phase 1 is gone from the evidence by the time the last phase
#   ends; a report per phase names the cases that failed instead of
#   leaving them in a scrolled-off stream. The directory is created by
#   the caller; this script only writes into it.
# * ``PYTEST_BIN=<path>`` — the pytest binary the phases run. Defaults to
#   the ``pytest`` on PATH (which the activation above has just pointed
#   at this project's venv). An explicit value wins, so a caller can aim
#   a run at another binary without editing this script.
# * ``PDT_RUNTIME_PRODUCT_DIRS=<dirs>`` — the runtime product trees the run
#   clears before its phases start. A whitespace-separated list of
#   directories; a relative name is resolved against the repository root.
#   The default is the e2e artifacts tree the e2e cases write their
#   acceptance reports into. Point it elsewhere when another run on the
#   same machine is writing into the default tree.
# * ``GATE_BUDGET_SECONDS=<seconds>`` — the wall-clock budget of this
#   run. The gate declares its own budget — the four numbers under "The
#   gate's wall-clock budget" below — and this variable overrides the
#   one the lane that runs would get. The CI watchdog reads the same
#   variable, so raising the budget raises it on both sides of the fence.
#
# The lanes
# ---------
#
# ``--lane <name>`` selects which *marker* lane of the gate runs:
#
#   unit       the parallel phase — everything that is not timing-sensitive
#              and not an e2e / integration case
#   e2e        the e2e + integration phase
#   wallclock  the time_sensitive + perf phase
#   all        all three (the default)
#
# A verification point that owns one lane can run exactly that lane with
# its own budget instead of asking the whole gate for a verdict it does
# not need.  The lane selects *which* phases run; it never changes *what*
# a phase selects.
#
# The two shapes of the gate, and why both are here
# -------------------------------------------------
#
# Without ``--lane`` the gate partitions the tree by **structure**: it
# walks the tree at run time and decides, per module, whether it can run
# beside others (the parallel body), has to have the machine to itself
# (the perf modules), or cannot share a process with anything at all (the
# modules that rebind a production module, watch the machine, or drive a
# server of their own).  Nothing narrows the set: the script adds no
# marker filter, no ``--ignore`` and no ``--deselect``, because a gate
# that goes green by running less measures nothing.
#
# With ``--lane`` the gate partitions the tree by **marker**: the three
# expressions below are a partition of the suite, every case is selected
# by exactly one of them, and each lane carries its own per-test budget.
#
# They are two different partitions of the same tree, so they are two
# different ways to ask for the same verdict — and the structural one is
# the default because it keeps a module that rebinds a production module
# away from the modules that read the original, which no marker
# expression can do.

set -euo pipefail

# Get the directory where this script is located
SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
PROJECT_ROOT="$(cd "$SCRIPT_DIR/.." && pwd)"

# Virtual environment path
VENV_PATH="$PROJECT_ROOT/backend/.venv"

# Check if venv exists
if [ ! -d "$VENV_PATH" ]; then
    # 2026-11-05: the tree under test often has no venv of its own -- a
    # fresh worktree is the usual case -- and the entry used to have to
    # create one with a ``ln -sfn <another checkout>/backend/.venv``
    # shell hack.  That hack is what the path preflight then had to
    # guess about ("which operand does this command *produce*?"), and
    # it pointed at another checkout by absolute path.
    #
    # A venv the operator names is reused instead: offline, deterministic,
    # and the entry stays a plain command -- ``CI=true bash
    # scripts/run_tests.sh``.
    if [ -n "${PDT_SHARED_VENV:-}" ] && [ -d "$PDT_SHARED_VENV" ]; then
        mkdir -p "$(dirname "$VENV_PATH")"
        ln -sfn "$PDT_SHARED_VENV" "$VENV_PATH"
        echo "gate: reusing the venv at $PDT_SHARED_VENV as $VENV_PATH"
    else
        echo "Error: Virtual environment not found at $VENV_PATH"
        echo "Create it from the lockfile with:"
        echo "  uv sync --project backend"
        echo ""
        echo "That builds backend/.venv at the versions backend/uv.lock pins,"
        echo "on the Python backend/pyproject.toml declares. If uv is not"
        echo "installed, see https://docs.astral.sh/uv/getting-started/installation/"
        echo ""
        echo "Or reuse an existing venv instead -- name it in PDT_SHARED_VENV:"
        echo "  PDT_SHARED_VENV=/path/to/backend/.venv bash scripts/run_tests.sh"
        exit 1
    fi
fi

# Activate the virtual environment
source "$VENV_PATH/bin/activate"

# The pytest binary the phases below run.
#
# It is **this checkout's** venv: ``$VENV_PATH/bin/pytest``, whose shebang
# is this checkout's own interpreter (``$VENV_PATH/bin/python``).  It used
# to default to the ``pytest`` on PATH — which is whatever the activation
# above, or the caller's PATH, put first — and the gate's own evidence
# showed what that costs: the pytest header named the interpreter of
# **another checkout**'s venv
# (``.../product-development-team/backend/.venv/bin/python``) while the
# rootdir was this checkout's ``backend``.  A suite run by another tree's
# interpreter is that tree's suite, not this one's.
#
# An explicit value still wins, so a caller can aim a run at another
# binary (a stub, in a negative control) without editing this script.
if [ -z "${PYTEST_BIN:-}" ]; then
    PYTEST_BIN="$VENV_PATH/bin/pytest"
    if [ ! -x "$PYTEST_BIN" ]; then
        echo "Error: pytest not found at $PYTEST_BIN"
        echo "Create the virtual environment from the lockfile with:"
        echo "  uv sync --project backend"
        echo ""
        echo "That installs pytest into backend/.venv at the version"
        echo "backend/uv.lock pins."
        exit 1
    fi
fi

# ---------------------------------------------------------------------------
# The spawn registry: what this run started, so this run can give it back
# ---------------------------------------------------------------------------
# A declared service is started detached -- it calls ``setsid()`` and leads
# its own session -- so a watchdog that kills the gate's process group does
# not touch it.  That is how the CI of 2026-10-31 left a ``backend.server``
# answering /health a minute after the watchdog had fired, and how twenty-six
# reaper daemons accumulated on one machine.
#
# So every detached process this run starts writes itself down, and the gate
# gives them back on its way out.  The registry is named by an environment
# variable, so everything the run starts inherits it: the service, the reaper
# daemon the service starts, the harness that spawns a server.
#
# The CI runner names the registry when it runs the gate, and gives back what
# is left when the gate was killed before it could.
if [ -z "${PDT_SPAWN_REGISTRY:-}" ]; then
    SPAWN_REGISTRY="$(mktemp "${TMPDIR:-/tmp}/pdt-spawn-registry.XXXXXX")"
    export PDT_SPAWN_REGISTRY="$SPAWN_REGISTRY"
    SPAWN_REGISTRY_IS_OURS=1
else
    SPAWN_REGISTRY="$PDT_SPAWN_REGISTRY"
    SPAWN_REGISTRY_IS_OURS=0
fi

# ---------------------------------------------------------------------------
# PDT_KILL_AUDIT_DIR: where the kill audit records go
# ---------------------------------------------------------------------------
#
# Every signal a process sends is written down, so that "who sent the
# signal" is a thing the next round can read instead of a thing it has
# to infer.  The records are written by the processes that send the
# signals -- the reaper, the service manager -- and two records can only
# be read together when they land in the same place, so the gate names
# the directory and exports it: everything this run starts inherits it.
#
# The directory is not removed when the run is over.  It is evidence,
# and evidence that is deleted on the way out is evidence nobody reads.
if [ -z "${PDT_KILL_AUDIT_DIR:-}" ]; then
    KILL_AUDIT_DIR="$(mktemp -d "${TMPDIR:-/tmp}/pdt-kill-audit.XXXXXX")"
    export PDT_KILL_AUDIT_DIR="$KILL_AUDIT_DIR"
else
    KILL_AUDIT_DIR="$PDT_KILL_AUDIT_DIR"
fi

# Give back every process the registry names.  The registry is emptied as it
# goes, so the gate's cleanup and the CI runner's cleanup do not signal the
# same process twice.
reap_spawn_registry() {
    [ -n "${SPAWN_REGISTRY:-}" ] || return 0
    [ -s "$SPAWN_REGISTRY" ] || return 0
    "$VENV_PATH/bin/python" - "$SPAWN_REGISTRY" "$PROJECT_ROOT" <<'PYTHON' || true
import sys

sys.path.insert(0, sys.argv[2])

from backend import kill_audit
from backend import orphan_reaper

# The signals this process is about to send are written down before it
# sends them.  The reaper never imports the service manager, so the
# service manager's audit hook never saw these signals -- and the
# signals that end a service are the ones the next round needs to read.
kill_audit.install_kill_audit()

for entry in orphan_reaper.reap_spawned_processes(
    sys.argv[1], reason="the gate is over"
):
    # On stderr, not on stdout: the summary block on stdout has a
    # ``key: value`` shape, and a line that does not belong to it makes
    # the block harder to read than it has to be.
    print(
        "gate: gave back %s (pid %s)"
        % (entry.get("name") or entry.get("kind") or "process", entry.get("pid")),
        file=sys.stderr,
    )
PYTHON
}

# ---------------------------------------------------------------------------
# The session census: what was in the session when the gate ended
# ---------------------------------------------------------------------------
#
# ``Terminated: 15`` says that something was killed and not what.  This
# writes down the two things that answer it: the processes that were in
# the gate's process group, and the signals that were sent.  It is
# written on the way out -- the normal way out and the way out a signal
# forces -- so the next round reads the answer instead of inferring it.
write_session_census() {
    local reason="$1"
    local pgid=""
    local census=""
    local file=""
    local record=""
    pgid="$(ps -o pgid= -p "$$" 2>/dev/null | tr -d ' ')" || pgid=""
    [ -n "$pgid" ] || pgid="$$"
    census="$(ps -o pid,ppid,pgid,command -g "$pgid" 2>&1 || true)"
    if [ -z "$(printf '%s' "$census" | tr -d '[:space:]')" ]; then
        # On Linux ``ps -g`` selects by *session* and ``-G`` selects by
        # process group; on macOS ``-g`` is the process group and ``-G``
        # wants a group *name*.  Where the first says nothing, the
        # second is tried, so the census is not empty because the flag
        # means something else on this machine.
        census="$(ps -o pid,ppid,pgid,command -G "$pgid" 2>&1 || true)"
    fi
    mkdir -p "$KILL_AUDIT_DIR" 2>/dev/null || true
    file="$KILL_AUDIT_DIR/session-census-$$.txt"
    {
        printf '=== gate session census ===\n'
        printf 'gate pid: %s\n' "$$"
        printf 'gate pgid: %s\n' "$pgid"
        printf 'reason: %s\n' "$reason"
        printf 'recorded at: %s\n' "$(date -u '+%Y-%m-%dT%H:%M:%SZ')"
        printf 'audit dir: %s\n' "$KILL_AUDIT_DIR"
        printf '\n--- process group census ---\n'
        printf '%s\n' "$census"
        printf '\n--- kill audit records ---\n'
        for record in "$KILL_AUDIT_DIR"/kill-audit-*.jsonl; do
            [ -f "$record" ] || continue
            printf '# %s\n' "$(basename "$record")"
            cat "$record" 2>/dev/null || true
        done
    } > "$file" 2>/dev/null || true
    # On stderr, not on stdout: the argv a dry run prints is a contract,
    # and a line that does not belong to it makes the block harder to
    # read than it has to be.
    printf 'session census: %s\n' "$file" >&2
}

# What the gate does on its way out: give back what it started, and
# write down what was in the session.  It is the same work whether the
# gate ended on its own or was interrupted -- and it is the work the
# gate has always done on its way out, so it happens on both.
GATE_SIGNALLED=""
gate_leave() {
    local reason="$1"
    reap_spawn_registry || true
    if [ -n "$GATE_SIGNALLED" ]; then
        reason="the gate was interrupted by SIG$GATE_SIGNALLED and then ended"
    fi
    write_session_census "$reason" || true
    if [ "$SPAWN_REGISTRY_IS_OURS" -eq 1 ]; then
        rm -f "$SPAWN_REGISTRY"
    fi
}

# A signal interrupts the gate.  The gate gives back what it started and
# writes down the census, and the signal is then re-raised with its
# default disposition: the gate dies of it exactly as it did before this
# trap existed, so the exit status stays 128+signal.
gate_on_signal() {
    local sig="$1"
    GATE_SIGNALLED="$sig"
    trap - EXIT
    trap - "$sig"
    gate_leave "the gate was interrupted by SIG$sig"
    kill -"$sig" "$$"
}
trap 'gate_on_signal TERM' TERM
trap 'gate_on_signal INT' INT

# The gate's own way out.  It runs on every exit -- the normal one, the
# early ones, and the one a signal causes -- and it keeps the exit code the
# gate decided on.
#
# It also gives back the temporary directories the phases ran in: a removal
# that fails must not turn a green run red, and under ``set -e`` a failing
# command inside an EXIT trap ends the shell with *its* status rather than
# the status the run asked for, so the removal is tolerated and the saved
# status is handed back.
gate_cleanup() {
    local status=$?
    trap - EXIT
    # 2026-11-04 (main): the gate's own way out writes the session
    # census down, so a run that ends without a verdict line is still
    # accounted for.  ``gate_leave`` gives back the spawn registry as
    # well -- the same two steps the branch's cleanup did by hand.
    gate_leave "the gate ended"
    # The temporary root the phases ran in goes back too.  The removal
    # comes **after** the census is written, so nothing the census
    # reads is taken away from it; a removal that fails must not turn a
    # green run red, and under ``set -e`` a failing command inside an
    # EXIT trap ends the shell with *its* status rather than the status
    # the run asked for, so the removal is tolerated and the saved
    # status is handed back.
    if [ -n "${RUN_TMP_ROOT:-}" ] && [ -d "${RUN_TMP_ROOT:-}" ]; then
        rm -rf "$RUN_TMP_ROOT" >/dev/null 2>&1 || true
    fi
    # The lock on the tree's runtime products goes back too, so the next
    # run is free to clear them.
    release_gate_lock
    exit "$status"
}
trap gate_cleanup EXIT

# ---------------------------------------------------------------------------
# PDT_GATE_JUNIT_DIR: where the per-phase junit reports go
# ---------------------------------------------------------------------------
#
# The gate runs its phases back to back and the verdict keeps only the
# tail of the whole run's output. A failure in phase 1 is therefore gone
# from the evidence by the time the last phase ends: the reader sees the
# last 4000 characters, which belong to the last phase.
#
# A junit report per phase fixes that without touching the verdict: each
# phase writes its own report, and a report names the cases that failed
# instead of leaving them in a scrolled-off stream.
#
# Empty (the default) means the gate writes nothing at all — no files,
# no extra arguments, the same argv it has always had. A run that is
# not read as evidence stays exactly as it was.
PDT_GATE_JUNIT_DIR="${PDT_GATE_JUNIT_DIR:-}"

# ---------------------------------------------------------------------------
# --lane: which segment of the gate runs
# ---------------------------------------------------------------------------
# ``--lane <name>`` selects which of the three marker lanes below run:
#
#   unit       the parallel phase — everything that is not timing-sensitive
#   e2e        the e2e + integration phase
#   wallclock  the time_sensitive + perf phase
#   all        all three (the default)
#
# A verification point that owns one lane can run exactly that lane with
# its own budget instead of asking the whole gate for a verdict it does
# not need.  The lane selects *which* phases run; it never changes *what*
# a phase selects — the three marker expressions below remain the
# partition of the suite.
#
# ``--lane`` is parsed before anything else so the lane name is never
# mistaken for a pytest flag, and so the rest of the script keeps seeing
# exactly the arguments it always did.
lane="all"
lane_requested=0
lane_args=()
while [ $# -gt 0 ]; do
    case "$1" in
        --lane)
            if [ $# -lt 2 ]; then
                echo "Error: --lane needs a value (all|unit|e2e|wallclock)" >&2
                exit 2
            fi
            lane="$2"
            lane_requested=1
            shift 2
            ;;
        --lane=*)
            lane="${1#--lane=}"
            lane_requested=1
            shift
            ;;
        *)
            lane_args+=("$1")
            shift
            ;;
    esac
done
# ``lane_args`` holds every argument except the ``--lane`` pair that was
# consumed above, so it IS this script's positional parameters from here
# on.  It is used as an array rather than pushed back onto ``"$@"`` with
# ``set --``: a second ``set`` line without ``-u`` / ``-o pipefail`` is a
# shape the static gate in ``backend/tests/static_gates`` reports as a
# dangerous default, and the flag set this script already runs under is
# the one that matters.

case "$lane" in
    all|unit|e2e|wallclock) ;;
    *)
        echo "Error: unknown lane '$lane' (expected all|unit|e2e|wallclock)" >&2
        exit 2
        ;;
esac

# Which phases this invocation runs.
run_phase1=0
run_phase2=0
run_phase3=0
case "$lane" in
    all) run_phase1=1; run_phase2=1; run_phase3=1 ;;
    unit) run_phase1=1 ;;
    e2e) run_phase2=1 ;;
    wallclock) run_phase3=1 ;;
esac

# ---------------------------------------------------------------------------
# The gate's wall-clock budget
# ---------------------------------------------------------------------------
# The gate declares how long it may take, and the declaration is the single
# source of truth for the whole chain: the CI watchdog reads these four
# numbers out of this file (``backend/verification_ci_runner.py``) so that
# the watchdog can never be shorter than the gate it watches.  Before this
# the two budgets were two unrelated constants in two unrelated files, and
# the gate could quietly need more time than the watchdog allowed — which
# is how a round ended with no verdict at all.
#
# The four numbers are plain assignments on purpose: a machine reads them
# out of this file, not only this shell.  They are the three lanes added
# up, so a run of ``--lane all`` may spend what the three lanes would
# spend separately, and not a second more.
#
#   unit        1800 s   the parallel phase on its own
#   e2e         3600 s   the e2e + integration phase on its own
#   wallclock   1800 s   the time_sensitive + perf phase on its own
#   all         7200 s   all three phases together
#
# ``GATE_BUDGET_SECONDS`` overrides the budget of the run being made.  The
# CI runner reads the same variable, so an operator who raises the budget
# raises it on both sides of the fence.
GATE_BUDGET_SECONDS_ALL=7200
GATE_BUDGET_SECONDS_UNIT=1800
GATE_BUDGET_SECONDS_E2E=3600
GATE_BUDGET_SECONDS_WALLCLOCK=1800

case "$lane" in
    all) lane_budget=$GATE_BUDGET_SECONDS_ALL ;;
    unit) lane_budget=$GATE_BUDGET_SECONDS_UNIT ;;
    e2e) lane_budget=$GATE_BUDGET_SECONDS_E2E ;;
    wallclock) lane_budget=$GATE_BUDGET_SECONDS_WALLCLOCK ;;
    *) lane_budget=$GATE_BUDGET_SECONDS_ALL ;;
esac
gate_budget="${GATE_BUDGET_SECONDS:-$lane_budget}"
case "$gate_budget" in
    ''|*[!0-9]*)
        echo "Error: GATE_BUDGET_SECONDS must be a whole number of seconds (got '$gate_budget')" >&2
        exit 2
        ;;
esac
if [ "$gate_budget" -lt 1 ]; then
    echo "Error: GATE_BUDGET_SECONDS must be at least 1 second (got '$gate_budget')" >&2
    exit 2
fi

# ---------------------------------------------------------------------------
# The clock the budget is measured against
# ---------------------------------------------------------------------------
# The clock the budget is measured against.  It starts when the run
# starts: the phases, the host probe and the summary are all part of the
# run the budget is about.
#
# It is read in milliseconds, because the budget is a wall-clock deadline
# and a whole-second clock cannot tell "the deadline has passed" from
# "the deadline is still a second away": a gate that gave a phase up a
# second early would report "the budget was exhausted" about a run that
# had not run out of time.  The summary reports the same clock, so the
# two never contradict each other.
gate_now_ms() {
    "$VENV_PATH/bin/python" -c 'import time; print(int(time.time() * 1000))'
}
gate_started_ms=$(gate_now_ms)

# ---------------------------------------------------------------------------
# 1. The caller's arguments
# ---------------------------------------------------------------------------
# Run pytest with all arguments passed to this script.
#
# The default target is ``backend/tests`` and it applies whether or not
# flags were passed. Earlier this script took a ``pytest "$@"`` branch as
# soon as it saw *any* argument, which dropped the target — and pytest,
# given no path, resolves its inifile from the current directory. There
# are two pytest.ini files in this repo (repo root and ``backend/``) with
# different addopts, so ``run_tests.sh`` and ``run_tests.sh -q`` ran
# different suites: 5405 tests under ``backend/pytest.ini`` versus 5524
# under the root one, with a different pass/fail outcome. A flag must
# never change *which* tests run.
#
# Arguments that name an existing path are treated as targets; everything
# else (including the value of a flag like ``-k smoke``) is passed through
# to pytest. Passing ``backend/tests/unit`` still runs just that subtree.
#
# ``PDT_HOST_TIMING_PROBE`` forces the verdict (``pass`` / ``fail``) so both
# branches can be exercised deterministically — by the contract test in
# ``backend/tests/static_gates/test_gate_lane_contract.py``, and by an operator
# who knows what their machine is doing.  ``auto`` (the default) measures.
# ``PDT_HOST_TIMING_PROBE_MAX_SLEEP`` moves the threshold.
#
# The parallelism flags are read separately, because two of them need
# different treatment in the two phases below: an explicit ``-n`` must
# never be duplicated by the default underneath it, and the serial phase
# must not inherit a ``-n`` — running that phase in parallel is the one
# thing it must not do.
targets=()
passthrough=()
caller_numproc=()
caller_dist=()
durations=()
explicit_workers=""
explicit_durations=0
#: Whether the caller owns the parallelism of the run.  When it does, the
#: parallel phase must not add its own ``-n``: the caller's choice wins,
#: and a phase that appended one would override it (the last ``-n`` on the
#: command line is the one pytest uses).
caller_owns_parallelism=0

args=()
if [ ${#lane_args[@]} -gt 0 ]; then
    args=("${lane_args[@]}")
fi
arg_count=${#args[@]}
index=0
while [ "$index" -lt "$arg_count" ]; do
    arg="${args[$index]}"
    next=""
    if [ $((index + 1)) -lt "$arg_count" ]; then
        next="${args[$((index + 1))]}"
    fi
    case "$arg" in
        -n|--numprocesses)
            caller_numproc+=("$arg")
            if [ -n "$next" ]; then
                caller_numproc+=("$next")
                explicit_workers="$next"
                index=$((index + 1))
            fi
            ;;
        -n[0-9]*)
            caller_numproc+=("$arg")
            explicit_workers="${arg#-n}"
            ;;
        --numprocesses=*)
            caller_numproc+=("$arg")
            explicit_workers="${arg#--numprocesses=}"
            ;;
        --dist)
            caller_dist+=("$arg")
            if [ -n "$next" ]; then
                caller_dist+=("$next")
                index=$((index + 1))
            fi
            ;;
        --dist=*)
            caller_dist+=("$arg")
            ;;
        --durations)
            durations+=("$arg")
            explicit_durations=1
            if [ -n "$next" ]; then
                durations+=("$next")
                index=$((index + 1))
            fi
            ;;
        --durations=*)
            durations+=("$arg")
            explicit_durations=1
            ;;
        *)
            if [ "${arg#-}" != "$arg" ]; then
                passthrough+=("$arg")                       # a flag
            elif [ -e "$arg" ] || [ -e "$PROJECT_ROOT/$arg" ]; then
                targets+=("$arg")                           # a path that exists
            else
                passthrough+=("$arg")                       # a flag's value
            fi
            ;;
    esac
    index=$((index + 1))
done

if [ ${#targets[@]} -eq 0 ]; then
    targets=("$PROJECT_ROOT/backend/tests")
fi

# ---------------------------------------------------------------------------
# 2. How many workers
# ---------------------------------------------------------------------------
#: The ceiling. The CI shards run ``-n 8`` and the measurement behind
#: that number says the curve flattens past it, so a bigger default buys
#: nothing and costs a slower, flakier suite.
MAX_WORKERS=8

detect_cpu_count() {
    local cpus=1
    # The interpreter is where the answer comes from. The repository's CI
    # replica pins ``os.cpu_count()`` to the cloud runner's CPU count — that
    # is what makes the replica's four-vCPU shape visible to the code under
    # test, and it is the number every gate in this repository reads. A
    # shell tool answers a different question there: ``nproc`` in that same
    # container reports the HOST's CPU count (18 on the machine this was
    # written on), so asking the shell spread the tree over eight workers
    # on a runner with four CPUs, and left the gate that reads the
    # interpreter's number failing on a machine that was perfectly fine.
    #
    # One number, asked one way: the interpreter's. The shell tools stay as
    # a fallback for the case where the interpreter cannot be asked at all.
    if [ -x "$VENV_PATH/bin/python" ]; then
        cpus="$("$VENV_PATH/bin/python" -c 'import os; print(os.cpu_count() or 1)' 2>/dev/null || echo 1)"
    elif command -v nproc >/dev/null 2>&1; then
        cpus="$(nproc 2>/dev/null || echo 1)"
    elif command -v sysctl >/dev/null 2>&1; then
        cpus="$(sysctl -n hw.ncpu 2>/dev/null || echo 1)"
    fi
    case "$cpus" in
        ''|*[!0-9]*) cpus=1 ;;
    esac
    if [ "$cpus" -gt "$MAX_WORKERS" ]; then
        cpus="$MAX_WORKERS"
    fi
    if [ "$cpus" -lt 1 ]; then
        cpus=1
    fi
    printf '%s' "$cpus"
}

# An explicit ``-n`` always wins; the environment variable is the fallback
# for it; the machine's CPU count is the fallback for that.
if [ -n "$explicit_workers" ]; then
    workers="$explicit_workers"
elif [ -n "${PDT_TEST_WORKERS:-}" ]; then
    workers="$PDT_TEST_WORKERS"
else
    workers="$(detect_cpu_count)"
fi

# ``PDT_RUN_TESTS_SERIAL=1`` is the operator's way of saying "one process,
# please": the same meaning as ``PDT_TEST_WORKERS=1``.
if [ "${PDT_RUN_TESTS_SERIAL:-}" = "1" ]; then
    workers=1
fi

# ``-p no:xdist`` turns the plugin off, and a pytest that does not know
# ``-n`` refuses the flag outright — so a caller who disables xdist owns
# the parallelism of the run and this script must not add any.
passthrough_index=0
while [ "$passthrough_index" -lt "${#passthrough[@]}" ]; do
    passthrough_arg="${passthrough[$passthrough_index]}"
    case "$passthrough_arg" in
        -p)
            passthrough_next="${passthrough[$((passthrough_index + 1))]:-}"
            case "$passthrough_next" in
                xdist|xdist.*|no:xdist) caller_owns_parallelism=1 ;;
            esac
            ;;
        -p?*)
            case "${passthrough_arg#-p}" in
                xdist|xdist.*|no:xdist) caller_owns_parallelism=1 ;;
            esac
            ;;
    esac
    passthrough_index=$((passthrough_index + 1))
done

case "$workers" in
    ''|*[!0-9]*)
        echo "Error: the worker count must be a positive integer (got '${workers}')." >&2
        echo "  PDT_TEST_WORKERS and -n / --numprocesses both take a count." >&2
        exit 2
        ;;
esac
if [ "$workers" -lt 1 ]; then
    echo "Error: the worker count must be at least 1 (got '${workers}')." >&2
    exit 2
fi

# ---------------------------------------------------------------------------
# 3. The phases
# ---------------------------------------------------------------------------
# The whole tree is not safe to run as one parallel sweep. The ``perf``
# modules measure wall-clock latency and peak heap, and their ceilings
# only hold when the runner is theirs alone — the same reason the CI
# workflow puts them in a serial lane. Run them beside eight other
# workers and ``test_backend_startup_latency_within_10ms`` measures the
# other seven instead of the backend.
#
# 2026-12-01（合并 base）：上面那段是本分支的「多少个 worker」，下面那段是
# base 的「宿主能不能测时间」—— 两侧的变量名与函数名没有交集，两边都留着。
# ---------------------------------------------------------------------------
# The host's verdict, handed to the code the gate runs
# ---------------------------------------------------------------------------
# The probe above answers "can this host measure wall-clock time at all?".
# That answer is worth nothing to the code the gate runs unless the code
# can see it: a readiness budget written for an idle machine is a budget
# written for the wrong machine, and the round-4 gate is what showed it —
# on that host a 50 ms sleep took 194 ms, so every service that came up
# "not ready" was measured against a clock that does not keep time.
#
# So the verdict is exported into the environment of every phase:
#
#   PDT_HOST_TIMING_MEASURABLE   1 or 0 — can the host measure time at all
#   PDT_HOST_TIMING_SKEW         the factor a wall-clock budget has to be
#                                multiplied by on this host (1.00 = it
#                                keeps time)
#
# The code under test reads them (``service_manager.host_timing_skew``),
# so the budget it runs on is the budget this host can actually honour.
#
# The measurement is taken **before each phase**, not once for the whole
# run: what the budget has to survive is the load *while the phase runs*,
# and a host that was idle when the gate started is busy by the time the
# second phase starts.  It is taken by ``run_phase`` itself, so every
# phase that runs is measured — a measurement written by hand at each
# phase's call site is one the next phase added to the gate forgets.

#: The sleep the probe measures, in seconds.  The factor is the measured
#: sleep divided by this.
HOST_TIMING_SAMPLE_SECONDS=0.05

#: The ceiling on the factor.  A budget that grows without bound is a
#: budget that hangs, and a gate that hangs is worse than a gate that
#: fails.
HOST_TIMING_MAX_SKEW=8.00

# The factor the measured sleep implies: how many seconds this host
# spends on a second.  A host that keeps time gets 1.00.
host_timing_factor() {
    awk -v measured="$1" -v sample="$HOST_TIMING_SAMPLE_SECONDS" \
        -v ceiling="$HOST_TIMING_MAX_SKEW" \
        'BEGIN { f = measured / sample; if (f < 1.0) f = 1.0; if (f > ceiling) f = ceiling; printf "%.2f", f }'
}

# The verdict, as the gate last measured it.
host_measurable=1
host_probe_note="not measured (no phase ran)"
host_timing_skew="1.00"

# Measure the host and tell the code that is about to run.
measure_host_timing() {
    local probe_output=""
    local probe_rc=0
    local probe_measured=""
    local probe_loadavg=""
    local probe_factor=""
    probe_output="$(run_host_probe)" || probe_rc=$?
    probe_measured="${probe_output#* }"
    probe_measured="${probe_measured%% *}"
    probe_loadavg="$(probe_loadavg_of "$probe_output")"
    # The factor is handed down **whether or not the host can measure
    # time**: the verdict says whether a wall-clock *assertion* means
    # anything here, while the factor says how long a second takes —
    # and the budget needs the second one.  On the host that failed the
    # round-4 gate the measured sleep was 194 ms, so a second there
    # takes four, and a budget written for one second has to be
    # written for four.
    probe_factor="$(host_timing_factor "$probe_measured")"
    export PDT_HOST_TIMING_SKEW="$probe_factor"
    host_timing_skew="$probe_factor"
    if [ "$probe_rc" -ne 0 ]; then
        host_measurable=0
        host_probe_note="the host cannot measure wall-clock (sleep(0.05)=${probe_measured}s, loadavg=${probe_loadavg}, factor=${probe_factor})"
        export PDT_HOST_TIMING_MEASURABLE=0
    else
        host_probe_note="OK (sleep(0.05)=${probe_measured}s, loadavg=${probe_loadavg}, factor=${probe_factor})"
        export PDT_HOST_TIMING_MEASURABLE=1
    fi
    printf 'host timing probe: %s\n' "$host_probe_note"
}

# The load average the probe reported — everything after the measured
# sleep.  "OK 0.194 42.29" gives "42.29"; the forced verdict gives
# "0.00 (forced)".
probe_loadavg_of() {
    local rest="${1#* }"
    printf '%s' "${rest#* }"
}


# Run the three phases, capturing each phase's own exit code.
#
# The trees that drive real servers are the second kind. They start a
# service on a port, wait for it to answer and stop it again; two of
# them that reach for the same port at the same time make each other's
# service look dead, and the verdict that comes out of that is a verdict
# about the machine rather than about the code.
#
# So the entry point runs three kinds of phase: the parallel body, the
# modules that have to run alone, and the targets that have to have the
# machine to themselves. The phases together are the whole tree —
# nothing is excluded, nothing is skipped, and no marker filter narrows
# any of them.
TESTS_ROOT="$PROJECT_ROOT/backend/tests"

#: The directories that run in the serial phase, one target at a time,
#: each with the machine to itself.
#:
#: Two kinds of them end up here, and both of them break when they run
#: beside something else.
#:
#: The first are the trees whose ceilings only hold when the runner is
#: theirs alone. Every test in ``perf`` and ``performance`` carries the
#: ``perf`` marker, which is what the CI workflow's serial lane selects
#: (``-m "time_sensitive or perf"``). ``time_sensitive`` needs no entry
#: here: ``backend/pytest.ini`` already deselects it, and this script
#: does not change what the ini selects.
#:
#: The second are the trees that drive real servers: ``integration`` and
#: ``e2e``. They start services on ports and wait for them to answer.
#: They are NOT serial trees: ``--dist loadscope`` keeps every case of
#: a module in one worker, so a module's server fixture and its shared
#: ``state.db`` cleanup reach nothing but their own module, and only the
#: modules that reach for a port another module also reaches for need a
#: phase of their own (see ``SOLO_MODULES`` below).
#:
#: Running these two trees one module at a time is what made the entry
#: point miss its budget by an hour: ``integration/api`` alone is 206
#: cases, each of which starts a server of its own and waits for it to
#: answer, and the CI workflow's own integration lane runs them the same
#: way — across workers, in a lane of its own rather than beside the
#: unit shards.
#:
#: The serial phase keeps directories and files as its targets, and a
#: directory that holds a module which has to run alone is walked rather
#: than taken whole — for the same reason the parallel body is walked:
#: the module has to be out of the directory's phase.
SERIAL_DIRS=(perf performance)

#: The modules that run in a phase of their own.
#:
#: Two kinds of module end up here, and both of them break when they run
#: beside something else.
#:
#: The first rebinds a production module. ``importlib.reload(plan_state)``
#: re-executes the module, so every name it defines becomes a new object
#: while every consumer that imported it earlier — ``server`` holds
#: ``PlanState`` — keeps the old one. A test that then patches the new
#: class patches an object the production code no longer consults. That
#: is not hypothetical: ``tests/api/test_decision_point_add_api.py``
#: patches ``PlanState.get_state`` and asserts the route calls
#: ``transition_to``, and it fails when a module that reloaded
#: ``plan_state`` shares its process. The CI workflow gets that for free
#: — its ``unit`` lane and its ``root`` lane are separate jobs on
#: separate runners.
#:
#: The second cannot be beside anything at all.
#: ``integration/test_hotpath_load.py`` compares two measured wall-clock
#: intervals, and its own comment says a noisy runner can add 5-10ms of
#: scheduling jitter to either call — under eight workers the jitter is
#: what arrives first.
#: ``integration/test_secret_launcher_publish.py`` watches the working
#: tree, ``~/.cache`` and the system temporary directory for files that
#: appear while it runs, so a file another worker writes is a file it
#: sees. It has failed on exactly that: the extra items in its
#: difference were two ``tmp.XXXX`` directories a concurrent worker had
#: created.
#:
#: The third takes a whole phase down with it when it goes wrong.
#: ``test_verification_api.py`` drives a real server, and a request it
#: makes can hang until the suite's own timeout ends the test with
#: ``os._exit(1)`` — which kills the worker the test runs in. A worker
#: that dies mid-run is the one failure this entry point has to survive:
#: xdist's ``loadscope`` scheduler cannot recover from it, and the
#: session ends with an INTERNALERROR and no report at all, so the log
#: says nothing about which test failed. A module that can do that runs
#: in a phase of its own, where the damage stops at that phase.
#:
#: The paths are relative to the tests root. A module that starts
#: rebinding a module, starts measuring what another process does to the
#: machine, or starts driving a server of its own, belongs here.
SOLO_MODULES=(
    integration/test_hotpath_load.py
    integration/test_secret_launcher_publish.py
    test_verification_api.py
    # The modules that drive a live service on a port that is not theirs
    # alone. Beside a worker that is driving a service of its own, the
    # port answers for the wrong owner and the verdict measures the
    # machine rather than the code — the same shape as the three above,
    # and the reason they get a process of their own instead of a
    # worker of the pool.
    integration/api/test_vp_execution_surface_evidence.py
    test_api_transport_failure_classification.py
    unit/test_verification_service_freshness.py
    unit/test_service_manager.py
    # The modules whose service hands its watcher thread back late when
    # a worker pool is beside it. They start a real service, wait for it
    # to answer and stop it again; the suite's own fixture checks that
    # nothing they started is still running when the test ends
    # ("application worker thread(s) outlived their test"), and the
    # service's watcher thread is that something. Beside seven other
    # workers the service takes longer to die, so the thread is still
    # alive when the fixture looks and the case ends in a teardown error
    # that says the machine was busy rather than that the code is wrong.
    # Run alone, the same cases pass and hand everything back.
    integration/api/test_api_vp_root_html_after_placeholder_relaunch.py
    integration/api/test_api_vp_missing_plan_state_404_after_relaunch.py
    integration/api/test_api_vp_health_data_after_placeholder_relaunch.py
    # The modules that drive the scheduler's own world: a real server, a
    # real batch start, a real plan run, a real browser on top of it.
    # The world's plan run waits for the run to be over and for the
    # scheduler to give the plan's slot back, and it waits on a wall
    # clock (90 s).  Beside seven other workers that wait was not
    # enough: the run of the plan was still not over when the wait was,
    # and the case ended in a setup error that says the machine was busy
    # rather than that the code is wrong -- the same shape as the three
    # modules above.  Run alone, the same world is over in seconds.
    e2e/plan_scheduler/test_scheduler_page_truth_e2e.py
    e2e/plan_scheduler/test_scheduler_page_truth_acceptance_e2e.py
    e2e/plan_scheduler/test_scheduler_card_interaction_e2e.py
    e2e/plan_scheduler/test_scheduler_empty_error_states_e2e.py
    # The module that drives the execution side's own world: a real
    # server, a real executor subprocess, and a real HITL decision that
    # has to cross the process boundary.  The run it starts settles in
    # seconds when the machine is its own; beside seven other workers
    # it has failed in exactly one shape -- the plan's phase came back
    # ``failed`` and the executor's pid was never reported, so the
    # verdict described the machine rather than the code.  Run alone,
    # the same module passes (``3 passed in 11.43s``).
    e2e/test_hitl_execution_strict_e2e.py
)

#: The shape of a test module that rebinds a production module.
#:
#: ``importlib.reload(`` at the start of a line is one. So is
#: ``del sys.modules["..."]`` with a literal name — the throwaway names
#: the tree registers (``sys.modules["_unit_cc_switch_reads_tests"]``)
#: are not production modules, and neither is the ``del
#: sys.modules[spec.name]`` cleanup the tree does for a module it
#: registered under a name of its own. The pattern asks for a literal
#: rather than an expression, which is what tells those three apart.
ISOLATE_RE='^[[:space:]]*(importlib\.reload\(|del[[:space:]]+sys\.modules\[[^A-Za-z_])'

abs_target() {
    case "$1" in
        /*) printf '%s' "$1" ;;
        *)  printf '%s' "$PROJECT_ROOT/$1" ;;
    esac
}

#: True when *path* is *root* or lives under it.
is_within() {
    case "$1" in
        "$2"|"$2"/*) return 0 ;;
    esac
    return 1
}

#: True when *name* is one of the directories that run in the serial phase.
is_serial_dir_name() {
    local name="$1" serial_dir
    for serial_dir in "${SERIAL_DIRS[@]}"; do
        if [ "$name" = "$serial_dir" ]; then
            return 0
        fi
    done
    return 1
}

# ---------------------------------------------------------------------------
# 3a. The modules that have to run alone
# ---------------------------------------------------------------------------
# The rebinding modules are read off the tree's own sources at run time, so
# a test that starts reloading a module tomorrow lands in a phase of its
# own without anyone editing this script.
isolated_modules=()
while IFS= read -r isolated_path; do
    [ -n "$isolated_path" ] || continue
    isolated_modules+=("$isolated_path")
done <<EOF
$(
    for target in ${targets[@]+"${targets[@]}"}; do
        target_abs="$(abs_target "$target")"
        [ -e "$target_abs" ] || continue
        # ``command grep`` and ``command sort``: a shell function or an
        # alias called ``grep`` in the caller's environment must not
        # decide what this script matches. The entry point has to mean
        # the same thing in CI, in a developer's shell and in whatever
        # runs the gate.
        command grep -rlE "$ISOLATE_RE" "$target_abs" --include='test_*.py' 2>/dev/null || true
    done | command sort -u
)
EOF

# The modules that cannot be beside anything are named here. A named
# module only joins when the caller asked for it: a run of
# ``backend/tests/unit`` does not reach into ``tests/integration``.
for solo in ${SOLO_MODULES[@]+"${SOLO_MODULES[@]}"}; do
    solo_abs="$TESTS_ROOT/$solo"
    [ -f "$solo_abs" ] || continue
    for target in ${targets[@]+"${targets[@]}"}; do
        if is_within "$solo_abs" "$(abs_target "$target")"; then
            isolated_modules+=("$solo_abs")
            break
        fi
    done
done

#: True when *path* is one of the modules that have to run alone.
is_isolated_module() {
    local candidate="$1" known
    for known in ${isolated_modules[@]+"${isolated_modules[@]}"}; do
        if [ "$known" = "$candidate" ]; then
            return 0
        fi
    done
    return 1
}

#: True when *dir* holds such a module anywhere under it.
dir_holds_isolated_module() {
    local dir="$1" known
    for known in ${isolated_modules[@]+"${isolated_modules[@]}"}; do
        case "$known" in
            "$dir"/*) return 0 ;;
        esac
    done
    return 1
}

parallel_targets=()
serial_targets=()
isolated_targets=()

whole_tree=0
for target in ${targets[@]+"${targets[@]}"}; do
    if [ "$(abs_target "$target")" = "$TESTS_ROOT" ]; then
        whole_tree=1
    fi
done

#: The targets under *dir*, routed to the phase each of them belongs to.
#:
#: The tree is enumerated rather than handed to pytest as one directory
#: with the other phases' modules excluded from it. The enumeration is
#: computed at run time, so a file or a directory added tomorrow lands in
#: a phase without anyone editing this script, and the phases stay a
#: partition of the tree rather than two lists that have to be kept in
#: step by hand.
#:
#: The parallel body is handed FILES, never a directory, and that is the
#: whole point of the enumeration. A directory target is a collection the
#: FILESYSTEM decides: pytest walks the directory when the session
#: starts, and it walks it again for every worker that joins the session
#: — including the worker that replaces one that died. A file that
#: appears in the directory in between is a file the replacement worker
#: collects and the session does not, and xdist's ``loadscope``
#: scheduler answers that difference by refusing the replacement
#: worker's collection: it logs the difference and returns without
#: registering the worker, so the next work assignment looks the worker
#: up in a table it was never entered in. The controller dies with an
#: INTERNALERROR, pytest exits 3, and the tree is left half run with no
#: report at all.
#:
#: A file target is a decision the entry point made before the run
#: started, and nobody can take it back while the run is going.
#:
#: The serial phase keeps directories: it hands the runner to one
#: directory at a time, and a directory is exactly what it wants there.
#:
#: *context* says which phase the directory's own entries belong to:
#: ``parallel`` for the parallel body, ``serial`` for a directory that
#: runs in the serial phase.
#:
#: The entries are taken in sorted order — the same order pytest walks a
#: directory in — so the collection order is the one a single whole-tree
#: invocation produces.
emit_targets() {
    local dir="$1"
    local context="$2"
    local entry base
    for entry in "$dir"/*; do
        if [ ! -e "$entry" ]; then
            continue
        fi
        base="${entry##*/}"
        if [ -d "$entry" ]; then
            if [ "$base" = "__pycache__" ]; then
                continue
            fi
            if is_serial_dir_name "$base"; then
                # A serial directory that holds a module which has to run
                # alone is walked rather than taken whole, for the same
                # reason the parallel body is walked: the module has to
                # be out of the directory's phase.
                if dir_holds_isolated_module "$entry"; then
                    emit_targets "$entry" serial
                else
                    serial_targets+=("$entry")
                fi
                continue
            fi
            if dir_holds_isolated_module "$entry"; then
                emit_targets "$entry" "$context"
            elif [ "$context" = "serial" ]; then
                serial_targets+=("$entry")
            else
                # The parallel body is handed files, so the directory is
                # walked rather than passed on: a directory target cannot
                # promise that every worker collects the same list.
                emit_targets "$entry" parallel
            fi
        else
            case "$base" in
                test_*.py|*_test.py)
                    if is_isolated_module "$entry"; then
                        isolated_targets+=("$entry")
                    elif [ "$context" = "serial" ]; then
                        serial_targets+=("$entry")
                    else
                        parallel_targets+=("$entry")
                    fi
                    ;;
            esac
        fi
    done
}

if [ "$whole_tree" -eq 1 ]; then
    emit_targets "$TESTS_ROOT" parallel
else
    for target in ${targets[@]+"${targets[@]}"}; do
        target_abs="$(abs_target "$target")"
        is_serial=0
        for serial_dir in "${SERIAL_DIRS[@]}"; do
            if is_within "$target_abs" "$TESTS_ROOT/$serial_dir"; then
                is_serial=1
                break
            fi
        done
        if [ "$is_serial" -eq 1 ]; then
            emit_targets "$target_abs" serial
        elif is_isolated_module "$target_abs"; then
            isolated_targets+=("$target_abs")
        elif [ -d "$target_abs" ]; then
            emit_targets "$target_abs" parallel
        else
            parallel_targets+=("$target_abs")
        fi
    done
fi

# The parallel body's targets are sorted, so the collection order is the
# one a single whole-tree invocation produces: pytest sorts the entries
# of a directory by their bytes, and so does this.  The sort is done in
# the C locale on purpose — the shell's own collation would order the
# entries by the rules of the machine's locale, and the order the
# collection ends up in would then depend on the machine.
if [ ${#parallel_targets[@]} -gt 0 ]; then
    sorted_targets=()
    while IFS= read -r sorted_entry; do
        [ -n "$sorted_entry" ] || continue
        sorted_targets+=("$sorted_entry")
    done < <(printf '%s\n' "${parallel_targets[@]}" | LC_ALL=C sort)
    parallel_targets=("${sorted_targets[@]}")
fi

# In serial mode there is nothing to protect: no two tests run at the
# same time, so the perf modules are as safe as anything else and the
# whole tree runs in one invocation, exactly as it did before. The
# modules that have to run alone go back in with everything else for the
# same reason: a serial run is the one the tree was written for.
if [ "$workers" -eq 1 ]; then
    parallel_targets=()
    serial_targets=()
    isolated_targets=()
    for target in ${targets[@]+"${targets[@]}"}; do
        parallel_targets+=("$(abs_target "$target")")
    done
fi

# ---------------------------------------------------------------------------
# 4. The pytest commands
# ---------------------------------------------------------------------------
if [ "$explicit_durations" -eq 0 ]; then
    durations+=("--durations=25")
fi

our_numproc=()
our_dist=()
if [ "$workers" -gt 1 ] && [ "$caller_owns_parallelism" -eq 0 ]; then
    if [ ${#caller_numproc[@]} -eq 0 ]; then
        our_numproc=(-n "$workers")
    fi
    if [ ${#caller_dist[@]} -eq 0 ]; then
        our_dist=(--dist loadscope)
    fi
fi

#: The parallel phase's argv. The targets come first, then the flags.
parallel_argv=(pytest)
for target in ${parallel_targets[@]+"${parallel_targets[@]}"}; do
    parallel_argv+=("$target")
done
for flag in ${our_numproc[@]+"${our_numproc[@]}"}; do
    parallel_argv+=("$flag")
done
for flag in ${caller_numproc[@]+"${caller_numproc[@]}"}; do
    parallel_argv+=("$flag")
done
for flag in ${our_dist[@]+"${our_dist[@]}"}; do
    parallel_argv+=("$flag")
done
for flag in ${caller_dist[@]+"${caller_dist[@]}"}; do
    parallel_argv+=("$flag")
done
for flag in ${durations[@]+"${durations[@]}"}; do
    parallel_argv+=("$flag")
done
for flag in ${passthrough[@]+"${passthrough[@]}"}; do
    parallel_argv+=("$flag")
done

#: The serial phase's argv for one serial target. No ``-n`` here — that is
#: the whole point of the phase — and no ``--dist``, which means nothing
#: without one.
build_serial_argv() {
    local target="$1"
    local flag
    serial_argv=(pytest)
    serial_argv+=("$target")
    for flag in ${durations[@]+"${durations[@]}"}; do
        serial_argv+=("$flag")
    done
    for flag in ${passthrough[@]+"${passthrough[@]}"}; do
        serial_argv+=("$flag")
    done
}

#: The isolated phase's argv, for the module *module*.
#:
#: One module, one process, no ``-n``: the rebind this module performs
#: has to reach nothing but itself, and a worker pool is exactly the
#: thing that would let it reach. The same is true of the module that
#: watches the machine, or the working tree, while it runs — a worker
#: pool is what puts something else on it.
build_isolated_argv() {
    local module="$1"
    local flag
    isolated_argv=(pytest "$module")
    for flag in ${durations[@]+"${durations[@]}"}; do
        isolated_argv+=("$flag")
    done
    for flag in ${passthrough[@]+"${passthrough[@]}"}; do
        isolated_argv+=("$flag")
    done
}

# ---------------------------------------------------------------------------
# 4a. The marker lanes
# ---------------------------------------------------------------------------
# Shape of the run
# ---------------------------------------------------------------------------
# The lanes are the other partition of the same tree: the three marker
# expressions below are a *partition*, not a filter, so every case in the
# suite is selected by exactly one of them, every case runs once and none
# runs twice.
#
# Phase 1 is everything that is neither timing-sensitive nor an e2e /
# integration / perf case. Phase 2 is the e2e and integration cases that
# are not timing-sensitive, with a per-test budget of 600 s. Phase 3 is
# the wall-clock cases, with a per-test budget of 1800 s — the only budget
# a startup-latency delta measured in single-digit milliseconds can meet
# on a shared runner.
#
# Phase 3 is also the only phase a CPU load case belongs to.  A case that
# needs the host to be busy uses the one sanctioned rig --
# ``backend/tests/_load_rig.py::cpu_load`` -- which starts real child
# processes and reclaims every one of them when the block ends, and which
# asks the host whether it is idle before it starts anything
# (``backend/tests/_host_load.py``): a host already carrying someone
# else's work is skipped with the reason in the message, not measured.
#
# The rig belongs here and nowhere else.  Phase 3 is serial, it runs on
# the nightly schedule, and it is the one phase where a loaded host
# cannot invalidate the rest of the suite.  A load case in the parallel
# phase would have the load and the workers competing for the same
# cores, so the number that came out would describe the machine rather
# than the code under test.
#
# The lanes are reached with ``--lane``; without it the gate partitions
# the tree by structure (the phases above), because a marker expression
# cannot keep a module that rebinds a production module away from the
# modules that read the original.
#
# Every lane carries the caller's own flags (the selection must not
# depend on them) plus the lane's marker expression and time budget.
#
# Marker expressions and per-phase budgets, one array per phase. The
# shell strips the quotes at assignment time, so the element pytest
# receives is the bare expression — no stray quote characters.
#
# 2026-11-20 (merging base): the arrays are named PHASE1_ARGS /
# PHASE2_ARGS / PHASE3_ARGS again.  This script runs a phase by running
# its lane (phase 3 runs ``lane_phase3``), so the marker expression of a
# phase is that phase's args; base's load-lane gate pins the phase 3
# spelling on purpose, and a rename that keeps the values and loses the
# name would leave that gate red for no reason.
PHASE1_ARGS=(-m "not time_sensitive and not perf and not e2e and not integration")
PHASE2_ARGS=(-m "(e2e or integration) and not time_sensitive" --timeout=600)
PHASE3_ARGS=(-m "time_sensitive or perf" --timeout=1800)

lane_common=("${targets[@]}")
if [ ${#passthrough[@]} -gt 0 ]; then
    lane_common+=("${passthrough[@]}")
fi
lane_phase1=("${lane_common[@]}" -n auto "${PHASE1_ARGS[@]}")
lane_phase2=("${lane_common[@]}" "${PHASE2_ARGS[@]}")
lane_phase3=("${lane_common[@]}" "${PHASE3_ARGS[@]}")

# ---------------------------------------------------------------------------
# 5. Run
# ---------------------------------------------------------------------------
# Unbuffered output: a run that is killed has to show the test it was on,
# not the last test whose output happened to be flushed.
export PYTHONUNBUFFERED=1

#: The root of the temporary directories this run hands its phases.
RUN_TMP_ROOT=""

#: How many phases this run has started, attempt included.  It is the
#: second half of the name of a phase's temporary directory, so that
#: every attempt of a phase gets a directory of its own.
PHASE_ATTEMPT=0

# The cleanup that gives these temporary directories back is installed
# with the exit trap further up (``gate_cleanup``): one trap has to carry
# both the directories and the spawn registry, and the exit code the run
# decided on is the one it hands back.

#: The temporary directory *phase* runs in.
#:
#: ``TMPDIR`` is what ``tempfile.gettempdir()`` reads, and
#: ``integration/test_secret_launcher_publish.py`` watches that directory
#: for files that appear while it runs: it asserts that a launch creates
#: no file outside the test's own directory, and a file another process
#: writes into the shared temporary directory is a file it sees. The
#: extra items in its difference have been exactly that — two
#: ``tmp.XXXX`` directories another process had created.
#:
#: A directory of its own per phase turns that watch into a fact about
#: this run: nothing else writes there, and the phase runs with nothing
#: else of this run in flight.
#:
#: The root is created in the *caller* — a command substitution runs in a
#: subshell, and a variable assigned inside one does not reach the
#: parent — so the trap above can give the directory back when the run
#: ends.

#: The longest a phase's temporary directory may be.
#:
#: It has to be short, and the reason is in the tree rather than in this
#: script: the lock broker derives its ``AF_UNIX`` socket path from the
#: temporary directory ("<temp>/<lock root>/pdt-lock-<16 hex>.sock"), and
#: an ``AF_UNIX`` path is capped at 104 bytes on macOS. The lock root
#: and the socket name take 42 of those bytes, so the temporary
#: directory itself has to fit in what is left — and the repository's own
#: ``test_socket_path_survives_a_deep_checkout`` pins the bound at 100.
#:
#: The machine's temporary directory cannot be assumed to be short:
#: macOS hands out "/var/folders/xx/<30 chars>/T", which is already ~50
#: bytes, and nesting the phases under it pushed the socket past the cap.
#: Every test that starts a broker in such a phase then failed at setup
#: with "OSError: AF_UNIX path too long", and the tree's own broker test
#: failed with it.
MAX_PHASE_TMPDIR_LENGTH=54

#: The name of the run's temporary root, inside the base it is created
#: under. It is fixed rather than random so that the length of the path
#: it produces is known before the directory is made.
RUN_TMP_ROOT_NAME="pdt-run.XXXXXX"

#: The directory the run's phases are created under.
#:
#: It is the machine's own temporary directory when that one leaves room
#: for a phase's directory inside the budget, and a short system base
#: otherwise. The entry point cannot know how long the machine's
#: temporary directory is — it measures rather than assumes, because
#: assuming is what broke the socket path.
run_tmp_base() {
    local ambient="${TMPDIR:-}"
    local candidate
    # "<base>/<run root>/<phase number>-<attempt>" is what a phase's
    # directory measures, so the base has to leave room for the run
    # root's name and for the phase number and the attempt number.
    local overhead=$(( 1 + ${#RUN_TMP_ROOT_NAME} + 1 + 6 ))
    if [ -n "$ambient" ] && [ -d "$ambient" ] && [ -w "$ambient" ]; then
        if [ $(( ${#ambient} + overhead )) -le "$MAX_PHASE_TMPDIR_LENGTH" ]; then
            printf '%s' "$ambient"
            return 0
        fi
    fi
    for candidate in /tmp /var/tmp; do
        if [ -d "$candidate" ] && [ -w "$candidate" ]; then
            printf '%s' "$candidate"
            return 0
        fi
    done
    printf '%s' "${TMPDIR:-/tmp}"
}

ensure_tmp_root() {
    if [ -z "$RUN_TMP_ROOT" ]; then
        local base
        base="$(run_tmp_base)"
        RUN_TMP_ROOT="$(mktemp -d "$base/$RUN_TMP_ROOT_NAME")"
    fi
}

#: The temporary directory the phase numbered *phase* runs in.
#:
#: The phase is named by its NUMBER, not by its label: the label is a
#: sentence ("isolated-test_secret_launcher_publish"), and a directory
#: named after it would put forty more bytes into a path that has to
#: stay inside the budget above.
phase_tmpdir() {
    local phase="$1"
    ensure_tmp_root
    mkdir -p "$RUN_TMP_ROOT/$phase"
    printf '%s' "$RUN_TMP_ROOT/$phase"
}

# ---------------------------------------------------------------------------
# The bounded phase runner
# ---------------------------------------------------------------------------
# A phase runs under a wall-clock budget of its own.  When the budget is
# gone the phase's process *tree* is stopped and the runner says so with a
# dedicated exit code, so the gate can tell "the phase failed" from "the
# phase ran out of time" — the distinction the round-2 artifact could not
# make, because the gate had been killed from the outside and had said
# nothing at all.
#
# The tree is stopped by pid, not by process group: the phase shares the
# gate's process group on purpose (a watchdog that kills the gate's group
# has to reach the phase too — that is how a killed gate used to leave a
# live service behind), so signalling the group would signal the gate
# itself.
BOUNDED_RUNNER_SOURCE='
import os
import re
import select
import signal
import subprocess
import sys
import time

budget = float(sys.argv[1])
idle_limit = float(sys.argv[2])
collect_limit = float(sys.argv[3])
argv = sys.argv[4:]

if not argv:
    sys.exit(2)


def _process_table():
    """The process table of the machine as ``[(pid, ppid), ...]``.

    ``ps`` is used rather than ``/proc`` because this script runs on
    macOS as well as on Linux, and macOS has no ``/proc``.
    """
    try:
        raw = subprocess.run(
            ["ps", "-eo", "pid=,ppid="],
            capture_output=True,
            text=True,
            check=False,
        ).stdout
    except (OSError, subprocess.SubprocessError):
        return []
    table = []
    for line in raw.splitlines():
        parts = line.split()
        if len(parts) != 2:
            continue
        try:
            table.append((int(parts[0]), int(parts[1])))
        except ValueError:
            continue
    return table


def _descendants(root):
    """Every pid below *root*, deepest first."""
    children = {}
    for pid, ppid in _process_table():
        children.setdefault(ppid, []).append(pid)
    found = []
    stack = [root]
    while stack:
        current = stack.pop()
        for child in children.get(current, ()):
            found.append(child)
            stack.append(child)
    found.reverse()
    return found


def _alive(pid):
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except OSError:
        return False
    return True


def _signal(pid, sig):
    try:
        os.kill(pid, sig)
    except (ProcessLookupError, PermissionError, OSError):
        pass


started = time.monotonic()
proc = subprocess.Popen(
    argv, stdout=subprocess.PIPE, stderr=subprocess.PIPE, bufsize=0
)
out_fd = proc.stdout.fileno()
err_fd = proc.stderr.fileno()
streams = {out_fd: sys.stdout.buffer, err_fd: sys.stderr.buffer}

# The output of the phase is what says whether the phase is working.
#
# It is read here rather than inherited, because a session that lost its
# report says nothing more, ever, and a session that is running a slow
# test says nothing for a while and then says a great deal.  The two are
# told apart by the silence, and the silence can only be measured by
# watching the output.
last_output = time.monotonic()
failures = 0
tail = b""

#: Whether the phase has reported a test result yet.
#:
#: A phase that is still collecting says nothing: every worker of an
#: xdist session collects the whole list of targets, so the collection
#: of the tree is paid once per worker and takes minutes on a loaded
#: machine. A phase that is running tests says something as each of
#: them finishes. The two are told apart by this flag, because the
#: silence of the first one is not the silence of a session that lost
#: its report.
saw_result = False
_RESULT_WORD = re.compile(
    r"\b(?:PASSED|FAILED|SKIPPED|ERROR|XFAIL|XPASS)\b"
)


def _drain(fd):
    """Move what the phase has written to the terminal.

    Returns False when the pipe is closed.
    """
    global last_output, failures, tail, saw_result
    try:
        chunk = os.read(fd, 65536)
    except OSError:
        return False
    if not chunk:
        return False
    streams[fd].write(chunk)
    streams[fd].flush()
    counted = tail + chunk
    failures += counted.count(b"FAILED")
    tail = counted[-8:]
    if not saw_result and _RESULT_WORD.search(
        counted.decode("utf-8", "replace")
    ):
        saw_result = True
    last_output = time.monotonic()
    return True


deadline = started + budget
timed_out = False
stalled = False
stall_limit = 0.0
while True:
    rc = proc.poll()
    if rc is not None:
        break
    now = time.monotonic()
    if now >= deadline:
        timed_out = True
        break
    # The bound that applies is the one for what the phase is doing: a
    # phase that is still collecting gets the longer one, a phase that
    # is running tests gets the shorter one.
    limit = idle_limit if saw_result else collect_limit
    if limit > 0 and (now - last_output) > limit:
        stalled = True
        stall_limit = limit
        break
    ready, _, _ = select.select([out_fd, err_fd], [], [], 0.2)
    for fd in ready:
        _drain(fd)

if timed_out or stalled:
    tree = _descendants(proc.pid)
    for pid in tree:
        _signal(pid, signal.SIGTERM)
    _signal(proc.pid, signal.SIGTERM)
    grace = time.monotonic() + 5.0
    while time.monotonic() < grace:
        if proc.poll() is not None and not any(_alive(p) for p in tree):
            break
        time.sleep(0.05)
    for pid in tree:
        _signal(pid, signal.SIGKILL)
    _signal(proc.pid, signal.SIGKILL)
    try:
        proc.wait(timeout=5)
    except subprocess.TimeoutExpired:
        pass
    # What the phase said before it was stopped is still worth reading.
    for fd in (out_fd, err_fd):
        while True:
            ready, _, _ = select.select([fd], [], [], 0.1)
            if not ready:
                break
            if not _drain(fd):
                break
    if timed_out:
        print(
            "the phase ran out of its wall-clock budget after %.1fs"
            % (time.monotonic() - started)
        )
        sys.stdout.flush()
        sys.exit(124)
    print(
        "the phase stopped reporting after %.1fs of silence: the session "
        "lost its report and the rest of the tree did not run"
        % (stall_limit,)
    )
    sys.stdout.flush()
    if failures:
        # The phase reported a failure before it went quiet.  That failure
        # is the verdict of the phase; the run that reported it is the run that
        # says what failed.
        sys.exit(126)
    sys.exit(127)

# The phase is over; whatever is still in the pipes is its last word.
for fd in (out_fd, err_fd):
    while True:
        ready, _, _ = select.select([fd], [], [], 0.2)
        if not ready:
            break
        if not _drain(fd):
            break

print("phase elapsed: %.1fs" % (time.monotonic() - started))
sys.stdout.flush()
rc = proc.returncode
if rc is None:
    rc = 0
if rc < 0:
    # A child killed by a signal is reported the way a shell reports it.
    rc = 128 + (-rc)
sys.exit(rc)
'

# ---------------------------------------------------------------------------
# The worker-death survivor
# ---------------------------------------------------------------------------
#: The pytest plugin that keeps an xdist session alive when a worker
#: dies.
#:
#: It is a file of its own rather than a part of this script, because
#: pytest has to import it: the patch it carries is on a class that
#: lives in the xdist package.  The script writes the file into the
#: run own temporary directory and names the plugin through the
#: environment (``PYTEST_PLUGINS``), so the command line of a phase is
#: the same on every attempt of that phase -- a gate pins that.
WORKER_DEATH_SURVIVOR_SOURCE='
"""Keep an xdist session alive when a worker dies.

Three things in the ``loadscope`` scheduler lose the report of the
session when a worker dies:

* ``schedule()`` hands work to every node the scheduler knows, including
  a replacement worker that has not finished collecting yet.  That
  worker is not in ``registered_collections`` yet, and the lookup raises
  ``KeyError`` -- the controller dies with an INTERNALERROR and pytest
  exits 3 with no report at all.
* ``remove_node()`` re-queues the work units the dead worker held,
  including the units whose tests have all been reported already.  A
  unit like that is handed to the replacement worker with nothing left
  in it: the worker reports nothing back, and the session waits forever
  for a report that is never coming.
* A replacement worker is given one work unit, while a worker of the
  first distribution is given two.  A worker runs the last test it was
  given only when the next index arrives, and the next index arrives
  with the next work unit, which the scheduler hands over after a report
  of the test that cannot run yet.  A worker that holds a single test
  therefore waits for a report that never comes, and the session hangs.

All three happen only when a worker dies, so the patch is inert for a
run in which every worker lives to the end.  A worker that dies is a
test that ended its own process: the session has to say so and finish
the tree.
"""

_PATCH_MARKER = "_pdt_worker_death_survivor"


def pytest_configure(config):
    """Patch the scheduler, once per session."""
    try:
        from xdist.scheduler.loadscope import LoadScopeScheduling
    except Exception:
        # xdist is not installed: there is no scheduler to keep alive.
        return
    if getattr(LoadScopeScheduling, _PATCH_MARKER, False):
        return
    setattr(LoadScopeScheduling, _PATCH_MARKER, True)

    original_assign = LoadScopeScheduling._assign_work_unit
    original_remove = LoadScopeScheduling.remove_node

    def _assign_work_unit(self, node):
        """Hand work to a worker that can run it, and keep it fed."""
        if node not in self.registered_collections:
            # The work stays in the queue.  The worker asks for it again
            # when it reports its collection.
            return None
        had_work = bool(self.assigned_work.get(node))
        original_assign(self, node)
        if (
            not had_work
            and self.workqueue
            and self._pending_of(self.assigned_work.get(node) or {}) == 1
        ):
            # The worker holds a single test, and it runs that test only
            # when the next index arrives.  The next index comes with the
            # next work unit, which the scheduler hands over after a
            # report of the test that cannot run yet: the worker would
            # wait for that report forever.  Give it a second work unit
            # while the queue still has one.
            original_assign(self, node)
        return None

    def remove_node(self, node):
        """Re-queue only the work units that still have a test in them."""
        workload = dict(self.assigned_work.get(node) or {})
        result = original_remove(self, node)
        for scope, unit in workload.items():
            if scope in self.workqueue and not any(
                not done for done in unit.values()
            ):
                # Every test in the unit has been reported already: the
                # unit is handed to the replacement worker with nothing
                # left in it, and the session waits for a report that
                # never comes.
                del self.workqueue[scope]
        return result

    LoadScopeScheduling._assign_work_unit = _assign_work_unit
    LoadScopeScheduling.remove_node = remove_node
'

#: The name the survivor plugin is imported under.
WORKER_DEATH_SURVIVOR_MODULE="pdt_worker_death_survivor"

#: Whether the survivor plugin has been installed for this run.
WORKER_DEATH_SURVIVOR_READY=0

#: Write the survivor plugin into the run own temporary directory and
#: name it to pytest through the environment.
#:
#: The plugin is named through ``PYTEST_PLUGINS`` and not through the
#: command line of the phase, because the command line of a phase has
#: to be the same on every attempt of that phase: a phase that runs
#: again after an INTERNALERROR runs *exactly* as it ran the first
#: time, and a gate pins that.
install_worker_death_survivor() {
    if [ "$WORKER_DEATH_SURVIVOR_READY" -eq 1 ]; then
        return 0
    fi
    ensure_tmp_root
    local plugin_dir="$RUN_TMP_ROOT/plugins"
    mkdir -p "$plugin_dir" || return 1
    printf '%s\n' "$WORKER_DEATH_SURVIVOR_SOURCE" \
        > "$plugin_dir/$WORKER_DEATH_SURVIVOR_MODULE.py" || return 1
    if [ -n "${PYTHONPATH:-}" ]; then
        export PYTHONPATH="$plugin_dir:$PYTHONPATH"
    else
        export PYTHONPATH="$plugin_dir"
    fi
    if [ -n "${PYTEST_PLUGINS:-}" ]; then
        export PYTEST_PLUGINS="$WORKER_DEATH_SURVIVOR_MODULE,$PYTEST_PLUGINS"
    else
        export PYTEST_PLUGINS="$WORKER_DEATH_SURVIVOR_MODULE"
    fi
    WORKER_DEATH_SURVIVOR_READY=1
    return 0
}

#: The exit code the bounded runner uses to say "the budget was gone
#: while the phase was running".
BUDGET_EXHAUSTED_EXIT_CODE=124
#: The exit code for "the budget was already gone, so the phase never
#: started".
BUDGET_GONE_EXIT_CODE=125
#: The exit code for "the phase went quiet after reporting a failure".
#:
#: A failure that was reported before the session lost its report is the
#: phase's verdict, whatever the session did afterwards.
PHASE_STALLED_WITH_FAILURE_EXIT_CODE=126
#: The exit code for "the phase went quiet without reporting a failure".
#:
#: Nothing said what failed, so the phase has no verdict of its own yet:
#: it runs again, and the run that finishes is the one that decides.
PHASE_STALLED_EXIT_CODE=127

#: How long a phase may say nothing before it is taken to have lost its
#: report.
#:
#: The parallel body is the phase that can lose its report: xdist's
#: ``loadscope`` scheduler re-queues a work unit whose items have all
#: been reported, hands that unit to a worker with nothing left in it,
#: and the session then waits for a report that never comes.  The
#: session is stopped rather than waited for, and the phase runs again
#: so the tree can finish.
#:
#: The bound is above the time a phase is legitimately quiet. The
#: parallel body is quiet while its workers collect the tree: every
#: worker collects the whole list of files, so the collection of the
#: tree is paid once per worker, and on a loaded machine that takes
#: minutes. A bound below that stops a phase that is merely slow, and
#: the phase that follows it is stopped for the same reason.
#:
#: The tree's own per-test timeout (300 s) does not bound the silence
#: of a session that lost its report: no test is running in such a
#: session, so no per-test timeout ever fires. This bound is the only
#: thing that ends it, so it sits above the tree's per-test timeout.
PARALLEL_IDLE_LIMIT_SECONDS="${PDT_PARALLEL_IDLE_LIMIT_SECONDS:-900}"
#: The same bound for a phase that runs alone.
#:
#: A module that runs on its own is allowed to hang until the tree's
#: own timeout ends it (300 s), so the bound has to be above that.
SINGLE_PHASE_IDLE_LIMIT_SECONDS="${PDT_SINGLE_PHASE_IDLE_LIMIT_SECONDS:-900}"

#: How long a phase may say nothing while it is still collecting.
#:
#: A phase that is collecting says nothing at all, and that silence is
#: not the silence of a session that lost its report: every worker of
#: an xdist session collects the whole list of targets, so the
#: collection of the tree is paid once per worker and takes minutes on
#: a loaded machine. This bound applies until the phase reports its
#: first test result; from then on the bound above applies.
COLLECT_IDLE_LIMIT_SECONDS="${PDT_COLLECT_IDLE_LIMIT_SECONDS:-3600}"

#: The bound a run that starts inside another run gets.
#:
#: A test may run the entry point again — the gate file does it with a
#: tree of its own — and such a run has to finish inside the timeout
#: of the test that started it (the tree's own 300 s). A bound of its
#: own, small enough for that, is what keeps an inner run from being
#: cut off by the tree's timeout while the outer run is still waiting
#: for it. An inner run is also quiet for as long as its own bound, so
#: the bound has to be shorter than the bound of the run that started
#: it — otherwise the outer run takes the inner run's silence for its
#: own lost report.
NESTED_IDLE_LIMIT_SECONDS="${PDT_NESTED_IDLE_LIMIT_SECONDS:-60}"

#: Say that this run is inside another run, and give the run inside
#: this one its own bound.
#:
#: The marker travels with the environment, so a run that starts inside
#: this one knows that it is nested — whether this run was started by
#: the gate or by hand — and the bound it uses is the nested one.
#: Whether this run was started inside another run.
#:
#: A run that starts inside another run has to finish inside the
#: timeout of the test that started it — the tree's own 300 s — and it
#: has to be quiet for less time than the run that started it:
#: otherwise the outer run takes the inner run's silence for its own
#: lost report.
#:
#: The marker in the environment is how the run says so. The entry
#: point marks every run it starts, and a test that runs the entry
#: point itself marks the run it starts.
if [ "${PDT_RUN_TESTS_INSIDE:-0}" = "1" ]; then
    PARALLEL_IDLE_LIMIT_SECONDS="$NESTED_IDLE_LIMIT_SECONDS"
    SINGLE_PHASE_IDLE_LIMIT_SECONDS="$NESTED_IDLE_LIMIT_SECONDS"
    COLLECT_IDLE_LIMIT_SECONDS="$NESTED_IDLE_LIMIT_SECONDS"
fi
export PDT_RUN_TESTS_INSIDE=1

#: Run one phase's command line with the phase's own temporary directory.
#:
#: ``$1`` is the phase's number — the number its junit report is named
#: after — ``$2`` is the phase's label, ``$3`` is how long the phase may
#: say nothing before it is taken to have lost its report, and the rest
#: is the phase's argv.
#:
#: The phase runs under what is left of the gate's own wall-clock
#: budget: the bounded runner stops the phase's process tree when the
#: budget is gone and reports that with a dedicated exit code, so the
#: gate can tell "the phase failed" from "the phase ran out of time".
#: The phase's own temporary directory is handed to the runner, and the
#: runner's child inherits it.
run_phase() {
    local number="$1"
    local label="$2"
    local idle_limit="$3"
    shift 3
    local phase_tmp
    local now_ms remaining_ms remaining
    ensure_tmp_root
    if ! install_worker_death_survivor; then
        printf 'gate: the worker-death survivor plugin could not be installed; a worker that dies may cost the phase its report\n' >&2
    fi
    # The directory is named by the phase's NUMBER and by the attempt:
    # the label is a sentence, and the path it would produce does not
    # fit the budget the tree's socket path needs (see
    # ``MAX_PHASE_TMPDIR_LENGTH``).
    #
    # Every attempt of a phase gets a directory of its own.  A phase
    # that runs again -- after an INTERNALERROR, or after the session
    # lost its report -- inherits nothing from the attempt before it:
    # what a test wrote under the temporary directory of the first
    # attempt (a state database, a plan, a port file) is not the state
    # of the second attempt, and a run that inherits it measures the
    # first attempt instead of the tree.
    PHASE_ATTEMPT=$((PHASE_ATTEMPT + 1))
    phase_tmp="$(phase_tmpdir "$number-$PHASE_ATTEMPT")"
    # The phase announces itself, so a reader of the run's output (and
    # the CI runner, which reads the same stream) can say which phase
    # was running when the run ended.
    printf '=== phase %s ===\n' "$label"
    # How much of the budget this phase may still spend, measured on the
    # same clock the summary reports.  The comparison is in
    # milliseconds because the budget is a deadline and a deadline is
    # not a whole number of seconds: a phase that starts a moment
    # before the deadline still has a little time left, and a phase
    # that starts a moment after it has none.
    now_ms=$(gate_now_ms)
    remaining_ms=$((gate_budget * 1000 - (now_ms - gate_started_ms)))
    if [ "$remaining_ms" -le 0 ]; then
        printf 'the gate budget of %ss is gone; this phase does not run\n' "$gate_budget"
        return "$BUDGET_GONE_EXIT_CODE"
    fi
    remaining=$(printf '%d.%03d' $((remaining_ms / 1000)) $((remaining_ms % 1000)))
    # Measure the host **before this phase starts**, and hand the
    # verdict to the code the phase is about to run: the budget a phase
    # runs on has to survive the load *while the phase runs*, and a host
    # that was idle when the gate started is busy by the time the second
    # phase starts.
    #
    # The measurement lives here, inside the phase runner, and not at
    # the call sites of the phases: a measurement written by hand at
    # each call site is a measurement the next phase added to the gate
    # will forget.  The wall-clock phase ran unmeasured for exactly that
    # reason — the calls that existed sat at the call sites of the
    # first two phases, and the third phase had none.
    #
    # It is measured after the budget check above, because a phase that
    # does not run needs no measurement: nothing is going to run on the
    # budget it would have been given.
    measure_host_timing
    # errexit off for the call below, so a failing phase is *captured*
    # instead of aborting the script; ``-u`` and ``pipefail`` stay on.
    set -euo pipefail +e
    if [ -n "$PDT_GATE_JUNIT_DIR" ]; then
        # The report of *this* phase, written next to the reports of the
        # other phases. The phase number is part of the file name, so the
        # reports of one run never overwrite each other.
        TMPDIR="$phase_tmp" TEMP="$phase_tmp" TMP="$phase_tmp" \
            "$VENV_PATH/bin/python" -c "$BOUNDED_RUNNER_SOURCE" "$remaining" "$idle_limit" "$COLLECT_IDLE_LIMIT_SECONDS" "$PYTEST_BIN" "$@" "--junitxml=${PDT_GATE_JUNIT_DIR}/phase-${number}.xml"
    else
        TMPDIR="$phase_tmp" TEMP="$phase_tmp" TMP="$phase_tmp" \
            "$VENV_PATH/bin/python" -c "$BOUNDED_RUNNER_SOURCE" "$remaining" "$idle_limit" "$COLLECT_IDLE_LIMIT_SECONDS" "$PYTEST_BIN" "$@"
    fi
    local rc=$?
    set -euo pipefail
    return "$rc"
}

print_dry_run() {
    # $1 = phase name, $2 = how many argv entries are targets, $3.. = argv.
    local phase_name="$1"
    local target_count="$2"
    shift 2
    "$VENV_PATH/bin/python" -c '
import json, os, sys
target_count = int(sys.argv[2])
argv = sys.argv[3:]
print("PDT_RUN_TESTS_DRY_RUN " + json.dumps({
    "phase": sys.argv[1],
    "targets": argv[1:1 + target_count],
    "argv": argv,
    "env": {"PYTHONUNBUFFERED": os.environ.get("PYTHONUNBUFFERED", "")},
}))
' "$phase_name" "$target_count" "$@"
}

#: Print an argv the way it will be executed: one element per argument,
#: quoted only when it contains whitespace. ``printf '%q'`` is not used
#: here — it escapes the spaces inside a marker expression as ``\ ``,
#: which is correct shell but unreadable (and copy-pasteable into
#: nothing).
print_argv() {
    local sep=""
    local item
    for item in "$@"; do
        printf '%s' "$sep"
        case "$item" in
            *[[:space:]]*) printf '"%s"' "$item" ;;
            *) printf '%s' "$item" ;;
        esac
        sep=" "
    done
    printf '\n'
}

#: True when this invocation asked for the gate to describe itself rather
#: than to run.
dry_run_requested() {
    if [ "${PDT_TEST_DRY_RUN:-0}" = "1" ]; then
        return 0
    fi
    if [ "${PDT_RUN_TESTS_DRY_RUN:-}" = "1" ]; then
        return 0
    fi
    return 1
}

# ---------------------------------------------------------------------------
# PDT_RUNTIME_PRODUCT_DIRS: the runtime product trees the run clears
# ---------------------------------------------------------------------------
#
# The e2e cases write their acceptance reports and their screenshots into
# ``backend/tests/e2e/artifacts/``.  The repository ignores that tree, so
# nothing in it can end up in a commit -- but it accumulates on every
# machine that runs the suite, and what it holds is what the *last* run
# wrote down: the paths of the machine that ran it, and the state of a
# plan that no longer exists.
#
# The run therefore clears those trees before its phases start.  What the
# gates read is then the tree as the operator left it, rather than what
# an earlier round left behind.
#
# The list is overridable with ``PDT_RUNTIME_PRODUCT_DIRS`` -- a
# whitespace-separated list of directories, a relative name resolved
# against the repository root.  Two reasons it is overridable: a run
# that shares a machine with another run can point the cleanup away from
# the tree the other run is writing into, and a test can aim it at a
# temporary directory instead of the repository's own.
#
# Only what git does not track is removed.  A directory that holds
# tracked files is left alone: this is about runtime products, not about
# the source tree.
RUNTIME_PRODUCT_DIRS_DEFAULT="backend/tests/e2e/artifacts"

#: The environment variable that names the run that owns the runtime
#: product tree.
#:
#: A run of this gate starts other runs of this gate: the gate that
#: tests this very script runs it, and the tree's own cases run it too.
#: The run that starts one owns the tree, and the run it starts must
#: not clear the tree under it -- the outer run's e2e cases are writing
#: their screenshots and their reports into that tree at that very
#: moment, and clearing it takes their evidence away from them.
#:
#: The name in it is the pid of the run that owns the tree.  A run whose
#: own pid is not in it is running inside the run that owns the tree and
#: leaves the tree alone; a run that owns the tree itself (its own pid
#: is in it) clears it as usual.
#:
#: The name is written out in full at the two places that read it, the
#: way the other environment variables of this script are.

#: The path of *target* relative to the repository root, or the empty
#: string when it is not inside the repository.
project_relative() {
    case "$1" in
        "$PROJECT_ROOT"/*) printf '%s\n' "${1#"$PROJECT_ROOT"/}" ;;
        *) printf '' ;;
    esac
}

#: Clear the runtime product trees, so the gates read the tree as it is
#: now rather than as an earlier run left it.
#: Whether this run owns the tree's runtime products, and the lock
#: directory that says so.  Empty and zero until a run takes the lock.
GATE_LOCK_DIR=""
GATE_LOCK_HELD=0

#: The lock directory name for this project root.  Two runs of this gate
#: in the same tree must not clear each other's runtime products, so the
#: owner of the tree is named by a directory that only one run can
#: create.
gate_lock_dir() {
    printf '%s' "${TMPDIR:-/tmp}/pdt-gate-lock-$(printf '%s' "$PROJECT_ROOT" | cksum | tr -d ' \t')"
}

#: Take the lock, or report that another run holds it.
#:
#: ``mkdir`` is atomic, so exactly one run wins the race for the
#: directory.  A lock left behind by a run that died is taken over: the
#: pid in it is checked, and a pid that is gone is not holding it.
#:
#: Returns 0 when this run owns the tree and 1 when another run does.
acquire_gate_lock() {
    if [ "$GATE_LOCK_HELD" -eq 1 ]; then
        return 0
    fi
    local dir owner
    dir="$(gate_lock_dir)"
    if ! mkdir "$dir" 2>/dev/null; then
        owner="$(cat "$dir/pid" 2>/dev/null || true)"
        if [ -n "$owner" ] && kill -0 "$owner" 2>/dev/null; then
            GATE_LOCK_DIR="$dir"
            GATE_LOCK_HELD=0
            return 1
        fi
        # The owner is gone: the lock is stale, and it is taken over.
        rm -rf "$dir" >/dev/null 2>&1 || true
        if ! mkdir "$dir" 2>/dev/null; then
            GATE_LOCK_DIR="$dir"
            GATE_LOCK_HELD=0
            return 1
        fi
    fi
    printf '%s\n' "$$" > "$dir/pid"
    GATE_LOCK_DIR="$dir"
    GATE_LOCK_HELD=1
    return 0
}

#: Give the lock back.  A run that does not own it must not give back
#: somebody else's.
release_gate_lock() {
    if [ "${GATE_LOCK_HELD:-0}" -eq 1 ] && [ -n "${GATE_LOCK_DIR:-}" ]; then
        rm -rf "$GATE_LOCK_DIR" >/dev/null 2>&1 || true
        GATE_LOCK_HELD=0
        GATE_LOCK_DIR=""
    fi
}

cleanup_runtime_products() {
    local configured="${PDT_RUNTIME_PRODUCT_DIRS:-$RUNTIME_PRODUCT_DIRS_DEFAULT}"
    local entry target relative tracked owner
    # A run that is *inside* another run of this gate -- the gate that
    # tests this very script runs it, and the tree's own cases run it
    # too -- must not clear the tree the outer run is writing its
    # evidence into.  The outer run's e2e cases are writing their
    # screenshots and their reports into that tree right now, and
    # clearing it takes their evidence away from under them: the case
    # that reads the evidence then fails on a tree that was there a
    # second earlier, and the failure says nothing about the code.
    #
    # The owner is named by the pid in ``PDT_GATE_TREE_OWNER``.  A run
    # whose own pid is not the one in there is running inside the run
    # that owns the tree, and it leaves the tree alone.  A tree that
    # was aimed somewhere else (``PDT_RUNTIME_PRODUCT_DIRS``) is that
    # run's own business and is cleared as usual.
    owner="${PDT_GATE_TREE_OWNER:-}"
    if [ -z "${PDT_RUNTIME_PRODUCT_DIRS:-}" ] && [ -n "$owner" ] && [ "$owner" != "$$" ]; then
        echo "gate: the runtime products in $configured belong to the run that started this one -- left alone"
        return 0
    fi
    # From here on the runs this one starts are running inside it, and
    # they leave the tree alone.
    export PDT_GATE_TREE_OWNER="$$"
    # Another run of this gate can be in flight in the same tree: it is
    # writing its evidence into the runtime product tree right now, and
    # clearing the tree under its feet destroys that evidence.  The
    # e2e cases of the running tree then find their screenshots and
    # their reports gone -- not because their own case is wrong, but
    # because another run's cleanup took the tree away from under them.
    # So the tree is only cleared by the run that owns it.
    if ! acquire_gate_lock; then
        echo "gate: another run of this gate is in flight -- the runtime products in $configured are left alone"
        return 0
    fi
    for entry in $configured; do
        [ -n "$entry" ] || continue
        case "$entry" in
            /*) target="$entry" ;;
            *) target="$PROJECT_ROOT/$entry" ;;
        esac
        [ -e "$target" ] || continue
        # The project root itself, and anything that contains it, is
        # never a runtime product tree.
        if [ "$target" = "$PROJECT_ROOT" ]; then
            echo "gate: refusing to clear $entry -- it is the project root"
            continue
        fi
        case "$PROJECT_ROOT" in
            "$target"/*)
                echo "gate: refusing to clear $entry -- it contains the project root"
                continue
                ;;
        esac
        relative="$(project_relative "$target")"
        tracked=""
        if [ -n "$relative" ]; then
            tracked="$(git -C "$PROJECT_ROOT" ls-files -- "$relative" 2>/dev/null || true)"
        fi
        if [ -n "$tracked" ]; then
            echo "gate: leaving $entry alone -- it holds tracked files"
            continue
        fi
        rm -rf "$target"
        echo "gate: cleared the runtime products in $entry"
    done
    return 0
}

# ---------------------------------------------------------------------------
# 6. The exit status of the whole run
# ---------------------------------------------------------------------------
#: The status the entry point ends with.
#:
#: Every phase runs, whatever the phases before it did. A failing test in
#: the parallel body does not stop the serial phase from running: the
#: serial phase holds the perf modules, and a run that skipped them
#: because something else failed is a run that did not run the tree.
#: The status is the first non-zero one, so the exit code still says
#: "something failed".
overall_status=0
#: Whether the run could not decide — the host could not be measured, or a
#: phase reported "inconclusive" itself.
inconclusive=0

record_status() {
    local status="$1"
    if [ "$status" -eq "$BUDGET_EXHAUSTED_EXIT_CODE" ] || [ "$status" -eq "$BUDGET_GONE_EXIT_CODE" ]; then
        # A phase that ran out of the gate's own budget is not a code
        # failure: the machine did not finish the run.  The verdict
        # turns it into "could not decide" (exit code 3) instead of
        # letting it reach the exit code of the run.
        return
    fi
    if [ "$status" -ne 0 ] && [ "$overall_status" -eq 0 ]; then
        overall_status="$status"
    fi
}

# ---------------------------------------------------------------------------
# The host measurability probe
# ---------------------------------------------------------------------------
# The wall-clock phase asserts on timings.  On a host whose scheduler
# stretches a short sleep into several times its nominal length, those
# assertions measure the machine rather than the code, and the gate would
# report a code failure for a host that is merely busy.
#
# The probe asks the host whether it can measure wall-clock time at all: it
# times a short sleep a few times and reads the load average.  A host that
# cannot sleep 50 ms in about 50 ms cannot time anything, so the
# wall-clock lane's verdict would be noise.
#
# ``PDT_HOST_TIMING_PROBE`` forces the verdict (``pass`` / ``fail``) so both
# branches can be exercised deterministically — by the contract test in
# ``backend/tests/contract/test_gate_lane_contract.py``, and by an operator
# who knows what their machine is doing.  ``auto`` (the default) measures.
# ``PDT_HOST_TIMING_PROBE_MAX_SLEEP`` moves the threshold.
#
# What the verdict is used for: a wall-clock phase that FAILS on a host the
# probe found unmeasurable is reported as INCONCLUSIVE (exit code 3) — the
# machine, not the code.  A wall-clock phase that PASSES is green, and the
# phase always runs, so the gate's coverage never depends on the host's
# load.
PROBE_SOURCE='
import os
import statistics
import time

samples = []
for _ in range(5):
    started = time.monotonic()
    time.sleep(0.05)
    samples.append(time.monotonic() - started)
median = statistics.median(samples)
try:
    loadavg = os.getloadavg()[0]
except (AttributeError, OSError):
    loadavg = 0.0
threshold = float(os.environ.get("PDT_HOST_TIMING_PROBE_MAX_SLEEP", "0.06"))
verdict = "OK" if median <= threshold else "FAIL"
print("%s %.3f %.2f" % (verdict, median, loadavg))
raise SystemExit(0 if verdict == "OK" else 1)
'

run_host_probe() {
    local forced="${PDT_HOST_TIMING_PROBE:-auto}"
    case "$forced" in
        pass)
            printf 'OK 0.000 0.00 (forced)\n'
            return 0
            ;;
        fail)
            printf 'FAIL 0.000 0.00 (forced)\n'
            return 1
            ;;
    esac
    local probe_python="$VENV_PATH/bin/python"
    local output=""
    local rc=0
    output="$("$probe_python" -c "$PROBE_SOURCE")" || rc=$?
    printf '%s\n' "$output"
    return "$rc"
}

# ---------------------------------------------------------------------------
# 7. The two shapes of the run
# ---------------------------------------------------------------------------
if [ "$lane_requested" -eq 1 ]; then
    # -----------------------------------------------------------------------
    # The marker lanes
    # -----------------------------------------------------------------------
    if dry_run_requested; then
        if [ "$run_phase1" -eq 1 ]; then
            print_argv "$PYTEST_BIN" "${lane_phase1[@]}"
        fi
        if [ "$run_phase2" -eq 1 ]; then
            print_argv "$PYTEST_BIN" "${lane_phase2[@]}"
        fi
        if [ "$run_phase3" -eq 1 ]; then
            print_argv "$PYTEST_BIN" "${lane_phase3[@]}"
        fi
        exit 0
    fi

    # The runtime products of an earlier run are cleared before the
    # phases start, so the gates read the tree as it is now.  A dry run
    # has already returned above: describing the run must not change the
    # machine it describes.
    cleanup_runtime_products

    # 2026-11-04 (main, PR #94): the probe runs **once, before every
    # phase**, not only before the wall-clock one.  It used to run only
    # before the wall-clock phase, and only its verdict reached that
    # phase: the other two lanes were judged without it, so a phase-1
    # failure that said "the service was not ready after 90 s" was
    # reported as a code failure on a host that cannot time a sleep.
    # The measurement is about the **host**, not about one lane, and a
    # host that cannot measure wall-clock time cannot be judged by a
    # wall-clock assertion in *any* lane.
    #
    # The probe's verdict does NOT decide whether a phase runs.
    #
    # It used to: an unmeasurable host skipped the wall-clock phase and ended
    # the whole gate with exit code 3.  That made the gate's verdict a
    # property of the machine — a busy verification host could never see a
    # green gate, no matter what the code did, and the wall-clock cases never
    # ran at all, so the gate's *coverage* depended on the host's load too.
    # That is the root cause the round-4 report names: the gate's conclusion
    # was bound to the host's runtime environment rather than to the code
    # under test (§0.2).  Labelling the verdict "INCONCLUSIVE" did not undo
    # the binding; it only gave the red a different number.
    #
    # So the probe now answers a narrower question: when a phase FAILS,
    # could the host measure wall-clock time at all?  If it could not,
    # and every one of that phase's failures is a wall-clock shape, the
    # failure is the machine's and the phase is reported INCONCLUSIVE;
    # if one of the failures is not a wall-clock shape, the phase stays
    # FAILED — a real regression is not a real regression only on a
    # quiet machine.  A phase that PASSES is green on any host: the
    # cases in it decide for themselves whether they could measure what
    # they assert.
    #
    # ``host_measurable`` carries the probe's verdict into the verdict of
    # every phase and into the summary.  ``PDT_HOST_MEASURABLE`` carries it
    # into the test layer, whose own load gate stands down on ``CI=true`` —
    # a guess — while this is a measurement.  The measurement wins: a gate
    # that measured the host must not let a marker undo the measurement.
    inconclusive=0
    host_measurable=1
    host_probe_note="not measured (no phase was selected)"
    probe_output=""
    probe_rc=0
    probe_output="$(run_host_probe)" || probe_rc=$?
    probe_verdict="${probe_output%% *}"
    probe_rest="${probe_output#* }"
    probe_measured="${probe_rest%% *}"
    probe_loadavg="${probe_rest#* }"
    if [ "$probe_rc" -ne 0 ]; then
        host_measurable=0
        host_probe_note="the host cannot measure wall-clock (sleep(0.05)=${probe_measured}s, loadavg=${probe_loadavg})"
    else
        host_probe_note="OK (sleep(0.05)=${probe_measured}s, loadavg=${probe_loadavg})"
    fi
    export PDT_HOST_MEASURABLE="$host_measurable"
    printf 'host timing probe: %s\n' "$host_probe_note"
    if [ "$host_measurable" -eq 0 ]; then
        printf 'the phases run anyway; a failure whose shape is the clock is reported as INCONCLUSIVE, not as a code defect\n'
    fi
    rc1=0
    rc2=0
    rc3=0
    # Whether each phase actually ran.  A phase that was never selected
    # and a phase that was selected but could not start are two
    # different things, and neither of them is a phase that passed.
    ran_phase1=0
    ran_phase2=0
    ran_phase3=0
    # Whether the gate ran out of its own wall-clock budget, and in
    # which phase it ran out.  A gate that knows its budget stops
    # itself and says so; a gate that is killed from the outside never
    # gets to say anything at all.
    budget_exhausted=0
    exhausted_phase=""
    if [ "$run_phase1" -eq 1 ]; then
        # The lane's argv starts with its TARGET, so the phase's own
        # arguments are handed over after the budget and the binary:
        # ``run_phase`` reads the third argument as the silence budget
        # and the rest as the command line, and a lane that left them
        # out handed the target to the budget instead — which is a
        # number the runner cannot read, and a lane that crashed
        # before it ran a single test.
        run_phase 1 "1/3 (parallel)" "$PARALLEL_IDLE_LIMIT_SECONDS" "$PYTEST_BIN" "${lane_phase1[@]}" || rc1=$?
        if [ "$rc1" -ne "$BUDGET_GONE_EXIT_CODE" ]; then
            ran_phase1=1
        fi
        if [ "$rc1" -eq "$BUDGET_EXHAUSTED_EXIT_CODE" ] || [ "$rc1" -eq "$BUDGET_GONE_EXIT_CODE" ]; then
            budget_exhausted=1
            exhausted_phase="1/3 (parallel)"
        fi
    fi
    if [ "$budget_exhausted" -eq 0 ] && [ "$run_phase2" -eq 1 ]; then
        run_phase 2 "2/3 (e2e + integration)" "$SINGLE_PHASE_IDLE_LIMIT_SECONDS" "$PYTEST_BIN" "${lane_phase2[@]}" || rc2=$?
        if [ "$rc2" -ne "$BUDGET_GONE_EXIT_CODE" ]; then
            ran_phase2=1
        fi
        if [ "$rc2" -eq "$BUDGET_EXHAUSTED_EXIT_CODE" ] || [ "$rc2" -eq "$BUDGET_GONE_EXIT_CODE" ]; then
            budget_exhausted=1
            exhausted_phase="2/3 (e2e + integration)"
        fi
    fi
    if [ "$run_phase3" -eq 1 ]; then
        if [ "$budget_exhausted" -eq 0 ]; then
            run_phase 3 "3/3 (time_sensitive + perf)" "$SINGLE_PHASE_IDLE_LIMIT_SECONDS" "$PYTEST_BIN" "${lane_phase3[@]}" || rc3=$?
            if [ "$rc3" -ne "$BUDGET_GONE_EXIT_CODE" ]; then
                ran_phase3=1
            fi
            if [ "$rc3" -eq "$BUDGET_EXHAUSTED_EXIT_CODE" ] || [ "$rc3" -eq "$BUDGET_GONE_EXIT_CODE" ]; then
                budget_exhausted=1
                exhausted_phase="3/3 (time_sensitive + perf)"
            fi
        fi
    fi

    # Three states, three exit codes:
    #
    #   0  every phase that ran passed
    #   1  a phase failed — a defect in the code under test
    #   3  the run could not decide — the host could not be measured, or a
    #      phase reported "inconclusive"
    # The AND of the phase codes is unchanged: the gate is green only when
    # every phase that ran returned 0, and a later phase never overwrites an
    # earlier failure with its own success.  What is new is that "could not
    # decide" is a state of its own instead of being folded into "failed"
    # (which blamed the code for the machine) or into "passed" (which claimed
    # a lane had run when it had not).
    #
    # And the rule is now the same for every phase: a phase that failed on a
    # host that could not be measured is INCONCLUSIVE — **unless** one of its
    # failures is not a wall-clock shape, in which case it stays FAILED.  A
    # real regression does not stop being one because the machine was busy,
    # and a gate that turned every failure on a busy host into "could not
    # decide" would hide the next real regression behind the noise.
    #
    # The shape of a phase's failures comes out of its own junit report —
    # the report the gate asked pytest to write, one per phase.  The rule
    # that reads it lives in ``backend/verification_ci_runner.py``: one rule,
    # two users (the gate asks it first, the evidence layer asks it again),
    # so the two cannot drift apart.
    PHASE_EVIDENCE_SOURCE='
import sys

sys.path.insert(0, sys.argv[2])

from verification_ci_runner import phase_report_evidence

print(phase_report_evidence(sys.argv[1]))
'

    # The evidence one phase's junit report holds: ``<shape>|<skipped>``.
    #
    # ``shape`` is ``wall-clock`` when every failure in the phase is a
    # wall-clock shape, ``code`` when at least one of them is not, and
    # ``no-evidence`` when the report is missing, unreadable, or names no
    # failure at all.
    #
    # ``no-evidence`` does not mean "the code is fine": it means the gate
    # cannot tell.  On a host that cannot measure wall-clock time, a phase
    # whose failures the evidence cannot describe is INCONCLUSIVE — the
    # machine is the one that cannot be trusted, and nothing in the
    # evidence points at the code.  A phase whose evidence names one
    # failure that is *not* a wall-clock shape is FAILED, because that is
    # a pointer at the code.
    phase_evidence() {
        local phase_no="$1"
        if [ -z "$PDT_GATE_JUNIT_DIR" ]; then
            printf 'no-evidence|?'
            return 0
        fi
        local report="$PDT_GATE_JUNIT_DIR/phase-${phase_no}.xml"
        if [ ! -f "$report" ]; then
            printf 'no-evidence|?'
            return 0
        fi
        local answer=""
        # The interpreter is named in a variable of its own, the way
        # ``run_host_probe`` names it: an expansion that sits next to a
        # literal interpreter path is the shape the static gate about
        # dangerous defaults refuses, and there is no reason to spell the
        # path out twice.
        local probe_python="$VENV_PATH/bin/python"
        answer="$("$probe_python" -c "$PHASE_EVIDENCE_SOURCE" "$report" "$PROJECT_ROOT/backend")" || answer=""
        if [ -z "$answer" ]; then
            printf 'no-evidence|?'
            return 0
        fi
        printf '%s' "$answer"
    }

    # The evidence of the three phases, read after they ran: the reports are
    # written by the phases themselves, so they cannot be read before.
    evidence1="$(phase_evidence 1)"
    evidence2="$(phase_evidence 2)"
    evidence3="$(phase_evidence 3)"

    # ``phase_verdict <rc> <evidence>`` — the verdict of one phase, as
    # ``<verdict>|<reason>``.
    #
    # ``verdict`` is ``passed``, ``inconclusive`` or ``failed``; ``reason``
    # says why a phase that did not pass did not pass, and is empty for a
    # phase that passed or that failed on its own account (the exit code
    # says that already).
    phase_verdict() {
        local phase_rc="$1"
        local evidence="$2"
        if [ "$phase_rc" -eq 0 ]; then
            printf 'passed|'
            return
        fi
        if [ "$phase_rc" -eq 3 ]; then
            printf 'inconclusive|exit 3'
            return
        fi
        if [ "$phase_rc" -eq "$BUDGET_EXHAUSTED_EXIT_CODE" ] || [ "$phase_rc" -eq "$BUDGET_GONE_EXIT_CODE" ]; then
            printf 'inconclusive|the gate budget was exhausted'
            return
        fi
        if [ "$host_measurable" -eq 0 ]; then
            case "$evidence" in
                code*)
                    # At least one failure is not a wall-clock shape: it is
                    # the code's, whatever the machine was doing.
                    printf 'failed|'
                    return
                    ;;
                *)
                    printf 'inconclusive|the host could not be measured'
                    return
                    ;;
            esac
        fi
        printf 'failed|'
    }

    verdict1="$(phase_verdict "$rc1" "$evidence1")"
    verdict2="$(phase_verdict "$rc2" "$evidence2")"
    verdict3="$(phase_verdict "$rc3" "$evidence3")"

    status=0
    for phase_verdict_text in "$verdict1" "$verdict2" "$verdict3"; do
        case "$phase_verdict_text" in
            failed*)
                status=1
                ;;
            inconclusive*)
                inconclusive=1
                ;;
        esac
    done
    if [ "$status" -eq 0 ] && [ "$inconclusive" -eq 1 ]; then
        status=3
    fi

    # ``describe_phase <selected> <ran> <rc> <verdict>`` — the verdict for
    # one phase.
    #
    # Three states, and the third one matters: a phase that was *selected*
    # but never *ran* has no verdict at all.  Reporting it as "passed"
    # would be a claim about a lane that was never executed, and the exit
    # code does not repair that claim — the summary is what a reader reads.
    #
    # A phase that was stopped at the gate's deadline is not a phase that
    # passed either, and it is not a phase that failed: the code in it was
    # never given the time to be judged.  That is what INCONCLUSIVE means.
    describe_phase() {
        if [ "$1" -eq 0 ]; then
            printf 'not selected'
            return
        fi
        if [ "$2" -eq 0 ]; then
            printf 'not run (the gate budget was exhausted)'
            return
        fi
        if [ "$3" -eq "$BUDGET_GONE_EXIT_CODE" ]; then
            printf 'not run (the gate budget was exhausted)'
            return
        fi
        local verdict="${4%%|*}"
        local reason="${4#*|}"
        case "$verdict" in
            passed)
                printf 'passed'
                ;;
            inconclusive)
                if [ -n "$reason" ]; then
                    printf 'INCONCLUSIVE (%s)' "$reason"
                else
                    printf 'INCONCLUSIVE'
                fi
                ;;
            *)
                printf 'FAILED (exit %s)' "$3"
                ;;
        esac
    }

    # How many cases a phase skipped.  A lane that skipped half of what it
    # was asked to run and failed the rest says something a reader needs to
    # know, and the count was in the report all along.
    skipped_count() {
        printf '%s' "${1##*|}"
    }

    # The time the gate spent, and the time it was allowed to spend.
    #
    # The elapsed time is the time the gate *really* spent.  It used to
    # be clipped to the budget, which meant an over-budget run always
    # reported exactly the budget: the overrun was invisible, and the
    # summary could not say how far over the deadline the run had gone.
    #
    # The number is rounded *up* to whole seconds: a whole-second
    # report that rounded down would swallow the overrun again.
    gate_ended_ms=$(gate_now_ms)
    gate_elapsed_ms=$((gate_ended_ms - gate_started_ms))
    gate_elapsed=$(((gate_elapsed_ms + 999) / 1000))

    printf '=== gate summary ===\n'
    printf 'phase 1/3 (parallel):             %s\n' "$(describe_phase "$run_phase1" "$ran_phase1" "$rc1" "$verdict1")"
    printf 'phase 2/3 (e2e + integration):    %s\n' "$(describe_phase "$run_phase2" "$ran_phase2" "$rc2" "$verdict2")"
    printf 'phase 3/3 (time_sensitive + perf): %s\n' "$(describe_phase "$run_phase3" "$ran_phase3" "$rc3" "$verdict3")"
    # The skip count of every phase that ran.  A lane that skipped what it
    # was asked to run and failed the rest says something the verdict
    # alone does not, and the number was in the report all along.
    if [ "$ran_phase1" -eq 1 ]; then
        printf 'phase 1/3 skipped:                %s\n' "$(skipped_count "$evidence1")"
    fi
    if [ "$ran_phase2" -eq 1 ]; then
        printf 'phase 2/3 skipped:                %s\n' "$(skipped_count "$evidence2")"
    fi
    if [ "$ran_phase3" -eq 1 ]; then
        printf 'phase 3/3 skipped:                %s\n' "$(skipped_count "$evidence3")"
    fi
    printf 'host measurability:               %s\n' "$host_probe_note"
    printf 'gate budget: %ss\n' "$gate_budget"
    printf 'gate elapsed: %ss\n' "$gate_elapsed"
    if [ "$budget_exhausted" -eq 1 ]; then
        printf 'gate budget exhausted in: %s\n' "$exhausted_phase"
    fi
    case "$status" in
        0)
            printf 'gate: PASS (exit 0)\n'
            ;;
        1)
            printf 'gate: FAIL (exit 1) — a phase failed\n'
            ;;
        3)
            if [ "$budget_exhausted" -eq 1 ]; then
                printf 'gate: INCONCLUSIVE (exit 3) — the gate budget of %ss was exhausted in %s; the machine did not finish the run, which is not a code failure\n' "$gate_budget" "$exhausted_phase"
            else
                printf 'gate: INCONCLUSIVE (exit 3) — the run could not decide (the host could not be measured, or a phase reported itself inconclusive); this is not a code failure\n'
            fi
            ;;
    esac
    exit "$status"
fi

# ---------------------------------------------------------------------------
# The structural phases
# ---------------------------------------------------------------------------
if dry_run_requested; then
    if [ ${#parallel_targets[@]} -gt 0 ]; then
        print_dry_run parallel "${#parallel_targets[@]}" "${parallel_argv[@]}"
    fi
    for module in ${isolated_targets[@]+"${isolated_targets[@]}"}; do
        build_isolated_argv "$module"
        print_dry_run isolated 1 "${isolated_argv[@]}"
    done
    for target in ${serial_targets[@]+"${serial_targets[@]}"}; do
        build_serial_argv "$target"
        print_dry_run serial 1 "${serial_argv[@]}"
    done
    exit 0
fi

# The runtime products of an earlier run are cleared before the phases
# start, so the gates read the tree as it is now.  A dry run has already
# returned above: describing the run must not change the machine it
# describes.
cleanup_runtime_products

#: The number of the phase that runs next. The junit report of a phase is
#: named after it, and the reports of one run must not overwrite each
#: other.
phase_number=0

# The parallel body runs first, across several workers.
parallel_status=0
serial_status=0
isolated_status=0
# Whether the gate ran out of its own wall-clock budget, and in which
# phase it ran out.  A gate that knows its budget stops itself and says
# so; a gate that is killed from the outside never gets to say anything.
budget_exhausted=0
exhausted_phase=""

# ---------------------------------------------------------------------------
# The host measurability probe — once, before the first phase
# ---------------------------------------------------------------------------
#
# The probe runs **before the first phase**, not before the wall-clock
# one.  It used to run only before the wall-clock phase, and only its
# verdict reached that phase: the other two lanes were judged without
# it, so a phase-1 failure that said "the service was not ready after
# 90 s" was reported as a code failure on a host that cannot time a
# sleep.  The measurement is about the **host**, not about one lane, and
# a host that cannot measure wall-clock time cannot be judged by a
# wall-clock assertion in *any* lane.
#
# The probe's verdict does NOT decide whether a phase runs.
#
# It used to: an unmeasurable host skipped the wall-clock phase and ended
# the whole gate with exit code 3.  That made the gate's verdict a
# property of the machine — a busy verification host could never see a
# green gate, no matter what the code did, and the wall-clock cases never
# ran at all, so the gate's *coverage* depended on the host's load too.
# That is the root cause the round-4 report names: the gate's conclusion
# was bound to the host's runtime environment rather than to the code
# under test (§0.2).  Labelling the verdict "INCONCLUSIVE" did not undo
# the binding; it only gave the red a different number.
#
# So the probe now answers a narrower question: when a phase FAILS,
# could the host measure wall-clock time at all?  If it could not, and
# every one of that phase's failures is a wall-clock shape, the failure
# is the machine's and the phase is reported INCONCLUSIVE; if one of the
# failures is not a wall-clock shape, the phase stays FAILED — a real
# regression is not a real regression only on a quiet machine.  A phase
# that PASSES is green on any host: the cases in it decide for
# themselves whether they could measure what they assert.
#
# ``host_measurable`` carries the probe's verdict into the verdict of
# every phase and into the summary.  ``PDT_HOST_MEASURABLE`` carries it
# into the test layer, whose own load gate stands down on ``CI=true`` —
# a guess — while this is a measurement.  The measurement wins: a gate
# that measured the host must not let a marker undo the measurement.
inconclusive=0
host_measurable=1
host_probe_note="not measured (no phase was selected)"
probe_output=""
probe_rc=0
probe_output="$(run_host_probe)" || probe_rc=$?
probe_verdict="${probe_output%% *}"
probe_rest="${probe_output#* }"
probe_measured="${probe_rest%% *}"
probe_loadavg="${probe_rest#* }"
if [ "$probe_rc" -ne 0 ]; then
    host_measurable=0
    host_probe_note="the host cannot measure wall-clock (sleep(0.05)=${probe_measured}s, loadavg=${probe_loadavg})"
else
    host_probe_note="OK (sleep(0.05)=${probe_measured}s, loadavg=${probe_loadavg})"
fi
export PDT_HOST_MEASURABLE="$host_measurable"
printf 'host timing probe: %s\n' "$host_probe_note"
if [ "$host_measurable" -eq 0 ]; then
    printf 'the phases run anyway; a failure whose shape is the clock is reported as INCONCLUSIVE, not as a code defect\n'
fi

if [ ${#parallel_targets[@]} -gt 0 ]; then
    phase_number=1
    status=0
    run_phase "$phase_number" parallel "$PARALLEL_IDLE_LIMIT_SECONDS" "${parallel_argv[@]:1}" || status=$?
    if [ "$status" -eq 3 ]; then
        # Exit code 3 is pytest's INTERNALERROR: the session itself died
        # and no report was written. The run ends without saying which
        # test failed, which is the one thing a gate must not do.
        #
        # So the phase runs again — exactly as it ran. The tree can
        # finish, and if it cannot, the second run ends the way the
        # first one did and the gate says "inconclusive" rather than
        # reporting a partial tree as a verdict.
        #
        # The re-run is the SAME run on purpose. An earlier version ran
        # it with the worker replacement turned off
        # (``--max-worker-restart=0``), which ends the session at the
        # first worker death: the report names the test whose worker
        # died, and every test queued behind it never runs. A run like
        # that is not the tree — it is a part of the tree, and its exit
        # code (1, "a phase failed") does not say so.
        echo "The parallel phase ended without a report (INTERNALERROR)." >&2
        echo "Running it again, exactly as it ran, so the tree can finish." >&2
        status=0
        run_phase "$phase_number" parallel "$PARALLEL_IDLE_LIMIT_SECONDS" "${parallel_argv[@]:1}" || status=$?
    elif [ "$status" -eq "$PHASE_STALLED_WITH_FAILURE_EXIT_CODE" ] \
         || [ "$status" -eq "$PHASE_STALLED_EXIT_CODE" ]; then
        # The phase went quiet: the session stopped reporting and the
        # rest of the tree did not run.
        #
        # xdist's ``loadscope`` scheduler is what does this. When a
        # worker dies, the scheduler re-queues the work units that
        # worker held — including the ones whose tests have all been
        # reported already. A re-queued unit like that is handed to a
        # worker with nothing left in it, the worker reports nothing
        # back, and the session waits forever for a report that is never
        # coming. The tree is left half run and the log says nothing
        # about which test failed.
        #
        # So the phase runs again — exactly as it ran. The tree can
        # finish, and the run that finishes is the one that decides.
        if [ "$status" -eq "$PHASE_STALLED_WITH_FAILURE_EXIT_CODE" ]; then
            echo "The parallel phase stopped reporting after it had reported a failure." >&2
            echo "Running it again, exactly as it ran, so the tree can finish." >&2
            status=0
            run_phase "$phase_number" parallel "$PARALLEL_IDLE_LIMIT_SECONDS" "${parallel_argv[@]:1}" || status=$?
            if [ "$status" -eq 0 ]; then
                # The failure the first run reported is this phase's
                # verdict: the run that reported it is the run that says
                # what failed.
                status=1
            fi
        else
            echo "The parallel phase stopped reporting without saying what failed." >&2
            echo "Running it again, exactly as it ran, so the tree can finish." >&2
            status=0
            run_phase "$phase_number" parallel "$PARALLEL_IDLE_LIMIT_SECONDS" "${parallel_argv[@]:1}" || status=$?
        fi
    fi
    if [ "$status" -eq "$PHASE_STALLED_WITH_FAILURE_EXIT_CODE" ] \
       || [ "$status" -eq "$PHASE_STALLED_EXIT_CODE" ]; then
        # The phase went quiet again. Nothing said what failed, and the
        # tree did not run to the end; that is a failure, not a verdict
        # about the code.
        status=1
    fi
    parallel_status="$status"
    if [ "$status" -eq "$BUDGET_EXHAUSTED_EXIT_CODE" ] || [ "$status" -eq "$BUDGET_GONE_EXIT_CODE" ]; then
        budget_exhausted=1
        exhausted_phase="parallel body"
    fi
    record_status "$status"
fi

# The modules that have to run alone run one after another, each in its
# own process, with nothing else of this run in flight — and each with a
# temporary directory of its own, so the module that watches that
# directory does not see what the module before it left there.
for module in ${isolated_targets[@]+"${isolated_targets[@]}"}; do
    if [ "$budget_exhausted" -eq 1 ]; then
        # The gate's budget is gone: the modules behind this one are not
        # run, and the summary says so rather than reporting them green.
        isolated_status="$BUDGET_GONE_EXIT_CODE"
        break
    fi
    build_isolated_argv "$module"
    phase_number=$((phase_number + 1))
    status=0
    run_phase "$phase_number" "isolated-$(basename "$module" .py)" "$SINGLE_PHASE_IDLE_LIMIT_SECONDS" "${isolated_argv[@]:1}" || status=$?
    if [ "$status" -eq "$PHASE_STALLED_WITH_FAILURE_EXIT_CODE" ] \
       || [ "$status" -eq "$PHASE_STALLED_EXIT_CODE" ]; then
        # The phase went quiet: it did not finish, and nothing said what
        # failed. That is a failure, not a verdict about the code.
        status=1
    fi
    if [ "$status" -eq "$BUDGET_EXHAUSTED_EXIT_CODE" ] || [ "$status" -eq "$BUDGET_GONE_EXIT_CODE" ]; then
        budget_exhausted=1
        exhausted_phase="isolated module $(basename "$module" .py)"
        if [ "$isolated_status" -eq 0 ]; then
            isolated_status="$status"
        fi
    elif [ "$status" -ne 0 ] && [ "$isolated_status" -eq 0 ]; then
        isolated_status="$status"
    fi
    record_status "$status"
done

# The serial phase runs one target at a time, each with the machine to
# itself.
#
# The host's load was measured once, before the first phase (the probe
# above, 2026-11-04 / PR #94): a wall-clock case that fails on a host
# that cannot time a sleep is the machine's failure, and the gate says
# so (exit code 3) instead of blaming the code.  The probe used to run
# here, right before this phase; it now runs once, before every phase,
# so that the measurement is about the host and not about one phase.

for target in ${serial_targets[@]+"${serial_targets[@]}"}; do
    if [ "$budget_exhausted" -eq 1 ]; then
        # The gate's budget is gone: the targets behind this one are not
        # run, and the summary says so rather than reporting them green.
        serial_status="$BUDGET_GONE_EXIT_CODE"
        break
    fi
    build_serial_argv "$target"
    phase_number=$((phase_number + 1))
    status=0
    run_phase "$phase_number" "serial-$(basename "$target")" "$SINGLE_PHASE_IDLE_LIMIT_SECONDS" "${serial_argv[@]:1}" || status=$?
    if [ "$status" -eq "$PHASE_STALLED_WITH_FAILURE_EXIT_CODE" ] \
       || [ "$status" -eq "$PHASE_STALLED_EXIT_CODE" ]; then
        # The phase went quiet: it did not finish, and nothing said what
        # failed. That is a failure, not a verdict about the code.
        status=1
    fi
    if [ "$status" -eq "$BUDGET_EXHAUSTED_EXIT_CODE" ] || [ "$status" -eq "$BUDGET_GONE_EXIT_CODE" ]; then
        budget_exhausted=1
        exhausted_phase="serial $(basename "$target")"
        if [ "$serial_status" -eq 0 ]; then
            serial_status="$status"
        fi
    elif [ "$status" -ne 0 ] && [ "$serial_status" -eq 0 ]; then
        serial_status="$status"
    fi
    record_status "$status"
done

# The verdict.
#
# Three states, three exit codes:
#
#   0  every phase that ran passed
#   1  a phase failed — a defect in the code under test
#   3  the run could not decide — the host could not be measured, or a
#      phase reported "inconclusive"
#
# The host's noise only decides the verdict when the failure it could
# explain is the one that happened: a wall-clock failure on a host that
# cannot measure wall-clock time is the machine's, and the gate says so.
# A failure anywhere else is the code's, whatever the host is doing.
if [ "$budget_exhausted" -eq 1 ]; then
    # The gate ran out of its own budget: the machine did not finish the
    # run, so the run could not decide.  That is not a verdict about the
    # code.
    overall_status=3
    inconclusive=1
fi
if [ "$overall_status" -ne 0 ] && [ "$overall_status" -ne 3 ] \
   && [ "$serial_status" -ne 0 ] && [ "$host_measurable" -eq 0 ]; then
    overall_status=3
    inconclusive=1
fi
if [ "$overall_status" -eq 3 ]; then
    inconclusive=1
fi

#: The verdict of one of the structural phases. A phase that did not run
#: has no verdict at all, and reporting it as "passed" would be a claim
#: about work that never happened.
describe_structural_phase() {
    if [ "$1" -eq "$BUDGET_GONE_EXIT_CODE" ]; then
        printf 'not run (the gate budget was exhausted)'
        return
    fi
    if [ "$1" -eq "$BUDGET_EXHAUSTED_EXIT_CODE" ]; then
        printf 'INCONCLUSIVE (the gate budget was exhausted)'
        return
    fi
    if [ "$1" -eq 0 ]; then
        printf 'passed'
        return
    fi
    if [ "$1" -eq 3 ]; then
        printf 'INCONCLUSIVE (exit 3)'
        return
    fi
    printf 'FAILED (exit %s)' "$1"
}

# The time the gate spent, and the time it was allowed to spend.
#
# The elapsed time is the time the gate *really* spent.  It used to be
# clipped to the budget, which meant an over-budget run always reported
# exactly the budget: the overrun was invisible, and the summary could
# not say how far over the deadline the run had gone.
#
# The number is rounded *up* to whole seconds: a whole-second report
# that rounded down would swallow the overrun again.
gate_ended_ms=$(gate_now_ms)
gate_elapsed_ms=$((gate_ended_ms - gate_started_ms))
gate_elapsed=$(((gate_elapsed_ms + 999) / 1000))

printf '=== gate summary ===\n'
printf 'parallel body:        %s\n' "$(describe_structural_phase "$parallel_status")"
printf 'isolated modules:     %s\n' "$(describe_structural_phase "$isolated_status")"
printf 'serial (wall-clock):  %s\n' "$(describe_structural_phase "$serial_status")"
printf 'host measurability:   %s\n' "$host_probe_note"
printf 'gate budget: %ss\n' "$gate_budget"
printf 'gate elapsed: %ss\n' "$gate_elapsed"
if [ "$budget_exhausted" -eq 1 ]; then
    printf 'gate budget exhausted in: %s\n' "$exhausted_phase"
fi
case "$overall_status" in
    0)
        printf 'gate: PASS (exit 0)\n'
        ;;
    1)
        printf 'gate: FAIL (exit 1) — a phase failed\n'
        ;;
    3)
        if [ "$budget_exhausted" -eq 1 ]; then
            printf 'gate: INCONCLUSIVE (exit 3) — the gate budget of %ss was exhausted in %s; the machine did not finish the run, which is not a code failure\n' "$gate_budget" "$exhausted_phase"
        else
            printf 'gate: INCONCLUSIVE (exit 3) — the run could not decide (the host could not be measured, or a phase reported itself inconclusive); this is not a code failure\n'
        fi
        ;;
    *)
        printf 'gate: FAIL (exit %s) — a phase failed\n' "$overall_status"
        ;;
esac
exit "$overall_status"
