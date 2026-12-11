"""The scheduler panel is an accordion, and its read budget is bounded.

Why this gate exists
--------------------
The panel polls its read model every five seconds, and what that poll
may spend is a **budget**.  The budget is not an optimisation: it is
what makes the panel's cost predictable, and a cost that depends on
what the operator happens to be looking at is a cost nobody can
promise.

Three rules carry it:

* **One card is open at a time.**  The opened card is one value, not a
  collection of them.  A panel that kept a *set* of opened cards would
  spend one request per opened card per tick, so the API's load would
  drift with the operator's curiosity, and two detail panels would
  show two moments that do not belong together.

* **The plan's own status is read in the opened card's path only.**
  The read model says which plans run and which wait; it does not say
  what one of them is doing right now.  A read model that dragged a
  status along with it would spend one request per plan per tick — the
  N+1 the single read model exists to avoid.

* **Nothing is written down.**  An opened card shows what the plan was
  doing a moment ago; a page that came back with a restored card would
  show that moment as if it were now, and a deep link to a plan that
  has since finished would open a card that answers a question nobody
  is asking.  So the opened card is not written to ``localStorage``,
  not to ``sessionStorage``, and not into the URL — and a reload
  brings every card back folded.  The URL itself is not the enemy: it
  may carry the **route** (``#/scheduler``), which is how the operator
  comes back to the panel.  What it must not carry is the **fold**:
  no plan id, no card's number, no expansion marker.

The fourth rule is about the tab: a hidden tab pauses **both** reads,
because a panel nobody is looking at is not worth a request.

The rules
---------
* the opened card is a single value (``_expandedPlanId``) — no array,
  no ``Set``, and only a function that knows that value may open a
  card;
* the panel asks for a plan's status in exactly one of its own
  functions, and that function is the opened card's reader; the read
  model loader never asks for a status;
* nothing is persisted: no ``localStorage``, no ``sessionStorage``,
  and no URL that carries the fold — the route may be written, the
  plan, the card's number and the expansion marker may not;
* the page's visibility pauses both reads: the guard is in the refresh
  itself, so every caller — the interval, the manual refresh and the
  refresh that happens when the tab comes back — is covered by it.

Scan target
-----------
``frontend/app.js``, read as source.  These are shape gates like the
rest of ``static_gates/``: they run on a plain Python environment with
no JS toolchain, so they pin the contract in the source rather than
executing the page.
"""

from __future__ import annotations

import re
import sys
from pathlib import Path

# ``static_gates/`` is on sys.path for this directory's modules, so the
# body-slicing helpers of the sibling scheduler gate are imported
# instead of re-implemented: two slicers would be two judgements about
# the same file, and they would drift.
sys.path.insert(0, str(Path(__file__).resolve().parent))

from test_scheduler_view_present import _source  # noqa: E402


_REPO_ROOT = Path(__file__).resolve().parents[3]
_APP_JS = _REPO_ROOT / "frontend" / "app.js"

#: The one value that says which card is open.
_STATE_VARIABLE = "_expandedPlanId"

#: The function that opens a card, or folds it again.
_TOGGLE_FUNCTION = "togglePlanCard"

#: The function that reads the opened plan's own status.
_EXPANDED_READER = "refreshExpandedPlan"

#: The function that puts the opened card back after a repaint.
_RESTORE_FUNCTION = "schedulerRestoreExpandedCard"

#: The panel's own functions.  The status request must appear in
#: exactly one of them — the opened card's reader.
_PANEL_FUNCTIONS = (
    "loadSchedulerState",
    "refreshScheduler",
    "togglePlanCard",
    "refreshExpandedPlan",
    "schedulerRestoreExpandedCard",
    "schedulerWriteCardDetail",
    "renderScheduler",
    "renderSchedulerCards",
    "schedulerCard",
)

