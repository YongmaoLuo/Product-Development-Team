"""Plan-dir lookup helpers for the in-process notifier.

Why this exists
---------------
The notifier needs two things from a ``plan_id``:

1. The on-disk plan directory (``<repo_root>/plans/<plan_id>/``) —
   used to persist card state in
   ``<plan_dir>/notifications/feishu_card.json`` and to read
   ``tasks.json`` for the runtime overlay.

2. The aggregated data the bridge used to pull from
   ``/api/plan/{id}/summary`` / ``/api/execution/{id}/progress`` /
   ``/api/verification/{id}/progress``. Those three endpoints are
   the authoritative data source the notifier feeds into the card
   builders; they live in ``routes/`` alongside many other FastAPI
   handlers. They are called **in this process** — the worker thread
   calls the handler directly instead of asking this same daemon for
   the answer over HTTP (see the section comment further down).

Why in process and not over HTTP
--------------------------------
The four fetches used to ``GET http://127.0.0.1:8000/...`` from the
notifier's worker thread — one daemon calling itself. That request
queued behind the very work the notifier was reporting on, and on
2026-12-16 a :8000 restart left uvicorn waiting on ``Waiting for
connections to close.`` for requests this module had opened. The
handlers are plain synchronous functions, so the worker calls them
directly now: no socket, no queue, nothing for a shutdown to wait on.

The notifier still owns an ``httpx.Client`` (sync) and reuses it across
events for the *outgoing* pushes; only the self-reads changed.
"""

from __future__ import annotations

import json
import logging
import os
import re
import sqlite3
import time
from datetime import datetime
from pathlib import Path
from typing import Any, Callable, Optional

from config_paths import resolve_plans_dir, resolve_state_db_path


logger = logging.getLogger(__name__)


# ---------------------------------------------------------------------------
# Repo-root resolution
# ---------------------------------------------------------------------------
#
# Both paths below are resolved through ``config_paths`` rather than
# mirrored from ``server.py``. Mirroring is what this section used to do
# — ``server.py`` computes ``Path(__file__).parent.parent / "plans"``, so
# a copy of that expression was kept here to keep the notifier's layout
# identical. Copies drift; the 2026-09-13 fixture-plan card pollution and
# the ``watchdog`` state.db drift are both instances of it. The module
# anchors below are still used to build display paths, but anything that
# *opens* a file goes through a resolver.

_THIS_FILE = Path(__file__).resolve()
REPO_ROOT = _THIS_FILE.parent.parent.parent


def _plans_dir() -> Path:
    """Return the plans root the notifier should read/write right now.

    2026-09-13: honours ``PDT_PLANS_DIR`` (via
    ``config_paths.resolve_plans_dir``) exactly like
    ``server.PLANS_DIR``. Before this, a test process that constructed
    the notifier wrote card snapshots into the operator's live
    ``<repo>/plans/<fixture-id>/notifications/`` tree, and the running
    server's startup sweep then kept refreshing cards for those junk
    fixture plans — the empty "执行中" Feishu cards the operator saw on
    2026-09-13.

    Resolved per call (not cached at import) so the env var is honoured
    even when it is set after this module has been imported.
    """
    return resolve_plans_dir()


def _state_db() -> Path:
    """Return the state-machine SQLite path the sweep filter should read.

    Delegates to :func:`config_paths.resolve_state_db_path`, so the sweep
    never falls through to the operator's live ``state.db`` from a test
    process — the property the previous hand-rolled copy of the same rule
    was there to provide, now provided once for the whole backend.
    """
    return resolve_state_db_path()


# ---------------------------------------------------------------------------
# Startup-sweep filter
# ---------------------------------------------------------------------------
#
# Only sweep plans whose ``current_phase`` is one of these values.
# Other phases either have no card content yet (interview, prd_*) or
# are work the notifier should not amplify. See the docstring on
# ``list_active_plan_ids`` for the 2026-09-06 decision behind this
# filter.
# 2026-11-23: ``post_processing`` joined the set.  The finishing stage
# runs CI / performance work and can take tens of minutes; a server
# restart in the middle of it must still be able to repaint the card
# (the phase event that starts it is long gone by then).
#
# ``postprocess_failed`` is deliberately NOT here: that phase is PARKED,
# not active work — the single phase event it fires is enough, and
# sweeping it on every restart is noise.
_ACTIVE_PHASES: tuple[str, ...] = (
    "executing", "verification_running", "post_processing",
)

