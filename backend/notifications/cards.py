"""Feishu card builders — pure functions, moved from ``tools/main.py``.

Why this exists
---------------
The original card builders lived in ``tools/main.py`` because the
bridge daemon owned the Feishu push. After moving push into the backend (event-driven via ``state_events.py``), the builders
need to live somewhere the backend can import — without dragging
the rest of the bridge (Telegram, polling loop, Bitable sync) into
the backend's import graph.

This module is a verbatim copy of the original ``_build_*_card``
functions with the ``self`` parameter dropped — they were always
pure. The audit comments explaining each section's design history
are preserved so future maintainers see the same context the
original authors saw.

The builders take the same dict shapes as the JSON the bridge used
to poll over HTTP — that contract is owned by ``server.py``'s
``/api/plan/{id}/summary``, ``/api/execution/{id}/progress``, and
``/api/verification/{id}/progress`` handlers, which are the data
source the notifier feeds into these builders.
"""

from __future__ import annotations

import os
import time
from collections.abc import Mapping
from dataclasses import replace
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional, Tuple

# The card's wording comes from ONE source (architecture decision points
# 2 and 3):
#
#   * ``plan_state.phase_label`` — the only phase-label table.  The card
#     keeps no local one; a phase it does not know reads 「未知阶段」,
#     the same way it reads on every other channel.
#   * ``plan_status.build_progress_view`` — the only builder that turns
#     a plan snapshot into display text.  The card renders that view
#     instead of translating the snapshot a second time, so the counts,
#     the round and the duration on the card are the very strings the
#     page shows.
from plan_state import UNKNOWN_PHASE_LABEL, phase_label
from plan_status import PlanStatus, RuntimeView, build_progress_view


# ---------------------------------------------------------------------------
# Module constants
# ---------------------------------------------------------------------------

#: Origin marker the progress / summary endpoints stamp on task rows that
#: exist only in the ``plan_tasks`` ledger — the plan's static DAG
#: (``tasks.json``) has no such task.
DB_ORPHAN_TERMINAL_ORIGIN = "db_orphan_terminal"

#: Heading of the task-progress section. The card's wording, kept as a
#: constant so a surface that shows the same facts (the scheduler
#: page's plan-detail panel) reuses the card's title instead of
#: writing a second one.
TASK_SUMMARY_TITLE = "**📋 任务执行状态：**"

#: Heading of the running-tasks section, when one task is running.
IN_PROGRESS_TITLE = "🔄 **正在执行：**"

#: Heading of the running-tasks section, when several tasks run in
#: parallel. ``{n}`` is the number of running tasks.
IN_PROGRESS_PARALLEL_TITLE = "🔄 **正在执行（{n} 个并行）：**"

#: The headings of the three blocks that are FOLDED into a panel.
#: 2026-12-28: the panel's header says the heading, so the heading is
#: not repeated inside the panel — and these are the strings the fold
#: matches on.
FAILED_TASKS_HEADING = "**❌ 失败任务详情：**"
BLOCKED_TASKS_HEADING = "**🚧 被阻塞的待执行任务：**"
SKIPPED_TASKS_HEADING = "**⏭ 跳过的任务：**"

#: The heading of the execution window's 「上一次验证」 block.
#:
#: 2026-12-30: the card grew a SECOND window.  A plan that is executing
#: used to hide the verification record entirely, so nobody watching
#: the executor could see what the last verification round concluded.
#: This is the ONE new wording the change adds — every line inside the
#: block is written by :func:`_verification_sections`, the same builder
#: the verification window uses.
LAST_VERIFICATION_HEADING = "🔍 **上一次验证：**"


def drop_terminal_db_orphans(
    summary: Optional[Dict[str, Any]],
    execution_progress: Optional[Dict[str, Any]],
) -> Tuple[Optional[Dict[str, Any]], Optional[Dict[str, Any]]]:
    """Strip superseded DB-only tasks from a card's render inputs.

    2026-09-17. Rows that exist only in the ``plan_tasks`` ledger are tasks
    the plan has already superseded: the dispatcher refuses to schedule
    them (``agent._load_tasks`` Phase 2 supersedes terminal orphans) and
    the executor logs them as such at startup (``task_orphans_reconciled``).
    Rendering them as ❌ failures is misleading — a superseded task has
    been replaced, so it should not appear on the card at all. On one
    plan, three refiner-split *parents* surfaced as content-free
    "Task X (DB-only)" failures,
    and because the plan had been idle since the split, they were also the
    five most recent "完成活动" entries.

    They were also inflating the progress bar: ``79% (44/56)`` counted ten
    long-dead rows against a 46-task plan.

    Args:
        summary: ``/api/plan/{id}/summary`` payload (or None).
        execution_progress: ``/api/execution/{id}/progress`` payload (or None).

    Returns:
        ``(summary, execution_progress)`` copies with the orphan rows
        removed from the task list and their statuses decremented from the
        counts. Inputs are never mutated — the caller may hold the originals
        (the notifier persists raw snapshots for operator inspection).
    """
    # Which rows are we dropping? Read them from whichever payload carries
    # the task list; both endpoints stamp the same marker.
    dropped_ids: set = set()
    dropped_statuses: Dict[str, int] = {}
    tasks = (execution_progress or {}).get("tasks")
    if isinstance(tasks, list):
        for t in tasks:
            if not isinstance(t, dict):
                continue
            if t.get("_origin") != DB_ORPHAN_TERMINAL_ORIGIN:
                continue
            tid = t.get("id")
            if tid:
                dropped_ids.add(str(tid))
            status = str(t.get("status") or "pending")
            dropped_statuses[status] = dropped_statuses.get(status, 0) + 1

    if not dropped_ids:
        return summary, execution_progress

    new_progress = None
    if isinstance(execution_progress, dict):
        new_progress = dict(execution_progress)
        new_progress["tasks"] = [
            t for t in (tasks or [])
            if not isinstance(t, dict) or t.get("_origin") != DB_ORPHAN_TERMINAL_ORIGIN
        ]
        counts = execution_progress.get("counts")
        if isinstance(counts, dict):
            new_counts = _decrement_counts(counts, dropped_statuses)
            new_progress["counts"] = new_counts

    new_summary = None
    if isinstance(summary, dict):
        new_summary = dict(summary)
        tasks_info = summary.get("tasks")
        if isinstance(tasks_info, dict):
            new_summary["tasks"] = _decrement_counts(tasks_info, dropped_statuses)

    return new_summary, new_progress


def _decrement_counts(
    counts: Dict[str, Any], dropped: Dict[str, int],
) -> Dict[str, Any]:
    """Subtract ``dropped`` statuses from a counts dict, clamped at zero.

    ``total`` moves by the number of dropped rows **the counts actually
    carried**; a status key that the payload does not carry is ignored
    rather than invented.

    2026-12-24: that qualification is load-bearing.  The summary
    endpoint does not count ``superseded`` / ``voided`` rows as work
    (they are not work — see ``plan_status.NOT_WORK_TASK_STATUSES``),
    so a dropped row with one of those statuses was never part of the
    total the summary reported.  Subtracting it anyway took the total
    BELOW the number of rows the counts described, and the card's
    progress bar rendered more finished tasks than it had tasks
    ("50/41").  A dropped row is subtracted from the total only when
    the counts dict carries its status — the counts dict is what
    declares which statuses it counted.
    """
    out = dict(counts)
    for status, n in dropped.items():
        if status in out and isinstance(out[status], int):
            out[status] = max(0, out[status] - n)
    if isinstance(out.get("total"), int):
        counted = sum(
            n for status, n in dropped.items() if status in out
        )
        out["total"] = max(0, out["total"] - counted)
    return out


# Verification phases — used to decide which card builder to invoke
# when the notifier receives a state event. (The notifier itself
# routes on event kind, not on phase — this set is kept here so the
# builders can be unit-tested without importing server.py.)
VERIFICATION_PHASES = frozenset({
    "verification",
    "verification_running",
    "verification_repairing",
    # 2026-10-22: ``verification_rerunning`` left the phase
    # vocabulary — it was a dead state (its only writer had no
    # callers). A row that still holds that historical value is read
    # back as ``verification_repairing`` (see
    # ``plan_state.normalize_phase``), so the card shows the phase
    # that replaced it.
    # 2026-09-10: use the FULLY-qualified verification-* terminal
    # phase names so we do not collide with the generic execution
    # terminologies ``"failed"`` / ``"completed"`` (which are
    # distinct fields: ``plan_execution.current_phase`` carries
    # execution-only states). The previous entry ``"failed"`` here
    # caused any execution-failed plan to be routed through the
    # verification card path, which then rendered ``🔄 验证中``
    # because its header logic did not match any verification
    # sub-state. The bug: ``current_phase="failed"`` matched the
    # generic ``"failed"`` literal even though execution never
    # entered verification.
    "verification_passed",
    "verification_failed",
    "verification_loop_stopped",
})

# Terminal *verification* statuses — determines whether the
# verification card hides its running-view sections (overall VP
# progress, layer progress, in-flight VPs).
_VERIFICATION_TERMINAL_STATUSES = frozenset({
    "passed",
    "failed",
    "loop_stopped",
})

# 2026-09-11: public alias so cross-module
# routing code (notably ``feishu_notifier._rebuild_card``) can import
# without reaching into the underscore-prefixed private name. The
# two names point to the same frozenset — keep them in sync.
VERIFICATION_TERMINAL_STATUSES = _VERIFICATION_TERMINAL_STATUSES

#: Phases that mean "the verification chain ended in failure and no
#: worker is running". This is the one-column spelling of the routing
#: value ``terminal_failed``, which projected from exactly these four.
#: Used by the stuck-state block so the operator is told what blocked
#: them and how to recover.
_TERMINAL_FAILURE_PHASES = frozenset({
    "failed",
    "stopped",
    "verification_failed",
    "verification_loop_stopped",
})

#: The execution-terminal phases — the ones whose OWN name is the plan's
#: outcome.  2026-12-27: a stale ``verification_status`` column may not
#: override them.  That override is how a failed plan's card came to say
#: 「🔄 验证中」 above a body that said 「失败（failed）」 — the card
#: contradicting itself, which is the one thing a card must never do.
_EXECUTION_TERMINAL_PHASES = frozenset({
    "failed",
    "stopped",
    "completed",
})

#: The verification window's own terminal phases.  A stale ``running``
#: may not turn a finished round back into 「🔄 验证中」 either.
_VERIFICATION_TERMINAL_PHASES = frozenset({
    "verification_passed",
    "verification_failed",
    "verification_loop_stopped",
})

#: How many rows ONE card list may show.  2026-12-27: the card is a
#: summary an operator reads in one glance; the whole list lives in the
#: plan's own files, and the footer says where to find it.
MAX_ROWS_RECENT_ACTIVITY = 3
MAX_ROWS_RECENT_VPS = 3
MAX_ROWS_FAILED_TASKS = 3
MAX_ROWS_FAILED_VPS = 3
MAX_ROWS_SKIPPED_TASKS = 3
MAX_ROWS_PENDING_TASKS = 3
MAX_ROWS_PARALLEL_VPS = 5

#: A title, cut to this many characters (the ellipsis included).
MAX_TITLE_CHARS = 60

#: A failure reason / a quote from the evidence, cut to this many
#: characters (the ellipsis included).
MAX_REASON_CHARS = 120


# ---------------------------------------------------------------------------
# Card structure — Card JSON 2.0
# ---------------------------------------------------------------------------
#
# 2026-12-28.  The cards were Card JSON **1.0**:
# ``{"config": …, "header": …, "elements": [...]}``.  2.0 differs in three
# ways that matter here, all three of them from the official 2.0 docs:
#
#   * the body moved under ``body.elements`` ("JSON 2.0 version adds a
#     body field, with the elements attribute placed under the body
#     level");
#   * the ``note`` component is gone — "the 2.0 structure no longer
#     supports the note component and the interaction module", and the
#     docs' own replacement is "a regular text component with notation
#     font size, grey font color, and icon attributes";
#   * **an unknown property is an error**: "In JSON 2.0 version, passing
#     unsupported properties will result in an error" (1.0 ignored them).
#     The card dict carries private keys of ours — the ``_heartbeat``
#     marker — so those must never reach the API.
#
# ``collapsible_panel`` exists ONLY in 2.0, so folding the card's long
# sections away and speaking 2.0 are one change, not two.

#: The Card JSON version this module speaks.
CARD_SCHEMA_VERSION = "2.0"

#: The top-level keys a Card JSON 2.0 card may carry.  Everything else on
#: the card dict is OURS (``_heartbeat``) and must not reach the API:
#: 2.0 errors on a property it does not know, where 1.0 ignored it.
CARD_TOP_LEVEL_KEYS = ("schema", "config", "header", "body")


def _element_content(element: Any) -> Optional[str]:
    """The text an element carries, whichever component it is.

    One reading of "what does this element say", so the card's own
    helpers (the text walker, the panel builder) cannot disagree about
    where the text of a component lives.
    """
    if not isinstance(element, dict):
        return None
    text = element.get("text")
    if isinstance(text, dict):
        content = text.get("content")
    elif isinstance(text, str):
        content = text
    else:
        content = element.get("content")
    return content if isinstance(content, str) else None


def _element_with_content(element: Dict[str, Any], content: str) -> Dict[str, Any]:
    """The same element, carrying different text."""
    new = dict(element)
    text = element.get("text")
    if isinstance(text, dict):
        new_text = dict(text)
        new_text["content"] = content
        new["text"] = new_text
    else:
        new["content"] = content
    return new


#: The fold arrow a collapsed panel carries.
#:
#: 2026-12-29: without it a panel does not LOOK foldable.  The
#: operator has to guess that the title line opens something, and a
#: fold nobody discovers is not a fold.  The token is the one Feishu's
#: own Card JSON 2.0 example uses (``down-small-ccm_outlined``), and
#: the three fields that place the arrow — ``icon`` /
#: ``icon_position`` / ``icon_expanded_angle`` — all live in
#: ``header`` (NOT in the title).
PANEL_FOLD_ICON_TOKEN = "down-small-ccm_outlined"

#: The visible edge a folded panel draws around itself.  Without it a
#: collapsed panel is a bare line of text, which is exactly what the
#: operator mistook for "nothing to open here".
PANEL_BORDER = {"color": "grey", "corner_radius": "5px"}

#: The title the whole-card panel carries when the card has no status
#: line to name it (a plan that never wrote a phase row).
WHOLE_CARD_FALLBACK_TITLE = "📋 卡片详情"


def _panel_header(title: str) -> Dict[str, Any]:
    """The header of a folded panel — its title plus a visible arrow.

    One builder for every panel the card writes, so the arrow cannot
    be forgotten on one of them: the header of a panel is what the
    operator sees, and the arrow is what says "this opens".
    """
    return {
        # The heading is markdown (it carries the card's own
        # ``**bold**`` markers), so the header is a markdown title.
        "title": {"tag": "markdown", "content": title},
        "icon": {
            "tag": "standard_icon",
            "token": PANEL_FOLD_ICON_TOKEN,
            "size": "16px 16px",
        },
        # The arrow sits on the right of the title and turns when the
        # panel opens (``-180`` = counter-clockwise, the docs' own
        # example).
        "icon_position": "right",
        "icon_expanded_angle": -180,
    }


def _collapsible_panel(
    heading: str,
    elements: List[Dict[str, Any]],
    *,
    title: Optional[str] = None,
) -> Optional[Dict[str, Any]]:
    """Fold a section's body into a collapsed ``collapsible_panel``.

    ``heading`` is the section's **own** heading line — the card's
    wording, the very same string the scheduler page's plan-detail
    panel shows.  It becomes the panel's header and is dropped from
    the body, so the section's words are on the card exactly once: a
    panel that repeats its own title looks like a rendering bug, and
    the Telegram mirror — which has no folding at all — must not show
    the same words twice either.

    Because the heading IS the card's wording, the count in the panel's
    header is the count the card itself names — the panel invents no
    second number, and the card and the page cannot disagree.

    ``title`` overrides the header for a block that has no heading of
    its own (the unlock instructions).

    2026-12-29: the panel's header carries a VISIBLE arrow
    (:func:`_panel_header`).  A collapsed panel with no arrow is a
    line of text the operator has to guess about, and a fold nobody
    discovers is not a fold.

    Returns ``None`` when there is nothing to fold: a panel with an
    empty body is an empty box, and an empty box is noise.
    """
    children: List[Dict[str, Any]] = []
    for element in elements or []:
        if not isinstance(element, dict):
            continue
        if element.get("tag") == "hr":
            # The panel's own border separates it from what is above
            # it; a rule inside it says nothing.
            continue
        content = _element_content(element)
        if heading and content is not None:
            if content.strip() == heading.strip():
                # The heading is a component of its own — the panel's
                # header says it, so the body does not.
                continue
            if content.startswith(heading):
                # The heading is the first line of a text block — the
                # rows under it stay.
                rest = content[len(heading):].lstrip("\n")
                if rest:
                    children.append(_element_with_content(element, rest))
                continue
        children.append(element)
    if not children:
        return None
    return {
        "tag": "collapsible_panel",
        # Collapsed by default: the card is a glance, and the detail
        # is one click away.
        "expanded": False,
        "header": _panel_header(title or heading),
        # 2026-12-29: the visible edge.  A folded panel without one
        # reads as a line of text, and the operator cannot tell that
        # there is anything behind it.
        "border": dict(PANEL_BORDER),
        "elements": children,
    }


def _fold_whole_card(
    elements: List[Dict[str, Any]],
    status_elements: Optional[List[Dict[str, Any]]] = None,
) -> List[Dict[str, Any]]:
    """Fold the card's WHOLE body into one collapsed panel.

    2026-12-29: the card's detail sections folded away, but the card
    itself did not — the status line, the progress bar and the footer
    stayed open, so the chat still carried one unfolded block per
    plan.  The WHOLE card has to fold, not only its inner modules.

    So the body is ONE panel.  Its header is the status line — the one
    line that answers "where am I" — and everything else (the progress
    bar, the detail panels, the footer) lives inside it.  The status
    line is the header, not a child of it, so it is on the card exactly
    once: the same rule :func:`_collapsible_panel` follows for a
    section's heading.

    A card with no status line (a plan that never wrote a phase row)
    still folds — the title falls back to a fixed label, and NO
    element is dropped to pay for it: everything else stays in the
    panel, in the order it had.
    """
    children = list(elements or [])
    title: Optional[str] = None
    if status_elements:
        status_line = status_elements[0]
        if children and children[0] is status_line:
            title = _element_content(status_line)
            children = children[1:]
    if not children:
        # Nothing to fold: a panel with an empty body is an empty box.
        return children
    return [
        {
            "tag": "collapsible_panel",
            "expanded": False,
            "header": _panel_header(title or WHOLE_CARD_FALLBACK_TITLE),
            "border": dict(PANEL_BORDER),
            "elements": children,
        }
    ]


def card_text_runs(card: Dict[str, Any]) -> List[str]:
    """Every text run the card carries, in reading order.

    Walks the Card JSON 2.0 body — including the text inside a
    ``collapsible_panel``, because a folded section is still ON the
    card, and a consumer that cannot fold (the Telegram mirror) must
    still show it.
    """
    body = card.get("body")
    elements = body.get("elements") if isinstance(body, dict) else None
    return element_text_runs(elements)


def element_text_runs(elements: Any) -> List[str]:
    """The text runs a list of card elements carries, in order.

    Only the components the card actually writes are read: ``div``
    (one text node), ``markdown`` (the content itself) and
    ``collapsible_panel`` (its header, then its children).  Anything
    else is skipped rather than guessed at — a card that grows a
    ``button`` should lose that element in the mirror, not render a
    repr of its raw dict.
    """
    runs: List[str] = []
    for element in elements or []:
        if not isinstance(element, dict):
            continue
        tag = element.get("tag")
        if tag == "collapsible_panel":
            header = element.get("header") or {}
            title = (header.get("title") or {}).get("content")
            if title:
                runs.append(str(title))
            runs.extend(element_text_runs(element.get("elements")))
        elif tag == "div":
            content = _element_content(element)
            if content:
                runs.append(str(content))
        elif tag == "markdown":
            content = element.get("content")
            if content:
                runs.append(str(content))
    return runs


def _card_window(
    phase: Optional[str],
    verification_status: Optional[str] = None,
    *,
    fallback: str = "execution",
) -> str:
    """Which window the plan is in — ``"verification"`` or ``"execution"``.

    2026-12-27: one card shows ONE window's content.  A verification
    card carries the verification lists and the verification progress; an
    execution card carries the task lists and the task progress.  Both at
    once is what made the card long enough that the operator stopped
    reading it — and it is what let the two halves disagree about what
    the plan was doing (a 「验证中」 header above a 「失败」 body).

    The verification window is the one whose phases belong to the
    verification chain: ``verification*`` plus the two ``verify_*``
    spellings the orchestrator really enters.

    One exception, and it is the 2026-09-11 decision: a plan whose
    execution has finished (``completed``) but whose verification
    reached a verdict is shown its verification record.  Without it the
    verdict disappears — the operator sees a card that says 「✅ 已完成」
    and cannot tell whether the verification passed, failed or never
    ran.  A terminal EXECUTION failure (``failed`` / ``stopped``) is
    NOT in that exception: the phase's own verdict wins there, which is
    the whole point of this change.

    Everything else — the creation phases, the execution phases and the
    mid-plan ones — is the execution window.

    ``fallback`` answers for a caller that holds **no phase at all**:
    the two legacy shims know which card they were asked for (the
    verification shim builds the verification card), and a phase-less
    caller has nothing else to go on.  A phase that IS known always
    decides — the fallback is the last resort, not a tie-breaker.
    """
    code = str(phase or "")
    if code.startswith("verification") or code in (
        "verify_first_pass", "verify_recheck",
    ):
        return "verification"
    if code == "completed" and str(verification_status or "").lower() in (
        "passed", "failed", "loop_stopped",
    ):
        return "verification"
    if not code:
        return fallback
    return "execution"


def _in_verification_window(
    phase: Optional[str],
    verification_status: Optional[str] = None,
) -> bool:
    """Is this plan in the verification window?"""
    return _card_window(phase, verification_status) == "verification"


def _verification_round_live(
    progress: Optional[Dict[str, Any]],
) -> bool:
    """Does the payload itself say a verification round is running?

    2026-12-27: the card must not present a leftover verification
    payload as if a round were in flight.  The plan whose phase is
    ``executing`` carried 21 VPs still marked ``running`` from an
    earlier round, and the card said 「🔄 当前并行验证 (21)」 about a
    plan that was executing tasks, not verifying anything.

    This is the FALLBACK reading, used only where the caller holds no
    liveness record of its own: a payload that says ``running`` IS
    running.  Where the server's record IS available it wins outright
    — see ``verification_in_flight`` in :func:`build_card`.
    """
    return str((progress or {}).get("verification_status") or "").lower() in (
        "running", "in_progress",
    )


def _cut(text: Any, limit: int) -> str:
    """Cut ``text`` to ``limit`` characters — the ellipsis included.

    2026-12-27: the card is a glance, not a document.  A title is cut
    to :data:`MAX_TITLE_CHARS` and a reason / a quote to
    :data:`MAX_REASON_CHARS`; the card says where the full text lives.
    The cut is measured in characters (not bytes), so a Chinese title
    loses as much as an English one does.
    """
    raw = str(text or "")
    if limit <= 0:
        return ""
    if len(raw) <= limit:
        return raw
    return raw[: limit - 1].rstrip() + "…"


def _phase_text(code: Optional[str]) -> str:
    """One phase, in the one form the card renders it: 「标签（原始值）」.

    The label comes from the ONE table (``plan_state.phase_label``) and
    the raw value is appended, so an operator reads the Chinese name and
    can still quote the machine value.  A phase nobody knows reads
    「未知阶段（<原值>）」 — the fallback label plus the value it fell
    back on, never a silent empty cell.
    """
    raw = str(code or "")
    return f"{phase_label(raw)}（{raw}）"


def _phase_wording(code: Optional[str]) -> str:
    """The one table's wording for a phase — the label, not the composed form.

    ``plan_state.phase_label`` is the ONE table, so the card and the page
    spell a phase the same way.  A phase the table knows reads as its
    label（「执行中」）; a phase nobody knows keeps its raw identity
    through :func:`_phase_text`（「未知阶段（no_such_phase）」）; and a
    phase that is not there at all has no wording: the empty string.

    The card's header (:func:`_resolve_header`) and the status section
    (:func:`build_progress_sections`) both read the phase this way, so
    the two cannot drift apart.
    """
    raw = str(code or "")
    if not raw:
        return ""
    label = phase_label(raw)
    return _phase_text(raw) if label == UNKNOWN_PHASE_LABEL else label


# ---------------------------------------------------------------------------
# Executor activity vocabulary
# ---------------------------------------------------------------------------
#
# ``execution_logger._ACTIVITY_EVENT_KINDS`` derives a small closed set of
# "what is the executor doing" kinds from the execution log. Display
# strings live HERE, not in the logger, for the same reason the phase
# labels do: the log layer reports facts, this layer presents them.
#
# The two kinds that actually get rendered are the ones that describe
# work with no ``plan_tasks`` row behind it. Everything else (``task``,
# ``idle``) means a task row exists — or that there is genuinely nothing
# running — and is handled by the task sections instead.
_ACTIVITY_LABEL = {
    "refine": "🧩 正在精化任务列表",
    "layer_boundary": "🔀 正在切换任务层",
    # 2027-01-01: the startup terminal-state audit.  It runs before the
    # first task is dispatched, so there is no task row to name and the
    # card would otherwise say "正在跑 tasks" and name nothing.
    "audit": "🔎 正在审计历史任务",
}

#: Shown when the executor's last recorded activity was a handoff and
#: nothing has started since. Distinct from silence on purpose: "the
#: executor just finished X and has not picked up the next unit yet" is
#: the answer to "is it stuck?", and it is different from "I have no
#: idea what it is doing".
_ACTIVITY_IDLE_LABEL = "⏸ 执行器暂时空闲（刚完成上一单元）"


