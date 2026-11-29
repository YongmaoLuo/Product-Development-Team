"""The e2e-on-demand lane is supposed to drive a real browser, and this gate
says whether the workflow still says so.

Why this gate exists
--------------------

The scheduler's browser cases are the only evidence anyone has that the
scheduler panel renders. They were written to drive a real Chromium --
Playwright's own package carries the driver, but not the browser
binaries, so a lane that never installs Chromium comes back green over a
panel that was never opened. A green that says more than it has earned
is worse than a red: it is the shape of the failure this gate exists to
catch.

Three things have to be true of the lane for its green to mean
something, and each of them can rot silently:

1. **The browser is installed.** The Playwright driver without the
   browser binary dies with "Executable doesn't exist", which reads as
   a product failure rather than as a missing instrument. The install
   step is the difference between the two.
2. **A missing browser fails the run.** The shared gate in
   ``backend/tests/e2e/plan_scheduler/_playwright_gate.py`` turns "the
   browser was not driven" into a *skip* by default and into a
   *failure* when ``CI`` or ``PDT_REQUIRE_PLAYWRIGHT`` is set. The lane
   has to ask for the failure, or it collects skips and calls them
   evidence.
3. **The artifacts are uploaded.** The screenshots the browser cases
   take are the only thing a reader can look at after a red run. They
   are written under ``backend/tests/e2e/artifacts/``, which is a
   runtime output and is deliberately not tracked by git -- so nothing
   else carries them off the runner.

What this gate does and does not claim
--------------------------------------

It reads ``.github/workflows/ci.yml`` and reports what the lane says.
It does not run pytest, does not launch a browser, and does not look at
an artifact. A green run here means "the workflow still asks for the
browser, still asks for a missing browser to fail, and still ships the
screenshots" -- not "the browser was driven". The second claim is the
runner's to make.

Missing steps fail, they never skip
------------------------------------

A gate whose target disappeared passes vacuously, so every reader below
raises :class:`AssertionError` when the job, the step or the variable
cannot be found.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any, Dict, List, Mapping, Optional

import yaml

#: Repository root. ``backend/tests/static_gates/`` is three levels deep.
REPO_ROOT: Path = Path(__file__).resolve().parents[3]

#: The workflow under test. Resolved from this file's own path, so the
#: checkout can sit anywhere; the leading dot on ``.github`` is part of
#: the path and there is exactly one spelling of it in this file.
WORKFLOW: Path = REPO_ROOT / ".github" / "workflows" / "ci.yml"

#: The lane that runs the browser replay on a pull request.
E2E_JOB: str = "e2e-on-demand"

#: The step in that lane that runs pytest.
RUN_STEP: str = "Run E2E tests"

#: The environment variable that turns a browser that cannot be driven
#: from a skip into a failure. Read by
#: ``backend/tests/e2e/plan_scheduler/_playwright_gate.py``.
REQUIRE_ENV_VAR: str = "PDT_REQUIRE_PLAYWRIGHT"

#: The value of that variable that means "on".
REQUIRE_ENV_VALUE: str = "1"

#: Where the browser cases are told to write their screenshots. It is
#: read by the cases relative to the pytest process' working directory
#: (``backend/``); the upload step names the same tree from the
#: repository root, which is why this constant carries the ``backend/``
#: prefix and the variable in the workflow does not.
ARTIFACTS_DIR: str = "backend/tests/e2e/artifacts/"

#: The upload action whose ``path:`` list this gate reads.
_UPLOAD_ACTION: str = "actions/upload-artifact"


# ---------------------------------------------------------------------------
# Readers
# ---------------------------------------------------------------------------


def _workflow() -> Dict[str, Any]:
    """The parsed workflow.

    Parsed rather than scanned: the lane carries a long comment above
    each step that names the browser, the artifacts directory and the
    switch, so a line-oriented scan finds prose before it finds the
    step. A comment is not data; ``yaml.safe_load`` throws it away.
    """
    parsed = yaml.safe_load(WORKFLOW.read_text(encoding="utf-8"))
    assert isinstance(parsed, dict), (
        "ci.yml did not parse into a mapping; this gate reads it as YAML "
        "and cannot work with anything else"
    )
    return parsed


def _job(workflow: Mapping[str, Any], name: str = E2E_JOB) -> Dict[str, Any]:
    """The job named *name*, asserted present.

    A missing job is a named failure rather than a ``None`` the next
    assertion turns into a confusing ``TypeError``: the reader wants to
    know which lane went missing.
    """
    jobs = workflow.get("jobs") or {}
    job = jobs.get(name)
    assert job is not None, (
        f"ci.yml has no job named {name!r}. The browser replay lives in "
        "that job; without it this gate checks nothing."
    )
    return dict(job)


def _steps(job: Mapping[str, Any]) -> List[Dict[str, Any]]:
    """The steps of *job* that are mappings."""
    return [
        dict(step)
        for step in (job.get("steps") or [])
        if isinstance(step, dict)
    ]


def _step_named(job: Mapping[str, Any], name: str) -> Dict[str, Any]:
    """The step of *job* named *name*, asserted present."""
    for step in _steps(job):
        if step.get("name") == name:
            return step
    raise AssertionError(
        f"the {E2E_JOB!r} job has no step named {name!r}. This gate reads "
        "the lane's contract out of that step; if it was renamed, rename "
        "it here too -- a gate that looks for a step that no longer "
        "exists checks nothing."
    )


def _step_env(step: Mapping[str, Any]) -> Dict[str, Any]:
    """The ``env:`` mapping of *step*."""
    env = step.get("env") or {}
    assert isinstance(env, dict), (
        "the step's `env:` is not a mapping; this gate reads the switch "
        "out of it and cannot work with anything else"
    )
    return dict(env)


def _upload_paths(job: Mapping[str, Any]) -> List[str]:
    """Every path the job's upload steps list.

    The ``path:`` value of ``actions/upload-artifact`` is a
    newline-separated list, and this returns it as a list of entries so
    that a caller asks about one directory rather than about a blob.
    """
    paths: List[str] = []
    for step in _steps(job):
        if _UPLOAD_ACTION not in str(step.get("uses") or ""):
            continue
        with_ = step.get("with") or {}
        raw = with_.get("path") or ""
        if isinstance(raw, str):
            paths.extend(line.strip() for line in raw.splitlines() if line.strip())
    return paths


def _chromium_install_steps(job: Mapping[str, Any]) -> List[Dict[str, Any]]:
    """The steps of *job* that install the browser binaries."""
    installs: List[Dict[str, Any]] = []
    for step in _steps(job):
        run = str(step.get("run") or "")
        if "playwright install" in run and "chromium" in run:
            installs.append(step)
    return installs


# ---------------------------------------------------------------------------
# The gate
# ---------------------------------------------------------------------------


def test_e2e_on_demand_requires_playwright() -> None:
    """The lane asks for a missing browser to fail rather than to skip.

    Without the switch the shared gate skips every case whose browser
    cannot be driven, and the lane reports green over a scheduler panel
    that was never opened. The value has to be one the gate reads as
    "on"; ``1`` is what the lane sets.
    """
    job = _job(_workflow())
    step = _step_named(job, RUN_STEP)
    env = _step_env(step)

    assert REQUIRE_ENV_VAR in env, (
        f"the {RUN_STEP!r} step of the {E2E_JOB!r} job sets no "
        f"{REQUIRE_ENV_VAR!r}. Without it "
        "backend/tests/e2e/plan_scheduler/_playwright_gate.py SKIPS every "
        "case whose browser cannot be driven, so a runner with no browser "
        "comes back green over a panel that was never opened. Set it on "
        "the step that runs the browser replay."
    )

    value = env[REQUIRE_ENV_VAR]
    assert str(value).strip() == REQUIRE_ENV_VALUE, (
        f"{REQUIRE_ENV_VAR} is set to {value!r}; the browser gate reads "
        f"{REQUIRE_ENV_VALUE!r} as 'on' and anything else as 'off', so a "
        "value the gate ignores leaves the lane skipping."
    )


def test_e2e_on_demand_installs_chromium() -> None:
    """The lane installs the browser the replay drives.

    The Playwright package carries the driver and not the browser
    binaries; without the install step the driver dies with
    "Executable doesn't exist", which reads as a product failure rather
    than as a missing instrument. The install also has to be allowed to
    fail: an install that cannot fail is an install that was not done.
    """
    job = _job(_workflow())
    installs = _chromium_install_steps(job)

    assert installs, (
        "the e2e-on-demand job has no step that installs the Chromium the "
        "browser replay drives. The playwright package carries the driver "
        "but not the browser binaries, so without this step the driver "
        "dies with \"Executable doesn't exist\" and the lane reports a "
        "product failure for a missing instrument."
    )

    tolerated = [
        step.get("name") for step in installs if step.get("continue-on-error")
    ]
    assert not tolerated, (
        f"these install steps are marked continue-on-error: {tolerated}. "
        "An install that cannot fail is an install that was not done; the "
        "lane would carry on without a browser and report green."
    )

    assert not job.get("continue-on-error"), (
        "the e2e-on-demand job is marked continue-on-error, so a lane that "
        "found no browser would still be reported as a pass."
    )


def test_e2e_on_demand_uploads_artifacts() -> None:
    """The lane ships the screenshots the browser cases took.

    The screenshots are written under ``backend/tests/e2e/artifacts/``,
    which is a runtime output and is deliberately not tracked by git --
    so an upload is the only thing that carries them off the runner. A
    red run with no artifacts is a red run nobody can look at.
    """
    job = _job(_workflow())
    paths = _upload_paths(job)

    assert paths, (
        "the e2e-on-demand job has no upload step, so nothing it produced "
        "leaves the runner."
    )

    assert any(ARTIFACTS_DIR in path for path in paths), (
        f"none of the uploaded paths ({paths}) names the E2E artifacts "
        f"directory ({ARTIFACTS_DIR}). The browser cases write their "
        "screenshots there, and that directory is not tracked by git, so "
        "an upload is the only thing that carries them off the runner."
    )


# ---------------------------------------------------------------------------
# Negative controls -- proof that the checks above are not vacuous
# ---------------------------------------------------------------------------


def test_the_artifacts_reader_finds_an_uploaded_path() -> None:
    """An upload step's ``path:`` list is read as a list of paths.

    Without this, a reader that returned an empty list for every input
    would make :func:`test_e2e_on_demand_uploads_artifacts` fail for the
    wrong reason -- and would pass if the expectation were ever emptied
    to match it.
    """
    job = {
        "steps": [
            {
                "name": "Upload E2E logs",
                "uses": "actions/upload-artifact@v4",
                "with": {
                    "name": "e2e-logs",
                    "path": "backend/logs/\nbackend/tests/e2e/artifacts/\n",
                },
            }
        ]
    }
    assert _upload_paths(job) == [
        "backend/logs/",
        "backend/tests/e2e/artifacts/",
    ], (
        "an upload step's path list was not read as a list of paths; the "
        "reader this gate depends on is not working"
    )


def test_the_artifacts_reader_reports_nothing_without_an_upload_step() -> None:
    """A job with no upload step contributes no paths.

    The other direction of the same reader: a job whose only step runs
    something else must not report an upload path, or the check above
    would be satisfied by a path that is never uploaded.
    """
    job = {"steps": [{"name": "Run E2E tests", "run": "pytest tests/"}]}
    assert _upload_paths(job) == [], (
        "a job with no upload step reported uploaded paths; the reader is "
        "reading something other than the upload steps"
    )


def test_a_step_without_env_reports_no_switch() -> None:
    """A step with no ``env:`` reports no switch.

    The reader the first check depends on: an unset variable and a
    variable set to something else have to be distinguishable, or the
    check cannot tell a lane that forgot the switch from one that set
    it to the wrong value.
    """
    assert _step_env({"run": "pytest tests/"}) == {}, (
        "a step with no env mapping reported one; the reader is "
        "inventing variables"
    )