# Plans not touched in this many days are skipped — they're either
# stale interview prompts or plans that the operator has stopped
# caring about. Override via ``FEISHU_NOTIFY_STARTUP_SWEEP_MAX_AGE_DAYS``.
STARTUP_SWEEP_MAX_AGE_DAYS: float = float(
    os.environ.get("FEISHU_NOTIFY_STARTUP_SWEEP_MAX_AGE_DAYS", "7")
)

#: 测试夹具产生的 plan_id 形状。
#:
#: 2026-09-16: 统计出来的 9 张里,
#: **只有 2 张是真实计划**, 另外 7 张是 pytest 夹具漏写进真实 ``plans/``
#: 目录的产物（``vp-003-explicit`` / ``vp001-pid-in-payload`` …）。它们有
#: ``plan_state.json``、有 ``tasks.json``、还真的推成过飞书卡片 —— 从数据上
#: 看和真实计划长得一模一样, 唯一能区分的就是 id 形状。
#:
#: 不滤的后果: 每次重启都给这些死卡片推一条消息, 正是 2026-09-13 那次
#: 事故（``_plans_dir`` 的 docstring 记着它）的翻版。
#:
#: **刻意锚定前缀, 不用 scheduler 那种宽子串规则。** 宽子串规则
#: (``"test" in plan_id or "vp" in plan_id``) 会连日期前缀的真实计划
#: 一起扫进去。通知器侧的误判代价是"真实卡片永远不刷新",
#: 方向比 scheduler 侧更危险, 所以窄一点。锚定后剩下的命中全是真夹具形状
#: (``vp-*`` / ``vp001-*`` / ``resume-test-*`` / ``project_vp016-*`` …)。
_FIXTURE_ID_RE = re.compile(
    r"^(?:vp[-_]|vp\d|test[-_]|test_|resume[-_]test|project_vp)",
    re.IGNORECASE,
)


def _looks_like_fixture_plan(plan_id: str) -> bool:
    """``plan_id`` 是测试夹具的产物吗（而非用户真实创建的计划）。

    只影响**自动 sweep** 的覆盖面 —— 真实计划永远可以走事件推送那条路,
    这里滤掉只是不让它在每次重启时被"复活"。
    """
    return bool(_FIXTURE_ID_RE.match(plan_id or ""))


def plan_dir_for(plan_id: str) -> Path:
    """Return the on-disk directory for ``plan_id``.

    Does NOT validate that the directory exists — callers (notifier
    startup sweep) use this to compute paths that may or may not be
    backed by a real plan yet (e.g. for plans that have been
    deleted but whose events still arrive during shutdown).
    """
    return _plans_dir() / plan_id


def card_state_path_for(plan_id: str) -> Path:
    """Where the notifier persists card state for ``plan_id``.

    Co-located with the plan so a plan deletion also wipes its card
    state — the notifier never has to know which plans have been
    retired because their card state is gone with them.
    """
    return plan_dir_for(plan_id) / "notifications" / "feishu_card.json"


def last_pushed_card_path_for(plan_id: str) -> Path:
    """Path to the latest snapshot of the rendered card body that
    was successfully sent to at least one transport.

    Co-located with :func:`card_state_path_for`. Operators (and the
    assistant) can read this file at any time to see exactly what
    was pushed to Feishu / Telegram without needing to call the
    Feishu ``GET /im/v1/messages/{id}`` API. Filled by
    :meth:`FeishuNotifier._write_card_snapshot`.

    Layout::

        {
          "plan_id": "...",
          "timestamp": "2026-09-08T...Z",
          "phase": "executing",
          "verification_status": "failed",
          "fingerprint": "sha256:...",
          "message_id": "om_xxx",
          "transports": ["feishu", "telegram"],
          "card": { ...rendered card JSON... },
          "summary": { .../api/plan/{id}/summary response... }
        }
    """
    return plan_dir_for(plan_id) / "notifications" / "last_pushed_card.json"


