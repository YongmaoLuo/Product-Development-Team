"""Feishu notifier — subscribes to the in-process state-event bus.

Why this exists
---------------
Replaces the polling bridge (``tools/main.py``) that used to hit
``/api/plan/{id}/summary`` and friends every 30s. The bridge had
three structural problems:

1. **30-second worst-case latency.** A VP completing at T+0 would
   not show up in the chat until T+30 when the next poll ran.
2. **Telegram-coupled Feishu.** The bridge's ``_patch_card`` had
   an early-return at line 1767-1769 that silently blocked the
   Feishu branch whenever the Telegram ``send_or_edit_telegram``
   import failed (the 2026-09-06 incident).
3. **Local symlink dependency.** the transport module was
   a symlink to a non-existent sibling repo; a fresh import in the
   bridge process threw ModuleNotFoundError, the early-return
   fired, the Feishu branch was unreachable, and the user watched
   the cards stop updating for 2.5 hours with no signal in the
   server logs.

This notifier runs **inside the backend** so it has direct
access to the state changes that drive the cards, no HTTP round-
trips for state-change detection, and zero symlink dependencies.

Architecture
-----------

* Subscribes to ``STATE_EVENT_BUS`` via ``publish_safe``.
* Receives events on its own thread (``_on_event`` queues them
  into a bounded ``queue.Queue``).
* A single worker thread (``_worker_loop``) drains the queue,
  coalescing events per-plan over a short window so a burst of 40
  ``task_state_changed`` events collapses to one card rebuild.
* For each dirty plan: rebuilds the card via
  ``cards.build_progress_card`` or ``cards.build_verification_card``
  based on the dirty kinds, computes the fingerprint, skips the
  push if it matches the last push, otherwise sends/updates the
  Feishu card and persists the new state atomically.
* The terminal ``plan_closed`` event BYPASSES coalescing so the
  operator always sees the final card, even if it would otherwise
  be deduped.

Lifecycle
---------
* Construct in ``_lifespan`` AFTER repositories are ready.
* ``.start()`` spawns the worker thread and emits the startup
  sweep (one ``plan_phase_changed`` per active plan).
* ``.stop(timeout)`` drains pending events, sends final pushes,
  joins the worker thread. Called from the lifespan ``finally``
  block so the process never leaks a thread.
"""

from __future__ import annotations

import json
import logging
import os
import queue
import threading
import time
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any, Callable, Dict, List, Optional, Set, Tuple

import credentials

from .cards import (
    VERIFICATION_PHASES,
    VERIFICATION_TERMINAL_STATUSES,
    build_progress_card,
    build_retired_card,
    build_verification_card,
    card_payload,
    card_text_runs,
    drop_terminal_db_orphans,
)
from .feishu_client import (
    UPDATE_GONE,
    UPDATE_OK,
    UPDATE_TRANSIENT,
    FeishuClient,
    FeishuUnavailable,
)
from .fingerprint import card_fingerprint
from .plan_dir_resolver import (
    DEFAULT_BACKEND_BASE,
    card_state_path_for,
    fetch_execution_progress,
    fetch_plan_status,
    fetch_summary,
    fetch_verification_progress,
    list_active_plan_ids,
    list_plan_ids_with_pending_card_state,
    list_stranded_card_plan_ids,
    plan_routing_snapshot,
    stranded_card_max_age_hours,
)
from .state_events import (
    KIND_PLAN_CLOSED,
    KIND_PLAN_PHASE_CHANGED,
    KIND_PLAN_RESTARTED,
    KIND_STALE_REFRESH,
    KIND_TASK_STATE_CHANGED,
    KIND_VP_STATE_CHANGED,
    StateEvent,
)
from .telegram_client import (
    EDIT_EDITED,
    MAX_MESSAGE_CHARS,
    escape_markdown_v2,
    edit_telegram_message_outcome,
    load_telegram_config,
    send_or_edit_telegram,
)

# Telegram mirrors the same card content through the transport in
# ``backend/notifications/telegram_client.py`` — a sibling of the Feishu
# client, configured the same way, from the environment.
#
# It used to borrow that transport from a module **outside this repo**
# (a module outside this repository, resolved by dotted
# string at call time). On a clean checkout ``tools/`` does not exist, so
# the import raised and the channel was dead everywhere except the machine
# that happened to own that directory — and it turned an untracked path
# into an execution slot inside the server process. See the docstring of
# ``telegram_client.py``; this is the same failure shape as item 3 in the
# module docstring above, which is why the Feishu side was localised.


logger = logging.getLogger(__name__)
# Debug-only override: ``FEISHU_NOTIFY_DEBUG_LOG=1`` flips the
# notifier's logger to WARNING so the worker-thread trail
# (``sent new card`` / ``patched card`` / ``update_message failed``)
# surfaces in the uvicorn access log without polluting production.
if os.environ.get("FEISHU_NOTIFY_DEBUG_LOG"):
    logger.setLevel(logging.WARNING)


# ---------------------------------------------------------------------------
# Terminal phases
# ---------------------------------------------------------------------------

#: The workflow phases that END a plan.
#:
#: 2026-11-16: this is a COPY of ``routes.plans.TERMINAL_PHASES`` and
#: the two must stay equal — a card that treats one set of phases as
#: "over" and a listing that filters on another would disagree about
#: which plans are over, and the disagreement would show up as a plan
#: that is "finished" to the listing and "still running" to the chat.
#:
#: The copy exists because the notifications layer cannot import
#: ``routes``: ``routes.plans`` imports ``server`` at module level and
#: ``server`` imports the notifier back, so the import would close a
#: cycle. The equality is pinned by a test — see
#: ``backend/tests/unit/notifications/
#: test_card_new_message_on_terminal.py``.
#:
#: 2026-12-27: a terminal phase no longer RETIRES the card.  The
#: rule now points the other way round: a plan that stops or
#: finishes EDITS the card that is already in the chat — it stays
#: where it is — and only a plan that is started AGAIN earns a new
#: card at the bottom (see ``_maybe_rotate_card_for_restart``).  What
#: this set still decides is WHICH phases are an ending.  That is what
#: ``last_terminal_phase`` records, and the restart rotation reads
#: that record to tell a NEW run from an internal re-dispatch.
#:
#: 2026-11-30: ``postprocess_failed`` joined the set.  The finishing
#: stage failed, and the card the operator was looking at still said
#: 「🧹 收尾中」 — the failure never reached the chat.  The phase event
#: that says so was **throttled away**: it arrived seconds after the
#: 「收尾中」 card and was dropped by the min-interval gate (60 s), and
#: the phase was not in this set, so nothing recorded the ending and
#: nothing bypassed the gate either.  A finishing failure is the end of
#: the finishing stage, and the end of a stage is what this set is
#: about.  (The gate's DROP became a DEFER on 2026-11-30 — see
#: ``_flush_deferred`` — so a throttled ending is delivered late
#: rather than never.)
TERMINAL_PHASES = frozenset({
    "completed", "failed", "stopped",
    "verification_passed",
    "verification_failed",
    "postprocess_failed",
    "archived",
})


#: The terminal phases that mean a RUN has truly ENDED — as opposed to a
#: STAGE of the same run having ended.
#:
#: 2026-11-30（修复轮重新拉起执行器，聊天里多弹了两张卡）:
#: ``POST /api/execution/{plan_id}/start`` 每次调用都会写一个新的
#: ``started_at`` —— 包括修复轮（``verification_failed`` → repair →
#: ``executing``）对执行器的**内部**重新拉起。那不是一次新的运行，是同一
#: 轮工作继续，但重启旋转只看 ``started_at`` 变化，于是每过一个修复轮就
#: 把整张卡片退休、重发一张。
#:
#: 用户规则：**只有计划（重新）启动时才允许发新卡片**；修复轮这类内部
#: 重启不算。所以 ``_maybe_rotate_card_for_restart`` 用
#: ``last_terminal_phase`` 是否属于本集合来判断"上一轮运行是否真的结束"。
#:
#: ``verification_failed`` / ``verification_passed`` 刻意不在本集合：
#: 前者后面跟着修复轮，后者后面跟着收尾阶段，都是同一轮工作的继续。
#: 本集合只服务于**重启**那一侧：它是「上一轮真的结束了」的判据；
#: ``TERMINAL_PHASES`` 是「哪些相位算结束」的清单 —— 两份语义不同，
#: 后者仍与 ``routes.plans.TERMINAL_PHASES`` 相等（见上）。
RUN_ENDED_PHASES = frozenset({
    "completed", "failed", "stopped", "postprocess_failed", "archived",
})


# ---------------------------------------------------------------------------
# Card-state persistence
# ---------------------------------------------------------------------------


@dataclass
class PlanCardState:
    """In-memory + on-disk state for one plan's Feishu card.

    Persisted as a single JSON file at
    ``<plan_dir>/notifications/feishu_card.json`` so the notifier
    can recover after a server restart without re-sending a new
    card.

    Fields:
        plan_id: Same as the keying dict key (kept here so the
            on-disk JSON is self-describing — useful when an
            operator inspects the file by hand).
        chat_id: Feishu chat id to push into (per-plan override
            ``FEISHU_NOTIFY_CHAT_ID`` falls back to
            ``FEISHU_DEFAULT_CHAT_ID``).
        message_id: Feishu message id returned by the most recent
            successful push. ``None`` means "we haven't sent
            yet" → the worker calls ``send_message`` instead of
            ``update_message``.
        telegram_message_id: Telegram message id returned by the
            most recent successful Telegram push. Mirrors
            ``message_id`` for the Telegram channel. ``None``
            means "we haven't sent yet" → the worker calls
            ``sendMessage`` instead of ``editMessageText``.
            Persisted since 2026-09-07; older card-state JSONs
            without this key are loaded with ``None`` so the
            migration is safe.
        last_fingerprint: SHA-256 of the meaningful content from
            the last push (volatile fields stripped). ``None``
            means "first push" → always send.
        last_push_ts: Epoch seconds of the most recent push.
            Used for the per-plan min-interval gate and the
            coalesce-window bookkeeping.
        permanently_disabled: Set to True when chat_id resolution
            fails (no env config). The worker treats this as
            "skip forever" and never re-tries — operators can
            clear the flag by editing the JSON file or by
            restarting after fixing the env.
        last_execution_started_at: ``started_at`` of the execution
            the current card belongs to. A plan that is started again
            gets a NEW ``started_at`` (``POST
            /api/execution/{plan_id}/start`` writes a fresh one every
            time), so a change here means "this plan is running
            again" — the old card describes a run that is over, and the
            notifier rotates it: the message ids are cleared and the
            next push sends a FRESH card instead of editing the stale
            one in place. ``None`` means "not seen yet" (a card-state
            JSON written before this field existed, or a plan the
            watch has not looked at yet) → the first sighting only
            records the baseline, it never rotates.
        last_observed_phase: The workflow phase
            (``plan_routing.current_phase``) the notifier last
            observed for this plan. ``None`` means "never seen" — a
            card-state JSON written before this field existed, or a
            plan the notifier has not looked at yet.

            This is what tells "this plan was running and I watched
            it" from "this plan was already over when I first looked
            at it". A plan that is ALREADY terminal the first time it
            is seen only records a baseline: a notifier that has just
            started must not read every finished plan in the tree as
            an ending that has just happened.
        last_terminal_phase: The ending of the run this plan is on.

            2026-12-27: a terminal phase no longer retires the card.
            The card that is in the chat is EDITED in place — it keeps
            the place it has — and only a plan that is started AGAIN
            gets a new card. This field is what tells those two
            apart: ``_maybe_rotate_card_for_restart`` reads it to
            decide whether a changed ``started_at`` is a NEW run
            (→ new card) or an internal re-dispatch such as the repair
            round after ``verification_failed`` (→ keep the card).

            ``None`` means "no terminal phase seen yet". The same
            terminal phase seen again records nothing new; a
            non-terminal phase clears it, so "finished → started again
            → finished" records the second ending as a new one.
        pending_kinds: The event kinds whose update was HELD BACK by
            the min-interval gate and has not been pushed yet.

            2026-11-30: the gate used to DROP the update outright.
            The comment in the skip branch claimed the next tick
            would re-try the plan, but nothing recorded that there
            was anything to re-try — and a plan that goes quiet right
            after the gate (a plan that just ended is exactly that)
            never sends another event, so the held card was a card
            that never arrived at all.

            So the gate DEFERS instead of dropping: the kinds are
            kept here, and the worker re-pushes the plan on a later
            tick, once the min-interval has expired. An empty list
            means "nothing is waiting".
        pending_phase: The phase the bus reported when the update was
            held back. Kept with ``pending_kinds`` so the deferred
            push knows which phase the held event was about — that is
            what lets a deferred terminal phase still EDIT the card in
            place when it is finally delivered. ``None`` means "no
            phase was reported".
    """

    plan_id: str
    chat_id: Optional[str] = None
    message_id: Optional[str] = None
    telegram_message_id: Optional[str] = None
    last_fingerprint: Optional[str] = None
    last_push_ts: Optional[float] = None
    permanently_disabled: bool = False
    last_execution_started_at: Optional[str] = None
    last_observed_phase: Optional[str] = None
    last_terminal_phase: Optional[str] = None
    pending_kinds: List[str] = field(default_factory=list)
    pending_phase: Optional[str] = None


