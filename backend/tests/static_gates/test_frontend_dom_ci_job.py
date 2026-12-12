"""The jsdom DOM contract lane has to be in CI, and it has to stay there.

Why this file exists
--------------------
Task 8-1 added three jsdom DOM contract tests and the
``frontend-dom-tests`` CI job that runs them. The job is the point. A
contract test that only runs on the machine of the person who wrote it
is a claim, not a check: it says what the front end renders, but nobody
who did not write it ever re-runs it, and the day the rendering
changes, the claim quietly stops being true.

The tests live in ``frontend-dom/tests/dom/``, **not** under
``frontend/``.  The panel under ``frontend/`` is served as it is
written — it must stay four hand-written files — so the npm project
that jsdom needs (a manifest, a lockfile, ``node_modules/``) cannot sit
inside it.  ``frontend-dom/`` is that project: it carries the manifest,
the lockfile and the three contracts, and it reads the panel's real
``index.html`` and ``app.js`` from ``frontend/``.  Splitting the two is
what lets both contracts hold — the panel stays dependency-free, and the
DOM contracts still run against the panel that is actually served.

What can rot, and how this file catches it
-------------------------------------------
* the job is deleted — the lane stops existing, and the DOM contracts
  stop being checked by anybody;
* the job is renamed — the same, and every reference to the lane goes
  stale with it (the feature-map meta-test points at this job's name);
* the job survives but stops being the DOM lane — it no longer sets up
  Node, no longer runs in ``frontend/``, or no longer runs ``npm test``,
  and it stays green without having run a single DOM contract.

Every one of those is silent: nothing in the workflow turns red, because
the workflow simply stops doing the thing. So the check has to be a test
that reads the workflow file and says so out loud.

Scope, stated honestly
----------------------
This reads ``.github/workflows/ci.yml`` as text and asserts on the shape
of the ``frontend-dom-tests`` job. It does not run npm, it does not need
Node, and it does not claim that the DOM contracts pass — that is the
job's own work. What it proves is that the lane is still *wired*, which
is the part an edit of ``ci.yml`` can silently undo.

Why a text slice rather than a YAML parse
------------------------------------------
A YAML parse would answer the same question with one more dependency and
a worse failure mode: a workflow file that is momentarily not valid YAML
fails as a whole, while the question this gate asks — "does the job
that runs the DOM contracts still say that it does?" — is answerable by
looking at that job's own lines. The slice below runs from the job's
key to the next job's key, so a neighbouring job cannot satisfy the
assertions on the DOM lane's behalf.

Comment lines are dropped from the slice before the search, because a
comment is documentation and not wiring. The job's own comment says
"``npm ci`` installs exactly what frontend-dom/package-lock.json pins" —
and a gate that accepts that comment would stay green after somebody
deletes ``npm ci &&`` from the run line, which is exactly the silent
deletion this gate exists to catch.
"""

from __future__ import annotations

import re
from pathlib import Path

import pytest

#: The repository root — three levels up from ``backend/tests/static_gates/``.
REPO_ROOT = Path(__file__).resolve().parents[3]
WORKFLOW = REPO_ROOT / ".github" / "workflows" / "ci.yml"

#: The job that runs the DOM contract tests.
DOM_JOB = "frontend-dom-tests"

#: The pieces that make the job *the DOM contract lane*. Each one is a
#: way the job can stay green without having run a DOM contract: no
#: Node to run them with, the wrong working directory to find them in,
#: no lockfile-faithful install, or no test command at all.
REQUIRED_IN_JOB = (
    "actions/setup-node",
    "working-directory: frontend-dom",
    "npm ci",
    "npm test",
)

#: The directory the DOM contracts live in. The job has to name it, so
#: that the lane is identifiable as the DOM lane — by a reader and by
#: the feature-map meta-test that points at this CI job. It is
#: ``frontend-dom/tests/dom`` and not ``frontend/tests/dom``: the panel
#: under ``frontend/`` must stay four hand-written files, so the npm
#: project the contracts need cannot live inside it.
TEST_DIR_TOKEN = "frontend-dom/tests/dom"