def _format_elapsed(started_at: Optional[str]) -> str:
    """Render a ``MM:SS`` / ``H:MM`` duration since an ISO timestamp.

    Returns ``""`` for a missing, unparseable or future timestamp — the
    elapsed suffix is a nicety, and a card that cannot compute it must
    still render the activity rather than drop the line.

    A **naive** timestamp is read as UTC, because that is what the
    producer writes: :meth:`execution_logger.ExecutionLogger.log` stamps
    ``datetime.utcnow().isoformat()``. Mixing that with a naive
    ``datetime.now()`` — which is local — does not fail, it silently
    returns a wrong number: on a UTC+8 machine a unit of work that
    started ten minutes ago renders as "已 8h10m". An operator reading
    that has every reason to conclude the plan is stuck, so the
    assumption is stated here rather than left to be rediscovered.
    """
    if not started_at or not isinstance(started_at, str):
        return ""
    try:
        from datetime import datetime, timezone

        text = started_at
        if text.endswith("Z"):
            text = text[:-1] + "+00:00"
        start = datetime.fromisoformat(text)
    except (ValueError, TypeError):
        return ""
    if start.tzinfo is None:
        start = start.replace(tzinfo=timezone.utc)
    delta = datetime.now(timezone.utc) - start
    seconds = int(delta.total_seconds())
    if seconds < 0:
        # Clock skew between the writer process and this one, or a
        # timestamp from the future. Showing a negative duration would
        # be worse than showing none.
        return ""
    if seconds < 3600:
        return f"{seconds // 60}m{seconds % 60:02d}s"
    return f"{seconds // 3600}h{(seconds % 3600) // 60:02d}m"


def _activity_line(activity: Optional[Dict[str, Any]]) -> str:
    """One line naming what the executor is doing, with how long.

    Returns ``""`` when there is nothing to say — the caller then keeps
    whatever it rendered before, rather than inventing a state.
    """
    if not isinstance(activity, dict):
        return ""
    kind = str(activity.get("kind") or "")
    if kind == "ended":
        # The run is over, so there is no current task to name. The
        # wording the between-units handoff uses ("temporarily idle")
        # would be a lie here, and so would its clock: the clock starts
        # at the terminal event and is never stopped, so a finished
        # execution reads as an executor that has been waiting for its
        # next unit for as long as the card has been up. The execution
        # progress bar already says the run finished.
        return ""
    base = _ACTIVITY_LABEL.get(kind)
    if base is None:
        if kind == "idle":
            base = _ACTIVITY_IDLE_LABEL
        else:
            # "unknown" (no readable log) and "task" (a task row exists
            # and the task sections already name it) both mean the
            # activity line has nothing to add.
            return ""
    line = base
    elapsed = _format_elapsed(activity.get("started_at"))
    if elapsed:
        line += f"（已 {elapsed}）"
    # The refiner names the task whose failure triggered it; that is the
    # single most useful fact about a multi-minute silent window.
    if kind == "refine" and activity.get("task_id"):
        line += f"（因 `{activity['task_id']}` 失败）"
    return line


def _activity_label_text(activity: Any) -> str:
    """Return a verification round's sub-step label, or ``""``.

    The label is produced by the verification endpoint's round-activity
    derivation and is rendered verbatim: it already carries its own
    icon, wording and — where the sub-step is about a specific VP —
    that VP's title. Re-deriving or extending it here would put the two
    render sites out of step.

    Accepts either the dict the endpoint emits or a bare string, and
    returns ``""`` for anything empty so callers render no line at all
    rather than an empty heading.
    """
    if isinstance(activity, dict):
        return str(activity.get("label") or "").strip()
    if isinstance(activity, str):
        return activity.strip()
    return ""


def _unified_phase_section(
    phase: Optional[str],
    verification_status: Optional[str],
    verification_round: Optional[int] = None,
    verification_max_rounds: Optional[int] = None,
    verification_stop_reason: Optional[str] = None,
    current_task: Optional[Tuple[str, str]] = None,
    current_vp: Optional[Dict[str, Any]] = None,
    current_activity: Optional[Dict[str, Any]] = None,
    verification_activity: Optional[str] = None,
    progress_view: Optional[Any] = None,
    tasks_info: Optional[Dict[str, Any]] = None,
    execution_in_flight: bool = False,
    verification_in_flight: bool = False,
) -> List[Dict[str, Any]]:
    """Build a single, normalized "where am I now" header line.

    Reads the plan's phase and renders one unified line that tells the
    operator:

    * Whether the plan is in the executing window or the
      verification window (top-level).
    * Inside the executing window: which execution sub-state
      (running / ready / failed / completed).
    * Inside the verification window: which sub-phase
      (initial verify / repairing / rerunning / passed / failed /
      loop_stopped).

    The shape is ``**📍 当前状态：<phase> →<sub-state>`` so a glance
    is enough to disambiguate "执行 vs 验证". Without this section
    a reader has to mentally compare the "任务执行
    状态" bar (which counts execution tasks) against the "验证状态"
    line (which describes the verification loop) to figure out which
    worker was active — a split state the card no longer leaves open.

    2026-09-17 (schema v5): this used to take TWO values — a routing
    ``stage`` and an ``execution_current_phase`` — because the two
    columns could disagree. One column now; the single ``phase``
    argument drives both the primary label and the sub-line.

    ``progress_view`` is the shared ``plan_status.ProgressView`` — the
    same object the API hands out.  When it is given, the phase, the
    round and the runtime on this line are the VIEW's: the card does
    not translate the snapshot a second time, so the card and the page
    cannot disagree about the same plan.  Without it the line falls
    back to the phase argument alone — what a caller that holds no
    snapshot can honestly render.

    2027-01-01: ``verification_in_flight`` names the round that is
    LIVE right now.  It is what lets this line say 「🔎 预检中」 in
    the window between "the round was entered" and "the round wrote
    its own verdict" — the window the header reads as the preflight
    (see ``_resolve_header``).  Without it the line would print the
    PREVIOUS round's verdict (「❌ 失败」) under a header that says
    「🔎 预检中」, which is the one thing a card must never do: two
    names for one state.  A degraded snapshot (rebuilt out of
    process) carries the flag as ``False`` and keeps the verdict's
    own wording — the safe direction, and the same answer the header
    gives there.

    Returns ``[]`` when ``phase`` is absent (a brand-new plan before
    any state row was written).
    """
    code = str(phase or "")
    if progress_view is not None:
        phase_view = getattr(progress_view, "phase", None)
        if phase_view is not None:
            code = str(getattr(phase_view, "code", "") or "")
    if not code:
        return []

    # The phase wording comes from the ONE table (``phase_label``); the
    # raw value rides along so an operator can quote it.
    primary = _phase_text(code)

    parts: List[str] = [primary]

    sub_parts: List[str] = []
    if code.startswith("verification") or code in {
        "verification", "verify_first_pass", "verify_recheck",
        "verification_running", "verification_repairing",
    }:
        round_n = verification_round or 0
        round_max = verification_max_rounds or 0
        verification_view = (
            getattr(progress_view, "verification", None)
            if progress_view is not None else None
        )
        if verification_view is not None:
            round_n = int(getattr(verification_view, "round", round_n) or 0)
        round_label = (
            str(getattr(verification_view, "label", "") or "")
            if verification_view is not None else ""
        )
        if round_label and round_n > 0:
            # The round's own sentence is the view's; the card adds the
            # round counter it has always shown, not a second phrasing
            # of the round.
            sub_parts.append(
                f"{round_label}（round {round_n}/{round_max}）"
                if round_max > 0 else round_label
            )
        elif round_max > 0:
            sub_parts.append(f"round {round_n}/{round_max}")
        # 2026-09-09: ``stop_reason='max_rounds_reached'``
        # means the auto-loop hit the cap and is waiting for the
        # operator to call ``/reset_rounds``. Surface that
        # in the unified line so the user does not have to read
        # the round N/M count to figure out the loop is
        # suspended.
        # 2027-01-01: the preflight window comes FIRST, because it is
        # the one in which the column below is STALE — the round is
        # live but has not written its own verdict yet, so the column
        # still carries the PREVIOUS round's answer.  Printing that
        # answer here would put 「❌ 失败」 under a header that says
        # 「🔎 预检中」: two names for one state, which is the one
        # thing a card must never do.
        #
        # The same window used to print 「⏹ round 上限,等待
        # /reset_rounds」 for a stale ``max_rounds_reached`` — the
        # previous round's stop reason, read as the current one.  The
        # preflight wording replaces it: the operator is told what is
        # happening now.
        _in_preflight = (
            code == "verification"
            and verification_in_flight
            and verification_status not in ("running", "in_progress")
        )
        if _in_preflight:
            sub_parts.append("🔎 预检中")
        elif verification_stop_reason == "max_rounds_reached":
            sub_parts.append("⏹ round 上限,等待 /reset_rounds")
        elif verification_status in ("running", "in_progress") and isinstance(
            current_vp, dict,
        ) and current_vp.get("id"):
            # 2026-09-14: name the VP that is being verified right now, same as
            # the executing window names the running task.
            vp_title = (current_vp.get("title") or "").strip()
            if vp_title:
                sub_parts.append(
                    f"🔍 正在验证 `[{current_vp['id']}]` {vp_title}"
                )
            else:
                sub_parts.append(f"🔍 正在验证 `[{current_vp['id']}]`")
        elif verification_status in ("running", "in_progress") and verification_activity:
            # ``current_vp`` is only populated while a VP is executing.
            # A round's other phases — planning the VP set, judging the
            # verdicts, writing the report — have no VP in flight, and
            # the card falls through to a bare "🔄 验证中" that names
            # nothing. The judgment phase is the expensive case: it can
            # run for a long time, and nothing it does alters a rendered
            # field, so the fingerprint dedup discards every rebuild it
            # triggers and the card sits frozen on a verdict from a
            # phase that has already ended. ``verification_activity`` is
            # the round's sub-step, derived server-side from the same log
            # the VP lifecycle comes from.
            sub_parts.append(verification_activity)
        elif verification_status:
            status_label = {
                "pending": "⏳ 待启动",
                "running": "🔄 验证中",
                "passed": "✅ 通过",
                "failed": "❌ 失败",
                "loop_stopped": "⏹ 循环停止",
                "partial": "⚠️ 部分通过",
            }.get(verification_status, verification_status)
            sub_parts.append(status_label)
    elif code == "executing":
        # 2026-09-14: a bare "正在跑 tasks" label forces the
        # operator to hunt through the body for the in-progress
        # section. When the caller knows WHICH task is running,
        # name it right here in the unified line.
        #
        # The phase's own name is the table's ("执行中"); this part
        # says what the executor is doing RIGHT NOW, which is a
        # different fact and not a second spelling of the phase.
        #
        # 2027-01-01: the startup terminal-state audit comes first.  It
        # runs before the first task is dispatched and reads the plan's
        # whole history, so on a long plan it takes minutes — and in
        # that window the card said "正在跑 tasks" while nothing was
        # running.  A task row left "in_progress" by a dead executor
        # makes it worse: the card names a task that is not running.
        # The audit's own activity is the truth, so it outranks both.
        audit_activity = (
            current_activity
            if isinstance(current_activity, dict)
            and str(current_activity.get("kind") or "") == "audit"
            else None
        )
        exec_label = "正在跑 tasks"
        if audit_activity is not None:
            audit_line = _activity_line(audit_activity)
            exec_label = audit_line or "🔎 执行器启动审计中"
        elif current_task:
            tid, ttitle = current_task
            if ttitle:
                exec_label = f"正在跑 `[{tid}]` {ttitle}"
            else:
                exec_label = f"正在跑 task `[{tid}]`"
        else:
            # No task row is in_progress. The executor is not idle in
            # every one of those windows — it is refining the task list
            # or crossing a layer boundary, work that writes no row.
            # Those windows are long enough to read as a stall, and they
            # are the dominant cause of this line naming nothing.
            activity_line = _activity_line(current_activity)
            if activity_line:
                exec_label = activity_line
        sub_parts.append(exec_label)
    elif code in _EXECUTION_TERMINAL_PHASES:
        # 2026-12-27: the header carries the plan's CONCLUSION (the
        # phase's own name) and this line carries the NUANCE — why the
        # plan ended the way it did.  The two used to disagree: the
        # header said 「⏸ 暂停（上游阻塞）」 while the line under it said
        # 「失败（failed）」, so the card named two different states for
        # one plan.  Now the header says 「❌ 失败」 and the reason for
        # the stop rides along here, once.
        if execution_in_flight:
            # A live execution outranks the phase (2026-09-23): the plan
            # was stamped ``completed`` the instant its repair round was
            # dispatched, and the operator is watching that round now.
            sub_parts.append("🔧 修复执行中")
        else:
            counts = tasks_info or {}
            pending_n = int(counts.get("pending", 0) or 0)
            in_progress_n = int(counts.get("in_progress", 0) or 0)
            if pending_n > 0:
                # The dispatcher exited before draining the DAG.
                sub_parts.append("⏸ 上游阻塞")
            elif in_progress_n > 0:
                # The server died with a task still marked running.
                sub_parts.append("⏸ 执行中断")
        if verification_stop_reason == "max_rounds_reached":
            # 2026-12-27: the loop is suspended and waiting for
            # ``/reset_rounds``.  The header may no longer say it (the
            # phase's own verdict wins there), so it is said HERE — the
            # one place the operator reads it.
            sub_parts.append("⏹ round 上限,等待 /reset_rounds")
        elif verification_status in ("failed", "loop_stopped"):
            # 2026-12-27: the header may name the verification verdict
            # (a plan whose execution finished but whose verification
            # failed says 「❌ 验证失败」).  The line under the header
            # must name it too — otherwise the card says
            # 「❌ 验证失败」 above 「已完成（completed）」, which is the
            # same split this change removes.
            sub_parts.append(
                "❌ 验证失败" if verification_status == "failed"
                else "⏹ 循环停止"
            )

    # The plan's own clock.  The view carries it — a plan that never ran
    # reads the dash, not "0 秒" — so the card shows the same duration
    # the page shows.  Without a view the line falls back to the dash:
    # a caller that holds no snapshot cannot know the clock either.
    runtime_view = (
        getattr(progress_view, "runtime", None)
        if progress_view is not None else None
    )
    if runtime_view is None:
        sub_parts.append("—")
    elif getattr(runtime_view, "has_run", False):
        sub_parts.append(f"已运行 {getattr(runtime_view, 'label', '')}")
    else:
        sub_parts.append(str(getattr(runtime_view, "label", "") or "—"))

    line = "**📍 当前状态：**" + parts[0]
    if sub_parts:
        line += "　→　" + "　·　".join(sub_parts)

    return [{"tag": "div", "text": {"tag": "lark_md", "content": line}}]


def _in_progress_task_rows(
    task_progress: Optional[List[Dict[str, Any]]],
) -> List[Dict[str, str]]:
    """The running tasks, as ``{"id": …, "title": …}`` rows.

    2026-11-14: which rows are running, and what each of them is
    called, used to be decided inside the renderer and folded straight
    into a sentence. A surface that shows the same facts (the
    scheduler page's plan-detail panel) therefore had to re-derive
    them — and re-derive them differently. This is the one place that
    decides both, and the renderer below renders what it says.

    A row without an ``id`` is skipped: it cannot be named. A row
    without a ``title`` keeps its place with an empty title, because
    the renderer falls back to the id alone and the section must never
    be silently dropped (2026-09-11).
    """
    rows: List[Dict[str, str]] = []
    for task in task_progress or []:
        if not isinstance(task, dict):
            continue
        if task.get("status") != "in_progress":
            continue
        task_id = task.get("id")
        if not task_id:
            continue
        rows.append({
            "id": str(task_id),
            "title": str(task.get("title") or "").strip(),
        })
    return rows


def _in_progress_tasks_section(
    task_progress: Optional[List[Dict[str, Any]]],
    current_activity: Optional[Dict[str, Any]] = None,
) -> List[Dict[str, Any]]:
    """Render a "currently running tasks" block with title + id.

    2026-09-11: the previous version rendered
    ONLY ids (e.g. "🔄 正在执行：`RP-1`、`RP-2`") because the 2026-09-09
    requirement was "minimal — count and ids". That proved too terse:
    when only the title is what a reader recognises, the id-only line
    is unreadable. Each in_progress task
    gets its own line with `[id] title`, and only truncate the title
    if it overflows the 80-char display budget.

    When no task is in_progress but the executor IS doing something
    (refining the task list, crossing a layer boundary), the block
    renders that instead of returning ``[]``. Returning empty was the
    original intent — stay quiet between verification rounds — but it
    is indistinguishable from "the operator should assume nothing is
    happening", which is exactly the wrong default during a multi-minute
    silent window.

    Returns ``[]`` only when there is genuinely nothing to report.
    """
    in_progress = _in_progress_task_rows(task_progress)
    if in_progress:
        n = len(in_progress)
        if n > 1:
            heading = IN_PROGRESS_PARALLEL_TITLE.format(n=n)
        else:
            heading = IN_PROGRESS_TITLE
        lines = [heading]
        for row in in_progress:
            tid = row["id"]
            # Truncate very long titles so the card stays compact
            # (Feishu has a 4 KB element cap and a 30-line/element limit).
            # 2026-12-27: the cut is MAX_TITLE_CHARS (was 80).
            title = _cut(row["title"], MAX_TITLE_CHARS)
            if title:
                lines.append(f"- `[{tid}]` {title}")
            else:
                # Fallback for tasks without a title field (e.g. db_orphan
                # rows) — show the id only so the section is never empty.
                lines.append(f"- `{tid}`")
        return [
            {"tag": "div", "text": {"tag": "lark_md", "content": "\n".join(lines)}},
            {"tag": "hr"},
        ]

    activity_line = _activity_line(current_activity)
    if not activity_line:
        return []
    return [
        {"tag": "div", "text": {"tag": "lark_md",
                                "content": f"{IN_PROGRESS_TITLE}\n- {activity_line}"}},
        {"tag": "hr"},
    ]


# ---------------------------------------------------------------------------
# Timestamp helper
# ---------------------------------------------------------------------------


def _format_now() -> str:
    """Return a ``MM-DD HH:MM:SS`` display string; frozen by env.

    The freeze hook (``FEISHU_BRIDGE_FROZEN_TIMESTAMP``) is preserved
    from the bridge for parity with the existing log-grep workflows
    that depend on the format being deterministic during replay.
    """
    frozen = os.environ.get("FEISHU_BRIDGE_FROZEN_TIMESTAMP")
    if frozen:
        return frozen
    from datetime import datetime
    return datetime.now().strftime("%m-%d %H:%M:%S")


# ---------------------------------------------------------------------------
# Shared rendering helpers
# ---------------------------------------------------------------------------


def _task_summary_data(
    tasks_info: Optional[Dict[str, Any]],
) -> Optional[Dict[str, Any]]:
    """The structured form of the task-progress bar.

    2026-11-14: the counts, the percentage and the bar used to be
    computed inside the renderer and folded straight into a sentence.
    A surface that shows the same facts (the scheduler page's
    plan-detail panel) therefore had to recompute them — and recompute
    them differently. This returns them; the renderer below renders
    them; the two can no longer disagree.

    Returns ``None`` when the plan has no tasks at all (no counts, or
    a total of zero) — there is no progress to report, and the section
    must not render an empty bar.

    Counts are read as non-negative integers: a negative count is a
    counter that ran backwards, and zero is the only reading of it
    that cannot make the bar wrong. The percentage is clamped into
    0..100 for the same reason, so the bar is always ten cells wide.
    """
    if not tasks_info:
        return None

    def count(key: str) -> int:
        return max(0, _int_or(tasks_info.get(key), 0))

    counts = {
        "total": count("total"),
        "completed": count("completed"),
        "in_progress": count("in_progress"),
        "pending": count("pending"),
        "failed": count("failed"),
        "skipped": count("skipped"),
    }
    total = counts["total"]
    if total <= 0:
        return None
    percent = max(0, min(100, round(counts["completed"] * 100 / total)))
    filled = percent // 10
    bar = "█" * filled + "░" * (10 - filled)
    return {"counts": counts, "percent": percent, "bar": bar}


def _non_zero_count_chips(pairs: List[Tuple[int, str]]) -> List[str]:
    """Keep the chips whose COUNT is above zero.

    2026-12-22: the filter used to ask the RENDERED chip whether its
    last character was "0" — which also threw away every count that
    happened to END in a zero digit (10, 20, 30, 70, 80 …).  A round
    that had completed 70 VPs therefore rendered no ✅ count at all: the
    operator was told nothing about how many had already passed, on the
    card and on the page that reads the same builder.

    The filter now asks the COUNT, not its spelling: a real zero is
    still dropped (the card keeps saying "… ✅41 ❌1", never
    "… ✅41 ❌1 ⏭0 📋0"), and a count that merely ends in a zero digit
    survives.  ``pairs`` is ``(count, chip)`` — the chip keeps its own
    spelling, only the decision to keep it changes.
    """
    return [chip for count, chip in pairs if count > 0]


def _task_summary_section(
    tasks_info: Optional[Dict[str, Any]],
    tasks_view: Optional[Any] = None,
) -> List[Dict[str, Any]]:
    """Render task progress bar + non-zero counts as a list of card elements.

    ``tasks_view`` is the shared ``ProgressView``'s task view.  When it
    is given, the one-sentence summary ("3/8 完成，1 个进行中") is the
    VIEW's string: the card does not phrase the counts a second time,
    so the number an operator reads here is the number the page shows.

    Returns ``[]`` when ``tasks_info`` has no tasks (total == 0).
    Pure function — same input always produces the same output, so
    the notifier's fingerprint dedup can compare cards safely.
    """
    data = _task_summary_data(tasks_info)
    if data is None:
        return []
    counts = data["counts"]
    summary_label = (
        str(getattr(tasks_view, "summary_label", "") or "")
        if tasks_view is not None else ""
    )
    if summary_label:
        line = (
            f"{TASK_SUMMARY_TITLE}{data['bar']} {data['percent']}%"
            f" {summary_label}"
        )
    else:
        line = (
            f"{TASK_SUMMARY_TITLE}{data['bar']} {data['percent']}%"
            f" ({counts['completed']}/{counts['total']})"
        )
    chips = [
        (counts["completed"], f"✅{counts['completed']}"),
        (counts["in_progress"], f"⏳{counts['in_progress']}"),
        (counts["pending"], f"📋{counts['pending']}"),
        (counts["failed"], f"❌{counts['failed']}"),
        (counts["skipped"], f"⏭{counts['skipped']}"),
    ]
    # The chip of a zero count is dropped — by the count's VALUE now.
    # The old test was on the rendered chip's last character, which
    # also dropped a count that ends in "0" (10, 20, 30, 70, 80 …);
    # the card's wording is unchanged.
    non_zero = _non_zero_count_chips(chips)
    if non_zero:
        line += "　" + "　".join(non_zero)
    return [
        {"tag": "div", "text": {"tag": "lark_md", "content": line}},
        {"tag": "hr"},
    ]


def _extract_failure_context(description: Optional[str], max_chars: int = 120) -> str:
    """Return a short snippet of ``description`` for the failure card.

    The DB stores ``failure_reason=None`` for tasks that failed inside
    the executor but did not surface a structured reason — typically
    the LLM died before writing one, or the task was force-failed
    during an R3-1 race condition. The card previously showed
    ``未知原因`` and the operator had no way to know what the task
    was supposed to do. Fall back to the first lines of
    ``description`` so the card shows "任务背景: …" instead.

    Strategy:
      * If description contains a markdown heading ``## 背景`` /
        ``## 目标`` / ``## 上下文`` / ``## 目的``, return the
        paragraph that follows that heading (truncated to
        ``max_chars``).
      * Otherwise return the first ``max_chars`` of description
        (with leading bullets stripped so the snippet reads like a
        sentence instead of dumping the whole spec).
    """
    if not description:
        return ""
    text = description.strip()
    if not text:
        return ""
    import re
    m = re.search(
        r"^#{1,4}\s*(?:背景|目标|上下文|目的)[^\n]*\n+(.+?)(?=\n#{1,4}\s|\Z)",
        text,
        re.MULTILINE | re.DOTALL,
    )
    snippet = (m.group(1) if m else text).strip()
    snippet = re.sub(r"^[-*]\s+", "", snippet, flags=re.MULTILINE)
    snippet = re.sub(r"\s+", " ", snippet).strip()
    if len(snippet) > max_chars:
        snippet = snippet[:max_chars].rstrip() + "…"
    return snippet


def _blocked_task_rows(progress: Optional[Dict[str, Any]]) -> List[Dict[str, str]]:
    """The tasks an upstream failure holds up, as structured rows.

    2026-11-14: which pending tasks are blocked, by which dependency,
    and whether they wait on a *failure* or on a task that is still
    running used to be decided inside the renderer and folded straight
    into a sentence. A surface that shows the same facts (the scheduler
    page's plan-detail panel) therefore had to re-derive them — and
    re-derive them differently. This is the one place that decides
    both, and the renderer below renders what it says.

    A row's ``state`` is ``failed`` when one of the task's dependencies
    failed and ``waiting`` when the dependency is still pending or
    running; ``dep`` names the dependencies that decide the state,
    joined by ``", "``.

    A task whose dependencies are all done is not blocked and gets no
    row — neither does a task without dependencies (it is schedulable,
    not blocked).
    """
    rows: List[Dict[str, str]] = []
    if not isinstance(progress, dict):
        return rows
    prog_tasks = progress.get("tasks")
    if not isinstance(prog_tasks, list):
        return rows
    # Build a status lookup so we can resolve dependency IDs to
    # statuses without re-scanning the list for each pending task.
    status_by_id: Dict[str, str] = {}
    for t in prog_tasks:
        if not isinstance(t, dict):
            continue
        tid = t.get("id")
        if tid:
            status_by_id[str(tid)] = (t.get("status") or "").lower()
    for t in prog_tasks:
        if not isinstance(t, dict):
            continue
        if (t.get("status") or "").lower() != "pending":
            continue
        deps = t.get("depends_on") or []
        if not deps:
            # Pending with no deps is schedulable, not blocked — skip.
            continue
        failed_deps: List[str] = []
        waiting_deps: List[str] = []
        for dep_id in deps:
            dep_status = status_by_id.get(str(dep_id), "")
            if dep_status == "failed":
                failed_deps.append(str(dep_id))
            elif dep_status in ("pending", "in_progress"):
                waiting_deps.append(str(dep_id))
        if not failed_deps and not waiting_deps:
            # All deps are completed / skipped / superseded — not blocked.
            continue
        if failed_deps:
            state = "failed"
            dep = ", ".join(failed_deps)
        else:
            state = "waiting"
            dep = ", ".join(waiting_deps)
        rows.append({
            "id": str(t.get("id", "?")),
            "title": str(t.get("title", "未知任务")),
            "dep": dep,
            "state": state,
        })
    return rows


