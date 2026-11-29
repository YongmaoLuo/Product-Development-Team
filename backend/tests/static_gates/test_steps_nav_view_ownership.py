"""The step indicator belongs to the views that create a plan.

Why this gate exists
--------------------
``#steps-nav`` is the step indicator: 「1 需求收集 2 PRD 3 PRD 审阅
4 任务」.  It sits in ``<main>``, above every view, and ``show()``
used to switch **only** the ``.view`` elements — the step indicator
was never part of that switch.  So the scheduler page, which creates
no plan, showed the four steps of a plan that was not being created,
and so did the plan list.

The component is not removed; what changed is who owns its
visibility.  The ownership is **declared** — a view table says which
views show the steps — and ``show()`` is the **only switch** that
reads it.  A view that is not in the table shows no steps: an unknown
view is not known to be a creation-phase view, so it does not claim
the steps.

What this gate pins
-------------------
1. The view table declares exactly the six views it may declare, and
   says for each of them whether the steps are shown.
2. ``show()`` is the only switch: no other function touches the step
   indicator, and none of the scheduler's own renderers touches it
   either.
3. ``renderSteps()`` still writes the same steps, in the same order —
   the ownership of the component changed, its content did not.
4. A view key that is not in the table shows no steps.

Scan target
-----------
``frontend/app.js``, read as source.  This is a shape gate, like the
rest of ``static_gates/``: it runs on a plain Python environment with
no JS toolchain, so it pins the contract in the source rather than
executing the page.
"""

from __future__ import annotations

import re
from pathlib import Path


_REPO_ROOT = Path(__file__).resolve().parents[3]
_APP_JS = _REPO_ROOT / "frontend" / "app.js"

#: The view table, as it must be declared: a view key says whether
#: that view shows the step indicator.  The four creation-phase views
#: own the steps; the plan list and the scheduler own none.
_EXPECTED_VIEW_TABLE = {
    "interview": True,
    "prd": True,
    "prd_review": True,
    "tasks": True,
    "plans": False,
    "scheduler": False,
}

#: The steps, in the order ``renderSteps()`` writes them.  The
#: architecture and the test review step are conditional — the
#: frontend appends them when the plan's flags say so — so the pinned
#: order is the source order, not a rendered one.
_EXPECTED_STEP_LABELS = (
    "需求收集",
    "PRD",
    "PRD审阅",
    "架构审阅",
    "测试审阅",
    "任务",
)

#: The ``data-step`` keys, in the same order.  The click handler
#: routes on them, so they are part of the step contract too.
_EXPECTED_STEP_KEYS = (
    "interview",
    "prd",
    "review",
    "arch-review",
    "test-review",
    "tasks",
)

#: Words that must not become a step.  The step indicator walks the
#: *creation* of a plan; the execution, the verification and the
#: repair are the scheduler's business and are not steps of a plan
#: being created.
_FORBIDDEN_STEP_WORDS = ("执行", "验证", "修复")

#: A top-level function declaration.  The file's functions are all
#: declared at column zero, which is what makes the body scan below
#: reliable.
_FUNCTION_DECL = re.compile(
    r"^(?:async\s+)?function\s+([A-Za-z_$][\w$]*)\s*\(", re.MULTILINE
)

#: One entry of a JS object literal: the key is bare or quoted, the
#: value is a literal.
_OBJECT_ENTRY = re.compile(
    r'(?:"(?P<qkey>[^"]*)"|(?P<bkey>[A-Za-z_$][\w$]*))'
    r"\s*:\s*"
    r'(?P<value>"[^"]*"|true|false|[^,\n]+)'
)


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _source(path: Path) -> str:
    """Return the text of ``path`` as UTF-8.

    ``errors="replace"`` keeps a stray byte from turning a shape gate
    into an unhandled ``UnicodeDecodeError``.
    """
    return path.read_text(encoding="utf-8", errors="replace")


def _functions(source: str) -> dict[str, str]:
    """Return the body of every top-level function, keyed by name.

    The body ends at the first line that is exactly ``}`` — the
    file's top-level functions close at column zero, so that line ends
    the function no matter what the body contains.  Brace counting
    would be the alternative, and it miscounts the template literals
    this file is full of.

    Raises :class:`AssertionError` when a declaration is unterminated,
    so a rewrite that breaks the shape fails loudly instead of
    matching nothing and passing.
    """
    bodies: dict[str, str] = {}
    for match in _FUNCTION_DECL.finditer(source):
        name = match.group(1)
        collected: list[str] = []
        for line in source[match.end() :].splitlines():
            if line.rstrip() == "}":
                break
            collected.append(line)
        else:
            raise AssertionError(f"unterminated function {name}()")
        bodies[name] = "\n".join(collected)
    return bodies


