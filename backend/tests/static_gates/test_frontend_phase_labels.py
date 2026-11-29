"""The frontend must consume the server's phase label, not own one.

Why this gate exists
--------------------
The frontend used to keep a phase table of its own — and keep **two**
of them.  ``phaseLabel()`` mapped ``interviewed`` to 「需求收集」 and
the map written into the plans template mapped the same phase to
「已访谈」, so the page answered one question with two words
depending on which list the operator was looking at.

The server owns the vocabulary: ``backend/plan_state.PHASE_LABELS``,
read through ``plan_state.phase_label()``, and the interfaces publish
it — a listing row and a status row carry ``phase`` (the raw machine
value) beside ``label`` (its Chinese label).  The frontend's job is to
combine the two, not to decide what a phase is called.

The rule
--------
* The frontend carries **no** phase→label table — neither the old
  ``phaseLabel()`` nor an inline map in a template.
* Every display position puts the phase on the screen through
  ``formatPhase({phase, label})``, reading the label the server sent.
* The **programmatic** uses of a phase keep reading the raw value:
  ``phaseClass()``'s colour, the conditionals that route a plan to a
  view, and the ``data-*`` attributes.

What still has to hold
----------------------
The waiting phase is ``queued`` — the backend merged ``ready`` into it
— and the frontend must keep speaking it:

* ``phaseClass()`` knows ``queued`` (and does not name the merged-away
  ``ready``), so a queued plan gets its own colour;
* a queued plan opens on the tasks view;
* a queued plan may start the verification branch;
* the stylesheet styles ``.phase-queued``.

The same rule, one step further
------------------------------
The execution phases — ``running``, ``failed``, ``completed``,
``stopped``, ``verification``, ``conflict`` and ``archived`` — are
named in the sidebar as well. A plan in one of them used to render as
the raw English word (``running``) and to fall back to the grey used
for phases nobody knows (``phase-default``): the operator was shown
``running`` where every other surface said 「执行中」.

The rules below pin the **phase code** the frontend branches on and
styles — the code is program state, and the PRD allows it — the colour
that code wears, and the fact that the colours are the sheet's own
variables: a colour spelled with a variable the sheet does not define
is an unstyled pill, and it looks like a phase nobody knows.  The
**Chinese word** is not among them: that is the server's, and the gate
checks that the server's one table names every phase it knows while
the frontend keeps no second copy of it.

Scan target
-----------
``frontend/app.js`` and ``frontend/style.css``, read as source.  These
are shape gates, like the rest of ``static_gates/``: they run on a
plain Python environment with no JS toolchain, so they pin the contract
in the source rather than executing the page.

The general "no second phase table" rule lives in the sibling gate
``test_phase_label_single_source.py``; this file is the frontend's
side of the contract — what the frontend does with the label the
server sent.
"""

from __future__ import annotations

import ast
import re
from pathlib import Path


_REPO_ROOT = Path(__file__).resolve().parents[3]
_APP_JS = _REPO_ROOT / "frontend" / "app.js"
_FRONTEND_DIR = _REPO_ROOT / "frontend"
_STYLE_CSS = _REPO_ROOT / "frontend" / "style.css"
_PLAN_STATE = _REPO_ROOT / "backend" / "plan_state.py"

#: The label the server falls back to when it does not know a phase
#: (``plan_state.UNKNOWN_PHASE_LABEL``).  The frontend cannot import a
#: Python constant — there is no build step — so it carries its own
#: copy, and the two are pinned to the same string here.
_UNKNOWN_LABEL = "未知阶段"

#: A label must carry at least one Han character: an English label is
#: the raw phase value written down again, which is the failure this
#: gate exists to keep out.
_HAS_HAN = re.compile(r"[一-鿿]")

#: The entries of the two tables the frontend used to carry.  Each one
#: is a phase code followed by the Chinese label the frontend gave it.
#: The two tables disagreed about ``interviewed``, so both spellings are
#: listed here — neither may come back.
_OLD_FRONTEND_MAP_ENTRIES = (
    'new: "新建"',
    'interviewed: "需求收集"',
    'interviewed: "已访谈"',
    'prd: "PRD已生成"',
    'prd: "已生成PRD"',
    'reviewed: "审阅中"',
    'reviewed: "已审阅"',
    'queued: "排队中"',
)