def _blocked_tasks_section(progress: Optional[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """Render pending tasks that are blocked by upstream failures.

    2026-09-10: the card title shows
    ``⏸ 暂停（上游阻塞）`` but the body never tells the operator
    *which* tasks are blocked and *why*. Without this section the
    operator has to ask "what's actually stuck?" — exactly the
    ambiguity the card was supposed to remove.

    Algorithm:
      1. Collect pending tasks from ``progress.tasks``.
      2. For each pending task, inspect its ``depends_on`` list:
         - if any dep has status ``failed`` → "被 [id] 阻塞(失败)"
         - else if any dep has status ``pending`` or
           ``in_progress`` → "等待 [id, ...]" (transitive cascade
           is NOT expanded — single-level is enough to surface the
           cascade to the operator)
         - else (all deps completed/skipped/superseded) → skip
      3. Render as ``🚧 被阻塞的待执行任务`` + bullet list.

    2026-11-14: steps 1 and 2 now live in ``_blocked_task_rows``, so a
    surface that shows the same facts (the scheduler page's plan-detail
    panel) reuses them instead of re-deriving them. The wording below
    is unchanged.

    Returns ``[]`` when there are no blocked tasks — pure function.
    """
    rows = _blocked_task_rows(progress)
    if not rows:
        return []
    blocked_lines: List[str] = []
    for row in rows:
        dep_tag = ", ".join(
            f"`{d}`" for d in (dep.strip() for dep in row["dep"].split(",")) if d
        )
        if row["state"] == "failed":
            block_reason = f"被 [{dep_tag}] 阻塞（失败）"
        else:
            block_reason = f"等待 [{dep_tag}]"
        blocked_lines.append(f"• `{row['id']}` {row['title']}　↳ {block_reason}")
    return [
        {"tag": "hr"},
        {"tag": "div", "text": {"tag": "lark_md", "content": BLOCKED_TASKS_HEADING}},
        {
            "tag": "div",
            "text": {"tag": "lark_md", "content": "\n".join(blocked_lines)},
        },
    ]


def _vps_status_map_from_progress(progress: Dict[str, Any]) -> Dict[str, str]:
    """Derive a ``{vp_id: status}`` map from the per-list progress fields."""
    status_map: Dict[str, str] = {}

    def _id(entry: Any) -> Optional[str]:
        if isinstance(entry, dict):
            return entry.get("id")
        return entry

    for entry in (progress.get("completed_vps") or []):
        vid = _id(entry)
        if vid:
            status_map[vid] = "completed"
    for entry in (progress.get("failed_vps") or []):
        vid = _id(entry)
        if vid:
            status_map[vid] = "failed"
    for entry in (progress.get("skipped_vps") or []):
        vid = _id(entry)
        if vid:
            status_map[vid] = "skipped"
    for entry in (progress.get("pending_vps") or []):
        vid = _id(entry)
        if vid:
            status_map[vid] = "pending"

    current_vp = progress.get("current_vp")
    if isinstance(current_vp, dict):
        cid = current_vp.get("id")
        if cid:
            status_map[cid] = "in_progress"
    return status_map


def _compute_overall_vp_progress(
    progress: Dict[str, Any],
) -> Optional[Dict[str, int]]:
    """Compute overall VP progress from ``vps`` (preferred) or ``counts``.

    The verification progress API returns BOTH ``vps`` (a list of VP
    objects with status) AND ``counts`` (an aggregate dict). In
    practice the ``vps`` list is often empty / partial (only the most
    recent VPs are returned to keep the payload small), but ``counts``
    is always populated for the plan-level rollup. We prefer ``vps``
    when populated and fall back to ``counts`` when the list is empty
    so terminal plans (where the vps list is often empty after the
    verification report is flushed) still get a progress bar.

    Returns a dict with counts by status plus ``total``, ``done``
    (completed + failed + skipped), and ``pct``. Returns ``None`` when
    neither ``vps`` nor ``counts`` carries meaningful data.
    """
    vps = progress.get("vps") or []
    counts_obj = progress.get("counts") or {}

    if vps:
        counts: Dict[str, int] = {
            "completed": 0,
            "in_progress": 0,
            "failed": 0,
            "skipped": 0,
            "pending": 0,
        }
        for v in vps:
            if not isinstance(v, dict):
                continue
            s = (v.get("status") or "pending").lower()
            if s == "running":
                s = "in_progress"
            if s in counts:
                counts[s] += 1
        total = sum(counts.values())
        if total == 0:
            return None
    else:
        # Fall back to the counts aggregate. Normalize the keys to
        # the same vocabulary the vps branch uses.
        counts = {
            "completed": int(counts_obj.get("completed", 0) or 0),
            "in_progress": int(counts_obj.get("in_progress", 0) or 0),
            "failed": int(counts_obj.get("failed", 0) or 0),
            "skipped": int(counts_obj.get("skipped", 0) or 0),
            "pending": int(counts_obj.get("pending", 0) or 0),
        }
        total = int(counts_obj.get("total", 0) or 0) or sum(counts.values())
        if total == 0:
            return None
        counts["total"] = total

    # 2026-09-11: the operator's mental model is
    # "完成 = 通过的 VP 数" — failed VPs are NOT "done", they are a
    # separate count the operator needs to see (the bar's ❌N badge).
    # Previously ``done = completed + failed + skipped`` so a plan with
    # 41 passed + 1 failed showed "100% (42/42)" which is misleading
    # — only 41/42 VPs actually passed. Use ``completed`` only so the
    # bar reflects the pass rate.
    done = counts["completed"]
    pct = int(done / total * 100) if total > 0 else 0
    return {**counts, "total": total, "done": done, "pct": pct}


# ---------------------------------------------------------------------------
# Public builders
# ---------------------------------------------------------------------------


def _saw_post_processing(completed_phases: Any) -> bool:
    """Has this plan been through the optional finishing stage (收尾)?

    2026-11-30: the plan's phase ledger — every phase the plan has
    LEFT — carries ``post_processing`` once the finishing stage has run
    for it (and ``postprocess_failed`` when that stage parked it).  The
    card reads it to tell 「✅ 收尾成功」 (the finishing stage closed this
    plan) from 「✅ 已完成」 (the plan went straight from verification to
    done).

    Pure, and it never raises: anything that is not a list of phase
    names answers "no evidence of a finishing stage" — the safe
    direction, since the card then says 「✅ 已完成」 rather than
    claiming a stage that may never have run.

    Args:
        completed_phases: the ledger — a list of phase names, or
            ``None``.

    Returns:
        ``True`` when the ledger says the finishing stage ran.
    """
    if not isinstance(completed_phases, (list, tuple)):
        return False
    return any(
        str(phase) in ("post_processing", "postprocess_failed")
        for phase in completed_phases
    )


def _resolve_header(
    status: PlanStatus, tasks_info: Dict[str, Any]
) -> Dict[str, str]:
    """Pick a single header (title + template color) from the data snapshot.

    ``tasks_info`` is passed in rather than read off ``status`` on
    purpose. The counts decide branches in here (``total`` for the
    empty-plan case, ``completed + failed + skipped`` against ``total``
    for the terminal one) and the *body* decides its own wording from
    ``build_card``'s ``tasks_info`` — which is built from the summary,
    falling back to the status. Reading a second, independent copy here
    is how one card came to report two different totals: the header said
    "⚠️ 已完成（1 个失败）" in green off ``status.tasks`` while the body
    printed ``86% (19/22)`` off the per-task list, for a plan that had
    never run verification and still owed two tasks. One snapshot, taken
    once, handed to both.

    2026-09-11 (single-card design): the card is ALWAYS one full
    message overwritten to Feishu, so the header must
    be ONE coherent decision driven by the data, not by which builder
    the caller picked. Priority order (matches what operators read):

      1. The finishing (收尾) lifecycle: "🧹 收尾中" / "⚠️ 收尾失败" /
         "✅ 收尾成功". 2026-11-30: these three sit ABOVE everything
         else, because the finishing stage is the tail of the plan's
         life — once a plan is in it, the plan's outcome is decided
         there, and a card that says "✅ 验证通过" about a plan that
         already left the finishing stage is a card that walks the
         operator backwards in time.
      2. The PHASE'S OWN verdict (2026-12-27): a terminal execution
         phase ("failed" / "stopped" / "completed") and the
         verification window's terminal phases ("verification_passed" /
         "verification_failed" / "verification_loop_stopped") are the
         plan's outcome.  Nothing else may rename them — not a stale
         ``verification_status``, not the task counts.  This is what
         makes the header agree with the body's first line, which reads
         the same phase.
      3. Verification terminal (passed/failed/loop_stopped/partial) —
         the strongest signal of plan outcome, for the phases that have
         no verdict of their own.  A FAILED verification is never
         masked by 「✅ 已完成」; a PASSED one is not announced either
         (2026-11-30: 「✅ 验证通过」 is the state BEFORE the finishing
         stage — a plan that has finished says what it is done with).
      3a. The repair half of the loop (2027-01-01):
         ``verification_repairing`` is the phase in which the loop is
         ACTING on a failed round — it generates the repair tasks and
         hands the plan on to ``executing``.  A failed verification
         there is not the plan's outcome, so the card says
         「🔧 正在生成修复任务」 in BLUE (the working colour), not
         「❌ 验证失败」 in red.  A loop that was STOPPED stays red —
         it will not carry on by itself.  This branch sits ABOVE the
         verification verdicts on purpose: it is the one phase whose
         verdict is not about the plan but about the round the loop is
         still working on.
      3b. The round-start preflight (2027-01-01): a plan whose phase
         is ``verification`` **while the verification loop is running**
         sits in the window between "the round was entered" and "the
         round wrote its own verdict".  The loop's order is
         ``lease → preflight → (allowed) init_round → dispatch``
         (``verification_loop``): the preflight — the branch and
         freshness check — runs BEFORE the round writes ``running``,
         so the verdict column still carries the PREVIOUS round's
         answer in that window.  A stale ``failed`` may not paint the
         card red there: the loop is working, the plan is not over, and
         the card says 「🔎 预检中」 in the working colour.  The page
         agrees — ``plan_visibility.scheduler_span`` draws a plan
         whose round is still running in the RUNNING group — so the
         card and the page stopped disagreeing about the same plan.
      3c. The waiting bucket (2027-01-01): ``queued`` (and its
         historical alias ``ready``) is a plan that is WAITING for its
         turn — neither working nor done.  It gets a colour of its
         own (``yellow``), because it used to share the working colour
         with a running plan and the operator could not tell the two
         apart.  A plan in this bucket may not be preempted by the
         verification column either: a verdict from an earlier round
         says nothing about a plan that is waiting to start.
      4. Verification active (running/repairing/rerunning/...) →
         "🔧 正在生成修复任务" / "🔁 重跑验证" / "🔍 初次验证" / "🔄 验证中".
         2026-12-27: the generic 「🔄 验证中」 is for a plan whose PHASE
         is in the verification chain — a cached ``verification_status``
         alone may not put it there.
      5. Mid-plan (interview, prd_review, executing, ...) → base phase label.

    2026-12-27: the old order let the verification columns decide the
    header for ANY phase.  That is how a plan whose phase was
    ``failed`` got the header 「🔄 验证中」 above a body that said
    「失败（failed）」 — the card contradicting itself, which is the one
    thing a card must never do.  The phase decides now; the
    verification columns speak only where the phase has not spoken.

    The DEGRADED snapshot (2027-01-01)
    ----------------------------------
    ``verification_in_flight`` is a per-process record: a snapshot
    rebuilt OUT of process (the ``build_progress_card`` /
    ``build_verification_card`` shims, ``cards._status_from_summary``)
    carries it as ``False``, always.  So a degraded snapshot of a plan
    in the preflight window reads ``phase="verification"`` with a
    stale ``failed`` and **cannot confirm** that a round is live.
    It therefore keeps the SAFE reading: the verdict column speaks
    (「❌ 验证失败」, red) — the same answer the page gives a plan
    whose round is over (``scheduler_span`` puts it in the attention
    group).  Claiming 「🔎 预检中」 from a snapshot that cannot see a
    live round would be claiming work that may not be running, and
    that is the direction this function has never taken.  The live
    serving process is the one that has the record, and it is the one
    that says 「🔎 预检中」.

    Returns ``{"title": str, "color": str}`` — the caller wraps the
    title in the Feishu header JSON. Pure function — no I/O.

    2026-09-23: the seven loose kwargs became one ``PlanStatus``. They
    were assembled by each caller from whatever it had fetched, which is
    how the header came to disagree with the database it was describing
    (`plan_status` documents the incident). Everything read here now
    comes from one snapshot, taken once.

    2026-11-30: the finishing lifecycle is read off the same snapshot
    (``status.post_processing_seen`` — the plan's phase ledger carries
    ``post_processing`` once the finishing stage has run).  The fact has
    to travel in the snapshot: the notifier builds the card of a
    finished plan through ``build_verification_card``, which never sees
    the plan's summary, so a summary-only signal would be missing on
    exactly the cards that need it.
    """
    plan_id = status.plan_id
    phase = status.phase or ""
    verification_status = (status.verification_status or "").lower()
    verification_round = status.verification_round
    max_rounds = status.verification_max_rounds
    stop_reason = status.verification_stop_reason
    # 2026-11-30: has this plan been through the optional finishing
    # stage?  The snapshot carries it (the plan's phase ledger holds
    # ``post_processing`` once the stage has run) — see
    # ``plan_status.PlanStatus.post_processing_seen``.
    post_processing_seen = bool(
        getattr(status, "post_processing_seen", False)
    )
    # 2026-09-23: the liveness reading comes from the snapshot, never
    # from the task counts — the counts cannot tell "a repair round is
    # running" from "the server died with a task stuck at
    # ``in_progress``".
    execution_in_flight = status.execution_in_flight
    # 2027-01-01: the same reading for the verification loop — a round
    # that is LIVE is a plan that is working, and it is what tells the
    # preflight window (branch 3b) apart from a stale verdict column.
    # It is a per-process record, so it is False in every out-of-process
    # rebuild; see the docstring's degraded-snapshot paragraph.
    verification_in_flight = bool(
        getattr(status, "verification_in_flight", False)
    )

    total = tasks_info.get("total", 0) or 0
    completed_n = tasks_info.get("completed", 0) or 0
    failed_n = tasks_info.get("failed", 0) or 0
    in_progress_n = tasks_info.get("in_progress", 0) or 0
    pending_n = tasks_info.get("pending", 0) or 0
    skipped_n = tasks_info.get("skipped", 0) or 0
    finished = completed_n + failed_n + skipped_n

    # 2026-12-27: the header and the body's first line (「📍 当前状态」)
    # must name the SAME state — one card, one conclusion.  The header is
    # decided by the plan's PHASE; the verification columns only decide
    # it where the phase has not already spoken (the branches above) or
    # where the phase says the verification chain IS the plan's state.
    # The window itself (which half of the card the body shows) is
    # decided by :func:`_card_window` — the same phase.

    _effective_max = max_rounds or 0
    _round_suffix = (
        f" round {verification_round}/{_effective_max}"
        if verification_round and _effective_max
        else ""
    )

    # 1. The finishing (收尾) lifecycle — 2026-11-30.
    #
    # The finishing stage is the TAIL of a plan's life: once a plan is
    # in it, the plan's outcome is decided there, and the card says so
    # in the stage's own words:
    #
    # * ``post_processing`` — the finishing stage runs while
    #   ``verification_status`` is still ``running`` (the verdict is not
    #   recorded until the stage closes), so the header would say
    #   「🔄 验证中」 for the whole stage.  The status may also read
    #   ``passed`` — either way the phase must not be hidden.  The
    #   title used to carry a 「✅ 验证通过 · 」 prefix; it does not any
    #   more: 「验证通过」 is the state BEFORE the finishing stage, and
    #   a card that says it while the stage is running sends the
    #   operator back to a phase the plan has already left.
    # * ``postprocess_failed`` — the plan is PARKED, not closed: the
    #   verification itself passed, the finishing stage did not.  The
    #   generic failed branch below would say 「❌ 验证失败」, which is
    #   false.
    # * ``completed`` + ``post_processing_seen`` — the finishing stage
    #   ran and closed the plan: 「✅ 收尾成功」.  Without the flag the
    #   same phase says 「✅ 已完成」 (below) — that is a plan that went
    #   straight from verification to done, with no finishing stage.
    #
    # All three live ABOVE the verification-verdict branches on purpose,
    # and ABOVE the empty-plan branch: a plan that has been finished is
    # finished, whatever its task count says.
    if phase == "post_processing":
        return {"title": f"🧹 收尾中 · {plan_id}", "color": "blue"}
    if phase == "postprocess_failed":
        return {
            "title": f"⚠️ 收尾失败（待决定是否续跑）· {plan_id}",
            # 2027-01-01: red, not orange.  The finishing stage failed a
            # required item: the plan is PARKED and the operator is the
            # one who has to decide whether it runs again.  That is
            # what red is for, and it is the colour the scheduler page
            # draws a parked plan in (``plan_visibility`` puts
            # ``postprocess_failed`` in the attention group — red).
            "color": "red",
        }
    if phase == "completed" and post_processing_seen:
        return {"title": f"✅ 收尾成功 · {plan_id}", "color": "green"}

    # 2. THE PHASE'S OWN VERDICT (2026-12-27).
    #
    # A terminal EXECUTION phase IS the plan's outcome.  A **stale**
    # ``verification_status`` — the column still reading ``running``
    # from a round that ended — may not rename it.  That stale column
    # is how a failed plan came to wear a blue 「🔄 验证中 · … round 1/4」
    # header above a body that said 「失败（failed）」: the card
    # contradicting itself, which is the one thing a card must never do.
    #
    # * ``failed`` → 「❌ 失败」, red.  The card used to answer this
    #   phase with 「⏸ 暂停（上游阻塞）」/「⚠️ 已完成（N 个失败）」 — a
    #   green 「已完成」 on a failed plan, and a 「暂停」 that reads as
    #   "still going" on a plan that already failed.  The body says
    #   「失败（failed）」; the header now says the same thing.  WHY the
    #   plan stopped (upstream blocked / interrupted) moved to the
    #   「📍 当前状态」 line, which is where a nuance belongs: the
    #   header carries the conclusion, the line under it the details.
    # * ``stopped`` → the phase's own wording (「已停止」), never green.
    #
    # A verification verdict does not rename these phases — neither a
    # stale column (still reading ``running`` from a round that ended)
    # nor a terminal one.  The phase IS a verdict, and the body under
    # this header says 「失败（failed）」 / 「已停止（stopped）」; a
    # header reading 「❌ 验证失败」 above that line is the same split
    # state this change removes, one layer up.  The verdict's NUANCE
    # (the verification failed, the loop is waiting for
    # ``/reset_rounds``) rides along on the 「📍 当前状态」 line — the
    # header carries the conclusion, the line under it the details.
    # (A ``passed`` verdict may not rename a failed plan either: that
    # is the stale-column trap again, wearing the other hat.)
    if phase in ("failed", "stopped"):
        # 2026-09-23: a live execution outranks the phase.  The plan was
        # stamped ``failed``/``stopped`` the instant its repair round was
        # dispatched, and the operator is watching that round now — the
        # card that says 「❌ 失败」 above a running repair task is the
        # split state this whole change removes.
        if execution_in_flight:
            return {
                "title": f"🔧 修复执行中 · {plan_id}{_round_suffix}",
                "color": "blue",
            }
        # 2026-12-28: the phase's own verdict, ALWAYS.  A verification
        # verdict — stale or terminal — may not rename it: the body
        # under this header says 「失败（failed）」 / 「已停止（stopped）」,
        # and a header reading 「❌ 验证失败」 above that line is the same
        # split state this change removes, one layer up.
        #
        # The live payloads (2026-12-28) show why this matters: a plan
        # whose phase is ``failed`` and whose verification column says
        # ``failed`` wore 「❌ 验证失败」 — the operator read "the
        # verification failed" where the plan had actually stopped
        # executing.  The verdict's NUANCE (the verification failed, the
        # loop waits for ``/reset_rounds``) rides along on the
        # 「📍 当前状态」 line instead: the header carries the
        # conclusion, the line under it the details.
        if phase == "failed":
            return {"title": f"❌ 失败 · {plan_id}", "color": "red"}
        # 2027-01-01: red, not orange.  A stopped plan waits for the
        # operator: it will not run again by itself, and it is drawn in
        # the attention group on the scheduler page (``plan_visibility``
        # puts ``stopped`` in the attention group — red).  Orange said
        # "waiting", and a plan that is not waiting is red.
        return {
            "title": f"⏸ {_phase_wording('stopped')} · {plan_id}",
            "color": "red",
        }
    if phase == "completed":
        # A plan with no tasks is the smoke-test case — the empty-plan
        # label says so, and it is worth more than 「已完成」.
        if total == 0:
            return {"title": f"⚪ 空 plan · {plan_id}", "color": "green"}
        # A live execution outranks the phase: the plan's phase was
        # stamped ``completed`` the instant its repair round was
        # dispatched, and the operator is watching that round now.
        if execution_in_flight:
            return {
                "title": f"🔧 修复执行中 · {plan_id}{_round_suffix}",
                "color": "blue",
            }
        # 2026-12-27: a verification verdict that says the plan FAILED
        # is never masked by 「已完成」.  The execution did finish — that
        # is a fact — but the plan did not pass, and a card that says
        # 「✅ 已完成」 above a failed verification says the opposite of
        # what happened.  (The ``passed`` verdict is the other way
        # round: it is the state BEFORE the finishing stage, and a plan
        # that has finished says what it is done with — see below.)
        if verification_status in ("failed", "loop_stopped"):
            # 2026-09-19: the max-rounds label is more specific than the
            # generic failure label and comes first — a loop that hit
            # its cap is SUSPENDED, not failed, and the operator has to
            # know it is waiting for ``/reset_rounds``.
            if stop_reason == "max_rounds_reached":
                return {
                    "title": f"⏹ 循环停止(round 已达上限)· {plan_id}",
                    "color": "red",
                }
            return {"title": f"❌ 验证失败 · {plan_id}", "color": "red"}
        if finished >= total:
            if failed_n > 0:
                # 2026-12-27: orange, not green.  A plan with failed
                # tasks is not a clean finish, and a green
                # 「已完成（N 个失败）」 is what an operator reads as
                # "done, and the N do not matter".
                return {
                    "title": f"⚠️ 已完成（{failed_n} 个失败） · {plan_id}",
                    "color": "orange",
                }
            return {"title": f"✅ 已完成 · {plan_id}", "color": "green"}
        # The phase says done, the counts say otherwise.  Two shapes,
        # and the card names which one it is:
        #   * pending tasks remain → the dispatcher exited before
        #     draining the DAG (upstream blocked);
        #   * a task is still marked running → the server died with
        #     one in flight (execution interrupted);
        #   * neither → the counts do not add up, and the plan is
        #     broken.
        if pending_n > 0:
            return {
                "title": f"⏸ 暂停（上游阻塞） · {plan_id}",
                "color": "orange",
            }
        if in_progress_n > 0:
            return {
                "title": f"⏸ 暂停（执行中断） · {plan_id}",
                "color": "orange",
            }
        return {"title": f"❌ 失败 · {plan_id}", "color": "red"}

    # 2b. The verification window's own terminal verdicts.  A stale
    #     ``running`` may not turn a finished round back into
    #     「🔄 验证中」 — the body would say 「验证通过（verification_
    #     passed）」 underneath it.
    if phase in _VERIFICATION_TERMINAL_PHASES:
        if phase == "verification_passed":
            if not post_processing_seen:
                return {"title": f"✅ 验证通过 · {plan_id}", "color": "green"}
            # 2026-11-30: 收尾跑过的计划不再说「验证通过」—— 那是收尾
            # **之前**的状态，一张说它的卡片会把操作者带回计划已经离开
            # 的阶段。计划此刻停在「验证通过」这一步，所以落回下面
            # 的基础相位标签：相位原值仍然说得出它是什么。
        if phase == "verification_failed":
            return {"title": f"❌ 验证失败 · {plan_id}", "color": "red"}
        # A max-rounds stop is its own verdict — the operator has to
        # know the loop is suspended, not that it failed.
        if stop_reason == "max_rounds_reached":
            return {
                "title": f"⏹ 循环停止(round 已达上限)· {plan_id}",
                "color": "red",
            }
        return {"title": f"⏹ 循环停止 · {plan_id}", "color": "red"}

    # 3a. The repair half of the verification loop — 2027-01-01.
    #
    # ``verification_repairing`` is the half of the loop that does NOT
    # stop at a failed round: the loop goes back to work by itself,
    # generates the repair tasks and hands the plan on to ``executing``
    # to run them.  A failed verification in this phase is therefore not
    # the plan's outcome — it is the round the loop is acting on.
    #
    # The header used to say 「❌ 验证失败」 (red) here, because the
    # verification-verdict branch below sat ABOVE the phase branch and
    # took the card first.  The scheduler page had already learned the
    # difference — ``plan_visibility.scheduler_span`` draws a repairing
    # plan in the RUNNING group while the loop is working on it — so
    # the very same plan was blue on the page and red on the card, and
    # the card went red → blue → red once per round.
    #
    # A loop that was STOPPED is the exception: it will not carry on by
    # itself, the operator is the one who has to say what happens next,
    # and the card stays red — with the loop-stop wording the branches
    # below already own.
    if phase == "verification_repairing" and verification_status != "loop_stopped":
        return {
            "title": f"🔧 正在生成修复任务 · {plan_id}{_round_suffix}",
            "color": "blue",
        }

    # 3b. The round-start preflight — 2027-01-01.
    #
    # The loop's order is ``lease → preflight → (allowed) init_round →
    # dispatch`` (``verification_loop``).  The phase has already been
    # moved to ``verification`` by then, but the round has NOT yet
    # written its own verdict — ``init_round`` is what writes
    # ``running`` — so the verdict column still carries the PREVIOUS
    # round's answer for the whole preflight window.
    #
    # That is the window the operator saw on 2027-01-01: a plan whose
    # previous round had failed showed 「❌ 验证失败」 in RED while the
    # loop was working out that the branch had drifted, and the card
    # went red → blue → red once per round.  The plan was not over:
    # the preflight handed it to a repair round a few seconds later.
    #
    # So: while the round is live (``verification_in_flight``), the
    # stale verdict may not paint the card.  The card says what is
    # happening — the preflight — in the working colour, which is the
    # colour the page draws the very same plan in
    # (``plan_visibility.scheduler_span`` puts a plan whose round is
    # running in the RUNNING group).
    #
    # The verdict has to be STALE for this to apply.  Once ``init_round``
    # has written ``running``, the column is the round's own answer and
    # the card says 「🔍 初次验证」 (below) — which is what a plan
    # actually being verified should read.  A live round with a stale
    # column is the preflight; a live round with ``running`` is the
    # round itself.
    #
    # The degraded snapshot (a plan rebuilt out of process) cannot
    # confirm a live round, so it never reaches this branch: it keeps
    # the verdict column's answer, which is the safe direction.  See
    # the docstring.
    if (
        phase == "verification"
        and verification_in_flight
        and verification_status not in ("running", "in_progress")
    ):
        return {
            "title": f"🔎 预检中 · {plan_id}{_round_suffix}",
            "color": "blue",
        }

    # 3c. The waiting bucket — 2027-01-01.
    #
    # ``queued`` (and its historical alias ``ready``) is a plan that is
    # WAITING for its turn: it is not working, and it is not done.  It
    # used to wear the colour of a running plan (``ready`` fell through
    # to the default blue) or the colour of a finished one
    # (``queued`` was green), so the operator could not tell a plan
    # that was about to start from a plan that was running or from one
    # that had finished.
    #
    # The colour is Feishu's ``yellow`` — a waiting colour that no
    # other branch of this function uses (``blue`` is working,
    # ``green`` is finished, ``red`` is failed, ``orange`` is partial
    # or paused).  The page draws the same bucket in its own waiting
    # colour (``--warning``), so the two surfaces answer the same
    # question in the same colour.
    #
    # The bucket is the phase's own verdict, so it may not be preempted
    # by the verification column: a verdict from an earlier round says
    # nothing about a plan that is waiting to start.  A plan that is
    # WAITING is one with nothing live — no execution in flight, no
    # verification round running — which is also what the page asks
    # before it draws a plan in its waiting group.
    if (
        phase in ("queued", "ready")
        and not execution_in_flight
        and not verification_in_flight
    ):
        return {
            "title": f"{_phase_wording(phase)} · {plan_id}",
            "color": "yellow",
        }

    # 3. Verification terminal — the strongest signal of plan outcome.
    # 2026-09-11 (header staleness): only
    # honor the verification verdict when execution is NOT currently
    # in flight. Previously a plan that had been verified once (so
    # ``verification_status`` was cached as "passed" in
    # ``state.db``) would render "✅ 验证通过" forever even after a
    # new execution round began — the verification verdict is from
    # a PRIOR round and does not reflect the live executor.
    #
    # 2026-09-23: this used to be re-derived here from task counts (any
    # ``in_progress`` task, or any pending task with the plan in an
    # execution-capable phase). That proxy cannot tell "a repair round is
    # running" from "the server died with a task stuck at
    # ``in_progress``" — the ambiguity that forced the card fix of
    # 2026-09-23 to be narrowed to a single branch. It now comes from the
    # snapshot, which reads the same record the watchdog and
    # ``/api/system/active`` read.
    #
    # 2026-11-30: 「✅ 验证通过」 is the state BEFORE the finishing
    # stage, so it belongs to a plan that has not entered it.  The
    # finishing branch above already took that plan; what is left here
    # is the guard that a plan whose phase ledger says the finishing
    # stage ran does not say 「验证通过」 any more.
    #
    # 2026-12-27: these branches are reached only where the PHASE has not
    # already had the last word — the terminal execution phases and the
    # verification terminal phases both returned above.  A plan in the
    # execution window with a terminal verification verdict still lands
    # here, and that is deliberate: a plan whose verification FAILED must
    # not be announced as 「✅ 已完成」 (see the ``completed`` branch
    # above, which took the terminal-verdict case first).
    if verification_status == "passed" and not execution_in_flight and not post_processing_seen:
        return {"title": f"✅ 验证通过 · {plan_id}", "color": "green"}
    # 2026-09-19: the "⏹ 循环停止" check moved ABOVE the generic
    # failed/loop_stopped branch. It used to sit below it, where it
    # was unreachable — a max-rounds stop always reports
    # ``verification_status == "loop_stopped"``, so the generic branch
    # always won and this label never rendered. It only became visible
    # once ``stop_reason`` actually reached the card (see
    # ``/api/verification/{id}/progress``); reaching the more specific
    # label is the point of carrying the reason at all.
    if stop_reason == "max_rounds_reached" and not execution_in_flight:
        return {
            "title": f"⏹ 循环停止(round 已达上限)· {plan_id}",
            "color": "red",
        }
    # 2026-12-28: a loop that STOPPED did not fail.  The two verdicts
    # said the same thing on the card — 「❌ 验证失败」 for a plan whose
    # operator stopped the loop — while the 「📍 当前状态」 line under
    # it said 「⏹ 循环停止」.  One card, one conclusion: the stopped
    # loop says so.
    if verification_status == "loop_stopped" and not execution_in_flight:
        return {"title": f"⏹ 循环停止 · {plan_id}", "color": "red"}
    if verification_status == "failed" and not execution_in_flight:
        return {"title": f"❌ 验证失败 · {plan_id}", "color": "red"}
    if verification_status == "partial" and not execution_in_flight:
        return {"title": f"⚠️ 部分通过 · {plan_id}", "color": "orange"}

    # 4. Verification active — header shows the active sub-stage.
    if phase == "verification_repairing":
        # The loop was STOPPED (the branch above speaks for the working
        # loop): it is not working, and the operator is the one who has
        # to deal with it.  Only reachable with an execution still in
        # flight — the loop-stop branches above speak for the rest.
        return {"title": f"⏹ 循环停止 · {plan_id}", "color": "red"}
    # 2026-10-22: ``verification_rerunning`` is gone (dead state); a
    # residual row reads back as ``verification_repairing`` and is
    # rendered by the repairing branch above (the repair half of the
    # loop). The "🔁 重跑验证" header moves to
    # ``verify_recheck`` — the LIVE phase that the one label table
    # (``plan_state.phase_label``) spells that way and that the
    # orchestrator really enters (unstable-VP recheck).
    if phase == "verify_recheck":
        return {
            "title": f"🔁 重跑验证 · {plan_id}{_round_suffix}",
            "color": "blue",
        }
    if phase in ("verify_first_pass", "verification"):
        return {
            "title": f"🔍 初次验证 · {plan_id}{_round_suffix}",
            "color": "blue",
        }
    # Verification sub-stage unknown / unset (e.g. legacy callers that
    # pass current_phase=None with verification_status="running").
    # Default to the generic "🔄 验证中" header so the card still
    # carries a verification verdict rather than falling through to a
    # base phase label that says nothing about verification.
    # Only trigger this fallback when verification_status indicates
    # an active or terminal sub-machine — a bare "pending" status with
    # no current_phase must NOT hijack the header (it would mask
    # mid-plan states like "executing").
    #
    # Suppressed when an execution is in flight. The status field alone
    # cannot tell "a round is running" from "the round-close write never
    # landed and the column is stale" — a stale column makes the header
    # read "🔄 验证中" above a body correctly showing a repair task
    # running. Both liveness records are consulted elsewhere in this
    # function; this is the one branch where they had to be, because a
    # stale persisted column is the failure mode and only the live record
    # can contradict it.
    #
    # ``execution_in_flight`` rather than ``verification_in_flight`` on
    # purpose. The latter is False in every out-of-process rebuild
    # (``_status_from_summary`` documents that as the degraded-but-safe
    # direction), so gating on it would silently un-verify every card
    # built by the compatibility shims and by any test that constructs a
    # snapshot locally. ``execution_in_flight`` is False in exactly those
    # same degraded paths, so they keep the old header, while a real
    # serving process with a live repair round gets the truthful one.
    #
    # 2026-12-27: and only when the plan is actually IN the verification
    # chain — a cached ``verification_status=running`` may not put a
    # 「🔄 验证中」 header above a body that says 「执行中」 or
    # 「失败」.  That mismatch is the whole bug this change removes.
    # A caller with NO phase at all (the legacy shims) keeps the old
    # behaviour: the verification columns are all it has.
    _verification_active = (
        phase in VERIFICATION_PHASES
        if phase
        else verification_status in ("running", "in_progress")
    )
    if _verification_active and not execution_in_flight:
        return {
            "title": f"🔄 验证中 · {plan_id}{_round_suffix}",
            "color": "blue",
        }

    # 4b. A repair round is executing. Reached whenever an execution is
    # live and the plan has already been verified at least once —
    # including the ordinary ``phase="executing"`` case, which falls
    # through to the base label and renders "执行中" in RED next to a body
    # saying a repair task is running. Red is the colour for "something
    # is wrong"; here the thing that is wrong (the failed verification)
    # is already being worked on, and saying so is the difference between
    # an operator reading a status and an operator going to investigate
    # an incident.
    #
    # Before this branch the label existed but was unreachable for the
    # common shape: it sat inside the terminal-phase branch below, which
    # a live ``executing`` phase never enters.
    if execution_in_flight and verification_round > 0:
        return {
            "title": f"🔧 修复执行中 · {plan_id}{_round_suffix}",
            "color": "blue",
        }

    # 5. Mid-plan — base phase label, from the ONE table.
    #
    # The card keeps no copy of the wording: the label comes from
    # ``plan_state.phase_label``.  A phase the table does not know has
    # no label at all, so the title falls back to the composed form
    # 「未知阶段（<原值>）」 — the raw value is then the only thing that
    # still says WHICH phase this is.
    base = _phase_wording(phase)
    # Color: red if any failed task; orange if in-flight; else default blue.
    #
    # 2027-01-01: the waiting bucket is NOT here any more — it has a
    # colour of its own and is answered by the branch above (「排队中」
    # in ``yellow``).  A plan that reaches this branch in the waiting
    # bucket is one with something LIVE (an execution in flight, a
    # verification round running), so it is working: the working colour
    # is the right one, and the page draws it in the running group too.
    failed = tasks_info.get("failed", 0) or 0
    in_progress = tasks_info.get("in_progress", 0) or 0
    color = "blue"
    if phase == "completed":
        color = "green"
    elif phase == "failed":
        color = "red"
    elif failed > 0:
        color = "red"
    elif in_progress > 0:
        color = "orange"
    return {"title": f"{base} · {plan_id}", "color": color}


def _verdict_clock(recorded_at: Any) -> str:
    """一条裁决的判定时间 → **本地时区**的 ``HH:MM``。

    2026-12-26: 操作者看到「5 个失败 VP」时问的是「这些是**陈旧**的结论
    还是**本轮**刚跑出来的」。轮次号答不了（同一轮被重启打断时，失败结论
    与正在跑的那一批轮次号相同），判定时间才答得了。

    时间戳是 UTC（写侧 :func:`framework.clock.utcnow_iso` 的形状），这里
    转成本地时区 —— 操作者读的是**他自己钟面上的**时间。

    **解析不了就退回原样**：时间戳的形状不是这里能保证的，宁可显示一个
    看不懂的原文，也不显示一个**错的**时间。
    """
    if recorded_at is None:
        return ""
    text = str(recorded_at).strip()
    if not text:
        return ""
    try:
        parsed = datetime.fromisoformat(text.replace("Z", "+00:00"))
    except (TypeError, ValueError):
        return text
    if parsed.tzinfo is None:
        # 没有时区的戳按 UTC 读 —— 写侧永远带偏移，这个分支只为旧数据。
        parsed = parsed.replace(tzinfo=timezone.utc)
    try:
        return parsed.astimezone().strftime("%H:%M")
    except (OverflowError, OSError, ValueError):
        return text


def _verdict_epoch(recorded_at: Any) -> Optional[float]:
    """一条裁决的判定时间 → epoch 秒；没有（或看不懂）就 ``None``。

    排序用的是**解析出来的时刻**，不是字符串：写侧一会儿写 ``…Z``、一会儿
    写 ``…+00:00``，而这两种写法按字符串比大小与按时刻比大小不是一回事 ——
    ``"…:00Z"`` 排在 ``"…:00.123456"`` 后面，而它们说的是同一秒里的两件事。

    没有时区的戳按 UTC 读（写侧永远带偏移，这个分支只为旧数据）；解析不了
    的戳**不参与排序** —— 宁可少排一条，也不排错一条。
    """
    if recorded_at is None:
        return None
    text = str(recorded_at).strip()
    if not text:
        return None
    try:
        parsed = datetime.fromisoformat(text.replace("Z", "+00:00"))
    except (TypeError, ValueError):
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    try:
        return parsed.timestamp()
    except (OverflowError, OSError, ValueError):
        return None


def _most_recent_first(
    entries: List[Any],
    vps_index: Dict[Any, Any],
) -> List[Any]:
    """The entries, **newest verdict first**.

    The order is the verdict's own moment (``verdict_recorded_at``): the
    entry's own field wins, and the round's ``vps`` index is the fallback
    — the same source the row's 「· HH:MM 判」 suffix reads.

    An entry with no usable timestamp has no place in a "most recent"
    list, so it goes **last**, in the order it came in — the list stays
    stable and the old entries stay where they were.
    """
    def _recorded_at(entry: Any) -> Optional[float]:
        if isinstance(entry, dict):
            recorded = entry.get("verdict_recorded_at")
            vp_id = entry.get("id")
        else:
            recorded = None
            vp_id = entry
        if not recorded:
            found = vps_index.get(vp_id)
            if isinstance(found, dict):
                recorded = found.get("verdict_recorded_at")
        return _verdict_epoch(recorded)

    decorated = [
        (_recorded_at(entry), index, entry)
        for index, entry in enumerate(entries)
    ]
    decorated.sort(
        key=lambda item: (
            item[0] is None,
            -(item[0] if item[0] is not None else 0.0),
            item[1],
        )
    )
    return [entry for _stamp, _index, entry in decorated]


def _task_clock(end_ts: Any) -> str:
    """一条任务的结束时间 → **本地时区**的 ``MM-DD HH:MM``。

    2026-12-27: 操作者看着卡片问的是「这一行是**什么时候**结束的」——
    成功的行和失败的行都要看得见，「效率」才谈得上（一条任务从开始到
    结束花了多久，两行一比就知道）。

    时间戳是 UTC（写侧 :func:`framework.clock.utcnow_iso` 的形状），这里
    转成本地时区 —— 操作者读的是**他自己钟面上的**时间。**带上日期**是
    因为一个计划常常跑过零点：只有 ``HH:MM`` 的话，昨天和今天分不开。

    **解析不了就退回原样**：时间戳的形状不是这里能保证的，宁可显示一个
    看不懂的原文，也不显示一个**错的**时间。

    **没有就什么都不加**：旧数据没有 ``end_ts``，那一行一个字都不变。
    """
    if end_ts is None:
        return ""
    text = str(end_ts).strip()
    if not text:
        return ""
    try:
        parsed = datetime.fromisoformat(text.replace("Z", "+00:00"))
    except (TypeError, ValueError):
        return text
    if parsed.tzinfo is None:
        # 没有时区的戳按 UTC 读 —— 写侧永远带偏移，这个分支只为旧数据。
        parsed = parsed.replace(tzinfo=timezone.utc)
    try:
        return parsed.astimezone().strftime("%m-%d %H:%M")
    except (OverflowError, OSError, ValueError):
        return text


def _verdict_tag(round_no: Any, recorded_at: Any) -> str:
    """一条结论的轮次与判定时间 → 行尾那一段后缀。

    2026-12-27: 失败 VP 那一行与最近完成的 VP 那一行说的是**同一种**
    事实（这条结论属于哪一轮、什么时候判出来的），所以它们用的是**同一个**
    后缀。两处各写一遍的话，迟早会写成两样 —— 而这两个后缀长得一样正是
    操作者读懂卡片的前提。

    取不到就不显示那一段 —— 旧结论没有轮次也没有判定时间，缺省就是
    「不知道」，不许为一个没有时间戳的旧结论编一个时间。
    """
    tag = ""
    clock = _verdict_clock(recorded_at)
    if (
        isinstance(round_no, int)
        and not isinstance(round_no, bool)
        and round_no >= 1
    ):
        tag = f" · round {round_no}"
        if clock:
            tag += f" · {clock} 判"
    elif clock:
        tag = f" · {clock} 判"
    return tag


def _failed_vp_rows(verification: Optional[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """The VPs that failed the verification round, as structured rows.

    2026-11-14: which VPs failed, and what each of them was testing,
    used to be decided inside the renderer and folded straight into a
    sentence. A surface that shows the same facts (the scheduler page's
    plan-detail panel) therefore had to re-derive them — and re-derive
    them differently. This is the one place that decides both, and the
    renderer below renders what it says.

    2026-09-12: the ``failed_vps`` list emitted by
    ``/api/verification/{id}/progress`` contains bare id strings (e.g.
    ``"VP-006"``), not dicts. A bare id is resolved through the round's
    ``vps`` index, so the row carries the title the operator
    recognises; an id the index does not know keeps an empty title
    rather than being dropped.

    2026-12-26: 每行还带上这条失败结论的**轮次**与**判定时间**（``round`` /
    ``recorded_at``），从那一轮的 ``vps`` 索引里取 —— 索引是
    ``/progress`` 响应里同一个来源（``verdict_round`` /
    ``verdict_recorded_at``）。

    **取不到就不带这个键**（不是 ``None``）：旧结论没有判定时间，缺省就是
    「不知道」，读侧照旧显示 —— 不许为一个没有时间戳的旧结论编一个时间。
    """
    rows: List[Dict[str, Any]] = []
    if not isinstance(verification, dict):
        return rows
    failed_vps = verification.get("failed_vps") or []
    vps_index = {
        v.get("id"): v
        for v in (verification.get("vps") or [])
        if isinstance(v, dict) and v.get("id")
    }
    for entry in failed_vps:
        if isinstance(entry, dict):
            vp_id = str(entry.get("id", ""))
            title = str(entry.get("title", ""))
            # A dict entry keeps its own title, but the round's index is
            # still consulted for the verdict's round / judgement time —
            # the entry itself usually carries neither.
            meta = vps_index.get(vp_id, {})
            round_no = meta.get("verdict_round", entry.get("verdict_round"))
            recorded_at = meta.get(
                "verdict_recorded_at", entry.get("verdict_recorded_at"),
            )
            row: Dict[str, Any] = {"id": vp_id, "title": title}
            if isinstance(round_no, int) and not isinstance(round_no, bool):
                row["round"] = round_no
            if isinstance(recorded_at, str) and recorded_at.strip():
                row["recorded_at"] = recorded_at.strip()
            rows.append(row)
        elif isinstance(entry, str):
            meta = vps_index.get(entry, {})
            row = {
                "id": entry,
                "title": str(meta.get("title", "")),
            }
            round_no = meta.get("verdict_round")
            recorded_at = meta.get("verdict_recorded_at")
            if isinstance(round_no, int) and not isinstance(round_no, bool):
                row["round"] = round_no
            if isinstance(recorded_at, str) and recorded_at.strip():
                row["recorded_at"] = recorded_at.strip()
            rows.append(row)
        else:
            rows.append({"id": "", "title": ""})
    return rows


def _verification_sections(
    progress: Optional[Dict[str, Any]],
    is_terminal: bool,
    status: PlanStatus = None,
    *,
    verification_in_flight: Optional[bool] = None,
    historical_evidence: bool = False,
) -> List[Dict[str, Any]]:
    """Render the verification sub-sections from ``/api/verification/{id}/progress``.

    2026-12-27: the standalone 「🔍 verification 状态」 heading and the
    「🔄 当前轮次：round N/M（status = …）」 line are GONE.  Both said
    what the header already says — the card stated the same fact three
    times (header, round line, progress bar) and the operator read the
    three copies instead of the one that mattered.  The header carries
    the verdict; this function carries the evidence.

    ``verification_in_flight`` says whether a verification round is
    running RIGHT NOW.  ``None`` means "not known" — the legacy callers
    that pass a payload without a snapshot keep the old behaviour.
    ``False`` means the round is not running, and the sections that
    present a round as live (the VP being verified, the parallel VPs,
    the recently finished VPs, the failed VPs) are NOT rendered: a
    plan's leftover verification payload must not be shown as if a
    round were in flight.

    ``historical_evidence`` (2026-12-30) says the caller is showing a
    round that ENDED — the execution window's 「🔍 上一次验证」 block.
    The round's VERDICT evidence (the finished VPs, the failed ones,
    the skipped ones) IS rendered, because that is the whole point of
    the block: what the last round concluded, while the executor works
    on the next thing.  Everything that presents a round as LIVE is
    off — the VP being verified, the parallel VPs, the split VPs —
    because the round is not running and the card may not say it is.
    The stuck-state guidance is off as well: the caller renders it
    once, in its own place (see :func:`build_card`).

    Returns ``[]`` when ``progress`` is None — never rendered for
    plans that have never run verification. The caller decides whether
    to render the group header; this helper only emits the body
    sections under it.

    ``status`` is the plan snapshot (``plan_status.PlanStatus``)
   — used to render the operator-action guidance block when the plan
    is in a stuck terminal state (terminal_failed, max_rounds_reached).
    Without this block operators see "❌ 验证失败" but no hint what to
    do next — the card must carry the blocking reason so the operator
    knows what to instruct.
    """
    if not progress:
        return []
    elements: List[Dict[str, Any]] = []

    # Is a verification round running RIGHT NOW?  ``None`` (not known)
    # keeps the legacy behaviour — the caller that cannot tell does not
    # get a card that hides its evidence.
    #
    # 2026-12-30: the historical mode is NOT a live round, whatever the
    # caller says about liveness.  The caller is showing the record of
    # a round that ENDED, so the live-only blocks are off — and
    # ``has_record`` below is True, so the round's verdict evidence
    # (the finished / failed / skipped VPs) is on the card.
    historical = bool(historical_evidence)
    round_live = (
        False
        if historical
        else (
            True if verification_in_flight is None
            else bool(verification_in_flight)
        )
    )
    # Does the verification have EVIDENCE to show?  2026-12-28: only a
    # round that is running RIGHT NOW.  A round that has ENDED leaves
    # its verdicts behind — the recently finished VPs, the failed VPs,
    # the skipped ones — and the card used to present them as this
    # round's results.  On the live payloads (2026-12-28) that is what
    # a stopped plan's card looked like: 「📜 最近完成的 VP」 and
    # 「❌ 失败 VP (3)」 about a round nobody was running.
    #
    # The record the card keeps for a round that is NOT running is the
    # verdict itself — the header, the progress bar and the ♻️ reuse
    # judgement.  The evidence lists are the round's business, and a
    # round that is not running has no business on a card.
    #
    # 2026-12-30: the historical mode is the EXCEPTION — there the
    # caller has asked for that round's evidence on purpose, and says
    # so with the 「上一次验证」 heading.  A round that is not running
    # has no business on a LIVE card; it has every business on the
    # card that names it as the previous round.
    has_record = True if historical else round_live

    # 2026-09-11 plan v12: surface the verification round (1/N, 2/N, …)
    # at the top of the verification section so the operator knows which
    # repair-cycle they're on. Before this the round number only
    # appeared inside the header; a separate per-section line makes it
    # impossible to miss when the operator is scanning the body for
    # current activity.
    # 2026-09-12 plan v14 follow-up: the round line also renders when
    # the section is HISTORICAL (is_terminal=True) — operators need to
    # see "round 3/3, status = failed" to understand why the executor
    # is now running RP-* tasks. The label changes to "📋 历史轮次"
    # so the distinction from a live "🔄 当前轮次" is obvious.
    # (The repair_tasks list that used to be rendered alongside this
    # line moved out of the card entirely — see the note below.)
    # 2026-12-27: the 「🔄 当前轮次：round N/M（status = …）」 line is
    # GONE, and so is its 「📋 历史轮次」 twin.  Both repeated what the
    # header already said — the card stated the round three times
    # (header, round line, progress bar) and the operator read the
    # three copies instead of the one that mattered.  The header
    # carries the verdict, the bar carries the counts; the round line
    # carried neither.
    #
    # The round counter itself is not lost: the header says
    # 「round N/M」 while a round is running, and the 「♻️ 复用判断」
    # line below names the round it judged.
    v_round = progress.get("verification_round") or 0
    v_max_rounds = progress.get("max_rounds") or 0
    v_status_str = (progress.get("verification_status") or "").lower()

    # 2026-12-22: the round's **cross-round reuse judgement** — how many
    # verification points it took from the previous round and how many it
    # runs again.  Without this line the operator sees a round that
    # "ran 80 points" and cannot tell how many of them actually ran:
    # the reused ones cost nothing, and the distinction is the whole
    # point of the judgement.
    #
    # Only rendered when the round HAS judged: a card without a reuse
    # judgement must look exactly as it did before.
    reuse = progress.get("reuse")
    if isinstance(reuse, dict) and isinstance(reuse.get("counts"), dict):
        reuse_counts = reuse["counts"]
        try:
            reused_count = int(reuse_counts.get("reused") or 0)
            rerun_count = int(reuse_counts.get("rerun") or 0)
            total_count = int(reuse_counts.get("total") or 0)
        except (TypeError, ValueError):
            reused_count = rerun_count = total_count = 0
        # 2026-12-26: 「本轮待派发 N 条」说的是「**没复用** N 条」——
        # 它把「本轮已经判过、不用再跑」的那些也算进去了。于是卡片写着
        # 「本轮待派发 63 条」，而这一轮只派发了 25 条。
        # ``dispatched`` 是**真的会被派发**的条数（与派发侧同一份口径）。
        #
        # 没有这个字段的是**旧 payload**（已经落库的账本）—— 回退到旧句，
        # 别让旧数据渲染成空白。
        try:
            dispatched_count = int(reuse_counts.get("dispatched"))
        except (TypeError, ValueError):
            dispatched_count = None
        # 2026-12-29: 新账本多一个数 —— ``deferred``（本轮**延后**、这一轮
        # 没跑的那些）。它在的时候，这一行说的是**四**个数：
        # 复用 / 派发 / 已做成 / 延后，加起来正好是总数。
        #
        # 少了它就说不清：延后的那些既不是「派发」（这一轮真没跑）也不是
        # 「已判」（这一轮还没跑），硬塞进哪一头都会让这一行与轮次日志
        # 对不上。
        try:
            deferred_count = int(reuse_counts.get("deferred"))
        except (TypeError, ValueError):
            deferred_count = None
        if total_count or reused_count or rerun_count:
            if dispatched_count is None:
                reuse_line = (
                    f"♻️ **复用判断：** 复用 {reused_count} 条 · "
                    f"本轮待派发 {rerun_count} 条"
                    f"（共 {total_count} 个 VP）"
                )
            elif deferred_count is None:
                # 旧账本（2026-12-29 之前）：三个数，加起来正好是总数。
                # 「本轮已判」= 总数 − 复用的 − 真要派发的。兜底不小于 0。
                already_count = max(
                    total_count - reused_count - dispatched_count, 0,
                )
                reuse_line = (
                    f"♻️ **复用判断：** 复用 {reused_count} 条 · "
                    f"本轮派发 {dispatched_count} 条 · "
                    f"本轮已判 {already_count} 条"
                    f"（共 {total_count} 个 VP）"
                )
            else:
                # 新账本：四个数说的是**同一个集合**（工作集）。
                #
                # 「本轮已判」：这一格数的是**本轮已经有结论、不再派发**的
                # 那几条。**全新一轮**里那是**做成**的那些（``PASSED`` /
                # ``SKIPPED`` / ``SPLIT``）；**恢复同一轮**（同一实例）里
                # 那是本轮**已经判过**的那些 —— 绿的红的一样（那一轮的裁决
                # 就是它们，重跑买不到任何新信息）。
                #
                # 2026-12-29：这一格原来叫「本轮已做成」，数的是**做成**的
                # 那几条（全新一轮里没做成的要重跑，它们在「本轮派发」里）。
                # 恢复同一轮不再重跑本轮判过的红结论，于是这一格数的是
                # 「已经有结论」的那些 —— 词跟着数走。
                try:
                    already_count = int(reuse_counts.get("already_concluded"))
                except (TypeError, ValueError):
                    already_count = max(
                        total_count - reused_count - dispatched_count
                        - deferred_count,
                        0,
                    )
                reuse_line = (
                    f"♻️ **复用判断：** 复用 {reused_count} 条 · "
                    f"本轮派发 {dispatched_count} 条 · "
                    f"本轮已判 {already_count} 条 · "
                    f"本轮延后 {deferred_count} 条"
                    f"（共 {total_count} 个 VP）"
                )
            elements.append(
                {"tag": "div", "text": {"tag": "lark_md",
                    "content": reuse_line}}
            )
            elements.append({"tag": "hr"})

    # 2026-09-14: surface the
    # VP that is being verified RIGHT NOW at the very top of the
    # verification section — id, title, method and start time — so
    # the operator never has to guess what the progress bar is
    # measuring. ``current_vp`` is populated by the progress endpoint
    # whenever a VP is mid-flight (re-running VPs included).
    #
    # 2026-12-27: only while a round is actually running.  The
    # endpoint keeps the last ``current_vp`` it saw, so a plan whose
    # verification has since ended still carries one — and the card
    # said 「🔄 正在验证」 about a round that was over.
    current_vp = progress.get("current_vp")
    if round_live and isinstance(current_vp, dict) and current_vp.get("id"):
        cv_title = _cut((current_vp.get("title") or "").strip(), MAX_TITLE_CHARS)
        cv_started = (current_vp.get("started_at") or "").strip()
        cv_line = f"**🔄 正在验证：`[{current_vp['id']}]`** {cv_title}"
        if cv_started:
            cv_line += f"（开始于 {cv_started}）"
        elements.append(
            {"tag": "div", "text": {"tag": "lark_md", "content": cv_line}}
        )
        elements.append({"tag": "hr"})
    elif round_live:
        # No VP is in flight, so ``current_vp`` is None — but the round
        # is not idle: it is planning, judging, or summarizing. The
        # ``activity`` label says which, and names the VP under
        # review. Without this line the section falls through to a
        # progress bar and a verdict list, reading as though the round
        # had stopped. Mirrors the execution section's "🔄 当前任务："
        # block, which exists for exactly the same gap (a live
        # executor with no in-progress task row).
        _v_act_label = _activity_label_text(progress.get("activity"))
        if _v_act_label:
            elements.append(
                {"tag": "div", "text": {"tag": "lark_md",
                    "content": f"🔄 **正在验证：**\n- {_v_act_label}"}}
            )
            elements.append({"tag": "hr"})

    # 2026-09-14: parents the repair-phase judge split
    # into sub-VPs. Rendered ABOVE the repair-task list and even when
    # that list is empty — a pure-split round produces no repair tasks,
    # so without this block the round reads as a silent no-op on the
    # card, with nothing saying which VPs were split or why.
    #
    # 2026-12-27: capped like every other list on the card, and it is
    # a statement about the round — so it renders only while a round
    # is running.
    vp_splits = progress.get("vp_splits") or []
    if round_live and isinstance(vp_splits, list) and vp_splits:
        sp_lines: List[str] = [
            f"**🔀 已拆分 VP ({len(vp_splits)})：**"
        ]
        for sp in vp_splits[:MAX_ROWS_FAILED_VPS]:
            if not isinstance(sp, dict):
                continue
            parent = sp.get("vp_id", "")
            children = [
                str(c) for c in (sp.get("child_vp_ids") or []) if c
            ]
            child_txt = ", ".join(f"`{c}`" for c in children[:6])
            if len(children) > 6:
                child_txt += f" … 共 {len(children)} 个"
            ptitle = sp.get("title", "")
            hint = (sp.get("hint") or "").strip()
            reason = (sp.get("reason") or "").strip()
            detail = "：".join(p for p in (hint, reason) if p)
            line = f"- `{parent}`"
            if ptitle:
                line += f" {ptitle}"
            line += f" → {child_txt or '（无子 VP）'}"
            if detail:
                line += f"（{detail}）"
            sp_lines.append(line)
        # 2026-12-28: the split list is FOLDED away — it is the round's
        # bookkeeping, not the round's state.
        panel = _collapsible_panel(
            sp_lines[0],
            [{"tag": "div", "text": {"tag": "lark_md",
                                     "content": "\n".join(sp_lines)}}],
        )
        if panel is not None:
            elements.append(panel)

    # 2026-09-18: the "🔧 反思生成修复任务" section used
    # to be rendered here, listing every repair task with its title,
    # test command and failure reason. It is gone on purpose — a
    # generated repair task joins the plan's task list at generation
    # time (``repair_generator.append_to_tasks`` → ``state.db``
    # ``plan_tasks``), so it
    # reaches the operator through the execution area's
    # "📋 等待中的任务" list like any other pending task. Rendering it a
    # second time under verification only made the card longer (up to 3
    # lines per task) without saying anything the pending list did not
    # already say.
    #
    # The ``repair_tasks`` payload itself is unchanged and still feeds
    # ``GET /api/verification/{id}/repair_tasks`` plus the stuck-state
    # guidance block below — this removed a duplicate rendering, not
    # the data.

    # 2026-09-11: the overall VP progress bar is rendered FIRST in the
    # verification section.
    #
    # 2026-12-27: it is renamed 「📊 验证进度」 and it is the ONE bar on
    # the card.  The card used to carry two progress bars at once — the
    # task bar (「📋 任务执行状态」) and this one — which is how an
    # operator could not tell which half of the plan the card was
    # about.  The window (see :func:`_card_window`) now decides which
    # bar is on the card: the verification window carries this one, the
    # execution window carries the task bar, and never both.
    #
    # 2026-12-30: the card may carry BOTH bars again — one per half —
    # because the card must show the other half's result.  What
    # the rule still forbids is a DUPLICATE of either bar: the window's
    # own bar comes first, and the other half's bar is the one the
    # context half added.
    overall = _compute_overall_vp_progress(progress)
    if overall is not None and overall["total"] > 0:
        pct = overall["pct"]
        bar = "█" * (pct // 10) + "░" * (10 - pct // 10)
        status_bits = [
            (overall["completed"], f"✅{overall['completed']}"),
            (overall["in_progress"], f"⏳{overall['in_progress']}"),
            (overall["failed"], f"❌{overall['failed']}"),
            (overall["skipped"], f"⏭{overall['skipped']}"),
            (overall["pending"], f"📋{overall['pending']}"),
        ]
        # Suppress the zero counts so the bar reads as
        # "████████░ 97% (41/42) ✅41 ❌1" instead of
        # "... ✅41 ❌1 ⏭0 📋0" — by VALUE, so a count that merely ends
        # in a zero digit (10, 20, 30, 70 …) is still shown.
        non_zero = _non_zero_count_chips(status_bits)
        line = (
            f"**📊 验证进度：**{bar} {pct}% "
            f"({overall['done']}/{overall['total']})　"
            f"{'　'.join(non_zero)}"
        )
        elements.append(
            {"tag": "div", "text": {"tag": "lark_md", "content": line}}
        )
        elements.append({"tag": "hr"})

    # 2026-12-27: the 「📊 层级进度」 block (one bar per layer, L1/L2/L3)
    # is GONE.  A card may carry ONE progress bar, and this was a
    # second set of them: the same counts, split three ways, on top of
    # the bar above.  The per-layer breakdown still lives in the
    # verification payload the card is built from.

    # 2026-12-28: the VPs that are running RIGHT NOW — a list about a
    # live round, so it renders only while a round is running.  The
    # old gate was "the plan's verification is not terminal", which
    # let a stopped plan's card present leftovers as if they were
    # this round's running points.
    if round_live:
        vps_list = progress.get("vps") or []
        in_progress_vps = [
            v for v in vps_list
            if isinstance(v, dict) and v.get("status") == "running" and v.get("id")
        ]
        if in_progress_vps:
            if len(in_progress_vps) == 1:
                heading = "🔄 **当前验证 VP：**"
            else:
                heading = f"🔄 **当前并行验证 ({len(in_progress_vps)})：**"
            lines = [heading]
            # 2026-12-27: at most five rows, then a count of the rest.
            # The heading already says how many are running — the rows
            # are for recognising them, and twenty-one of them was a
            # page, not a card.
            shown_vps = in_progress_vps[:MAX_ROWS_PARALLEL_VPS]
            for v in shown_vps:
                vid = v.get("id", "")
                vtitle = _cut(v.get("title", ""), MAX_TITLE_CHARS)
                vmethod = v.get("method", "")
                vlayer = v.get("layer", "")
                method_tag = f" `{vmethod}`" if vmethod else ""
                layer_tag = f" ({vlayer})" if vlayer else ""
                lines.append(f"- `[{vid}]` {vtitle}{layer_tag}{method_tag}")
            more_vps = len(in_progress_vps) - len(shown_vps)
            if more_vps > 0:
                lines.append(f"- … 另有 {more_vps} 个")
            # 2026-12-28: the running VPs are FOLDED away — twenty-one
            # of them was a page, not a card.
            panel = _collapsible_panel(
                heading,
                [{"tag": "div", "text": {"tag": "lark_md",
                                         "content": "\n".join(lines)}}],
            )
            if panel is not None:
                elements.append(panel)

    completed_vps = progress.get("completed_vps") or []
    vps_index = {
        v.get("id"): v
        for v in (progress.get("vps") or [])
        if isinstance(v, dict) and v.get("id")
    }
    recent_done: List[Dict[str, Any]] = []
    # 「最近」是**按时间**说的（2026-12-29）。
    #
    # ``completed_vps`` 的顺序是**裁决表的写入顺序**（:func:
    # `verification_buckets.derive_index_buckets` 的「顺序保留」契约）——
    # 那个契约属于别处的消费者，不动它。于是「最后 3 个」不是「最近判出的
    # 3 个」：现场那一轮的最后三条是 07:00 / 07:08 / 07:19 判的，而同一份
    # payload 里最近判出的三条是 08:26 / 08:31 / 09:45。
    #
    # 排序读的是**结论自己的时间**（``verdict_recorded_at``，条目自己带的
    # 优先，否则取那一轮的 ``vps`` 索引 —— 与下面那一行的后缀**同一个源**）。
    # 没有时间戳的条目没有资格进「最近」，排在最后，并保持它原来的次序。
    for entry in _most_recent_first(completed_vps, vps_index)[:MAX_ROWS_RECENT_VPS]:
        if isinstance(entry, dict):
            recent_done.append(entry)
        else:
            vmeta = vps_index.get(entry, {}) if isinstance(entry, str) else {}
            recent_done.append({
                "id": entry,
                "title": vmeta.get("title", ""),
                "method": vmeta.get("method", ""),
                "layer": vmeta.get("layer", ""),
            })
    # 2026-12-27: the recently finished VPs are a statement about a
    # round — a running one or one that ended.  They are NOT shown for a
    # verification that never ran: the payload only carries leftovers
    # from an older round, and presenting those as this round's results
    # is the stale-data trap this guard closes.
    if recent_done and has_record:
        lines = ["📜 **最近完成的 VP：**"]
        for vp in recent_done:
            vid = vp.get("id", "")
            vtitle = _cut(vp.get("title", ""), MAX_TITLE_CHARS)
            vmethod = vp.get("method", "")
            vlayer = vp.get("layer", "")
            method_tag = f" `{vmethod}`" if vmethod else ""
            layer_tag = f" ({vlayer})" if vlayer else ""
            # 2026-12-27: 这一行也说出「这条结论属于哪一轮、是什么时候判
            # 出来的」—— 与下面失败 VP 那一行是**同一个**后缀
            # （:func:`_verdict_tag`），操作者一眼能认出这两行是同一种
            # 事实：这条结论有多新。
            #
            # 取值来自那一轮的 ``vps`` 索引（``verdict_round`` /
            # ``verdict_recorded_at``）—— 与失败那一行**同一个源**，不会
            # 两处答案。条目自己带这两个字段时以条目为准。
            #
            # 取不到就不显示那一段：旧结论没有这些字段，缺省就是「不知道」。
            meta: Dict[str, Any] = {}
            if isinstance(vid, (str, int)):
                found = vps_index.get(vid)
                if isinstance(found, dict):
                    meta = found
            round_no = vp.get("verdict_round")
            if round_no is None:
                round_no = meta.get("verdict_round")
            recorded_at = vp.get("verdict_recorded_at")
            if not recorded_at:
                recorded_at = meta.get("verdict_recorded_at")
            verdict_tag = _verdict_tag(round_no, recorded_at)
            lines.append(
                f"- `[{vid}]` {vtitle}{layer_tag}{method_tag}{verdict_tag}"
            )
        # 2026-12-28: the finished VPs are FOLDED away — they are the
        # round's history, and history is what the operator scrolls back
        # through.
        panel = _collapsible_panel(
            lines[0],
            [{"tag": "div", "text": {"tag": "lark_md",
                                     "content": "\n".join(lines)}}],
        )
        if panel is not None:
            elements.append(panel)

    failed_vps = progress.get("failed_vps") or []
    vps_list = progress.get("vps") or []
    vps_index_fail = {
        v.get("id"): v
        for v in vps_list
        if isinstance(v, dict) and v.get("id")
    }
    # 2026-11-14: the identity of each failed VP (its id and title) comes
    # from the shared rows, so a surface that shows the same facts (the
    # scheduler page's plan-detail panel) names them the same way. The
    # wording below is unchanged.
    failed_vp_rows = _failed_vp_rows(progress)
    # 2026-12-27: the failed VPs are the evidence of the round — a
    # running one or one that ended (the card says which).  They are
    # NOT shown for a verification that never ran: the payload only
    # carries leftovers from an older round.  At most three rows: the
    # count in the heading says how many there are, and the full list
    # lives in the verification report the card points at.
    if failed_vps and has_record:
        n = len(failed_vps)
        heading = (
            f"**❌ 失败 VP ({n})：**" if n > 1
            else "**❌ 失败 VP：**"
        )
        # 2026-12-28: the failed VPs are FOLDED into a panel — the
        # block that made the verification card a page.
        failed_elements: List[Dict[str, Any]] = [
            {"tag": "div", "text": {"tag": "lark_md", "content": heading}}
        ]
        for entry, row in list(zip(failed_vps, failed_vp_rows))[:MAX_ROWS_FAILED_VPS]:
            fid = row["id"]
            ftitle = _cut(row["title"], MAX_TITLE_CHARS)
            # The method / layer / reason still come from the entry
            # itself (a dict carries them) or from the canonical
            # ``vps_index_fail`` dict built above (a bare id does not).
            if isinstance(entry, dict):
                fmethod = entry.get("method", "")
                flayer = entry.get("layer", "")
                reason = (entry.get("actual_result") or "").strip()
            else:
                # 2026-09-12: the failed_vps list emitted by
                # /api/verification/{id}/progress contains bare id strings
                # (e.g. ``"VP-006"``), not dicts. The previous code unpacked
                # ``fid, ftitle, fmethod, flayer = entry, "", "", ""`` and
                # rendered ``ftitle=""`` — operators saw a blank line per
                # failure and had to dig into verification_report.json to
                # discover WHICH VP failed and WHAT it was testing. Look up
                # the metadata from the canonical ``vps_index_fail`` dict
                # built above so the rendered line includes the title and
                # (when present) the actual_result reason.
                fmeta = vps_index_fail.get(fid, {})
                fmethod = fmeta.get("method", "")
                flayer = fmeta.get("layer", "")
                reason = (fmeta.get("actual_result") or "").strip()
            method_tag = f" `{fmethod}`" if fmethod else ""
            layer_tag = f" · {flayer}" if flayer else ""
            # 2026-12-26: 这一行还要说清「这条失败结论属于哪一轮、是什么
            # 时候判出来的」—— 操作者问的正是「这些是**陈旧**的结论还是
            # **本轮**的结论」。轮次号答不了（同一轮被重启打断时，失败
            # 结论与正在跑的那一批轮次号相同），判定时间才答得了。
            #
            # 取不到就不显示那一段 —— 旧结论没有判定时间，缺省就是「不知道」。
            # 2026-12-27: 后缀由 :func:`_verdict_tag` 给出 —— 下面「最近完成
            # 的 VP」那一行说的是同一种事实，用的是同一个后缀。
            verdict_tag = _verdict_tag(
                row.get("round"), row.get("recorded_at"),
            )
            failed_elements.append(
                {"tag": "div", "text": {"tag": "lark_md",
                    "content": f"🔴 **`{fid}`** · {ftitle}{layer_tag}"
                               f"{method_tag}{verdict_tag}"}}
            )
            if reason:
                # 2026-12-27: the quote is cut to 120 characters.  A
                # 400-character excerpt is a page, and the card is a
                # glance; the full evidence is one click away in the
                # verification report named at the end of the section.
                short_reason = _cut(reason, MAX_REASON_CHARS)
                if len(reason) > MAX_REASON_CHARS:
                    short_reason += " …(详见 verification_report.json)"
                failed_elements.append(
                    {"tag": "div", "text": {"tag": "lark_md",
                        "content": f"> {short_reason}"}}
                )
        failed_elements.append(
            {"tag": "div", "text": {"tag": "lark_md",
                "content": "_完整证据见 plans/<plan_id>/verification_report.json_"}}
        )
        panel = _collapsible_panel(
            heading,
            failed_elements,
        )
        if panel is not None:
            elements.append(panel)

    skipped_vps = progress.get("skipped_vps") or []
    if skipped_vps and has_record:
        vps_index_skip = {
            v.get("id"): v
            for v in (progress.get("vps") or [])
            if isinstance(v, dict) and v.get("id")
        }
        s_lines = ["**⏭ 跳过 VP：**"]
        # 2026-12-27: at most three rows, titles cut, reasons cut.
        for entry in skipped_vps[:MAX_ROWS_SKIPPED_TASKS]:
            if isinstance(entry, dict):
                sid = entry.get("id", "")
                stitle = _cut(entry.get("title", ""), MAX_TITLE_CHARS)
                smethod = entry.get("method", "")
                slayer = entry.get("layer", "")
            else:
                vmeta = vps_index_skip.get(entry, {}) if isinstance(entry, str) else {}
                sid = entry
                stitle = _cut(vmeta.get("title", ""), MAX_TITLE_CHARS)
                smethod = vmeta.get("method", "")
                slayer = vmeta.get("layer", "")
            method_tag = f" `{smethod}`" if smethod else ""
            layer_tag = f" ({slayer})" if slayer else ""
            s_lines.append(f"- `[{sid}]` {stitle}{layer_tag}{method_tag}")
            sreason = ""
            if isinstance(entry, dict):
                sreason = (entry.get("actual_result") or "").strip()
            else:
                sreason = (vps_index_skip.get(sid, {}).get("actual_result") or "").strip()
            if sreason:
                short_sreason = _cut(sreason, MAX_REASON_CHARS)
                if len(sreason) > MAX_REASON_CHARS:
                    short_sreason += " …(详见 verification_report.json)"
                s_lines.append(f"    ↳ {short_sreason}")
        # 2026-12-28: the skipped VPs are FOLDED like every other list.
        panel = _collapsible_panel(
            s_lines[0],
            [{"tag": "div", "text": {"tag": "lark_md",
                                     "content": "\n".join(s_lines)}}],
        )
        if panel is not None:
            elements.append(panel)

    counts = progress.get("counts") or {}
    # 2026-09-11: drop the redundant
    # "📈 总结" line on terminal plans. The progress bar (rendered
    # at the top of the verification section) already shows
    # ✅completed / ❌failed / ⏭skipped counts in the non-zero
    # suffix; the bar's `(done/total)` ratio carries the same
    # information as the "通过 X 失败 Y 跳过 Z 总计 N" text line.
    # Symmetric with execution: the execution task summary bar
    # does not have a matching summary text line either.

    # 2026-12-30: the historical mode does NOT render the guidance.
    # The execution window renders it once, in its own place (see
    # :func:`build_card`) — the recovery path belongs to the PLAN, and
    # a card that says 「🔧 解锁指令」 twice is a card that says it
    # twice.
    if not historical:
        elements.extend(
            _stuck_state_guidance(progress, is_terminal, status)
        )

    return elements


def _stuck_state_guidance(
    progress: Optional[Dict[str, Any]],
    is_terminal: bool,
    status: Optional["PlanStatus"],
) -> List[Dict[str, Any]]:
    """The operator's recovery path for a plan that is stuck.

    2026-12-27: this block used to live at the end of
    :func:`_verification_sections`, which made it a casualty of the
    window split — a plan whose phase is ``failed`` sits in the
    EXECUTION window, and the operator lost the 「🔧 解锁指令」 that
    says how to unstick it.  The recovery path belongs to the PLAN, not
    to the verification window, so it is rendered from the card builder
    whichever window the plan is in.

    Returns ``[]`` when the plan is not stuck.

    # 2026-09-12: when the plan is in a stuck terminal state the operator needs
    # to know WHAT blocked them and WHAT to do next. Without this
    # block the historical verification section just shows the round
    # line + failed VPs — nothing about the recovery path.
    #
    # Two stuck-state patterns we surface:
    #   A. terminal-failure phase after ``verification_status=failed``
    #     — the verification chain has fully terminated and there are
    #      no further auto-iterations. The operator must either
    #      ``POST /api/verification/{id}/reset_rounds`` to retry
    #      a fresh verification cycle (this resets the round **counter**;
    #      the ``max_rounds`` cap is immutable) and re-runs the failed
    #      VPs, or accept the failure and
    #      ``POST /api/plan/{id}/accept_failure`` to close the plan.
    #      Either action unblocks a stuck terminal-failure plan.
    #   B. ``verification_status=loop_stopped`` + ``stop_reason=
    #      max_rounds_reached`` — the loop hit the configured cap
    #      without converging. Operator must call ``reset_rounds``
    #      to hand it a fresh batch of rounds and the next verification
    #      tick will re-trigger round N+1.
    #
    # 2026-09-17 (schema v5): pattern A used to test
    # ``stage == "terminal_failed"`` against the routing column. That
    # value projected from these four phases, so this is the faithful
    # one-column spelling (and it subsumes the old
    # ``current_phase == "failed" and verif_status == "failed"`` clause,
    # which was the half-fix for the same split-brain).
    """
    elements: List[Dict[str, Any]] = []
    if is_terminal and (progress or status is not None):
        current_phase = status.phase if status is not None else ""
        # The verdict comes from the section's own payload first. The
        # body is describing the round it is rendering, and on the
        # wrapper path (``build_progress_card`` with an explicit
        # ``verification_history``) the snapshot deliberately carries no
        # verdict — the header must not see the history, but the body
        # *is* the history. Falling back to the snapshot keeps the
        # notifier path working, where both describe the same read.
        verif_status = (
            (progress or {}).get("verification_status")
            or (status.verification_status if status is not None else "")
            or ""
        ).lower()
        verif_stop = (progress or {}).get("stop_reason") or (
            status.verification_stop_reason if status is not None else None
        )
        # Pattern A: terminal failure (no executor subprocess running)
        is_terminal_failed = current_phase in _TERMINAL_FAILURE_PHASES
        # Pattern B: loop stopped at max_rounds (no auto-iteration)
        is_max_rounds_hit = (
            verif_status == "loop_stopped"
            and verif_stop == "max_rounds_reached"
        )
        if is_terminal_failed or is_max_rounds_hit:
            guidance_lines: List[str] = []
            # 2026-12-28: this block says HOW to unstick the plan.  It
            # used to also narrate the round — the 「📍 当前轮次 round
            # N/M 已结束」 line, the failed-VP list and the queued
            # repair-task ids — and the narration is what pushed the
            # live cards past their budget (one of them carried 150
            # repair ids on one line).  The round is the header's
            # business, the VPs are the round's own business (and a
            # round that is not running shows none of them — see
            # :func:`_verification_sections`), and the task list is
            # the execution window's business.  What stays is what the
            # operator needs to ACT: why it stopped, that it is stuck,
            # and the two commands.
            #
            # 1. Surface ``stop_reason`` so the operator understands the
            #    branch that triggered terminal_failed.
            if verif_stop:
                guidance_lines.append(
                    f"_📎 停止原因：`{verif_stop}`_"
                )
            elif verif_status == "failed":
                guidance_lines.append(
                    "_📎 停止原因：未配置（参考 `/api/verification/{id}/progress`）_"
                )
            if is_terminal_failed:
                guidance_lines.append(
                    "**⛔ 计划已卡在 `terminal_failed`，需要人工介入。**"
                )
            else:
                guidance_lines.append(
                    "**⛔ 验证循环已停止（达到 max_rounds 上限），**"
                    "需要人工介入。"
                )
            # Recovery commands — match the canonical endpoints so
            # operators can copy-paste without guessing the route.  The
            # endpoint carries the meaning, so the trailing clause
            # only repeats it — and the card is a glance.
            guidance_lines.append("**🔧 解锁指令（二选一）：**")
            if is_max_rounds_hit:
                guidance_lines.append(
                    "- 重置轮次并重试：`POST /api/verification/{plan_id}/reset_rounds`"
                    "（轮次计数归 1，下一轮自动重跑）"
                )
            else:
                guidance_lines.append(
                    "- 重跑验证：`POST /api/verification/{plan_id}/reset_rounds`"
                )
            guidance_lines.append(
                "- 接受失败：`POST /api/plan/{plan_id}/accept_failure`"
                "（仅在确认无需继续修复时使用）"
            )
            guidance_lines.append(
                "_完整 endpoint 见 `/api/system/endpoints` 路由表；"
                "或直接告诉我「重跑验证」/「接受失败」我会代你执行。_"
            )
            # 2026-12-28: the guidance is FOLDED like every other detail
            # block — but its HEADER says that a human is needed, so a
            # collapsed card still shouts that the plan is stuck.
            panel = _collapsible_panel(
                "",
                [{"tag": "div", "text": {"tag": "lark_md",
                                         "content": "\n".join(guidance_lines)}}],
                title="🔧 解锁指令（需人工介入）",
            )
            if panel is not None:
                elements.append(panel)

    return elements


def _failed_task_rows(
    execution_progress: Optional[Dict[str, Any]],
) -> List[Dict[str, Any]]:
    """The failed tasks, as structured rows.

    2026-11-14: which tasks failed, why, and how many attempts they
    took used to be decided inside the renderer and folded straight into
    a sentence. A surface that shows the same facts (the scheduler
    page's plan-detail panel) therefore had to re-derive them — and
    re-derive them differently. This is the one place that decides
    both, and the renderer below renders what it says.

    The reason is the task's ``failure_reason``; when there is none the
    task's ``description`` is mined for a context snippet, and when that
    yields nothing the reason is ``未知原因`` — the card's own wording.
    A reason longer than 200 chars is cut here too, so the row and the
    card cannot disagree about how much of it is shown.

    ``attempt`` is how many attempts the task took, ``max_attempts`` the
    executor's retry bound — the two numbers of ``尝试 N/M``.

    A task whose attempt count is not a number is read as a single
    attempt: the count is decoration on the card, and a broken count
    must not cost the operator the failure itself.

    2026-12-27: the rows also carry ``end_ts`` — when the task ended.
    The card prints that time on the line, and the panel draws the same
    clock from the same field.
    """
    rows: List[Dict[str, Any]] = []
    if not isinstance(execution_progress, dict):
        return rows
    tasks_list = execution_progress.get("tasks")
    if not isinstance(tasks_list, list):
        return rows
    # ``max_retries`` is the executor's stop bound (see
    # ``retry_manager.MAX_RETRIES`` and ``config.max_retries``); if the
    # runtime overlay doesn't carry it we still show the count alone.
    # ``retry_manager`` is imported lazily and defensively — ``cards``
    # deliberately keeps the backend import graph out.
    max_attempts = 5
    try:
        from retry_manager import RetryManager as _RM  # type: ignore
        max_attempts = int(getattr(_RM, "MAX_RETRIES", 5))
    except Exception:
        pass
    for t in tasks_list:
        if not isinstance(t, dict):
            continue
        if t.get("status") != "failed":
            continue
        tid = t.get("id", "?")
        # 2026-09-11 plan v9 (Bug 1 fix): for ``db_orphan_terminal``
        # placeholders there is no static ``title`` field on disk —
        # the orphan row in ``plan_tasks`` only carries status +
        # failure_reason. Show the id + reason text instead of a
        # generic "未知任务" so the operator can correlate with
        # ``plan_tasks`` rows directly.
        # 2026-09-14: the endpoint hydrate resolves the REAL title
        # from the plan_tasks row when available — prefer it and only
        # fall back to the DB-only marker when the row genuinely has
        # no title (the previous code unconditionally overwrote the
        # resolved title, which is why operators saw "Task RP-1
        # (DB-only)" even for rows with real titles).
        if t.get("_origin") == DB_ORPHAN_TERMINAL_ORIGIN:
            title = t.get("title") or f"Task {tid} (DB-only)"
        else:
            title = t.get("title") or "未知任务"
        # 2026-12-27: the title in a row is the DISPLAYED title, cut to
        # MAX_TITLE_CHARS — the card and the plan-detail panel must not
        # disagree about how much of it is shown.
        title = _cut(title, MAX_TITLE_CHARS)
        reason = (
            t.get("failure_reason")
            or _extract_failure_context(t.get("description"))
            or "未知原因"
        )
        reason = str(reason)
        # 2026-12-27: the reason is cut to MAX_REASON_CHARS (was 200).
        # The card is a glance — a 200-character reason is a paragraph,
        # and three of them are half a page.  The full reason lives in
        # the plan's own files.
        reason = _cut(reason, MAX_REASON_CHARS)
        # 2026-09-11: surface
        # the per-task attempt count from the runtime overlay
        # so the operator can see "tried N times before giving
        # up" at a glance. ``attempt`` is in
        # ``_RUNTIME_OVERLAY_FIELDS`` (``server.py``) so the
        # progress endpoint already inherits it onto the task
        # dict. ``attempts`` is an alias some callers use — we
        # accept either.
        attempts_used = t.get("attempts") or t.get("attempt") or 1
        try:
            attempt = int(attempts_used)
        except (TypeError, ValueError):
            attempt = 1
        rows.append({
            "id": str(tid),
            "title": str(title),
            "reason": reason,
            "attempt": attempt,
            "max_attempts": max_attempts,
            # 2026-12-27: 这一行什么时候结束的 —— 失败的任务也要看得见
            # 时间，操作者才谈得上「哪一步卡了多久」。旧任务没有这个
            # 字段，缺省就是空字符串（那一行一个字都不变）。
            "end_ts": str(t.get("end_ts") or ""),
        })
    # 2026-12-27: at most MAX_ROWS_FAILED_TASKS rows.  A plan with ten
    # failed tasks is a card that says nothing else; the heading counts
    # them and the plan's own files hold the rest.
    return rows[:MAX_ROWS_FAILED_TASKS]


def _failed_tasks_section(
    execution_progress: Optional[Dict[str, Any]],
) -> List[Dict[str, Any]]:
    """Render the failed-task detail block — the card's own wording.

    2026-11-14: the block used to live inside
    :func:`_execution_sections`. A surface that shows the same facts
    (the scheduler page's plan-detail panel) has to say the same words
    about them, so the wording moved here and the card renders it
    through this helper: one wording, two surfaces, no second phrasing.

    The rows carry the identity, the reason and the attempt count; the
    wording below is unchanged.
    """
    rows = _failed_task_rows(execution_progress)
    if not rows:
        return []
    elements: List[Dict[str, Any]] = [
        {"tag": "hr"},
        {
            "tag": "div",
            "text": {"tag": "lark_md", "content": FAILED_TASKS_HEADING},
        },
    ]
    for row in rows:
        # Only render the ``尝试 N/M`` suffix when the count is
        # > 1 (a single-attempt failure is the common case and
        # doesn't need the suffix noise); when ``attempt`` is
        # missing entirely we still show the failure reason
        # without the suffix.
        if row["attempt"] and row["attempt"] > 1:
            attempt_suffix = (
                f"  (尝试 {row['attempt']}/{row['max_attempts']})"
            )
        else:
            attempt_suffix = ""
        content = f"• `[{row['id']}]` {row['title']}{attempt_suffix}"
        # 2026-12-27: 失败的任务也带结束时间 —— 成功的行有、失败的行没有，
        # 那正是最需要时间的那一行。旧数据没有 ``end_ts`` 时不加任何东西。
        clock = _task_clock(row.get("end_ts"))
        if clock:
            content += f" · {clock}"
        content += f"\n  └─ {row['reason']}"
        elements.append(
            {"tag": "div", "text": {"tag": "lark_md", "content": content}}
        )
    return elements


def _pending_tasks_block(
    tasks_list: List[Any],
) -> Optional[Dict[str, Any]]:
    """The waiting tasks — the block, its rows and its heading.

    2026-12-25: which tasks are waiting, how many of them there are
    and what each of them is called used to be decided inside
    :func:`_execution_sections` and folded straight into a sentence.
    A surface that shows the same facts (the scheduler page's plan
    detail panel) therefore had to re-derive them — and re-derive them
    differently.  This is the one place that decides both, and the
    card renders what it says.

    The block is what the card renders: a separator, a heading and one
    line per task.  ``title`` is the heading without the card's
    markdown markers, ``items`` are the tasks the block shows, and
    ``elements`` are the card's own elements.

    A task without an ``id`` is skipped: it cannot be named.  A task
    without a ``title`` keeps its place with an empty title — the card
    falls back to the id alone, and the section must never be silently
    dropped.  The title in a row is the **displayed** title (truncated
    the way the card truncates it), so the two surfaces cannot disagree
    about how much of it is shown.
    """
    pending_tasks = [
        t for t in tasks_list
        if isinstance(t, dict)
        and t.get("status") == "pending"
        and t.get("id")
    ]
    if not pending_tasks:
        return None
    pending_sorted = pending_tasks[:MAX_ROWS_PENDING_TASKS]
    more_n = len(pending_tasks) - len(pending_sorted)
    if len(pending_sorted) == 1:
        heading = "等待中的任务："
    else:
        heading = f"等待中的任务 ({len(pending_tasks)})："
    lines = [f"📋 **{heading}**"]
    items: List[Dict[str, Any]] = []
    for t in pending_sorted:
        tid = t.get("id", "")
        # 2026-12-27: the title is cut to MAX_TITLE_CHARS (was 80).
        title = _cut((t.get("title") or "").strip(), MAX_TITLE_CHARS)
        if title:
            lines.append(f"- `[{tid}]` {title}")
        else:
            # Orphan RP-* / db-only tasks without a title —
            # always show the id so the section is never empty.
            lines.append(f"- `{tid}`")
        items.append({"id": str(tid), "title": title})
    if more_n > 0:
        lines.append(f"- 等 {more_n} 个…")
    elements: List[Dict[str, Any]] = [
        {"tag": "hr"},
        {
            "tag": "div",
            "text": {"tag": "lark_md", "content": "\n".join(lines)},
        },
    ]
    return {
        "title": f"📋 {heading}",
        # 2026-12-28: the heading line, so the card can FOLD this block
        # into a panel without repeating the heading inside it.
        "heading": lines[0],
        "items": items,
        "elements": elements,
    }


def _recent_completed_tasks_block(
    tasks_list: List[Any],
) -> Optional[Dict[str, Any]]:
    """The recently finished tasks — the block, its rows and its heading.

    2026-12-25: the same move as :func:`_pending_tasks_block` — the
    selection of "what finished lately" and the wording of it live in
    one place, and the card and the plan-detail panel render it.

    The filter is the card's: a task that carries an ``end_ts`` and is
    **not** running.  An in-progress task has its own section, so it is
    kept out of this one even when the runtime overlay stamps an
    ``end_ts`` on it — the operator never sees the same task twice in
    two sections.

    The rows carry the outcome as well as the task: ``status`` is what
    the task's row says, and ``icon`` is the mark the card puts in
    front of it.  The mark is decided here, so the panel does not carry
    a second table of its own.

    2026-12-27: the rows also carry ``end_ts`` — when the task ended.
    The card prints that time on the line, and the panel draws the same
    clock from the same field, so the two surfaces cannot disagree about
    when a task finished.
    """
    done_tasks = [
        t for t in tasks_list
        if isinstance(t, dict)
        and t.get("end_ts")
        # 2026-09-11 (clarity): exclude
        # ``in_progress`` tasks from "最近完成活动" because they
        # already appear in their own dedicated section above.
        # Defensive: even if the runtime overlay ever sets ``end_ts``
        # on an in_progress task, we keep it out of the completed
        # list so the operator never sees the same task twice in
        # different sections.
        and t.get("status") != "in_progress"
    ]
    done_tasks.sort(key=lambda t: t.get("end_ts") or "", reverse=True)
    # 2026-12-27: at most three rows (was five).  The card is a glance;
    # the whole activity list lives in the plan's own files.
    done_tasks = done_tasks[:MAX_ROWS_RECENT_ACTIVITY][::-1]
    if not done_tasks:
        return None
    # 2026-09-11 plan v10: renamed to "最近完成活动" so the label
    # accurately reflects the filter (in_progress tasks are
    # surfaced in their own "🔄 当前任务" section above).
    lines = ["📜 **最近完成活动：**"]
    items: List[Dict[str, Any]] = []
    for t in done_tasks:
        status = t.get("status") or "?"
        status_emoji = {
            "completed": "✅", "failed": "❌",
            "skipped": "⏭",
        }.get(status, "•")
        # 2026-12-27: the title is cut to MAX_TITLE_CHARS (was unbounded).
        title = _cut(t.get("title", ""), MAX_TITLE_CHARS)
        # 2026-12-27: 这一行什么时候结束的。成功的任务与失败的任务都在
        # 同一段里，两行的时间一比就知道「效率」问题出在哪一步。
        end_ts = str(t.get("end_ts") or "")
        clock = _task_clock(end_ts)
        clock_tag = f" · {clock}" if clock else ""
        lines.append(
            f"- {status_emoji} `[{t.get('id', '')}]` {title}{clock_tag}"
        )
        items.append({
            "id": str(t.get("id", "")),
            "title": str(title),
            "status": str(status),
            "icon": status_emoji,
            "end_ts": end_ts,
        })
    elements: List[Dict[str, Any]] = [
        {"tag": "hr"},
        {
            "tag": "div",
            "text": {"tag": "lark_md", "content": "\n".join(lines)},
        },
    ]
    return {
        "title": "📜 最近完成活动：",
        # 2026-12-28: the heading line, so the card can FOLD this block
        # into a panel without repeating the heading inside it.
        "heading": lines[0],
        "items": items,
        "elements": elements,
    }


def _skipped_tasks_block(
    tasks_info: Dict[str, Any],
    tasks_list: List[Any],
) -> Optional[Dict[str, Any]]:
    """The skipped tasks — the block, its rows and its heading.

    2026-12-25: the same move as :func:`_pending_tasks_block`.  The
    count of skipped tasks is what the card's own summary reports, so
    the block appears when the summary says there are skipped tasks
    **and** the task rows name them — the card's rule, kept.

    A skipped task without a title is named "未知任务" — the card's own
    wording, and the row carries the same words.

    2026-12-27: the rows also carry ``end_ts`` — when the task was
    skipped.  The card prints that time on the line, and the panel
    draws the same clock from the same field.
    """
    skipped = tasks_info.get("skipped", 0) or 0
    if skipped <= 0:
        return None
    skipped_tasks = [
        t for t in tasks_list
        if isinstance(t, dict) and t.get("status") == "skipped"
    ]
    if not skipped_tasks:
        return None
    elements: List[Dict[str, Any]] = [
        {"tag": "hr"},
        {
            "tag": "div",
            "text": {"tag": "lark_md", "content": SKIPPED_TASKS_HEADING},
        },
    ]
    items: List[Dict[str, Any]] = []
    # 2026-12-27: at most three rows, title cut to MAX_TITLE_CHARS.
    for t in skipped_tasks[:MAX_ROWS_SKIPPED_TASKS]:
        tid = t.get("id", "?")
        title = t.get("title") or "未知任务"
        display_title = _cut(title, MAX_TITLE_CHARS)
        # 2026-12-27: 跳过的任务也带结束时间 —— 跳过的原因值得看，它
        # 是什么时候被跳过的同样值得看。
        end_ts = str(t.get("end_ts") or "")
        clock = _task_clock(end_ts)
        clock_tag = f" · {clock}" if clock else ""
        elements.append(
            {"tag": "div", "text": {"tag": "lark_md",
                                    "content": f"• `[{tid}]` {display_title}{clock_tag}"}}
        )
        items.append({
            "id": str(tid), "title": str(display_title), "end_ts": end_ts,
        })
    return {
        "title": "⏭ 跳过的任务：",
        # 2026-12-28: the heading line, so the card can FOLD this block
        # into a panel without repeating the heading inside it.
        "heading": SKIPPED_TASKS_HEADING,
        "items": items,
        "elements": elements,
    }


def _execution_sections(
    tasks_info: Dict[str, Any],
    execution_progress: Optional[Dict[str, Any]],
    activity: Optional[Dict[str, Any]] = None,
    tasks_view: Optional[Any] = None,
) -> List[Dict[str, Any]]:
    """Render the execution sub-sections (under the 📋 task area).

    Includes: 📋 task summary bar, 🔄 in-progress tasks, 📜 recent
    activity, ❌ failed-task detail + 🚧 blocked tasks, ⏭ skipped
    tasks. Each section self-skips when its data is empty/absent.
    Returns ``[]`` for plans with no tasks (e.g. smoke-test / empty).

    2026-09-11: the in-progress filter previously required ``t.get("title")`` to be
    truthy. For RP-* tasks injected by
    ``tools/bootstrap_repair_tasks.py`` the runtime overlay sometimes
    carries only ``status`` / ``failure_reason`` (no ``title`` field),
    so the entire in-progress section was skipped — operators saw
    "任务执行状态 —————— 最近完成活动" with two parallel ``<hr>`` lines
    and no clue which tasks were actually running. Filter now matches
    on ``status == "in_progress"`` alone; the per-task renderer falls
    back to a bare id line when ``title`` is empty so the section is
    never silently dropped.
    """
    elements: List[Dict[str, Any]] = []
    elements.extend(_task_summary_section(tasks_info, tasks_view))
    if not execution_progress:
        return elements

    tasks_list = execution_progress.get("tasks", []) or []
    in_progress_tasks = [
        t for t in tasks_list
        if isinstance(t, dict)
        and t.get("status") == "in_progress"
    ]
    if in_progress_tasks:
        # 2026-09-11 (clarity): the ``_task_summary_section`` helper
        # above already appends a
        # trailing ``<hr>`` after the 任务执行状态 bar, so we do
        # NOT add another ``<hr>`` here — the previous code did and
        # the operator saw "任务执行状态 ——————— 当前任务" with two
        # parallel separators which looked like a duplicate.
        # How many are running is the shared view's number — the same
        # one the page shows.  The rows below are the detail; the
        # heading must not claim a different count than the snapshot
        # says.
        running_count = (
            int(getattr(tasks_view, "running", 0) or 0)
            if tasks_view is not None else len(in_progress_tasks)
        )
        if len(in_progress_tasks) == 1 and running_count <= 1:
            heading = "🔄 **当前任务：**"
        else:
            heading = f"🔄 **当前并行任务 ({running_count})：**"
        lines = [heading]
        for t in in_progress_tasks:
            tid = t.get("id", "")
            # 2026-09-11 plan v14: render the title when present, fall
            # back to the id only when missing (orphan RP-* / db-only
            # tasks). Without the fallback the entire section was
            # silently dropped (filter required truthy title).
            # 2026-12-27: the cut is MAX_TITLE_CHARS (was 80).
            title = _cut((t.get("title") or "").strip(), MAX_TITLE_CHARS)
            if title:
                line = f"- `[{tid}]` {title}"
            else:
                line = f"- `{tid}`"
            if t.get("attempts"):
                line += f"　(尝试 {t.get('attempts')}/5)"
            lines.append(line)
        # 2026-12-28: the running tasks are FOLDED away.  The status
        # line above the card already names the task that is running,
        # so the list behind it is detail — detail the operator opens
        # when they want it, not detail they scroll past every push.
        panel = _collapsible_panel(
            heading,
            [{"tag": "div", "text": {"tag": "lark_md", "content": "\n".join(lines)}}],
        )
        if panel is not None:
            elements.append(panel)
    else:
        # No task row is in_progress. Say what the executor IS doing, so
        # this block is never simply absent while the plan is running.
        # The gap it covers is not a rendering nicety: the refiner holds
        # the executor for minutes at a time, and during every one of
        # those windows this block used to show a progress bar, a
        # "最近完成活动" list, and no indication that anything was
        # happening.
        #
        # 2026-12-28: this one line STAYS OPEN.  It is not a list, it
        # is the answer to "is anything happening at all", and it is
        # the only thing on the card when the executor holds the plan.
        _activity_text = _activity_line(activity)
        if _activity_text:
            elements.append(
                {"tag": "div", "text": {"tag": "lark_md",
                                        "content": f"🔄 **当前任务：**\n- {_activity_text}"}}
            )

    # 2026-09-12 plan v14 follow-up: surface the pending tasks so
    # operators can see which tasks the executor SHOULD be picking up
    # next. Repair tasks could sit at pending because the executor
    # subprocess never spawned (v13/v14 race); without this section
    # you have to inspect plan_tasks by hand to know
    # what's waiting. Limit to top 5 to keep the layout compact.
    #
    # 2026-12-25: the selection and the wording moved into
    # ``_pending_tasks_block`` — the plan-detail panel renders the
    # same block, so the two surfaces cannot disagree about which
    # tasks are waiting.
    #
    # 2026-12-28: the block is FOLDED into a panel.  The plan-detail
    # panel still renders the very same block, unfolded — the fold is
    # the card's own business.
    pending_block = _pending_tasks_block(tasks_list)
    if pending_block is not None:
        panel = _collapsible_panel(
            pending_block["heading"],
            pending_block["elements"],
        )
        if panel is not None:
            elements.append(panel)

    # 2026-12-25: the same move — the recently finished tasks are
    # chosen and worded in ``_recent_completed_tasks_block``, and the
    # plan-detail panel renders the same block.
    recent_block = _recent_completed_tasks_block(tasks_list)
    if recent_block is not None:
        panel = _collapsible_panel(
            recent_block["heading"],
            recent_block["elements"],
        )
        if panel is not None:
            elements.append(panel)

    failed_n = tasks_info.get("failed", 0) or 0
    if failed_n > 0:
        # 2026-11-14: the wording lives in one builder now — the one
        # the plan-detail panel renders too.
        # 2026-12-28: the failure detail is FOLDED — it is the block
        # that made the card a page.
        panel = _collapsible_panel(
            FAILED_TASKS_HEADING,
            _failed_tasks_section(execution_progress),
        )
        if panel is not None:
            elements.append(panel)
        panel = _collapsible_panel(
            BLOCKED_TASKS_HEADING,
            _blocked_tasks_section(execution_progress),
        )
        if panel is not None:
            elements.append(panel)

    # 2026-12-25: the same move — the skipped tasks are chosen and
    # worded in ``_skipped_tasks_block``.
    # 2026-12-28: the block is FOLDED like every other detail list.
    skipped_block = _skipped_tasks_block(tasks_info, tasks_list)
    if skipped_block is not None:
        panel = _collapsible_panel(
            skipped_block["heading"],
            skipped_block["elements"],
        )
        if panel is not None:
            elements.append(panel)

    return elements


def build_card(
    plan_id: str,
    plan_status: PlanStatus,
    summary: Optional[Dict[str, Any]] = None,
    execution_progress: Optional[Dict[str, Any]] = None,
    verification_progress: Optional[Dict[str, Any]] = None,
    *,
    verification_body_only: Optional[Dict[str, Any]] = None,
    now: Optional[float] = None,
    verification_in_flight: Optional[bool] = None,
    window: Optional[str] = None,
) -> Dict[str, Any]:
    """Build the single, complete Feishu card for a plan.

    2026-09-11 (single-card design): the card
    pushed to Feishu is ALWAYS a full overwrite of the message, so
    this builder renders the COMPLETE card from the data snapshot,
    not "one of two" card types. Each section self-skips when its
    data is empty — execution sections need ``execution_progress``;
    verification sections need ``verification_progress``.

    Arguments:
      * ``plan_status``: the plan snapshot (``plan_status.PlanStatus``).
        **The header is a pure function of this**, and of nothing else —
        2026-09-23: it used to be re-derived from whatever mix of
        ``summary`` / ``verification_progress`` / overrides the caller
        happened to pass, which is how the header came to describe a
        plan that did not exist. Everything the verdict needs (phase,
        verdict, round, real liveness) is on the snapshot.
      * ``summary``: ``/api/plan/{id}/summary`` payload, for the body's
        task counts.
      * ``execution_progress``: ``/api/execution/{id}/progress`` payload,
        or None for plans that never started execution.
      * ``verification_progress``: ``/api/verification/{id}/progress``,
        or None for plans that never ran verification.
      * ``verification_body_only`` (2026-09-11 plan v14): renders a
        verification section in the body WITHOUT contaminating the
        header resolver. Use this when the plan's execution is
        terminal (e.g. completed / failed / paused) but the operator
        still wants to see the historical verification record in the
        body. If both ``verification_progress`` and
        ``verification_body_only`` are provided, the live one wins
        (header gets the live status, body shows live data too).
      * ``now``: the moment the card renders at, in epoch seconds.  It
        is the clock the plan's runtime is measured against, and it is
        an argument on purpose: two renderings of the same snapshot
        must report the same duration.
      * ``verification_in_flight`` (2026-12-27): whether a verification
        round is running RIGHT NOW.  ``True`` / ``False`` is the
        server's liveness record, and it decides whether the card shows
        the sections that present a round as live.  ``None`` means the
        caller holds no such record, and the verification payload's own
        status answers it then.
      * ``window`` (2026-12-27): which window the CALLER asked for —
        ``"verification"`` or ``"execution"``.  It is the answer for a
        caller that holds no phase at all (the two legacy shims know
        which card they were asked for); a phase that IS known always
        decides on its own.

    2026-12-30: the card grew a SECOND window's context.  The window
    still decides which half is the card's SUBJECT, but the other
    half is no longer hidden: the verification window carries the
    execution side (the task bar, the recently finished tasks, the
    failed ones) and the execution window carries the last
    verification round's verdict under one 「🔍 上一次验证」 heading.
    Both are rendered by the SAME builders with the SAME wording and
    the SAME caps — the card shows the other half, not a second
    phrasing of it.

    Returns a Feishu card dict (the notifier wraps it in
    ``interactive`` message type). Pure function — no I/O.
    """
    # 2026-09-17: superseded DB-only rows are not part of the plan's work
    # (the dispatcher never schedules them) — see
    # ``drop_terminal_db_orphans``. Normalising here means every section
    # below — the progress bar, the waiting / in-flight / blocked / failed
    # lists and "最近完成活动" — agrees on the same task set.
    summary, execution_progress = drop_terminal_db_orphans(
        summary, execution_progress,
    )

    tasks_info = (summary or {}).get("tasks") or dict(plan_status.tasks)

    # One snapshot, one view.  The card renders the shared
    # ``ProgressView`` — the object the API hands out — so the phase
    # wording, the counts, the verification round and the duration on
    # the card are the very strings every other surface shows.  The
    # card no longer translates the snapshot a second time.
    progress_view = build_progress_view(
        plan_status,
        {
            "counts": tasks_info,
            "started_at": (execution_progress or {}).get("started_at"),
        },
        now=time.time() if now is None else now,
    )

    # Header — one decision, from one snapshot. The body-only history
    # still must not leak into it (2026-09-11 plan v14: a plan with
    # phase=completed AND verification_status=passed should read
    # "✅ 已完成", not "✅ 验证通过"), but that is now structural rather
    # than a caller convention: the header only ever sees ``plan_status``.
    #
    # 2026-09-27: it also sees the SAME ``tasks_info`` the body uses.
    # It used to read ``status.tasks`` — a second source — which is how
    # a single card reported two different totals.
    body_only = verification_body_only
    v_status = (plan_status.verification_status or "").lower()
    v_round = plan_status.verification_round
    v_max_rounds = plan_status.verification_max_rounds
    v_stop_reason = plan_status.verification_stop_reason

    header = _resolve_header(plan_status, tasks_info)

    is_terminal = v_status in _VERIFICATION_TERMINAL_STATUSES

    # 2026-09-17 (schema v5): this used to resolve TWO values —
    # ``unified_stage`` (routing) and ``unified_exec_phase``
    # (execution) — because the notifier fed a routing ``stage`` and a
    # plan-state ``current_phase`` in from separate summary fields that
    # could disagree. There is one workflow-state value now.
    unified_phase = plan_status.phase or None

    # Body — unified "where am I" banner first, then the execution
    # sections, then the verification sections.
    #
    # 2026-09-13: the v5 builder
    # merge (``805aaa1``) replaced the two standalone card builders
    # with this unified one, but deleted the old bodies WITHOUT
    # carrying their ``_unified_phase_section`` call over. The
    # "📍 当前状态" line therefore vanished from every card while the
    # helper and its 19 regression tests stayed behind — the two
    # still pass in isolation (they call the helper directly) and
    # only the card-level tests noticed. Restoring the call is what
    # makes the unified-status contract hold again: execution and
    # verification are separate *processes* but a single *status*, so
    # the card states it once. Per
    # ``test_unified_header_is_first_element_in_both_cards`` it MUST
    # be the first body element.
    # Derive the currently-running task (id + title) so the unified
    # line can name it instead of the bare "正在跑 tasks" label
    # (2026-09-14). First in_progress row wins.
    _current_task: Optional[Tuple[str, str]] = None
    for _t in ((execution_progress or {}).get("tasks") or []):
        if (
            isinstance(_t, dict)
            and _t.get("status") == "in_progress"
            and _t.get("id")
        ):
            _current_task = (str(_t["id"]), (_t.get("title") or "").strip())
            break
    # Fallback for the windows with no task row: what the executor is
    # doing instead. Sourced from the snapshot first, then the progress
    # payload — the snapshot is authoritative (it is the same read the
    # header came from), the payload is the path a caller that built its
    # own snapshot takes.
    _activity: Optional[Dict[str, Any]] = plan_status.current_activity
    if not isinstance(_activity, dict):
        _cand = (execution_progress or {}).get("current_activity")
        _activity = _cand if isinstance(_cand, dict) else None
    # Same for the verification window: name the VP being verified
    # (2026-09-14). The payload's current_vp
    # carries id + title + started_at once the progress endpoint has
    # a live VP in flight.
    #
    # Both sources are consulted because they answer different routes:
    # ``verification_progress`` on the verification card, and
    # ``body_only`` on the progress card — where the notifier passes the
    # live verification payload through as a body-only section so the
    # round history stays visible during an execution phase. Reading
    # only the first made the second route unable to name a VP at all.
    _current_vp: Optional[Dict[str, Any]] = None
    for _src in (verification_progress, body_only):
        _vp_candidate = (_src or {}).get("current_vp")
        if isinstance(_vp_candidate, dict) and _vp_candidate.get("id"):
            _current_vp = _vp_candidate
            break
    # ...and when no VP is in flight, the round's sub-step. Read from
    # the LIVE progress payload, then from the body-only history — the
    # body-only path is the one that used to be unable to name anything
    # at all, because the notifier's synthesis of that dict dropped
    # ``current_vp`` on the floor.
    _v_activity: Optional[str] = None
    for _src in (verification_progress, body_only):
        if not isinstance(_src, dict):
            continue
        _v_activity = _activity_label_text(_src.get("activity")) or None
        if _v_activity:
            break

    elements: List[Dict[str, Any]] = []
    # 2026-12-29: the status line is kept apart from the rest of the
    # body because it becomes the WHOLE-CARD panel's header (see
    # ``_fold_whole_card``).  It is the one line that answers "where am
    # I", so it is the thing the operator sees while the card is
    # folded.
    status_elements = _unified_phase_section(
        unified_phase,
        verification_status=v_status,
        verification_round=v_round,
        verification_max_rounds=v_max_rounds,
        verification_stop_reason=v_stop_reason,
        current_task=_current_task,
        current_vp=_current_vp,
        current_activity=_activity,
        verification_activity=_v_activity,
        progress_view=progress_view,
        # 2026-12-27: the line under the header carries the NUANCE of a
        # terminal phase (why the plan stopped), so it needs the same
        # counts the header read.
        tasks_info=tasks_info,
        execution_in_flight=bool(plan_status.execution_in_flight),
        # 2027-01-01: the same snapshot fact, read the same way: it is
        # what tells the line apart from the PREVIOUS round's verdict
        # in the preflight window (see ``_unified_phase_section``).
        verification_in_flight=bool(plan_status.verification_in_flight),
    )
    elements.extend(status_elements)
    # Separator only when the banner actually rendered — a brand-new
    # plan with no state row yet has no stage, and a dangling ``<hr>``
    # would read as a rendering bug.
    if elements:
        elements.append({"tag": "hr"})

    # Pick the body section's source: live verification_progress wins,
    # fall back to verification_body_only (historical record that
    # must NOT contaminate the header).
    body_verif_progress = verification_progress if verification_progress else body_only
    body_is_terminal = (
        v_status if verification_progress else (
            (body_only.get("verification_status") or "").lower()
            if body_only else ""
        )
    ) in _VERIFICATION_TERMINAL_STATUSES

    # 2026-12-27: ONE window per card — the HALF the header names.
    #
    # The card used to render the execution sections AND the
    # verification sections, side by side, with a progress bar for each
    # and a 「🔍 verification 状态」 heading to tell them apart.  That
    # is what made the worst card 63 lines long, and it is what let the
    # two halves disagree: the header named one window, the body
    # carried the other one's lists.
    #
    # The phase decides the window (:func:`_card_window`), so the body
    # always shows the half that matches the header.  A verification
    # card carries the VP progress bar and the verification lists; an
    # execution card carries the task progress bar and the task lists.
    #
    # 2026-12-30: the window still decides WHICH half is the card's
    # subject, but the OTHER half is no longer hidden.  Each window now
    # carries the other half's RESULT as context — the verification
    # window carries the execution side (what ran, what was finished,
    # what failed), the execution window carries the last round's
    # verdict (「🔍 上一次验证」).  The requirement is symmetrical: while
    # a round verifies, the card must also say which tasks are done,
    # which failed and which are running; while the executor works,
    # the card must say what the last round concluded.  The context
    # half is added by the SAME builders, with the SAME wording and
    # the SAME caps — a second phrasing is a second truth.
    #
    # A plan in the verification window with no verification payload at
    # all falls back to the execution window — a card that shows
    # nothing but a status line is not a card.
    window = _card_window(
        unified_phase, v_status, fallback=(window or "execution")
    )
    if window == "verification" and not body_verif_progress:
        window = "execution"

    if window == "verification":
        # 2026-12-27: whether a verification round is running RIGHT NOW
        # is the server's liveness record when the caller has one.  A
        # plan whose verification is not in flight must not show the
        # sections that present a round as live (the VP being verified,
        # the parallel VPs, the recently finished VPs, the failed VPs).
        # ``None`` means the caller holds no liveness record — the
        # payload's own status answers it then.
        v_live = (
            _verification_round_live(body_verif_progress)
            if verification_in_flight is None
            else bool(verification_in_flight)
        )
        elements.extend(
            _verification_sections(
                body_verif_progress,
                body_is_terminal,
                plan_status,
                verification_in_flight=v_live,
            )
        )
        # 2026-12-30: the verification window ALSO carries the
        # execution side.  The card in the verification window used to
        # say nothing about the tasks that ran before it, so the
        # operator could not judge the execution state from it.  The
        # SAME builders, the SAME wording, the SAME caps and the SAME
        # folds are reused here; nothing about the execution half is
        # re-spelled for this window.
        #
        # The half is added only when there IS execution data: the
        # task bar is a count bar, and a bar with nothing behind it
        # (``execution_progress`` without a single task row) says
        # "0/0" about work the card knows nothing about.  The legacy
        # phase-less ``build_verification_card`` path passes
        # ``{"tasks": []}`` and therefore keeps its verification-only
        # shape.
        if (execution_progress or {}).get("tasks"):
            elements.extend(
                _execution_sections(
                    tasks_info,
                    execution_progress,
                    activity=_activity,
                    tasks_view=progress_view.tasks,
                )
            )
    else:
        elements.extend(
            _execution_sections(
                tasks_info,
                execution_progress,
                activity=_activity,
                tasks_view=progress_view.tasks,
            )
        )
        # 2026-12-30: the execution window ALSO carries the last
        # verification round's verdict — the execution window's
        # context.  A plan that is executing used to hide the
        # verification record entirely, so nobody could tell what the
        # last round concluded while the executor worked on the next
        # thing.
        #
        # The summary is written by :func:`_verification_sections` in
        # its HISTORICAL mode: the round's evidence (the finished /
        # failed / skipped VPs) is shown, every LIVE-only block is
        # off — the round is not running, so nothing may say it is —
        # and the block is folded away under ONE new heading.
        verif_summary = _verification_sections(
            body_verif_progress,
            body_is_terminal,
            plan_status,
            verification_in_flight=False,
            historical_evidence=True,
        )
        if verif_summary:
            panel = _collapsible_panel(
                LAST_VERIFICATION_HEADING,
                verif_summary,
            )
            if panel is not None:
                elements.append(panel)
        # 2026-12-27: the recovery path is rendered in the execution
        # window too.  It says how to unstick a plan, and a plan whose
        # phase is ``failed`` is in the execution window — leaving the
        # guidance inside the verification sections would have taken it
        # away from exactly the plans that need it.
        elements.extend(
            _stuck_state_guidance(
                body_verif_progress, body_is_terminal, plan_status,
            )
        )

    elements.append({"tag": "hr"})
    # 2026-12-28: the ``note`` component is GONE in Card JSON 2.0.  The
    # docs' own replacement is "a regular text component with notation
    # font size, grey font color" — so the footer's words are unchanged
    # and only its component is new.
    elements.append(
        {
            "tag": "div",
            "text": {
                "tag": "plain_text",
                "content": f"🕐 刷新于 {_format_now()}",
                "text_size": "notation",
                "text_color": "grey",
            },
        }
    )

    card: Dict[str, Any] = {
        # 2026-12-28: Card JSON 2.0.  The body lives under
        # ``body.elements``, and the ``schema`` says so explicitly.
        "schema": CARD_SCHEMA_VERSION,
        "config": {"wide_screen_mode": True},
        "header": {
            "title": {"tag": "plain_text", "content": header["title"]},
            "template": header["color"],
        },
        # 2026-12-29: the WHOLE card folds.  The body is ONE panel:
        # its header is the status line (with the fold arrow), and
        # everything else — the progress bar, the detail panels, the
        # footer — lives inside it.
        "body": {"elements": _fold_whole_card(elements, status_elements)},
    }
    # The heartbeat marker is OURS, not Feishu's: Card JSON 2.0 errors on
    # a property it does not know, so it must never reach the API.  It
    # stays on the dict for the fingerprint (which strips it) and is
    # dropped by :func:`card_payload`.
    card["_heartbeat"] = f"heartbeat:{_format_now()}"
    return card


def card_payload(card: Dict[str, Any]) -> Dict[str, Any]:
    """The card as the Card JSON 2.0 object Feishu accepts.

    Card JSON 2.0 **rejects** a property it does not know ("In JSON 2.0
    version, passing unsupported properties will result in an error";
    1.0 ignored them).  The card dict carries private keys of ours — the
    ``_heartbeat`` marker — so the payload is built from the four
    top-level keys a 2.0 card may carry.
    """
    return {
        key: value
        for key, value in (card or {}).items()
        if key in CARD_TOP_LEVEL_KEYS
    }


#: The colour a retired card is drawn in.  ``grey`` is the one Feishu
#: template that says "this is over" without saying "this failed": a
#: retired card is not an error, it is a card from a run that has been
#: replaced.
RETIRED_CARD_TEMPLATE = "grey"

#: The line the retired card's body carries.  It says two things an
#: operator needs: that this card is not being updated any more, and
#: where the live card is.
RETIRED_CARD_NOTE = (
    "这张卡片属于上一轮运行，已停止更新；"
    "最新状态以本会话最新的那张卡片为准。"
)


def build_retired_card(plan_id: str) -> Dict[str, Any]:
    """The card a plan's OLD card is patched into when a new run starts.

    2027-01-01: every time a plan was started again the notifier sent a
    NEW card and left the OLD one in the chat, frozen on whatever frame
    it happened to be on — most often a blue 「🔧 修复执行中」, which
    reads as "this plan is running" long after it stopped.  With 51
    cards for one plan, the operator had no way to tell which card was
    the live one.

    So the old card is **retired**: patched into a card that says
    plainly that it belongs to an earlier run and is no longer updated.
    It is grey — not red: nothing went wrong, the card is simply old.

    The card is a minimal, legal Card JSON 2.0 card: a header with the
    retired title and the ``grey`` template, and one body line.  It is
    built here rather than in the notifier so that the one-shot
    backfill (``backend.notifications.card_retirement``) retires a card
    into **exactly** the same thing the live path does.

    Returns the card dict (the caller wraps it with
    :func:`card_payload` before it goes to the API).
    """
    return {
        "schema": CARD_SCHEMA_VERSION,
        "config": {"wide_screen_mode": True},
        "header": {
            "title": {
                "tag": "plain_text",
                "content": f"🗄 旧卡片 · {plan_id}（已被新卡片取代）",
            },
            "template": RETIRED_CARD_TEMPLATE,
        },
        "body": {
            "elements": [
                {
                    "tag": "div",
                    "text": {
                        "tag": "plain_text",
                        "content": RETIRED_CARD_NOTE,
                        "text_size": "notation",
                        "text_color": "grey",
                    },
                },
            ],
        },
    }


# ---------------------------------------------------------------------------
# Backwards-compatible thin wrappers
# ---------------------------------------------------------------------------
#
# 2026-09-11 plan v5: ``build_progress_card`` and
# ``build_verification_card`` are kept as thin shims so existing
# test files (which call them directly) keep working without import
# changes. The notifier (``feishu_notifier._rebuild_card``) calls
# ``build_card`` directly. Future cleanup may remove these shims.


def _status_from_summary(
    plan_id: str,
    summary: Optional[Dict[str, Any]],
    *,
    max_rounds_override: Optional[int] = None,
    stop_reason_override: Optional[str] = None,
) -> "PlanStatus":
    """A **degraded** ``PlanStatus`` built from a summary payload.

    Compatibility path for the two ``build_*_card`` shims below and the
    tests written against them — callers that only hold the JSON the
    legacy endpoints returned. The production notifier passes a real
    ``PlanStatus`` assembled server-side by ``GET /api/plan/{id}/status``.

    Degraded in exactly one respect: ``execution_in_flight`` is **not
    knowable** out here (it reads a per-process record), so it defaults
    to ``False``. That is the safe direction — a header may then fall
    back to "执行中断" / "暂停" where a live round would have read
    "修复执行中", never the reverse (claiming work is running when it is
    not). See :mod:`plan_status` for why the flag cannot be guessed from
    a payload.
    """
    from plan_status import PlanStatus

    state = (summary or {}).get("state") or {}
    verif = state.get("verification") or {}
    max_rounds = (
        max_rounds_override
        if max_rounds_override is not None
        else verif.get("max_rounds")
    )
    stop_reason = (
        stop_reason_override
        if stop_reason_override is not None
        else verif.get("stop_reason")
    )
    try:
        round_n = int(verif.get("round") or 0)
    except (TypeError, ValueError):
        round_n = 0
    try:
        max_n = int(max_rounds or 0)
    except (TypeError, ValueError):
        max_n = 0
    return PlanStatus(
        plan_id=plan_id,
        phase=state.get("current_phase") or "",
        verification_status=verif.get("status") or "",
        verification_round=round_n,
        verification_max_rounds=max_n,
        verification_stop_reason=stop_reason,
        execution_in_flight=False,
        verification_in_flight=False,
        # 2026-11-30: the summary carries the plan's phase ledger
        # (``state.completed_phases``), so even this degraded path can
        # tell a plan the finishing stage closed from one it did not.
        post_processing_seen=_saw_post_processing(
            state.get("completed_phases")
        ),
        tasks=dict((summary or {}).get("tasks") or {}),
    )


def build_progress_card(
    plan_id: str,
    summary: Dict[str, Any],
    progress: Optional[Dict[str, Any]] = None,
    verification_history: Optional[Dict[str, Any]] = None,
    plan_status: Optional["PlanStatus"] = None,
    *,
    now: Optional[float] = None,
) -> Dict[str, Any]:
    """Thin wrapper preserved for backwards compatibility with tests
    written before the v5 builder merge. Delegates to :func:`build_card`.

    2026-09-11: the previous
    shim always passed ``verification_progress=None`` so the
    unified builder skipped the entire "🔍 verification 状态"
    group the moment the executor restarted. Operators lost the
    round history at the exact time they most needed it. The new
    ``verification_history`` parameter lets the notifier forward a
    synthesised minimal snapshot (status / round / max_rounds /
    stop_reason + repair_tasks) so the historical section persists
    alongside the live execution sections. When ``verification_history``
    is None we fall back to ``summary.state.verification`` so the
    card still has the latest snapshot even when the caller didn't
    synthesise explicitly.

    Critical: ``verification_history`` is passed via the
    ``verification_body_only`` parameter — NOT ``verification_progress``.
    The body's verification section picks it up but the header
    resolver does NOT see the verification status, so a plan with
    phase=completed AND verification_status=passed renders the
    "✅ 已完成" header (operator's preferred signal) plus the
    verification history in the body. Without this separation the
    header would incorrectly flip to "✅ 验证通过" and hide the
    execution outcome.

    ``now`` pins the moment the card renders at (epoch seconds).  It
    lets a caller that renders the card and the page side by side read
    ONE instant for both: two clocks for one plan is exactly the drift
    this module stops having.
    """
    # If verification_history wasn't passed, fall back to the
    # summary.state.verification snapshot so plans with prior
    # verification rounds still see the section.
    if verification_history is None:
        state = summary.get("state", {}) or {}
        summary_verif = state.get("verification", {}) or {}
        if summary_verif:
            verification_history = {
                "verification_status": summary_verif.get("status") or "",
                "verification_round": summary_verif.get("round") or 0,
                "max_rounds": summary_verif.get("max_rounds") or 0,
                "stop_reason": summary_verif.get("stop_reason"),
                "repair_tasks": [],
            }
    # The header must not see the verification history (see the
    # docstring): strip it from the summary the status is built from.
    # The body still gets it, through ``verification_body_only``.
    header_summary = dict(summary or {})
    _state = dict(header_summary.get("state") or {})
    _state.pop("verification", None)
    header_summary["state"] = _state

    return build_card(
        plan_id,
        plan_status or _status_from_summary(plan_id, header_summary),
        summary,
        execution_progress=progress,
        verification_body_only=verification_history,
        now=now,
        # 2026-12-27: this shim builds the EXECUTION card.  It is the
        # answer for a caller that holds no phase at all; a phase that
        # is known decides on its own (see :func:`_card_window`).
        window="execution",
        # 2026-12-27: the liveness record travels with the snapshot.
        # A caller that brought its OWN snapshot has the server's
        # reading; a caller that made one up from a summary has none,
        # and the payload's own status answers it then.
        verification_in_flight=(
            None if plan_status is None
            else bool(plan_status.verification_in_flight)
        ),
    )


def build_verification_card(
    plan_id: str,
    progress: Dict[str, Any],
    tasks_info: Optional[Dict[str, Any]] = None,
    task_progress: Optional[List[Dict[str, Any]]] = None,
    current_phase: Optional[str] = None,
    max_rounds_override: Optional[int] = None,
    stop_reason_override: Optional[str] = None,
    plan_status: Optional["PlanStatus"] = None,
    *,
    now: Optional[float] = None,
) -> Dict[str, Any]:
    """Thin wrapper preserved for backwards compatibility with tests
    written before the v5 builder merge. Delegates to :func:`build_card`
    by constructing a minimal ``summary`` from the verification-only
    arguments the wrapper receives (the wrapper predates the unified
    snapshot pattern).

    ``now`` pins the moment the card renders at (epoch seconds), for
    the same reason as in :func:`build_progress_card`: one plan, one
    clock, however many surfaces render it.
    """
    # The original ``build_verification_card`` rendered the verification
    # header directly from ``current_phase`` / verification status,
    # ignoring whether the underlying plan had tasks. Preserve that
    # behavior: if ``tasks_info`` is missing we mark the plan as
    # "has tasks" (total=1, completed=0) so the empty-plan guard in
    # ``_resolve_header`` doesn't kick in and override the verification
    # header with "⚪ 空 plan".
    if tasks_info is None:
        # Synthesize tasks_info that the empty-plan guard will not
        # match (total > 0). Counts are irrelevant for the header
        # decision — only ``total > 0`` matters.
        effective_tasks_info: Dict[str, Any] = {
            "total": 1, "completed": 0, "failed": 0,
            "in_progress": 0, "pending": 0, "skipped": 0,
        }
    else:
        effective_tasks_info = tasks_info
    summary: Dict[str, Any] = {
        "state": {
            "current_phase": current_phase or "",
            "verification": {
                "status": progress.get("verification_status") if progress else "",
                "round": progress.get("verification_round") if progress else 0,
                "max_rounds": progress.get("max_rounds") if progress else None,
                "stop_reason": progress.get("stop_reason") if progress else None,
            },
        },
        "tasks": effective_tasks_info,
        "execution": {},
    }
    return build_card(
        plan_id,
        plan_status or _status_from_summary(
            plan_id, summary,
            max_rounds_override=max_rounds_override,
            stop_reason_override=stop_reason_override,
        ),
        summary,
        execution_progress={"tasks": task_progress or []},
        verification_progress=progress,
        now=now,
        # 2026-12-27: this shim builds the VERIFICATION card.  A
        # caller that holds no phase (the legacy shape — this shim
        # predates the unified snapshot) still gets the verification
        # lists; a phase that IS known decides on its own (see
        # :func:`_card_window`).
        window="verification",
        # 2026-12-27: the liveness record travels with the snapshot —
        # see :func:`build_progress_card`.
        verification_in_flight=(
            None if plan_status is None
            else bool(plan_status.verification_in_flight)
        ),
    )


# ---------------------------------------------------------------------------
# Shared progress lines (card / web parity)
# ---------------------------------------------------------------------------
#
# The Feishu progress card and the scheduler page's plan-detail panel
# answer the same three questions — where the plan is right now, how
# many tasks are done, what is running at this moment. The wording for
# all three lives in the section builders above, and this function
# REUSES them instead of writing a second phrasing: a view that says
# the same fact in its own words is a second source of truth, and the
# two then drift apart.


def _section_text_lines(elements: Any) -> List[str]:
    """The text lines a card section rendered — one entry per line.

    A section element carries its wording in ``text.content``; a
    section that renders a block (the running-tasks list) puts one
    newline-separated line per item into it. Splitting them here is
    what makes such a section usable by a consumer that renders line
    by line.

    Elements that carry no text (the ``<hr>`` separators) contribute
    nothing.

    2026-12-28: a section that is FOLDED (a ``collapsible_panel``)
    still says its words, so the lines are read out of the panel's
    header and its body.  The scheduler page's plan-detail panel reads
    the sections through this function, and a folded section must not
    make the page lose a word — the heading lives in the panel's
    header now, so the header is part of the section's text.
    """
    if isinstance(elements, str):
        elements = [{"text": {"content": elements}}]
    lines: List[str] = []
    for element in elements or []:
        if not isinstance(element, dict):
            continue
        if element.get("tag") == "collapsible_panel":
            header = element.get("header") or {}
            title = (header.get("title") or {}).get("content")
            if isinstance(title, str) and title.strip():
                lines.append(title.strip())
            lines.extend(_section_text_lines(element.get("elements")))
            continue
        content = _element_content(element)
        if not isinstance(content, str):
            continue
        for raw in content.splitlines():
            line = raw.strip()
            if line:
                lines.append(line)
    return lines


def _int_or(value: Any, default: int) -> int:
    """``value`` as an int, or ``default`` when it is not one."""
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


def _runtime_from_view(view: Any) -> Optional[RuntimeView]:
    """The runtime a progress view carries — ``None`` when it carries none.

    The plan status payload publishes the server's own plan clock as
    ``progress_view.runtime`` (``elapsed_sec`` / ``label`` / ``has_run``).
    This reads that block back into the object the card renders, so the
    panel's header and the panel's phase row can be the **same** reading
    rather than two clocks measured a moment apart.

    A view without a usable runtime answers ``None`` — the caller then
    keeps the clock it measured itself.  A view that says the plan never
    ran (``elapsed_sec`` is ``None``) is **not** that case: it is the
    server's own reading of "this plan has no duration", and it is kept
    as it is (``0`` says "started less than a second ago", which is a
    different fact).
    """
    if not isinstance(view, Mapping):
        return None
    runtime = view.get("runtime")
    if not isinstance(runtime, Mapping):
        return None
    elapsed = runtime.get("elapsed_sec")
    if elapsed is not None and (
        isinstance(elapsed, bool) or not isinstance(elapsed, int)
    ):
        return None
    label = runtime.get("label")
    return RuntimeView(
        elapsed_sec=elapsed,
        label=str(label) if isinstance(label, str) else "",
        has_run=bool(runtime.get("has_run")),
    )


def _progress_context(payload: Optional[Dict[str, Any]]) -> Dict[str, Any]:
    """Everything the progress area reads off one payload — read once.

    2026-11-14: the progress area has two shapes. The Feishu card wants
    flattened text lines; the scheduler page's plan-detail panel wants
    structured sections. They are the same facts, and reading them
    twice is two chances to disagree about the same plan. This reads
    them once and hands the one reading to both.

    Every part of the payload is optional. A payload carrying only a
    phase answers with the phase alone; a payload with no phase at all
    answers with nothing.

    The returned mapping carries:

    * ``plan_id`` / ``summary`` / ``execution`` / ``verification`` —
      the payload's own parts, normalised to dictionaries;
    * ``status`` — the snapshot the card's header is decided from
      (:func:`_status_from_summary`);
    * ``phase`` — where the plan is, and the verification sub-state
      around it (``verification_status`` / ``verification_round`` /
      ``verification_max_rounds`` / ``verification_stop_reason``);
    * ``task_progress`` — the execution's task rows, ``current_task`` —
      the row that is running right now, ``activity`` — what the
      executor does when no task row says, ``current_vp`` and
      ``verification_activity`` — the verification window's two facts;
    * ``tasks_info`` — the task counts the progress bar renders from;
    * ``progress_view`` — the shared progress view, built in the same
      round as everything above, so the card and the page render the
      same wording about the same plan.
    """
    data = payload if isinstance(payload, dict) else {}
    plan_id = str(data.get("plan_id") or "")
    summary = data.get("summary")
    summary = summary if isinstance(summary, dict) else {}
    execution = data.get("execution")
    execution = execution if isinstance(execution, dict) else {}
    verification = data.get("verification")
    verification = verification if isinstance(verification, dict) else {}

    # The card reads the phase and the verification sub-state off a
    # snapshot. ``_status_from_summary`` is how a caller that holds
    # only a summary gets one; the payload's own top-level fields win
    # over it, because those ARE the snapshot the server assembled.
    state = summary.get("state")
    state = state if isinstance(state, dict) else {}
    verification_state = state.get("verification")
    verification_state = (
        verification_state if isinstance(verification_state, dict) else {}
    )
    # The phase the payload reports wins over the summary's own copy —
    # the payload IS the snapshot the server assembled, so the card and
    # the page render the phase the payload carries.
    phase = str(
        data.get("current_phase") or data.get("phase")
        or state.get("current_phase") or ""
    )

    tasks_counts = (
        summary.get("tasks") if isinstance(summary.get("tasks"), dict) else {}
    )

    status = _status_from_summary(plan_id, {
        "state": {
            "current_phase": phase,
            "verification": verification_state,
            # 2026-11-30: the plan's phase ledger travels with the
            # summary too — it is what says the finishing stage ran.
            "completed_phases": state.get("completed_phases") or [],
        },
        "tasks": tasks_counts,
    })

    # The payload IS the snapshot ``GET /api/plan/{id}/status`` answered
    # with, and its liveness fields are the server's own reading of the
    # live execution / verification stores. ``_status_from_summary``
    # cannot know them — it rebuilds a status from a summary, so it
    # degrades both to ``False`` — which made the panel's header
    # contradict the Feishu card's on the very same plan: the card (built
    # from the snapshot via ``plan_status.from_payload``) said
    # "🔧 修复执行中" while the panel said "❌ 验证失败". Take the
    # snapshot's word whenever it carries the field, and only then: a
    # payload that does not carry it (an older shape, or one a caller
    # assembled itself) keeps the degraded default.
    #
    # The override lands here, on the status the rest of this function
    # reads — the header resolves its wording off that status, so the
    # panel and the card answer from one liveness reading.
    _liveness = {
        key: value
        for key, value in (
            ("execution_in_flight", data.get("execution_in_flight")),
            ("verification_in_flight", data.get("verification_in_flight")),
            # 2026-11-30: the same rule for the finishing-stage flag —
            # the payload IS the snapshot the server answered with, and
            # the snapshot is the one place that knows whether the
            # finishing stage ran for this plan.
            ("post_processing_seen", data.get("post_processing_seen")),
        )
        if isinstance(value, bool)
    }
    if _liveness:
        status = replace(status, **_liveness)

    # The task counts, read once by the card's own reader.  They are
    # the counts the progress bar renders from **and** the counts the
    # shared view counts from, so the bar and the view's sentence are
    # two names for one reading.
    #
    # The counts themselves are **not** computed here: the shared view
    # (plan_status.build_progress_view) computes them, and a card that
    # counted them itself would be a second answer that drifts from
    # the view's.  What is picked here is only **where** the counts
    # live — the summary body's ``tasks``, the summary body itself, the
    # snapshot, or the payload — and the first shape that carries them
    # wins.  The order is the card's own: the summary's counts first,
    # the snapshot's counts second.
    tasks_info: Dict[str, Any] = {}
    for candidate in (
        summary.get("tasks"),
        summary if "total" in summary else None,
        status.tasks,
        data.get("tasks"),
    ):
        if isinstance(candidate, dict) and candidate:
            tasks_info = candidate
            break

    # The shared view.  The card and the page render the same object,
    # so the wording on the two surfaces cannot drift apart.
    progress_view = build_progress_view(
        status,
        {
            "counts": tasks_info,
            "started_at": execution.get("started_at") or data.get("started_at"),
        },
        now=time.time(),
    )
    # The **clock** comes from the payload's own view when the payload
    # carries one.
    #
    # 2026-12-29: the panel's status header showed 「2m 4s」 (the
    # execution block's own duration) while the phase row beside it said
    # 「已运行 1 小时 19 分」 — two clocks for one plan on one card.  The
    # plan status payload already carries the server's plan clock
    # (``progress_view.runtime``, measured from the plan's own start and
    # frozen at the plan's end), so the row reads **that** number instead
    # of measuring a second one: the header and the row are then the same
    # reading by construction.
    #
    # A payload without a view (a caller that assembled its own snapshot)
    # keeps the clock this builder measured — the view is built for it
    # either way.
    payload_runtime = _runtime_from_view(data.get("progress_view"))
    if payload_runtime is not None:
        progress_view = replace(progress_view, runtime=payload_runtime)
    verification_status = str(
        data.get("verification_status") or status.verification_status or ""
    )
    verification_round = _int_or(
        data.get("verification_round"), status.verification_round,
    )
    verification_max_rounds = _int_or(
        data.get("verification_max_rounds"), status.verification_max_rounds,
    )
    verification_stop_reason = (
        data.get("verification_stop_reason") or status.verification_stop_reason
    )

    task_progress = execution.get("tasks")
    task_progress = task_progress if isinstance(task_progress, list) else []

    # The running task is the first in_progress row — the same row the
    # card names in its phase line.
    current_task: Optional[Tuple[str, str]] = None
    for row in task_progress:
        if (
            isinstance(row, dict)
            and row.get("status") == "in_progress"
            and row.get("id")
        ):
            current_task = (str(row["id"]), str(row.get("title") or "").strip())
            break

    # What the executor is doing when no task row says. The snapshot
    # is authoritative; the progress payload is the path a caller that
    # built its own snapshot takes.
    activity = data.get("current_activity")
    if not isinstance(activity, dict):
        candidate = execution.get("current_activity")
        activity = candidate if isinstance(candidate, dict) else None

    # The VP being verified, and the round's sub-step when no VP is in
    # flight — the two facts the card's phase line names.
    current_vp = verification.get("current_vp")
    current_vp = current_vp if isinstance(current_vp, dict) else None
    verification_activity = (
        _activity_label_text(verification.get("activity")) or None
    )

    return {
        "plan_id": plan_id,
        "summary": summary,
        "execution": execution,
        "verification": verification,
        "status": status,
        "phase": phase,
        "verification_status": verification_status,
        "verification_round": verification_round,
        "verification_max_rounds": verification_max_rounds,
        "verification_stop_reason": verification_stop_reason,
        "task_progress": task_progress,
        "current_task": current_task,
        "activity": activity,
        "current_vp": current_vp,
        "verification_activity": verification_activity,
        "tasks_info": tasks_info,
        # 2026-12-28: the payload's own liveness reading for the
        # verification round — ``None`` when the payload does not carry
        # it.  The panel renders the verification section with it, so
        # the panel and the card show the SAME round's evidence (or
        # the same absence of it).
        "verification_in_flight": (
            data.get("verification_in_flight")
            if isinstance(data.get("verification_in_flight"), bool)
            else None
        ),
        # The shared view, read in the same round as everything else
        # above.  Both the lines and the sections are rendered from
        # it, so the two surfaces cannot disagree about the same plan.
        "progress_view": progress_view,
    }


def _positive_int_or_none(value: Any) -> Optional[int]:
    """``value`` when it is a positive integer, ``None`` otherwise.

    A runtime that is zero, negative, a float or a string is not a
    runtime the reader can trust, and a runtime the reader cannot trust
    is better reported as unknown than as a number that looks right.
    """
    if isinstance(value, bool) or not isinstance(value, int):
        return None
    return value if value > 0 else None


def _verification_facts(context: Dict[str, Any]) -> Dict[str, Any]:
    """The verification facts the panel shows — read the card's way.

    2026-11-14: the snapshot's own ``verification_status`` is the
    source :func:`build_card` decides the terminal state from, so it
    is the source here too; the progress payload's own copy is the
    fallback for a caller that carries only the payload. The plan's
    *phase* is never a source: a plan parked in ``verification_failed``
    is not the same fact as a round whose status is ``failed``.
    """
    verification = context["verification"]
    status = str(
        context["verification_status"]
        or verification.get("verification_status")
        or verification.get("status")
        or ""
    ).lower()
    round_n = (
        context["verification_round"]
        or _int_or(verification.get("verification_round"), 0)
        or _int_or(verification.get("current_round"), 0)
    )
    max_rounds = (
        context["verification_max_rounds"]
        or _int_or(verification.get("max_rounds"), 0)
    )
    stop_reason = str(
        context["verification_stop_reason"]
        or verification.get("stop_reason")
        or ""
    )
    return {
        "status": status,
        "round": round_n,
        "max_rounds": max_rounds,
        "stop_reason": stop_reason,
    }


def _in_progress_context_section(
    context: Dict[str, Any],
) -> Optional[Dict[str, Any]]:
    """The running-tasks section — the card's own running-tasks block.

    2026-11-14: which tasks are running is decided once (by
    ``_in_progress_task_rows``) and worded once (by
    ``_in_progress_tasks_section``); the card renders the wording and
    this section renders the same wording plus the rows behind it.

    The section is the execution part's own section: a plan that has an
    execution has one, and its items are the tasks that are running —
    none, when nothing is. The blocked and the failure sections are
    different in that: each of them is there only when it has
    something to say.
    """
    if not context["execution"]:
        return None
    elements = _in_progress_tasks_section(
        context["task_progress"], context["activity"],
    )
    return {
        "kind": "in_progress",
        "items": _in_progress_task_rows(context["task_progress"]),
        "text": "\n".join(_section_text_lines(elements)),
    }


def _pending_context_section(
    context: Dict[str, Any],
) -> Optional[Dict[str, Any]]:
    """The waiting-tasks section — the card's own waiting block.

    2026-12-25: which tasks are waiting and what they are called are
    decided by ``_pending_tasks_block``, and the wording is that
    block's.  A plan with nothing waiting has no such section.

    The section carries the block's heading, its rows and the card's
    own wording — so the panel draws what the card says instead of
    saying the same thing a second way.
    """
    block = _pending_tasks_block(context["task_progress"])
    if block is None:
        return None
    return {
        "kind": "pending",
        "title": block["title"],
        "items": block["items"],
        "text": "\n".join(_section_text_lines(block["elements"])),
    }


def _recent_completed_context_section(
    context: Dict[str, Any],
) -> Optional[Dict[str, Any]]:
    """The recently-finished section — the card's own activity block.

    2026-12-25: the same move as :func:`_pending_context_section`.  The
    rows are the tasks that finished lately, newest last, and each one
    carries the outcome the card gave it (``status`` and the ``icon``
    the card puts in front of it).
    """
    block = _recent_completed_tasks_block(context["task_progress"])
    if block is None:
        return None
    return {
        "kind": "recent_completed",
        "title": block["title"],
        "items": block["items"],
        "text": "\n".join(_section_text_lines(block["elements"])),
    }


def _skipped_context_section(
    context: Dict[str, Any],
) -> Optional[Dict[str, Any]]:
    """The skipped-tasks section — the card's own skipped block.

    2026-12-25: the same move as :func:`_pending_context_section`.  The
    block appears when the card's own summary reports skipped tasks and
    the task rows name them — the card's rule, kept.
    """
    block = _skipped_tasks_block(
        context["tasks_info"], context["task_progress"],
    )
    if block is None:
        return None
    return {
        "kind": "skipped",
        "title": block["title"],
        "items": block["items"],
        "text": "\n".join(_section_text_lines(block["elements"])),
    }


def _blocked_context_section(
    context: Dict[str, Any],
) -> Optional[Dict[str, Any]]:
    """The blocked-tasks section — the card's own blocked block.

    The rows come from ``_blocked_task_rows`` and the wording from
    ``_blocked_tasks_section`` — the one decision about which tasks an
    upstream failure holds up, and the one wording about it. A plan with
    no blocked task has no such section.
    """
    execution = context["execution"]
    rows = _blocked_task_rows(execution)
    if not rows:
        return None
    return {
        "kind": "blocked",
        "items": rows,
        "text": "\n".join(_section_text_lines(
            _blocked_tasks_section(execution)
        )),
    }


def _failure_context_section(
    context: Dict[str, Any],
) -> Optional[Dict[str, Any]]:
    """The failed-task section — the card's own failure detail.

    The rows come from ``_failed_task_rows`` and the wording from
    ``_failed_tasks_section`` — the block the card renders under
    "❌ 失败任务详情". A plan with no failed task has no such section.
    """
    execution = context["execution"]
    rows = _failed_task_rows(execution)
    if not rows:
        return None
    return {
        "kind": "failure",
        "items": rows,
        "text": "\n".join(_section_text_lines(
            _failed_tasks_section(execution)
        )),
    }


def _verification_context_section(
    context: Dict[str, Any],
) -> Optional[Dict[str, Any]]:
    """The verification section — the card's own verification body.

    The wording is ``_verification_sections``'s, and the terminal
    judgement is the one :func:`build_card` makes: the round's
    ``verification_status`` in ``_VERIFICATION_TERMINAL_STATUSES``. The
    plan's phase is never consulted — a phase says where the plan is,
    a status says what the round concluded.

    The section is absent when the payload carries no verification at
    all: a plan that never ran verification has nothing to say about
    it.
    """
    verification = context["verification"]
    if not verification:
        return None
    facts = _verification_facts(context)
    is_terminal = facts["status"] in _VERIFICATION_TERMINAL_STATUSES
    # 2026-12-28: the panel renders the SAME evidence the card does.
    # The payload's liveness reading decides (and the payload's own
    # status answers when it carries no reading) — a round that is not
    # running shows none of its VP evidence on either surface.
    _v_live = context.get("verification_in_flight")
    if _v_live is None:
        _v_live = _verification_round_live(verification)
    elements = _verification_sections(
        verification, is_terminal, context["status"],
        verification_in_flight=bool(_v_live),
    )
    return {
        "kind": "verification",
        "status": facts["status"],
        "round": facts["round"],
        "max_rounds": facts["max_rounds"],
        "stop_reason": facts["stop_reason"],
        "failed_vps": _failed_vp_rows(verification),
        "text": "\n".join(_section_text_lines(elements)),
    }


def build_progress_sections(
    payload: Optional[Dict[str, Any]],
    running_sec: Optional[int] = None,
    phase_label: Optional[str] = None,
) -> List[Dict[str, Any]]:
    """The progress area as structured sections — the card's own facts.

    2026-11-14: :func:`build_progress_lines` answers with flattened
    text lines, which is all a renderer that prints paragraphs can
    use. A panel that draws the plan's state — a status header with a
    colour and an elapsed time, a phase banner, a progress bar — needs
    the same facts as structure. This is that structure, and every
    word in it is the card's own wording: the phase banner is
    ``_unified_phase_section``'s, the progress bar is
    ``_task_summary_section``'s, the status header is
    ``_resolve_header``'s.

    The sections come out in the card's order — status, phase, task
    progress, in progress, pending, recent activity, blocked,
    verification, failure, skipped — and the status section is always
    first: it is the one that says which plan this is.  The last seven
    are the plan's context: what is running right now, what is waiting
    for the executor, what finished lately, what an upstream failure
    holds up, what the verification round said, what failed and what
    was skipped.  Their wording is the card's too — the
    running-tasks block is ``_in_progress_tasks_section``'s, the
    waiting block is ``_pending_tasks_block``'s, the recently-finished
    block is ``_recent_completed_tasks_block``'s, the blocked block is
    ``_blocked_tasks_section``'s, the verification body is
    ``_verification_sections``'s, the failure detail is
    ``_failed_tasks_section``'s and the skipped block is
    ``_skipped_tasks_block``'s — so the panel and the card cannot
    disagree about the same state.

    A section whose data is absent is absent: a plan with no execution
    has no running-tasks, blocked or failure section, and a plan that
    never ran verification has no verification section.

    Args:
        payload: a plan status snapshot (the body of
            ``GET /api/plan/{id}/status``).
        running_sec: how long the run has been going, in seconds. A
            value that is not a positive integer is reported as
            ``None`` — the reader is told nothing rather than told
            something wrong.
        phase_label: the phase's label, when the caller has one of its
            own. It wins over the card's own reading of the phase, so a
            caller that knows the phase better than the shared table
            does can say so.  Without it the label comes from the ONE
            table (``plan_state.phase_label``), the same wording the
            card's header and the page use.

    Returns:
        The sections, each a mapping whose ``kind`` says what it is.
        A payload that carries nothing at all produces no sections.
    """
    if not isinstance(payload, dict):
        return []

    context = _progress_context(payload)
    plan_id = context["plan_id"]
    phase = context["phase"]
    summary = context["summary"]
    execution = context["execution"]
    verification = context["verification"]

    # A payload with nothing in it has nothing to show. A plan that has
    # not started yet (no phase anywhere) is shown by its status line
    # alone — there is no phase banner and no progress to report.
    if not (
        plan_id or phase or summary or execution or verification
    ):
        return []

    header = _resolve_header(context["status"], context["tasks_info"])
    title = header["title"]
    if not phase:
        # Without a phase the header has no base label to show, so the
        # plan's own id is the title.
        title = plan_id or title
    elif not plan_id:
        # The card's header ends with the plan id; with no plan id that
        # separator is not something to show either.
        title = title.removesuffix(" · ")

    if phase_label is not None:
        label = str(phase_label)
    else:
        label = _phase_wording(phase)

    started_at = execution.get("started_at")
    if not isinstance(started_at, str):
        started_at = ""

    sections: List[Dict[str, Any]] = [{
        "kind": "status",
        "plan_id": plan_id,
        "title": title,
        "color": header["color"],
        "phase": phase,
        "phase_label": label,
        "running_sec": _positive_int_or_none(running_sec),
        "started_at": started_at,
    }]

    if phase:
        phase_text = "\n".join(_section_text_lines(_unified_phase_section(
            phase,
            verification_status=context["verification_status"],
            verification_round=context["verification_round"],
            verification_max_rounds=context["verification_max_rounds"],
            verification_stop_reason=context["verification_stop_reason"],
            current_task=context["current_task"],
            current_vp=context["current_vp"],
            current_activity=context["activity"],
            verification_activity=context["verification_activity"],
            progress_view=context["progress_view"],
            # 2027-01-01: the snapshot's own liveness reading — the
            # panel and the card must name the preflight the same way.
            verification_in_flight=bool(
                context["status"].verification_in_flight
            ),
        )))
        if phase_text:
            sections.append({"kind": "phase", "text": phase_text})

        # The progress bar: the card's own counts, percentage and bar.
        summary_data = _task_summary_data(context["tasks_info"])
        if summary_data is not None:
            sections.append({
                "kind": "task_progress",
                "counts": summary_data["counts"],
                "percent": summary_data["percent"],
                "bar": summary_data["bar"],
                "text": "\n".join(_section_text_lines(
                    _task_summary_section(
                        context["tasks_info"], context["progress_view"].tasks
                    )
                )),
            })

    # The context sections — what is running, what is waiting, what
    # finished lately, what is blocked, what the verification round
    # said, what failed and what was skipped.  Each one is the card's
    # own wording, and each one is absent when its data is.
    in_progress = _in_progress_context_section(context)
    if in_progress is not None:
        sections.append(in_progress)
    pending = _pending_context_section(context)
    if pending is not None:
        sections.append(pending)
    recent_completed = _recent_completed_context_section(context)
    if recent_completed is not None:
        sections.append(recent_completed)
    blocked = _blocked_context_section(context)
    if blocked is not None:
        sections.append(blocked)
    verification_section = _verification_context_section(context)
    if verification_section is not None:
        sections.append(verification_section)
    failure = _failure_context_section(context)
    if failure is not None:
        sections.append(failure)
    skipped = _skipped_context_section(context)
    if skipped is not None:
        sections.append(skipped)

    return sections


def build_progress_lines(payload: Optional[Dict[str, Any]]) -> Dict[str, Any]:
    """Render the progress area as text lines, from the card's builders.

    The Feishu progress card renders its "where am I" area in three
    sections — the unified phase banner, the task-count bar and the
    running-tasks block. A second surface (the scheduler page's
    plan-detail panel) has to show the same three things, and it must
    not grow its own sentences for them: this function renders the
    SAME sections and hands back their wording, so the card and the
    page cannot disagree about what the plan is doing.

    ``payload`` is a plan status snapshot (the body of
    ``GET /api/plan/{id}/status``): ``plan_id``, the phase under
    ``current_phase`` / ``phase``, the ``summary`` section, the
    ``execution`` progress section and the ``verification`` progress
    section. Every one of them is optional — a payload carrying only
    a phase answers with the phase line alone, and a payload with no
    phase at all answers with no lines.

    Returns ``{"title": str, "lines": [{"kind": str, "text": str}]}``.
    The kinds are ``phase`` (where the plan is), ``summary`` (the task
    counts) and ``task`` (what is running right now). The text of a
    line is the card's own wording, verbatim.

    2026-11-14: the payload is read once, by
    :func:`_progress_context`, and the structured form of the same
    facts (:func:`build_progress_sections`) is read from that same
    reading — so the lines and the sections cannot disagree.
    """
    data = payload if isinstance(payload, dict) else {}
    context = _progress_context(payload)
    plan_id = context["plan_id"]

    lines: List[Dict[str, str]] = []
    lines.extend(
        {"kind": "phase", "text": text}
        for text in _section_text_lines(_unified_phase_section(
            context["phase"],
            verification_status=context["verification_status"],
            verification_round=context["verification_round"],
            verification_max_rounds=context["verification_max_rounds"],
            verification_stop_reason=context["verification_stop_reason"],
            current_task=context["current_task"],
            current_vp=context["current_vp"],
            current_activity=context["activity"],
            verification_activity=context["verification_activity"],
            progress_view=context["progress_view"],
            # 2027-01-01: the snapshot's own liveness reading — see
            # ``build_progress_sections``.
            verification_in_flight=bool(
                context["status"].verification_in_flight
            ),
        ))
    )
    lines.extend(
        {"kind": "summary", "text": text}
        for text in _section_text_lines(
            _task_summary_section(
                context["tasks_info"], context["progress_view"].tasks
            )
        )
    )
    lines.extend(
        {"kind": "task", "text": text}
        for text in _section_text_lines(
            _in_progress_tasks_section(context["task_progress"])
        )
    )

    return {"title": plan_id or str(data.get("title") or ""), "lines": lines}