#: A job key inside ``jobs:`` — two spaces, a name, a colon. The
#: workflow's job bodies are indented further, so this matches a job
#: key and nothing else.
_JOB_KEY = re.compile(r"^  [A-Za-z0-9_.-]+:\s*$")


def _workflow_text() -> str:
    """The CI workflow file, as text."""
    if not WORKFLOW.is_file():
        pytest.fail(
            f"{WORKFLOW} does not exist, so there is no CI for the "
            f"`{DOM_JOB}` job to live in"
        )
    return WORKFLOW.read_text(encoding="utf-8")


def _job_fragment(workflow_text: str, job_name: str) -> str | None:
    """The lines of the job called *job_name*, or ``None`` if there is none.

    The fragment runs from the job's key to the next job's key, or to
    the end of the file when the job is the last one. Ending at the next
    job key is what keeps a neighbouring job from satisfying the
    assertions on the DOM lane's behalf.

    Comment lines are left out: a comment says what a step does, it does
    not make the runner do it.
    """
    lines = workflow_text.splitlines()

    start = None
    for index, line in enumerate(lines):
        if line.rstrip() == f"  {job_name}:":
            start = index
            break
    if start is None:
        return None

    end = len(lines)
    for index in range(start + 1, len(lines)):
        if _JOB_KEY.match(lines[index]):
            end = index
            break

    return "\n".join(
        line for line in lines[start:end] if not line.lstrip().startswith("#")
    )


def _missing(fragment: str, required: tuple[str, ...]) -> list[str]:
    """The required tokens *fragment* does not contain, in order."""
    return [token for token in required if token not in fragment]


def test_frontend_dom_ci_job_exists() -> None:
    """The ``frontend-dom-tests`` job exists and still runs the contracts.

    The job is the only thing that makes the DOM contracts checkable by
    somebody who did not write them, and the four things this asserts
    are the four ways it can stop being that job while staying green:

    * no ``actions/setup-node`` — no Node on the runner, so nothing
      could have run;
    * no ``working-directory: frontend-dom`` — the npm commands would
      run in the repository root, where there is no ``package.json``;
    * no ``npm ci`` — the tests would run against whatever happens to
      be installed rather than against what the lockfile pins;
    * no ``npm test`` — nothing is tested at all.
    """
    fragment = _job_fragment(_workflow_text(), DOM_JOB)
    assert fragment is not None, (
        f"ci.yml has no `{DOM_JOB}` job, so the DOM contracts in "
        f"{TEST_DIR_TOKEN}/ are never run in CI. They are a claim about "
        f"what the front end renders, and a claim nobody re-runs on a "
        f"pull request rots silently. The job may also have been "
        f"renamed: the lane is called `{DOM_JOB}`, and that is the name "
        f"the feature-map meta-test points at."
    )

    missing = _missing(fragment, REQUIRED_IN_JOB)
    assert not missing, (
        f"the `{DOM_JOB}` job in ci.yml is missing: {', '.join(missing)}. "
        f"A job without these does not run the DOM contracts, whatever "
        f"else it does — it just reports success, so the contracts in "
        f"{TEST_DIR_TOKEN}/ go unchecked without anything turning red."
    )


def test_frontend_dom_ci_job_names_the_test_dir() -> None:
    """The job names the directory the DOM contracts live in.

    The lane is only identifiable as the DOM lane if it says where the
    contracts are. This is the token a reader — and the feature-map
    meta-test that points at this CI job — uses to recognise the lane,
    so a job that stopped naming it is a job that stopped being
    discoverable as the DOM contract lane.
    """
    fragment = _job_fragment(_workflow_text(), DOM_JOB)
    assert fragment is not None, (
        f"ci.yml has no `{DOM_JOB}` job, so there is no lane that could "
        f"name {TEST_DIR_TOKEN}/ — the DOM contracts in that directory "
        f"are never run in CI."
    )

    missing = _missing(fragment, (TEST_DIR_TOKEN,))
    assert not missing, (
        f"the `{DOM_JOB}` job in ci.yml does not mention "
        f"{', '.join(missing)}. The job has to say which contracts it "
        f"runs: `{TEST_DIR_TOKEN}` is the token that identifies this job "
        f"as the DOM contract lane, both to a reader and to the "
        f"feature-map meta-test that points at it."
    )