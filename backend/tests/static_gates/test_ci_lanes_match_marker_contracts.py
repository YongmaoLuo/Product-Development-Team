"""CI lane selection must match the marker contracts the repository declares.

Why this gate exists
--------------------
The markers in ``backend/pytest.ini`` are the repo's statement about *where*
each class of test runs, and the workflow's ``-m`` expressions are what
actually decides it. Nothing tied the two together, and they had drifted in
both directions at once:

* ``perf`` was documented as serial-lane-only — the marker text claimed the
  addopts excluded it, which they never did — so the startup-latency
  benchmarks were collected by the default unit shard and asserted a
  millisecond-scale difference on a shared runner.
* ``test_agent_execute_task_first5.py`` spawns ``pytest`` as a subprocess
  for every test it contains, which is the ``integration`` marker's
  definition, but carried no marker — so the default shard collected it
  too, under a 60-second per-test ceiling it cannot meet.

Neither mistake was visible from any single file. Both made the workflow's
non-lint jobs unreliable, and the second one killed the shard at ~9% before
it ever reached ``static_gates`` — which is how a much larger defect (the
tree gates scanning nothing under CI's working directory; see ENTRY-030)
stayed unnamed.

What this pins
--------------
1. **The default lanes exclude the markers they are documented not to
   run.** ``unit-tests`` and ``unit-staircase`` must exclude ``perf``
   alongside ``e2e`` and ``integration``.
2. **The exclusions have a home.** The serial lane must collect ``perf``;
   excluding a marker from every lane would be a different way of making
   the same tests never run.
3. **A test that spawns subprocesses says so.** The nested-pytest file
   must declare the ``integration`` marker, so its timeout comes from the
   integration lane's budget rather than the unit shard's.

Scope, stated honestly: this reads the workflow's ``-m`` strings and the
marker declarations in source. It does not execute the workflow, and it
cannot tell whether a *value* of a timeout is generous enough — only that
the selection matches the contract. A green run means "the lanes agree with
what the repo says about itself", not "CI passes".
"""

from __future__ import annotations

import ast
import re
from pathlib import Path

import pytest
import yaml

_REPO_ROOT = Path(__file__).resolve().parents[3]
_WORKFLOW = _REPO_ROOT / ".github" / "workflows" / "ci.yml"

#: Jobs whose selection this gate owns. ``None`` means "no contract
#: declared here" and is asserted against explicitly, so a job that quietly
#: loses its ``-m`` expression fails rather than passing vacuously.
_MARKER_RE = re.compile(r'-m\s+"([^"]+)"')

#: The set of markers the default lanes must not collect, per the marker
#: documentation in ``backend/pytest.ini``.
#:
#: ``time_sensitive`` is here for the same reason as the other three, and the
#: reason it was missing is worth recording. Every time-sensitive test that
#: exists today happens to live in ``tests/e2e/`` or
#: ``tests/integration/``, so ``not e2e and not integration`` already keeps
#: them off the default lanes — by accident, not by contract. The ``root``
#: lane scans ``tests/`` minus an ignore list, so any new top-level
#: directory is swept in, and a test carrying only
#: ``@pytest.mark.time_sensitive`` would land in a 900-second-watched PR
#: lane whose per-test budget is 120s. That lane's own budget is 1800s,
#: and it is the only one that runs with the machine to itself — which is
#: the entire point of the marker. Sharing CPU with a parallel shard makes
#: the wall-clock bound it asserts unmeasurable.
#:
#: So the exclusion is stated where the gate can enforce it. Marking a
#: test ``time_sensitive`` now makes this gate demand the exclusion, and
#: the author discovers at PR time that the test needs the serial lane.
_DEFAULT_LANE_EXCLUSIONS = ("e2e", "integration", "time_sensitive", "perf")


def _run_blocks(job: dict) -> list[str]:
    return [
        step["run"]
        for step in job.get("steps", [])
        if isinstance(step.get("run"), str)
    ]


def _marker_expression(job_name: str) -> str:
    """The ``-m "..."`` expression of the pytest step in *job_name*.

    Raises rather than returning ``""``: a job that stopped passing ``-m``
    is exactly the regression this gate exists to catch, and an empty
    string would satisfy every "must not contain X" assertion below.
    """
    workflow = yaml.safe_load(_WORKFLOW.read_text(encoding="utf-8"))
    job = workflow["jobs"].get(job_name)
    assert job is not None, (
        f"ci.yml has no job named {job_name!r}. If it was renamed, rename it "
        f"here too — a gate that looks for a job that no longer exists "
        f"checks nothing."
    )

    expressions = [
        match.group(1)
        for block in _run_blocks(job)
        for match in _MARKER_RE.finditer(block)
    ]
    assert expressions, (
        f"job {job_name!r} has no `-m \"...\"` marker expression in any of "
        f"its run steps. This gate owns that expression; losing it would "
        f"make every assertion here vacuous."
    )
    assert len(expressions) == 1, (
        f"job {job_name!r} has {len(expressions)} marker expressions "
        f"({expressions}); this gate reads exactly one, and silently "
        f"picking the first would check the wrong lane."
    )
    return expressions[0]


# ---------------------------------------------------------------------------
# The default lanes must not collect what they are documented not to
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("job_name", ["unit-tests", "unit-staircase"])
@pytest.mark.parametrize("marker", _DEFAULT_LANE_EXCLUSIONS)
def test_default_lane_excludes_the_marker(job_name: str, marker: str) -> None:
    """A default lane must carry ``not <marker>`` for each documented marker."""
    expression = _marker_expression(job_name)
    assert f"not {marker}" in expression, (
        f"the {job_name} lane runs with `-m \"{expression}\"`, which does not "
        f"exclude `{marker}`. Markers the repo documents as belonging to "
        f"another lane must be excluded here, or those tests run in a lane "
        f"whose timeout budget does not fit them."
    )


def test_the_serial_lane_collects_perf() -> None:
    """Excluding ``perf`` everywhere would mean it never runs at all.

    The complement of the assertion above, and the reason it is safe to add
    the exclusion: ``perf`` has a lane. Its budget (``--timeout=1800``) is
    the only one in this workflow that fits a benchmark asserting on
    millisecond-scale timing.

    The job is keyed ``existing-test`` while displaying as "Time-sensitive
    + perf (main release)" — the key names neither the lane nor the marker, which
    is why this reads the key deliberately rather than guessing from the
    display name. ``_marker_expression`` fails loudly if the key disappears.
    """
    expression = _marker_expression("existing-test")
    assert "perf" in expression, (
        f"the serial lane runs with `-m \"{expression}\"`, which does not "
        f"collect `perf`. The default lanes exclude it (see the test above), "
        f"so with neither collecting it the benchmarks would run nowhere."
    )


# ---------------------------------------------------------------------------
# A test that drives subprocesses must declare that it does
# ---------------------------------------------------------------------------


