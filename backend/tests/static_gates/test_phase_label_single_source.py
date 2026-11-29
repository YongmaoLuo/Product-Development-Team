"""The frontend must speak a phase in one way, out of one table.

Why this gate exists
--------------------
``frontend/app.js`` used to carry **two** phase tables of its own:

1. ``phaseLabel(status)`` — a five-entry map, used by the sidebar;
2. an inline map in the plans-listing template — the same five phases,
   spelled **differently**: ``interviewed`` was 「需求收集」 in the
   first and 「已访谈」 in the second.

Two tables for one vocabulary are two answers to one question, and the
page showed both: the same plan wore a different name depending on
which list the operator happened to be looking at.  The server already
owns the vocabulary — ``backend/plan_state.PHASE_LABELS``, read through
``plan_state.phase_label()`` — and the interfaces publish it: every row
carries the raw phase and its label side by side.  The frontend's job
is therefore to **combine** what it is given, not to decide what a
phase is called.

The rule
--------
* Exactly one function turns a phase into display text:
  ``formatPhase({phase, label})`` → ``「标签（相位）」``.
* The frontend keeps **no** phase→label table of its own — neither as a
  function nor as an inline object literal in a template.
* Every place that puts a phase on the screen goes through
  ``formatPhase``.

What is deliberately **not** forbidden
--------------------------------------
* ``phaseClass()`` — the CSS class of a phase.  It is a colour bucket,
  not a label, and it reads the **raw** phase.
* The conditionals and the ``data-*`` attributes — they decide *what*
  to show, so they read the raw phase too.
* The execution / verification **status** badges, whose maps are keyed
  by status names (``running``, ``paused``, ``not_started``, …) and not
  by plan phases, and the scheduler's **action** labels, which are
  keyed by action names (``promote``, ``start``, …).

Scan target
-----------
The frontend's JavaScript, read as source: these are shape gates, like
the rest of ``static_gates/`` — they run on a plain Python environment
with no JS toolchain, so they pin the contract in the source rather
than executing the page.  The phase vocabulary itself is read from
``backend/plan_state.py``, so the gate follows the server's table
instead of carrying a copy of it.

The server side is scanned too
------------------------------
The frontend is not the only place a second table can hide: a **route**
may carry its own phase→label map and publish it through a read model,
and the page then shows that route's word while every other surface
shows the server's.  So the same rule is checked over the whole
``backend/`` tree: the one table of phase labels is
``backend/plan_state.py``'s ``PHASE_LABELS``, and nothing else in
``backend/`` may hold a map from a phase code to a Chinese label.
"""

from __future__ import annotations

import ast
import re
from pathlib import Path


_REPO_ROOT = Path(__file__).resolve().parents[3]
_APP_JS = _REPO_ROOT / "frontend" / "app.js"
_FRONTEND_DIR = _REPO_ROOT / "frontend"
_PLAN_STATE = _REPO_ROOT / "backend" / "plan_state.py"

#: The frontend's own former phase vocabulary — the five bucket names
#: its two deleted maps were keyed by.  ``queued`` is a real phase and
#: comes from the server's table; the other four are buckets the
#: listing interface used to speak and the frontend still uses for the
#: CSS class of a plan.
_LEGACY_BUCKET_CODES = frozenset({"new", "interviewed", "prd", "reviewed"})

#: The label the server falls back to when it does not know a phase
#: (``plan_state.UNKNOWN_PHASE_LABEL``).  The frontend cannot import a
#: Python constant — there is no build step — so it carries its own
#: copy, and the two are pinned to the same string here.
_UNKNOWN_LABEL = "未知阶段"

#: The functions that put a phase on the screen, and where each of them
#: draws it.  Every one of them must reach its text through
#: ``formatPhase``.
_DISPLAY_FUNCTIONS = (
    ("renderSidebar", "侧边栏的相位条"),
    ("loadPlans", "计划列表的卡片"),
    ("schedulerCard", "调度页的卡片"),
    ("renderSchedulerTerminalPlans", "调度页的终态行"),
    ("renderProgressView", "计划详情的进度条"),
    ("schedulerSectionHtml", "计划详情的状态段"),
)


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
    function no matter what the body contains.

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