def _load_card_state(plan_id: str) -> PlanCardState:
    """Rehydrate ``PlanCardState`` from disk; missing → fresh state."""
    path = card_state_path_for(plan_id)
    try:
        if path.exists():
            data = json.loads(path.read_text(encoding="utf-8"))
            return PlanCardState(
                plan_id=data.get("plan_id", plan_id),
                chat_id=data.get("chat_id"),
                message_id=data.get("message_id"),
                telegram_message_id=data.get("telegram_message_id"),
                last_fingerprint=data.get("last_fingerprint"),
                last_push_ts=data.get("last_push_ts"),
                permanently_disabled=bool(data.get("permanently_disabled", False)),
                # Absent in card-state JSONs written before this field
                # existed → None → "first sighting", no rotation.
                last_execution_started_at=data.get("last_execution_started_at"),
                # Same: absent → None. ``last_observed_phase`` is None
                # for "never seen", which is what keeps a notifier
                # that just started from posting a fresh card for
                # every finished plan it finds.
                last_observed_phase=data.get("last_observed_phase"),
                last_terminal_phase=data.get("last_terminal_phase"),
                # Absent in card-state JSONs written before the
                # deferred push existed → empty → "nothing waiting".
                pending_kinds=list(data.get("pending_kinds") or []),
                pending_phase=data.get("pending_phase"),
            )
    except (OSError, ValueError) as exc:
        logger.warning(
            "feishu_card.json for plan %s unreadable (%s); starting fresh",
            plan_id, exc,
        )
    return PlanCardState(plan_id=plan_id)


def _save_card_state(state: PlanCardState) -> None:
    """Persist ``state`` atomically (write to .tmp + os.replace)."""
    path = card_state_path_for(state.plan_id)
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_suffix(".json.tmp")
        tmp.write_text(
            json.dumps(
                {
                    "plan_id": state.plan_id,
                    "chat_id": state.chat_id,
                    "message_id": state.message_id,
                    # Persisted since 2026-09-07 — older readers
                    # ignore unknown keys, so adding this is safe.
                    "telegram_message_id": state.telegram_message_id,
                    "last_fingerprint": state.last_fingerprint,
                    "last_push_ts": state.last_push_ts,
                    "permanently_disabled": state.permanently_disabled,
                    # The execution the current card belongs to. A
                    # change here means the plan was started again →
                    # the card is rotated (see PlanCardState).
                    "last_execution_started_at": state.last_execution_started_at,
                    # The workflow phase the notifier last saw, and the
                    # ending of the run it is on. Absent in
                    # card-state JSONs written before these fields
                    # existed → loaded as None.
                    "last_observed_phase": state.last_observed_phase,
                    "last_terminal_phase": state.last_terminal_phase,
                    # 2026-11-30: the update the min-interval gate
                    # held back. Persisted so a restart does not
                    # lose it either.
                    "pending_kinds": list(state.pending_kinds),
                    "pending_phase": state.pending_phase,
                },
                ensure_ascii=False,
            ),
            encoding="utf-8",
        )
        os.replace(tmp, path)
    except Exception:
        # Persistence failure must not break the push path — log and
        # carry on. The next push will try again.
        logger.exception(
            "failed to persist feishu_card.json for plan %s", state.plan_id,
        )


def _is_historical_stale_card(state: PlanCardState) -> bool:
    """True when this card belongs to a plan that ended long ago.

    2026-11-30（历史计划在重启后弹出一张「❌ 验证失败」新卡）:
    ``update_message`` 对一张已经不存在的卡片返回 ``UPDATE_GONE``
    （Feishu 400 "card is gone"），self-heal 分支于是发一张**新**卡片。
    对一个 10-29 就已 completed、今天被启动 sweep 当 stranded 捞起来的
    计划，这就是往聊天里凭空弹一张历史卡 —— 用户规则是**只有计划
    （重新）启动时才发新卡片**，历史计划的重启 sweep / self-heal 都不算。

    年龄从 ``last_push_ts`` 量起 —— 那是**上一次**推送的时刻：本次推送的
    时间戳要等 ``_handle_plan`` 在 ``_push_to_feishu`` 返回之后才写。最近
    推过卡的计划是"仍在被维护"的活跃计划，self-heal 照常发新卡；超过
    ``PDT_STRANDED_CARD_MAX_AGE_HOURS``（与搁浅 sweep 共用同一阈值和
    ``0=关闭`` 语义）没推过的，是历史。

    没有 ``last_push_ts`` 的老状态文件（字段引入前写入的，或发送与落盘之间
    崩溃）回退到计划的 ``plan_routing`` 行：只有**终态**且 ``updated_at``
    同样超过阈值的才算历史。读不到路由行时保持原行为（self-heal），不猜。
    """
    max_age_hours = stranded_card_max_age_hours()
    if max_age_hours <= 0:
        # 0 = 关闭搁浅 sweep；同一条年龄闸也一并关闭。
        return False
    threshold = max_age_hours * 3600.0
    now = time.time()
    last_push = state.last_push_ts
    if isinstance(last_push, (int, float)):
        return (now - float(last_push)) > threshold
    snapshot = plan_routing_snapshot(state.plan_id)
    if snapshot is None:
        return False
    phase, updated_at = snapshot
    if phase not in TERMINAL_PHASES:
        return False
    return (now - updated_at) > threshold


# ---------------------------------------------------------------------------
# Chat-id resolution
# ---------------------------------------------------------------------------


def _resolve_chat_id(plan_id: str) -> Optional[str]:
    """Pick the Feishu chat id for this plan.

    Per-plan ``FEISHU_NOTIFY_CHAT_ID_<plan_id>`` overrides the
    shared ``FEISHU_NOTIFY_CHAT_ID``, which overrides
    ``FEISHU_DEFAULT_CHAT_ID``. Returns ``None`` when none are
    configured — the notifier disables that plan permanently rather
    than silently dropping messages.

    Note: there is intentionally NO hardcoded fallback here. An
    earlier bridge (since deleted) defaulted to
    ``oc_<chat-id>`` when no env var was set,
    but that chat id is not valid for
    ``POST /open-apis/im/v1/messages`` (Feishu returns
    ``code=230001 invalid receive_id`` for it). The earlier bridge
    only ever PATCHed existing messages, so the invalid id was never
    exercised. Returning ``None`` here forces the operator to set
    ``FEISHU_NOTIFY_CHAT_ID`` rather than silently producing
    ``pushes_failed > 0`` on every fresh-card send.
    """
    return (
        os.environ.get(f"FEISHU_NOTIFY_CHAT_ID_{plan_id}")
        or os.environ.get("FEISHU_NOTIFY_CHAT_ID")
        or os.environ.get("FEISHU_DEFAULT_CHAT_ID")
    )


# ---------------------------------------------------------------------------
# Telegram chat-id resolution + render helpers
# ---------------------------------------------------------------------------


def _resolve_telegram_chat_id(plan_id: str) -> Optional[str]:
    """Pick the Telegram chat id for this plan.

    Symmetric with :func:`_resolve_chat_id`: per-plan override
    (``TELEGRAM_CHAT_ID_<plan_id>``) wins, then the shared
    ``TELEGRAM_CHAT_ID``. Returns ``None`` when neither is set —
    the notifier logs once and skips Telegram for this event,
    without affecting the Feishu channel.
    """
    return (
        os.environ.get(f"TELEGRAM_CHAT_ID_{plan_id}")
        or os.environ.get("TELEGRAM_CHAT_ID")
    )


def _telegram_bot_token() -> Optional[str]:
    """The Telegram bot token, from wherever this install keeps secrets.

    The token is a credential, so it is asked of :mod:`credentials`
    rather than read out of the environment. An install that keeps it
    in a keychain holds a perfectly good token and an empty environment,
    and a probe that read the environment would report that channel as
    disabled — a dead channel that looks exactly like an operator who
    never asked for one.

    The chat ids are deliberately *not* routed through the provider:
    they are routing configuration, not secrets, and an address is not
    something to put behind a keychain lookup.
    """
    return credentials.read_secret("telegram_bot_token")


def _telegram_channel_provisioned(plan_id: str) -> bool:
    """A bot token AND a chat id are resolvable for ``plan_id``.

    Fast-path guard so we don't call the transport only to have it
    short-circuit on ``enabled=False``.

    The chat id is resolved **per plan**: ``TELEGRAM_CHAT_ID_<plan_id>``
    alone is enough, which is the whole point of the per-plan override —
    requiring the shared ``TELEGRAM_CHAT_ID`` as well would make the more
    specific setting unusable on its own.
    """
    return bool(
        _telegram_bot_token()
        and _resolve_telegram_chat_id(plan_id)
    )


def _telegram_channel_provisioned_any() -> bool:
    """The plan-agnostic form of the check above, for the status report.

    True when the channel can reach at least one plan: a bot token plus
    *some* chat id — the shared ``TELEGRAM_CHAT_ID`` or any per-plan
    ``TELEGRAM_CHAT_ID_<plan_id>``. Reporting the shared variable alone
    would show "disabled" for an operator who configured only per-plan
    ids, which is a supported setup.
    """
    if not _telegram_bot_token():
        return False
    if os.environ.get("TELEGRAM_CHAT_ID"):
        return True
    return any(k.startswith("TELEGRAM_CHAT_ID_") for k in os.environ)


#: lark_md and MarkdownV2 disagree on how bold is spelled: ``**x**``
#: against ``*x*``. ``notifications/cards.py`` writes the lark spelling
#: throughout, so the mirror converts it rather than escaping it — an
#: escaped ``\*\*x\*\*`` is safe but shows the operator the asterisks
#: and flattens the headings that make the card skimmable.
_LARK_BOLD = "**"


def _sorted_ids(raw: Any) -> Tuple[str, ...]:
    """A verdict list as a sorted tuple of ids.

    The endpoint hands the lists back as a list of VP ids, but a dict
    entry is tolerated (the card's own reader accepts either shape).
    The tuple is SORTED so a payload that comes back in a different
    order does not read as progress.
    """
    if not isinstance(raw, list):
        return ()
    return tuple(sorted(
        str(item.get("id") or "") if isinstance(item, dict) else str(item)
        for item in raw
    ))


def _escape_lark_text(content: str) -> str:
    """Escape one lark_md/plain_text run for a MarkdownV2 body.

    :func:`escape_markdown_v2` handles the reserved characters; two
    constructs need to be understood before it runs:

    * ``**bold**`` — converted to MarkdownV2's ``*bold*``.
    * ``` `code` ``` — a code span in *both* dialects, and MarkdownV2
      delimits it with **raw** backticks. Escaping the delimiters, which
      a flat call would do, turns the span into literal backtick
      characters; instead the delimiters stay raw and only the inner
      ``\\`` and `` ` `` are escaped, which is the whole reserved set
      inside a span.

    An unbalanced delimiter is emitted literally rather than opened and
    left unclosed: Telegram answers ``can't parse entities`` for an
    unclosed entity, and a body that cannot be parsed fails identically
    on every retry — which is a permanently frozen card, the exact
    failure this renderer just came out of.
    """
    rendered: list[str] = []
    for index, part in enumerate(str(content).split("`")):
        if index % 2:
            # Between two backticks. An empty one is an unpaired
            # delimiter in the source; emitting `` `` `` would open an
            # empty entity, so drop it instead.
            if part:
                inner = part.replace("\\", "\\\\").replace("`", "\\`")
                rendered.append(f"`{inner}`")
            continue
        pieces = part.split(_LARK_BOLD)
        if len(pieces) % 2 == 0:
            rendered.append(escape_markdown_v2(part))  # odd count: unpaired
            continue
        for i, piece in enumerate(pieces):
            escaped = escape_markdown_v2(piece)
            rendered.append(f"*{escaped}*" if i % 2 else escaped)
    return "".join(rendered)


def _card_text_runs(card: dict) -> list:
    """Every text run a Feishu card holds, in reading order.

    Feishu cards put their content in ``body.elements`` (Card JSON
    2.0). Until 2026-10-11
    this renderer read ``card["sections"]`` instead — a key nothing in
    this repo has ever written (``notifications/cards.py`` builds
    ``elements``; only two test fixtures ever built ``sections``). The
    loop therefore never executed, every render was the title line and
    nothing else, and because the title only changes when the phase
    does, :func:`_push_to_telegram` handed Telegram the same body
    forever: ``400 Bad Request: message is not modified`` on every push
    and a mirror frozen at the last phase transition.

    2026-12-28: the walk itself moved into
    :func:`notifications.cards.card_text_runs` — the card's own
    module knows its own shape, and the mirror must not know it twice.
    The card now speaks Card JSON 2.0, so the body is under
    ``body.elements``, and the sections that are FOLDED
    (``collapsible_panel``) still carry their text: Telegram has no
    folding, so everything the card says reaches the mirror.

    ``cards.py`` emits three component tags and no others:

    * ``div`` — one ``text`` node, whose ``content`` is lark_md;
    * ``markdown`` — the content itself;
    * ``collapsible_panel`` — its header, then the components inside.

    Anything else is skipped rather than guessed at. A card that grows
    a ``button`` or a ``column_set`` should lose that element in the
    mirror, not render a repr of its raw dict.
    """
    return card_text_runs(card)