#: The plan's own detail.  The plan id is interpolated into the path,
#: so the path is matched with the interpolation in it.
_STATUS_PATH = re.compile(r"/scheduler/plan/\$\{[^}]*\}/detail")

#: A write: the way this codebase asks for something to be changed.
_WRITE_METHOD = re.compile(r"""method\s*:\s*["'](?:POST|PUT|PATCH|DELETE)["']""")

#: The calls that put something into the address bar.
_HISTORY_WRITE = re.compile(r"history\.(?:replaceState|pushState)\s*\(")

#: A plan id in a URL: ``<YYYYMMDD>-<slug>``, the shape every plan
#: id in this codebase has.
_URL_PLAN_ID = re.compile(r"\d{8}-[A-Za-z0-9]")

#: The words a URL must not carry: they would say which card is open.
_URL_STATE_WORDS = (
    "expand",
    "fold",
    "open",
    "card",
    "accordion",
    "planid",
    "plan_id",
    "plan-id",
)

#: The names a URL must not be built out of: they are the plan, the
#: card's number, or the fold itself.
_URL_STATE_NAMES = re.compile(
    r"expand|fold|accordion|plan_?id|card_?index|\bindex\b|\bid\b",
    re.IGNORECASE,
)


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _function_bodies(source: str) -> dict[str, str]:
    """Return ``{name: body}`` for every top-level function in *source*.

    The body of a function is found by counting braces from its
    opening one.  The counting is naive — it does not know about
    strings or comments — which is adequate for the handful of
    uniformly indented functions this file inspects, and the same
    caveat the sibling gates carry.

    Every function is sliced on its own, so a function whose text
    happens to confuse the counter cannot corrupt the others: the
    function this gate cares about is still found, and still found
    whole.
    """
    bodies: dict[str, str] = {}
    pattern = re.compile(
        r"^(?:async\s+)?function\s+(\w+)\s*\([^)]*\)\s*\{", re.MULTILINE
    )
    for match in pattern.finditer(source):
        start = match.end() - 1
        depth = 0
        for index in range(start, len(source)):
            char = source[index]
            if char == "{":
                depth += 1
            elif char == "}":
                depth -= 1
                if depth == 0:
                    bodies[match.group(1)] = source[start + 1 : index]
                    break
    return bodies


def _split_arguments(text: str) -> list[str]:
    """Split a call's argument list on its top-level commas.

    A comma inside a string, a parenthesis or a bracket does not end an
    argument, so a URL written as ``"a,b"`` stays one argument.
    """
    arguments: list[str] = []
    current: list[str] = []
    depth = 0
    quote = ""
    index = 0
    while index < len(text):
        char = text[index]
        if quote:
            current.append(char)
            if char == "\\":
                index += 1
                if index < len(text):
                    current.append(text[index])
            elif char == quote:
                quote = ""
        elif char in "\"'`":
            quote = char
            current.append(char)
        elif char in "([{":
            depth += 1
            current.append(char)
        elif char in ")]}":
            depth -= 1
            current.append(char)
        elif char == "," and depth == 0:
            arguments.append("".join(current).strip())
            current = []
        else:
            current.append(char)
        index += 1
    tail = "".join(current).strip()
    if tail:
        arguments.append(tail)
    return arguments


def _history_writes(source: str) -> list[tuple[str, str]]:
    """Return ``(call, url expression)`` for every address-bar write.

    The URL is the third argument of both ``replaceState`` and
    ``pushState``: ``(state, title, url)``.  A call that does not have
    three arguments is taken as writing its last one.
    """
    writes: list[tuple[str, str]] = []
    for match in _HISTORY_WRITE.finditer(source):
        open_at = match.end() - 1
        arguments = _call_arguments(source, open_at)
        if not arguments:
            continue
        url = arguments[2] if len(arguments) >= 3 else arguments[-1]
        writes.append((match.group(0).strip(), url))
    return writes