#: Files that spawn ``pytest`` (or another interpreter) themselves, and the
#: budget their behaviour needs. Each must carry the ``integration`` marker,
#: because the unit lanes' expression excludes it and their per-test ceiling
#: does not fit a cold interpreter start plus a backend import.
#:
#: ``test_credentials_fd_isolation.py`` builds a three-level relay of real
#: child processes to prove the secret reaches a process that did not open
#: the descriptor, so it belongs here for the same reason as the entry
#: above. Unregistered it would still be COLLECTED — the default lanes'
#: ``-m`` does not filter a file out, only the tests inside it — and would
#: run under a 60s per-test ceiling a chain of cold interpreter starts
#: cannot meet.
_SUBPROCESS_DRIVERS = (
    "backend/tests/integration/test_agent_execute_task_first5.py",
    "backend/tests/integration/test_credentials_fd_isolation.py",
)


@pytest.mark.parametrize("rel_path", _SUBPROCESS_DRIVERS)
def test_a_nested_pytest_driver_declares_integration(rel_path: str) -> None:
    text = (_REPO_ROOT / rel_path).read_text(encoding="utf-8")
    assert "pytest.mark.integration" in text, (
        f"{rel_path} drives pytest as a subprocess but does not declare the "
        f"`integration` marker. Unmarked, the unit lanes collect it "
        f"(`-m \"not e2e and not integration and not perf\"` does not filter "
        f"it out) and run it under a ceiling a nested interpreter start "
        f"cannot meet on a hosted runner — which is how it was killed "
        f"mid-`subprocess.run` on the first complete CI run."
    )


def test_the_driver_list_is_not_empty() -> None:
    """The parametrised test above must have cases to check."""
    assert _SUBPROCESS_DRIVERS, (
        "no nested-pytest drivers declared — the check above would pass "
        "vacuously"
    )


# ---------------------------------------------------------------------------
# A lane that runs pytest must bound it itself, and the bound must leave
# evidence behind
# ---------------------------------------------------------------------------

#: Lanes that start pytest. Every one of them needs its own deadline, and
#: every one of them must be able to end its own step — see
#: ``test_the_watchdog_does_not_hold_the_step_open`` for what "end its own
#: step" has to mean.
_BOUNDED_LANES = ("unit-tests", "unit-staircase")

_WATCHDOG_RE = re.compile(r"WATCHDOG_SECONDS=(\d+)")


def _shell_code(run: str) -> str:
    """``run`` with its comment lines dropped.

    Every check below is about what the step *does*, and a ``run`` block is
    mostly prose: this step's own comment explains the ``tail -f`` it no
    longer runs. Grepping the raw text therefore matches the explanation,
    not the code — which is how the previous version of this file came to
    believe a lane still ran pytest under ``setsid`` on the strength of a
    sentence mentioning ``setsid``.

    A ``#`` at the start of a shell line starts a comment, and none of the
    commands here quote one, so this is a safe approximation rather than a
    shell parser.
    """
    return "\n".join(
        line for line in run.split("\n") if not line.lstrip().startswith("#")
    )


def _pytest_steps(job_name: str) -> list[dict]:
    """The steps in ``job_name`` that actually launch pytest.

    Matched on the budget, not on ``setsid``. The old helper grepped for
    ``setsid``, which is a mechanism rather than an invariant, and it went
    on matching after the mechanism was gone — a comment mentioning
    ``setsid`` was enough to keep a lane in this list, so the gates below
    spent a run reading a step that no longer ran pytest.
    """
    workflow = yaml.safe_load(_WORKFLOW.read_text(encoding="utf-8"))
    job = workflow["jobs"].get(job_name)
    assert job is not None, f"ci.yml has no job named {job_name!r}"
    return [
        step
        for step in job.get("steps", [])
        if _WATCHDOG_RE.search(step.get("run") or "")
    ]


@pytest.mark.parametrize("job_name", _BOUNDED_LANES)
def test_a_lane_that_runs_pytest_bounds_it_itself(job_name: str) -> None:
    """A declared ``timeout-minutes`` is not a ceiling you can rely on.

    That is the whole reason the budget exists, and it is not a theory: on
    run 36544551232 the unit shard's pytest step sat ``in_progress`` for
    44 minutes with ``timeout-minutes: 20`` declared, the post-steps
    stayed ``pending``, and GitHub reaped the job at exactly 45m00s having
    uploaded nothing. Nine ``unit-00``/``root-4`` runs since share that
    signature, and the missing log is the part that mattered — a shard
    that dies without a log names no culprit, which is why locating this
    cost ten hours instead of one run.

    So the invariant is two-sided, and both halves are load-bearing:

      * a lane that runs pytest must declare a budget at all, and
      * the budget must fire BEFORE the step's and the job's ceilings, or
        it can never win the race it exists to win — and a step that dies
        on the runner's own ceiling never reaches its ``if: always()``
        upload.

    Scope, stated honestly: this reads the workflow. It cannot verify that
    a budget is *long enough* for the shard, only that one exists and is
    the smallest of the three numbers that would otherwise fight.
    """
    steps = _pytest_steps(job_name)
    assert steps, (
        f"{job_name!r} has no step that runs pytest under a "
        f"`WATCHDOG_SECONDS=` budget. `timeout-minutes` is enforced by the "
        f"runner, and a runner that has stopped reporting can neither "
        f"enforce one nor upload the log — so without this the step hangs "
        f"until GitHub reaps the job, taking the evidence with it."
    )

    workflow = yaml.safe_load(_WORKFLOW.read_text(encoding="utf-8"))
    job_ceiling_min = workflow["jobs"][job_name].get("timeout-minutes")

    for step in steps:
        run = step["run"]
        match = _WATCHDOG_RE.search(run)
        assert match, (
            f"the {job_name!r} step {step.get('name')!r} declares "
            f"WATCHDOG_SECONDS but never reads it into the `timeout` "
            f"command, so the budget is a comment."
        )
        budget_s = int(match.group(1))

        step_ceiling_min = step.get("timeout-minutes")
        assert step_ceiling_min is not None, (
            f"the {job_name!r} step {step.get('name')!r} has a budget but "
            f"no `timeout-minutes`; the budget's whole job is to beat it"
        )
        assert budget_s < step_ceiling_min * 60, (
            f"the {job_name!r} budget fires at {budget_s}s but the step "
            f"ceiling is {step_ceiling_min}m ({step_ceiling_min * 60}s). The "
            f"budget must be the smaller of the two, or the step dies "
            f"first and the `if: always()` upload never runs — which is the "
            f"exact defect it was added to fix."
        )
        if isinstance(job_ceiling_min, int):
            assert budget_s < job_ceiling_min * 60, (
                f"the {job_name!r} budget fires at {budget_s}s but the "
                f"JOB ceiling is {job_ceiling_min}m "
                f"({job_ceiling_min * 60}s). Same reason, one level up: a "
                f"job cancelled at its ceiling uploads nothing at all."
            )


