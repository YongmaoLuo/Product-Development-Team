"""The scheduler panel has four states, and it must be able to say which
one it is in.

Why this gate exists
--------------------
The panel used to have one way of saying 「there is nothing here」 and
one way of saying 「I could not read anything」, and the two were the
same picture: the empty state was in the markup without a ``hidden``
class, so it was on screen from the first paint, and a first read that
failed simply left it there.  An operator who opened the panel while
the backend was down read 「当前没有计划」 — *there is no plan* — and
concluded that every plan had finished.  Nothing on the page said
otherwise, and the truth was the opposite: nobody knew.

So the panel has four states, and they are four different elements:

* **空态** — the read succeeded and it carried no plan.  The operator
  is told so, and offered the way out: 新建计划.
* **错误态** — the read failed and there is nothing to keep.  The
  operator is told *why* it failed, and offered a 重试.
* **过期态** — the read failed but the panel still holds the last good
  frame.  The frame is kept, and the banner says when it was read, so
  the operator knows it is old instead of guessing.
* **重连态** — the read never reached the server: the connection was
  refused or cut.  Nothing was refused, so nothing failed to update —
  the panel says it is reconnecting and waits for the next read.

The third one is the one a panel is tempted to get wrong: throwing the
frame away and showing the error instead is *worse* than showing
nothing, because the frame is the last thing the server said about the
fleet and the operator is looking at a plan that may be running.

The fourth one is the one a panel is tempted to get wrong in the other
direction: a backend restart is a connection that was cut, and a panel
that reads it as a failed update sends the operator looking for a
fault in their own setup that is not there.

The rule
--------
* The four states are four **different elements**, each with a class
  of its own, and exactly one of them is on screen at a time.
* The empty state is **hidden in the markup**: before any read has
  landed, the panel says nothing at all.  A panel that says 「当前没有
  计划」 before it has read anything is lying.
* The empty branch and the error branch are two different branches:
  the empty state is reachable from a read that *succeeded*, the error
  state only from one that *failed*.
* The stale branch keeps the cards: a failed refresh must not empty
  the plan list.
* The failure path asks the **scene**, not a memory: it counts the
  cards the list actually holds right now.  No cards means the error
  state — the panel knows nothing; cards mean the stale banner — the
  panel knows what it knew a moment ago.  A read that succeeded and
  carried no plan drew no card, so the failure after it has nothing to
  keep, and a panel that remembered only 「the last read succeeded」
  would hang a banner over a list that has never held anything.
* The durations on the cards are marked as expired when the refresh
  fails, so a number that has stopped walking says so.
* A retry that succeeds clears the error and redraws the panel.

Scan target
-----------
``frontend/index.html``, ``frontend/app.js`` and ``frontend/style.css``,
read as source.  These are shape gates, like the rest of
``static_gates/``: they run on a plain Python environment with no JS
toolchain, so they pin the contract in the source rather than executing
the page.
"""

from __future__ import annotations

import re
import sys
from pathlib import Path


_REPO_ROOT = Path(__file__).resolve().parents[3]
_INDEX_HTML = _REPO_ROOT / "frontend" / "index.html"
_APP_JS = _REPO_ROOT / "frontend" / "app.js"
_STYLE_CSS = _REPO_ROOT / "frontend" / "style.css"

# ``static_gates/`` is on sys.path for this directory's modules, so the
# body-slicing helpers of the sibling scheduler gates are imported
# instead of re-implemented: two slicers would be two judgements about
# the same file, and they would drift.
sys.path.insert(0, str(Path(__file__).resolve().parent))

from test_frontend_scheduler_poll_resilience import _catch_block  # noqa: E402
from test_scheduler_view_present import _function_body, _source  # noqa: E402


#: The panel's four states, each its own element.
_STATE_IDS = (
    "scheduler-stale-banner",
    "scheduler-error",
    "scheduler-empty",
    "scheduler-reconnect-banner",
)

#: The button in the error state: the operator asks for another read.
_RETRY_BUTTON_ID = "scheduler-error-retry"

#: The button in the empty state: the operator asks for a plan.
_NEW_PLAN_BUTTON_ID = "scheduler-empty-new-plan"