#: The functions that put a phase on the screen.  Each of them must
#: reach its text through ``formatPhase()``, reading the label the
#: server sent with the phase.
_DISPLAY_FUNCTIONS = (
    ("renderSidebar", "侧边栏的相位条"),
    ("loadPlans", "计划列表的卡片"),
    ("schedulerCard", "调度页的卡片"),
    ("renderSchedulerTerminalPlans", "调度页的终态行"),
    ("renderProgressView", "计划详情的进度条"),
    ("schedulerSectionHtml", "计划详情的状态段"),
)

#: The phases a plan spends the rest of its life in, as **codes**.
#:
#: These are the words the frontend branches on and the words the CSS
#: class is spelled with — the phase code is program state, not a
#: label, and the PRD allows it.  The **Chinese** word each phase wears
#: is the server's alone: it arrives beside the phase, read from the
#: one table (``backend/plan_state.PHASE_LABELS``).  A copy of that
#: table here would be the second wording this gate exists to prevent.
_EXECUTION_PHASE_CODES = (
    "running",
    "failed",
    "completed",
    "stopped",
    "verification",
    "conflict",
    "archived",
)

#: The colour each of those phases wears in the sidebar pill, spelled
#: with the variables the sheet already defines. A phase with no rule
#: of its own falls back to ``phase-default`` — the grey used for
#: phases nobody knows — so a plan in the middle of a run would look
#: exactly like a plan nobody has heard of.
_EXECUTION_PHASE_COLOURS = {
    "running": ("var(--primary-bg)", "var(--primary)"),
    "failed": ("var(--danger-bg)", "var(--danger)"),
    "completed": ("var(--success-bg)", "var(--success)"),
    "stopped": ("var(--warning-bg)", "var(--warning)"),
    "verification": ("var(--info-bg)", "var(--info)"),
    "conflict": ("var(--danger-bg)", "var(--danger)"),
    "archived": ("var(--surface2)", "var(--text-dim)"),
}


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _source(path: Path) -> str:
    """Return the text of ``path`` as UTF-8.

    ``errors="replace"`` keeps a stray byte from turning a shape gate
    into an unhandled ``UnicodeDecodeError`` — a gate that dies on a
    malformed byte reports nothing useful about the contract it was
    written to protect.
    """
    return path.read_text(encoding="utf-8", errors="replace")


def _frontend_scripts() -> list[Path]:
    """Return every JavaScript file the browser is served."""
    return sorted(_FRONTEND_DIR.glob("*.js"))


def _function_body(source: str, name: str) -> str:
    """Return the body text of the top-level ``function name(...)``.

    The body ends at the first line that is exactly ``}`` — the file's
    top-level functions close at column zero, so that line ends the
    function no matter what the body contains.  Brace counting would be
    the alternative, and it miscounts the template literals this file
    is full of.

    Raises :class:`AssertionError` when the declaration is absent, so a
    rename that nobody updates the gate with fails loudly instead of
    matching nothing and passing.
    """
    pattern = re.compile(
        r"^(?:async\s+)?function\s+" + re.escape(name) + r"\s*\([^)]*\)",
        re.MULTILINE,
    )
    match = pattern.search(source)
    assert match is not None, f"function {name}() not found in the source"
    lines = source[match.end() :].splitlines()
    collected: list[str] = []
    for line in lines:
        if line.rstrip() == "}":
            return "\n".join(collected)
        collected.append(line)
    raise AssertionError(f"unterminated function {name}()")


def _strip_comments(body: str) -> str:
    """Return ``body`` without its comments.

    A comment may *name* the function it talks about — "the phase is put
    on the screen through ``formatPhase()``" — and naming it is not
    calling it.  A gate that reads the comments along with the code
    would be satisfied by a sentence, so a renderer that fell back to
    the raw phase would still pass: the gate would have teeth only
    against a renderer that never mentions the function at all.

    Only whole-line comments and block comments are removed: they are
    the two shapes this file's comments take, and leaving a trailing
    comment in place keeps the removal from touching string literals
    that happen to contain ``//``.
    """
    without_block = re.sub(r"/\*.*?\*/", "", body, flags=re.DOTALL)
    return "\n".join(
        line for line in without_block.splitlines() if not line.strip().startswith("//")
    )