def _render_card_as_markdown(card: dict, plan_id: str) -> str:
    """Flatten a Feishu card dict into a single Markdown text block.

    Telegram has no concept of an interactive card — its closest
    equivalent is a ``sendMessage`` body with MarkdownV2 formatting.
    We use ``card["header"]["title"]["content"]`` as the title line
    and join every text run of every element (see
    :func:`_card_text_runs`) into the body. Elements with no text
    content are skipped.

    This is intentionally lossy (Telegram can't render Feishu
    status colours, clickable buttons, etc.); the goal is "the
    operator sees the same headline content in Telegram as in
    Feishu", not a pixel-perfect mirror. The full structured card
    remains available in Feishu; Telegram is a notification mirror.

    The returned string is a **valid MarkdownV2 body**: every piece of
    card content is escaped here, and the emphasis markers this
    function adds itself — the title's ``*``, the tag's ``_``, and the
    ``*`` of a converted ``**bold**`` — are the only unescaped ones.
    The transport sends the text verbatim (with ``parse_mode=MarkdownV2``)
    and cannot do this for us — it has no way to tell the emphasised
    title from a ``*`` that is content, and Telegram rejects the whole
    message with HTTP 400 on one unescaped reserved character.
    """
    lines: list[str] = []
    header = card.get("header") or {}
    title = (header.get("title") or {}).get("content")
    if title:
        lines.append(f"*{escape_markdown_v2(str(title))}*")
    plan_id_tag = card.get("plan_id_tag")
    if plan_id_tag and plan_id_tag != title:
        lines.append(f"_{escape_markdown_v2(str(plan_id_tag))}_")

    for run in _card_text_runs(card):
        lines.append(_escape_lark_text(run))

    if not lines:
        # Last-ditch: emit the plan_id so the operator sees
        # *something* in Telegram even if the card builder
        # produced a fully-empty dict (shouldn't happen, but
        # better than a silent empty message).
        lines.append(f"(empty card) plan_id={escape_markdown_v2(plan_id)}")

    rendered = "\n\n".join(lines)
    if len(rendered) > MAX_MESSAGE_CHARS:
        # Telegram rejects anything longer than 4096 characters, and a
        # rejected push is worse than a truncated one: the operator sees
        # nothing at all. Cut on the character boundary and say so.
        cut = rendered[: MAX_MESSAGE_CHARS - 1]
        # Never end on a dangling escape. The cut can land between a
        # backslash and the character it escapes, and a trailing escape
        # with nothing to escape is itself a parse error — which would
        # make this exact body fail on every retry, forever.
        trailing = len(cut) - len(cut.rstrip("\\"))
        if trailing % 2 == 1:
            cut = cut[:-1]
        rendered = cut + "…"
    return rendered


# ---------------------------------------------------------------------------
# Notifier
# ---------------------------------------------------------------------------


#: Minimum interval between two pushes **of the same card**.
#:
#: The gate is per-plan, never global: each ``PlanCardState`` carries its
#: own ``last_push_ts``, so plan A being throttled never delays plan B.
#: One push per card per minute is the intended cadence.
#:
#: The 1.0s floor that ``917ba66`` (event-driven push replaces polling
#: bridge, 2026-09-06) left behind was sized for "don't hammer the API
#: from the new event path", not for per-card throttling. 60.0 restores
#: the 1/minute cadence; use the ``min_interval_seconds`` kwarg to
#: tighten it in tests.
DEFAULT_MIN_INTERVAL_SECONDS: float = 60.0


#: How long a worker may run with the card unchanged before the notifier
#: forces a refresh anyway.
#:
#: The fingerprint dedup is what keeps the chat quiet, and it is also
#: what made the card lie by omission: any phase whose progress does not
#: alter a single rendered field produces byte-identical rebuilds, every
#: one of which is discarded. A round's judgment phase is the case that
#: matters — it walks the VPs one at a time over a period long enough
#: that an operator watching the card assumes it has hung.
#:
#: 5 minutes is chosen against the slowest useful signal: the operator
#: watching a card wants to know a long job is still alive well before
#: they start wondering whether it hung. It is a ceiling on staleness,
#: not a cadence — a plan whose card IS changing pushes at its own rate
#: and never consults this.
DEFAULT_STALE_REFRESH_SECONDS: float = 300.0