#: The element that carries the moment the last good frame was read.
_STALE_TIME_ID = "scheduler-stale-time"

#: The renderer of each state.  Four renderers, four states: a
#: branch that drew two of them at once would be a branch that cannot
#: tell the operator which one happened.
_EMPTY_RENDERER = "renderSchedulerEmptyState"
_ERROR_RENDERER = "renderSchedulerErrorState"
_STALE_RENDERER = "renderSchedulerStaleState"
_RECONNECT_RENDERER = "renderSchedulerReconnectState"

#: The question the failure path asks before it draws a failed update:
#: did the request reach the server at all?  A failure that never got
#: through is a reconnect, not a failed update.
_TRANSPORT_CHECK = "isTransportFailure"

#: The renderer that draws the panel's one list of cards — the success
#: path's own drawing.
_CARDS_RENDERER = "renderSchedulerCards"

#: The renderer that shows exactly one of the four states.
_STATE_RENDERER = "renderSchedulerState"

#: The failure path's decision: an error state or a stale banner.
_FAILURE_RENDERER = "renderSchedulerErrorOrStale"

#: The memory of the last read that succeeded.  It is the banner's
#: timestamp and nothing else: it says how old the frame is, and it does
#: not decide which state a failure is drawn as.
_LAST_SUCCESS = "_schedulerLastSuccessAt"

#: The panel's one list of cards.  The failure path asks this list what
#: it holds, because the list is the only thing that knows whether there
#: is a frame to keep.
_CARD_LIST_ID = "scheduler-plan-list"

#: The attribute a drawn card carries.  Counting the cards by this
#: attribute counts the cards on the screen and nothing else.
_CARD_ATTRIBUTE = "data-plan-id"

#: The question the failure path asks: does the list hold **no** card?
#: ``!cards.length`` is the form of it this gate pins — the branch that
#: asks it is the branch that draws the error state.
_ZERO_CARD_GUARD = re.compile(r"!\s*[A-Za-z_$][\w$]*\.length")

#: The mark a duration carries once the read that measured it is old.
_STALE_MARK = "SCHEDULER_STALE_MARK"


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _element_attributes(html: str, element_id: str) -> str:
    """Return the attribute string of the opening tag of ``element_id``.

    Raises :class:`AssertionError` when the id is absent, so a gate that
    cannot find what it looks for fails loudly instead of matching
    nothing and passing.
    """
    match = re.search(
        r"<[a-z]+([^>]*\bid=\"" + re.escape(element_id) + r"\"[^>]*)>", html
    )
    assert match is not None, f'id="{element_id}" not found'
    return match.group(1)


def _classes(attributes: str) -> list[str]:
    """Return the class names the attribute string carries."""
    match = re.search(r"\bclass\s*=\s*\"([^\"]*)\"", attributes)
    return match.group(1).split() if match else []


def _binding_body(source: str, selector: str) -> str:
    """Return the body of the ``safeBind`` call that binds ``selector``.

    The scheduler's bindings are made through ``safeBind()``, and the
    body of that call is what the operator's button does.  Raises
    :class:`AssertionError` when the selector is not bound at all, so
    a button that was never wired cannot pass as a wired one.
    """
    pattern = re.compile(
        r"safeBind\(\s*\"" + re.escape(selector) + r"\"(?P<args>[^;]*)\)\s*;",
        re.DOTALL,
    )
    match = pattern.search(source)
    assert match is not None, f'safeBind("{selector}", ...) not found'
    return match.group("args")


# ---------------------------------------------------------------------------
# Tests
# ---------------------------------------------------------------------------


