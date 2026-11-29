"""The scheduler's browser cases may not skip behind the gate's back.

Why this gate exists
--------------------
The scheduler's browser cases each carried two skips of their own: one
for "no interpreter on this machine can import Playwright", one for "the
driver is installed but its browser binaries are not".  Both said
*skip*, and both said it on every machine -- CI included.  So a CI run
with no browser came back green over a panel that was never opened, and
the green said more than it had earned.

Those two skips now live in one judgment
(``backend/tests/e2e/plan_scheduler/_playwright_gate.py``): on CI a
browser that cannot be driven is a **failure**, and anywhere else it is
a skip whose reason says the case is not evidence.

A rule only the helper keeps is a rule nothing enforces.  A bare
``pytest.skip`` can be typed into any module in this directory
tomorrow, and the skip it makes would read exactly like the skips the
gate replaced -- a green run over a panel nobody opened.  So the rule
is pinned here, by a gate that *reads the directory* rather than by a
convention everybody is asked to remember.

What the gate says
------------------
* Every ``pytest.skip`` call under ``backend/tests/e2e/plan_scheduler/``
  is a violation -- **except** in the helper itself, which owns the one
  judgment the whole directory is supposed to go through.
* The scan reads the *source*, not the text: a mention of
  ``pytest.skip`` in a comment or in a docstring is not a call, and a
  mention must not be able to fail the gate.
* The one exception to "every" is :data:`KNOWN_BARE_SKIPS`, and it is
  **pinned by count** -- not a blanket exemption.  A third skip in
  that file, or a skip in any other file, is still a violation.

Scope
-----
The scheduler's own E2E directory.  The rest of ``tests/e2e/`` carries
skips of its own, about other tools and other lanes; this gate is about
the one directory whose skip policy was decided, and it is deliberately
narrow so that it stays a fact about the scheduler rather than a fact
about the whole suite.
"""

from __future__ import annotations

import ast
from collections import Counter
from pathlib import Path
from typing import Dict, List

#: The directory the rule covers -- the scheduler's own browser cases.
E2E_DIR: Path = Path(__file__).resolve().parents[1] / "e2e" / "plan_scheduler"

#: The helper that owns the one judgment.  It is the only file in the
#: directory allowed to call ``pytest.skip`` itself.
HELPER_NAME: str = "_playwright_gate.py"

#: The half of the gate's sentence that says the case is not evidence.
#: Copied rather than imported: a gate that reads its own expectation
#: out of the code it checks proves nothing.
NOT_EVIDENCE: str = "不能作为证据"

#: The bare skips this directory still carries, and why.
#:
#: The upstream test design says that all **four** browser files in this
#: directory go through the shared gate.  The task that converted the
#: other three declared only three of them, and the write guard
#: refused the fourth -- so its two skips are **pinned** here instead
#: of being ignored.  The pinning is by count, on purpose: it is not a
#: permission to skip, it is a record of a debt.  A third skip in that
#: file, a skip in any other file, or the day the file is migrated and
#: this table is emptied -- each of those is what this gate is for.
#:
#: The count is per file rather than per line so that an edit above a
#: skip does not make the gate cry wolf; what is pinned is *how many*
#: skips the file carries, not where they sit.
KNOWN_BARE_SKIPS: Dict[str, int] = {
    "test_failed_plan_actions_browser_e2e.py": 2,
}


def _bare_skip_lines(source: str) -> List[int]:
    """The line numbers of the ``pytest.skip`` calls in *source*.

    The source is **parsed**, not searched, so a mention of
    ``pytest.skip`` -- in a comment, in a docstring, in another
    attribute's name -- is not a call and is not reported.  A gate that
    could be broken by a comment would be broken by its own
    explanation.
    """
    tree = ast.parse(source)
    lines: List[int] = []
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call):
            continue
        func = node.func
        if not isinstance(func, ast.Attribute) or func.attr != "skip":
            continue
        if isinstance(func.value, ast.Name) and func.value.id == "pytest":
            lines.append(node.lineno)
    return sorted(lines)


def find_violations(directory: Path) -> List[str]:
    """Every bare ``pytest.skip`` under *directory*, as ``file:line``.

    The paths are relative to *directory*, so a violation reads the
    same way whoever reads it: ``test_x.py:12``.
    """
    violations: List[str] = []
    for path in sorted(directory.rglob("*.py")):
        if not path.is_file() or path.name == HELPER_NAME:
            continue
        source = path.read_text(encoding="utf-8")
        for lineno in _bare_skip_lines(source):
            relative = path.relative_to(directory).as_posix()
            violations.append(f"{relative}:{lineno}")
    return violations


