"""What a browser that cannot be driven is worth, here and on CI.

Why this file exists
--------------------
The scheduler's browser cases carried two skips of their own: one when
no interpreter on the machine can import Playwright, one when the
browser binaries themselves are missing.  Both said "skip" -- on every
machine, CI included.  So a CI run with no browser came back green over
a scheduler panel that was never opened, and the green said more than it
had earned.

The rule the helper now keeps
-----------------------------
* ``CI`` is set, or ``PDT_REQUIRE_PLAYWRIGHT=1`` is set: a browser that
  cannot be driven is a **failure**.  The gate exists to prove the panel
  works; a gate that steps aside proves nothing.
* Neither is set: it is a **skip**, and the reason says out loud that
  the case is not evidence.

Both the "no interpreter" case and the "browser binaries missing" case
go through that one judgment, so the two cannot drift apart again.

What is pinned here
-------------------
The four environment combinations -- neither flag, ``CI`` alone,
``PDT_REQUIRE_PLAYWRIGHT`` alone, and both -- and the three markers that
mean "the browser is not installed".  The expectations are written out
below rather than imported from the implementation: a test that reads
its expectation out of the code it checks proves nothing.

Scope
-----
The helper under test lives with the browser cases it serves
(``backend/tests/e2e/plan_scheduler/_playwright_gate.py``); its policy
is a pure function of the environment, so it is tested here, where a
policy test belongs and where it costs no browser.
"""

from __future__ import annotations

from typing import Callable, TypeVar

import pytest

from tests.e2e.plan_scheduler._playwright_gate import (
    browser_failure_or_skip,
    interpreter_or_skip,
)

#: The sentence the gate has to say.  Copied from the requirement, not
#: imported: the point of the gate is that a skip says out loud that it
#: is not evidence.
NOT_EVIDENCE = "浏览器未被驱动，本用例不能作为证据"

#: The three markers that mean "the browser itself is not installed",
#: as opposed to "the browser ran and the page was wrong".
BROWSER_MISSING_MARKERS: tuple[str, ...] = (
    "Executable doesn't exist",
    "playwright install",
    "BrowserType.launch",
)

#: Every outcome the gate can produce.  They are captured together on
#: purpose -- see :func:`_outcome`.
GATE_OUTCOMES: tuple[type[BaseException], ...] = (
    pytest.fail.Exception,
    pytest.skip.Exception,
    AssertionError,
)

_T = TypeVar("_T")


def _clear_flags(monkeypatch: pytest.MonkeyPatch) -> None:
    """Both flags off, whatever the machine running this suite looks like.

    A developer with ``CI`` exported, or a runner with it set, must not
    change what these cases mean -- so every case states the whole
    environment it is about.
    """
    monkeypatch.delenv("CI", raising=False)
    monkeypatch.delenv("PDT_REQUIRE_PLAYWRIGHT", raising=False)


def _outcome(call: Callable[[], _T]) -> BaseException:
    """Run *call* and return the exception it raised.

    All three outcomes are captured together, and the caller says which
    one it wanted.  That is not tidiness: ``pytest.raises`` re-raises an
    exception it does not recognise, and a re-raised ``Skipped`` is
    reported by pytest as a **skip**, not as a failure.  So a gate that
    wrongly skipped where it was asked to fail would turn the case
    green -- the exact defect this whole rule exists to prevent, hiding
    inside the test that is supposed to catch it.  Catching the outcome
    first and then asserting its type keeps a wrong verdict red.
    """
    with pytest.raises(GATE_OUTCOMES) as excinfo:
        call()
    return excinfo.value


def _assert_failed(error: BaseException) -> None:
    """The gate had to fail, not skip and not merely complain."""
    assert isinstance(error, pytest.fail.Exception), (
        f"expected the gate to fail, got {type(error).__name__}: {error}"
    )
    assert str(error).startswith(NOT_EVIDENCE), (
        f"the failure did not say the case is not evidence: {error}"
    )


def _assert_skipped(error: BaseException) -> None:
    """The gate had to skip, with a reason that says it is not evidence."""
    assert isinstance(error, pytest.skip.Exception), (
        f"expected the gate to skip, got {type(error).__name__}: {error}"
    )
    assert str(error).startswith(NOT_EVIDENCE), (
        f"the skip reason did not say the case is not evidence: {error}"
    )


