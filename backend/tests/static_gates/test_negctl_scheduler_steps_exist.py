"""The scheduler negative controls must be wired into CI, not only run locally.

Why this gate exists
--------------------
Two scheduler claims are the kind that rot silently, because reading the
wrong field does not raise, does not slow anything down, and leaves the
ordinary unit tests green:

* the **admission caliber** (准入口径) — whether a plan may take a slot is
  decided by the number of plans that are *working* (``plan_count``) and
  not by the ledger's own row count;
* the **scope criterion** (过滤判据) — a plan is in the scheduler's scope
  when it carries a task, an execution or a verification, and the
  ``task_count`` clause is one of the three.

Both have a behavioural suite (the truth tables, the four-path suite, the
static gates).  A behavioural suite shows the behaviour holds *today*.  It
cannot show that the shape the behaviour depends on was ever there — and
so it cannot tell a fix from a no-op: a suite that passes on both the
broken and the fixed code measures nothing about the fix.

That is what a negative control is for, and what these two scripts are:

* ``scripts/negctl_scheduler_plan_count.sh`` — reads the PRE-FIX source
  out of git and shows that the admission really was decided on the
  ledger's own count, then shows that the current tree decides it on the
  plan count and that the behavioural cases pass;
* ``scripts/negctl_scheduler_scope.sh`` — the same shape for the scope
  criterion: the PRE-FIX source really had no ``task_count`` clause, the
  current tree has it, and the behavioural cases pass.

But a control that only runs on the machine of the person who wrote it is
not a gate.  It is green on every laptop, so it proves nothing to anybody
else; and a control that never runs is indistinguishable from one that
passed.  So both live in the ``negctl`` job of
``.github/workflows/ci.yml``, and this file is what stops that wiring
from quietly rotting.

Each way it can rot is one test below:

* the step disappears (or is renamed) — the control stops running at all;
* the script is renamed, moved, or loses its execution bit — the step
  fails on the runner, where the failure reads as "the control is
  broken" rather than "the control was never wired up";
* the step stops pinning its baseline — the control would read whatever
  ``origin/main`` happens to be when the job runs, and would start
  failing on merge day for a reason that has nothing to do with the
  claim it is making.

Scope, stated honestly: this reads the workflow file and asserts on its
structure.  It does not run the controls, so it cannot prove that they
still pass — it proves that they are still *wired*, which is the part a
refactor of ``ci.yml`` can silently undo.
"""

from __future__ import annotations

import os
import re
from pathlib import Path

import pytest
import yaml

REPO_ROOT = Path(__file__).resolve().parents[3]
WORKFLOW = REPO_ROOT / ".github" / "workflows" / "ci.yml"

#: The job that runs the negative controls.
NEGCTL_JOB = "negctl"

#: The two scheduler controls, and the file each one lives in.  Paths are
#: relative to the repository root, which is where the job's ``run:``
#: steps execute.
PLAN_COUNT_SCRIPT = "scripts/negctl_scheduler_plan_count.sh"
SCOPE_SCRIPT = "scripts/negctl_scheduler_scope.sh"

SCHEDULER_SCRIPTS = (PLAN_COUNT_SCRIPT, SCOPE_SCRIPT)

#: The env var each control reads its baseline revision from, and the
#: name of the file the control reads its source from.
EXPECTED_BASELINE_ENV = {
    PLAN_COUNT_SCRIPT: "SCHED_PLAN_COUNT_PREFIX_REV",
    SCOPE_SCRIPT: "SCHED_SCOPE_PREFIX_REV",
}

#: A pinned baseline has to name one commit, forever.  A ref name here is
#: a moving target, and the control's whole claim is about a source that
#: does not move.
_FULL_SHA = re.compile(r"[0-9a-fA-F]{40}")


@pytest.fixture(scope="module")
def workflow() -> dict:
    if not WORKFLOW.is_file():
        pytest.fail(
            f"{WORKFLOW} does not exist; there is no CI to wire the "
            f"scheduler negative controls into"
        )
    return yaml.safe_load(WORKFLOW.read_text(encoding="utf-8"))


@pytest.fixture(scope="module")
def jobs(workflow: dict) -> dict:
    return workflow.get("jobs") or {}


def _step_running(job: dict, script: str) -> dict | None:
    """The step whose ``run:`` body invokes *script*, if there is one."""
    for step in (job.get("steps") or []):
        if not isinstance(step, dict):
            continue
        if script in str(step.get("run", "")):
            return step
    return None


def test_negctl_has_scheduler_plan_count_step(jobs: dict) -> None:
    """The admission-caliber control runs in the ``negctl`` job.

    The claim this control makes is about a field that is read, not
    raised on: the admission must be decided on ``plan_count`` and not on
    the ledger's own row count.  A caliber that quietly reads the ledger
    again does not fail a single test — the panel still shows the right
    number, the queue still drains, and nothing is slower.  Only a
    control that runs on every pull request can catch it.

    So the control has to be *in* CI.  A step that is not there is a
    control that never runs, and a control that never runs reads exactly
    like one that passed.
    """
    job = jobs.get(NEGCTL_JOB)
    assert job is not None, (
        f"ci.yml has no `{NEGCTL_JOB}` job, so the scheduler negative "
        f"controls never run in CI. They are controls, not local "
        f"conveniences: a control that only runs on the machine of the "
        f"person who wrote it proves nothing to anybody else."
    )

    step = _step_running(job, PLAN_COUNT_SCRIPT)
    assert step is not None, (
        f"the `{NEGCTL_JOB}` job does not run {PLAN_COUNT_SCRIPT}. The "
        f"admission caliber is decided by a field that is read rather than "
        f"raised on, so nothing in the ordinary test lanes goes red when "
        f"it is read from the wrong place — the control is the only thing "
        f"that can catch it, and a control that does not run is "
        f"indistinguishable from one that passed."
    )