@pytest.mark.parametrize("job_name", _BOUNDED_LANES)
def test_the_watchdog_photographs_the_shard_before_it_kills(job_name: str) -> None:
    """The deadline is only half the instrument; the dump is the other half.

    Killing a wedged shard makes it *finish*, which makes its log upload —
    but a log ends at the last test that STARTED, and the interesting
    question is always one level deeper. ``pytest-timeout``'s thread
    method cannot answer it: it raises into the main thread through
    ``PyThreadState_SetAsyncExc``, delivered only at a bytecode boundary,
    so a test parked in ``waitpid``/``select`` never sees it and produces
    no traceback at all. That is the failure this gate exists for: the
    shards that wedged for ten hours had no ``--timeout`` traceback to
    read and no dump either, so nothing in the repo said where they were.

    ``ci_process_guard`` arms ``faulthandler`` on SIGUSR1 for exactly
    that, so the budget must ask before it kills. Three details are
    load-bearing and all three were settled by running the thing:

    * **The sink is a file, not stderr.** pytest's default ``fd``-level
      capture replaces fd 2 while a test runs, so a dump written to
      stderr is discarded at the moment the shard is killed.
    * **SIGUSR1 reaches pytest ALONE.** ``timeout --foreground`` signals
      the direct child; without it the signal goes to the process GROUP,
      a leaked descendant has no SIGUSR1 handler, so it dies on the spot
      and takes the EOF pytest is blocked on with it — the shard finishes
      and the dump is never written. The thing being photographed has to
      outlive the photograph.
    * **The kill is delayed, not immediate.** ``--kill-after`` is what
      gives the handler time to walk the C stacks; a ``SIGKILL`` at the
      same instant as the request races it and usually wins.

    Scope, stated honestly: this reads the workflow and checks the
    conventions agree with the plugin. It cannot prove a dump will be
    produced on a given hang, only that every part is wired to the same
    channel.
    """
    workflow = yaml.safe_load(_WORKFLOW.read_text(encoding="utf-8"))
    job = workflow["jobs"][job_name]

    for step in _pytest_steps(job_name):
        run = step["run"]
        assert "--signal=USR1" in run, (
            f"the {job_name!r} budget kills the shard without first asking "
            f"for a stack dump. Use `timeout --signal=USR1`, or the next "
            f"wedge buys another 45 minutes and another log that says only "
            f"which test started."
        )
        assert "--foreground" in run, (
            f"the {job_name!r} budget signals the whole process GROUP. An "
            f"unhandled SIGUSR1 terminates its target, so this kills the "
            f"child the shard is blocked on, unblocks the test being "
            f"photographed, and loses the dump. Add `--foreground`."
        )
        assert re.search(r"--kill-after=\d+", run), (
            f"the {job_name!r} budget asks for the dump and kills in the "
            f"same instant, so SIGKILL races the handler and usually wins. "
            f"Add `--kill-after=<n>s`."
        )
        env = step.get("env") or {}
        assert "CI_STACK_DUMP_PATH" in env, (
            f"the {job_name!r} step does not tell the plugin where to write "
            f"the dump, so the artifact below cannot name it."
        )

    # ...and the file the plugin writes is the file the upload collects.
    uploads = [
        step
        for step in job.get("steps", [])
        if "pytest-stack-dump" in str(step.get("with", {}).get("path", ""))
    ]
    assert uploads, (
        f"no upload step in {job_name!r} collects the stack dump, so a dump "
        f"would be written into the workspace and thrown away with the "
        f"runner — the same 'no evidence' outcome the watchdog exists to end."
    )


@pytest.mark.parametrize("job_name", _BOUNDED_LANES)
def test_the_watchdog_does_not_hold_the_step_open(job_name: str) -> None:
    """Nothing this step starts may outlive it holding the runner's pipe.

    The wedge is a pipe that never reaches EOF. ``pytest ... | tee log``
    is the textbook version: ``tee`` returns on EOF, so a descendant that
    inherited the write end and outlived pytest keeps the step open, the
    post-steps stay ``pending``, and GitHub reaps the job having recorded
    nothing. The step that caused it here was one layer worse —
    ``setsid pytest &`` plus ``tail -f --pid`` plus a backgrounded watchdog
    plus ``wait``, four independent ways for the *step's own shell* to fail
    to return, which is what actually happened nine times.

    So the shape is pinned rather than the wording: pytest in the
    FOREGROUND under ``timeout`` (an ordinary child of the step's shell,
    so the shell always returns), its output to a FILE (a descendant
    inherits a file, not the runner's pipe, so there is nothing for it to
    hold), and no helper left in the background.

    Pinned rather than commented because the failure is invisible in every
    run where the budget does *not* fire: the stray process only matters on
    the path that already went wrong, which is exactly the path nobody
    exercises before shipping.
    """
    for step in _pytest_steps(job_name):
        run = _shell_code(step["run"])
        for forbidden, why in (
            (r"\|\s*tee\b", "pytest's output is piped into `tee`"),
            # `tail -f`, `tail -F`, and the `tail -n +1 -f` spelling the
            # old step used all follow a file forever; a bare `tail -n 40`
            # (which this step also does, to show the log) does not.
            (r"\btail\b[^\n]*\s-[fF]\b",
             "a `tail -f` outlives the file it is following and holds the "
             "step open"),
            (r"^\s*wait\s+\$",
             "a bare `wait` blocks the step's shell on a process the runner "
             "may not reap"),
            (r"\bsetsid\b[^\n]*-m\s+pytest",
             "pytest is detached into its own session, out of the tree the "
             "runner knows how to time out"),
        ):
            assert not re.search(forbidden, run, re.MULTILINE), (
                f"the {job_name!r} pytest step {why}. That is the shape that "
                f"made the shard unreapable and its log unrecoverable — a "
                f"step that does not end never reaches its `if: always()` "
                f"upload, so the one artifact that could name the culprit is "
                f"the first thing lost."
            )
        assert re.search(
            r">\s*pytest-\$\{\{\s*matrix\.shard\s*\}\}\.log", run
        ), (
            f"the {job_name!r} pytest step does not redirect pytest to a "
            f"file, so its output goes to the runner's pipe and any "
            f"surviving descendant can hold that pipe open."
        )
        assert re.search(r"<\s*/dev/null", run), (
            f"the {job_name!r} pytest step leaves stdin attached to the "
            f"runner's pipe. A child that reads stdin then blocks the step "
            f"for as long as the runner is willing to wait."
        )