def _backend_phase_codes() -> set[str]:
    """Return the phase codes the server publishes.

    Read from ``backend/plan_state.py``'s ``PHASE_LABELS`` rather than
    copied into this file: a gate that carries its own copy of the
    vocabulary is the second table this gate exists to prevent, and it
    would go stale the day a phase is added.

    Raises :class:`AssertionError` when the table is missing or is no
    longer a literal — the gate then says so instead of quietly
    checking nothing.
    """
    tree = ast.parse(_source(_PLAN_STATE))
    for node in ast.walk(tree):
        if isinstance(node, ast.AnnAssign) and getattr(node.target, "id", None) == "PHASE_LABELS":
            table = ast.literal_eval(node.value)
            return {str(code) for code in table}
    raise AssertionError("backend/plan_state.py declares no PHASE_LABELS table")


def _phase_table_keys() -> set[str]:
    """Return every code a phase→label map may be keyed by."""
    return _backend_phase_codes() | set(_LEGACY_BUCKET_CODES)


def _split_entries(body: str) -> list[str]:
    """Split an object literal's body at its **top-level** commas.

    A value may itself contain commas — an array of action names, an
    object of nested labels — so the split has to know which commas
    are inside a value.  Commas inside a string are not separators
    either.
    """
    entries: list[str] = []
    current: list[str] = []
    depth = 0
    index = 0
    length = len(body)
    while index < length:
        char = body[index]
        if char in "\"'":
            quote = char
            current.append(char)
            index += 1
            while index < length:
                current.append(body[index])
                if body[index] == "\\" and index + 1 < length:
                    current.append(body[index + 1])
                    index += 2
                    continue
                if body[index] == quote:
                    index += 1
                    break
                index += 1
            continue
        if char in "{[(":
            depth += 1
        elif char in "}])":
            depth -= 1
        if char == "," and depth == 0:
            entries.append("".join(current))
            current = []
            index += 1
            continue
        current.append(char)
        index += 1
    tail = "".join(current)
    if tail.strip():
        entries.append(tail)
    return [entry.strip() for entry in entries if entry.strip()]


#: One ``key: value`` entry of an object literal.
_ENTRY = re.compile(
    r"^(?P<key>[A-Za-z_$][\w$]*|\"[^\"]*\"|'[^']*')\s*:\s*(?P<value>.*)$",
    re.DOTALL,
)

#: A string literal, quotes included.
_STRING_LITERAL = re.compile(
    r"^(?P<quote>[\"'])(?P<text>.*)(?P=quote)$", re.DOTALL
)

#: The CJK ranges a Chinese label is written in.
_CJK = re.compile(r"[　-〿一-鿿＀-￯]")

#: A flat object literal — no nested braces inside it.
_OBJECT_LITERAL = re.compile(r"\{([^{}]*)\}", re.DOTALL)


def _is_chinese_label(value: str) -> bool:
    """Is ``value`` a string literal holding Chinese text?"""
    literal = _STRING_LITERAL.match(value.strip())
    if literal is None:
        return False
    return bool(_CJK.search(literal.group("text")))


def phase_label_maps(source: str) -> list[str]:
    """Return one entry per phase→label map found in ``source``.

    A **phase map** is an object literal whose every entry is a phase
    code with a Chinese label as its value.  "Every entry" is what
    keeps the rule away from the maps that are not phase maps: the
    execution badge's ``{running: …, completed: …, paused: …}`` names
    *statuses*, and the scheduler's action matrix
    ``{queued: [ … ], executing: [ … ]}`` names *actions* — neither is
    a table of phase labels.
    """
    keys = _phase_table_keys()
    found: list[str] = []
    for match in _OBJECT_LITERAL.finditer(source):
        entries = _split_entries(match.group(1))
        if not entries:
            continue
        pairs: list[tuple[str, str]] = []
        for entry in entries:
            pair = _ENTRY.match(entry)
            if pair is None:
                pairs = []
                break
            key = pair.group("key").strip("\"'")
            pairs.append((key, pair.group("value")))
        if not pairs:
            continue
        if all(key in keys and _is_chinese_label(value) for key, value in pairs):
            found.append(" ".join(match.group(0).split()))
    return found


#: The one file in ``backend/`` that may carry a phase→label table.
#: It is the table itself: ``backend/plan_state.py``'s ``PHASE_LABELS``.
_SINGLE_TABLE_FILE = "backend/plan_state.py"