def test_missing_interpreter_fails_in_ci(monkeypatch: pytest.MonkeyPatch) -> None:
    """On CI, a machine with no Playwright interpreter is a failure.

    A green CI run over a panel that was never driven is the defect this
    rule exists to prevent, so the missing interpreter has to stop the
    run rather than step quietly out of it.
    """
    _clear_flags(monkeypatch)
    monkeypatch.setenv("CI", "1")

    _assert_failed(_outcome(lambda: interpreter_or_skip(None)))


def test_missing_interpreter_skips_locally(monkeypatch: pytest.MonkeyPatch) -> None:
    """With neither flag set, a missing interpreter is a skip.

    The skip is allowed to be a skip -- but its reason has to say that
    the case is not evidence, so nobody reads a skipped run as a passed
    one.
    """
    _clear_flags(monkeypatch)

    _assert_skipped(_outcome(lambda: interpreter_or_skip(None)))


def test_require_playwright_alone_fails(monkeypatch: pytest.MonkeyPatch) -> None:
    """``PDT_REQUIRE_PLAYWRIGHT`` on its own asks for the same guarantee.

    This is the flag a developer sets to get the CI rule locally: the
    browser is required, so a missing browser is a failure.
    """
    _clear_flags(monkeypatch)
    monkeypatch.setenv("PDT_REQUIRE_PLAYWRIGHT", "1")

    _assert_failed(_outcome(lambda: interpreter_or_skip(None)))


def test_both_flags_fail(monkeypatch: pytest.MonkeyPatch) -> None:
    """Both flags set is still one failure, not two."""
    _clear_flags(monkeypatch)
    monkeypatch.setenv("CI", "1")
    monkeypatch.setenv("PDT_REQUIRE_PLAYWRIGHT", "1")

    _assert_failed(_outcome(lambda: interpreter_or_skip(None)))


def test_browser_failure_matches_three_markers(monkeypatch: pytest.MonkeyPatch) -> None:
    """All three "the browser is not installed" markers reach one judgment.

    The markers are Playwright's own three ways of saying the same
    thing.  If one of them were left out, that spelling would fall
    through to the ordinary-failure branch and the run would fail for
    the wrong reason -- or, worse, another spelling would skip where
    this one fails.
    """
    _clear_flags(monkeypatch)
    monkeypatch.setenv("CI", "1")

    for marker in BROWSER_MISSING_MARKERS:
        combined = f"Traceback (most recent call last):\n{marker}\n"
        _assert_failed(_outcome(lambda: browser_failure_or_skip(combined, 1)))


def test_browser_failure_skips_locally(monkeypatch: pytest.MonkeyPatch) -> None:
    """The same three markers skip when the browser is not required.

    This is the other half of "one judgment": the markers decide *what*
    happened, the environment decides *what it is worth*, and neither
    half gets a verdict of its own.
    """
    _clear_flags(monkeypatch)

    for marker in BROWSER_MISSING_MARKERS:
        combined = f"Traceback (most recent call last):\n{marker}\n"
        _assert_skipped(_outcome(lambda: browser_failure_or_skip(combined, 1)))


def test_other_nonzero_exit_raises_assertion(monkeypatch: pytest.MonkeyPatch) -> None:
    """A driver that ran and failed is a real failure.

    The browser was there, it ran, and what it found was wrong.  That is
    a defect in the panel, not a missing tool, so it stays an
    ``AssertionError`` -- and it stays one in CI, where a missing tool
    is not the excuse.
    """
    _clear_flags(monkeypatch)
    monkeypatch.setenv("CI", "1")

    error = _outcome(lambda: browser_failure_or_skip("the panel drew no queue at all", 3))

    assert isinstance(error, AssertionError), (
        f"expected an AssertionError, got {type(error).__name__}: {error}"
    )
    assert "3" in str(error)
    assert NOT_EVIDENCE not in str(error)


def test_a_found_interpreter_comes_back_unchanged(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """An interpreter that exists is returned, whatever the environment.

    The gate is about a browser that cannot be driven.  One that can is
    none of its business, and the caller's path has to survive the trip.
    """
    _clear_flags(monkeypatch)
    monkeypatch.setenv("CI", "1")

    assert interpreter_or_skip("/usr/bin/python3") == "/usr/bin/python3"


def test_a_successful_run_is_not_a_failure(monkeypatch: pytest.MonkeyPatch) -> None:
    """A driver that exited zero has nothing to judge."""
    _clear_flags(monkeypatch)
    monkeypatch.setenv("CI", "1")

    assert browser_failure_or_skip("", 0) is None