def test_an_upload_of_a_hidden_file_opts_in_to_hidden_files() -> None:
    """A dot-prefixed artifact path is silently skipped by upload-artifact.

    ``actions/upload-artifact`` v4.4 added ``include-hidden-files`` and
    defaulted it to **false**: a path segment beginning with ``.`` never
    matches, and the step reports ``No files were found`` — which reads as
    "the run produced nothing" rather than "the glob excluded it".

    That is not hypothetical here. ``COVERAGE_FILE`` is conventionally
    dot-prefixed, so ``backend/.coverage.<shard>`` was excluded from every
    shard's coverage upload while the file sat on disk at 237 KB. No shard
    ever produced a ``coverage-data-*`` artifact, and the coverage gate —
    which had never once run to completion, because two shards always
    wedged the lane first — could only report ``No data to combine``,
    naming neither a shard nor a cause. The sibling ``pytest-*.log`` upload
    one step earlier is not hidden, which is precisely why it always
    worked and made this look like coverage itself was broken.

    Pinned over every upload step rather than the one that was broken: the
    trap is a property of the file name, so the next step that uploads a
    dotfile hits it too.
    """
    workflow = yaml.safe_load(_WORKFLOW.read_text(encoding="utf-8"))

    offenders: list[str] = []
    checked = 0
    for job_name, job in workflow["jobs"].items():
        for step in job.get("steps", []):
            if "upload-artifact" not in str(step.get("uses", "")):
                continue
            with_ = step.get("with") or {}
            path = str(with_.get("path", ""))
            # Split on whitespace (several paths may be listed) and then
            # on `/`, because the hidden segment is a *component*:
            # `backend/.coverage.unit-00` hides behind a directory. Only
            # literal components count — a `*` or `**` component matches
            # hidden entries only if the pattern says so.
            segments = [
                seg
                for token in path.replace("\n", " ").split()
                for seg in token.split("/")
                if seg.startswith(".") and seg not in (".", "..")
            ]
            if not segments:
                continue
            checked += 1
            if with_.get("include-hidden-files") is not True:
                offenders.append(
                    f"{job_name} / {step.get('name')!r}: path {path!r} names "
                    f"hidden segment(s) {segments} but does not set "
                    f"`include-hidden-files: true`"
                )

    assert checked, (
        "no upload step in ci.yml names a hidden file, so this gate would "
        "pass vacuously — the coverage upload it was written for is the "
        "one that has to keep existing"
    )
    assert not offenders, (
        "these uploads name a dot-prefixed path without opting into hidden "
        "files, so upload-artifact will skip them and report 'No files were "
        "found':\n  " + "\n  ".join(offenders)
    )



# ---------------------------------------------------------------------------
# The I/O-heavy lanes must work around the known runner bug
# ---------------------------------------------------------------------------

#: Mitigation for actions/runner-images#13770: the Ubuntu 24.04 image ships
#: a ``read_ahead_kb`` that thrashes the page cache on I/O-heavy jobs.
_RUNNER_BUG_MITIGATION = "read_ahead_kb"


@pytest.mark.parametrize("job_name", _BOUNDED_LANES)
def test_a_heavy_lane_mitigates_the_known_runner_bug(job_name: str) -> None:
    """The lanes that die must carry the workaround the nightly already has.

    Diagnosed from run 36549676307. This shard's pytest step sat
    ``in_progress`` past **both** its own ``timeout-minutes: 20`` and the
    watchdog's 15-minute budget, while ``misc`` — a different, smaller VM on
    the same run — passed in 99s. Two independent ceilings failing together
    is not a slow test; it is a runner that has stopped reporting.

    That also means no in-workflow budget can be the remedy: every ceiling in
    the file is enforced by a process *on the runner*, so a runner that can
    no longer report can neither enforce one nor upload the log. Not
    triggering the bug is the only defence, and the mitigation for exactly
    this bug has been sitting on the nightly job since it was first seen —
    just not on the shards that hit it.

    Two properties, both of which the nightly's copy lacks:

    * it runs **before** the pytest step, or it mitigates nothing, and
    * it reports what it touched and warns when the globs match no device. A
      mitigation that silently no-ops is indistinguishable from one that was
      deleted, and the device names on the runner image have changed before.

    Scope, stated honestly: this reads the workflow. It can confirm the
    mitigation is present, correctly ordered and self-reporting; it cannot
    confirm the kernel accepted the write.
    """
    workflow = yaml.safe_load(_WORKFLOW.read_text(encoding="utf-8"))
    steps = workflow["jobs"][job_name]["steps"]

    mitigating = [
        i
        for i, step in enumerate(steps)
        if _RUNNER_BUG_MITIGATION in (step.get("run") or "")
    ]
    assert mitigating, (
        f"{job_name!r} has no `{_RUNNER_BUG_MITIGATION}` step. This lane runs "
        f"pytest with --cov over thousands of test modules; without the "
        f"runner-images#13770 workaround its VM can stop reporting, and then "
        f"no timeout, watchdog or upload in this file can fire — which is "
        f"exactly the 45-minute reap with no evidence."
    )

    detaching = [
        i
        for i, step in enumerate(steps)
        if "setsid" in (step.get("run") or "")
    ]
    assert detaching, f"{job_name!r} no longer starts pytest under setsid"
    assert min(mitigating) < min(detaching), (
        f"in {job_name!r} the `{_RUNNER_BUG_MITIGATION}` step comes after the "
        f"pytest step, so the shard has already done its I/O by the time the "
        f"mitigation applies"
    )

    body = steps[min(mitigating)]["run"]
    assert "::warning::" in body, (
        f"the {job_name!r} mitigation cannot say that it did nothing. The "
        f"globs are matched against runner-image device names, so a stale "
        f"glob list turns the whole step into a silent no-op — and silence "
        f"reads as 'mitigated'."
    )


# ---------------------------------------------------------------------------
# The bisect harness must be the same shape as what it bisects
# ---------------------------------------------------------------------------

#: pytest flags that change *how* a shard runs rather than what it selects.
#: ``--cov`` is the one that matters: it instruments every module under
#: ``backend/`` at collection time, which is the I/O-heavy step.
_SHAPE_FLAGS = ("--cov=.", "-p ci_process_guard", "--tb=short")


@pytest.mark.parametrize("flag", _SHAPE_FLAGS)
def test_the_bisect_lane_runs_the_shape_it_bisects(flag: str) -> None:
    """``unit-staircase`` must invoke pytest like ``unit-tests`` does.

    The staircase exists to bisect a shard that wedges. It ran **without**
    ``--cov=.`` — on the stated grounds that ``coverage-gate`` does not run
    on a dispatch — and that made it a reproduction of something other than
    the thing under investigation. Four bisect rounds came back entirely
    green, controls included, on a wedge that had failed five consecutive
    push runs:

    ==========================  ===============  ===================
    lane                        shape             result
    ==========================  ===============  ===================
    ``Staircase (u00-full)``    no ``--cov=.``    20s, 273 passed
    ``Unit tests (unit-00)``    ``--cov=.``       reaped at 45m00s
    ==========================  ===============  ===================

    Same 24 files, same 273 tests. The harness cannot find a bug that only
    the heavier shape has, and it reports "all green" — the single most
    expensive answer a bisect tool can give.

    The coverage *gate* is genuinely irrelevant here and stays off; only
    the flag that shapes collection is pinned. The two lanes differ in
    their watchdog budget and step ceiling on purpose (the staircase's is
    longer, because a bisect round is expected to be the thing that
    wedges), and those are covered by the test above.
    """
    workflow = yaml.safe_load(_WORKFLOW.read_text(encoding="utf-8"))
    missing = [
        job
        for job in _BOUNDED_LANES
        if not any(
            flag in (step.get("run") or "")
            for step in workflow["jobs"][job].get("steps", [])
            if "setsid" in (step.get("run") or "")
        )
    ]
    assert not missing, (
        f"{', '.join(missing)} no longer passes {flag!r} to pytest, so the "
        f"bisect harness runs a different shape than the shard it bisects"
    )


