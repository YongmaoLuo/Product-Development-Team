"""The frontend must render the server's progress view, not its own.

Why this gate exists
--------------------
``frontend/app.js`` carried a second dialect of the plan's progress.
``renderTaskCountsStrip(counts)`` built a pill row out of the raw
counters (``total`` / ``completed`` / ``failed`` / ``skipped`` /
``in_progress`` / ``pending``) and worded it in the frontend's own
Chinese.

The backend already answers the same question in exactly one place —
``plan_status.build_progress_view`` — and ships the answer as
``progress_view``: the counts as a **sentence**
(``tasks.summary_label``) and the duration as a **label**
(``runtime.label``).  Both are already formatted; a consumer that
formats them again is a second translation point, and two translation
points are the disease the progress view was written to cure.

Two renderers used the strip: the plan page's task list
(``renderTasks``) and the verification panel's detail
(``renderVerificationPanel``).  Between them they answered "how far
along is this plan?" twice, in two wordings, from two sets of numbers —
and neither answer was the one the server had already computed.

The rule
--------
* ``renderTaskCountsStrip`` is gone — no definition, no call site.
* ``renderProgressView(pv)`` reads the **formatted** fields only:
  ``pv.tasks.summary_label`` and ``pv.runtime.label``, plus the phase
  **pair** the server already formatted — ``pv.phase.code`` and
  ``pv.phase.label`` — which are handed to ``formatPhase()``.  It reads
  no raw counter and computes nothing.
* The never-executed plan is rendered as the server words it.  The
  runtime label is ``—`` and ``—`` is what the page shows: the
  frontend holds no clock of its own, so it has no "0 秒" to invent.
* The detail renderers delegate.  They call ``renderProgressView``
  and carry no arithmetic of their own — no ratio built out of two
  counters, no rounding of a duration, no elapsed-time computation.

The phase is the one field that looks raw and is not
----------------------------------------------------
What this gate forbids is a **counter the frontend recomputed** — the
numbers standing behind the server's sentence (``tasks.total``,
``runtime.elapsed_sec``, …).  ``pv.phase`` is not one of those: the
server ships it as a ``(code, label)`` pair it has already formatted
(``plan_status.PhaseView`` — ``code`` is the raw machine value, kept
verbatim for the programmatic readers, ``label`` is the Chinese word
read from the server's one table).  ``formatPhase()`` only
**combines** the two; it maps nothing and computes no number.

So the renderer may *read* the pair — and the loosening is paid for in
equal measure by a new assertion: the phase may be read **only** to be
handed to ``formatPhase()``.  A renderer that read ``phase.code`` and
printed it on its own — the English raw value on the screen where the
server's Chinese word belongs — is the second dialect this gate exists
to close, and the new assertion turns exactly that red.

Scan target
-----------
``frontend/app.js``, read as source.  These are shape gates, like the
rest of ``static_gates/``: they run on a plain Python environment with
no JS toolchain, so they pin the contract in the source rather than
executing the page.
"""

from __future__ import annotations

import re
from pathlib import Path


_REPO_ROOT = Path(__file__).resolve().parents[3]
_APP_JS = _REPO_ROOT / "frontend" / "app.js"
_FRONTEND_DIR = _REPO_ROOT / "frontend"

#: The renderer the frontend uses now.  Its name is the contract: the
#: progress view is *rendered*, not recomputed.
_RENDERER = "renderProgressView"

#: The renderer this change deletes, together with the strip it drew.
_DEAD_RENDERER = "renderTaskCountsStrip"

#: The detail renderers — the plan page's task list and the
#: verification panel's detail.  They are the two positions that used
#: to draw their own counts, so they are the two positions that must
#: now delegate.
_DETAIL_RENDERERS = (
    "renderTasks",
    "renderVerificationPanel",
)

#: The only properties ``renderProgressView`` may read off the progress
#: view.  ``tasks`` and ``runtime`` are the two sections it reaches
#: into; ``summary_label`` and ``label`` are the two formatted strings
#: it puts on the screen.  Anything else is a raw number it would have
#: to format itself.
#:
#: ``phase`` and ``code`` are the third pair, and they are not raw
#: numbers: the server ships the phase already formatted, as a
#: ``(code, label)`` pair (``plan_status.PhaseView``), and
#: ``formatPhase()`` only *combines* the two.  The phase may therefore
#: be read — and the gate below makes sure it is read **only** to be
#: handed to ``formatPhase()``.
_ALLOWED_PROPERTIES = frozenset(
    {"tasks", "summary_label", "runtime", "label", "phase", "code"}
)