#: The Han range — a value is a Chinese label when it carries at least
#: one Han character.  This is the same range the acceptance scan uses,
#: so the gate and the criterion do not drift apart.
_HAN = re.compile(r"[一-鿿]")


def _backend_phase_label_tables() -> list[str]:
    """Return every file in ``backend/`` that carries a phase→label table.

    A **phase→label table** is a dict literal whose every key is a phase
    code the server publishes and whose every value is Chinese text.
    Both halves matter: a map keyed by statuses (``running``,
    ``paused``) or by actions (``promote``) is a different vocabulary
    and is left alone, and a map whose values are not Chinese is not a
    table of labels either.

    The scan reads the **source** of every module under ``backend/``.
    The tests are excluded — a test may quote the very table it is
    checking — and the virtualenv is excluded because it is not this
    repository's code.
    """
    codes = _backend_phase_codes()
    found: list[str] = []
    for path in sorted((_REPO_ROOT / "backend").rglob("*.py")):
        parts = path.relative_to(_REPO_ROOT).parts
        if "tests" in parts or ".venv" in parts:
            continue
        for node in ast.walk(ast.parse(_source(path))):
            if not isinstance(node, ast.Dict) or not node.keys:
                continue
            pairs: list[tuple[str, str]] = []
            for key, value in zip(node.keys, node.values):
                if not isinstance(key, ast.Constant) or not isinstance(key.value, str):
                    break
                if not isinstance(value, ast.Constant) or not isinstance(value.value, str):
                    break
                pairs.append((key.value, value.value))
            else:
                if pairs and all(key in codes for key, _ in pairs) and all(
                    _HAN.search(value) for _, value in pairs
                ):
                    found.append(str(path.relative_to(_REPO_ROOT)))
                    break
    return found


# ---------------------------------------------------------------------------
# Tests
# ---------------------------------------------------------------------------


def test_no_phase_label_function_in_frontend() -> None:
    """``phaseLabel()`` must be gone from the frontend.

    It was one of the two tables: five phases, five Chinese labels,
    kept in the browser and answering a question the server had already
    answered.  Whatever replaced it must be the **only** thing that
    turns a phase into text — which is why the next test looks for
    ``formatPhase`` by name.
    """
    for script in _frontend_scripts():
        source = _source(script)

        assert "phaseLabel(" not in source, (
            f"{script.name} still calls `phaseLabel(`. The frontend keeps "
            "no phase table of its own any more: the label arrives with "
            "the phase, and `formatPhase({phase, label})` is the one "
            "function that puts the two together."
        )

        assert not re.search(r"function\s+phaseLabel\b", source), (
            f"{script.name} still declares `function phaseLabel(...)`. The "
            "frontend keeps no phase table of its own any more — the "
            "label arrives with the phase."
        )


def test_no_inline_phase_map() -> None:
    """The frontend must carry no phase→label map of its own.

    The second table was an object literal written inside the plans
    template, and it disagreed with the first one about the same phase.
    A map keyed by a phase code is how that disagreement gets written;
    removing the two that were there is not enough, the shape has to
    be banned.

    Every JavaScript file the browser is served is scanned: a table
    that moved from ``app.js`` into a new file is the same table.
    """
    found: list[str] = []
    for script in _frontend_scripts():
        for entry in phase_label_maps(_source(script)):
            found.append(f"{script.name}: {entry}")

    assert not found, (
        "the frontend carries a phase→label map of its own:\n"
        + "\n".join(f"  {entry}" for entry in found)
        + "\nThe label is the server's — it arrives beside the phase, read "
        "from one table (`backend/plan_state.PHASE_LABELS`). The frontend "
        "combines what it is given (`formatPhase({phase, label})`); it "
        "does not decide what a phase is called."
    )


def test_format_phase_is_defined_and_used() -> None:
    """``formatPhase()`` must exist, and every phase display uses it.

    The one function that combines the two facts the server sends:

    * ``phase`` — the raw machine value, kept in the brackets so an
      operator can name the phase without guessing;
    * ``label`` — the Chinese label, read from the server's table.

    A display position that does not go through it is a display
    position that invented its own wording — which is exactly what the
    two deleted tables did.
    """
    source = _source(_APP_JS)

    assert re.search(r"function\s+formatPhase\s*\(", source), (
        "frontend/app.js does not declare `function formatPhase(...)`. The "
        "one function that combines the phase and its label is what "
        "replaces the two tables the frontend used to carry."
    )

    for name, where in _DISPLAY_FUNCTIONS:
        body = _strip_comments(_function_body(source, name))
        assert "formatPhase(" in re.sub(r"\s+", "", body), (
            f"{name}() does not put the phase on the screen through "
            f"formatPhase() — {where} would show a phase that was worded "
            "by the frontend instead of by the server."
        )