def _guard_condition(body: str, call: str) -> str:
    """Return the ``else if (...)`` condition that guards ``call``.

    The condition is the nearest preceding line that opens a branch —
    the branch that decides *which view* a plan opens on. Returns the
    raw line so the caller can read both phase names off it.
    """
    lines = body.splitlines()
    for index, line in enumerate(lines):
        if call not in line:
            continue
        for previous in range(index - 1, -1, -1):
            stripped = lines[previous].strip()
            if stripped.startswith("} else if") or stripped.startswith("else if"):
                return stripped
    raise AssertionError(f"no branch found guarding {call!r}")


def _css_rule_bodies(css: str, class_name: str) -> list[str]:
    """Return the declaration bodies of every rule selecting ``class_name``.

    A rule may be written on its own (``.phase-queued { ... }``) or
    share a selector with its sibling (``.phase-ready, .phase-queued {
    ... }``); both are found, and both count as "this class is styled".
    """
    bodies: list[str] = []
    for match in re.finditer(r"([^{}]+)\{([^{}]*)\}", css):
        selector = match.group(1)
        if class_name in selector:
            bodies.append(match.group(2))
    return bodies


def _declarations(body: str) -> set[str]:
    """Return the normalised declarations of a CSS rule body."""
    return {
        " ".join(declaration.split())
        for declaration in body.split(";")
        if declaration.strip()
    }


def _root_variables(css: str) -> set[str]:
    """Return the custom properties the sheet defines in ``:root``.

    A colour spelled with a variable the sheet does not define is not
    a colour: the browser drops the declaration and the pill renders
    unstyled — which is what a phase nobody knows looks like anyway.

    Raises :class:`AssertionError` when the sheet has no ``:root``
    block, so a renamed selector fails loudly instead of matching
    nothing and passing.
    """
    match = re.search(r":root\s*\{([^}]*)\}", css)
    assert match is not None, (
        "style.css has no :root block, so it defines no custom "
        "properties and no phase rule can be spelled with one."
    )
    return set(re.findall(r"(--[A-Za-z0-9_-]+)\s*:", match.group(1)))


def _server_module() -> ast.Module:
    """Return the parsed source of ``backend/plan_state.py``."""
    return ast.parse(_source(_PLAN_STATE))


def _server_phase_labels() -> dict[str, str]:
    """Return the server's one phase→label table.

    Read from ``backend/plan_state.py``'s ``PHASE_LABELS`` rather than
    copied into this file: a gate that carries its own copy of the
    vocabulary is the second table this gate exists to prevent, and it
    would go stale the day a phase is added.

    Raises :class:`AssertionError` when the table is missing or is no
    longer a literal — the gate then says so instead of quietly
    checking nothing.
    """
    for node in ast.walk(_server_module()):
        if isinstance(node, ast.AnnAssign) and getattr(node.target, "id", None) == "PHASE_LABELS":
            table = ast.literal_eval(node.value)
            return {str(code): str(label) for code, label in table.items()}
    raise AssertionError("backend/plan_state.py declares no PHASE_LABELS table")


def _server_valid_phases() -> list[str]:
    """Return the phase vocabulary the server publishes.

    Read from ``backend/plan_state.py``'s ``VALID_PHASES`` — the list of
    phases a plan may be in.  Every one of them must have a label of
    its own; a phase with no label is a phase the page shows as
    「未知阶段」.
    """
    for node in ast.walk(_server_module()):
        if isinstance(node, ast.Assign):
            targets = [getattr(t, "id", None) for t in node.targets]
            if "VALID_PHASES" in targets and isinstance(node.value, ast.List):
                return [str(item) for item in ast.literal_eval(node.value)]
        if isinstance(node, ast.AnnAssign) and getattr(node.target, "id", None) == "VALID_PHASES":
            if isinstance(node.value, ast.List):
                return [str(item) for item in ast.literal_eval(node.value)]
    raise AssertionError("backend/plan_state.py declares no VALID_PHASES list")


# ---------------------------------------------------------------------------
# Tests
# ---------------------------------------------------------------------------