def _call_arguments(source: str, open_at: int) -> list[str]:
    """Return the arguments of the call whose ``(`` is at *open_at*."""
    depth = 0
    quote = ""
    index = open_at
    while index < len(source):
        char = source[index]
        if quote:
            if char == "\\":
                index += 1
            elif char == quote:
                quote = ""
        elif char in "\"'`":
            quote = char
        elif char == "(":
            depth += 1
        elif char == ")":
            depth -= 1
            if depth == 0:
                return _split_arguments(source[open_at + 1 : index])
        index += 1
    return []


def _statement_end(source: str, start: int) -> int:
    """Return the offset of the ``;`` that ends the statement at *start*.

    ``-1`` when the statement is never closed.
    """
    depth = 0
    quote = ""
    index = start
    while index < len(source):
        char = source[index]
        if quote:
            if char == "\\":
                index += 1
            elif char == quote:
                quote = ""
        elif char in "\"'`":
            quote = char
        elif char in "([{":
            depth += 1
        elif char in ")]}":
            depth -= 1
        elif char == ";" and depth == 0:
            return index
        index += 1
    return -1


def _assignments(source: str, name: str) -> list[str]:
    """Return the expressions *name* was given, in the source."""
    pattern = re.compile(
        r"\b(?:const|let|var)\s+" + re.escape(name) + r"\s*=\s*"
    )
    found: list[str] = []
    for match in pattern.finditer(source):
        end = _statement_end(source, match.end())
        if end == -1:
            continue
        found.append(source[match.end() : end].strip())
    return found


def _split_ternary(text: str) -> list[str]:
    """Return the two branches of a ternary, or an empty list."""
    depth = 0
    quote = ""
    question = -1
    index = 0
    while index < len(text):
        char = text[index]
        if quote:
            if char == "\\":
                index += 1
            elif char == quote:
                quote = ""
        elif char in "\"'`":
            quote = char
        elif char in "([{":
            depth += 1
        elif char in ")]}":
            depth -= 1
        elif char == "?" and depth == 0 and question == -1:
            question = index
        elif char == ":" and depth == 0 and question != -1:
            return [text[question + 1 : index], text[index + 1 :]]
        index += 1
    return []


def _split_concatenation(text: str) -> list[str]:
    """Return the parts a ``+``-concatenation is made of."""
    parts: list[str] = []
    current: list[str] = []
    depth = 0
    quote = ""
    index = 0
    while index < len(text):
        char = text[index]
        if quote:
            current.append(char)
            if char == "\\":
                index += 1
                if index < len(text):
                    current.append(text[index])
            elif char == quote:
                quote = ""
        elif char in "\"'`":
            quote = char
            current.append(char)
        elif char in "([{":
            depth += 1
            current.append(char)
        elif char in ")]}":
            depth -= 1
            current.append(char)
        elif char == "+" and depth == 0:
            parts.append("".join(current).strip())
            current = []
        else:
            current.append(char)
        index += 1
    parts.append("".join(current).strip())
    return parts