def test_empty_state_distinct_from_error() -> None:
    """「没有计划」 and 「没读到计划」 must be two different branches.

    The empty state is a fact about a read that **succeeded**: the
    server answered and it had no plan.  The error state is a fact
    about a read that **failed**: nobody knows what is there.  An
    operator who reads the first one when the second one happened
    believes every plan has finished — the quietest and the most
    expensive failure the panel can have.

    So the two are two different elements, two different renderers, and
    they are reached from two different paths: the empty one from a
    read that carried no plan, the error one only from a read that
    failed.

    And the empty state is **hidden in the markup**.  Before the first
    read has landed the panel knows nothing, and a panel that says
    「当前没有计划」 before it has read anything is not reporting a
    fact — it is making one up.
    """
    html = _source(_INDEX_HTML)
    js = _source(_APP_JS)

    # The four states are four different elements, each with a class
    # of its own.
    state_offsets = []
    for state_id in _STATE_IDS:
        attributes = _element_attributes(html, state_id)
        classes = _classes(attributes)
        assert classes, (
            f"#{state_id} carries no class at all. The four states are "
            "told apart by their own class, not by their text."
        )
        state_offsets.append((state_id, classes))
    for index, (state_id, classes) in enumerate(state_offsets):
        others: set[str] = set()
        for other_index, (_, other_classes) in enumerate(state_offsets):
            if other_index != index:
                others |= set(other_classes)
        assert set(classes) - others, (
            f"#{state_id} shares every class it carries with another "
            "state container. The four states have to be told apart by a "
            "class of their own."
        )

    # The empty state is hidden before anything has been read.
    empty_classes = _classes(_element_attributes(html, "scheduler-empty"))
    assert "hidden" in empty_classes, (
        "#scheduler-empty is on screen before the first read has landed. "
        "A panel that says 「当前没有计划」 before it has read anything "
        "tells the operator that every plan has finished — and a first "
        "read that fails leaves that picture exactly where it is."
    )

    # Two renderers, two states, and each one asks for its own state.
    empty_body = _function_body(js, _EMPTY_RENDERER)
    error_body = _function_body(js, _ERROR_RENDERER)
    assert "SCHEDULER_STATE_EMPTY" in empty_body, (
        f"{_EMPTY_RENDERER}() does not ask for the empty state. The "
        "branch that says 「there is no plan」 must say it in the empty "
        "state, and not in one of the others."
    )
    assert "SCHEDULER_STATE_ERROR" in error_body, (
        f"{_ERROR_RENDERER}() does not ask for the error state. The "
        "branch that says 「the read failed」 must say it in the error "
        "state, and not in one of the others."
    )

    # The failure path never reaches the empty state, and the success
    # path never reaches the error state.
    state_loader = _function_body(js, "loadSchedulerState")
    failure_path = _catch_block(state_loader, "loadSchedulerState")
    assert _EMPTY_RENDERER not in failure_path, (
        f"the failure path of loadSchedulerState() reaches "
        f"{_EMPTY_RENDERER}(). A read that failed says nothing about how "
        "many plans there are; answering it with 「当前没有计划」 is the "
        "failure this panel must not have."
    )
    cards_body = _function_body(js, _CARDS_RENDERER)
    assert _ERROR_RENDERER not in cards_body, (
        f"{_CARDS_RENDERER}() reaches {_ERROR_RENDERER}(). The cards are "
        "drawn out of a read that succeeded; the error state belongs to "
        "the read that failed."
    )
    assert _STALE_RENDERER not in cards_body, (
        f"{_CARDS_RENDERER}() reaches {_STALE_RENDERER}(). The stale "
        "banner belongs to a read that failed; the cards belong to the "
        "read that succeeded."
    )

    # Each state carries the way out of it: the empty state offers a
    # plan, the error state offers another read.
    assert f'id="{_NEW_PLAN_BUTTON_ID}"' in html, (
        f"the empty state has no 新建计划 entry (#{_NEW_PLAN_BUTTON_ID}). "
        "「当前没有计划」 is an answer with no way forward in it."
    )
    assert f'id="{_RETRY_BUTTON_ID}"' in html, (
        f"the error state has no 重试 entry (#{_RETRY_BUTTON_ID}). The "
        "operator is told the read failed and is given nothing to do "
        "about it."
    )