# ---------------------------------------------------------------------------
# The layers that must run before a merge, not after one
# ---------------------------------------------------------------------------

#: Jobs that gate a merge, and therefore have to run on ``pull_request``.
#:
#: Both of these were main-only until 2026-10-02, on the reading that a
#: merge is where the slow layers belong. Measured, that reading was
#: wrong — but the measurement has since expired, so the reason is
#: recorded here in its CURRENT form.
#:
#: On 2026-10-03 the e2e lane was 17 tests in 28 seconds and the
#: time-sensitive lane was 30 in 32, so the layers were cheap enough to
#: gate the merge. The e2e lane then grew by selection: it picks its
#: cases by MARKER over the whole tree, so every new file marked
#: ``e2e`` joined it. Measured again on run 48218966324 it was **342
#: tests in 17m18s** (301 passed, 40 skipped, 18888 deselected, 1
#: xfailed) — and it sat in the merge gate's ``needs``, so every pull
#: request paid ~18 minutes for it.
#:
#: So the e2e layer is split (2026-12-09): the PR gate runs a four-file
#: SMOKE SUBSET (17 tests, ~28 seconds — the number above, still true
#: of the four files) and the full layer runs in the ``nightly-e2e``
#: job, off the pull-request path. The e2e lane stays on
#: ``pull_request`` — it is a merge gate, and a gate that only reports
#: after the merge is a report, not a gate — it simply got cheaper.
#:
#: ``e2e-keychain`` joined for the same reason and one more: it is the
#: only lane that runs where a keychain exists, so every assertion that
#: could catch a defective credential read lives in it and nowhere else.
#: Listed rather than derived, because the list is the thing a future edit
#: has to update — a job that is not named here is a job whose trigger
#: nobody re-checks. ``test_keychain_macos_job_is_a_merge_gate.py`` is
#: the gate that notices when one drops out.
_MERGE_GATING_JOBS = ("e2e-on-demand", "existing-test", "e2e-keychain")


@pytest.mark.parametrize("job_name", _MERGE_GATING_JOBS)
def test_a_merge_gating_layer_also_runs_on_pull_request(job_name: str) -> None:
    """A layer that gates the merge must run on the PR, not on main.

    Reading the ``if`` rather than trusting the job's placement: the
    failure this catches is a job that sits in the main-release section
    and looks like a gate, so nothing in the file announces that it will
    not actually block anything.
    """
    workflow = yaml.safe_load(_WORKFLOW.read_text(encoding="utf-8"))
    condition = str(workflow["jobs"][job_name].get("if", ""))
    assert "pull_request" in condition, (
        f"the {job_name} layer is gated on {condition!r}, which excludes "
        f"pull_request. It is a merge gate: a failure in it must block the "
        f"merge, and a failure discovered on main instead is a revert."
    )


def test_the_time_sensitive_lane_is_chained_after_the_shards() -> None:
    """The time-sensitive lane must not run beside the unit shards.

    Every test in it asserts on wall-clock time. GitHub gives a runner to
    each job that has nothing else pending, so a job with no ``needs``
    starts immediately and runs alongside the three unit shards — and the
    parallelism contract it is there to check gets measured against
    scheduler contention instead of against the code.

    Chaining after ``unit-tests`` costs wall clock, and is the only thing
    that makes the measurement mean anything.
    """
    workflow = yaml.safe_load(_WORKFLOW.read_text(encoding="utf-8"))
    needs = workflow["jobs"]["existing-test"].get("needs")
    if isinstance(needs, str):
        needs = [needs]
    assert "unit-tests" in (needs or []), (
        f"existing-test has needs={needs!r}. Without unit-tests in the "
        f"chain this job starts alongside the shards, and its wall-clock "
        f"assertions measure contention rather than the code under test."
    )


def test_the_pr_e2e_lane_excludes_the_time_sensitive_tests() -> None:
    """The e2e lane and the serial lane must not both collect the same test.

    ``tests/e2e/`` holds a set of wall-clock tests alongside the ones that
    just walk the pipeline. Both are marked ``e2e``, so ``-m "e2e"`` would
    collect the wall-clock ones here too — on a job that runs beside the
    shards, which is exactly the situation the serial lane exists to avoid.
    The exclusion is what keeps the two lanes disjoint.

    The counts are deliberately not in this docstring: they move with every
    file added to ``tests/e2e/``, and a number that goes stale is a number
    a reader stops believing. What is pinned is the EXPRESSION, which is
    the part a refactor can change silently.
    """
    expression = _marker_expression("e2e-on-demand")
    assert "e2e" in expression and "not time_sensitive" in expression, (
        f"the e2e lane runs with `-m \"{expression}\"`. It needs to collect "
        f"`e2e` and exclude `time_sensitive`: the wall-clock tests that "
        f"live in tests/e2e/ belong to the serial lane, which has the "
        f"runner to itself."
    )


def test_the_merge_gating_list_is_not_empty() -> None:
    assert _MERGE_GATING_JOBS, (
        "no merge-gating jobs declared — the checks above would pass "
        "vacuously"
    )