def _resolve_url(
    source: str,
    expression: str,
    depth: int = 0,
) -> tuple[list[str], list[str]]:
    """Return the URLs an expression can write, and the names it uses.

    A URL written into the address bar is a **value**: it may be a
    literal, a constant, or a local variable built out of those.  The
    source is followed as far as it goes, so that a URL assembled out
    of a constant is judged by the value the constant holds and not by
    the name of the variable that holds it.

    The names are returned as well, because a name that says "plan" or
    "expanded" is a value the source has not spelled out.
    """
    literals: list[str] = []
    names: list[str] = []
    text = expression.strip()
    if not text or depth > 6:
        return literals, names

    # A string literal.
    if len(text) >= 2 and text[0] == text[-1] and text[0] in "\"'":
        literals.append(text[1:-1])
        return literals, names

    # A template literal: the text around the holes, and the names in
    # the holes.
    if text.startswith("`") and text.endswith("`"):
        body = text[1:-1]
        literals.append(re.sub(r"\$\{[^}]*\}", "", body))
        names.extend(re.findall(r"\$\{\s*([A-Za-z_$][\w$]*)", body))
        return literals, names

    # A ternary: both branches are URLs the page may write.
    branches = _split_ternary(text)
    if branches:
        for branch in branches:
            branch_literals, branch_names = _resolve_url(source, branch, depth + 1)
            literals.extend(branch_literals)
            names.extend(branch_names)
        return literals, names

    # A concatenation: every part is part of the URL.
    parts = _split_concatenation(text)
    if len(parts) > 1:
        for part in parts:
            part_literals, part_names = _resolve_url(source, part, depth + 1)
            literals.extend(part_literals)
            names.extend(part_names)
        return literals, names

    # A name: follow it to what it was given.
    if re.fullmatch(r"[A-Za-z_$][\w$]*", text):
        names.append(text)
        for assignment in _assignments(source, text):
            assigned_literals, assigned_names = _resolve_url(source, assignment, depth + 1)
            literals.extend(assigned_literals)
            names.extend(assigned_names)
        return literals, names

    # Anything else: the names it mentions are what it can carry.
    names.extend(re.findall(r"[A-Za-z_$][\w$]*", text))
    return literals, names


# ---------------------------------------------------------------------------
# Tests
# ---------------------------------------------------------------------------


def test_single_expanded_plan_state() -> None:
    """The opened card is one value — a value, not a collection.

    A collection of opened cards is a panel whose request count depends
    on the operator: two open cards mean two status requests per tick,
    and the API's load drifts with the operator's curiosity.  The state
    is therefore one value, and only a function that knows that value
    may open a card — otherwise two cards could be open at once.
    """
    source = _source(_APP_JS)
    bodies = _function_bodies(source)

    declaration = re.search(
        r"^\s*let\s+" + re.escape(_STATE_VARIABLE) + r"\s*=\s*null\s*;",
        source,
        re.MULTILINE,
    )
    assert declaration is not None, (
        f"frontend/app.js declares no `let {_STATE_VARIABLE} = null;`. The "
        "opened card is one value, and it starts out as none."
    )

    # A value, not a collection: nothing may be put into it.
    for forbidden in (
        f"{_STATE_VARIABLE}.add(",
        f"{_STATE_VARIABLE}.push(",
        f"{_STATE_VARIABLE}.set(",
        f"{_STATE_VARIABLE} = [",
        f"{_STATE_VARIABLE} = new",
    ):
        assert forbidden not in source, (
            f"frontend/app.js does `{forbidden}`. The opened card is one "
            "value: a collection of opened cards would make the panel's "
            "request count depend on how many cards the operator opened."
        )

    # And there is no second place where opened cards are kept.
    collections = re.findall(
        r"(?:const|let|var)\s+(\w*(?:Open|Expand)\w*)\s*=\s*new\s+(?:Set|Map)\(",
        source,
    )
    assert not collections, (
        f"frontend/app.js keeps opened cards in {collections!r}. The panel "
        "is an accordion: one card at a time, so one value."
    )

    # Only a function that knows the value may open a card.
    openers = [
        name
        for name, body in bodies.items()
        if 'dataset.expanded = "true"' in body
    ]
    assert openers, (
        'frontend/app.js never writes `dataset.expanded = "true"`. No card '
        "can be opened at all."
    )
    for name in openers:
        assert _STATE_VARIABLE in bodies[name], (
            f"{name}() opens a card without knowing which one is open. Two "
            "cards could be open at once, and the panel's request count "
            "would depend on it."
        )

    # The card is opened in one place and put back in one other: the
    # click that opens it, and the repaint that restores it.  A third
    # place is a second way for two cards to be open at once.
    opens = source.count('dataset.expanded = "true"')
    assert opens <= 2, (
        f"frontend/app.js opens a card in {opens} places. The card is opened "
        "by the click and put back by the repaint — two places — and any "
        "other path would be a second way for two cards to be open at once."
    )

    # And the opener works on **one** card, not on the collection of
    # them: a panel that opens every card it can see is a panel with
    # any number of cards open, and its request count would then grow
    # with the number of plans the scheduler knows about.
    for name in openers:
        body = bodies[name]
        for walking in ("querySelectorAll", ".forEach("):
            assert walking not in body, (
                f"{name}() walks the cards. A card is opened one at a "
                "time: the panel is an accordion, so the number of open "
                "cards does not grow with the number of plans."
            )