def pushed_card_history_path_for(plan_id: str) -> Path:
    """Append-only JSONL history of every successful card push.

    One line per push with the same schema as
    :func:`last_pushed_card_path_for` (without ``card.summary`` to
    keep the line small; full summary is in the latest snapshot
    file). Operators can grep / jq / diff to see the timeline of
    what was rendered when.
    """
    return plan_dir_for(plan_id) / "notifications" / "pushed_card_history.jsonl"


# ---------------------------------------------------------------------------
# Plan list for startup sweep
# ---------------------------------------------------------------------------


def list_active_plan_ids() -> list[str]:
    """Enumerate ACTIVE plan ids whose cards the startup sweep should refresh.

    Used at notifier startup to enqueue one ``plan_phase_changed``
    per active plan so the user sees a fresh card after every
    server restart. Plans whose state-machine row says "terminal"
    are filtered later by the notifier (a terminal plan will not
    be re-pushed because its last_pushed_fingerprint already
    matches).

    **Important** (2026-09-06): we only sweep plans
    that are CURRENTLY doing work — i.e. ``current_phase`` is one of
    the phases that actually produce card content
    (``executing``, ``verification_running`` or — since 2026-11-23 —
    ``post_processing``). Interview /
    prd_generation / arch_* / test_* / task_generation plans have
    not yet emitted any task or VP events, so refreshing their
    cards produces a blank progress card with no useful
    information — the spammy historical notification this filter
    exists to prevent (2026-09-06).

    Additionally, plans not updated in the last
    ``STARTUP_SWEEP_MAX_AGE_DAYS`` days are skipped. This catches
    interview-phase plans that were started months ago and never
    progressed past the bootstrap prompt — they're "active" by
    phase but stale by recency, and a card push would only confuse
    the operator.

    Returns plan_id strings sorted alphabetically so the startup
    sweep is deterministic across restarts.
    """
    plans_dir = _plans_dir()
    state_db = _state_db()
    if not plans_dir.exists() or not state_db.exists():
        return []
    cutoff = time.time() - STARTUP_SWEEP_MAX_AGE_DAYS * 86400
    try:
        with sqlite3.connect(str(state_db)) as conn:
            rows = conn.execute(
                "SELECT plan_id, updated_at FROM plan_routing "
                "WHERE current_phase IN ({})".format(
                    ",".join("?" for _ in _ACTIVE_PHASES)
                ),
                tuple(_ACTIVE_PHASES),
            ).fetchall()
    except sqlite3.DatabaseError as exc:
        logger.warning("could not read state machine for sweep filter: %s", exc)
        return []

    out: list[str] = []
    for plan_id, updated_at in rows:
        if not plan_id:
            continue
        if _looks_like_fixture_plan(plan_id):
            continue
        try:
            ts = datetime.fromisoformat(
                updated_at.replace("Z", "+00:00")
            ).timestamp()
        except (ValueError, AttributeError):
            ts = 0.0
        if ts < cutoff:
            continue
        out.append(plan_id)
    return sorted(out)


#: ``PDT_STRANDED_CARD_MAX_AGE_HOURS`` 的默认值。
#:
#: 2026-11-30（历史计划在重启后弹出新卡片）: 一条 2026-11-04 的迁移把某个
#: 10 月计划的 ``plan_routing.updated_at`` 推后到了迁移当天，于是它的
#: ``last_push_ts``（10-29）总是早于 ``updated_at``，每次重启都被
#: :func:`list_stranded_card_plan_ids` 当成"搁浅"重新推一次。该 sweep 的
#: 前提 —— **正常终了的计划必然在终态转换时推过卡，所以 ``last_push_ts``
#: 晚于 ``updated_at``** —— 被这类把时间戳推后的迁移打破了。
#:
#: 时间窗把这类历史遗留挡在外面：只有最近 ``PDT_STRANDED_CARD_MAX_AGE_HOURS``
#: 小时内 **被状态机写过的** 计划才可能是"这次重启打断的"，更老的一律是
#: 历史。``0`` 表示关闭这条 sweep；非法值回退默认值。
STRANDED_CARD_MAX_AGE_HOURS_DEFAULT: float = 24.0