def test_stale_banner_preserves_last_success() -> None:
    """A failed refresh must keep the frame it had, and date it.

    The panel polls every five seconds.  When the backend goes away
    for a moment, the panel holds the last thing the server said about
    the fleet — and that thing is worth more than an error that
    replaced it, because the operator is looking at a plan that may be
    running.  So the cards stay, and a banner says the data is old and
    when it was read.

    The durations on the cards are the server's own measurement of the
    plan's clock, taken on the read that drew the card.  That read
    failed, so the number on screen has stopped walking — and a number
    that has stopped walking has to say so, or it reads as a live
    number that happens not to have moved.

    Which of the two states a failure is drawn as is decided by the
    **scene**, not by a memory of the last good read: the failure path
    counts the cards the list holds right now.  A read that succeeded
    and carried no plan drew no card, so the failure after it has
    nothing to keep — and the operator has to see the error state
    there, not a banner about a frame the panel never had.
    """
    js = _source(_APP_JS)
    html = _source(_INDEX_HTML)

    stale_body = _function_body(js, _STALE_RENDERER)

    # The cards stay.
    assert "clearSchedulerPlans" not in stale_body, (
        f"{_STALE_RENDERER}() empties the plan list. The frame the panel "
        "holds is the last thing the server said about the fleet; "
        "throwing it away leaves the operator with nothing at all."
    )
    assert "innerHTML" not in stale_body, (
        f"{_STALE_RENDERER}() writes into the plan list. A failed refresh "
        "must not touch the cards it already drew."
    )

    # The banner says when the last good frame was read.
    assert "最后成功时间" in html, (
        "the stale banner does not say 最后成功时间. A banner that only "
        "says the update failed tells the operator that something is "
        "wrong and nothing about how old the data in front of them is."
    )
    assert f'id="{_STALE_TIME_ID}"' in html, (
        f"the stale banner has nowhere to put the moment of the last good "
        f"read (#{_STALE_TIME_ID})."
    )
    assert "schedulerClockText" in stale_body, (
        f"{_STALE_RENDERER}() does not write a time into the banner. The "
        "moment of the last good read is what makes the frame readable "
        "as a frame."
    )
    assert _LAST_SUCCESS in stale_body, (
        f"{_STALE_RENDERER}() does not read {_LAST_SUCCESS}. The time in "
        "the banner is the time of the last read that succeeded — the "
        "banner must not read the clock instead."
    )

    # The durations are marked as expired.
    assert "markSchedulerDurationsStale" in stale_body, (
        f"{_STALE_RENDERER}() does not mark the durations. A duration "
        "that has stopped walking still reads as a live number unless it "
        "says it is old."
    )
    marker_body = _function_body(js, "markSchedulerDurationsStale")
    assert 'data-fact="runtime"' in marker_body, (
        "markSchedulerDurationsStale() does not look at the runtime "
        "facts. The duration is the fact that has stopped walking."
    )
    assert _STALE_MARK in marker_body, (
        f"markSchedulerDurationsStale() does not write the stale mark "
        f"({_STALE_MARK})."
    )

    # The stale branch is the one that keeps a frame: the failure path
    # asks for it only when there is a frame to keep.
    failure_body = _function_body(js, _FAILURE_RENDERER)
    assert _STALE_RENDERER in failure_body, (
        f"{_FAILURE_RENDERER}() never reaches {_STALE_RENDERER}()."
    )
    assert _ERROR_RENDERER in failure_body, (
        f"{_FAILURE_RENDERER}() never reaches {_ERROR_RENDERER}()."
    )

    # The failure path asks the **scene** which state it is in: it counts
    # the cards the list holds right now.  A read that succeeded and
    # carried no plan drew no card, so the failure after it has nothing
    # to keep — and a panel that remembered only 「the last read
    # succeeded」 would call that a frame and hang a banner over a panel
    # that holds nothing, telling the operator 「here is what I knew a
    # moment ago」 about a list that has never held anything.
    assert _LAST_SUCCESS not in failure_body, (
        f"{_FAILURE_RENDERER}() reads {_LAST_SUCCESS}. The frame to keep is "
        "what the list actually holds, not what a timestamp remembers: a "
        "read that succeeded and carried no plan drew no card, so the "
        "failure after it has nothing to keep. The timestamp is the "
        "banner's business — it says how old the frame is — and it must "
        "not decide which state the panel is in."
    )
    assert _CARD_LIST_ID in failure_body, (
        f"{_FAILURE_RENDERER}() does not look at the panel's own list of "
        f"cards (#{_CARD_LIST_ID}). The scene is the only thing that knows "
        "whether there is a frame to keep."
    )
    assert _CARD_ATTRIBUTE in failure_body, (
        f"{_FAILURE_RENDERER}() does not count the cards by the attribute "
        f"they carry ({_CARD_ATTRIBUTE}). A count of anything else is a "
        "count of something other than the cards on the screen."
    )
    guard = _ZERO_CARD_GUARD.search(failure_body)
    assert guard is not None, (
        f"{_FAILURE_RENDERER}() does not ask whether the list holds no card "
        "at all. No cards means the error state — the panel knows nothing; "
        "cards mean the stale banner — the panel knows what it knew a "
        "moment ago."
    )

    # The two sides of the failure are the two states, and the count is
    # what tells them apart: the branch that asks 「is there anything to
    # keep?」 is the branch that draws the error state.
    tail = failure_body[guard.end() :]
    error_at = tail.find(_ERROR_RENDERER)
    stale_at = tail.find(_STALE_RENDERER)
    assert error_at != -1 and stale_at != -1, (
        f"{_FAILURE_RENDERER}() does not draw both states: the error state "
        f"at {error_at} and the stale state at {stale_at}, counted from the "
        "card count."
    )
    assert error_at < stale_at, (
        f"{_FAILURE_RENDERER}() does not draw the error state for a list "
        "that holds no card. The branch that asks 「is there anything to "
        "keep?」 is the branch that draws the error state; the other one "
        "draws the stale banner."
    )

    # The last good read is remembered: a success records the moment.
    assert _LAST_SUCCESS in _function_body(js, "loadSchedulerState"), (
        f"loadSchedulerState() does not record {_LAST_SUCCESS}. Without "
        "the moment of the last good read the banner cannot say how old "
        "the frame is."
    )

    # The mark is visible: the stylesheet gives the expired duration a
    # look of its own.
    css = _source(_STYLE_CSS)
    assert "data-stale" in css, (
        "style.css has no rule for a stale duration. The mark is in the "
        "markup, but a mark nobody can see is not a mark."
    )