def test_no_bare_pytest_skip_in_e2e_dir() -> None:
    """No module in the scheduler's E2E directory skips on its own.

    The directory has one skip policy and one place to express it.  A
    module that skips by itself is a module that can turn a CI run
    green over a panel that was never opened -- which is the whole
    defect this gate was written for.

    The only skips this gate tolerates are the ones it names in
    :data:`KNOWN_BARE_SKIPS`, and it tolerates exactly that many: the
    gate is a debt ledger with a balance, not a list of files nobody
    looks at.
    """
    violations = find_violations(E2E_DIR)
    found = dict(Counter(v.rsplit(":", 1)[0] for v in violations))

    assert found == KNOWN_BARE_SKIPS, (
        "the bare skips in the scheduler's E2E directory are not the ones "
        "this gate knows about.  A module that skips by itself is a "
        "module that can turn a CI run green over a panel nobody "
        "opened; go through ``_playwright_gate.interpreter_or_skip`` / "
        "``_playwright_gate.browser_failure_or_skip`` instead.\n"
        f"  found:    {found}\n"
        f"  expected: {dict(KNOWN_BARE_SKIPS)}"
    )


def test_gate_flags_synthetic_bare_skip(tmp_path: Path) -> None:
    """The gate still reports a skip that somebody typed in.

    A gate that cannot be seen to fail is not a gate.  The synthetic
    file below is the shape of the defect this rule exists for: one
    bare ``pytest.skip``, twelve lines down, in a module nobody wrote
    on purpose.
    """
    source = "\n".join(
        [
            "import pytest",  # 1
            "",  # 2
            "",  # 3
            "def test_x():",  # 4
            "    # a comment that mentions pytest.skip is not a call",  # 5
            "    assert True",  # 6
            "",  # 7
            "",  # 8
            "",  # 9
            "",  # 10
            "",  # 11
            '    pytest.skip("no chromium")',  # 12
            "",
        ]
    )
    (tmp_path / "test_x.py").write_text(source, encoding="utf-8")

    assert find_violations(tmp_path) == ["test_x.py:12"], (
        "the gate did not report the bare skip it was built to report"
    )


def test_helper_is_exempt(tmp_path: Path) -> None:
    """The helper is the one file allowed to call ``pytest.skip``.

    The helper *is* the judgment, so it has to be able to skip.  The
    exemption is only worth anything if it is load-bearing, so this
    case also checks that the real helper really does skip -- otherwise
    the exemption could be protecting an empty file.
    """
    (tmp_path / HELPER_NAME).write_text(
        'import pytest\n\n\ndef _gate():\n    pytest.skip("not evidence")\n',
        encoding="utf-8",
    )
    assert find_violations(tmp_path) == [], (
        "the helper was reported as a violation; it owns the judgment"
    )

    helper_source = (E2E_DIR / HELPER_NAME).read_text(encoding="utf-8")
    assert _bare_skip_lines(helper_source), (
        f"{HELPER_NAME} does not call pytest.skip at all, so the "
        "exemption is protecting nothing"
    )


def test_the_gate_says_the_case_is_not_evidence() -> None:
    """The sentence the gate says has not been softened.

    A skip whose reason does not say the case is not evidence is a skip
    that reads like a pass.  The reason is the helper's to carry, and
    it is the reason the modules may not carry a skip of their own --
    so it is pinned here, where it cannot be edited quietly.
    """
    helper_source = (E2E_DIR / HELPER_NAME).read_text(encoding="utf-8")

    assert NOT_EVIDENCE in helper_source, (
        "the gate no longer says the case is not evidence, so a skip "
        "through it reads like a pass"
    )


def test_the_known_debt_names_files_that_exist() -> None:
    """The debt this gate tolerates is written in real file names.

    A ledger entry that names a file which is not there is a ledger
    entry nobody has to pay: the debt would sit in the table forever
    while the directory drifted.  So the table is checked against the
    directory it talks about.
    """
    for name in KNOWN_BARE_SKIPS:
        assert (E2E_DIR / name).is_file(), (
            f"the pinned debt names {name}, which is not in the directory; "
            "a debt nobody can pay is not a debt"
        )