def stranded_card_max_age_hours() -> float:
    """读取 ``PDT_STRANDED_CARD_MAX_AGE_HOURS``（每次调用都读，便于测试/运维）。

    * 未设置 / 空 → :data:`STRANDED_CARD_MAX_AGE_HOURS_DEFAULT`（24）；
    * 非法值（非数字、负数）→ 记一条 warning 后回退默认值；
    * ``0`` → 合法值，表示**关闭**搁浅卡片 sweep（:func:`list_stranded_card_plan_ids`
      直接返回空），通知器里的 self-heal 年龄闸也随之关闭。

    之所以每次调用重新读而不是像 ``STARTUP_SWEEP_MAX_AGE_DAYS`` 那样在
    import 时固化：这个值同时约束 sweep 和 self-heal 闸门，测试需要
    逐用例覆盖，运维也常在重启前后临时改它。
    """
    raw = os.environ.get("PDT_STRANDED_CARD_MAX_AGE_HOURS")
    if raw is None or not raw.strip():
        return STRANDED_CARD_MAX_AGE_HOURS_DEFAULT
    try:
        value = float(raw)
    except ValueError:
        logger.warning(
            "PDT_STRANDED_CARD_MAX_AGE_HOURS=%r is not a number; "
            "falling back to %.0f hours",
            raw, STRANDED_CARD_MAX_AGE_HOURS_DEFAULT,
        )
        return STRANDED_CARD_MAX_AGE_HOURS_DEFAULT
    if value < 0:
        logger.warning(
            "PDT_STRANDED_CARD_MAX_AGE_HOURS=%r is negative; "
            "falling back to %.0f hours",
            raw, STRANDED_CARD_MAX_AGE_HOURS_DEFAULT,
        )
        return STRANDED_CARD_MAX_AGE_HOURS_DEFAULT
    return value


#: 终态 phase。用于 :func:`list_stranded_card_plan_ids` —— 只有已经终了的
#: 计划才可能"卡片说在跑、其实早停了"。
#:
#: 2026-09-17 (schema v5): 这两个值以前是 routing 词汇的 ``terminal_done``
#: / ``terminal_failed``，它们各自是多对一投影 —— ``terminal_failed``
#: 覆盖 ``failed`` / ``stopped`` / ``verification_failed`` /
#: ``verification_loop_stopped`` 四个 phase。合并成 ``current_phase``
#: 一列之后必须逐个列出，否则漏掉的那几个 phase 会被这个扫描无视，
#: 卡片就会一直搁浅。
_TERMINAL_PHASES: tuple[str, ...] = (
    "completed",
    "verification_passed",
    "failed",
    "stopped",
    "verification_failed",
    "verification_loop_stopped",
)