def test_frontend_consumes_server_label() -> None:
    """The frontend must show the label the server sent.

    Two halves, and both matter:

    * the frontend keeps **no** phase label of its own — the old
      tables are gone, and the way they were written (a phase code
      followed by a Chinese label) may not come back;
    * every place that shows a phase reads the **server's** label and
      puts it on the screen through ``formatPhase()``, so the phase
      reads the same in every list and in every detail.

    A display position that does not read the server's label is a
    display position that made the label up — which is how one plan
    came to be called 「需求收集」 in the sidebar and 「已访谈」 in the
    plan list.
    """
    source = _source(_APP_JS)

    for script in _frontend_scripts():
        text = _source(script)
        for entry in _OLD_FRONTEND_MAP_ENTRIES:
            assert entry not in text, (
                f"{script.name} carries `{entry}` — a phase label of the "
                "frontend's own. The label is the server's: it arrives "
                "beside the phase, read from one table "
                "(`backend/plan_state.PHASE_LABELS`), and the frontend "
                "combines the two in `formatPhase({phase, label})`."
            )

    for name, where in _DISPLAY_FUNCTIONS:
        body = _strip_comments(_function_body(source, name))
        flat = re.sub(r"\s+", "", body)

        assert "formatPhase(" in flat, (
            f"{name}() does not put the phase on the screen through "
            f"formatPhase() — {where} would show a phase worded by the "
            "frontend instead of by the server."
        )

        assert re.search(r"\blabel\b", body), (
            f"{name}() never reads a label — {where} has nothing to show "
            "but the raw phase. The label arrives with the phase; read it."
        )


def test_phase_class_knows_queued() -> None:
    """``phaseClass('queued')`` must be ``phase-queued``, not the default.

    The class carries the colour. A phase that is not in the ``known``
    list falls back to ``phase-default`` — the grey used for phases
    nobody knows. The enumeration must not name ``ready``: the waiting
    phase is ``queued`` now, and a phase nobody reports gets no colour.

    The class is a **colour**, not a label: it reads the raw phase and
    says nothing about what the phase is called.
    """
    body = _function_body(_source(_APP_JS), "phaseClass")

    match = re.search(r"known\s*=\s*\[(.*?)\]", body, re.DOTALL)
    assert match is not None, (
        "phaseClass() no longer declares its `known` list of phases; the "
        "gate cannot tell which phases get their own colour."
    )

    known = match.group(1)
    assert '"queued"' in known or "'queued'" in known, (
        "phaseClass() does not know the `queued` phase, so a queued plan "
        "falls back to `phase-default` — the grey used for unknown "
        "phases."
    )

    assert '"ready"' not in known and "'ready'" not in known, (
        "phaseClass() still lists `ready` as a known phase; the phase "
        "enumeration must not name the merged-away word."
    )


def test_tasks_view_branch_accepts_queued() -> None:
    """A queued plan must open on the tasks view.

    The branch that routes a plan to the tasks view is keyed on the
    phase. With only ``ready`` in it, a plan that is queued for
    execution falls through to the interview screen — the operator
    resumes a plan that is waiting to start and lands on a screen that
    asks them to re-interview it.

    ``ready`` stays in the branch: a plan row written before the merge
    still reads ``ready``, and the read path only normalises the
    vocabulary for the *backend*'s own checks.

    The branch is a **conditional**, not a display: it reads the raw
    phase, and that is exactly right — it decides which view to open,
    not what the phase is called.
    """
    body = _function_body(_source(_APP_JS), "resumePlan")
    condition = _guard_condition(body, "showTasksView(")

    assert '"queued"' in condition, (
        "the branch that routes a plan to the tasks view does not accept "
        "`queued`, so a queued plan opens on the interview screen. The "
        "waiting phase is `queued` now."
    )

    assert '"ready"' in condition, (
        "the tasks-view branch dropped `ready`. A plan row written "
        "before the merge still reads `ready`, and it must still reach "
        "the tasks view."
    )


def test_tasks_view_branch_accepts_execution_terminal_phases() -> None:
    """A failed or stopped plan must open on the tasks view.

    ``failed`` and ``stopped`` are the **execution** terminal phases:
    the plan ran, and the run ended.  Where it ended and why is exactly
    what the operator opened the plan to see — the verification panel
    carries the stop reason, the round counter, the results and the
    repair list.  A plan whose verdict is already written down is not a
    plan that needs re-interviewing.

    Routing these two phases to the interview screen hides all of it:
    the operator lands on a chat window and is asked to describe the
    requirement again, while the stop reason stays in the database.  The
    interview fallback is for the plans that really have no later stage
    to look at.
    """
    body = _function_body(_source(_APP_JS), "resumePlan")
    condition = _guard_condition(body, "showTasksView(")

    assert '"failed"' in condition, (
        "the branch that routes a plan to the tasks view does not accept "
        "`failed`, so a failed plan opens on the interview screen and the "
        "verification panel — the stop reason and the result — stays out "
        "of sight."
    )

    assert '"stopped"' in condition, (
        "the branch that routes a plan to the tasks view does not accept "
        "`stopped`, so a stopped plan opens on the interview screen. A "
        "stopped run is the one the operator most needs to look at."
    )