def test_retry_clears_error() -> None:
    """A retry that succeeds must clear the error and redraw the panel.

    The error state is the only state that says 「the read failed」, and
    it is the one state the operator can do something about: the 重试
    button asks for another read.  When that read succeeds, the error
    has to go — the panel is not broken any more, and a banner that
    outlived its failure is a lie of its own.

    The four states are shown one at a time, and the success path
    asks for a state that is not the error one, so the error cannot
    survive a successful read.
    """
    js = _source(_APP_JS)
    html = _source(_INDEX_HTML)

    # The button is there and it is wired to another read.
    assert f'id="{_RETRY_BUTTON_ID}"' in html, (
        f"the error state has no retry button (#{_RETRY_BUTTON_ID})."
    )
    binding = _binding_body(js, f"#{_RETRY_BUTTON_ID}")
    assert "loadSchedulerState(" in binding, (
        f'the "#{_RETRY_BUTTON_ID}" button does not read the read model '
        "again. A retry that reads nothing retries nothing."
    )

    # Exactly one of the four states is on screen: each container is
    # shown only when the state is its own, and the four states are
    # four different constants.
    state_body = _function_body(js, _STATE_RENDERER)
    pairs = re.findall(
        r"schedulerToggle\(\s*\$\(\"#([a-z-]+)\"\)\s*,\s*state\s*===\s*"
        r"SCHEDULER_STATE_(\w+)\s*\)",
        state_body,
    )
    assert len(pairs) == len(_STATE_IDS), (
        f"{_STATE_RENDERER}() asks for {len(pairs)} of the four states, "
        f"not {len(_STATE_IDS)}. A container that is not asked for is a "
        "container whose showing is up to whatever happened to it last."
    )
    shown = {container: state for container, state in pairs}
    assert set(shown) == set(_STATE_IDS), (
        f"{_STATE_RENDERER}() does not ask for every state container; it "
        f"asks for {sorted(shown)}."
    )
    assert len(set(shown.values())) == len(_STATE_IDS), (
        f"two state containers are shown by the same state ({shown}). One "
        "state drawn in two places is not one state: the operator sees "
        "two facts where there is one."
    )

    # The success path asks for a state that is not the error one, so a
    # read that succeeds takes the error off the screen.
    cards_body = _function_body(js, _CARDS_RENDERER)
    assert "SCHEDULER_STATE_OK" in cards_body, (
        f"{_CARDS_RENDERER}() does not ask for the plain state. A read "
        "that succeeded and carried plans leaves no state on the screen "
        "— and in particular it takes the error state off it."
    )
    empty_body = _function_body(js, _EMPTY_RENDERER)
    assert "SCHEDULER_STATE_EMPTY" in empty_body, (
        f"{_EMPTY_RENDERER}() does not ask for the empty state, so a "
        "successful read that carried no plan would leave the error "
        "state on the screen."
    )
    assert "SCHEDULER_STATE_ERROR" not in cards_body, (
        f"{_CARDS_RENDERER}() asks for the error state. A read that "
        "succeeded is not a failed read."
    )
    assert "SCHEDULER_STATE_ERROR" not in empty_body, (
        f"{_EMPTY_RENDERER}() asks for the error state. A read that "
        "succeeded and carried no plan is not a failed read."
    )