def list_stranded_card_plan_ids() -> list[str]:
    """Enumerate plans whose pushed card is **stale relative to their state**.

    2026-09-16（搁浅在「执行中」的卡片）::

    现象：卡片里任务的最后更新时间停在上一次推送，标题却仍显示「执行中」，
    而实际执行早已结束。

    成因：修复执行被 server 重启打断 —— shutdown 顺手终止了它的子进程，DB
    正常写成 ``terminal_failed``，但**没有任何事件去推卡片**，于是卡片永远
    停在最后一次推送的那一版「执行中」。

    判据（**四条全中**才算搁浅，刻意收得很紧）：

      1. ``plan_routing.current_phase`` 已是终态；
      2. ``plan_routing.updated_at`` 落在最近
         ``PDT_STRANDED_CARD_MAX_AGE_HOURS`` 小时内（默认 24；``0`` 关闭
         整个 sweep）—— 见下；
      3. 卡片确实推成功过（``message_id`` 或 ``telegram_message_id`` 存在）；
      4. ``last_push_ts < updated_at`` —— 卡片**早于**计划最后一次状态变更。

    第 4 条是重点。**不能**只按"推过卡片"来扫：那样会在每次重启时命中两百
    多个历史计划，正是 2026-09-06 那条反馈（"过期卡片就不应该弹出来消息了"）
    要避免的。而正常终了的计划，它的终态转换会推一次卡片，于是
    ``last_push_ts`` 必然晚于 ``updated_at``，第 4 条自然把它排除掉 ——
    只有"被强行打断、没人推"的那些才落进来。

    第 2 条（2026-11-30 加）是第 4 条前提失效时的兜底：一条 2026-11-04 的
    迁移把某个 10 月计划的 ``updated_at`` 推后到了迁移当天，使它的
    ``last_push_ts`` 永远早于 ``updated_at``，于是**每次重启**都被当成
    搁浅、重新推一张新卡片（用户现场：一个 10-29 就 completed 的计划在
    11-30 弹出「❌ 验证失败」）。"正常终了必然推过卡"这个前提对"时间戳被
    迁移推后"的计划不成立，而这类计划的时间戳必然是**历史**时间 ——
    最近 24 小时内被状态机写过的计划才可能是**这次**重启打断的。窗口把
    历史遗留挡在外面；确实需要更老的范围时可用环境变量放宽。
    """
    max_age_hours = stranded_card_max_age_hours()
    if max_age_hours <= 0:
        # 0 = 关闭这条 sweep（运维显式选择）。整条 sweep 不发任何卡片。
        return []
    cutoff = time.time() - max_age_hours * 3600.0
    plans_dir = _plans_dir()
    state_db = _state_db()
    if not plans_dir.exists() or not state_db.exists():
        return []
    try:
        with sqlite3.connect(str(state_db)) as conn:
            rows = conn.execute(
                "SELECT plan_id, updated_at FROM plan_routing "
                "WHERE current_phase IN ({})".format(
                    ",".join("?" for _ in _TERMINAL_PHASES)
                ),
                tuple(_TERMINAL_PHASES),
            ).fetchall()
    except sqlite3.DatabaseError as exc:
        logger.warning("could not read state machine for stranded cards: %s", exc)
        return []

    out: list[str] = []
    for plan_id, updated_at in rows:
        if not plan_id:
            continue
        if _looks_like_fixture_plan(plan_id):
            continue
        try:
            state_ts = datetime.fromisoformat(
                updated_at.replace("Z", "+00:00")
            ).timestamp()
        except (ValueError, AttributeError):
            continue
        if state_ts < cutoff:
            # 状态机时间戳比窗口还老：历史遗留（含被迁移推后时间戳的
            # 计划），不可能是这次重启打断的。见 docstring 第 2 条。
            continue
        try:
            data = json.loads(
                card_state_path_for(plan_id).read_text(encoding="utf-8")
            )
        except (OSError, ValueError):
            continue
        if not isinstance(data, dict):
            continue
        if not (data.get("message_id") or data.get("telegram_message_id")):
            continue
        last_push = data.get("last_push_ts")
        if isinstance(last_push, (int, float)) and float(last_push) < state_ts:
            out.append(plan_id)
    return sorted(out)


def plan_routing_snapshot(plan_id: str) -> Optional[tuple[str, float]]:
    """Return ``(current_phase, updated_at_epoch)`` for ``plan_id``.

    2026-11-30: the notifier's self-heal age gate needs the plan's own
    state-change stamp when a card state carries no ``last_push_ts``
    (a card-state JSON written before that field existed, or a crash
    between a send and the state save).  The gate only trusts a
    ``plan_routing`` row that is TERMINAL and old — a running plan with
    a legacy card state still deserves its self-heal.

    Returns ``None`` when the database or the row is unavailable, or
    when ``updated_at`` cannot be parsed — the caller then keeps the
    pre-existing behaviour (self-heal).
    """
    state_db = _state_db()
    if not state_db.exists():
        return None
    try:
        with sqlite3.connect(str(state_db)) as conn:
            row = conn.execute(
                "SELECT current_phase, updated_at FROM plan_routing "
                "WHERE plan_id = ?",
                (plan_id,),
            ).fetchone()
    except sqlite3.DatabaseError as exc:
        logger.warning(
            "could not read plan_routing for %s: %s", plan_id, exc,
        )
        return None
    if not row:
        return None
    phase, updated_at = row
    try:
        ts = datetime.fromisoformat(
            str(updated_at).replace("Z", "+00:00")
        ).timestamp()
    except (ValueError, AttributeError):
        return None
    return (str(phase or ""), ts)


def list_plan_ids_with_pending_card_state() -> list[str]:
    """The plans whose card state says a push is still WAITING.

    2026-11-30: a push that the min-interval gate held back is
    recorded on the plan's card state (``pending_kinds``), so that the
    worker can deliver it once the window closes.  That record is on
    disk, so a restart has to find it again — otherwise the held card
    is lost exactly when the server is restarted, which is when the
    operator most wants to see what the notifier still has in hand.

    Only the card-state files are read (one small JSON per plan); the
    plans root is not walked any deeper than that.
    """
    plans_dir = _plans_dir()
    if not plans_dir.is_dir():
        return []
    out: list[str] = []
    try:
        entries = sorted(plans_dir.iterdir())
    except OSError:
        return []
    for entry in entries:
        if not entry.is_dir():
            continue
        path = entry / "notifications" / "feishu_card.json"
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        if not isinstance(data, dict):
            continue
        if not data.get("pending_kinds"):
            continue
        plan_id = data.get("plan_id") or entry.name
        if plan_id:
            out.append(str(plan_id))
    return sorted(out)


