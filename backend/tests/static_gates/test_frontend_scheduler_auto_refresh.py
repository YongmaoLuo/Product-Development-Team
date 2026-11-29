"""The scheduler view must keep itself current while it is open.

Why this gate exists
--------------------
The scheduler panel answers the question "why is this plan not
running", and that question is answered by a read model the backend
changes under the operator's feet: a plan is queued, then it is
running, then it fails.  The panel used to read that model exactly
once — when the view was opened — and the only way to read it again
was the refresh button.  A backend that is working perfectly therefore
looks like a backend that has stopped: the panel keeps showing the
state from the moment it was opened, and the operator has to know to
press the button to find out.

The fix is a timer, and a timer has three ways to go wrong, each of
them invisible in the browser:

1. **No named interval.**  ``setInterval(refresh, 5000)`` hides the
   cadence in a literal, so the number cannot be found, cannot be
   changed, and cannot be asserted on.  The gate pins the interval to
   a named constant instead.
2. **Two timers.**  A timer that is started on every visit and never
   stopped doubles, then triples: the second visit to the panel issues
   two requests per tick, the third issues three.  The panel looks
   fine and the API quietly takes three times the load.  The gate
   requires the start function to clear the previous timer *before*
   it sets a new one.
3. **A reload instead of a redraw.**  The cheapest way to make a
   stale page current is ``location.reload()`` — and it throws away
   the operator's place, their scroll position, and the panel they
   were reading.  The gate requires the refresh to reuse the two
   loaders that already exist, and requires the file to carry no
   ``location.reload`` at all.

The rules
---------
* ``SCHEDULER_POLL_MS`` is a named constant and the timer is created
  with it.
* The panel has **one** timer.  An opened card adds a second *read* to
  a tick, not a second timer: a timer of its own would put the card's
  moment and the read model's moment out of step, and the panel's
  request count would depend on how many timers were running.
* ``startSchedulerPolling()`` stops the previous timer before it sets
  a new one.
* ``refreshScheduler()`` re-reads the read model through the loader
  that already exists — ``loadSchedulerState()`` — and the file carries
  no ``location.reload``.
* The panel's 「可操作的计划」 block is gone from the markup (it was a
  superset of the two blocks that remain), so the file names neither
  ``loadSchedulerPlans()`` nor ``renderSchedulerPlans()``: a loader for
  a table that is not there any more finds nothing and throws on the
  next line.
* Opening the scheduler view starts the timer; leaving it stops the
  timer; the manual refresh button keeps working exactly as before.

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

from test_scheduler_view_present import _function_body, _source  # noqa: E402


_REPO_ROOT = Path(__file__).resolve().parents[3]
_APP_JS = _REPO_ROOT / "frontend" / "app.js"
_INDEX_HTML = _REPO_ROOT / "frontend" / "index.html"


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _binding_body(source: str, selector: str) -> str:
    """Return the text of the ``safeBind("<selector>", ...)`` block.

    The block starts at the ``safeBind("`` that names *selector* and
    runs until the next ``safeBind("`` — the bindings are written one
    after another, so the next one is the end of this one.

    Raises :class:`AssertionError` when the binding is absent, so a
    renamed button fails loudly instead of matching nothing and
    passing.
    """
    marker = f'safeBind("{selector}"'
    start = source.find(marker)
    assert start != -1, f'safeBind("{selector}") not found in the source'
    end = source.find('safeBind("', start + len(marker))
    if end == -1:
        end = len(source)
    return source[start:end]


# ---------------------------------------------------------------------------
# Tests
# ---------------------------------------------------------------------------


def test_poll_interval_is_a_named_constant() -> None:
    """The cadence must be a named constant, and the timer must use it.

    A literal in the ``setInterval`` call is a number nobody can find,
    change, or assert on: the only way to learn how often the panel
    refreshes is to read the line and count.  The constant makes it a
    property of the panel rather than a detail of one call.
    """
    source = _source(_APP_JS)

    assert "const SCHEDULER_POLL_MS = 5000;" in source, (
        "frontend/app.js has no `const SCHEDULER_POLL_MS = 5000;`. The "
        "refresh cadence must be a named constant: the panel's poll "
        "interval is a property of the panel, and a literal inside "
        "the setInterval call cannot be found or changed."
    )

    body = _function_body(source, "startSchedulerPolling")
    assert "setInterval(refreshScheduler, SCHEDULER_POLL_MS)" in body, (
        "startSchedulerPolling() does not create the timer with "
        "setInterval(refreshScheduler, SCHEDULER_POLL_MS). Either the "
        "timer polls something other than refreshScheduler(), or the "
        "interval is a literal instead of the named constant."
    )


def test_one_timer_replaces_the_previous_one() -> None:
    """Starting the timer must clear the previous one first.

    A timer that is started on every visit and never stopped doubles
    on the second visit and triples on the third: the panel still
    looks right, and the API quietly takes three times the load. The
    order matters — the previous timer has to be stopped *before* the
    new one is set, or the two overlap for an interval.
    """
    body = _function_body(_source(_APP_JS), "startSchedulerPolling")

    stop_index = body.find("stopSchedulerPolling()")
    interval_index = body.find("setInterval(")

    assert stop_index != -1, (
        "startSchedulerPolling() never calls stopSchedulerPolling(). "
        "Each visit to the scheduler view would leave another timer "
        "running, and the requests per tick would grow with every "
        "visit."
    )
    assert interval_index != -1, (
        "startSchedulerPolling() sets no timer at all — the scheduler "
        "view would still be read only once, when it is opened."
    )
    assert stop_index < interval_index, (
        "startSchedulerPolling() sets the new timer before stopping the "
        "old one. The two overlap, so the panel issues two requests per "
        "tick for as long as both are alive."
    )


def test_single_scheduler_timer() -> None:
    """The panel must have exactly one timer, and it must be this one.

    The panel reads the read model every five seconds, and an opened
    card adds a second read to that tick.  A second timer would make
    the two independent: the card would be read on its own schedule, the
    read model on another, and the two moments would stop belonging
    together — and the panel's request count would depend on how many
    timers happened to be running.

    So there is one timer, it is made from the named constant, and
    neither the opened card's reader nor the refresh carries a timer of
    its own.  The other timers in the file belong to other views (the
    interview, the execution badge, the verification panel) and are not
    the panel's.
    """
    source = _source(_APP_JS)

    assert source.count("const SCHEDULER_POLL_MS = 5000;") == 1, (
        "frontend/app.js does not declare `const SCHEDULER_POLL_MS = "
        "5000;` exactly once. The cadence is a property of the panel, and "
        "a second declaration would be a second cadence."
    )

    intervals = [
        match
        for match in re.finditer(r"setInterval\(([^)]*)\)", source)
        if "SCHEDULER_POLL_MS" in match.group(1)
    ]
    assert len(intervals) == 1, (
        f"frontend/app.js creates {len(intervals)} timers from "
        "SCHEDULER_POLL_MS. The panel has one cadence; a second timer "
        "would read the panel on a schedule of its own."
    )

    # The constant is used in one place only: the declaration and the
    # timer it makes.
    for match in re.finditer(r"\bSCHEDULER_POLL_MS\b", source):
        line_start = source.rfind("\n", 0, match.start()) + 1
        line_end = source.find("\n", match.start())
        line = source[line_start : line_end if line_end != -1 else len(source)]
        assert "const SCHEDULER_POLL_MS" in line or "setInterval(" in line, (
            f"SCHEDULER_POLL_MS is used outside the declaration and the "
            f"timer it makes: {line.strip()!r}. The cadence is one number, "
            "read in one place."
        )

    body = _function_body(source, "startSchedulerPolling")
    assert "setInterval(refreshScheduler, SCHEDULER_POLL_MS)" in body, (
        "the panel's timer is not `setInterval(refreshScheduler, "
        "SCHEDULER_POLL_MS)`. Either the timer polls something other than "
        "the refresh, or the interval is a literal instead of the named "
        "constant."
    )

    # The opened card's read rides on the tick the panel already has; it
    # is not given a timer of its own.  ``startSchedulerPolling()`` is
    # the one place a timer is made, and it is the panel's single timer
    # — so it is not on this list.
    for name in (
        "refreshScheduler",
        "togglePlanCard",
        "refreshExpandedPlan",
    ):
        function = _function_body(source, name)
        assert "setInterval(" not in function, (
            f"{name}() creates a timer. The panel has one cadence, and the "
            "opened card's read rides on it."
        )
        assert "setTimeout(" not in function, (
            f"{name}() creates a timer. The panel has one cadence, and the "
            "opened card's read rides on it."
        )


def test_refresh_redraws_without_reloading_and_reuses_the_endpoints() -> None:
    """The refresh must redraw through the existing loaders, and the
    file must not reload the page.

    ``location.reload()`` is the tempting shortcut: it makes a stale
    page current in one line. It also throws away the operator's
    place — the view they were in, their scroll position, whatever they
    had typed. The panel already has a loader that reads the read
    model and redraws it; the refresh must go through that one.

    The endpoint is checked as well, because a refresh that quietly
    reads a different URL is a refresh that shows the wrong thing:
    ``/scheduler/state`` is the capacity and the queue, and it is the
    read model the whole panel is built on.
    """
    source = _source(_APP_JS)

    body = _function_body(source, "refreshScheduler")
    assert "loadSchedulerState(" in body, (
        "refreshScheduler() does not call loadSchedulerState(). The "
        "capacity and the queue would keep showing the state from the "
        "moment the view was opened."
    )

    state_body = _function_body(source, "loadSchedulerState")
    assert 'api("/scheduler/state")' in state_body, (
        "loadSchedulerState() does not read /scheduler/state through "
        "api(). The refresh would read a different URL than the one "
        "the panel is built on — and a request outside the wrapper "
        "would be answered 403 by the request guard."
    )

    assert "location.reload" not in source, (
        "frontend/app.js contains location.reload. A reload throws away "
        "the operator's place in the page — the view they were in, "
        "their scroll position, whatever they had typed — so the "
        "refresh must redraw the panel instead."
    )


def test_the_deleted_plans_block_is_not_read_again() -> None:
    """The 「可操作的计划」 block is gone; nothing may read it.

    The block was a superset of the two blocks that remain: every plan
    it showed was already named in the queue or in the running list.
    It is gone from the markup, and the loader that filled it is gone
    with it.

    A loader left behind is not harmless.  ``#scheduler-plans-list``
    resolves to nothing, so the panel throws on the next line — and the
    blocks that are still wanted go blank with it.  The refresh is the
    place where this would bite hardest: it runs every five seconds, so
    the panel would go blank and come back every five seconds.

    2026-11-16（任务 21 之后）：三张表已经收敛成一个有序列表
    （`#scheduler-plan-list`），每一张卡片都从读模型自己的 `plans[]` 行画
    出来——在跑、排队、终态的计划都在那一个列表里。所以这里钉住的是
    **同一个读模型**：面板不再为卡片去读第二个来源，也不再有第二个
    目标不存在的 loader。
    """
    source = _source(_APP_JS)

    for name in ("loadSchedulerPlans", "renderSchedulerPlans"):
        assert name not in source, (
            f"frontend/app.js still names {name}. The 「可操作的计划」 "
            "block is gone from the markup, so the loader finds nothing "
            "and the panel goes blank around it."
        )

    # The one list is where every plan's card is drawn, and the rows it
    # draws them from are the read model's own — running, queued and
    # terminal alike.  A card that had to be fetched from somewhere
    # else would cost a request per card per tick.
    assert "#scheduler-plan-list" in source, (
        "frontend/app.js does not draw into #scheduler-plan-list. The "
        "panel's one list is where every plan's card is drawn."
    )
    assert 'id="scheduler-plan-list"' in _source(_INDEX_HTML), (
        "frontend/index.html has no #scheduler-plan-list: the panel would "
        "have nowhere to draw its cards, and every plan would be a table "
        "row that cannot be folded."
    )

    renderer = _function_body(source, "renderSchedulerCards")
    assert "data.plans" in renderer, (
        "renderSchedulerCards() does not draw from the read model's own "
        "`plans` rows. The cards must come out of the one read the tick "
        "already makes."
    )


def test_view_entry_starts_polling_and_manual_refresh_stays() -> None:
    """Opening the view starts the timer, leaving it stops the timer,
    and the manual refresh button keeps working.

    The timer has to be tied to the view: started when the panel is
    opened, stopped when the panel is left. A timer that is never
    stopped keeps asking the API about a panel nobody is looking at,
    and a timer that is never started leaves the panel stale.

    The manual refresh button is not removed by auto-refresh — it is
    the one that answers immediately. An operator who has just started
    a plan should not have to wait for the next tick.
    """
    source = _source(_APP_JS)

    open_body = _binding_body(source, "#btn-open-scheduler")
    assert "startSchedulerPolling()" in open_body, (
        'the "#btn-open-scheduler" binding does not call '
        "startSchedulerPolling(). Opening the scheduler view would read "
        "the read model once and then never again."
    )

    manual_body = _binding_body(source, "#btn-refresh-scheduler")
    assert "loadSchedulerState(" in manual_body, (
        'the "#btn-refresh-scheduler" binding no longer reads the read '
        "model. The manual refresh is the button that answers "
        "immediately; the timer does not replace it."
    )
    assert "loadSchedulerPlans(" not in manual_body, (
        'the "#btn-refresh-scheduler" binding reads the plans. The '
        "「可操作的计划」 block is gone from the markup, so the read "
        "finds nothing and the panel throws on the next line."
    )

    home_body = _function_body(source, "goHome")
    assert "stopSchedulerPolling()" in home_body, (
        "goHome() does not call stopSchedulerPolling(). Leaving the "
        "scheduler view would leave its timer running, and the panel "
        "would keep being refreshed while the operator is on another "
        "view."
    )