def test_the_fallback_label_is_the_servers_fallback_label() -> None:
    """「未知阶段」 must be the same word on both sides of the wire.

    A phase nobody knows is labelled 「未知阶段」 by the server
    (``plan_state.UNKNOWN_PHASE_LABEL``).  The frontend carries its own
    copy of that word — there is no build step that could import a
    Python constant — and the two must not drift: one page showing
    「未知阶段」 and another showing 「未知状态」 for the same phase is
    the drift this whole change is about.
    """
    assert f'UNKNOWN_PHASE_LABEL = "{_UNKNOWN_LABEL}"' in _source(_PLAN_STATE), (
        f"backend/plan_state.py no longer spells the unknown-phase label "
        f"{_UNKNOWN_LABEL!r}; the frontend's copy has to be updated with "
        "it."
    )

    body = _function_body(_source(_APP_JS), "formatPhase")
    assert _UNKNOWN_LABEL in body, (
        f"formatPhase() does not fall back to {_UNKNOWN_LABEL!r} when the "
        "row carries no label. The server's own fallback word is the one "
        "the page must use."
    )


def test_the_scanner_notices_a_phase_map() -> None:
    """A guard for the gate itself.

    It pins that ``phase_label_maps()`` really reads the source.  A
    refactor that broke the scan would let every real second table
    through unchallenged, and the gate would still be green.
    """
    synthetic = 'const PHASES = { queued: "排队中", executing: "执行中" };\n'

    assert phase_label_maps(synthetic), (
        "phase_label_maps() found nothing in a synthetic source that "
        "carries a two-entry phase map. The scanner is no longer reading "
        "the source — fix it before trusting any PASS."
    )


def test_the_scanner_ignores_maps_that_are_not_phase_maps() -> None:
    """A guard for the gate itself — and for its reach.

    The frontend has maps that are **not** phase maps: the execution
    badge's statuses, the verification badge's statuses, the
    scheduler's action matrix and its action labels.  A gate that
    flagged those would be a gate nobody could satisfy, so the rule
    must leave them alone.
    """
    synthetic = (
        'const EXEC = { running: "执行中", completed: "已完成", failed: "失败", '
        'stopped: "已停止", paused: "已暂停", not_started: "未开始" };\n'
        'const VERIFY = { pending: "未开始", running: "验证中", passed: "已通过", '
        'failed: "验证失败", loop_stopped: "循环停止" };\n'
        'const ACTIONS = { queued: ["promote", "start"], executing: ["pause"] };\n'
        'const ACTION_LABELS = { failed: { start: "重新排队执行" } };\n'
    )

    assert not phase_label_maps(synthetic), (
        "phase_label_maps() flagged a map that is not a phase map: "
        f"{phase_label_maps(synthetic)}. The execution and verification "
        "badges label *statuses* and the scheduler labels *actions*; a "
        "gate that flagged those could never be satisfied."
    )


def test_the_backend_keeps_one_phase_label_table() -> None:
    """The server keeps **one** phase→label table.

    The frontend used to be the only place a second table could hide,
    but a **route** can carry one too: a route that answers the
    operator in its own words publishes them through its read model,
    and the page then shows that route's word while every other
    surface shows the server's.  Nobody notices the drift — the two
    tables agree until the day somebody changes a word in one of them,
    and then only that route's page moves.

    So the whole ``backend/`` tree is scanned, and the one file allowed
    to hold a phase→label table is ``backend/plan_state.py`` — the table
    itself.
    """
    found = _backend_phase_label_tables()

    assert found == [_SINGLE_TABLE_FILE], (
        "the backend carries a phase→label table outside "
        f"{_SINGLE_TABLE_FILE}: {found}. The one table of phase labels "
        "is `backend/plan_state.PHASE_LABELS`; a route that needs a "
        "label reads it through `plan_state.phase_label()` (or "
        "`routes.plans._phase_label`), so the same phase cannot be "
        "labelled two ways in two endpoints."
    )