def _js_object(source: str, name: str) -> dict[str, str]:
    """Return the entries of the JS object literal ``name``.

    The value of every entry is its **source text** — ``"true"`` for
    a boolean, ``"interview"`` for a string — so the caller decides
    what a value means.
    """
    match = re.search(
        r"(?:const|let|var)\s+" + re.escape(name) + r"\s*=\s*\{", source
    )
    assert match is not None, (
        f"{name} is not declared as an object literal in the source — the "
        "step indicator's ownership is supposed to be declared, not "
        "decided at each call site."
    )

    start = match.end() - 1
    depth = 0
    end = None
    for index in range(start, len(source)):
        char = source[index]
        if char == "{":
            depth += 1
        elif char == "}":
            depth -= 1
            if depth == 0:
                end = index
                break
    assert end is not None, f"unterminated object literal {name}"

    entries: dict[str, str] = {}
    for entry in _OBJECT_ENTRY.finditer(source[start + 1 : end]):
        key = entry.group("qkey")
        if key is None:
            key = entry.group("bkey")
        entries[key] = entry.group("value").strip()
    return entries


def _unquote(value: str) -> str:
    """Return the string a quoted JS literal holds.

    The value of a table entry is its source text, so a string entry
    arrives with its quotes still on it.  The replay below compares
    keys, not source text, so the quotes come off first.
    """
    if len(value) >= 2 and value.startswith('"') and value.endswith('"'):
        return value[1:-1]
    return value


def _lookup_function(bodies: dict[str, str]) -> str:
    """Return the name of the function that reads the view table.

    The table is read in exactly one place — the lookup that answers
    "does this view show the steps".  Two readers would mean two
    answers to the same question, so the gate insists on one.
    """
    readers = [
        name
        for name, body in bodies.items()
        if "VIEW_STEPS_VISIBLE[" in body
    ]
    assert len(readers) == 1, (
        "the step-indicator view table is read by "
        f"{readers} — it must be read by exactly one function, the "
        "lookup that answers whether a view shows the steps."
    )
    return readers[0]


# ---------------------------------------------------------------------------
# Tests
# ---------------------------------------------------------------------------


def test_view_table_has_six_keys() -> None:
    """The view table declares the six views, and what each of them shows.

    The table is the declaration of the ownership.  It must name the
    four creation-phase views — the interview, the PRD, the PRD
    review, the tasks — and the two views that own no steps at all:
    the plan list and the scheduler.

    A view that is missing from the table shows no steps, so the
    table is also the answer to "which view shows the steps".  That
    answer has to be complete: a creation-phase view missing from the
    table loses its steps.
    """
    entries = _js_object(_source(_APP_JS), "VIEW_STEPS_VISIBLE")

    assert set(entries) == set(_EXPECTED_VIEW_TABLE), (
        "the step-indicator view table must declare exactly "
        f"{sorted(_EXPECTED_VIEW_TABLE)} — got {sorted(entries)}. A view "
        "that is not in the table shows no steps, so the table has to "
        "name every view that owns the steps."
    )

    for key, expected in _EXPECTED_VIEW_TABLE.items():
        assert entries[key] == ("true" if expected else "false"), (
            f"VIEW_STEPS_VISIBLE[{key}] is {entries[key]!r}; the {key} "
            f"view must be {str(expected).lower()}. The steps belong to "
            "the plan-creation flow: the plan list and the scheduler "
            "create no plan and show none."
        )


def test_only_show_touches_steps_nav() -> None:
    """``show()`` is the only switch for the step indicator.

    Two functions may name the step indicator, and neither of them
    may decide its visibility on its own:

    * ``show()`` — the switch.  It reads the view table and sets the
      indicator's ``hidden`` class, so the steps follow the view that
      is on screen.
    * ``renderSteps()`` — the component's own renderer.  It writes the
      steps' *content*; the content is not the visibility.

    Everything else is a violation.  In particular the scheduler's own
    renderers must not touch the indicator: the scheduler page is the
    one that was wrong, and a renderer that sets the indicator would
    put the ownership back into the call sites.
    """
    source = _source(_APP_JS)
    bodies = _functions(source)

    touching = {name for name, body in bodies.items() if "steps-nav" in body}
    assert touching == {"show", "renderSteps"}, (
        "the step indicator may be touched by show() (the switch) and by "
        "renderSteps() (the component's own renderer), and by nothing "
        f"else — {sorted(touching)} touch it. The visibility is decided "
        "in one place; the content is written in one place."
    )

    show_body = bodies["show"]

    # The switch: show() reads the table and sets the indicator's
    # `hidden` class.  Both directions must be there — an indicator
    # that can only be hidden can never be shown again.
    lookup = _lookup_function(bodies)
    assert f"{lookup}(" in show_body, (
        f"show() does not ask {lookup}() whether the view shows the "
        "steps — the switch is not reading the view table."
    )

    nav_var = re.search(r'const\s+(\w+)\s*=\s*\$\("#steps-nav"\)', show_body)
    assert nav_var is not None, (
        "show() does not hold the step indicator — it cannot set its "
        "visibility, so the indicator follows nothing."
    )
    nav = nav_var.group(1)
    operations = set(
        re.findall(rf'{nav}\.classList\.(\w+)\(\s*"hidden"', show_body)
    )
    assert operations & {"remove", "toggle"}, (
        "show() never *shows* the step indicator again — the view that "
        "owns the steps would keep the indicator hidden."
    )
    assert operations & {"add", "toggle"}, (
        "show() never *hides* the step indicator — a view that owns no "
        "steps would show them."
    )

    # No other function may set the indicator's visibility.
    for name, body in bodies.items():
        if name == "show" or "steps-nav" not in body:
            continue
        assert not re.search(r'classList\.\w+\(\s*"hidden"', body), (
            f"{name}() sets the `hidden` class of the step indicator; "
            "show() is the only switch."
        )

    # The scheduler's renderers in particular.
    for name, body in bodies.items():
        if "scheduler" not in name.lower():
            continue
        assert "steps-nav" not in body, (
            f"{name}() touches the step indicator; the scheduler page "
            "creates no plan, so it owns no steps — the switch decides "
            "that, not the renderer."
        )