def test_detail_fetch_only_in_expand_handler() -> None:
    """The plan's own status is asked for in the opened card's path only.

    The read model says which plans run and which wait.  It does not
    say what one of them is doing right now, and it must not go and
    find out: a read model that dragged a status along with it would
    spend one request per plan per tick.

    So the status is asked for in exactly one of the panel's own
    functions — the opened card's reader — and that reader is reached
    from three places: the tick, the card's own click, and the manual
    refresh button.  Every other way in is a request the budget does
    not have.
    """
    source = _source(_APP_JS)
    bodies = _function_bodies(source)

    readers = [
        name
        for name in _PANEL_FUNCTIONS
        if _STATUS_PATH.search(bodies.get(name, ""))
    ]
    assert readers == [_EXPANDED_READER], (
        f"the panel asks for a plan's status in {readers!r}; the opened "
        f"card's reader is {_EXPANDED_READER!r}. The status is asked for in "
        "one place only: a renderer or the read model loader that asked "
        "for it would spend a request per plan per tick."
    )

    # The request goes through the wrapper that carries the guard
    # header — a bare fetch would be answered 403 and read on screen as
    # a plan whose status cannot be read.
    reader = bodies[_EXPANDED_READER]
    assert "api(" in reader, (
        f"{_EXPANDED_READER}() does not ask through the api() wrapper, so "
        "the request carries no guard header and is refused."
    )
    assert "fetch(" not in reader, (
        f"{_EXPANDED_READER}() calls fetch() directly. Every request must "
        "go through api()."
    )

    # The read model loader asks for the read model and nothing else.
    loader = bodies.get("loadSchedulerState", "")
    assert "/status" not in loader, (
        "loadSchedulerState() asks for a plan's status. The read model "
        "loader must not drag a status along with it: that is one request "
        "per plan per tick."
    )

    # The drawing path asks for nothing at all.
    for name in ("schedulerCard", "renderSchedulerCards", "renderScheduler"):
        body = bodies.get(name, "")
        assert "api(" not in body, (
            f"{name}() makes a request. A folded card costs nothing but the "
            "read that drew it."
        )
        assert "/status" not in body, (
            f"{name}() asks for a plan's status. That is the read the "
            "operator opens the card for."
        )

    # The toggle asks for it: opening a card must show what the plan is
    # doing.
    toggle = bodies.get(_TOGGLE_FUNCTION, "")
    assert f"{_EXPANDED_READER}(" in toggle, (
        f"{_TOGGLE_FUNCTION}() does not read the plan's own status. Opening "
        "a card must show what the plan is doing."
    )

    # And the reader is reached from three places and no more: the
    # tick, the card's own toggle, and the manual refresh button.
    # Every other way in is a request the budget does not have.
    declaration = re.search(
        r"function\s+(" + re.escape(_EXPANDED_READER) + r")\(", source
    )
    assert declaration is not None, (
        f"frontend/app.js has no {_EXPANDED_READER}() function. The opened "
        "card's reader is the one place the panel asks for a plan's status."
    )
    call_sites = [
        match.start()
        for match in re.finditer(re.escape(_EXPANDED_READER) + r"\(", source)
        if match.start() != declaration.start(1)
    ]
    assert len(call_sites) == 3, (
        f"the opened card's reader is called {len(call_sites)} times. It is "
        "reached from the tick, from the card's toggle and from the manual "
        "refresh button — three places, and no more."
    )

    # The three places, as ranges of the source: the tick's body, the
    # toggle's body, and the manual refresh button's binding.
    ranges: list[tuple[str, int, int]] = []
    for name in ("refreshScheduler", _TOGGLE_FUNCTION):
        body = bodies[name]
        start = source.index(body)
        ranges.append((name, start, start + len(body)))
    binding_start = source.find('safeBind("#btn-refresh-scheduler"')
    assert binding_start != -1, (
        'frontend/app.js has no "#btn-refresh-scheduler" binding. The manual '
        "refresh is a click the operator makes, and it is one of the three "
        "places the opened card's reader is reached from."
    )
    binding_end = source.find('safeBind("', binding_start + 1)
    assert binding_end != -1
    ranges.append(("#btn-refresh-scheduler", binding_start, binding_end))

    for name, start, end in ranges:
        assert any(start <= pos < end for pos in call_sites), (
            f"the opened card's reader is not called from {name}. It is "
            "reached from the tick, from the card's toggle and from the "
            "manual refresh button."
        )
    for pos in call_sites:
        assert any(start <= pos < end for _, start, end in ranges), (
            f"the opened card's reader is called at offset {pos}, which is "
            "not the tick, the card's toggle or the manual refresh button."
        )