#: The raw fields of the progress view.  A renderer that reads one of
#: these is back to computing its own sentence — which is the second
#: dialect this gate exists to close.
#:
#: ``phase`` is **not** in this list: it is the server's own formatted
#: pair, not a counter the frontend would have to do arithmetic on.
#: The counter it sits next to — ``tasks.total``, ``runtime.elapsed_sec``
#: — stays forbidden, and so does every other raw field below.
_RAW_PROPERTIES = (
    "total",
    "completed",
    "failed",
    "pending",
    "running",
    "in_progress",
    "in_progress_tasks",
    "recent_activity",
    "elapsed_sec",
    "has_run",
    "capacity",
    "verification",
)

#: The shapes of "the frontend computed it anyway".  Each one is a way
#: of rebuilding a number the server already formatted.
#:
#: The ratio patterns name the *counters* they join rather than every
#: ``a / b`` in the file: the verification round is legitimately
#: written ``Round 2/4``, and that is not the plan's progress being
#: recomputed.
_COUNTER_WORDS = r"(?:total|completed|skipped|pending|in_progress|counts)"

_RECOMPUTATION_PATTERNS = (
    (r"Math\s*\.\s*(?:round|floor|ceil)\s*\(", "rounds a number itself"),
    (r"\belapsed\b", "computes an elapsed time itself"),
    (
        r"\{[^}]*\b" + _COUNTER_WORDS + r"\b[^}]*\}\s*=",
        "destructures the raw counters",
    ),
    (
        r"\b(?:total|completed)\b[^=;\n]*?/[^=;\n]*?\b(?:total|completed)\b",
        "builds a ratio out of two counters",
    ),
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


def _function_body(source: str, name: str) -> str:
    """Return the body text of the top-level ``function name(...)``.

    The body ends at the brace that closes the declaration, counted
    from the opening one.  Template literals inside the body carry
    balanced ``${ ... }`` braces, so the count stays honest.

    Raises :class:`AssertionError` when the declaration is absent, so a
    rename that nobody updates the gate with fails loudly instead of
    matching nothing and passing.
    """
    pattern = re.compile(
        r"^(?:async\s+)?function\s+" + re.escape(name) + r"\s*\([^)]*\)\s*\{",
        re.MULTILINE,
    )
    match = pattern.search(source)
    assert match is not None, (
        f"function {name}() not found in {Path(_APP_JS).name} — the gate "
        f"cannot assert anything about a renderer that is not there."
    )
    body_start = match.end() - 1  # position of the opening '{'
    depth = 0
    index = body_start
    while index < len(source):
        char = source[index]
        if char == "{":
            depth += 1
        elif char == "}":
            depth -= 1
            if depth == 0:
                return source[body_start + 1 : index]
        index += 1
    raise AssertionError(f"function {name}() has no matching closing brace")


def _strip_comments(body: str) -> str:
    """Return ``body`` without its comments.

    A comment may talk about ``plan_status.build_progress_view`` or
    about ``total``/``completed`` — naming the shape it forbids is not
    the same as computing it, and a gate that cannot tell the two apart
    reports a false failure the first time somebody explains the code
    in it.

    Only whole-line comments and block comments are removed: they are
    the two shapes this file's comments take, and leaving a trailing
    comment in place keeps the removal from touching string literals
    that happen to contain ``//``.
    """
    without_block = re.sub(r"/\*.*?\*/", "", body, flags=re.DOTALL)
    return "\n".join(
        line for line in without_block.splitlines() if not line.strip().startswith("//")
    )


def _properties_read(body: str) -> set[str]:
    """Return the property names the body reads off an object.

    Every ``.name`` in the body counts — ``tasks.summary_label``
    contributes both ``tasks`` and ``summary_label``.
    """
    return set(re.findall(r"\.\s*([A-Za-z_$][\w$]*)", body))


def _recomputation_findings(body: str) -> list[str]:
    """Return the ways ``body`` computes what the server formatted."""
    findings: list[str] = []
    for pattern, description in _RECOMPUTATION_PATTERNS:
        if re.search(pattern, body):
            findings.append(description)
    return findings


def _format_phase_call(body: str) -> str:
    """Return the argument text of the ``formatPhase(...)`` call in ``body``.

    The parentheses are counted so a nested call does not end the
    search early.  Raises :class:`AssertionError` when there is no such
    call — the caller is asserting that there *is* one.
    """
    match = re.search(r"formatPhase\s*\(", body)
    assert match is not None, (
        f"{_RENDERER}() does not call formatPhase() — the phase is not "
        "put on the screen through the one function that combines the "
        "server's phase and its label."
    )
    start = match.end()
    depth = 1
    index = start
    while index < len(body) and depth:
        char = body[index]
        if char == "(":
            depth += 1
        elif char == ")":
            depth -= 1
        index += 1
    return body[start : index - 1]


# ---------------------------------------------------------------------------
# Tests
# ---------------------------------------------------------------------------


def test_render_task_counts_strip_removed() -> None:
    """The frontend's own counts strip is gone — definition and calls.

    The strip was the frontend's second dialect: it turned the raw
    counters into pills and worded them itself.  The server words them
    now, once.

    Every JavaScript file the browser is served is scanned, not just
    ``app.js``: a strip that moved to a sibling script would answer
    the same question in the same second dialect from one layer over.
    """
    scripts = sorted(_FRONTEND_DIR.glob("*.js"))
    assert scripts, (
        f"{_FRONTEND_DIR} holds no JavaScript at all — the gate cannot "
        "scan a directory it cannot find."
    )

    offenders: list[str] = []
    for script in scripts:
        text = _source(script)
        occurrences = text.count(_DEAD_RENDERER)
        if occurrences:
            offenders.append(
                f"{script.name}: {occurrences} occurrence(s) of "
                f"{_DEAD_RENDERER}"
            )

    assert not offenders, (
        f"{_DEAD_RENDERER} is still in the frontend:\n  "
        + "\n  ".join(offenders)
        + f"\nThe counts strip is the frontend's own dialect of the "
        f"progress view. Delete the definition and every call site; the "
        f"plan's progress is rendered by {_RENDERER}() from the "
        "server's `progress_view`."
    )


def test_render_progress_view_reads_formatted_fields() -> None:
    """``renderProgressView`` reads the server's sentences, and only those.

    Two halves, and both matter:

    * it **reads** ``tasks.summary_label`` and ``runtime.label`` — the
      two strings the server formatted;
    * it reads **nothing else**.  A renderer that also reads
      ``tasks.total`` or ``runtime.elapsed_sec`` is one edit away from
      formatting them itself, and the second dialect is back.

    The never-executed case is part of the same rule.  The server says
    ``—`` for a plan that has not run; the page must say ``—``.  A
    renderer that writes "0 秒" or "未开始" is inventing a duration the
    server never reported.
    """
    body = _strip_comments(_function_body(_source(_APP_JS), _RENDERER))
    properties = _properties_read(body)

    for required in ("tasks", "summary_label", "runtime", "label"):
        assert required in properties, (
            f"{_RENDERER}() never reads `{required}`. The progress view "
            "arrives formatted — the counts as `tasks.summary_label`, the "
            "duration as `runtime.label` — and the renderer must put "
            "those on the screen instead of rebuilding them."
        )

    unexpected = properties - _ALLOWED_PROPERTIES
    assert not unexpected, (
        f"{_RENDERER}() reads properties the formatted view does not "
        f"need: {sorted(unexpected)}. The progress view has one job — "
        "render `tasks.summary_label` and `runtime.label`. A reader of "
        "raw counters is a reader that will format them again."
    )

    for raw in _RAW_PROPERTIES:
        assert raw not in properties, (
            f"{_RENDERER}() reads `{raw}` — a raw field of the progress "
            "view. The fields under `tasks` and `runtime` that are not "
            "the formatted label are numbers, and a number the frontend "
            "formats is a number the frontend gets wrong."
        )

    findings = _recomputation_findings(body)
    assert not findings, (
        f"{_RENDERER}() computes what the server already formatted: "
        + "; ".join(findings)
        + ". The renderer lays out the server's sentences; it does not "
        "rebuild them."
    )

    for invented in ("0 秒", "未开始", "秒"):
        assert invented not in body, (
            f"{_RENDERER}() contains the literal {invented!r} — a "
            "duration the frontend wrote itself. A plan that has not run "
            "is rendered as the server words it: the runtime label is "
            "「—」, and 「—」 is what the page shows."
        )


def test_render_progress_view_formats_the_phase_through_format_phase() -> None:
    """The phase on screen is the server's, put together by ``formatPhase``.

    This is the tightening that pays for the loosening.  ``phase`` and
    ``code`` may now be read off the progress view — but the *only*
    thing they may be read for is being handed to ``formatPhase()``,
    the one function that combines the server's raw phase value with
    the server's Chinese label.

    The pair is the whole of what the server says about the phase:
    ``code`` is the machine value, kept verbatim for the programmatic
    readers; ``label`` is the word read from the server's one table.
    ``formatPhase()`` adds nothing of its own — it does not map and it
    does not count — which is why reading the pair is not the second
    dialect this gate exists to close.

    What *would* be the second dialect is a renderer that prints
    ``phase.code`` on its own: the English raw value on the screen,
    where the server's Chinese word belongs.  The last assertion is
    what turns exactly that red.
    """
    body = _strip_comments(_function_body(_source(_APP_JS), _RENDERER))

    call = _format_phase_call(body)

    assert "phase" in call, (
        f"{_RENDERER}() calls formatPhase() without the phase — the "
        "phase is the one thing the detail shows that the server has "
        "already formatted, so the call must carry it."
    )

    assert re.search(r"\bcode\b", call), (
        f"{_RENDERER}() does not hand the raw phase value to "
        "formatPhase() — the call carries the label alone, so the page "
        "loses the machine value the operator reads in the brackets."
    )

    assert re.search(r"\blabel\b", call), (
        f"{_RENDERER}() does not hand the server's label to "
        "formatPhase() — the phase would be shown without the word the "
        "server read from its own table."
    )

    raw_in_markup = re.search(r"\$\{[^{}]*phase\s*\.\s*code[^{}]*\}", body)
    assert raw_in_markup is None, (
        f"{_RENDERER}() puts the raw phase value into the markup on its "
        f"own ({raw_in_markup.group(0) if raw_in_markup else ''}). The "
        "phase reaches the screen through formatPhase() — the server's "
        "word beside the machine value, not the machine value alone."
    )


def test_no_local_recomputation_in_detail() -> None:
    """The detail renderers delegate to ``renderProgressView``.

    The two positions that used to draw their own counts — the plan
    page's task list and the verification panel's detail — must now
    call the renderer, and must carry no arithmetic of their own.

    "No arithmetic of their own" is the part that matters.  A detail
    renderer that reads two counters and joins them with a slash is the
    second dialect back, one function further from the server; one that
    rounds a number is formatting a duration the server already
    formatted.  Neither may come back.
    """
    source = _source(_APP_JS)

    for renderer in _DETAIL_RENDERERS:
        body = _strip_comments(_function_body(source, renderer))

        assert f"{_RENDERER}(" in body, (
            f"{renderer}() does not call {_RENDERER}() — the detail "
            "renders its own progress instead of the server's formatted "
            "one. The plan's progress is `progress_view`; the detail "
            "renders it."
        )

        findings = _recomputation_findings(body)
        assert not findings, (
            f"{renderer}() computes the progress itself: "
            + "; ".join(findings)
            + ". The counts and the duration arrive formatted; the "
            "detail must render them, not rebuild them."
        )

        properties = _properties_read(body)
        for raw in ("total", "completed", "failed", "skipped", "in_progress", "counts"):
            assert raw not in properties, (
                f"{renderer}() reads `{raw}` — a raw counter. The detail "
                "must render the server's `summary_label`, not re-derive "
                "the sentence from the numbers behind it."
            )


def test_the_gate_bites_on_a_recomputation() -> None:
    """A guard for the *gate* itself.

    A gate that cannot fail is not a gate.  The three shapes below are
    the ones the frontend used to write — the ratio of two counters,
    the rounded duration, the destructured counters — and the checker
    must reject each of them.

    The last case is the control: a ratio of two things that are *not*
    counters (``Round 2/4``) is a display, not a recomputation, and the
    checker must let it through.
    """
    assert _recomputation_findings(
        'const ratio = total + "/" + completed;'
    ), "the ratio of two counters was not detected"

    assert _recomputation_findings(
        'const seconds = Math.round(elapsed / 1000);'
    ), "a rounded elapsed time was not detected"

    assert _recomputation_findings(
        "const { total, completed } = data.counts;"
    ), "destructured counters were not detected"

    assert not _recomputation_findings(
        'el.textContent = `Round ${round}/${maxRounds}`;'
    ), (
        "the verification round — a ratio of two numbers that are not "
        "counters — was flagged as a recomputation of the progress. "
        "The checker is too broad; it must name the counters it joins."
    )