def test_a_cut_connection_is_a_reconnect_and_not_a_failed_update() -> None:
    """A read that never reached the server is drawn as the reconnect state.

    A backend restart is a connection that was refused or cut: the
    request never came back with a response, so nothing was refused and
    no update failed.  The panel that says 「数据更新失败」 for that sends
    the operator looking for a fault that is not there — the server is
    restarting, and the next read will say so by succeeding.

    So the failure path asks **what answered** before it draws anything:
    a failure that never got through is the reconnect state, and a
    failure the server did answer keeps the semantics it always had —
    the stale banner over the frame it kept, the error state when it
    has nothing to keep.

    The reconnect state keeps the frame for the same reason the stale
    banner does: it is the last thing the server said about the fleet,
    and the operator may be looking at a plan that is running right now.
    """
    js = _source(_APP_JS)

    failure_body = _function_body(js, _FAILURE_RENDERER)

    # The failure path asks whether anything answered at all.
    assert _TRANSPORT_CHECK in failure_body, (
        f"{_FAILURE_RENDERER}() never asks whether the read reached the "
        "server. A connection that was cut and a refusal the server "
        "answered with are different facts, and the panel cannot tell "
        "them apart without asking."
    )
    assert _RECONNECT_RENDERER in failure_body, (
        f"{_FAILURE_RENDERER}() never reaches {_RECONNECT_RENDERER}(). A "
        "read that never reached the server has to be drawn as the "
        "reconnect state, not as a failed update."
    )

    # The question comes first: the reconnect branch is taken before
    # the scene is asked, so a cut connection never reaches the stale
    # banner or the error state at all.
    transport_at = failure_body.find(_TRANSPORT_CHECK)
    error_at = failure_body.find(_ERROR_RENDERER)
    stale_at = failure_body.find(_STALE_RENDERER)
    assert transport_at < error_at < stale_at, (
        f"{_FAILURE_RENDERER}() draws the error state at {error_at} and the "
        f"stale state at {stale_at}, but it only asks about the transport "
        f"at {transport_at}. The question comes first: a cut connection "
        "must never be drawn as a failed update."
    )

    # And the reconnect state keeps the frame.
    reconnect_body = _function_body(js, _RECONNECT_RENDERER)
    assert "clearSchedulerPlans" not in reconnect_body, (
        f"{_RECONNECT_RENDERER}() empties the plan list. The frame the "
        "panel holds is the last thing the server said about the fleet; "
        "throwing it away leaves the operator with nothing at all."
    )
    assert "SCHEDULER_STATE_RECONNECT" in reconnect_body, (
        f"{_RECONNECT_RENDERER}() does not ask for the reconnect state. The "
        "branch that says 「the connection is interrupted」 must say it in "
        "the reconnect state, and not in one of the others."
    )