# ---------------------------------------------------------------------------
# Data fetch (in process — the route handlers, called directly)
# ---------------------------------------------------------------------------
#
# 2026-12-16: these four used to call this process's own HTTP API over
# ``urllib`` — ``GET http://127.0.0.1:8000/api/plan/{id}/status`` and its
# three siblings — from the notifier's worker thread.  That is one daemon
# talking to itself: the request queued behind the very work the notifier
# was reporting on, and on 2026-12-16 a :8000 restart left uvicorn waiting
# on ``Waiting for connections to close.`` for requests that this very
# module had opened.
#
# The endpoints are plain synchronous handlers, so the worker calls them
# **in this process** now: no socket, no queue, no request for the
# shutdown to wait on.  The answers are the same bodies the endpoints
# served, so every caller keeps working unchanged.
#
# The contract the four functions below keep, unchanged from the HTTP
# version:
#
# * a readable plan -> the handler's dict;
# * "no such plan" / "not started" / any non-200 -> ``None``;
# * any failure at all -> ``None``, logged, never raised.
#
# ``base_url`` is still accepted (and now ignored): the callers pass it,
# and rewriting their call sites is not this change's business.

DEFAULT_BACKEND_BASE = os.environ.get(
    "BACKEND_API_BASE_URL", "http://127.0.0.1:8000"
).rstrip("/")


def _route_handler(module_name: str, handler_name: str) -> Optional[Callable]:
    """Resolve a route handler **in this process**, or ``None``.

    The application module is imported **first**, on purpose.  Every
    route module imports it back (``import server as _server`` at the top
    of ``routes/plans.py``), and ``server.py`` imports the route modules
    at its own bottom — so importing ``routes.plans`` first lands in a
    half-initialized ``routes.plans`` and raises ``ImportError`` from
    inside ``server``.  Loading ``server`` first breaks that circle.

    The import is deferred on purpose too: ``routes`` reaches back into
    this package, so a module-level import here would be a cycle.
    """
    import importlib

    try:
        importlib.import_module("server")
        module = importlib.import_module(module_name)
    except Exception as exc:  # noqa: BLE001 — a fetch never raises
        logger.warning(
            "in-process route %s.%s is unavailable: %s",
            module_name, handler_name, exc,
        )
        return None
    handler = getattr(module, handler_name, None)
    if handler is None:
        logger.warning(
            "in-process route %s.%s does not exist",
            module_name, handler_name,
        )
    return handler