def test_no_persistence_of_expanded_state() -> None:
    """Nothing about the opened card is written down.

    An opened card shows what the plan was doing a moment ago.  A
    restored card would show that moment as if it were now — and a deep
    link to a plan that has since finished would open a card that
    answers a question nobody is asking.

    So the opened card lives in the page and nowhere else: no
    ``localStorage``, no ``sessionStorage``, and nothing in the URL
    that says which card is open.

    The URL is not blank — it may say **which view** is on screen, and
    a static route such as ``#/scheduler`` is how the operator comes
    back to the panel.  What the URL must not carry is the **fold**:
    no plan id, no card's number, no expansion marker.  So every write
    into the address bar is looked at, and the URL it writes is
    followed back to the literal it is built from.
    """
    source = _source(_APP_JS)
    bodies = _function_bodies(source)

    # The storage APIs are checked as **calls**, not as words: a page
    # that writes "localStorage" in a comment has not written anything
    # down.  A gate that could not tell a mention from a use would have
    # to forbid the word, and then the rule could not be explained
    # where it is explained.
    for storage in ("localStorage", "sessionStorage"):
        for call in (".setItem(", ".getItem(", ".removeItem(", ".clear("):
            assert f"{storage}{call}" not in source, (
                f"frontend/app.js calls {storage}{call}. The opened card is "
                "the page's own state: it is not written down, so a reload "
                "brings every card back folded."
            )

    # The URL: every write into the address bar is looked at, and the
    # URL it writes is resolved as far as the source lets it be
    # resolved — a literal, a constant, or a local variable built out
    # of those.
    url_writes = _history_writes(source)
    assert url_writes, (
        "frontend/app.js writes nothing into the address bar. A gate that "
        "cannot see a single write cannot judge what that write carries; "
        "the page's URL handling has to be looked at by hand."
    )
    for call, expression in url_writes:
        literals, names = _resolve_url(source, expression)
        for literal in literals:
            assert _URL_PLAN_ID.search(literal) is None, (
                f"frontend/app.js writes the plan id into the URL: "
                f"{literal!r}. The opened card is not put into the URL: a "
                "link to a plan that has since finished would open a card "
                "that answers a question nobody is asking."
            )
            for word in _URL_STATE_WORDS:
                assert word not in literal.lower(), (
                    f"frontend/app.js writes {word!r} into the URL: "
                    f"{literal!r}. The opened card is not put into the URL."
                )
        for name in names:
            assert _URL_STATE_NAMES.search(name) is None, (
                f"frontend/app.js builds the URL out of {name!r}. The URL "
                "must not carry the plan, the card's number or the fold: "
                "the opened card is not put into the URL."
            )

    # The URL is not touched on the opened card's path either.  The
    # functions are checked for existence first: a rule about a
    # function that is not there passes on nothing at all, and a
    # gate that cannot fail is not a gate.
    for name in (_TOGGLE_FUNCTION, _EXPANDED_READER, _RESTORE_FUNCTION):
        assert name in bodies, (
            f"frontend/app.js has no {name}(). The opened card's path has "
            "to exist before it can be held to the rules."
        )
        body = bodies[name]
        for url in ("location.hash", "location.search", "history.replaceState(",
                    "history.pushState("):
            assert url not in body, (
                f"{name}() touches {url}. The opened card is not put into "
                "the URL."
            )

    # And the value itself is never handed to a writer.
    writes = re.findall(
        r"(?:setItem|replaceState|pushState)\([^)]*" + re.escape(_STATE_VARIABLE),
        source,
    )
    assert not writes, (
        f"frontend/app.js writes {writes!r}. The opened card is not written "
        "down."
    )