def test_can_start_verification_includes_queued() -> None:
    """A queued plan must be able to start the verification branch.

    ``canStartVerification`` decides whether the verification panel is
    shown for a plan that has not started verifying yet. With
    ``ready`` alone in the list, a queued plan is a plan the operator
    cannot verify from the UI — the panel stays hidden even though the
    plan is exactly in the state that is allowed to start.
    """
    body = _function_body(_source(_APP_JS), "resumeVerificationPanel")

    match = re.search(r"canStartVerification\s*=\s*(.+)", body)
    assert match is not None, (
        "resumeVerificationPanel() no longer computes "
        "`canStartVerification`; the gate cannot tell which phases may "
        "start the verification branch."
    )

    expression = match.group(1)
    assert '"queued"' in expression, (
        "`canStartVerification` does not include `queued`, so the "
        "verification panel stays hidden for a plan that is queued and "
        "therefore allowed to start verifying."
    )

    assert '"executing"' in expression, (
        "`canStartVerification` lost `executing`. A running plan is "
        "still allowed to start the verification branch."
    )


def test_style_has_phase_queued_class() -> None:
    """``.phase-queued`` must be styled, and it must look like ready.

    ``phaseClass`` puts the class on the sidebar pill, and the sheet
    has one rule per phase. Without a ``.phase-queued`` rule the pill
    falls back to no background at all — a chip that reads as
    unstyled rather than as the waiting phase.

    The colours are the ones ``.phase-ready`` uses: the two words name
    the same situation, and a plan should not change colour because it
    was written before the merge.
    """
    css = _source(_STYLE_CSS)

    queued_bodies = _css_rule_bodies(css, ".phase-queued")
    assert queued_bodies, (
        "style.css has no .phase-queued rule; the queued pill renders "
        "unstyled."
    )

    ready_bodies = _css_rule_bodies(css, ".phase-ready")
    assert ready_bodies, (
        "style.css has no .phase-ready rule; there is nothing for "
        ".phase-queued to reuse."
    )

    queued = {declaration for body in queued_bodies for declaration in _declarations(body)}
    ready = {declaration for body in ready_bodies for declaration in _declarations(body)}

    assert queued == ready, (
        ".phase-queued does not use .phase-ready's colours. The two "
        f"words name the same situation; expected {sorted(ready)}, got "
        f"{sorted(queued)}."
    )