def test_negctl_has_scheduler_scope_step(jobs: dict) -> None:
    """The scope-criterion control runs in the ``negctl`` job.

    The scope criterion is an "or" over three facts, and the
    ``task_count`` clause is one of the three.  Dropping that clause
    hides exactly the plans the scheduler is about to pick up — plans
    whose tasks were generated but which have not started yet — and it
    hides them *silently*: the page simply does not show them.

    The failure mode is quiet enough that a behavioural suite alone does
    not catch it: the suite's own truth table would have to be edited
    along with the code.  A control that reads the PRE-FIX source and
    shows that the clause was ever there is the standing answer to that.
    """
    job = jobs.get(NEGCTL_JOB)
    assert job is not None, (
        f"ci.yml has no `{NEGCTL_JOB}` job, so the scheduler negative "
        f"controls never run in CI. They are controls, not local "
        f"conveniences: a control that only runs on the machine of the "
        f"person who wrote it proves nothing to anybody else."
    )

    step = _step_running(job, SCOPE_SCRIPT)
    assert step is not None, (
        f"the `{NEGCTL_JOB}` job does not run {SCOPE_SCRIPT}. The scope "
        f"criterion's `task_count` clause is what keeps a plan whose "
        f"tasks were generated but which has not started yet on the page, "
        f"and losing it hides those plans silently — a control that does "
        f"not run cannot notice that."
    )


def test_negctl_scripts_exist_and_executable() -> None:
    """Both control scripts are in the repository, and they are runnable.

    A ``run:`` step that invokes a path that is not in the repository
    fails at run time, on the runner, where the failure reads as "the
    control is broken" rather than "the control was never wired up".  And
    a script that lost its execution bit fails the same way — which is why
    the bit is asserted here and not left to the runner to discover.

    The scripts are invoked as ``bash <path>`` in CI, so the execution
    bit is not what makes them run there; it is what makes them runnable
    *as scripts* — ``./scripts/negctl_scheduler_plan_count.sh`` — which is
    how a person runs a control before pushing it.
    """
    absent = [script for script in SCHEDULER_SCRIPTS if not (REPO_ROOT / script).is_file()]
    assert not absent, (
        f"{absent} are not in the repository. The `negctl` job runs them, "
        f"so the step would fail on the runner, where it reads as a broken "
        f"control rather than a control that was never wired up."
    )

    not_executable = [
        script
        for script in SCHEDULER_SCRIPTS
        if not os.access(REPO_ROOT / script, os.X_OK)
    ]
    assert not not_executable, (
        f"{not_executable} have no execution bit. A control that cannot be "
        f"run as a script is a control that only exists as a file, and the "
        f"file's own shebang is the only thing that says how it is meant "
        f"to be run."
    )


def test_negctl_scheduler_steps_pin_their_baseline(jobs: dict) -> None:
    """Each scheduler control runs against a pinned baseline.

    Both scripts find a pre-fix baseline for themselves when their env var
    is unset, and CI pins one for them explicitly.  Either way the
    baseline has to be a commit that holds the pre-fix source, not a
    *moving* ref: ``origin/main`` names whatever main happens to be when
    the job runs, and a clone that fetched one branch does not have it at
    all.

    A control whose whole claim is "the bug was there" would then be
    measuring a baseline that moves under it — and the day the fix merges,
    the control would read the *fixed* source and fail for a reason that
    has nothing to do with the claim it is making.
    """
    job = jobs.get(NEGCTL_JOB)
    assert job is not None, (
        f"ci.yml has no `{NEGCTL_JOB}` job, so the scheduler negative "
        f"controls never run in CI"
    )

    for script in SCHEDULER_SCRIPTS:
        step = _step_running(job, script)
        assert step is not None, (
            f"the `{NEGCTL_JOB}` job does not run {script}, so its "
            f"baseline cannot be pinned either"
        )
        var = EXPECTED_BASELINE_ENV[script]
        env = step.get("env") or {}
        assert var in env, (
            f"the step that runs {script} sets no {var}. The script then "
            f"falls back to a moving ref: the control would read "
            f"whatever the branch happens to be when the job runs, "
            f"instead of the one commit that holds the pre-fix source."
        )
        rev = str(env[var])
        assert _FULL_SHA.fullmatch(rev), (
            f"the step that runs {script} pins {var}={rev!r}, which is not "
            f"a full commit SHA. A ref name here is a moving target: the "
            f"control has to name the one commit that holds the pre-fix "
            f"source, or the claim it makes is not the claim it checks."
        )