def _call_route_in_process(
    module_name: str, handler_name: str, *args: Any
) -> Optional[dict]:
    """Call a route handler in this process and normalise its answer.

    The HTTP version answered with a decoded body on 200 and with
    ``None`` on everything else.  The in-process version has to say the
    same thing about the three shapes the handlers can answer with:

    * a ``dict`` — the body, returned as-is;
    * a :class:`fastapi.responses.JSONResponse` — the handler's own
      status code decides: 200 is a body, anything else is a refusal
      (404 "Plan not found", 503 "plan data unavailable");
    * an :class:`fastapi.HTTPException` — the handler refused, which the
      HTTP version saw as a 4xx and answered with ``None``.

    Anything else (a handler that returns something that is not a dict,
    an unexpected error) is ``None`` as well, logged, never raised.

    The body is **encoded** before it is handed back, because the HTTP
    version delivered FastAPI's serialisation of it and a direct call
    delivers the handler's raw dict.  Without the encoding the two
    answers would differ in exactly the place it hurts: a ``datetime``
    in the payload is an ISO string over HTTP and a ``datetime`` object
    in process, and the caller's ``json.dumps`` of the card snapshot
    would raise where it did not before.
    """
    from fastapi import HTTPException
    from fastapi.encoders import jsonable_encoder
    from fastapi.responses import JSONResponse

    handler = _route_handler(module_name, handler_name)
    if handler is None:
        return None

    try:
        result = handler(*args)
    except HTTPException as exc:
        # A deliberate refusal — "no such plan", "not started yet".  The
        # HTTP version saw this as a 4xx and answered ``None``; warn at
        # DEBUG so a fresh plan does not spam ERROR.
        logger.debug(
            "in-process %s.%s refused: %s", module_name, handler_name, exc.detail,
        )
        return None
    except Exception as exc:  # noqa: BLE001 — a fetch never raises
        logger.warning(
            "in-process %s.%s failed: %s", module_name, handler_name, exc,
        )
        return None

    if isinstance(result, JSONResponse):
        if result.status_code != 200:
            logger.debug(
                "in-process %s.%s answered HTTP %s",
                module_name, handler_name, result.status_code,
            )
            return None
        try:
            result = json.loads(result.body)
        except (TypeError, ValueError) as exc:
            logger.warning(
                "in-process %s.%s returned an unreadable body: %s",
                module_name, handler_name, exc,
            )
            return None

    # The body the HTTP version delivered was FastAPI's serialisation of
    # the handler's answer.  Encoding it here is what makes the direct
    # call deliver the same answer and not merely a similar one.
    try:
        result = jsonable_encoder(result)
    except Exception as exc:  # noqa: BLE001 — a fetch never raises
        logger.warning(
            "in-process %s.%s returned an unencodable body: %s",
            module_name, handler_name, exc,
        )
        return None

    if not isinstance(result, dict):
        logger.warning(
            "in-process %s.%s returned %s, not a dict",
            module_name, handler_name, type(result).__name__,
        )
        return None
    return result


def fetch_plan_status(
    plan_id: str, base_url: str = DEFAULT_BACKEND_BASE
) -> Optional[dict]:
    """Return the body of ``GET /api/plan/{id}/status`` or ``None``.

    2026-09-23: the notifier used to rebuild a card from **three** reads
    — ``/summary`` + ``/execution/progress`` + ``/verification/progress``
    — taken at three instants, and then re-derived a verdict from the
    mixture. That is how the header came to describe a plan that did not
    exist (``plan_status`` documents the incident). The status endpoint
    returns all of it plus the verdict, read once, server-side.

    The response carries the same sub-payload shapes the three endpoints
    return, under ``summary`` / ``execution`` / ``verification``, so the
    card body keeps working unchanged.

    2026-12-16: the handler is called **in this process** instead of
    over HTTP — see the section comment above.
    """
    return _call_route_in_process("routes.plans", "get_plan_status", plan_id)


def fetch_summary(plan_id: str, base_url: str = DEFAULT_BACKEND_BASE) -> Optional[dict]:
    """Return the body of ``GET /api/plan/{id}/summary`` or ``None``.

    Returns ``None`` on any error (404, network, timeout) — the
    notifier treats this as "skip this rebuild cycle" and the plan
    is retried on the next event. Never raises.

    Plan ids often contain CJK characters or other non-ASCII bytes.
    The HTTP version percent-encoded them per RFC 3986 (``safe=""`` so
    ``/`` and ``:`` were also encoded — ``plan_id`` may legitimately
    contain ``:`` for legacy plans truncated to ``(`` on macOS APFS, but
    never ``/``).  In process the id is handed to the handler as it is,
    which is what the other in-process callers do.
    """
    return _call_route_in_process(
        "routes.plans", "get_plan_summary", None, plan_id,
    )


def fetch_execution_progress(
    plan_id: str, base_url: str = DEFAULT_BACKEND_BASE
) -> Optional[dict]:
    """Return the body of ``GET /api/execution/{id}/progress`` or ``None``."""
    return _call_route_in_process(
        "routes.execution", "get_execution_progress", plan_id,
    )


def fetch_verification_progress(
    plan_id: str, base_url: str = DEFAULT_BACKEND_BASE
) -> Optional[dict]:
    """Return the body of ``GET /api/verification/{id}/progress`` or ``None``.

    A ``None`` here usually means the verification round hasn't
    started yet for this plan — the notifier falls back to the
    progress card (which still renders the execution state) rather
    than treating it as a hard error.
    """
    return _call_route_in_process(
        "routes.verification", "get_verification_progress", plan_id,
    )