def test_phase_label_names_the_execution_phases() -> None:
    """The execution phases are named by the server's one table.

    The frontend used to keep its own copy of the map — the phase code
    and the Chinese word side by side — and the copy was already wrong
    when the gate was written: it said 「执行中」 for ``running``, a
    phase the server does not publish (the server says ``executing``),
    so the sidebar could name a phase that no plan is ever in, and
    leave the phase that plans really are in to be read as the raw
    English word.

    The Chinese word a phase wears is now the server's alone: it
    arrives beside the phase, read from the one table
    (``backend/plan_state.PHASE_LABELS``).  Three facts make that true,
    and all three are pinned here:

    * **the frontend owns no table** — ``frontend/app.js`` declares no
      ``phaseLabel()`` and calls none, so there is no reader of a
      second wording;
    * **there is one way to put a phase on the screen** —
      ``formatPhase()`` is the only function that combines a phase
      with its label, and every display position goes through it;
    * **the server's table names every phase it knows** — each label
      is non-empty, is Chinese, and is not the 「未知阶段」 fallback, so
      no phase a plan can be in is displayed as 「未知阶段」.
    """
    source = _source(_APP_JS)

    # 1. The frontend owns no phase table, and no reader of one.
    for script in _frontend_scripts():
        text = _source(script)

        assert "phaseLabel(" not in text, (
            f"{script.name} calls `phaseLabel(`. The frontend keeps no "
            "phase table of its own any more: the label arrives with "
            "the phase, and `formatPhase({phase, label})` is the one "
            "function that puts the two together."
        )

        assert not re.search(r"function\s+phaseLabel\b", text), (
            f"{script.name} declares `function phaseLabel(...)`. The "
            "frontend keeps no phase table of its own any more — the "
            "label arrives with the phase."
        )

    # 2. There is one way to put a phase on the screen.
    declarations = sum(
        len(re.findall(r"function\s+formatPhase\s*\(", _source(script)))
        for script in _frontend_scripts()
    )
    assert declarations == 1, (
        "the frontend declares "
        f"{declarations} `formatPhase(...)` functions; the phase's label "
        "must be composed in one place, or two places may compose it "
        "differently."
    )

    for name, where in _DISPLAY_FUNCTIONS:
        body = _strip_comments(_function_body(source, name))
        assert "formatPhase(" in re.sub(r"\s+", "", body), (
            f"{name}() does not put the phase on the screen through "
            f"formatPhase() — {where} would show a phase worded by the "
            "frontend instead of by the server."
        )

    # 3. The server's one table names every phase it knows.
    labels = _server_phase_labels()
    valid_phases = _server_valid_phases()

    missing = [phase for phase in valid_phases if phase not in labels]
    assert not missing, (
        f"these server phases have no label of their own: {missing}. A "
        "phase with no label is displayed as 「未知阶段」, so the operator "
        "reads the fallback where the phase's own word should be."
    )

    for phase, label in sorted(labels.items()):
        assert label.strip(), (
            f"phase {phase!r} has an empty label; it would be displayed "
            "as 「未知阶段」."
        )

        assert label != _UNKNOWN_LABEL, (
            f"phase {phase!r} is labelled 「{_UNKNOWN_LABEL}」 — the "
            "server's fallback for a phase nobody knows. A phase the "
            "server knows needs a word of its own."
        )

        assert _HAS_HAN.search(label), (
            f"phase {phase!r} is labelled {label!r}; a label must be "
            "Chinese, or the page shows the raw phase value."
        )


def test_phase_class_knows_the_execution_phases() -> None:
    """Every execution phase must have a class of its own.

    The class carries the colour. A phase that is not in the ``known``
    list falls back to ``phase-default`` — the grey used for phases
    nobody knows — so a plan that is running looks exactly like a plan
    the page has never heard of.
    """
    body = _function_body(_source(_APP_JS), "phaseClass")

    match = re.search(r"known\s*=\s*\[(.*?)\]", body, re.DOTALL)
    assert match is not None, (
        "phaseClass() no longer declares its `known` list of phases; the "
        "gate cannot tell which phases get their own colour."
    )

    known = match.group(1)
    for phase in _EXECUTION_PHASE_CODES:
        assert f'"{phase}"' in known, (
            f"phaseClass() does not know the `{phase}` phase, so a plan "
            "in that phase falls back to `phase-default` — the grey "
            "used for unknown phases."
        )


def test_style_has_a_colour_for_every_execution_phase() -> None:
    """Every execution phase must be styled, in the sheet's own colours.

    Without a rule of its own the pill has no background at all: an
    unstyled chip that reads as a phase nobody knows. The colours are
    pinned to the variables the sheet already defines — the running
    phase in the primary colour, a failure and a conflict in the
    danger colour, a finished plan in the success colour, a stopped
    run in the warning colour, verification in the info colour, and an
    archived plan in the grey.

    The variables are checked against ``:root``: a colour spelled with
    a variable the sheet does not define is dropped by the browser, so
    the pill would render unstyled while the rule still reads as a
    colour.
    """
    css = _source(_STYLE_CSS)
    variables = _root_variables(css)

    for phase, (background, colour) in _EXECUTION_PHASE_COLOURS.items():
        bodies = _css_rule_bodies(css, f".phase-{phase}")
        assert bodies, (
            f"style.css has no .phase-{phase} rule; the {phase} pill "
            "renders unstyled."
        )

        declarations = {
            declaration for body in bodies for declaration in _declarations(body)
        }
        expected = {f"background: {background}", f"color: {colour}"}
        assert declarations == expected, (
            f".phase-{phase} does not wear the colours the phase wears "
            f"in the rest of the sheet; expected {sorted(expected)}, got "
            f"{sorted(declarations)}."
        )

        for used in re.findall(r"var\(\s*(--[A-Za-z0-9_-]+)", " ".join(declarations)):
            assert used in variables, (
                f".phase-{phase} is spelled with `{used}`, which "
                "style.css does not define in :root. The browser drops "
                "the declaration and the pill renders unstyled."
            )