# ---------------------------------------------------------------------------
# Every file marked ``e2e`` must still be run by somebody
# ---------------------------------------------------------------------------
#
# Why this gate exists
# --------------------
# On 2026-12-09 the e2e layer was split: the pull-request lane
# (``e2e-on-demand``) went down to a four-file SMOKE SUBSET, and the full
# layer moved to a new nightly job (``nightly-e2e``).
#
# A split like that has a failure mode that no other gate in this file
# could see, because it is not a failure of a LANE — it is the loss of a
# lane. The 342 cases the nightly was carrying were not "in" the PR lane
# and were not "in" any other lane; they were in the full sweep that
# the PR lane used to do by accident. Delete ``nightly-e2e`` from ci.yml
# — a tidy-up, a merge conflict, a bad refactor — and every one of
# those 342 cases stops being collected by anything, and **no test turns
# red**. The PR gate stays green, the nightly stays green, and the
# coverage is simply gone.
#
# That is the 2026-10-03 lesson again: a contract that only lives in the
# workflow is not a contract, it is a description. This gate turns the
# description into a check.
#
# What it asserts
# ---------------
# Every test file that carries ``pytest.mark.e2e`` must be run by one of
# the lanes that own the e2e layer:
#
#   * the PR smoke subset (``e2e-on-demand``) — by an EXPLICIT file
#     path, because that lane names its four files;
#   * the nightly full layer (``nightly-e2e``) — by the whole-tree
#     sweep, minus the directory the verification shard owns;
#   * the verification shard (``e2e-verification``) — which owns
#     ``tests/e2e/verification``;
#   * the serial lane (``existing-test``) — for the cases marked
#     ``time_sensitive``. Those are EXEMPT here by design: they assert
#     on wall-clock time, they need the runner to themselves, and the
#     serial lane is the one that gives it to them. This gate does not
#     require the e2e layer to cover them; it requires the SERIAL lane
#     to, and it checks that too, so the exemption is a hand-off rather
#     than a hole.
#
# Why the enumeration reads SOURCE rather than ``pytest --collect-only``
# ------------------------------------------------------------------------
# Two ways to ask "which files carry the e2e marker", and the second one
# is the obvious choice until you try to pay for it:
#
#   * ``pytest --collect-only -m e2e`` is authoritative — it is what
#     pytest itself would run. But it imports every test module in the
#     tree, which is exactly the I/O-heavy collection that
#     actions/runner-images#13770 kills runners over, it needs the
#     project venv and every dependency, and it takes minutes. This
#     file runs inside the ``static-gates`` job, whose whole purpose is
#     to be a fast contract check ahead of the lanes; making it collect
#     the whole suite would spend the gate's entire budget on a
#     question this file can answer by reading the tree.
#
#   * Reading the source is fast, deterministic, and needs no runner.
#     The cost is that it has to know how a marker is spelled. It is
#     parsed with ``ast`` rather than with a regex, because a regex
#     would also match the words ``pytest.mark.e2e`` inside a
#     docstring — and this repository's e2e modules talk about their
#     own markers in prose constantly. An AST sees the decorator and
#     nothing else.
#
# The source scan is not a guess about pytest's behaviour: no
# ``conftest.py`` in this repository ADDS the ``e2e`` marker (the only
# conftest hook that adds one adds ``unit``, by path, under
# ``tests/unit/`` — see ``tests/unit/conftest.py``), and no module
# aliases ``pytest.mark.e2e`` to a name before using it. Both are
# checked by the tests at the bottom of this section, so the assumption
# is stated as an assertion rather than as a footnote.
#
# Scope, stated honestly: this reads the workflow and the test tree. It
# does not run the lanes, so it cannot tell whether the nightly's runner
# is healthy or whether a case in it passes. It can tell that every
# e2e-marked file has a lane that CLAIMS it — which is the part a
# refactor can silently undo.

#: The lane that runs the four-file smoke subset on every pull request.
_SMOKE_LANE_JOB = "e2e-on-demand"

#: The lane that runs the FULL e2e layer, off the pull-request path.
#:
#: It is the reason this gate exists: the full layer has to live
#: somewhere, and "somewhere" has to be a named job — a named job can
#: be deleted, and a deleted job can be noticed.
_FULL_E2E_LANE_JOB = "nightly-e2e"

#: The shard that owns ``tests/e2e/verification``.
_VERIFICATION_E2E_JOB = "e2e-verification"

#: The directory the verification shard owns. The full-layer sweep
#: excludes it, so its files are covered by that shard and not by the
#: nightly — a third clause, not an exemption.
_VERIFICATION_E2E_DIR = "tests/e2e/verification"

#: The serial lane that owns the ``time_sensitive`` cases.
_SERIAL_LANE_JOB = "existing-test"

#: pytest's own ``python_files`` patterns. A file outside them is not
#: collected by pytest at all, so it is not this gate's business.
_PYTHON_FILE_PATTERNS = ("test_*.py", "*_test.py")

#: The backend test tree, relative to the repository root.
_TESTS_DIR = _REPO_ROOT / "backend" / "tests"

#: Memo for the tree scan. The scan reads and parses every file in the
#: test tree, and more than one check below needs the answer.
_SCAN_CACHE: dict[str, object] = {}


def _marker_names(node: ast.AST) -> set[str]:
    """The marker names an expression references.

    ``pytest.mark.e2e`` yields ``{"e2e"}``; a bare ``pytest.mark`` (as
    in ``pytest.mark.parametrize``) yields nothing, because the marker
    is the ATTRIBUTE, not the namespace.

    Walks the whole subtree, so a list form (``pytestmark = [pytest.mark.e2e,
    pytest.mark.time_sensitive]``) is read the same way as a bare one.
    """
    names: set[str] = set()
    for sub in ast.walk(node):
        if (
            isinstance(sub, ast.Attribute)
            and isinstance(sub.value, ast.Attribute)
            and sub.value.attr == "mark"
            and isinstance(sub.value.value, ast.Name)
            and sub.value.value.id == "pytest"
        ):
            names.add(sub.attr)
    return names


def _module_markers(tree: ast.Module) -> set[str]:
    """The markers a module applies to EVERY test in it (``pytestmark``)."""
    marks: set[str] = set()
    for node in tree.body:
        value = None
        targets: list[ast.expr] = []
        if isinstance(node, ast.Assign):
            value, targets = node.value, node.targets
        elif isinstance(node, ast.AnnAssign):
            value, targets = node.value, [node.target]
        if value is None:
            continue
        for target in targets:
            if isinstance(target, ast.Name) and target.id == "pytestmark":
                marks |= _marker_names(value)
    return marks


def _test_function_markers(tree: ast.Module) -> dict[str, set[str]]:
    """The markers on each TEST function, keyed by name.

    Only functions pytest would collect (``test*``, pytest's default
    ``python_functions``) are counted. A helper function that happens to
    be decorated must not make a file look like it has a
    ``time_sensitive`` case.
    """
    found: dict[str, set[str]] = {}
    for node in ast.walk(tree):
        if not isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            continue
        if not node.name.startswith("test"):
            continue
        marks: set[str] = set()
        for decorator in node.decorator_list:
            marks |= _marker_names(decorator)
        found[node.name] = marks
    return found


def _scan_test_tree() -> dict:
    """One pass over the test tree; everything the checks below need.

    Returns a mapping with two keys:

    * ``e2e_files`` — every collectable file that carries the ``e2e``
      marker, mapped to whether it holds at least one e2e case that is
      NOT ``time_sensitive``. A file whose e2e cases are all
      ``time_sensitive`` maps to ``False``: those belong to the serial
      lane, which is checked separately.
    * ``aliasing`` — the modules that bind the e2e marker to another
      name, which would hide the marker from this scan.

    Memoised, and pre-filtered on the literal ``e2e``: a marker is
    spelled with its name in the source, so a file that never says
    ``e2e`` cannot carry the marker, and parsing it would prove
    nothing. The cache is per-process, and the tree does not change
    while the suite runs.
    """
    cached = _SCAN_CACHE.get("tree")
    if cached is not None:
        return cached

    e2e_files: dict[str, bool] = {}
    aliasing: list[str] = []

    for path in sorted(_TESTS_DIR.rglob("*.py")):
        if not any(path.match(pattern) for pattern in _PYTHON_FILE_PATTERNS):
            continue
        text = path.read_text(encoding="utf-8")
        if "e2e" not in text:
            continue
        try:
            tree = ast.parse(text, filename=str(path))
        except SyntaxError:  # pragma: no cover - the suite must parse
            continue

        module_marks = _module_markers(tree)
        function_marks = _test_function_markers(tree)

        if "e2e" in module_marks:
            if "time_sensitive" in module_marks:
                # Every case in the file is both.
                needs_full_layer = False
            else:
                # A case that does not itself carry ``time_sensitive``
                # is collected by the non-time_sensitive selection.
                needs_full_layer = any(
                    "time_sensitive" not in marks for marks in function_marks.values()
                )
        elif any("e2e" in marks for marks in function_marks.values()):
            needs_full_layer = any(
                "e2e" in marks and "time_sensitive" not in marks
                for marks in function_marks.values()
            )
        else:
            needs_full_layer = None

        if needs_full_layer is not None:
            e2e_files[str(path.relative_to(_REPO_ROOT))] = needs_full_layer

        for node in ast.walk(tree):
            if not isinstance(node, ast.Assign):
                continue
            for target in node.targets:
                if not isinstance(target, ast.Name):
                    continue
                if target.id == "pytestmark":
                    continue
                if "e2e" in _marker_names(node.value):
                    aliasing.append(
                        f"{path.relative_to(_REPO_ROOT)}: {target.id} = "
                        f"{ast.unparse(node.value)}"
                    )

    result = {"e2e_files": e2e_files, "aliasing": aliasing}
    _SCAN_CACHE["tree"] = result
    return result