def test_render_steps_text_unchanged() -> None:
    """``renderSteps()`` writes the same steps, in the same order.

    What changed is who owns the indicator's visibility, not what the
    indicator says.  The steps walk the *creation* of a plan:
    需求收集 → PRD → PRD 审阅 → (架构审阅) → (测试审阅) → 任务.

    The execution, the verification and the repair are not steps of a
    plan being created, so no such step may be appended — they are
    the scheduler's business and the indicator would grow a second
    vocabulary the server does not have.
    """
    bodies = _functions(_source(_APP_JS))
    assert "renderSteps" in bodies, (
        "renderSteps() is gone from the source — the step indicator's "
        "content is supposed to be unchanged by this change."
    )
    body = bodies["renderSteps"]

    labels = re.findall(r'label:\s*"([^"]*)"', body)
    assert tuple(labels) == _EXPECTED_STEP_LABELS, (
        f"renderSteps() writes {labels}; the steps must stay "
        f"{list(_EXPECTED_STEP_LABELS)} — the ownership of the "
        "indicator changed, its content did not."
    )

    keys = re.findall(r'key:\s*"([^"]*)"', body)
    assert tuple(keys) == _EXPECTED_STEP_KEYS, (
        f"renderSteps() writes the step keys {keys}; they must stay "
        f"{list(_EXPECTED_STEP_KEYS)} — the click handler routes on them."
    )

    for word in _FORBIDDEN_STEP_WORDS:
        assert word not in "".join(labels), (
            f"a step labelled 「{word}」 was added to the indicator. The "
            "steps walk the creation of a plan; the execution, the "
            "verification and the repair are not part of it."
        )


def test_unknown_view_defaults_hidden() -> None:
    """A view that is not in the table shows no steps.

    The safe default is *hidden*: a view nobody declared is not known
    to be a creation-phase view, so it does not claim the steps.  The
    lookup therefore has to compare the table's value against
    ``true`` **strictly** — a key that is not in the table reads
    ``undefined``, and ``undefined`` is not ``true``.

    The same lookup is then replayed on the tables as they are
    written in the source: the ids the frontend really uses must
    resolve to the declared answer, and an id nobody declared must
    resolve to *no steps*.
    """
    source = _source(_APP_JS)
    bodies = _functions(source)

    lookup = _lookup_function(bodies)
    body = bodies[lookup]

    assert re.search(
        r"VIEW_STEPS_VISIBLE\[\s*\w+\s*\]\s*===\s*true", body
    ), (
        f"{lookup}() does not compare the table's value against `true` "
        "strictly — a key that is not in the table must not be able to "
        "read as visible."
    )
    assert "VIEW_STEP_KEYS" in body, (
        f"{lookup}() does not resolve the view's id through the id "
        "table — the DOM id of a view and the key of the view table "
        "have to be tied together somewhere."
    )

    table = _js_object(source, "VIEW_STEPS_VISIBLE")
    id_keys = _js_object(source, "VIEW_STEP_KEYS")

    def resolves_to(view_id: str) -> str | None:
        """Replay the lookup of the source on the parsed tables."""
        key = _unquote(id_keys.get(view_id, view_id))
        return table.get(key)

    for view_id, expected in (
        ("interview-view", "true"),
        ("prd-view", "true"),
        ("review-view", "true"),
        ("tasks-view", "true"),
        ("plans-view", "false"),
        ("scheduler-view", "false"),
        # the bare key is accepted as well
        ("interview", "true"),
        ("prd_review", "true"),
        ("scheduler", "false"),
    ):
        assert resolves_to(view_id) == expected, (
            f"the view {view_id!r} resolves to "
            f"{resolves_to(view_id)!r}; it must resolve to {expected!r}."
        )

    for view_id in (
        "arch-view",
        "arch-review-view",
        "test-view",
        "prd-refine-view",
        "no-such-view",
        "",
    ):
        assert resolves_to(view_id) != "true", (
            f"the unknown view {view_id!r} resolves to 'true' — an "
            "unknown view must show no steps. An unknown view is not "
            "known to be a creation-phase view, so it does not claim "
            "the steps."
        )
