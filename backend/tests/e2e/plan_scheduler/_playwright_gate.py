"""One rule for when a browser that cannot be driven fails and when it skips.

Why this file exists
--------------------
The scheduler's browser cases carried two skips of their own: one when
no interpreter on the machine can import Playwright, one when the
browser binaries themselves are missing.  Both said "skip" -- on every
machine, CI included.  So a CI run with no browser came back green over
a scheduler panel that was never opened, and the green said more than it
had earned.

The rule
--------
* ``CI`` is set, or ``PDT_REQUIRE_PLAYWRIGHT=1`` is set: a browser that
  cannot be driven is a **failure**.  The gate exists to prove the panel
  works; a gate that steps aside proves nothing.
* Neither is set: it is a **skip**, and the reason says out loud that
  the case is not evidence.

Both cases go through the one judgment in :func:`_gate`, so the two
skips cannot drift apart again: the same environment, the same outcome,
the same sentence.

What is deliberately *not* here
-------------------------------
These functions do not look for an interpreter and do not run a
browser.  They take what they need as arguments and read the
environment, which is what makes the policy testable without a browser
installed -- and that is why the policy has its own unit test under
``backend/tests/unit/plan_scheduler/`` rather than living only inside
the end-to-end cases that would have to own a browser to reach it.
"""

from __future__ import annotations

import os
from typing import NoReturn, Optional

import pytest

#: The markers that mean "the browser itself is not installed", as
#: opposed to "the browser ran and the page was wrong".  The first is
#: Playwright's own message about a missing executable, the second is
#: what its error tells you to run, the third is the call that raises.
BROWSER_MISSING_MARKERS: tuple[str, ...] = (
    "Executable doesn't exist",
    "playwright install",
    "BrowserType.launch",
)

#: The sentence every gate message carries -- the whole message, not a
#: prefix of one.  A skip has to say out loud that the case is not
#: evidence: a skip that reads like a pass is how a browser-less CI run
#: stays green without anybody noticing.  Both causes -- no interpreter,
#: no browser binary -- reach this one sentence, because they are the
#: same fact: the browser was not driven.
NOT_EVIDENCE = "浏览器未被驱动，本用例不能作为证据"

#: The environment variables that turn a missing browser into a failure.
#: ``CI`` is what the CI runners set; ``PDT_REQUIRE_PLAYWRIGHT`` is for
#: a developer who wants the same guarantee on this machine.
REQUIRED_ENV_VARS: tuple[str, ...] = ("CI", "PDT_REQUIRE_PLAYWRIGHT")

#: The values of an environment variable that mean "on".
_TRUTHY = frozenset({"1", "true", "yes", "on"})


def _env_flag(name: str) -> bool:
    """Whether the environment variable *name* is set to something "on".

    An unset variable, an empty one and an explicit "0" all read as
    off; the point of the flag is to ask for a browser, and only an
    unambiguous "yes" is a request.
    """
    return (os.environ.get(name) or "").strip().lower() in _TRUTHY


def evidence_required() -> bool:
    """Whether a browser that cannot be driven has to fail the run.

    Two ways to ask for it: the CI runners set ``CI``, and a developer
    who wants the CI guarantee on their own machine sets
    ``PDT_REQUIRE_PLAYWRIGHT=1``.
    """
    return any(_env_flag(name) for name in REQUIRED_ENV_VARS)


def _gate() -> NoReturn:
    """The one judgment: fail when the evidence is required, skip otherwise.

    The message is the same either way.  The two causes that reach here
    -- no interpreter, and no browser binary -- are one fact as far as
    the run is concerned: the browser was not driven, so the case is not
    evidence.  Spelling the causes out separately would only give the
    two skips a second chance to drift apart.
    """
    if evidence_required():
        pytest.fail(NOT_EVIDENCE)
    pytest.skip(NOT_EVIDENCE)


def interpreter_or_skip(interpreter: Optional[str]) -> str:
    """The interpreter that can drive a browser -- or the gate's verdict.

    *interpreter* is the path of an interpreter that can import
    Playwright, or ``None`` when the machine has none.  A path comes
    back unchanged; ``None`` goes through the one judgment, so a machine
    without a browser either fails loudly (CI) or skips with a reason
    that says the case is not evidence (anywhere else).
    """
    if interpreter:
        return interpreter
    _gate()
    raise AssertionError("unreachable: the gate above always raises")  # pragma: no cover


def browser_failure_or_skip(combined: str, returncode: int) -> None:
    """What a failed browser run is worth.

    *combined* is the driver's stdout and stderr together, and
    *returncode* is the exit code it exited with.  A run that succeeded
    has nothing to judge and returns ``None``.  A run that failed
    because the browser binaries are missing goes through the one
    judgment -- the same one a missing interpreter goes through.  Every
    other failure is a real failure and raises :class:`AssertionError`:
    the browser ran, and what it found was wrong.
    """
    if returncode == 0:
        return None
    for marker in BROWSER_MISSING_MARKERS:
        if marker in combined:
            _gate()
    raise AssertionError(
        f"the browser driver failed (exit {returncode}); "
        f"stdout/stderr={combined!r}"
    )