def _e2e_marked_files() -> dict[str, bool]:
    """Every collectable file that carries the ``e2e`` marker."""
    return _scan_test_tree()["e2e_files"]


def _pytest_run_block(job: dict) -> str:
    """The ``run:`` text of the step in *job* that invokes pytest."""
    for step in job.get("steps", []):
        run = step.get("run")
        if isinstance(run, str) and re.search(r"-m\s+pytest", run):
            return run
    return ""


def _pytest_arguments(run: str) -> list[str]:
    """The positional path arguments of the pytest invocation in *run*.

    Everything after the ``pytest`` token that is not an option and
    looks like a path under ``tests/``. The option forms (``-m``,
    ``--tb=short``, ``--ignore=...``) are skipped, and the quoted
    marker expression is skipped with them.
    """
    tokens = run.replace("\\\n", " ").split()
    try:
        start = next(
            i for i, token in enumerate(tokens)
            if token == "pytest" and i and tokens[i - 1] == "-m"
        )
    except StopIteration:
        return []

    arguments: list[str] = []
    for token in tokens[start + 1:]:
        token = token.strip("\"'")
        if token.startswith("-"):
            continue
        if token.startswith("tests/"):
            arguments.append(token)
    return arguments


def _pytest_ignored(run: str) -> set[str]:
    """The paths the pytest invocation in *run* excludes."""
    return set(re.findall(r"--ignore=(\S+)", run.replace("\\\n", " ")))


def _covers(run: str, rel_path: str) -> bool:
    """Does the pytest invocation in *run* collect *rel_path*?

    ``rel_path`` is relative to ``backend/`` (e.g.
    ``tests/e2e/test_happy_path.py``).

    A path argument that is not a ``.py`` file is a DIRECTORY — pytest
    collects everything under it. That is the distinction that makes
    ``tests/`` and ``tests/e2e/verification`` behave as the sweeps they
    are, rather than as file names that match nothing.
    """
    ignored = _pytest_ignored(run)
    for ignored_path in ignored:
        if rel_path == ignored_path or rel_path.startswith(ignored_path.rstrip("/") + "/"):
            return False
    for argument in _pytest_arguments(run):
        if argument.endswith(".py"):
            if rel_path == argument:
                return True
        elif rel_path == argument or rel_path.startswith(argument.rstrip("/") + "/"):
            return True
    return False


def _lane_command(job_name: str) -> str:
    """The pytest command of the named job, or ``""`` when it has none.

    The lenient reader, for the checks that want to report WHICH files
    lost their lane. A missing job and a job without a pytest step are
    both ``""`` here, and both mean the same thing to the caller: that
    lane collects nothing.
    """
    workflow = yaml.safe_load(_WORKFLOW.read_text(encoding="utf-8"))
    job = workflow["jobs"].get(job_name)
    if not isinstance(job, dict):
        return ""
    return _pytest_run_block(job)


def _lane_run_block(job_name: str) -> str:
    """The pytest command of the named job, asserted present."""
    run = _lane_command(job_name)
    assert run, (
        f"ci.yml has no job named {job_name!r}, or it has no step that "
        "runs pytest. The e2e-layer contract below is written against "
        "that job, so with it gone the contract cannot be checked — and a "
        "contract whose subject disappeared checks nothing."
    )
    return run


def test_the_full_e2e_layer_has_a_lane_of_its_own() -> None:
    """The nightly lane must exist, and must sweep the whole tree.

    Asserted before the per-file check so that DELETING the job fails
    with a message that names the missing job, instead of a list of
    seventy-five "uncovered" files that reads like a bug in the
    enumeration.

    The three properties below are the ones that make it the full
    layer: the whole ``tests/`` tree, the verification directory left
    to the shard that owns it, and the same marker expression the PR
    lane uses — so the nightly is the SAME experiment the smoke subset
    is a sample of, and a file that moves between them does not change
    lane by accident.
    """
    run = _lane_run_block(_FULL_E2E_LANE_JOB)

    assert "tests/" in _pytest_arguments(run), (
        f"the {_FULL_E2E_LANE_JOB!r} job runs "
        f"{_pytest_arguments(run)!r} instead of the whole ``tests/`` tree. "
        "The full e2e layer is what this job exists to run; if it names "
        "a subset, the rest of the layer has no lane at all."
    )
    assert _VERIFICATION_E2E_DIR in _pytest_ignored(run), (
        f"the {_FULL_E2E_LANE_JOB!r} job does not exclude "
        f"{_VERIFICATION_E2E_DIR!r} (it excludes "
        f"{sorted(_pytest_ignored(run))!r}). That directory belongs to the "
        f"{_VERIFICATION_E2E_JOB!r} shard; collecting it in two lanes means "
        "paying for the same cases twice."
    )
    assert '-m "e2e and not time_sensitive"' in run, (
        f"the {_FULL_E2E_LANE_JOB!r} job does not select the e2e layer the "
        "same way the PR lane does (`-m \"e2e and not time_sensitive\"`). "
        "A full layer that selects something else is not the layer the "
        "smoke subset samples."
    )


def test_the_verification_shard_still_owns_its_directory() -> None:
    """``tests/e2e/verification`` must still have an owner.

    The full-layer sweep EXCLUDES this directory, so the shard is the
    only thing standing between its four files and no coverage at all.
    The exclusion above is therefore a hand-off, and this is the other
    end of it.
    """
    run = _lane_run_block(_VERIFICATION_E2E_JOB)
    assert _VERIFICATION_E2E_DIR in run, (
        f"the {_VERIFICATION_E2E_JOB!r} job no longer runs "
        f"{_VERIFICATION_E2E_DIR!r} (its command is {run!r}). The full e2e "
        "sweep excludes that directory, so with the shard gone its files "
        "are collected by nothing."
    )