def test_visibility_pause_wired() -> None:
    """A hidden tab pauses both reads, and coming back refreshes both.

    The panel has two reads: the read model, and the opened card's own
    status.  A tab nobody is looking at must spend neither.

    The guard belongs in the refresh itself — the one function every
    caller goes through — so the interval, the manual refresh and the
    refresh that happens when the tab comes back are all covered by a
    single test of the page's visibility.
    """
    source = _source(_APP_JS)
    bodies = _function_bodies(source)

    refresh = bodies.get("refreshScheduler", "")
    assert "document.hidden" in refresh, (
        "refreshScheduler() does not test document.hidden. A hidden tab "
        "would keep asking the API about a panel nobody is looking at."
    )

    # Both reads are behind that one guard.
    assert "loadSchedulerState(" in refresh, (
        "refreshScheduler() does not read the read model."
    )
    assert f"{_EXPANDED_READER}(" in refresh, (
        f"refreshScheduler() does not read the opened card's status. The "
        "open card is the panel's second read, and it rides on the tick "
        "the panel already has."
    )

    handler = bodies.get("handleSchedulerVisibilityChange", "")
    assert "stopSchedulerPolling()" in handler, (
        "handleSchedulerVisibilityChange() never calls "
        "stopSchedulerPolling(). A hidden tab would keep its timer and keep "
        "asking the API about a panel nobody is looking at."
    )
    assert "refreshScheduler()" in handler, (
        "handleSchedulerVisibilityChange() never calls refreshScheduler(). "
        "Coming back to the tab would show the state from the moment it "
        "was hidden."
    )

    registrations = source.count('document.addEventListener("visibilitychange"')
    assert registrations == 1, (
        "frontend/app.js registers the \"visibilitychange\" listener "
        f"{registrations} times. Each registration is another handler "
        "running per visibility change."
    )


def test_expanding_and_folding_write_nothing() -> None:
    """Opening and folding a card must not write anything.

    The fold is the operator's business, not the plan's: a click that
    was only meant to look must not change the plan.  A write endpoint
    in the opened card's path would make opening a card a change to the
    plan — a write the operator never asked for.
    """
    source = _source(_APP_JS)
    bodies = _function_bodies(source)

    for name in (_TOGGLE_FUNCTION, _EXPANDED_READER, _RESTORE_FUNCTION):
        assert name in bodies, (
            f"frontend/app.js has no {name}(). The opened card's path has "
            "to exist before it can be held to the rules."
        )
        body = bodies[name]
        assert _WRITE_METHOD.search(body) is None, (
            f"{name}() writes to the server. Opening and folding a card is "
            "a front-end state; it must not change the plan."
        )