class FeishuNotifier:
    """Subscribes to ``STATE_EVENT_BUS`` and pushes cards to Feishu.

    Constructor does NOT touch the network — it only stores config
    and registers the bus subscriber. ``.start()`` is the side-
    effecting call (spawns the worker thread and emits the startup
    sweep).
    """

    def __init__(
        self,
        coalesce_seconds: float = 5.0,
        min_interval_seconds: float = DEFAULT_MIN_INTERVAL_SECONDS,
        backend_base_url: str = DEFAULT_BACKEND_BASE,
        stale_refresh_seconds: float = DEFAULT_STALE_REFRESH_SECONDS,
    ) -> None:
        self._coalesce_seconds = coalesce_seconds
        self._min_interval_seconds = min_interval_seconds
        self._stale_refresh_seconds = stale_refresh_seconds
        self._backend_base = backend_base_url

        # Per-plan state. Lock guards mutations to this dict AND
        # to the contained PlanCardState objects (the worker is
        # the only writer; the bus handler is the only reader).
        self._states_lock = threading.RLock()
        self._states: Dict[str, PlanCardState] = {}

        # Bounded queue to absorb burst events without unbounded
        # memory growth. 1024 should fit any realistic burst
        # (40-task plans produce ~40 events in a tight loop; 1024
        # covers ~25 plans bursting at once).
        self._queue: "queue.Queue[StateEvent]" = queue.Queue(maxsize=1024)
        self._queue_dropped = 0

        # 2026-09-14 (execution-phase card frozen at "正在跑 tasks"
        # for 30+ min): the executor runs as a
        # SUBPROCESS, so its STATE_EVENT_BUS publishes land in the
        # subprocess's own in-process bus and never reach this
        # server's notifier. Watch the one file the executor MUST
        # rewrite on every task-status flip — ``tasks.json`` in its
        # project_dir — and synthesize a refresh event when its
        # mtime/size moves. Downstream gates (60 s min_interval +
        # fingerprint dedup) already suppress no-op pushes.
        # plan_id -> (st_mtime_ns, st_size) last observed.
        self._exec_watch: Dict[str, Tuple[int, int]] = {}
        # Counter: synthetic events enqueued by the watch (surfaced
        # in /api/debug/notifications).
        self._exec_watch_refreshes = 0
        # 2026-12-22 (the card lagged the round by minutes): the exec
        # watch only sees the EXECUTOR's state, so while a verification
        # round runs — executor idle, round judging and running VPs —
        # the execution fingerprint does not move and the card keeps
        # whatever the round last painted.  The stale watchdog was the
        # only thing that could repaint it, and it waits five minutes.
        # This watch polls the ROUND's own progress instead, so the card
        # follows the round at the min-interval's pace.
        # plan_id -> the verification fingerprint last observed.
        self._verif_watch: Dict[str, Tuple[Any, ...]] = {}
        self._verif_watch_refreshes = 0
        self._stale_refreshes = 0
        # 2026-11-30: the plans whose held push is waiting on disk
        # (a push the min-interval gate deferred before the last
        # restart).  The scan runs ONCE — the first deferred flush
        # adopts them, and from then on they live in ``_states``.
        self._pending_scan_done = False

        # Worker thread lifecycle.
        self._stop_event = threading.Event()
        self._worker: Optional[threading.Thread] = None

        # Feishu client. Created lazily in start() because the
        # constructor imports lark_oapi, which may not be installed
        # in every test environment.
        self._client: Optional[FeishuClient] = None
        self._disabled_reason: Optional[str] = None

        # Counters for /api/debug/notifications.
        self._deduped = 0
        self._pushes_ok = 0
        self._pushes_failed = 0
        self._self_heals = 0
        self._telegram_pushes_ok = 0
        self._telegram_pushes_failed = 0
        # 2026-09-14: number of rebuilds dropped because the plan had
        # nothing to render (see ``_has_operator_content``).
        self._empty_skipped = 0
        # 2026-09-07: log the "telegram disabled because env missing"
        # event at most once per process. Without this guard the
        # worker would emit the same line on every dirty plan tick,
        # turning the access log into a Telegram-channel wall of
        # noise for any operator who simply hasn't set the env.
        self._telegram_disabled_logged = False
        self._last_error: Optional[Dict[str, Any]] = None
        self._last_error_lock = threading.Lock()

    # ------------------------------------------------------------------
    # Lifecycle
    # ------------------------------------------------------------------

    def start(self) -> None:
        """Spawn the worker thread and emit the startup sweep.

        Safe to call exactly once. Re-calling is a no-op so the
        lifespan startup/restart handshake doesn't have to track
        state. If the Feishu client fails to construct (missing
        lark-oapi, missing env), the notifier logs ERROR and stays
        inert — ``_disabled_reason`` is set and ``stats()`` shows
        ``enabled=False``.
        """
        if self._worker is not None:
            return

        try:
            self._client = FeishuClient()
        except FeishuUnavailable as exc:
            self._disabled_reason = str(exc)
            logger.error(
                "[feishu_notifier] disabled at startup: %s", exc,
            )
            # Still register the bus subscriber so the worker
            # can keep consuming events (we'll just log them
            # and never push) — this surfaces "we received N
            # events but couldn't push them" in stats().
            self._register_subscriber()
            self._worker = threading.Thread(
                target=self._worker_loop,
                name="feishu-notifier",
                daemon=True,
            )
            self._worker.start()
            return
        except Exception:
            logger.exception("[feishu_notifier] unexpected error at start")
            return

        self._register_subscriber()
        self._worker = threading.Thread(
            target=self._worker_loop,
            name="feishu-notifier",
            daemon=True,
        )
        self._worker.start()

        # Startup sweep: enqueue one plan_phase_changed per active
        # plan so the operator sees a fresh card after every server
        # restart. The fingerprint dedup will short-circuit plans
        # whose content hasn't changed since the last push.
        #
        # 2026-09-16（搁浅在「执行中」的卡片）: 也扫**卡片相对
        # 自身状态已过期**的计划。一个执行被 server 重启打断的计划，会被
        # shutdown 终止子进程、DB 照常写成终态，但**没有事件去推卡片** —— 飞书
        # 就永远停在打断前那一版。sweep 只覆盖"正在干活儿"的计划，正好漏掉它。
        #
        # 判据收得很紧（终态 + 推过 + last_push_ts < updated_at），不是"弹历史
        # 卡片"（那条 2026-09-06 的反馈仍然成立）—— 见 list_stranded_card_plan_ids。
        sweep_ids = set(list_active_plan_ids())
        try:
            sweep_ids |= set(list_stranded_card_plan_ids())
        except Exception:
            logger.exception(
                "[feishu_notifier] startup sweep: "
                "list_stranded_card_plan_ids failed"
            )
        for plan_id in sorted(sweep_ids):
            self._enqueue_event(StateEvent(
                kind=KIND_PLAN_PHASE_CHANGED,
                plan_id=plan_id,
                payload={"sub_kind": "startup_sweep"},
            ))

        logger.info("[feishu_notifier] started (coalesce=%.1fs, min_interval=%.1fs)",
                    self._coalesce_seconds, self._min_interval_seconds)

    def stop(self, timeout: float = 5.0) -> None:
        """Signal the worker to drain pending events and exit."""
        self._stop_event.set()
        if self._worker is not None:
            self._worker.join(timeout=timeout)
            if self._worker.is_alive():
                logger.warning("[feishu_notifier] worker did not exit within %.1fs",
                               timeout)
        logger.info(
            "[feishu_notifier] stopped (pushes_ok=%d, push_failed=%d, deduped=%d)",
            self._pushes_ok, self._pushes_failed, self._deduped,
        )

    def _register_subscriber(self) -> None:
        from .state_events import STATE_EVENT_BUS
        STATE_EVENT_BUS.subscribe(self._on_event)

    # ------------------------------------------------------------------
    # Bus handler (called on FastAPI request / executor threads)
    # ------------------------------------------------------------------

    def _on_event(self, event: StateEvent) -> None:
        """Enqueue an incoming event. Never raises — ``publish_safe``
        already wraps the bus call, but we belt-and-suspenders."""
        try:
            self._queue.put_nowait(event)
        except queue.Full:
            self._queue_dropped += 1
            logger.warning(
                "[feishu_notifier] queue full; dropped event kind=%s plan=%s",
                event.kind, event.plan_id,
            )

    def _enqueue_event(self, event: StateEvent) -> None:
        """Same as ``_on_event`` but used by startup sweep."""
        self._on_event(event)

    # ------------------------------------------------------------------
    # Worker loop (runs on its own thread)
    # ------------------------------------------------------------------

    def _worker_loop(self) -> None:
        """Drain events into per-plan dirty sets; rebuild + push.

        Algorithm (called every ``coalesce_seconds`` tick):

        1. Drain everything currently in the queue into a
           ``dict[plan_id, set[event_kind]]``. This is the
           "trailing-edge coalescing" — 40 events for the same
           plan collapse into one rebuild.
        2. For each dirty plan: try to load + rebuild its card.
        3. Skip if the plan is ``permanently_disabled`` (no chat_id).
        4. Skip if ``now - last_push_ts < min_interval_seconds`` —
           but DEFER the plan: the kinds are recorded on the plan's
           card state and ``_flush_deferred`` re-pushes the plan on
           a later tick, once the window has expired.  Nothing is
           dropped (2026-11-30: a held card was a lost card).
        5. Else: rebuild, fingerprint, dedup, push.
        """
        while not self._stop_event.is_set():
            tick_start = time.time()
            try:
                self._watch_execution_progress()
                self._watch_verification_progress()
                self._watch_stale_cards()
                self._drain_and_push()
                # 2026-11-30: the plans whose update the min-interval
                # gate held back.  This runs on every tick, so the
                # deferred push lands on the first tick after the
                # window closes — with no new event to trigger it.
                self._flush_deferred()
            except Exception:
                logger.exception("[feishu_notifier] tick failed")

            # Sleep until next tick OR stop.
            elapsed = time.time() - tick_start
            remaining = self._coalesce_seconds - elapsed
            if remaining > 0:
                self._stop_event.wait(timeout=remaining)

        # Drain on shutdown: process whatever's left in the queue.
        logger.info("[feishu_notifier] draining %d pending events on shutdown",
                    self._queue.qsize())
        try:
            self._drain_and_push(final_flush=True)
            # The shutdown flush bypasses the throttle for the plans
            # that still have events; the deferred ones get the same
            # treatment, so a held card is not lost to a restart.
            self._flush_deferred(force=True)
        except Exception:
            logger.exception("[feishu_notifier] final drain failed")

    def _adopt_persisted_pending(self) -> None:
        """Adopt the plans whose held push survived the last restart.

        The held push is recorded on the plan's card state, i.e. on
        disk — so a restart has to find it again, or the card is lost
        exactly when the server is restarted.  The scan runs once: the
        plans it finds join ``_states``, and from then on the ordinary
        in-memory bookkeeping owns them.
        """
        if self._pending_scan_done:
            return
        self._pending_scan_done = True
        try:
            plan_ids = list_plan_ids_with_pending_card_state()
        except Exception:
            logger.exception(
                "[feishu_notifier] could not scan for held pushes"
            )
            return
        if not plan_ids:
            return
        with self._states_lock:
            for plan_id in plan_ids:
                if plan_id in self._states:
                    continue
                state = _load_card_state(plan_id)
                if state.chat_id is None:
                    state.chat_id = _resolve_chat_id(plan_id)
                self._states[plan_id] = state
        logger.warning(
            "[feishu_notifier] adopted %d plan(s) with a held push",
            len(plan_ids),
        )

    def _flush_deferred(self, force: bool = False) -> None:
        """Re-push the plans whose update the min-interval gate held back.

        The min-interval gate is a THROTTLE, not a filter: an update
        that arrives inside the window belongs at the end of the
        window, not nowhere.  The skip branch records what was held
        back on the plan's card state (``pending_kinds`` /
        ``pending_phase``); this method is what delivers it.

        It runs on every tick, so the deferred push happens on the
        first tick after the window expires — no new event is needed.
        That is the point: the plan that needs the card most is the
        one that goes quiet right afterwards (a plan that has just
        ended sends no further events).

        ``force`` ignores the window: it is used by the shutdown
        flush, which already bypasses the throttle for the plans
        that still have events.
        """
        self._adopt_persisted_pending()
        now = time.time()
        due: List[Tuple[str, Set[str], Optional[str]]] = []
        with self._states_lock:
            for plan_id, state in self._states.items():
                if not state.pending_kinds:
                    continue
                if state.permanently_disabled:
                    # No chat id — this plan can never be pushed.
                    state.pending_kinds = []
                    state.pending_phase = None
                    _save_card_state(state)
                    continue
                last = state.last_push_ts
                if (
                    not force
                    and last is not None
                    and (now - last) < self._min_interval_seconds
                ):
                    # Still inside the window — wait for it.
                    continue
                due.append((
                    plan_id, set(state.pending_kinds), state.pending_phase,
                ))
                state.pending_kinds = []
                state.pending_phase = None
                _save_card_state(state)

        for plan_id, kinds, phase in due:
            try:
                self._handle_plan(
                    plan_id, kinds, final_flush=False, phase_hint=phase,
                )
            except Exception:
                # Put the work back: a failed deferred push must not
                # silently swallow the update it was carrying.
                logger.exception(
                    "[feishu_notifier] deferred push for plan=%s failed",
                    plan_id,
                )
                with self._states_lock:
                    state = self._states.get(plan_id)
                    if state is not None:
                        state.pending_kinds = sorted(
                            set(state.pending_kinds) | kinds
                        )
                        state.pending_phase = phase or state.pending_phase
                        _save_card_state(state)

    def _watch_execution_progress(self) -> None:
        """Detect executor progress by polling each active plan's *state*.

        2026-09-14 (the card froze mid-execution):
        during the ``executing`` window the card went stale because the
        executor is a separate process — its bus events never reach this
        notifier. That is true of bus events; it is NOT true of state.
        Every status flip the executor makes lands in the shared SQLite
        store, and ``/api/execution/{id}/progress`` is the read model
        over it (disk DAG + runtime overlay). So this watch polls that
        state and enqueues a synthetic ``plan_phase_changed`` when it
        actually moved; the existing min-interval (60 s) and
        fingerprint-dedup gates keep unchanged cards from pushing.

        2026-09-17 — this used to stat ``{project_dir}/tasks.json``
        instead. Two things were wrong with that:

          * **Wrong file.** ``project_dir`` is the target repository,
            but the executor's ``--tasks-file`` is
            ``plans/<plan_id>/tasks.json``. On an earlier plan the
            probe watched the wrong ``tasks.json`` — one that had gone
            stale while the real one changed on every flip — so the card
            froze for the whole task and showed no in-progress task.
          * **A proxy, and a fragile one.** The file's *content* carries
            no runtime state at all (``save_tasks`` writes static fields
            only). Its mtime moved purely because ``update_task_status``
            happens to call ``save_tasks()`` unconditionally. Any future
            "content unchanged → skip the write" optimisation would kill
            the probe silently — the same failure mode, one layer down.

        Comparing the state itself removes both: no path resolution, no
        mtime, no dependence on a side effect. The fingerprint includes
        the in-progress task id, so a task *starting* is a change too
        (that is what makes the card's "current task" line catch up).

        First sight of a plan records the baseline WITHOUT enqueuing
        (the startup sweep already pushes one fresh card per active
        plan; a baseline enqueue would double it).
        """
        try:
            plan_ids = list_active_plan_ids()
        except Exception:
            logger.exception(
                "[feishu_notifier] exec watch: list_active_plan_ids failed"
            )
            return
        for plan_id in plan_ids:
            try:
                progress = fetch_execution_progress(
                    plan_id, base_url=self._backend_base,
                )
                # 2026-11-14: a plan that is started AGAIN must get a
                # NEW card, not an in-place edit of the card that
                # describes the finished run. The rotation check runs
                # BEFORE the fingerprint baseline so it is independent
                # of whether the task list happens to look the same.
                self._maybe_rotate_card_for_restart(plan_id, progress)
                sig = self._execution_state_fingerprint(progress)
                if sig is None:
                    # No readable state yet — retry next tick.
                    continue
            except Exception:
                # Unreachable backend / unreadable progress — next
                # tick retries. Never let the watch kill the tick.
                continue
            prev = self._exec_watch.get(plan_id)
            self._exec_watch[plan_id] = sig
            if prev is None or prev == sig:
                continue
            self._exec_watch_refreshes += 1
            logger.info(
                "[feishu_notifier] exec watch: state changed for "
                "plan=%s — scheduling card refresh", plan_id,
            )
            self._enqueue_event(StateEvent(
                kind=KIND_PLAN_PHASE_CHANGED,
                plan_id=plan_id,
                payload={"sub_kind": "exec_progress_watch"},
            ))

    def _watch_verification_progress(self) -> None:
        """Detect verification-round progress by polling each active
        plan's verification progress.

        2026-12-22 (the card lagged the round by minutes): the exec
        watch above sees the EXECUTOR's state only.  While a
        verification round runs — the executor idle, the round
        judging verdicts and running VPs — that state does not move,
        so the exec watch has nothing to report and the card keeps
        whatever the round last painted.  The stale watchdog was the
        only thing left that could repaint it, and it waits five
        minutes: the operator watched the page count the VPs pass
        while the card still showed the count from before the round
        warmed up.

        The round's own state IS readable — ``/api/verification/{id}/
        progress`` — and the card is built from exactly that payload
        (the plan-status payload embeds the same handler's answer), so
        polling it and enqueuing a refresh when it MOVES brings the
        card up to the round's pace.  The existing min-interval (60 s)
        and fingerprint-dedup gates keep an unchanged card from being
        pushed, so the cost is one rebuild per minute while the round
        runs, and nothing at all when it does not.

        First sight of a plan records the baseline WITHOUT enqueuing —
        the startup sweep already pushed one fresh card per active
        plan; a baseline enqueue would double it.
        """
        try:
            plan_ids = list_active_plan_ids()
        except Exception:
            logger.exception(
                "[feishu_notifier] verif watch: list_active_plan_ids failed"
            )
            return
        for plan_id in plan_ids:
            try:
                progress = fetch_verification_progress(
                    plan_id, base_url=self._backend_base,
                )
                sig = self._verification_state_fingerprint(progress)
                if sig is None:
                    # The round has not started yet (the endpoint
                    # answers 404 for that) — retry next tick.
                    continue
            except Exception:
                # Unreadable progress — next tick retries.  Never let
                # the watch kill the tick.
                continue
            prev = self._verif_watch.get(plan_id)
            self._verif_watch[plan_id] = sig
            if prev is None or prev == sig:
                continue
            self._verif_watch_refreshes += 1
            logger.info(
                "[feishu_notifier] verif watch: round state changed for "
                "plan=%s — scheduling card refresh", plan_id,
            )
            self._enqueue_event(StateEvent(
                kind=KIND_PLAN_PHASE_CHANGED,
                plan_id=plan_id,
                payload={"sub_kind": "verif_progress_watch"},
            ))

    @staticmethod
    def _verification_state_fingerprint(
        progress: Optional[Dict[str, Any]],
    ) -> Optional[Tuple[Any, ...]]:
        """Reduce a verification progress payload to what the card reads.

        Returns ``None`` when the payload carries no verification state
        at all (nothing to compare), otherwise a comparable tuple of the
        facts the card renders: the round's status and number, the
        aggregate counts, the VP in flight, the per-VP statuses, the
        round's activity, the three verdict lists and the cross-round
        reuse judgement.

        The verdict lists are compared as SORTED tuples of their ids:
        the endpoint may hand them back in a different order, and an
        order change is not progress — but a VP moving from "completed"
        to "failed" is, and a length-only comparison would miss it.
        """
        if not isinstance(progress, dict) or not progress:
            return None
        counts = progress.get("counts")
        counts_sig = tuple(sorted(
            (str(k), int(v)) for k, v in counts.items()
            if isinstance(v, int)
        )) if isinstance(counts, dict) else ()
        vps = progress.get("vps")
        vp_pairs = tuple(sorted(
            (str(v.get("id")), str(v.get("status") or ""))
            for v in (vps if isinstance(vps, list) else [])
            if isinstance(v, dict) and v.get("id")
        ))
        current = progress.get("current_vp")
        if isinstance(current, dict):
            current_id = str(current.get("id") or "")
        else:
            current_id = str(current or "")
        activity = progress.get("activity")
        activity_sig = (
            (
                str(activity.get("kind") or ""),
                str(activity.get("vp_id") or ""),
                str(activity.get("label") or ""),
            )
            if isinstance(activity, dict) else ("", "", "")
        )
        reuse = progress.get("reuse")
        reuse_counts = reuse.get("counts") if isinstance(reuse, dict) else None
        reuse_sig = tuple(sorted(
            (str(k), int(v)) for k, v in reuse_counts.items()
            if isinstance(v, int)
        )) if isinstance(reuse_counts, dict) else ()
        try:
            round_no = int(progress.get("verification_round") or 0)
        except (TypeError, ValueError):
            round_no = 0
        return (
            str(progress.get("verification_status") or ""),
            round_no,
            counts_sig,
            current_id,
            vp_pairs,
            activity_sig,
            _sorted_ids(progress.get("completed_vps")),
            _sorted_ids(progress.get("failed_vps")),
            _sorted_ids(progress.get("skipped_vps")),
            reuse_sig,
        )

    def _maybe_rotate_card_for_restart(
        self, plan_id: str, progress: Any,
    ) -> bool:
        """Rotate the card when the plan has been started AGAIN.

        ``POST /api/execution/{plan_id}/start`` writes a fresh
        ``started_at`` on every call, so a changed ``started_at`` in
        the progress payload means "this plan is running again". The
        card that is live in the chat describes the PREVIOUS run —
        its phase, its task list, its verdict are all stale — so
        editing it in place would tell the operator that the old run
        is still going. Instead the persisted message ids are
        cleared, which makes the next push take the "no message id
        yet" branch and send a FRESH card for the new run.

        Only a previous run that truly ENDED earns a new card
        -----------------------------------------------------
        2026-11-30（修复轮重新拉起执行器，聊天里多弹了两张卡）: a
        changed ``started_at`` does NOT always mean a new run.  The
        repair round after ``verification_failed`` re-dispatches the
        executor through the same start path, so ``started_at`` moves
        while the SAME work continues.  The operator's rule for a new
        card is "the plan was (re)started" — a repair round is not one.

        So the rotation also requires the previous run to have ENDED:
        ``state.last_terminal_phase`` must be in ``RUN_ENDED_PHASES``
        (``completed`` / ``failed`` / ``stopped`` /
        ``postprocess_failed`` / ``archived``).  ``verification_failed``
        is a STAGE ending — the repair round follows it — and ``None``
        means no ending was ever observed; both keep the live card and
        only advance the ``started_at`` baseline.  A failure card for
        the stage is still wanted — it is written into the live card
        in place — just not a SECOND card when the repair round
        resumes the same run.

        The rotation is what makes the card correct; the fresh card
        itself comes from the existing push path (see
        ``_push_to_feishu`` / ``_push_to_telegram``) — no special
        case is added there.

        2027-01-01: the OLD card is retired on the way out.  It used
        to be left in the chat exactly as it was — frozen on whatever
        frame it happened to be on, most often a blue 「🔧 修复执行中」
        that reads as "this plan is running" — so a plan with 51 cards
        left 51 stale frames behind and the operator could not tell
        which one was live.  The old card is patched into a grey
        「🗄 旧卡片」 that says it belongs to an earlier run (see
        ``_retire_replaced_card``).  That is best-effort and it never
        delays the rotation: the new run's card goes out either way.

        Returns True when a rotation happened (and the caller gets a
        ``plan_restarted`` event queued).
        """
        if not isinstance(progress, dict):
            return False
        raw = progress.get("started_at")
        if raw is None:
            # No execution stamp in this payload — nothing to compare
            # against. Keep the pre-existing behaviour.
            return False
        started_at = str(raw).strip()
        if not started_at:
            return False

        # The ids of the card that is about to be replaced.  Set inside
        # the lock below; ``None`` here means "there was no card to
        # retire" (a plan whose first push never landed).
        old_message_id: Optional[str] = None
        old_telegram_message_id: Optional[str] = None

        try:
            with self._states_lock:
                state = self._states.get(plan_id)
                if state is None:
                    state = _load_card_state(plan_id)
                    if state.chat_id is None:
                        # Same resolution ``_handle_plan`` does for a
                        # plan it has never seen: without it the plan
                        # would be treated as "no chat id" and be
                        # disabled permanently.
                        state.chat_id = _resolve_chat_id(plan_id)
                    self._states[plan_id] = state

                prev = state.last_execution_started_at
                if prev is None:
                    # First sighting of this plan — record the baseline
                    # only. The startup sweep already pushed a card;
                    # rotating here would throw that card away.
                    state.last_execution_started_at = started_at
                    _save_card_state(state)
                    return False
                if prev == started_at:
                    # Same execution — the card is still the right one.
                    return False

                if state.last_terminal_phase not in RUN_ENDED_PHASES:
                    # 2026-11-30（修复轮不该旋转卡片）: a changed
                    # ``started_at`` with no ENDED run behind it is an
                    # internal re-dispatch — typically the repair round
                    # after ``verification_failed`` — so the same work
                    # continues and the live card is still the right
                    # card. Only the baseline moves; nothing is
                    # rotated and no ``plan_restarted`` event is sent.
                    # (``None`` lands here too: no ending observed means
                    # no proof that this is a NEW run.)
                    state.last_execution_started_at = started_at
                    _save_card_state(state)
                    logger.info(
                        "[feishu_notifier] exec watch: plan=%s was started "
                        "again (started_at %s -> %s) while the previous run "
                        "had not ended (last_terminal_phase=%s) — keeping "
                        "the card",
                        plan_id, prev, started_at,
                        state.last_terminal_phase,
                    )
                    return False

                # A new execution: the live card belongs to the old run.
                #
                # 2027-01-01: the old card is **retired** before it is
                # forgotten — it is patched into a grey 「🗄 旧卡片」 so
                # the chat does not keep a frozen frame that reads as
                # "this plan is running" (the usual last frame was a
                # blue 「🔧 修复执行中」).  The ids are captured HERE,
                # inside the lock, because they are the state the
                # lock protects; the network call that retires them
                # happens after the lock is released (see
                # ``_retire_replaced_card``).
                old_message_id = state.message_id
                old_telegram_message_id = state.telegram_message_id
                state.message_id = None
                state.telegram_message_id = None
                state.last_fingerprint = None
                state.last_execution_started_at = started_at
                # The run that is starting now is not the run that
                # ended, so the ending recorded for the old run must
                # not be read as the ending of the NEW run. Cleared
                # here, and a non-terminal phase clears it again
                # (``_note_terminal_phase``).
                state.last_terminal_phase = None
                _save_card_state(state)
        except Exception:
            # Persistence failure must not break the watch — the next
            # tick retries. Never let this kill the tick.
            logger.exception(
                "[feishu_notifier] exec watch: card rotation failed for "
                "plan=%s", plan_id,
            )
            return False

        # The rotation is done; the old card is now the only thing
        # standing between the chat and a card that lies about being
        # live.  Retiring it is best-effort: a failure here is logged
        # and nothing else — the rotation itself has already happened,
        # and the new run's card must not wait for it.
        self._retire_replaced_card(
            plan_id, old_message_id, old_telegram_message_id,
        )

        logger.warning(
            "[feishu_notifier] exec watch: plan=%s was started again "
            "(started_at %s -> %s) — rotating the card", plan_id, prev,
            started_at,
        )
        self._enqueue_event(StateEvent(
            kind=KIND_PLAN_RESTARTED,
            plan_id=plan_id,
            payload={"sub_kind": "execution_restarted"},
        ))
        return True

    def _retire_replaced_card(
        self,
        plan_id: str,
        message_id: Optional[str],
        telegram_message_id: Optional[str],
    ) -> None:
        """Retire the card the PREVIOUS run left in the chat.

        2027-01-01: a plan that is started again gets a NEW card, and
        the old one used to stay in the chat exactly as it was — frozen
        on whatever frame it happened to be on, most often a blue
        「🔧 修复执行中」 that reads as "this plan is running".  With
        51 cards for one plan (and 846 across the tree), the operator
        had no way to tell which card was the live one.

        So the old card is patched into a grey 「🗄 旧卡片」 that says
        it belongs to an earlier run and is no longer updated.  Both
        channels are retired the same way: the Feishu card through
        ``update_message``, the Telegram mirror through an edit.

        **Best effort, and it must stay that way.**  A failure here
        (the card expired, the transport is down, the message was
        deleted) is logged and nothing more: the rotation has already
        happened, and the new run's card must not wait for a cosmetic
        edit of a card that is already history.  Nothing here raises.

        The network calls happen OUTSIDE ``_states_lock`` — the lock
        protects the state, and a card edit must not hold it for the
        length of an HTTP round trip.
        """
        if not message_id and not telegram_message_id:
            return

        if message_id:
            self._retire_feishu_card(plan_id, message_id)
        if telegram_message_id:
            self._retire_telegram_message(plan_id, telegram_message_id)

    def _retire_feishu_card(self, plan_id: str, message_id: str) -> None:
        """Patch one Feishu card into the retired form. Never raises."""
        if self._client is None:
            # Feishu is disabled in this process: there is nothing to
            # patch, and nothing to complain about either.
            return
        try:
            payload = json.dumps(
                card_payload(build_retired_card(plan_id)),
                ensure_ascii=False,
            )
            result = self._client.update_message(message_id, payload)
        except Exception:
            logger.exception(
                "[feishu_notifier] retiring the old card %s for plan=%s "
                "raised; the rotation itself is unaffected",
                message_id, plan_id,
            )
            return
        if result == UPDATE_OK:
            logger.warning(
                "[feishu_notifier] retired the old card %s for plan=%s",
                message_id, plan_id,
            )
            return
        # ``UPDATE_GONE`` (the card is already dead) and
        # ``UPDATE_TRANSIENT`` (a rate limit, a 5xx — the card may well
        # still be alive) are both logged and dropped.  There is
        # nothing to retry here: the card is history either way, and a
        # retry loop would only add traffic to a card nobody reads.
        logger.warning(
            "[feishu_notifier] could not retire the old card %s for "
            "plan=%s (update_message=%s); the rotation is unaffected",
            message_id, plan_id, result,
        )

    def _retire_telegram_message(
        self, plan_id: str, telegram_message_id: str,
    ) -> None:
        """Edit one Telegram message into the retired form. Never raises.

        The edit is done through ``edit_telegram_message_outcome``
        rather than ``send_or_edit_telegram``: the latter FALLS BACK
        to sending a fresh message when the edit fails, and a fresh
        "old card" message at the bottom of the chat is the opposite of
        what this is for.
        """
        if not _telegram_channel_provisioned(plan_id):
            return
        try:
            chat_id = _resolve_telegram_chat_id(plan_id)
            config = load_telegram_config(chat_id)
            rendered = _render_card_as_markdown(
                build_retired_card(plan_id), plan_id,
            )
            outcome = edit_telegram_message_outcome(
                rendered, config, telegram_message_id,
            )
        except Exception:
            logger.exception(
                "[feishu_notifier] retiring the old telegram message %s "
                "for plan=%s raised; the rotation itself is unaffected",
                telegram_message_id, plan_id,
            )
            return
        if outcome == EDIT_EDITED:
            logger.warning(
                "[feishu_notifier] retired the old telegram message %s for "
                "plan=%s", telegram_message_id, plan_id,
            )
            return
        logger.warning(
            "[feishu_notifier] could not retire the old telegram message %s "
            "for plan=%s (edit=%s); the rotation is unaffected",
            telegram_message_id, plan_id, outcome,
        )

    def _note_terminal_phase(
        self, plan_id: str, phase: Any,
    ) -> bool:
        """Record the ending of a plan's run — WITHOUT retiring its card.

        The rule that changed (2026-12-27)
        ----------------------------------
        A plan that reaches a terminal phase (``completed`` / ``failed``
        / ``stopped`` / ``verification_passed`` / ``verification_failed``
        / ``postprocess_failed`` / ``archived``) used to ROTATE its
        card: the persisted message ids were cleared, so the next push
        took the "no message id yet" branch of the existing push path
        and sent a FRESH card at the bottom of the chat.

        The rule now points the other way:

        * a plan that **stops or finishes** must EDIT the card that is
          already in the chat — it keeps the place it has, and no new
          card appears in the chat;
        * a plan that is **started again** must get a NEW card at the
          bottom — so that the plan that is running right now is the
          one at the bottom of the chat.

        So the rotation is gone from this side.  Only
        ``_maybe_rotate_card_for_restart`` posts a new card.

        What is left here is the BOOKKEEPING, and it is not optional:
        ``last_terminal_phase`` says "the run that this card describes
        has ended", and ``_maybe_rotate_card_for_restart`` reads it to
        tell a NEW run (→ new card) from an internal re-dispatch such
        as the repair round after ``verification_failed`` (→ keep the
        card).  Without this record a restart would look like a
        re-dispatch and the running plan would keep the stale card of
        the run that just ended.

        The rules
        ---------
        * **The message ids are NOT touched.**  The card in the chat is
          the card for this run, so the terminal state is written into
          it by the ordinary push path (``update_message`` / the
          Telegram edit) instead of into a new message.
        * **The first sighting of a plan that is ALREADY terminal**
          only records the baseline: a notifier that has just started
          must not read every finished plan in the tree as an ending
          that has just happened.  This is the same rule the restart
          rotation follows, for the same reason.
        * **A non-terminal phase clears** ``last_terminal_phase``, so
          "finished → alive again → finished" records the second ending
          as a new one.
        * **The same ending seen again** records nothing new — the
          watch and the push path both look at the same plan
          repeatedly.  (``verification_passed`` → ``completed`` is two
          sightings of one run's end — the recorded ending simply
          advances to the run's final phase — and it costs ONE card,
          because no ending costs a card any more.)
        * **The restart rotation clears** ``last_terminal_phase``: a
          plan that was started again is running a NEW run, and that
          run's ending is not the ending recorded for the old one.

        Returns True when the plan's run ENDED on this call: the phase
        is terminal, this is not the plan's first sighting, and it
        differs from the ending already recorded.
        """
        key = str(phase or "").strip()
        if not key:
            # Nothing was observed — keep the pre-existing behaviour.
            return False

        try:
            with self._states_lock:
                state = self._states.get(plan_id)
                if state is None:
                    state = _load_card_state(plan_id)
                    if state.chat_id is None:
                        # Same resolution ``_handle_plan`` does for a
                        # plan it has never seen: without it the plan
                        # would be treated as "no chat id" and be
                        # disabled permanently.
                        state.chat_id = _resolve_chat_id(plan_id)
                    self._states[plan_id] = state

                first_sighting = state.last_observed_phase is None
                prev_terminal = state.last_terminal_phase

                changed = False
                if state.last_observed_phase != key:
                    state.last_observed_phase = key
                    changed = True

                if key not in TERMINAL_PHASES:
                    # Not terminal: the plan is alive (or running
                    # again), so a terminal phase seen earlier must not
                    # be read as the ending of the run that is going on
                    # now.
                    if state.last_terminal_phase is not None:
                        state.last_terminal_phase = None
                        changed = True
                    if changed:
                        _save_card_state(state)
                    return False

                if first_sighting:
                    # First time this plan is seen AND it is already
                    # over — record the baseline only.
                    state.last_terminal_phase = key
                    _save_card_state(state)
                    return False

                if prev_terminal == key:
                    # The same ending seen again — idempotent.
                    if changed:
                        _save_card_state(state)
                    return False

                # A NEW ending.  2026-12-27: the card in the chat is
                # NOT retired any more — it is the card for this run,
                # and the terminal state is written into it by the
                # ordinary push path (``update_message`` / the Telegram
                # edit).  What is written here is the RECORD of the
                # ending, which is what the restart rotation reads to
                # tell a new run from an internal re-dispatch.
                state.last_terminal_phase = key
                _save_card_state(state)
        except Exception:
            # Persistence failure must not break the push path — the
            # next tick retries. Never let this kill the tick.
            logger.exception(
                "[feishu_notifier] recording the terminal phase failed "
                "for plan=%s", plan_id,
            )
            return False

        logger.warning(
            "[feishu_notifier] plan=%s reached the terminal phase %s — "
            "the card is edited in place", plan_id, key,
        )
        return True

    def _watch_stale_cards(self) -> None:
        """Force a refresh for any plan whose card has gone quiet while
        a worker is still running.

        The fingerprint dedup suppresses pushes whose rendered content is
        unchanged. That is the right default — without it a busy plan
        re-posts an identical card every coalesce window — but it cannot
        distinguish "nothing is happening" from "something is happening
        that renders to no visible change". A round's judgment phase is
        the case that matters: it walks the VPs one at a time, emitting
        a heartbeat for each, every one of which rebuilds the card and
        every one of which hashes to the value already pushed. The card
        freezes for the whole phase while the watchdog in this same
        process reports that the thread is alive with no VP in flight.

        So: when a plan has a worker in flight and its last push is older
        than ``_stale_refresh_seconds``, ask for a rebuild and let it
        through the dedup. The push that comes out is usually identical
        to the last one — that is the point. The operator sees a live
        "🕐 刷新于" timestamp on a job they are watching instead of a
        card that stopped moving, and if the work really has stalled the
        card will show it.

        Scoped to plans with a worker in flight. A plan that is idle has
        nothing to report, and re-pushing it forever would be exactly
        the spam the dedup exists to prevent.
        """
        if self._stale_refresh_seconds <= 0:
            return
        now = time.time()
        due: List[str] = []
        with self._states_lock:
            for plan_id, state in self._states.items():
                if state.permanently_disabled:
                    continue
                last = state.last_push_ts
                if last is None or (now - last) < self._stale_refresh_seconds:
                    continue
                due.append(plan_id)
        if not due:
            return

        for plan_id in due:
            try:
                with self._states_lock:
                    state = self._states.get(plan_id)
                if state is None or state.permanently_disabled:
                    # Evicted between the scan above and here — the
                    # terminal event closed the plan out from under us.
                    continue
                last_push = state.last_push_ts
                payload = fetch_plan_status(
                    plan_id, base_url=self._backend_base,
                )
            except Exception:
                continue
            if not isinstance(payload, dict):
                continue
            if not (
                payload.get("execution_in_flight")
                or payload.get("verification_in_flight")
            ):
                # The worker finished between the snapshot and now. The
                # terminal event already pushed; nothing to refresh.
                continue
            self._stale_refreshes += 1
            logger.info(
                "[feishu_notifier] stale card for in-flight plan=%s — "
                "forcing a refresh (last push %.0fs ago, threshold %.0fs)",
                plan_id, now - (last_push or now),
                self._stale_refresh_seconds,
            )
            self._enqueue_event(StateEvent(
                kind=KIND_STALE_REFRESH,
                plan_id=plan_id,
                payload={"sub_kind": "stale_watchdog"},
            ))

    @staticmethod
    def _execution_state_fingerprint(
        progress: Optional[Dict[str, Any]],
    ) -> Optional[Tuple[Any, ...]]:
        """Reduce a progress payload to the part that changes on progress.

        Returns ``None`` when the payload carries no task state at all
        (nothing to compare), otherwise a comparable tuple of the
        per-task ``(id, status)`` pairs, the in-progress task id, the
        aggregate counts, and the executor's current activity.
        ``end_ts`` is deliberately excluded: a task that finishes already
        changes ``status``.

        ``current_activity`` is in the signature for the same reason the
        in-progress task id is: without it the watch is blind to every
        window where the executor is working on something that is not a
        task. The refiner is the expensive case — it rewrites the task
        list, so no ``plan_tasks`` row moves for as long as it runs and
        the fingerprint stays identical. That makes the watch emit
        nothing AND leaves the card rendering whatever the previous task
        had left behind: "正在跑 tasks" naming nothing. Keying on
        ``(kind, started_at)`` rather than the kind alone is deliberate —
        two consecutive refines of the same kind must still read as a
        change, or the second is invisible.
        """
        if not isinstance(progress, dict):
            return None
        tasks = progress.get("tasks")
        if not isinstance(tasks, list) or not tasks:
            return None
        status_pairs = tuple(sorted(
            (str(t.get("id")), str(t.get("status")))
            for t in tasks
            if isinstance(t, dict) and t.get("id")
        ))
        current = progress.get("current") or {}
        current_id = str(current.get("id")) if isinstance(current, dict) else ""
        counts = progress.get("counts") or {}
        counts_sig = tuple(sorted(
            (str(k), int(v)) for k, v in counts.items()
            if isinstance(v, int)
        )) if isinstance(counts, dict) else ()
        activity = progress.get("current_activity")
        activity_sig = (
            (str(activity.get("kind")), str(activity.get("started_at")))
            if isinstance(activity, dict) else ("", "")
        )
        return (status_pairs, current_id, counts_sig, activity_sig)


    def _drain_and_push(self, final_flush: bool = False) -> None:
        dirty: Dict[str, Set[str]] = {}
        phases: Dict[str, str] = {}
        while True:
            try:
                ev = self._queue.get_nowait()
            except queue.Empty:
                break
            kinds = dirty.setdefault(ev.plan_id, set())
            kinds.add(ev.kind)
            # The phase the bus reported, when it reported one. The
            # routing CAS publishes the new ``current_phase`` with the
            # event, so the phase that ENDS the plan arrives together
            # with the event that says so — the notifier does not have
            # to go and read it back to know that the plan is over.
            phase = (
                ev.payload.get("phase")
                if isinstance(ev.payload, dict) else None
            )
            if phase:
                phases[ev.plan_id] = str(phase)

        for plan_id, kinds in dirty.items():
            try:
                self._handle_plan(
                    plan_id, kinds, final_flush=final_flush,
                    phase_hint=phases.get(plan_id),
                )
            except Exception:
                logger.exception(
                    "[feishu_notifier] handle_plan %s failed", plan_id,
                )

    def _handle_plan(
        self, plan_id: str, kinds: Set[str], final_flush: bool,
        phase_hint: Optional[str] = None,
    ) -> None:
        with self._states_lock:
            state = self._states.get(plan_id)
            if state is None:
                state = _load_card_state(plan_id)
                if state.chat_id is None:
                    state.chat_id = _resolve_chat_id(plan_id)
                self._states[plan_id] = state

            if state.permanently_disabled:
                return

            # Min-interval gate. Skip unless plan_closed, final flush, or
            # the stale-refresh watchdog. The watchdog is a third bypass
            # because the thing it exists to catch is precisely a long
            # silence: gating it on "enough time passed" would defeat it.
            # A restart is a fourth bypass: the plan was started again,
            # so the card for the previous run must not keep being
            # edited — the new run needs its own card, and it must go
            # out now rather than after the min-interval.
            bypass = (
                KIND_PLAN_CLOSED in kinds
                or KIND_STALE_REFRESH in kinds
                or KIND_PLAN_RESTARTED in kinds
                or final_flush
            )

            # 2026-11-16 (the completion card has to land): the phase
            # the bus reported is read BEFORE the gate, because the
            # gate would otherwise hold the terminal card back for up
            # to a minute — and a plan that has just finished gets no
            # further events, so a held card is a card that never
            # arrives at all.
            #
            # 2026-12-27: a terminal phase no longer ROTATES the card,
            # so it no longer forces a bypass either.  The ending still
            # reaches the card, by the two routes that are already
            # there: ``KIND_PLAN_CLOSED`` bypasses the gate outright,
            # and an update the gate holds is DEFERRED (the kinds and
            # the phase go into ``pending_kinds`` / ``pending_phase``
            # and ``_flush_deferred`` delivers it on a later tick —
            # never dropped).  Either way the card that is already in
            # the chat is edited in place; no new card goes out.
            if phase_hint:
                self._note_terminal_phase(plan_id, phase_hint)

            if (
                not bypass
                and state.last_push_ts is not None
                and (time.time() - state.last_push_ts) < self._min_interval_seconds
            ):
                # 2026-11-30 (a held card must not be a lost card):
                # the gate used to DROP the update.  The comment
                # below it claimed the next tick would re-try this
                # plan, but nothing recorded that there was anything
                # to re-try, and the plan that needs the card most is
                # the one that goes quiet right afterwards — a plan
                # that has just ended sends no further events, so the
                # held card was a card that never arrived at all.
                #
                # So the gate DEFERS instead of dropping: the kinds
                # and the phase are recorded on the plan's card
                # state, and ``_flush_deferred`` re-pushes the plan
                # on a later tick, once the min-interval has expired.
                # No new event is needed — that is the whole point.
                new_kinds = sorted(set(state.pending_kinds) | set(kinds))
                new_phase = phase_hint or state.pending_phase
                if (
                    new_kinds != state.pending_kinds
                    or new_phase != state.pending_phase
                ):
                    state.pending_kinds = new_kinds
                    state.pending_phase = new_phase
                    _save_card_state(state)
                logger.info(
                    "[feishu_notifier] plan=%s held by the min-interval "
                    "gate — deferring the push to the end of the window",
                    plan_id,
                )
                return

            # The gate let the plan through, so whatever was held back
            # for it is covered by this push: the pending record is
            # cleared, otherwise the deferred flush would push the
            # same plan a second time.
            if state.pending_kinds or state.pending_phase:
                state.pending_kinds = []
                state.pending_phase = None
                _save_card_state(state)

        # Build card off-lock (network calls happen here).
        card, phase, verification_status, summary = self._rebuild_card(
            plan_id, kinds,
        )
        if card is None:
            return

        # The phase the card was built from is the authority on where
        # the plan is — the hint above is what the bus reported, this
        # is what the plan says now. Recording it for both sources is
        # safe: the record is idempotent, and neither of them touches
        # the message ids.
        self._note_terminal_phase(plan_id, phase)

        fp = card_fingerprint(card)

        with self._states_lock:
            if state.last_fingerprint == fp and not bypass:
                self._deduped += 1
                return
            chat_id = state.chat_id

        if chat_id is None:
            # No chat_id configured — disable permanently and warn
            # ONCE per plan so the operator sees it.
            with self._states_lock:
                state.permanently_disabled = True
            self._record_error(
                "no chat_id configured (set FEISHU_NOTIFY_CHAT_ID or FEISHU_DEFAULT_CHAT_ID)",
                plan_id=plan_id,
            )
            logger.error(
                "[feishu_notifier] no chat_id for plan=%s; permanently disabled "
                "(restart with FEISHU_NOTIFY_CHAT_ID set to re-enable)", plan_id,
            )
            return

        ok = self._push_to_feishu(chat_id, state, card)
        # A failed push keeps ``state.message_id`` as it is: a dead card
        # is replaced by the self-heal path inside ``_push_to_feishu``
        # itself, and a transient failure keeps the id it had.

        # 2026-09-07: mirror the same card to Telegram on the same
        # tick. Each channel is independently try/except'd in the
        # transport method, so a Telegram transport failure does
        # NOT mark the Feishu push as failed and vice versa.
        # The fingerprint + min_interval gate above already
        # suppressed redundant pushes for both channels — they
        # share the same fingerprint because they share the same
        # card body.
        self._push_to_telegram(state, card)

        # 2026-09-08 (a dev checkout divergence plan audit): persist
        # the rendered card to disk so operators (and the assistant)
        # can see what Feishu / Telegram actually displayed without
        # needing to fetch from Feishu's API. Without this, the
        # "card content didn\'t change" report can only be
        # investigated by re-running the card builder locally and
        # guessing whether it matches what was sent — which is
        # exactly the gap that produced a dev checkout 22
        # pending tasks same_id_loop investigation.
        self._write_card_snapshot(
            plan_id=plan_id,
            card=card,
            fingerprint=fp,
            message_id=state.message_id,
            transports=["feishu", "telegram"],
            phase=phase,
            verification_status=verification_status,
            summary=summary,
        )

        # Persist updated message_id + fingerprint.
        #
        # 2026-10-25: the fingerprint advances only on a SUCCESSFUL
        # Feishu push. Advancing it on a failed push let the
        # fingerprint dedup swallow the retry, so a single transient
        # failure was enough to make the card stop updating for good.
        with self._states_lock:
            if ok:
                state.last_fingerprint = fp
            state.last_push_ts = time.time()
        _save_card_state(state)

    # ------------------------------------------------------------------
    # Card rebuild
    # ------------------------------------------------------------------

    @staticmethod
    def _has_operator_content(
        summary: Dict[str, Any],
        progress: Optional[Dict[str, Any]],
    ) -> bool:
        """True when the card this plan would render carries real content.

        "Real content" means at least one of the sections the card renders
        will have at least one row:

        * **tasks** — ``summary.tasks.total > 0`` drives the
          "📋 任务执行状态" bar and the completed / in-flight / blocked /
          failed task lists.
        * **verification history** — a ``summary.state.verification``
          entry that is not the fresh-plan default (``status=pending``,
          ``round=0``) means the plan has run at least one verification
          round, so the "🔍 verification 状态" section renders a verdict.
        * **execution progress** — ``/api/execution/{id}/progress``
          returning any task rows (``progress["tasks"]``) or a current
          task, which happens when tasks exist in the DB even if
          ``summary.tasks`` lags a snapshot.

        Everything else (``pending`` + ``round 0``, zero tasks, no
        progress) renders a card whose entire body is the
        "📍 当前状态" line — see the caller for why we drop those.

        Deliberately does NOT treat "execution started" as content: a plan
        in ``executing`` with no tasks yet is exactly the blank-card case.

        2026-09-17: applied to the same normalised view the card renders
        from — superseded DB-only rows are dropped first, so a plan whose
        only remaining rows are dead ledger entries does not push a card
        that is empty by construction.
        """
        summary, progress = drop_terminal_db_orphans(summary, progress)

        tasks_info = summary.get("tasks") or {}
        if (tasks_info.get("total") or 0) > 0:
            return True

        verification = ((summary.get("state") or {}).get("verification")) or {}
        v_status = str(verification.get("status") or "").lower()
        v_round = verification.get("round") or 0
        if v_status not in ("", "pending", "not_started", "none") or v_round:
            return True

        if progress:
            if progress.get("tasks"):
                return True
            if progress.get("current"):
                return True

        return False

    def _rebuild_card(self, plan_id: str, kinds: Set[str]):
        """Build the appropriate card for this dirty plan.

        Routing: any ``vp_state_changed`` or verification phase in
        the plan summary → verification card; else progress card.
        Returns ``(None, None, None, None)`` when the data couldn't
        be fetched (no summary available yet, network down, etc.) —
        the worker drops this tick and the next event will retry.

        Returns ``(card, phase, verification_status, summary)`` on
        success so the caller can also persist the rendered card +
        source data snapshot (see
        :meth:`_write_card_snapshot` — operator visibility for what
        Feishu / Telegram actually displayed).
        """
        # 2026-09-23: ONE read. The card used to be rebuilt from three
        # endpoints fetched at three instants and then re-derived a
        # verdict from the mixture -- ``plan_status`` documents the
        # incident that produced. The three sub-payloads are still here,
        # but they now describe one moment, and the verdict comes from
        # the server instead of from whatever this process assembled.
        payload = fetch_plan_status(plan_id, base_url=self._backend_base)
        if payload is None:
            return None, None, None, None

        from plan_status import from_payload as _status_from_payload

        plan_status = _status_from_payload(payload)
        summary = payload.get("summary")
        if summary is None:
            return None, None, None, None

        state_dict = summary.get("state") or {}
        phase = plan_status.phase or state_dict.get("current_phase") or ""
        verification_status = (
            plan_status.verification_status
            or (state_dict.get("verification") or {}).get("status")
        )
        # 2026-09-11: a plan whose execution has already finished
        # (``current_phase="completed"``) but whose verification loop
        # reached a terminal verdict (passed / failed / loop_stopped)
        # is NOT in ``VERIFICATION_PHASES`` anymore, so it used to fall
        # through to the progress card — which renders no verification
        # section at all, hiding the very verdict the operator is
        # waiting for. The terminal verification status is itself
        # sufficient evidence that we want the verification card, and
        # ``/api/verification/{id}/progress`` keeps returning data for
        # terminal plans.
        wants_verification = (
            KIND_VP_STATE_CHANGED in kinds
            or phase in VERIFICATION_PHASES
            or (verification_status or "").lower()
            in VERIFICATION_TERMINAL_STATUSES
        )

        progress = payload.get("execution") or {}

        # 2026-09-09 (unified phase in cards): pull the
        # 2026-09-17 (schema v5): this block used to pull TWO values out
        # of ``summary.state`` — a routing ``stage`` and a plan-state
        # ``current_phase`` — so the unified "📍 当前状态" line could
        # describe both the top-level worker and the inner sub-state.
        # Those were two columns in ``plan_routing`` that could disagree,
        # and the card was the place the disagreement became visible.
        # There is one workflow-state column now, so the card reads one
        # value (`phase` above, from the same ``summary.state``).

        # 2026-09-14: a plan with no tasks, no verification history and no
        # execution progress renders NOTHING — the card degenerates to a
        # single "📍 当前状态" line plus an empty "🔍 verification 状态"
        # section header. A card whose body carries no information beyond
        # its own status line is pure noise on push.
        #
        # Such plans are almost always fixture ids that leaked into the live
        # state store (bounded now by the conftest ``PDT_STATE_DB_PATH`` /
        # ``PDT_PLANS_DIR`` redirects), but the guard is worth having on its
        # own: the 2026-09-06 sweep filter already encodes "never emit a
        # blank card" for the startup sweep, and this applies the same rule
        # to event-driven pushes.
        #
        # Suppress ONLY when every content source is empty. A plan with a
        # single task, or one verification round on record, renders real
        # rows and is pushed normally — and a plan that is merely early
        # (``executing`` before ``tasks.json`` lands) pushes as soon as its
        # first task appears, which is the moment the card becomes useful.
        if not self._has_operator_content(summary, progress):
            self._empty_skipped += 1
            logger.info(
                "[feishu_notifier] skipping contentless card plan=%s "
                "phase=%s (no tasks, no verification history, no progress)",
                plan_id, phase,
            )
            return None, None, None, None

        if wants_verification:
            verif = payload.get("verification")
            if verif is not None:
                tasks_info = summary.get("tasks", {})
                task_progress = progress.get("tasks", []) if progress else None
                try:
                    # 2026-09-09 (unified phase in cards): the
                    # verification card's unified header section
                    # needs both ``max_rounds`` and ``round``. The
                    # verification progress endpoint historically
                    # returned only ``verification_round``; fall
                    # back to ``summary.state.verification.max_rounds``
                    # when ``progress.max_rounds`` is missing.
                    max_rounds = verif.get("max_rounds")
                    if max_rounds is None:
                        max_rounds = (state_dict.get("verification") or {}).get(
                            "max_rounds"
                        )
                    # 2026-09-09: ``stop_reason`` is the only
                    # way the verification card can tell
                    # ``round==max_rounds`` apart from "we ran the
                    # last round successfully" — without it the card
                    # keeps rendering "🔄 验证中 round 3/3" even
                    # though the orchestrator has already flagged
                    # the plan ``max_rounds_reached`` and is waiting
                    # for the user to call ``/reset_rounds`` to
                    # keep iterating. The header needs to flip to
                    # "⏹ 循环停止" so the user knows the loop is
                    # suspended, not still running.
                    stop_reason = verif.get("stop_reason")
                    if stop_reason is None:
                        stop_reason = (state_dict.get("verification") or {}).get(
                            "stop_reason"
                        )
                    # 2026-09-08: pass ``current_phase`` so the
                    # card can distinguish verification_repairing /
                    # verification_rerunning / verify_first_pass
                    # from the generic "🔄 验证中" — the user
                    # explicitly asked for visible intermediate
                    # states (反思中 / 正在生成修复任务 / 重跑验证).
                    # 2026-09-09: ``max_rounds`` so the
                    # round/max line in the unified section has the
                    # denominator. It used to also pass
                    # ``routing_stage`` / ``execution_current_phase``;
                    # see the 2026-09-17 note above.
                    card = build_verification_card(
                        plan_id,
                        verif,
                        tasks_info=tasks_info,
                        task_progress=task_progress,
                        current_phase=phase,
                        max_rounds_override=max_rounds,
                        stop_reason_override=stop_reason,
                        plan_status=plan_status,
                    )
                    return card, phase, verification_status, summary
                except Exception:
                    logger.exception(
                        "[feishu_notifier] build_verification_card failed for %s",
                        plan_id,
                    )
                    # Fall through to progress card.

        try:
            # 2026-09-11: the legacy ``build_progress_card`` shim passes
            # ``verification_progress=None`` so the unified builder
            # would skip the "🔍 verification 状态" group entirely
            # (see cards.py line 1292). That hid the verification
            # round history from the operator right when they most
            # needed to see it — the moment the executor restarted
            # to run RP-* tasks. The right fix is: when we know the
            # plan has run verification at least once, ALWAYS render
            # the verification section as a historical record, even
            # during execution phases. We synthesise a minimal
            # ``verification_progress`` dict from ``summary.state.verification``
            # when the live ``/api/verification/{id}/progress``
            # endpoint is unavailable (e.g. verification is idle).
            verif_history: Optional[Dict[str, Any]] = None
            summary_verif = (state_dict.get("verification") or {}) if state_dict else {}
            if summary_verif:
                # Only synthesise when there's something to show —
                # a plan that never ran verification has an empty
                # ``summary.state.verification`` and stays quiet.
                verif_history = {
                    "verification_status": summary_verif.get("status") or "",
                    "verification_round": summary_verif.get("round") or 0,
                    "max_rounds": summary_verif.get("max_rounds") or 0,
                    "stop_reason": summary_verif.get("stop_reason"),
                }
                # Prefer the live endpoint (covers the in-flight round
                # the snapshot may not have caught up to yet).
                try:
                    _live_verif = payload.get("verification")
                    if _live_verif:
                        # Merge: live wins for status / round (the
                        # snapshot lags), history keeps max_rounds /
                        # stop_reason if live didn't set them.
                        verif_history = {
                            "verification_status": _live_verif.get(
                                "verification_status"
                            ) or verif_history["verification_status"],
                            "verification_round": _live_verif.get(
                                "verification_round"
                            ) or verif_history["verification_round"],
                            "max_rounds": _live_verif.get(
                                "max_rounds"
                            ) or verif_history["max_rounds"],
                            "stop_reason": _live_verif.get(
                                "stop_reason"
                            ) or verif_history["stop_reason"],
                            # 2026-09-12: the
                            # historical body section renders per-VP
                            # titles + actual_result quotes + counts ONLY
                            # when these live fields are forwarded
                            # through ``verif_history``. Without
                            # them, ``_verification_sections`` falls
                            # back to the bare ``body_only`` dict
                            # which has no failed_vps / vps / counts
                            # — operators see "❌ 失败 VP (3):" with
                            # blank titles. Pass them through.
                            "failed_vps": _live_verif.get("failed_vps") or [],
                            "completed_vps": _live_verif.get("completed_vps") or [],
                            "vps": _live_verif.get("vps") or [],
                            "counts": _live_verif.get("counts") or {},
                            "repair_tasks": _live_verif.get("repair_tasks") or [],
                            # ``current_vp`` was missing from this
                            # merge, which made the progress-card route
                            # structurally unable to name a running
                            # verification point: the unified line reads
                            # it from ``verification_progress``, and on
                            # this path the synthesised dict is passed as
                            # ``verification_body_only`` instead, so an
                            # omitted key is an omitted name. The card
                            # looked permanently "nameless" for every
                            # plan in an execution phase with
                            # verification history.
                            "current_vp": _live_verif.get("current_vp") or None,
                            # Round sub-step for the windows with no VP
                            # in flight (planning / judging /
                            # summarizing). See
                            # ``routes.verification._verification_round_activity``.
                            "activity": _live_verif.get("activity") or None,
                            # 2026-12-30: the execution window's
                            # 「🔍 上一次验证」 block reads the SAME
                            # fields the verification window reads.
                            # ``reuse`` drives the ♻️ 复用判断 line and
                            # ``skipped_vps`` the ⏭ 跳过 VP list — both
                            # of them are part of "what did the last
                            # round conclude", and both were dropped
                            # on the floor here, so the history the
                            # execution window showed was a history
                            # with its own conclusions missing.
                            #
                            # The fallback is ``is not None`` and not
                            # ``or``: an EMPTY ``reuse`` / ``skipped_vps``
                            # is a fact (this round reused nothing, it
                            # skipped nothing), and ``or`` would
                            # replace it with the snapshot's value.
                            "reuse": (
                                _live_verif.get("reuse")
                                if _live_verif.get("reuse") is not None
                                else verif_history.get("reuse")
                            ),
                            "skipped_vps": (
                                _live_verif.get("skipped_vps")
                                if _live_verif.get("skipped_vps") is not None
                                else verif_history.get("skipped_vps")
                            ),
                            # The VPs the round's judge split.  Kept
                            # for completeness — the historical block
                            # does NOT render it (a split is a
                            # statement about a running round), but
                            # the history dict is the card's only
                            # record of that round and a record that
                            # drops a field is a record that lies.
                            "vp_splits": (
                                _live_verif.get("vp_splits")
                                if _live_verif.get("vp_splits") is not None
                                else verif_history.get("vp_splits")
                            ),
                        }
                except Exception:
                    logger.debug(
                        "[feishu_notifier] live verification_progress "
                        "fetch failed for %s; using summary snapshot",
                        plan_id,
                    )

            card = build_progress_card(
                plan_id, summary,
                progress=progress or None,
                verification_history=verif_history,
                plan_status=plan_status,
            )
        except Exception:
            logger.exception(
                "[feishu_notifier] build_progress_card failed for %s", plan_id,
            )
            return None, None, None, None
        return card, phase, verification_status, summary

    # ------------------------------------------------------------------
    # Feishu transport
    # ------------------------------------------------------------------

    def _push_to_feishu(
        self,
        chat_id: str,
        state: PlanCardState,
        card: dict,
    ) -> bool:
        """Send a new card or patch the existing one.

        Returns True on success, False on transport failure. The
        worker treats False as a fatal-for-this-event error and
        moves on; the next event will retry.

        Self-heal: if the existing message expired (Feishu caps
        card edits at ~14 days, or the operator deleted the chat),
        ``update_message`` returns ``UPDATE_GONE`` and we send a
        fresh card. A ``UPDATE_TRANSIENT`` result — a rate limit, a
        server error, an SSL EOF — does NOT mean the card is dead,
        so the existing card is kept and the next event retries the
        patch. Replacing the card on a transient failure is what
        left two same-named cards in the chat on 2026-10-25.

        2026-11-30（历史计划重弹卡片）: the self-heal send is gated by
        the plan's age (``_is_historical_stale_card``).  A card whose
        last push is older than ``PDT_STRANDED_CARD_MAX_AGE_HOURS``
        belongs to a plan that ended long ago — the startup sweep /
        a status migration can still push such a plan once, the edit
        then answers "card is gone", and a self-heal send would pop a
        stale history card into the chat.  That case clears the dead
        message id (so the same id is never retried) and stays silent.
        A plan that is still being kept current self-heals as before.
        """
        if self._client is None:
            # Disabled at startup; never reach here normally.
            self._record_error("client is None", plan_id=state.plan_id)
            return False

        # 2026-12-28: the card speaks Card JSON 2.0, and 2.0 ERRORS on a
        # property it does not know (1.0 ignored them).  The card dict
        # carries private keys of ours — the ``_heartbeat`` marker — so
        # the payload is built from the keys a 2.0 card may carry.
        payload = json.dumps(card_payload(card), ensure_ascii=False)

        if state.message_id is None:
            new_id = self._client.send_message(
                receive_id=chat_id,
                content=payload,
                msg_type="interactive",
            )
            if new_id is None:
                self._record_error("send_message returned None",
                                   plan_id=state.plan_id)
                self._pushes_failed += 1
                return False
            with self._states_lock:
                state.message_id = new_id
            self._pushes_ok += 1
            logger.warning(
                "[feishu_notifier] sent new card %s to %s for plan=%s "
                "(pushes_ok=%d)",
                new_id, chat_id, state.plan_id, self._pushes_ok,
            )
            return True

        updated = self._client.update_message(state.message_id, payload)
        if updated == UPDATE_OK:
            self._pushes_ok += 1
            logger.warning(
                "[feishu_notifier] patched card %s for plan=%s (pushes_ok=%d)",
                state.message_id, state.plan_id, self._pushes_ok,
            )
            return True

        if updated == UPDATE_TRANSIENT:
            # The card is not known to be dead — keep it, keep the id,
            # and let the next event retry the patch. Sending a fresh
            # card here is what duplicated the plan card on
            # 2026-10-25 (a single SSL EOF was read as "card is dead").
            logger.warning(
                "[feishu_notifier] transient failure updating card %s "
                "for plan=%s (category=%s); keeping the existing card, "
                "will retry",
                state.message_id, state.plan_id, updated,
            )
            return False

        # Self-heal: try a fresh card.
        old_id = state.message_id
        if _is_historical_stale_card(state):
            # The card is gone AND the plan is history: sending a new
            # one would put a stale result card at the bottom of the
            # chat weeks after the plan ended (the 2026-11-30 case).
            # Drop the dead id so the same message is never patched
            # again, and stay silent.  See ``_is_historical_stale_card``
            # for the age source and the ``0 = disabled`` semantics.
            with self._states_lock:
                state.message_id = None
            _save_card_state(state)
            logger.warning(
                "[feishu_notifier] update_message failed for %s (plan=%s, "
                "card is gone) and the plan's last push is older than "
                "PDT_STRANDED_CARD_MAX_AGE_HOURS=%.1f — not sending a new "
                "card for a historical plan; cleared the dead message id",
                old_id, state.plan_id, stranded_card_max_age_hours(),
            )
            return False
        logger.warning(
            "[feishu_notifier] update_message failed for %s (plan=%s); "
            "sending a fresh card",
            old_id, state.plan_id,
        )
        new_id = self._client.send_message(
            receive_id=chat_id,
            content=payload,
            msg_type="interactive",
        )
        if new_id is None:
            self._record_error(
                "update_message and send_message both failed",
                plan_id=state.plan_id,
            )
            self._pushes_failed += 1
            return False

        with self._states_lock:
            state.message_id = new_id
        self._self_heals += 1
        self._pushes_ok += 1
        logger.info(
            "[feishu_notifier] self-healed: replaced dead card %s with %s (plan=%s)",
            old_id, new_id, state.plan_id,
        )
        return True

    # ------------------------------------------------------------------
    # Telegram transport
    # ------------------------------------------------------------------

    def _push_to_telegram(
        self,
        state: PlanCardState,
        card: dict,
    ) -> bool:
        """Mirror the same card content to Telegram.

        Uses :func:`backend.notifications.telegram_client.send_or_edit_telegram`
        — the in-package transport, so this path has no dependency on
        anything outside the repository. The channel is skipped entirely
        when the operator has not provisioned a bot token plus a chat id
        (see :func:`_telegram_channel_provisioned`).

        The body is built once by :func:`_render_card_as_markdown`, which
        returns MarkdownV2 with its content already escaped; the transport
        sends it verbatim, so an escaped body must not be escaped again.

        On transport failure the function records the error and
        increments ``telegram_pushes_failed``; the Feishu side of
        the same event is unaffected (each channel has its own
        try/except in :meth:`_handle_dirty`).

        Returns ``True`` on a successful send/edit, ``False`` on
        transport failure or when the channel is disabled by env.
        A disabled channel does NOT count as a failure — the
        operator simply hasn't asked for Telegram push.
        """
        if not _telegram_channel_provisioned(state.plan_id):
            # Already logged once per process via the
            # _telegram_disabled_logged guard; subsequent events
            # stay silent so the worker log isn't flooded.
            if not self._telegram_disabled_logged:
                logger.info(
                    "[feishu_notifier] telegram channel disabled: no bot "
                    "token and no chat id (TELEGRAM_CHAT_ID or "
                    "TELEGRAM_CHAT_ID_<plan_id>) are configured; skipping "
                    "telegram push for all plans",
                )
                self._telegram_disabled_logged = True
            return False

        chat_id = _resolve_telegram_chat_id(state.plan_id)
        rendered = _render_card_as_markdown(card, state.plan_id)
        config = load_telegram_config(chat_id)

        try:
            # One call covers both cases: it edits ``telegram_message_id``
            # when there is one, and falls back to a fresh send when the
            # edit fails (message deleted, content unchanged, ...). The
            # returned id is the message that is now live on the channel —
            # always persist *that*, not the id we asked it to edit.
            live_id = send_or_edit_telegram(
                rendered, config, state.telegram_message_id,
            )
            if live_id is None:
                # Nothing reached the channel: neither the edit nor the
                # fallback send succeeded.
                self._record_error(
                    "telegram send/edit delivered nothing",
                    plan_id=state.plan_id,
                )
                self._telegram_pushes_failed += 1
                return False

            with self._states_lock:
                state.telegram_message_id = str(live_id)
            self._telegram_pushes_ok += 1
            logger.warning(
                "[feishu_notifier] telegram message %s is live for plan=%s "
                "(telegram_pushes_ok=%d)",
                live_id, state.plan_id, self._telegram_pushes_ok,
            )
            return True
        except Exception:
            # Transport-level failure that escaped the client's own
            # never-raise contract (network, rate limit, malformed
            # response). Don't escalate: the next event retries the same
            # message id, and if Telegram permanently rejects the message
            # an operator can clear ``telegram_message_id`` from the
            # on-disk JSON to force a fresh send on the next event.
            logger.exception(
                "[feishu_notifier] telegram push failed for plan=%s",
                state.plan_id,
            )
            self._record_error(
                "telegram transport raised", plan_id=state.plan_id,
            )
            self._telegram_pushes_failed += 1
            return False

    # ------------------------------------------------------------------
    # Observability
    # ------------------------------------------------------------------

    def _record_error(self, msg: str, plan_id: str = "") -> None:
        with self._last_error_lock:
            self._last_error = {"msg": msg, "ts": time.time(), "plan_id": plan_id}

    def _write_card_snapshot(
        self,
        plan_id: str,
        card: dict,
        fingerprint: str,
        message_id: Optional[str],
        transports: List[str],
        phase: str,
        verification_status: Optional[str],
        summary: Optional[dict],
    ) -> None:
        """Persist the rendered card body + the source data used to
        build it so an operator (or this assistant) can inspect what
        Feishu / Telegram actually displayed at any later time
        without calling the Feishu ``GET /im/v1/messages/{id}`` API.

        Two files written:

        * ``plans/<plan_id>/notifications/last_pushed_card.json`` —
          atomic JSON write (tmp + rename). Holds the latest
          snapshot in full, including the ``summary`` blob that
          was used to build the card. Sized for human inspection
          (``jq``/editor), not high-frequency reads.

        * ``plans/<plan_id>/notifications/pushed_card_history.jsonl``
          — append-only, one line per push. Carries the same
          schema minus the heavy ``summary`` to keep lines small.
          Operators can grep / jq the timeline to see what was
          rendered when.

        Best-effort: never raises. Disk errors are logged at WARNING
          so a permission problem surfaces in the server log but
          doesn't break the live push.
        """
        from .plan_dir_resolver import (
            last_pushed_card_path_for,
            pushed_card_history_path_for,
        )

        timestamp = datetime.utcnow().isoformat() + "Z"
        latest_snapshot = {
            "plan_id": plan_id,
            "timestamp": timestamp,
            "phase": phase,
            "verification_status": verification_status,
            "fingerprint": fingerprint,
            "message_id": message_id,
            "transports": transports,
            "card": card,
            "summary": summary,
        }
        history_line = {
            "plan_id": plan_id,
            "timestamp": timestamp,
            "phase": phase,
            "verification_status": verification_status,
            "fingerprint": fingerprint,
            "message_id": message_id,
            "transports": transports,
            # Card body kept in history too — small enough and the
            # full content is what makes the history useful for
            # debugging "what did the card say at HH:MM:SS".
            "card": card,
        }

        snap_path = last_pushed_card_path_for(plan_id)
        hist_path = pushed_card_history_path_for(plan_id)

        try:
            snap_path.parent.mkdir(parents=True, exist_ok=True)
            tmp = snap_path.with_suffix(".json.tmp")
            # 2026-09-08: dump to memory first so a non-serialisable
            # value raises BEFORE any bytes hit disk. ``json.dump``
            # writes incrementally, so a mid-stream TypeError would
            # otherwise leave a partial file that ``os.replace``
            # would happily promote into the live snapshot path.
            payload_str = json.dumps(
                latest_snapshot, ensure_ascii=False, indent=2,
            )
            with open(tmp, "w", encoding="utf-8") as f:
                f.write(payload_str)
                f.flush()
                os.fsync(f.fileno())
            os.replace(tmp, snap_path)
        except Exception as exc:
            logger.warning(
                "[feishu_notifier] failed to write card snapshot for %s: %s",
                plan_id, exc,
            )

        try:
            with open(hist_path, "a", encoding="utf-8") as f:
                f.write(json.dumps(history_line, ensure_ascii=False) + "\n")
        except Exception as exc:
            logger.warning(
                "[feishu_notifier] failed to append card history for %s: %s",
                plan_id, exc,
            )

    def stats(self) -> Dict[str, Any]:
        with self._last_error_lock:
            last_error = self._last_error
        with self._states_lock:
            return {
                "enabled": self._disabled_reason is None,
                "disabled_reason": self._disabled_reason,
                "queued": self._queue.qsize(),
                "dropped": self._queue_dropped,
                "deduped": self._deduped,
                "empty_skipped": self._empty_skipped,
                "exec_watch_refreshes": self._exec_watch_refreshes,
                "verif_watch_refreshes": self._verif_watch_refreshes,
                "stale_refreshes": self._stale_refreshes,
                "pushes_ok": self._pushes_ok,
                "pushes_failed": self._pushes_failed,
                "self_heals": self._self_heals,
                "telegram_pushes_ok": self._telegram_pushes_ok,
                "telegram_pushes_failed": self._telegram_pushes_failed,
                "telegram_enabled": _telegram_channel_provisioned_any(),
                "plans_tracked": len(self._states),
                "last_error": last_error,
                # Read back the configured cadence so an operator can tell
                # "the card is quiet because nothing changed" apart from
                # "the card is quiet because the gate is throttling it".
                "coalesce_seconds": self._coalesce_seconds,
                "min_interval_seconds": self._min_interval_seconds,
            }