def test_every_e2e_marked_file_is_run_by_a_lane() -> None:
    """Every ``e2e``-marked file must be claimed by a lane that runs.

    The load-bearing assertion of this section. It walks the tree,
    finds every file that carries the ``e2e`` marker, and requires
    each one to be claimed by one of the four owners below.

    The negative control for this gate is deleting the
    ``nightly-e2e`` job: the files it was carrying are then claimed by
    nobody, and this test goes red with their names in the message.

    The lanes are read LENIENTLY here, so that a lane which has gone
    missing is reported as "these files lost their lane" rather than as
    "this job is missing" — the first names the files that are now
    uncovered, which is the thing a reader has to act on.
    """
    commands = {
        job_name: _lane_command(job_name)
        for job_name in (
            _SMOKE_LANE_JOB,
            _FULL_E2E_LANE_JOB,
            _VERIFICATION_E2E_JOB,
            _SERIAL_LANE_JOB,
        )
    }
    missing = sorted(name for name, command in commands.items() if not command)

    smoke_run = commands[_SMOKE_LANE_JOB]
    full_run = commands[_FULL_E2E_LANE_JOB]
    verification_run = commands[_VERIFICATION_E2E_JOB]
    serial_run = commands[_SERIAL_LANE_JOB]

    marked = _e2e_marked_files()
    assert marked, (
        "no file in backend/tests/ carries the ``e2e`` marker. The "
        "enumeration this gate depends on just stopped finding anything, "
        "so every check below would pass vacuously."
    )

    uncovered: list[str] = []
    for rel_path, needs_full_layer in sorted(marked.items()):
        backend_relative = rel_path[len("backend/"):]
        if not needs_full_layer:
            # Every e2e case in this file is ``time_sensitive``. It
            # belongs to the serial lane, which runs the whole tree with
            # `-m "time_sensitive or perf"`.
            if not _covers(serial_run, backend_relative):
                uncovered.append(
                    f"{rel_path} (time_sensitive e2e case that the serial "
                    f"lane {_SERIAL_LANE_JOB!r} does not collect)"
                )
            continue
        if _covers(smoke_run, backend_relative):
            continue
        if _covers(verification_run, backend_relative):
            continue
        if _covers(full_run, backend_relative):
            continue
        uncovered.append(rel_path)

    assert not uncovered, (
        "these files carry the ``e2e`` marker but no lane collects them:\n  "
        + "\n  ".join(uncovered)
        + "\n\nThe e2e layer is split: the PR lane runs a four-file smoke "
        f"subset and {_FULL_E2E_LANE_JOB!r} runs the full sweep. A file "
        "outside the subset is covered by the full sweep — if the sweep "
        "does not collect it, the file is collected by nothing and no "
        "other test in the suite notices."
        + (
            f"\n\nThe lanes that should have collected them have no pytest "
            f"step in ci.yml: {missing}."
            if missing
            else ""
        )
    )


def test_the_full_e2e_lane_is_not_a_merge_gate() -> None:
    """The nightly must not be in the merge gate, nor on the PR path.

    A lane that runs on a pull request has to be in the merge gate's
    ``needs`` — that is what
    ``test_merge_gate_contract.py::test_needs_covers_every_pull_request_job``
    checks. A lane that must NOT block a merge therefore cannot run on
    a pull request at all, or every merge would wait on a scheduled job
    nobody asked for.
    """
    workflow = yaml.safe_load(_WORKFLOW.read_text(encoding="utf-8"))

    job = workflow["jobs"].get(_FULL_E2E_LANE_JOB)
    assert job is not None, (
        f"ci.yml has no job named {_FULL_E2E_LANE_JOB!r}. The nightly full "
        "e2e layer has no lane at all, so every file marked ``e2e`` outside "
        "the PR smoke subset is collected by nothing."
    )

    condition = str(job.get("if", ""))
    assert "pull_request" not in condition, (
        f"the {_FULL_E2E_LANE_JOB!r} job runs on pull requests "
        f"(if={condition!r}). It is a nightly: it runs for 17 minutes and "
        "its verdict is a report, not a gate. A pull request must not wait "
        "on it."
    )

    needs = workflow["jobs"]["merge-gate"].get("needs") or []
    assert _FULL_E2E_LANE_JOB not in needs, (
        f"the merge gate requires {_FULL_E2E_LANE_JOB!r}. A required check "
        "that only reports on a schedule is a check that sits pending on "
        "every pull request — which blocks every merge with no way to "
        "satisfy it."
    )


def _adds_the_e2e_marker(tree: ast.Module) -> bool:
    """Does this module ADD the ``e2e`` marker at collection time?

    Precise, not textual: the question is whether an
    ``item.add_marker(...)`` call passes the ``e2e`` marker, and the
    answer is found by resolving what is passed — a literal
    ``pytest.mark.e2e``, or a name bound to one.

    The textual version of this question ("does the file mention
    ``e2e`` and ``add_marker``") is useless: both of this repository's
    conftests mention both words, because they are about lanes, and
    neither one adds the ``e2e`` marker.
    """
    bindings: dict[str, set[str]] = {}
    for node in ast.walk(tree):
        if isinstance(node, ast.Assign):
            for target in node.targets:
                if isinstance(target, ast.Name):
                    bindings[target.id] = _marker_names(node.value)
        elif isinstance(node, ast.AnnAssign) and isinstance(node.target, ast.Name):
            bindings[node.target.id] = _marker_names(node.value or ast.Constant(None))

    for node in ast.walk(tree):
        if not isinstance(node, ast.Call):
            continue
        func = node.func
        if not (isinstance(func, ast.Attribute) and func.attr == "add_marker"):
            continue
        if not node.args:
            continue
        argument = node.args[0]
        if "e2e" in _marker_names(argument):
            return True
        if isinstance(argument, ast.Name) and "e2e" in bindings.get(argument.id, set()):
            return True
    return False


def test_the_enumeration_does_not_miss_a_marker_spelling() -> None:
    """The scan's assumptions, stated as assertions.

    Two ways the source scan could silently stop seeing a file, both of
    which would turn this gate into a no-op rather than into a failure:

    * a conftest that ADDS the ``e2e`` marker at collection time — the
      file would carry no marker in its source and would be invisible
      here;
    * a module that ALIASES ``pytest.mark.e2e`` to another name before
      using it — the same problem, spelled differently.

    The only conftest hook in this repository that adds a marker adds
    ``unit``, by path, under ``tests/unit/``; and no module aliases the
    e2e marker. Both are checked here, so if either changes the next
    reader of this file finds out from a red test rather than from a
    coverage hole.
    """
    aliasing = _scan_test_tree()["aliasing"]
    assert not aliasing, (
        "these modules alias the e2e marker to another name, so the "
        "source scan would not see the files they mark:\n  "
        + "\n  ".join(aliasing)
    )

    adding: list[str] = []
    for path in sorted(_TESTS_DIR.rglob("conftest.py")):
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        if _adds_the_e2e_marker(tree):
            adding.append(str(path.relative_to(_REPO_ROOT)))
    assert not adding, (
        "these conftest files add the ``e2e`` marker at collection time: "
        f"{adding}. The source scan cannot see a marker that is added "
        "after the source is read, so every file they mark would be "
        "invisible to this gate."
    )
