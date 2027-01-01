"""Verification API: start / reset / status / progress / repair / stop.

Extracted from ``server.py`` on 2026-09-25. The background machinery this
surface drives (watchdog ticks, the auto-repair loop, terminal persistence)
lives in ``verification_loop.py``. See ``routes/phases.py`` for the
late-binding rule that governs every module in this package.
"""

from __future__ import annotations

from fastapi import APIRouter

from typing import Dict, List, Optional, Set, Tuple, Any
from fastapi import HTTPException
from fastapi.responses import JSONResponse

# The deprecation marker for the two endpoints the lifecycle facade
# replaces (see ``backend/deprecation.py``). The header rides on the
# route class; this import brings the class and the log helper.
from deprecation import (
    DeprecatedAPIRoute,
    LIFECYCLE_START_PATH,
    LIFECYCLE_STOP_PATH,
    log_deprecated_endpoint,
)
from pathlib import Path, PurePosixPath, PureWindowsPath
from datetime import datetime
import json
import os
import re
import shutil
import signal
import sqlite3
import threading
import time

# Late binding into the application module: ``server`` owns the shared
# helpers, request models and module globals, and the suite monkeypatches
# them as ``server.<name>``. Reaching them through the module object —
# rather than importing them by value — is what keeps those patches
# effective. ``server`` seeds ``sys.modules['server']`` before importing
# this module (see the wiring at the bottom of server.py).
import server as _server

# The one rendering point.  The verification answers used to read the
# routing row and recompute the phase themselves, which made another
# answer about the plan's state — one that could disagree with the plan
# endpoint's and the execution endpoint's.  Now every outlet renders the
# same snapshot through this module's ``render_status``.
import plan_status  # noqa: E402

# 2026-10-23: 读侧与写侧共用同一条「verdicts → 索引桶」规则。
# ``verification_buckets`` 是那条规则的**唯一**实现：写侧
# ``VerificationExecutor._backfill_index_lists_from_verdicts`` 与读侧
# ``_derive_vp_buckets`` 都从它取，两边不可能再漂移。它是叶子模块
# （只依赖 typing），所以这里可以安全地模块级导入。
from verification_buckets import (
    BUCKET_COMPLETED,
    BUCKET_FAILED,
    BUCKET_SKIPPED,
    RETIRED_OBSOLETE,
    RETIRED_SUPERSEDED_BY,
    derive_index_buckets,
)

# 2026-12-30：Phase-3 **判定**结论的持久记录（sidecar）。它是叶子模块
# （只依赖 verification_buckets / utils.atomic_io / 标准库），所以这里可以
# 安全地模块级导入。
from verification_judged_results import (
    judged_buckets,
    judged_reasons,
    judged_round,
    judged_written_at,
    read_judged_results,
)

# ``plan_artifacts`` 是叶子模块（只依赖 pathlib / typing），所以这里可以安全地
# 模块级导入 —— 判定「这条 plan 走哪条分支」只有一个入口，见
# :func:`plan_artifacts.detect`；机器计划的文件名也只有一处定义，见
# :data:`plan_artifacts.MACHINE_PLAN_FILENAME`（本模块保留同名别名，调用点
# 不变，但「这个文件叫什么」不再有两份抄写）。
from plan_artifacts import BRANCH_VERIFICATION, MACHINE_PLAN_FILENAME, detect

# 2027-01-01：验证轮预算的**唯一控制点**。预算是按验证点（VP）数量推导的
# （``max(4, ceil(0.75 × n_vps))``），不是固定 4 —— 固定 4 只覆盖 44% 的
# 计划。``verification_round_budget`` 是叶子模块（只依赖 json / pathlib /
# typing），所以这里可以安全地模块级导入。
import verification_round_budget  # noqa: E402

# 2026-12-27: 「结束的计划不是还在验证」——读侧的那一半。写侧在
# ``state_authority``，读侧在 ``plan_state`` 的这一份纯规则里；两边用的是
# 同一份规则，所以一次读与一次写不会对同一条计划说出两个答案。
from plan_state import normalized_verification_verdict

# 2026-12-26: 裁决表里那两个字段名 —— 从**写侧**借，不在这里写第二遍
# （字段名漂一次，写侧盖了戳、读侧认不出来，失败 VP 的轮次与判定时间就
# 凭空消失）。执行器不 import ``server``，所以这里模块级导入不会闭环。
from verification_executor import (
    VERDICT_RECORDED_AT_FIELD,
    VERDICT_ROUND_FIELD,
)

# ``verification.convergence_metrics`` 是叶子模块（只依赖 datetime / typing），
# 所以这里可以安全地模块级导入 —— 收敛率的判定表只有一份：端点只负责取数与
# 转交，不重写口径。两份口径早晚会漂。
from verification.convergence_metrics import summarize

# 2026-12-17: ``verification_round_stage`` 是叶子模块（只依赖标准库），所以这里
# 可以安全地模块级导入 —— 轮次「卡在哪一步」这件事只有一份实现，写侧打点、
# 读侧（看门狗的 stall 检查）读的是同一个模块的同一个注册表。
import verification_round_stage

# ``bounded_log`` 是叶子模块（只依赖 os / threading / pathlib / typing），所以这里可以
# 安全地模块级导入 —— 轮转副本的命名规则只有一份实现，读侧与写侧不可能漂移。
from bounded_log import rotated_log_paths

# 2026-12-12: the typed "the provider chain ran out of budget" signal.
# The single-round path has to recognise it BEFORE the generic
# ``except Exception`` arm writes the round's terminal status — see
# ``start_verification``'s catch chain.
from capacity_wait import QuotaWaitExhausted

# 2026-12-13（复审第三轮 finding 6）：计划翻译那条路上的两种「不是翻译失败」
# 的失败 —— 配额耗尽与场景门拒绝。翻译器把它们**原样抛出**（见
# :mod:`verification_plan_translator`），这里负责给它们**等待**的答案。
#
# ``SceneProviderUnavailable`` 与 ``quota_exhaustion_signal_for_tool`` 住在
# ``coding_tool`` 里，而 ``coding_tool`` 不 import ``server`` —— 所以这里
# 模块级导入不会闭环。
from coding_tool import SceneProviderUnavailable, quota_exhaustion_signal_for_tool

# The route class carries the deprecation marker on the wire: the routes
# declared ``deprecated=True`` answer with a ``Deprecation: true`` header
# (see ``backend/deprecation.py``). The other routes of this router are
# untouched — they behave exactly as they did before.
router = APIRouter(route_class=DeprecatedAPIRoute)


# ---------------------------------------------------------------------------
# The round lease — the durable answer to "is a round running?" (2026-11-25)
# ---------------------------------------------------------------------------
#
# Why the lease and not the in-memory state
# ------------------------------------------
# ``_server._verification_state`` is *this process's* memory.  A backend
# restart empties it, and a round that is still running — its holder
# process outlived the backend that dispatched it, or another backend
# holds it — is invisible to it.  The plan's ``verification_round.lock``
# is the durable record: the round takes it when it dispatches, refreshes
# its ``heartbeat`` every ``_VERIFICATION_ROUND_LEASE_HEARTBEAT_SECONDS``
# while it runs, and deletes it when it gives the plan back.
#
# So the lease is what ``/reset`` and ``/start`` have to read.  A reset
# under a live round is overwritten by that round (the round keeps
# writing state), and a start beside one is a second round on the same
# plan.
#
# The two failure modes the lease has to keep apart
# --------------------------------------------------
# * **A live lease must refuse.**  The round is running: the heartbeat
#   is fresh and somebody is alive to hold it.  ``/reset`` answers 409
#   and ``/start`` answers 409 — ``force=true`` included, because
#   cancelling a round is ``/stop``'s job and nothing else's.
# * **A stale lease must not block.**  A round that died without
#   releasing leaves its lock behind; if that lock refused every reset
#   and every start, the plan would be locked out for good.  A lease is
#   stale when its heartbeat is older than the threshold, its holder's
#   pid is gone, and the plan has no live verification child left.  A
#   stale lease is removed by the reset (with a WARNING that says what
#   it was), and both endpoints carry on.
#
# Whose lease is it?  (2026-11-25)
# -------------------------------
# The lease's holder pid is the **backend process itself** — the round
# takes it with ``os.getpid()`` and a daemon thread refreshes its
# heartbeat.  So a lease of THIS process is not evidence: this process
# knows better than a file does whether it has a live round, and the
# in-memory state is the authority for that.  A lease of ours is
# therefore never allowed to block, and the in-memory guard decides
# instead.
#
# The lease file is evidence about **other** processes — a round that
# outlived a backend restart, or one another backend owns.  That is the
# case the guard is for, and it still refuses.
#
# The heartbeat threshold is the holder's own heartbeat interval times
# three: one missed beat may be a busy loop, two may be a hiccup, three
# is a holder that is not coming back.

#: How many missed heartbeats make the lease stale.
_ROUND_LEASE_STALE_HEARTBEATS = 3

#: The roles in the plan's process ledger that mean "a verification
#: child of this plan is running": the VP's own service process and the
#: sub-agent handle the VP drives.
_ROUND_LEASE_VP_ROLES = ("vp_service", "subagent")


def _round_lease_path(plan_dir: Path) -> Path:
    """The path of the plan's verification-round lease file."""
    from verification_loop import _verification_round_lock_path

    return _verification_round_lock_path(Path(plan_dir))


def _round_lease_holder(path: Path) -> Dict[str, Any]:
    """What the lease file says about its holder (``{}`` when unreadable)."""
    from verification_loop import _read_verification_round_lock

    try:
        return _read_verification_round_lock(Path(path)) or {}
    except Exception:  # noqa: BLE001 — a damaged lease is not a verdict
        return {}


def _lease_heartbeat_age(holder: Dict[str, Any], path: Path) -> Optional[float]:
    """How many seconds ago the lease's heartbeat was written.

    ``None`` when the age cannot be established at all (no readable
    timestamp and no readable file).  The file's own mtime is the
    fallback: it is the moment the lease was last touched, which is the
    moment its heartbeat was last refreshed.
    """
    raw = (holder or {}).get("heartbeat")
    moment: Optional[float] = None
    if isinstance(raw, (int, float)) and not isinstance(raw, bool):
        moment = float(raw)
    elif isinstance(raw, str) and raw.strip():
        try:
            moment = datetime.fromisoformat(raw.strip()).timestamp()
        except ValueError:
            moment = None
    if moment is None:
        try:
            moment = Path(path).stat().st_mtime
        except OSError:
            return None
    return max(0.0, time.time() - moment)


def _ledger_pid_is_alive(record: Any) -> bool:
    """Whether the process the ledger records is still running.

    The ledger is a *record*, not a witness: a process that died
    without an exit event stays in it.  So the pid is asked directly —
    and when the record carries the process' start time, the live
    process' start time is compared with it, so a recycled pid is not
    mistaken for the process that was recorded.

    ``os.kill(pid, 0)`` is a liveness hint, not identity: its
    ``PermissionError`` (EPERM) says only that the pid exists and
    belongs to somebody this process may not signal.  On macOS that is
    exactly what a *recycled* pid handed to a system process looks
    like, so EPERM must fall through to the identity probe rather than
    answering "alive" on its own.
    """
    try:
        pid = int(getattr(record, "pid", 0) or 0)
    except (TypeError, ValueError):
        return False
    if pid <= 0:
        return False
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        pass  # EPERM is not identity; the probe below decides
    except OSError:
        return False
    try:
        create_time = float(getattr(record, "create_time", 0.0) or 0.0)
    except (TypeError, ValueError):
        create_time = 0.0
    try:
        from process_identity import CREATE_TIME_TOLERANCE, probe_result

        identity, readable = probe_result(pid)
    except Exception:  # noqa: BLE001 — an unreadable identity is no verdict
        return True
    if identity is None:
        # The kernel was read and the pid names no process → gone.
        # The kernel could not be read → conservative, as before.
        return not readable
    if (
        create_time > 0
        and identity.create_time is not None
        and abs(identity.create_time - create_time) > CREATE_TIME_TOLERANCE
    ):
        return False
    return True


def _plan_has_live_vp_child(plan_dir: Path) -> bool:
    """Whether the plan still has a live verification child process.

    The holder of the lease is the *dispatcher*; the work (the VPs)
    runs in children of their own.  A holder that died while its VPs
    kept running has left work behind, and that work is a reason NOT to
    call the lease stale.
    """
    try:
        import process_ledger

        records = process_ledger.live_records(Path(plan_dir)) or {}
    except Exception:  # noqa: BLE001 — a damaged ledger is not a verdict
        return False
    for record in dict(records).values():
        role = str(getattr(record, "role", "") or "")
        if role not in _ROUND_LEASE_VP_ROLES:
            continue
        if _ledger_pid_is_alive(record):
            return True
    return False


def _round_lease_state(plan_dir: Path) -> Dict[str, Any]:
    """What the plan's round lease says about a running round.

    The returned dict carries:

    ``present``   the lease file exists;
    ``live``      a round is really running: the heartbeat is fresh AND
                  somebody is alive to hold it — the holder's pid, or a
                  live verification child of the plan;
    ``stale``     the lease is provably dead: the heartbeat is older
                  than the threshold, the holder's pid is gone, and the
                  plan has no live verification child;
    ``same_process``  the holder IS this process (its pid is ours);
    ``blocking``  the lease has to be respected: somebody is ALIVE to
                  hold it — the holder's pid, or a live verification
                  child of the plan — and the holder is not this very
                  process (see below);
    ``holder``    the record the lease file carries;
    ``age``       the heartbeat age in seconds.

    A crash residue is not a round (2026-11-27)
    --------------------------------------------
    The blocking rule used to be "the lease is present and not provably
    stale", and "not provably stale" was a question about the
    **heartbeat**: a lease whose holder had died kept a fresh heartbeat
    for up to three intervals (10s x 3 = 30s), and until that heartbeat
    aged out the lease looked alive.  So a crashed round's leftover
    lock kept refusing starts for half a minute after the process that
    held it was gone.

    A lease is evidence about **processes**, so the question it has to
    answer is about processes too: the holder's pid, or a live
    verification child of the plan.  The heartbeat only decides
    ``stale`` — it is how a lease with no readable pid at all is
    eventually given up on.

    A lease held by THIS process is not evidence (2026-11-25)
    ----------------------------------------------------------
    The lease's holder pid is the backend process itself: the round
    takes the lease with ``os.getpid()`` and a daemon thread refreshes
    its heartbeat.  So a lease whose holder is us says nothing that
    this process does not already know better: the in-memory state
    (``_server._verification_state``'s status and thread) is
    authoritative for a round of ours, and it is what the guard falls
    back to.

    The lease file is therefore NOT evidence **for this process** — it
    is evidence about *other* processes.  Two consequences:

    * a lease we hold ourselves never blocks a reset or a start.  The
      moment a round of ours dies, its lease file may still be on disk
      with a fresh heartbeat: the thread that owns it is on its way to
      its ``finally`` (which releases the lease), and the file outlives
      that moment.  Refusing there would block the recovery path the
      death sequence opens — and the round that starts next waits for
      the lease properly anyway (``_acquire_verification_round_lease``
      waits up to 30s for the old holder to let go);
    * a lease held by ANOTHER process is evidence about a round this
      process cannot see — a round that outlived a backend restart, or
      one another backend owns.  That is the case the guard exists
      for, and it still refuses.

    Note that a lease of ours can never be *stale* either: its holder
    is alive by definition (it is us), so the stale rule — which needs
    a dead holder — does not reach it.
    """
    from verification_loop import (
        _VERIFICATION_ROUND_LEASE_HEARTBEAT_SECONDS,
        _pid_is_alive,
    )

    threshold = (
        float(_VERIFICATION_ROUND_LEASE_HEARTBEAT_SECONDS)
        * _ROUND_LEASE_STALE_HEARTBEATS
    )
    path = _round_lease_path(plan_dir)
    state: Dict[str, Any] = {
        "present": False,
        "live": False,
        "stale": False,
        "same_process": False,
        "blocking": False,
        "holder": {},
        "holder_pid": None,
        "heartbeat": None,
        "age": None,
        "path": str(path),
        "threshold_seconds": threshold,
    }
    try:
        state["present"] = Path(path).exists()
    except OSError:
        state["present"] = False
    if not state["present"]:
        return state

    holder = _round_lease_holder(path)
    state["holder"] = holder
    state["heartbeat"] = holder.get("heartbeat")
    try:
        holder_pid = int(holder.get("pid"))
    except (TypeError, ValueError):
        holder_pid = 0
    state["holder_pid"] = holder_pid

    age = _lease_heartbeat_age(holder, path)
    state["age"] = age
    fresh = age is not None and age <= threshold
    holder_alive = holder_pid > 0 and bool(_pid_is_alive(holder_pid))
    vp_alive = _plan_has_live_vp_child(plan_dir)

    state["same_process"] = bool(holder_pid > 0 and holder_pid == os.getpid())
    state["live"] = bool(fresh and (holder_alive or vp_alive))
    state["stale"] = bool(
        not fresh
        and not holder_alive
        and not vp_alive
    )
    # The lease blocks only while somebody is ALIVE to hold it.  A
    # holder that died and left a fresh heartbeat behind is a crash
    # residue, not a running round, and it must not keep the plan out
    # of recovery (see the docstring above).
    state["blocking"] = bool(
        state["present"]
        and not state["stale"]
        and not state["same_process"]
        and (holder_alive or vp_alive)
    )
    return state


def _clear_stale_round_lease(plan_dir: Path, lease: Dict[str, Any]) -> bool:
    """Delete a provably stale lease.  ``True`` when it was removed.

    The WARNING is the point: the operator has to be able to see that
    the plan was unlocked by a *stale* lease and not by a round that
    ended.
    """
    path = Path(str(lease.get("path") or _round_lease_path(plan_dir)))
    try:
        os.unlink(str(path))
    except FileNotFoundError:
        return False
    except OSError as exc:
        _server.logger.warning(
            "[reset] could not remove the stale round lease %s: %s",
            path, exc,
        )
        return False
    _server.logger.warning(
        "[reset] removed a STALE verification round lease path=%s "
        "holder_pid=%s heartbeat_age=%.0fs — the holder is gone and the "
        "plan has no live verification child, so the stale lease no "
        "longer blocks recovery",
        path, lease.get("holder_pid"), float(lease.get("age") or 0.0),
    )
    return True


class ArchivedPlanError(Exception):
    """Raised when a verification mutation targets an archived plan."""


#: The keys of the loop-tracking payload that are **safety counts** rather
#: than part of the verdict set a reset throws away.
#:
#: 2026-11-27.  Both of them answer the same question — *how many times
#: has this plan already been answered by the machine?*  A reset does not
#: un-ask the question, so it must not un-count the answer.
_SAFETY_COUNT_KEYS = ("unjudged_streak", "terminal_auto_streak")

#: The loop-tracking file a reset deletes (and then re-writes with the
#: safety counts in it).
_LOOP_TRACKING_FILENAME = "verification_loop_tracking.json"


def _read_safety_counts(plan_dir: Path) -> Dict[str, int]:
    """The safety counts the loop-tracking file carries, if any.

    2026-11-27.  Two of the keys in ``verification_loop_tracking.json``
    are **safety counts**, not part of the verdict set:

    * ``unjudged_streak`` — how many rounds in a row the chain could
      not be judged at all;
    * ``terminal_auto_streak`` — how many times the clock has been
      asked what happens to this plan at the terminal branch.

    A reset discards the *verdicts* (which points failed, how often the
    same failure repeated) — that is what a reset is for.  It does not
    un-ask the questions the machine has already answered on the plan's
    behalf, so these two counts survive it.

    A count that cannot be read is **not** repaired: a half-written
    counter is not evidence about anything.  A missing key, a value
    that is not an ``int`` (``True`` is not a count — ``bool`` is a
    subclass of ``int``) and a negative count all read as "no count".
    """
    path = plan_dir / _LOOP_TRACKING_FILENAME
    counts: Dict[str, int] = {}
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return counts
    if not isinstance(raw, dict):
        return counts
    for key in _SAFETY_COUNT_KEYS:
        value = raw.get(key)
        if isinstance(value, bool) or not isinstance(value, int):
            continue
        if value <= 0:
            continue
        counts[key] = int(value)
    return counts


def _write_safety_counts(plan_dir: Path, counts: Dict[str, int]) -> None:
    """Write the safety counts back into the loop-tracking file.

    2026-11-27.  The write is **atomic** (a temporary file next to the
    target, then ``os.replace``): a half-written JSON would be read as a
    corrupt file, which loses the count — the one thing this file is
    for.

    Best-effort: a reset that cannot preserve a counter is still a
    reset.  The plan must not be locked out of recovery because a
    counter could not be written, so a failure here is a warning and
    nothing more.
    """
    if not counts:
        return
    path = plan_dir / _LOOP_TRACKING_FILENAME
    payload: Dict[str, Any] = {"version": 2}
    for key in _SAFETY_COUNT_KEYS:
        value = counts.get(key)
        if value:
            payload[key] = int(value)
    tmp = path.with_name(path.name + ".tmp")
    try:
        with tmp.open("w", encoding="utf-8") as fh:
            json.dump(payload, fh, ensure_ascii=False)
        os.replace(tmp, path)
    except OSError:
        _server.logger.warning(
            "[reset] could not preserve the safety counts in %s",
            path, exc_info=True,
        )
        try:
            tmp.unlink()
        except OSError:
            pass


def _normalize_verification_status(raw_status: str) -> str:
    """Map orchestrator internal values to the public status set."""
    if not raw_status:
        return "not_started"
    return _server._VERIFICATION_STATUS_NORMALIZATION.get(raw_status, raw_status)


def _open_verification_state():
    """Open the SQLite state-machine connection and verification repos."""
    from state_machine.db.connection import open as open_db
    from state_machine.db.schema import migrate
    from state_machine.repositories.routing_repository import RoutingRepository
    from state_machine.repositories.verification_repository import VerificationRepository

    conn = open_db(_server._state_db_path())
    migrate(conn)
    return conn, RoutingRepository(conn), VerificationRepository(conn)


def _reset_routing_phase_to_verification(conn, plan_id: str) -> bool:
    """把计划的相位重置为 ``verification``，并清掉 substage。

    写入走状态权威（``state_authority.apply``）：相位列与版本列是权威的列，
    绕过它写进去的值，权威自己不知道 —— 版本不会自增、审计里没有这一笔、
    并发写者看到的也不是权威承诺过的那个状态。相位重置必须走那扇门。

    2026-11-26（合并 origin/main）：重置**不再清** ``verification`` 列。
    那一列现在只装冻结基线，唯一的写者是
    ``RoutingRepository.write_verification_baseline``（架构决策点 3）；
    相位重置把它一起清掉，等于让第二个写者抹掉冻结基线 —— 而基线不是
    验证状态，重置相位并不作废它。所以这里只写 ``substage``。

    读取走仓储（``RoutingRepository.current``）：路由层**不自己读表判断相位**。
    它要的那一格（当前相位与版本）是期望，不是判决 —— 期望由权威在写之前的
    同一个事务里重新核对，所以这一读只是「我以为是这样」，由权威来定夺。
    真正读表的是仓储，真正写表的是权威，路由层只负责说清楚自己想改成什么。

    期望带着这一行**读到**的相位与版本：权威在写之前会重新核对它们，
    所以一条在我们读之后被别人改写过的行会被拒绝而不是被盖掉 —— 那种情况
    下重读一次再写（读到的相位变了，重置的语义不变：计划回到「在验证阶段、
    没有在跑」）。

    返回 ``True`` 表示相位确实被重置了；计划没有 routing 行时返回
    ``False``（没有行可改）；权威拒了三次也返回 ``False`` —— 那种情况下
    相位留在原地，所以**留一条 warning**：一次静默的拒绝会让调用方以为
    计划已经回到验证阶段，而它其实还卡在原处。
    """
    import state_authority
    from state_authority import Actor, Expectation, Transition
    from state_machine.repositories.routing_repository import RoutingRepository

    routing = RoutingRepository(conn)

    for _attempt in range(3):
        row = routing.current(plan_id)
        if row is None:
            # 没有 routing 行就没有相位可重置 —— 与旧实现（一条影响 0 行的
            # UPDATE）一致，不算错误。
            return False
        result = state_authority.apply(
            plan_id,
            Expectation(
                phase=row.get("current_phase"),
                version=int(row.get("version") or 0),
            ),
            Transition(
                target_phase="verification",
                table_writes={
                    "plan_routing": {"substage": None},
                },
                # 相位历史不动：重置改的是「现在在哪」，不是「走过哪」。
                completed_phases=[],
                # 重置是操作者的动作，不是工作流的一步 —— 冻结的相位边表
                # 不参与判断。
                enforce_transition=False,
                reason="routes.verification.reset_rounds",
            ),
            Actor(role="routes.verification"),
            db_path=state_authority.db_path_of(conn),
        )
        if result.ok:
            # 相位真的动了 → 它可能离开了失败相位，那条失败复核就在这一刻
            # 过期了。退役是**同一条规则**（``failure_review`` 模块里的那个
            # 钩子），写在写落库之后；写没落库就不退役。
            #
            # 这一步是「所有相位变更路径都退役」里的第四条：前三条是状态机
            # 的迁移、它的强制写、路由仓储的 CAS，而重置轮次是操作者直接把
            # 相位拨回 ``verification`` —— 它同样能让一条失败的计划离开失败
            # 相位。
            try:
                from failure_review import (
                    retire_failure_reviews_on_phase_change,
                )

                retire_failure_reviews_on_phase_change(
                    plan_id, row.get("current_phase"), "verification",
                )
            except Exception:  # noqa: BLE001 — 一个问题退役不了不是失败。
                _server.logger.warning(
                    "[verification] the failure reviews of plan %s could "
                    "not be retired after the phase reset",
                    plan_id,
                    exc_info=True,
                )
            return True
    # 权威拒了三次：相位还在原地（多半是 ``verification_repairing``），而
    # 计划因此留在一个「重置不了」的相位上。这件事必须留痕 —— 一次静默的
    # 拒绝等于一次「计划已经回到验证阶段」的谎，而计划其实还卡在那里。
    _server.logger.warning(
        "[verification] the phase roll for %s was refused by the authority "
        "(%s) — the plan stays where it was",
        plan_id,
        result.code.value if result.code else "unknown",
    )
    return False


def _archived_plan_response(plan_dir: Path):
    """Return a ``410 {"error": "archived"}`` response, or ``None``.

    VP-020 contract (``tests/integration/api/test_archived_plan_write_returns_410.py``):
    a plan whose directory name sorts at or before the archive cutoff
    is READ-ONLY. Every write endpoint that targets it must answer 410
    and leave all four ``plan_*`` tables untouched.

    Returning the response instead of raising lets each handler place
    the guard at the point where it knows its own 404 has already
    passed — and keeps the function usable from handlers that return
    ``JSONResponse`` directly rather than raising ``HTTPException``.

    2026-09-14: the guard existed only on the two *start* endpoints.
    ``/execution/{id}/stop``, ``/verification/{id}/stop``,
    ``/plan/{id}/state`` and ``/plan/{id}/phase`` all mutated archived
    plans, so the parametrised VP-020 matrix had 5 red cases.
    """
    from state_machine.db.archive_scan import CUTOFF_2026_08_05, classify_plan

    if classify_plan(Path(plan_dir), CUTOFF_2026_08_05) == "archived":
        return JSONResponse(status_code=410, content={"error": "archived"})
    return None


#: Phases a verification start/reset may not touch by default: the plan is
#: closed (``completed``) or archived (``archived``).  ``failed`` is NOT
#: here — the operator escape hatch for a failed plan is reset_rounds and
#: it stays open; ``stopped`` keeps its existing behaviour.
_TERMINAL_REOPEN_GUARDED_PHASES = frozenset({"completed", "archived"})


def _closed_plan_reopen_gate(
    plan_id: str,
    plan_dir: Path,
    *,
    reopen_completed: bool,
    endpoint: str,
):
    """Refuse a start/reset on a closed plan unless ``reopen_completed``.

    Returns a ``409 {"error": "plan_completed", ...}`` response when the
    plan's current phase is ``completed`` or ``archived`` and the caller
    did not opt in with ``reopen_completed=true``; returns ``None`` when
    the request may proceed.

    A phase read failure is NOT allowed to forbid the request: the
    downstream repository / admission gates still enforce their own
    phase predicates, and inventing a refusal from an unreadable row
    would turn a read hiccup into an outage.  The failure is logged.

    When the caller DID opt in, the reopen is written to the log with
    the plan id, endpoint and phase — that is the audit trail for the
    one path that can move a done plan back into work.
    """
    try:
        phase = _server.PlanState(plan_dir).get_current_phase()
    except Exception:  # noqa: BLE001 — read failure falls through to downstream gates
        _server.logger.exception(
            "[verification_reopen_guard] could not read current phase for "
            "plan=%s endpoint=%s", plan_id, endpoint,
        )
        return None
    if phase not in _TERMINAL_REOPEN_GUARDED_PHASES:
        return None
    if reopen_completed:
        _server.logger.warning(
            "[verification_reopen] plan=%s endpoint=%s phase=%s "
            "reopen_completed=true — operator re-opened a closed plan",
            plan_id, endpoint, phase,
        )
        return None
    return JSONResponse(
        status_code=409,
        content={
            "error": "plan_completed",
            "detail": (
                f"plan {plan_id} is closed (phase={phase}); "
                "已收尾的计划需显式 reopen — send reopen_completed=true "
                "to re-open it on purpose"
            ),
            "current_phase": phase,
        },
    )


def _ensure_verification_plan(plan_id: str) -> None:
    """Reject archived plans before any SQLite mutation."""
    from state_machine.db.archive_scan import CUTOFF_2026_08_05, classify_plan

    plan_dir = _server._plan_dir(plan_id)
    if classify_plan(plan_dir, CUTOFF_2026_08_05) == "archived":
        raise ArchivedPlanError(plan_id)


def _conflict_reason(exc: Exception) -> str:
    """Map repository conflict details to the public API reason."""
    return "stage_mismatch" if "predicate mismatch" in str(exc) else "version_mismatch"


def _conflict_envelope(exc: Exception) -> Dict[str, Any]:
    """The one envelope a routing conflict travels in.

    The conflict comes out of the authority — the CAS is a
    version-checked write inside it — and the authority's codes are the
    contract:

    * ``STATE_NOT_ALLOWED`` when the **phase** is what refused (the
      predicate did not hold, or the phase could not be moved);
    * ``VERSION_CONFLICT`` when somebody else wrote the row between the
      read and the write;
    * ``PLAN_LOCK_TIMEOUT`` when the plan was busy for longer than the
      authority is willing to wait.

    The envelope carries the phase and the version the conflict was
    made against, so the caller knows which state it has to re-read.

    The code is the one the conflict **carries** (``ConflictError.code``
    — the authority's own reason code), not the one its message
    happens to look like: a conflict about the **write** that was read
    as "somebody else wrote the row" sends the operator looking for a
    writer that was never there.  A conflict that carries no code is
    about the row's state, and the text is the only thing that tells
    the two apart — so the text is the **fallback**, not the rule.
    """
    import state_authority as _state_authority

    code = getattr(exc, "code", None)
    if code is None:
        text = str(exc)
        phase_refused = (
            "predicate mismatch" in text
            or "the phase could not be moved" in text
        )
        code = (
            _state_authority.ReasonCode.STATE_NOT_ALLOWED
            if phase_refused
            else _state_authority.ReasonCode.VERSION_CONFLICT
        )
    return _state_authority.refusal_body(
        _state_authority.ApplyResult(
            ok=False,
            code=code,
            version=int(getattr(exc, "current_version", 0) or 0),
            phase=getattr(exc, "current_phase", None),
        )
    )

def _plan_stop_record(plan_id: str) -> Optional[Any]:
    """The plan's stop record, or ``None`` when it is not stopping.

    The record is written when the stop closes its gate and cleared when
    the stop's finalize parks the plan.  It is the one piece of state
    that says "a stop is in progress for this plan", and it says *which*
    work is stopping — the scope — which the phase alone does not.

    The record is process-local, so a backend that restarted in the
    middle of a stop has lost it.  A record that cannot be read is not
    a stop: a start that is refused by a record nobody can read would
    be a plan nobody can start.
    """
    import stop_state

    try:
        return stop_state.get(plan_id)
    except Exception:  # noqa: BLE001 — an unreadable record is not a stop
        _server.logger.exception(
            "[verification_stopping] could not read the stop record plan=%s",
            plan_id,
        )
        return None


def _read_verification_checkpoint(plan_dir: Path) -> Optional[dict]:
    """The plan's pause checkpoint, when it is a *verification* one.

    ``pause_state`` owns the file's shape; this reader only answers the
    question the start endpoint asks: "is there an interrupted
    verification round that this start should resume?".

    A checkpoint of another kind — an interrupted *execution* — is not
    ours. It must survive untouched, or the execution resume would lose
    the trace it was written for.

    **A checkpoint that names a TERMINATED round is not ours either.**
    The kind says which side wrote it; the reason says whether the work
    it names is still unfinished. A verification loop that ENDED with the
    plan's work unfinished leaves a checkpoint too (its reason is
    ``verification_terminal``), and reading that one as "an interrupted
    round to resume" resumes a round that has already ended: the start
    picks the dead round up again, the round number never advances, and
    the plan is stuck on a round that is over. The distinction lives in
    :func:`pause_state.is_resume_point` — one place, so the facade and
    this reader cannot answer the question differently.
    """
    try:
        from pause_state import is_resume_point, read_pause_checkpoint

        checkpoint = read_pause_checkpoint(plan_dir)
    except Exception:  # noqa: BLE001 — an unreadable checkpoint is "no checkpoint"
        return None
    if not isinstance(checkpoint, dict):
        return None
    if checkpoint.get("kind") != "verification":
        return None
    if not is_resume_point(checkpoint):
        # Terminated, not interrupted: there is no round here to resume.
        return None
    return checkpoint


def _released_round_numbers(row: Optional[dict]) -> frozenset:
    """The round numbers this row has handed back.

    2026-11-01 (verification convergence, §2 / §3): a round that was
    blocked BEFORE it dispatched any verification point — the
    base-drift preflight, the service preflight — did not measure
    anything, so it must not consume a round number.
    ``VerificationRepository.release_round`` hands the number back: the
    counter is rewound by exactly one and the release is recorded in
    ``executor_state["released_rounds"]`` as
    ``{round, reason, released_at}``.

    This reads that record back. The blob is free-form — it can be
    missing, hold a JSON string, hold a list, or hold entries that are
    not dictionaries with an integer round number. None of that is a
    reason to raise: a start must not die because an audit record is
    odd. Anything unrecognisable reads as "nothing was handed back".

    The result is a SET of rounds, so the SAME round handed back twice
    is ONE hand-back, not two — counting the entries instead of the
    rounds would rewind the counter twice and skip a round.  A
    malformed entry is read as "nothing was handed back" for that
    entry alone; the other entries are unaffected.
    """
    state = (row or {}).get("executor_state")
    if isinstance(state, (bytes, bytearray)):
        state = state.decode("utf-8", errors="replace")
    if isinstance(state, str):
        try:
            state = json.loads(state)
        except (TypeError, ValueError):
            return frozenset()
    if not isinstance(state, dict):
        return frozenset()
    released = state.get("released_rounds")
    if not isinstance(released, list):
        return frozenset()

    numbers = set()
    for entry in released:
        if not isinstance(entry, dict):
            continue
        try:
            number = int(entry.get("round"))
        except (TypeError, ValueError):
            continue
        if number > 0:
            numbers.add(number)
    return frozenset(numbers)


def _preserved_release_ledger_blob(raw: Any) -> Optional[str]:
    """The ``executor_state`` blob a hard reset writes back: the ledger only.

    2026-12-22 (VP-028): ``executor_state`` is a free-form blob with
    more than one key owner — the release ledger (``released_rounds``,
    written by ``VerificationRepository.release_round``) and the runtime
    keys (``orphaned_vp_ids``, the zero-progress counter).  A hard reset
    used to NULL the whole column, and that took the ledger with it:
    the audit trail stopped saying which round numbers were handed
    back.

    The ledger is an AUDIT trail — it may be read, never cleared and
    never rewritten.  So a reset keeps it and drops everything else: the
    blob written back holds ``released_rounds`` and nothing else, with
    the entries verbatim (same count, same round / reason /
    ``released_at``).

    The read is tolerant, with the same semantics the repository's own
    reader uses: a blob that is not a JSON object, or a
    ``released_rounds`` that is not a list, reads as "there is no
    ledger" — and then the reset writes NULL, exactly as it did
    before.

    Args:
        raw: the column as the database holds it (text, bytes or an
            already-decoded object).

    Returns:
        The JSON text of the blob to write back, or ``None`` when there
        is no ledger to preserve (the caller then writes NULL).
    """
    blob = raw
    if isinstance(blob, (bytes, bytearray)):
        try:
            blob = blob.decode("utf-8")
        except UnicodeDecodeError:
            return None
    if isinstance(blob, str):
        try:
            blob = json.loads(blob)
        except (TypeError, ValueError):
            return None
    if not isinstance(blob, dict):
        return None
    released = blob.get("released_rounds")
    if not isinstance(released, list):
        return None
    return json.dumps({"released_rounds": released}, ensure_ascii=False)


def _clear_runtime_state_keeping_release_ledger(
    conn: sqlite3.Connection, plan_id: str, now: str,
) -> None:
    """Clear the runtime columns, keeping the release ledger in place.

    2026-12-22 (VP-028): the ledger lives in ``executor_state``, so a
    whole-column clear erases the audit trail.  The write is therefore
    KEY-SCOPED: the ledger is read, every other key of the blob is
    dropped, and the ledger is written back verbatim.  A row without a
    ledger keeps the NULL semantics it has always had.

    The read and the write share ONE transaction (``BEGIN IMMEDIATE``),
    the way the repository's own merge does it: the ledger is written
    by another writer (``release_round``), and a read taken outside the
    write transaction could drop a release that landed in between.
    """
    owns_transaction = not conn.in_transaction
    if owns_transaction:
        conn.execute("BEGIN IMMEDIATE")
    try:
        row = conn.execute(
            "SELECT executor_state FROM plan_verification WHERE plan_id = ?",
            (plan_id,),
        ).fetchone()
        blob = _preserved_release_ledger_blob(row[0] if row else None)
        conn.execute(
            "UPDATE plan_verification SET "
            "runtime_state = NULL, executor_state = ?, "
            "progress_state = NULL, verdicts = NULL, "
            "execution_results = NULL, verification_stop_reason = NULL, "
            "started_at = NULL, updated_at = ? "
            "WHERE plan_id = ?",
            (blob, now, plan_id),
        )
        # 2026-12-30: 账本与那一列是同一份事实的两个家 —— 清掉一个
        # 就得清掉另一个，否则重置之后旧裁决还在，桶又从它们派生出来。
        # 同一个事务：清一半的状态不是状态。
        conn.execute(
            "DELETE FROM plan_verdict_ledger WHERE plan_id = ?",
            (plan_id,),
        )
        if owns_transaction:
            conn.execute("COMMIT")
    except BaseException:
        if owns_transaction:
            try:
                conn.execute("ROLLBACK")
            except sqlite3.OperationalError:
                pass
        raise


def _resolve_start_round(
    current_row: Optional[dict], checkpoint: Optional[dict],
) -> Tuple[int, bool]:
    """The round this start runs, and whether it resumes an interrupted one.

    An interrupted round must be **resumed, not replaced**: the round
    number is the contract a plan's verdicts, report and repair tasks
    are written against, and starting "round N+1" for work that was
    already half-done in round N loses that work and mislabels it.

    Two independent traces say "there is an interrupted round":

    * a ``kind="verification"`` checkpoint — the operator pressed stop,
      and the stop wrote the round, the verdicts and the VPs it cut
      short (``_write_verification_checkpoint``);
    * a ``plan_verification`` row whose status is still ``running``,
      ``loop_stopped`` or ``waiting_for_quota`` with a round > 0 — the
      process was killed before it could write anything, or the round
      was parked because every provider ran out of capacity, so the row
      is all that is left.

    Either one is enough. When neither is there the plan's last round
    really did finish, and the next round is the next one.

    2026-11-15: ``waiting_for_quota`` joined the interrupted states. A
    round parked for capacity is not a finished round: it keeps its
    number and the verdicts it had already collected, and the start
    that follows the park has to pick THAT round back up. Answering
    ``round + 1`` for it would relabel half-done work under a round
    that never ran — the same mislabelling the other two interrupted
    states are protected from.

    2026-12-20 (round-semantics fix, defect 1): the ORDER of
    the readings is part of the contract. The interrupted / parked row
    is read FIRST, and it is read as "this round is unfinished, resume
    it where it is". The release ledger
    (``executor_state["released_rounds"]``, written by
    ``release_round``) used to be read first, and it moved the start
    past the round that was still in flight: a plan parked on round 1
    with a stale ``released_rounds`` entry naming round 2 was resumed
    as round 2, so round 1's FAILED / DEFERRED verdicts — the ones the
    park was holding — were judged under a round that never ran, or
    dropped.

    The ledger is an AUDIT trail — "this number was handed back" — and
    it is not a resume source. It is read for exactly ONE question:
    does a checkpoint name a round that was handed back (and therefore
    claims no round)?

    2026-12-21 (repair-06, PRD decision point 0 / VP-010 (3)/(4)):
    the ledger takes NO part in choosing the round that runs. The
    round this start WRITES is derived from the authoritative counter
    and from nothing else: for a row that is not interrupted it is
    ``current_round + 1``. The ledger used to VOTE — it named the
    round above the counter, and that number was the round that ran —
    which made the audit trail a SECOND source of rounds: the same
    counter wrote different rounds depending on the ledger. A release
    rewinds the counter by exactly one, so the counter's next round IS
    the handed-back number; the ledger only records WHICH number was
    handed back. The ledger stays an audit trail: it is never deleted,
    cleared or rewritten.

    The interrupted reading and the checkpoint reading cannot both
    decide one row, and the interrupted one wins: a plan must never
    sit on the same round forever, and it must never skip the round
    that still has verdicts waiting to be judged.

    2026-12-22 (VP-011, PRD decision point 1): the four criteria are
    the contract, and this docstring is where they are written down:

      (1) an interrupted / parked state is answered FIRST — the
          stopped/parked state wins, and the ledger is not consulted
          for it;
      (2) otherwise the round this start runs is derived from the
          authoritative counter ``plan_verification.round`` and from
          nothing else;
      (3) ``released_rounds`` is an AUDIT trail: it never votes, it
          never raises the start, and the only question it is asked
          here is "does a checkpoint name a round that was handed
          back?".  That is why it is not even read unless a checkpoint
          names a round — a record that is never consulted cannot move
          the start;
      (4) a ledger that is missing, empty, not a list, holds
          non-dict entries, holds non-numeric rounds, or holds the
          SAME round twice never raises and never makes the start skip
          a round — it reads as "nothing was handed back".  A repeated
          round is de-duplicated to the one round it names, and it
          still means THAT round was handed back (a checkpoint naming
          it claims no round); the start itself still comes from the
          single authority.

    Returns ``(next_round, resumed)``.
    """
    row = current_row or {}
    current_round = int(row.get("round") or 0)
    status = str(row.get("verification_status") or "").lower()
    checkpoint_round = int((checkpoint or {}).get("verification_round") or 0)
    # The ledger is read ONLY when a checkpoint names a round — that is
    # the single question it is asked ("was the round this checkpoint
    # names already handed back?").  With no checkpoint naming a round
    # the ledger is not read at all, so a record that never gets
    # consulted cannot move the start.
    released = (
        _released_round_numbers(row) if checkpoint_round > 0 else frozenset()
    )

    # The interrupted / parked state comes FIRST. A row that still says
    # ``running`` / ``loop_stopped`` / ``waiting_for_quota`` with a
    # round > 0 names a round that never finished: it keeps its number
    # and the verdicts it already collected, so the start resumes it in
    # place. A ledger entry naming a round above it is stale — that
    # number was handed back and it is not the round in flight — and it
    # must not move the start past a round whose FAILED / DEFERRED
    # verdicts are still waiting to be judged.
    interrupted_by_status = (
        status in ("running", "loop_stopped", "waiting_for_quota")
        and current_round > 0
    )
    if interrupted_by_status:
        return current_round, True

    # A checkpoint that names a handed-back round describes the attempt
    # that was thrown away: it claims no round, so it does not reopen
    # that number. A checkpoint naming a round which was NOT handed back
    # is a real interruption and keeps its claim on the round.
    checkpoint_is_genuine = (
        checkpoint_round > 0 and checkpoint_round not in released
    )
    if checkpoint_is_genuine:
        # The DB row is the authority on which round was in flight; the
        # checkpoint is the fallback for the case where the row was never
        # written (or was written with round 0).
        resume_round = current_round or checkpoint_round
        if resume_round > 0:
            return resume_round, True

    # The round this start WRITES comes from the authoritative counter,
    # in ONE place.  The ledger does not get a vote: a release rewinds
    # the counter by exactly one, so the counter's next round IS the
    # handed-back number, and the ledger only records WHICH number was
    # handed back.
    #
    # 2026-12-21 (repair-01, PRD decision point 0 / VP-010 (3)): the
    # ledger used to be read as a vote, and it took the LARGEST
    # handed-back number — the most recent rollback — which is exactly
    # what the PRD forbids ("不再把 released_rounds 当作最近回退来源"):
    # three consecutive releases leave the counter at 2 with {3, 4, 5}
    # on the ledger, and the largest of those is a round the plan has
    # not reached, so rounds 3 and 4 were skipped.
    #
    # 2026-12-21 (repair-06, PRD decision point 0 / VP-010 (3)/(4)):
    # the vote itself is gone.  The ledger used to PICK the round —
    # ``sorted(n for n in released if n > current_round)``, and the
    # smallest of those was the round that ran.  That made the audit
    # trail a second source of rounds: the same counter wrote different
    # rounds depending on the ledger (counter 0 with
    # ``released_rounds=[4]`` wrote 4; the same counter with an empty
    # ledger wrote 1), so ``plan_verification.round`` was not derivable
    # from the counter alone.  The written round is now derived from the
    # counter ALONE.

    # A checkpoint is an interruption trace in its own right — the
    # operator pressed stop — even when the row does not say so.  It
    # counts only when it names NO round: a checkpoint that names a
    # HANDED-BACK round claims no round (the attempt it describes was
    # thrown away), so it neither reopens that number nor moves the
    # start; a checkpoint that names a genuine round has already been
    # read above.
    if checkpoint is not None and checkpoint_round == 0:
        resume_round = current_round or checkpoint_round
        if resume_round > 0:
            return resume_round, True

    # Neither an interruption nor a release: the plan's last round
    # really did finish, and the next round is the next one.
    return current_round + 1, False


def _rebuild_round_report(
    plan_id: str, plan_dir: Path, round_n: int, verification_repo,
) -> None:
    """Rebuild ``verification_report.json`` from the DB verdicts.

    A round that was killed never closed, so it never wrote a report —
    the file the repair chain reads (``verification_results``) simply
    was not there, and the plan looked as if it had never been
    verified. The verdicts themselves did survive: the executor appends
    them to the ledger as it goes, one VP at a time.

    So the report is rebuilt from that ledger. The write merges into
    whatever the report already holds (see ``_persist_round_snapshot``),
    which makes this safe to run on a plan whose report is already
    there.
    """
    try:
        verdicts = [
            verdict
            for verdict in verification_repo.verdicts(plan_id)
            if isinstance(verdict, dict)
        ]
    except Exception:  # noqa: BLE001 — a report we cannot rebuild is not fatal
        _server.logger.warning(
            "[verification_start] could not read the round's verdicts "
            "plan=%s — the report is left as it is", plan_id,
        )
        return
    if not verdicts:
        return
    try:
        _persist_round_snapshot(plan_id, plan_dir, round_n, verdicts)
    except Exception:  # noqa: BLE001 — a report we cannot write is not fatal
        _server.logger.warning(
            "[verification_start] could not rebuild the round report "
            "plan=%s round=%s", plan_id, round_n,
        )


def _consume_verification_checkpoint(plan_dir: Path) -> None:
    """Retire the verification checkpoint this start has honoured.

    Only a ``kind="verification"`` checkpoint is consumed, and only
    after it has been read again: a checkpoint of another kind (an
    interrupted execution) belongs to a different resume and must not
    be deleted by a verification start.
    """
    try:
        from pause_state import consume_pause_checkpoint, read_pause_checkpoint

        checkpoint = read_pause_checkpoint(plan_dir)
        if not isinstance(checkpoint, dict):
            return
        if checkpoint.get("kind") != "verification":
            return
        consume_pause_checkpoint(plan_dir)
    except Exception:  # noqa: BLE001 — a checkpoint we cannot retire is not fatal
        _server.logger.warning(
            "[verification_start] could not consume the verification "
            "checkpoint — it stays on disk and may be consumed again",
        )


def _verification_snapshot(plan_id: str) -> Any:
    """The plan's snapshot, for the verification surface.

    The verification answer says what the VERIFICATION did; the envelope
    says WHICH plan it did it to.  A snapshot that cannot be read
    degrades to the empty one — "I cannot say" is an answer, not a
    failure, and this surface's own contract (a 200 with the
    verification's own fields) is not changed by it.

    The snapshot is read through the reader's door
    (:func:`plan_status.build_plan_status_for_reader`), so a plan that
    holds both branches' artefacts is described the same way every other
    outlet describes it: coexistence is legal, and a legal plan has a
    phase.
    """
    try:
        return plan_status.build_plan_status_for_reader(plan_id)
    except Exception:  # noqa: BLE001 — a status read degrades, it does not fail
        _server.logger.exception(
            "[verification_status] the snapshot of plan=%s could not be read",
            plan_id,
        )
        return plan_status.degraded_status(plan_id)


def _verification_status_from_db(plan_id: str) -> dict:
    """Build status solely from the routing and verification tables."""
    conn, routing, verification = _server._open_verification_state()
    try:
        # Repair any drift between ``results.recorded_by`` and
        # ``verification_status`` BEFORE we read the row. This is a
        # read-through auto-heal — callers see consistent data even if
        # a prior ``_persist_verification_terminal`` step 1 ran with
        # a partial write (audit 2026-09-09 hit this on
        # ``2026-09-04 plan``).
        try:
            previous = verification.repair_stale_terminal_state(plan_id)
            if previous is not None:
                # repair ran; log so the operator sees a self-heal event
                import logging
                logging.getLogger(__name__).info(
                    "[verification_status_read] auto-repair plan=%s "
                    "previous_status=%s",
                    plan_id, previous,
                )
        except Exception as exc:
            # Repair is best-effort; if it fails the read proceeds
            # with whatever was in the row.
            import logging
            logging.getLogger(__name__).warning(
                "[verification_status_read] repair failed plan=%s: %s",
                plan_id, exc,
            )
        route = routing.current(plan_id)
        record = verification.current(plan_id)
    finally:
        conn.close()

    if route is None:
        raise HTTPException(404, {"error": "Plan not found", "detail": "The requested plan does not exist."})

    plan_dir = _server._plan_dir(plan_id)
    verification_points = []
    plan_file = plan_dir / MACHINE_PLAN_FILENAME
    if plan_file.exists():
        try:
            verification_points = json.loads(plan_file.read_text(encoding="utf-8")).get("verification_points", [])
        except (OSError, json.JSONDecodeError):
            verification_points = []

    record = record or {
        "verification_status": "not_started", "round": 0,
        "max_rounds": _server.DEFAULT_MAX_VERIFICATION_ROUNDS,
        "results": None, "started_at": None, "updated_at": None,
        "verification_stop_reason": None,
    }
    status = _normalize_verification_status(record.get("verification_status", "not_started"))
    if route["current_phase"] == "verification_running":
        status = "running"

    # ``execution_profile`` (budget projection: group list, per-method
    # timeouts, parallelism cap, current group index). The hardcoded
    # ``{}`` this replaces was a casualty of the SQLite-first rewrite —
    # the field is part of the documented /status contract but has no
    # column of its own, so it silently flattened to empty for every
    # plan and the budget consumers lost their data.
    #
    # It is a LIVE payload by nature: ``current_group_index`` points at
    # the group executing right now, which cannot be reconstructed from
    # the round row after the fact. So read the running round's copy
    # from the in-memory state first (published by the orchestrator as
    # it progresses, server.py:6168), then the durable copy in the
    # verification report, then ``{}`` — the field is optional for
    # clients that don't render a budget card.
    execution_profile: dict = {}
    _live_profile = (_server._legacy_round_record(plan_id) or {}).get("execution_profile")
    if isinstance(_live_profile, dict) and _live_profile:
        execution_profile = _live_profile
    else:
        _report_file = plan_dir / "verification_report.json"
        if _report_file.exists():
            try:
                execution_profile = (
                    json.loads(_report_file.read_text(encoding="utf-8"))
                    .get("execution_profile")
                ) or {}
            except (OSError, json.JSONDecodeError, AttributeError):
                execution_profile = {}

    # The envelope: the identity of the plan this answer is about.  It
    # is rendered from the ONE snapshot every outlet uses, so the
    # verification answer cannot describe a different record than the
    # plan's own answer does.
    rendered = plan_status.render_status(
        _verification_snapshot(plan_id), "verification",
    )

    payload = {
        **rendered,
        "plan_id": plan_id,
        "verification_status": status,
        "verification_round": record.get("round", 0),
        "verification_max_rounds": record.get(
            "max_rounds", _server.DEFAULT_MAX_VERIFICATION_ROUNDS,
        ),
        "results": record.get("results") or {"pytest_summary": "", "llm_findings": "", "performance_metrics": {}},
        "repair_tasks": [],
        "execution_profile": execution_profile,
        "verification_points": verification_points,
        "started_at": record.get("started_at"),
        "updated_at": _status_updated_at(plan_dir, record),
        "stop_reason": record.get("verification_stop_reason"),
        "vp_results": _read_vp_results(plan_id),
    }

    # 2026-12-21（缺陷 3）：「没有可用范围」的验证点与原因**不进公开读面**。
    #
    # 拒绝原因属于框架内部信息：它写在计划的 ``verification_report.json``、
    # Markdown 报告视图、plan 事件日志与服务日志里，操作员都能读到。
    # 但公开载荷的键集是**已发布的契约**（既有契约用例逐字钉着它），不能
    # 因为某个计划的报告里恰好带了这张表就长出一个新键 —— 那会让答案的
    # 形状依赖计划历史，读方分不清"这个版本不报它"和"这个计划没缺范围"。
    return payload


def _read_vp_results(plan_id: str) -> List[Dict[str, Any]]:
    """这个计划的**逐验证点**结论。

    读的是追加表（``plan_verification_result``）—— 每一行绑着一棵树，所以
    「这个验证点最近怎么样」和「这棵树过了吗」是两个问题，两个答案。

    没有结论时是**空列表**，不是缺字段：没有结论本身就是一条答案。
    """
    from verification_persistence import read_vp_results

    return read_vp_results(plan_id=plan_id, db_path=_server._state_db_path())


def _status_updated_at(plan_dir: Path, record: dict) -> Optional[str]:
    """Return the ``updated_at`` for a /status response.

    A plan that has never run a verification round has no
    ``plan_verification`` row, so there is no verification timestamp to
    report. Falling back to the workflow's own ``last_updated`` keeps the
    field non-null for those plans — the documented contract for
    ``/api/verification/{id}/status`` (``test_status_not_started_schema``:
    "falls back to plan_state last_updated"), which was lost when the
    endpoint moved to a SQLite-only read.

    Returns ``None`` only when neither source has a timestamp.
    """
    updated_at = record.get("updated_at")
    if updated_at is not None:
        return updated_at
    try:
        from plan_state import PlanState

        return _server.PlanState(plan_dir).get_state().get("last_updated")
    except Exception:  # noqa: BLE001 — a missing state must not 500 the read
        return None


#: The error word a plan held by a framework defect is refused with.  It is
#: the same word the repair generator uses for the same fact
#: (``repair_generator.SKIPPED_BLOCKED_ON_FRAMEWORK_FIX``) and the same word
#: the read model projects (``framework_fix.read_model.BLOCKED``) — one
#: vocabulary for one fact.
#:
#: The words themselves live with the guard that produces them
#: (``verification_persistence``), so the two cannot drift apart: they are
#: **imported** from there, not written out again here.
#:
#: The second word is the one a guard that could **not** read the hold state
#: answers with.  It is deliberately not :data:`BLOCKED_ON_FRAMEWORK_FIX`:
#: the guard does not know whether the plan is held, and saying it is would
#: be a guess dressed up as an answer.
from verification_persistence import (  # noqa: E402 - the guard owns the words
    BLOCKED_ON_FRAMEWORK_FIX,
    FRAMEWORK_FIX_GUARD_UNAVAILABLE,
    VerificationPersistenceManager,
    normalize_result_verdict,
)


def _framework_fix_hold(plan_id: str) -> Optional[Dict[str, Any]]:
    """这个计划此刻是否被框架缺陷挂起 —— 返回挂起块，没挂起返回 ``None``。

    判据住在 :func:`verification_persistence.framework_fix_hold_block` ——
    那是它唯一的调用点。第二个入口（计划书审核的 skip）走同一条路，所以两处
    不可能各写一份判据然后漂移。

    读不到时抛 :class:`RuntimeError`：**「不知道」不是「没挂起」**。守卫把
    读失败当成放行，等于把守卫自己变成摆设 —— 一条正被挂起的计划会去跑
    验证，跑在被框架缺陷弄坏的那份代码上。
    """
    from verification_persistence import framework_fix_hold_block

    return framework_fix_hold_block(plan_id)


def framework_fix_hold_refusal(plan_id: str) -> Optional[JSONResponse]:
    """这个计划被框架缺陷挂起了吗 —— 是的话给出拒绝的答复。

    读不到挂起状态时给出 500：**不放行**。一个「读不到就当没挂起」的守卫
    等于没有守卫，而这里要挡的正是「验证跑在被弄坏的框架上」。

    这是**所有**入口共用的那一个答复：起验证、重置、计划书审核里的 skip
    都走它，所以「被挂起」在每个入口上都是同一句话。
    """
    try:
        hold = _framework_fix_hold(plan_id)
    except Exception as exc:  # noqa: BLE001 — 守卫读不到就是读不到
        _server.logger.exception(
            "[framework_fix_guard] the hold state of plan=%s could not be "
            "read: %s", plan_id, exc,
        )
        return JSONResponse(
            status_code=500,
            content={
                "error": FRAMEWORK_FIX_GUARD_UNAVAILABLE,
                "detail": (
                    "The framework-fix hold state of this plan could not be "
                    "read; refusing to continue rather than guessing."
                ),
            },
        )
    if hold is None:
        return None
    return JSONResponse(
        status_code=409,
        content={
            "error": BLOCKED_ON_FRAMEWORK_FIX,
            "fingerprint": str(hold.get("fingerprint") or ""),
        },
    )


#: The private name the guard used to have, kept so that a caller written
#: against it keeps working.  The public name is the one to use: the
#: guard now answers for more than one entry point, and the second one
#: lives in another module.
_framework_fix_hold_refusal = framework_fix_hold_refusal


def _get_verification_status(plan_id: str) -> dict:
    """Build verification status response from in-memory state or plan_state fallback."""
    state = _server._legacy_round_record(plan_id)
    plan_dir = _server._plan_dir(plan_id)
    verification_points = []
    if plan_dir.exists():
        plan_file = plan_dir / MACHINE_PLAN_FILENAME
        if plan_file.exists():
            try:
                with open(plan_file, "r", encoding="utf-8") as f:
                    plan_data = json.load(f)
                    verification_points = plan_data.get("verification_points", [])
            except Exception:
                pass
    if state:
        return {
            "plan_id": plan_id,
            "verification_status": _normalize_verification_status(state.get("verification_status", "not_started")),
            "verification_round": state.get("verification_round", 0),
            "verification_max_rounds": state.get(
                "verification_max_rounds", _server.DEFAULT_MAX_VERIFICATION_ROUNDS,
            ),
            "results": state.get("results", {"pytest_summary": "", "llm_findings": "", "performance_metrics": {}}),
            "repair_tasks": state.get("repair_tasks", []),
            "execution_profile": state.get("execution_profile", {}),
            "verification_points": verification_points,
            "started_at": state.get("started_at"),
            "updated_at": state.get("updated_at"),
        }

    # Fallback to plan_state
    if plan_dir.exists():
        ps = _server.PlanState(plan_dir)
        v = ps.get_state().get("verification", {})
        return {
            "plan_id": plan_id,
            "verification_status": _normalize_verification_status(v.get("status", "not_started")),
            "verification_round": v.get("round", 0),
            "verification_max_rounds": v.get(
                "max_rounds", _server.DEFAULT_MAX_VERIFICATION_ROUNDS,
            ),
            "results": {"pytest_summary": "", "llm_findings": "", "performance_metrics": {}},
            "repair_tasks": [],
            "execution_profile": {},
            "verification_points": verification_points,
            "started_at": None,
            "updated_at": ps.get_state().get("last_updated"),
        }

    return {
        "plan_id": plan_id,
        "verification_status": "not_started",
        "verification_round": 0,
        "verification_max_rounds": _server.DEFAULT_MAX_VERIFICATION_ROUNDS,
        "results": {"pytest_summary": "", "llm_findings": "", "performance_metrics": {}},
        "repair_tasks": [],
        "execution_profile": {},
        "verification_points": [],
        "started_at": None,
        "updated_at": None,
    }


def _live_non_repair_execution(plan_id: str) -> bool:
    """True when a NON-repair executor is running this plan right now.

    The repair executor and the main executor share
    ``_execution_state``; only the repair one stamps
    ``_source="repair_execution"``. A live MAIN execution owns the
    plan's task queue — the pending repair tasks are its work, not a
    repair round's — so a start must not spawn a second executor over
    the same plan.

    A plan whose in-memory record is empty (the backend restarted) is
    NOT a live main execution: the process that owned it is gone, and
    that is exactly the case the repair resume exists for.
    """
    try:
        state = _server._execution_state.get(plan_id) or {}
    except Exception:  # noqa: BLE001 — an unreadable record is not a live one
        return False
    if state.get("_source") == "repair_execution":
        return False
    return state.get("status") == "running"


def _sigterm_repair_executor(plan_id: str) -> Optional[int]:
    """SIGTERM the repair executor subprocess; return the pid signalled.

    2026-10-22: the repair executor is a SEPARATE subprocess
    (``cli.py --recover``) and ``stop_verification`` used to leave it
    running — the stop killed the VERIFICATION sub-agents (the
    ``_running_vp_ids`` registry), never the repair executor, so an
    operator's stop did not stop the repair.

    The pid comes from ``plan_execution.exec_pid``: it is the DURABLE
    record (the in-memory ``_execution_state`` entry is gone after a
    backend restart, and the pid is exactly what has to survive that).
    The kill is the plain ``os.kill(pid, SIGTERM)`` the rest of the
    codebase uses; the executor's own watcher thread notices the exit.

    Returns the pid that was signalled, or ``None`` when there was
    nothing to signal. Never raises — a stop must not fail on the kill.
    """
    from state_machine.db.connection import open as open_db
    from state_machine.db.schema import migrate
    from state_machine.repositories.execution_repository import (
        ExecutionRepository,
    )

    pid = None
    try:
        conn = open_db(_server._state_db_path())
        try:
            migrate(conn)
            row = ExecutionRepository(conn).summary(plan_id) or {}
            pid = row.get("exec_pid")
        finally:
            conn.close()
    except Exception:  # noqa: BLE001 — a stop must not fail on a read
        _server.logger.exception(
            "[stop_verification] could not read the repair executor pid "
            "plan=%s", plan_id,
        )
        return None
    try:
        pid = int(pid)
    except (TypeError, ValueError):
        return None
    try:
        os.kill(pid, signal.SIGTERM)
    except (ProcessLookupError, PermissionError):
        return None
    except Exception:  # noqa: BLE001
        _server.logger.exception(
            "[stop_verification] could not SIGTERM the repair executor "
            "plan=%s pid=%s", plan_id, pid,
        )
        return None
    return pid


def _repair_resume_response(plan_id, plan_dir, conn, req):
    """Resume the REPAIR half of the loop instead of starting a round.

    2026-10-22. The repair executor is a stateless scanner: it
    re-reads ``tasks.json`` + ``state.db`` and runs whatever is still
    pending. So "continue the repair" is "spawn it once more" — there
    is nothing to attach to.

    Two shapes, decided by the routing row's phase:

    * ``verification_repairing`` — the round finished and its repair
      tasks are waiting to be confirmed. The start routes the plan
      into ``executing`` (round+1) and spawns the executor.
    * ``executing`` with pending repair tasks — the executor was
      already spawned (or died mid-flight) and the phase is already
      ``executing``. The round was already counted, so this start only
      spawns the executor again; bumping the round a second time would
      count the same repair twice.

    Returns the response body, or ``None`` when this start is an
    ordinary verification start (the caller then runs the normal
    path).
    """
    from plan_state import normalize_phase as _normalize_phase
    from state_machine.repositories.routing_repository import RoutingRepository

    try:
        row = RoutingRepository(conn).current(plan_id)
    except Exception:  # noqa: BLE001 — no routing row means no repair shape
        row = None
    phase = _normalize_phase((row or {}).get("current_phase"))
    if phase not in ("verification_repairing", "executing"):
        return None

    tool = req.tool if req else None
    bump_round = True

    if phase == "executing":
        # Branch B — a pure resume. The pending-repair-task probe is
        # the condition: without queued repair work there is nothing
        # to resume, and this start is an ordinary verification start.
        pending = _server._get_pending_repair_tasks(plan_id)
        if not pending:
            return None
        if _live_non_repair_execution(plan_id):
            # A main executor owns this plan right now — its queue
            # already holds the repair tasks.
            return None
        # The phase is already ``executing`` and the round was already
        # counted; ``start_repair_execution`` would add a second round.
        bump_round = False

    project_dir = _server._get_project_dir(plan_id)
    if not project_dir:
        raise HTTPException(
            400,
            {
                "error": "Missing project directory",
                "detail": "No project directory configured for this plan.",
            },
        )

    # 2026-09-15: a fresh start clears any stop flag left by a
    # previous ``/stop`` — otherwise the new executor would treat
    # every task as "cancelled".
    try:
        import verification_cancel
        verification_cancel.clear(plan_id)
    except Exception:  # noqa: BLE001
        pass

    ps = _server.PlanState(plan_dir)
    ps.reload()
    if bump_round:
        # 2026-12-21 (repair-01, PRD decision point 0 / VP-010 (3)):
        # the round this resume counts is named EXPLICITLY, from the
        # counter this plan carries — the counter is the authority,
        # and the resume counts one round more than the counter says.
        # ``start_repair_execution`` does not advance the counter
        # (the post-repair re-entry derives its own round from it), so
        # the bump is written here, by the caller that decided it.
        next_round = ps.get_verification_round() + 1
        try:
            ps.start_repair_execution()
        except Exception as exc:  # noqa: BLE001
            return JSONResponse(
                status_code=409,
                content={
                    "error": "conflict",
                    "reason": "repair_resume_failed",
                    "detail": str(exc),
                },
            )
        ps.set_verification_round(next_round)
    round_n = ps.get_verification_round()

    _server._run_repair_execution_async(
        plan_id, project_dir, tool=tool,
        on_complete=_server._make_repair_on_complete(
            plan_id, project_dir, tool,
        ),
    )
    return {
        "status": "started",
        "mode": "repair_resume",
        "round": round_n,
    }


def _verification_review_ready(plan_dir: Path) -> bool:
    """这个 plan 目录是否已经就绪，可以从「计划书待审」进入验证。

    2026-10-25。``/start`` 的唯一放行判定是 ``try_mark_phase`` 的**源阶段
    集合**，而阶段词汇表变大不会让新阶段自动被接纳——所以「验证分支已就绪」
    这个事实必须由 :func:`verification_gate.verification_branch_ready` 回答，
    答案只以「多一个源阶段」的形式进入 CAS。

    谓词异常一律折叠为假：读不懂的计划与没准备好的计划，对调用方是同一件事
    ——**还没到能跑的时候**。折叠之后仍然走既有的 409 ``stage_mismatch``：
    不新增错误码，也不产生 500。

    Args:
        plan_dir: plan 目录。

    Returns:
        就绪为 ``True``；不就绪（含异常）为 ``False``。本函数**不抛异常**。
    """
    try:
        from verification_gate import verification_branch_ready

        return bool(verification_branch_ready(plan_dir))
    except Exception:  # noqa: BLE001 - 读不懂 = 还没到能跑的时候
        return False


# ---------------------------------------------------------------------------
# 验证分支的前奏（2026-10-25）
# ---------------------------------------------------------------------------
#
# ``/start`` 原来只做两件事：CAS（阶段放行）与启动验证循环。验证分支在这两件
# 事之前还缺一整条管线：
#
# * 机器计划得与审核过的计划书**逐条相等** —— 审过的与实际被验的必须是同一批
#   验证点；
# * 基线得还是审核时冻结的那个 commit —— PR head 移动过，要验的东西就换了；
# * 验证得在**被验证对象自己的 worktree** 里跑，而不是在 plan 的旧目录里；
# * ``project_dir`` 得指向那个 worktree —— 执行链只读这一列。
#
# 顺序是固定的，而且顺序本身就是契约：
#
#     产物判定 → 翻译 + 等价校验 → 基线漂移校验 → 物化 worktree → 注册
#     project_dir → 既有循环
#
# 任何一步失败都**中止**，且中止之前不产生副作用：worktree 没建、project_dir
# 没改写、循环没启动。
#
# 为什么「翻译」排在「漂移校验」前面：翻译要问一次模型，那是要花时间的，而
# PR head 在模型思考期间移动是完全现实的事。所以漂移校验有两次 —— 放行前那次
# （不白花一次模型调用）与物化前那次（权威的那次）。两次之间隔着的就是那次
# 模型调用。
#
# 2026-11-12：这条管线拆成两段，两段的**分派依据不同** ——
#
# * 「计划准备」（翻译 + 等价校验）由**来源**决定：计划书在（``REVIEWED``）
#   时两条分支同等对待。开发分支上审过的计划书同样要变成可消费的机器计划，
#   同样要与盘上那一份逐条相等；
# * 「验证对象准备」（漂移校验 → 物化 worktree → 注册 ``project_dir``）由
#   **分支**决定：只有纯验证分支、且审核完备时才做 —— 那三步是为「验证一个
#   PR 对象」服务的，开发分支的验证跑在自己的目录里。

# 机器计划的文件名（``verification_plan.json``）由 :mod:`plan_artifacts` 统一
# 定义、在本模块顶部导入 —— 这里不再另抄一份，避免两份常量漂开。


def _verification_branch_prelude(
    plan_id: str,
    plan_dir: Path,
    *,
    review_ready: bool,
) -> Optional[JSONResponse]:
    """验证轮启动的前奏：把「能开始验证」这件事做完，再让循环跑起来。

    前奏分两段，**分派依据不同**：

    * **计划准备**（:func:`_prepare_machine_plan`）由**来源**决定 ——
      :func:`plan_artifacts.resolve_plan_source` 判出 ``REVIEWED``（计划书在）
      时执行，两条分支同等对待。计划书是人审的真源，机器计划是它的派生物，
      两者必须逐条等价；这份「等价」与走哪条路无关，所以开发分支上同样要
      过这道门禁。
    * **验证对象准备**（:func:`_materialise_verification_workspace`：基线漂移
      校验 → 物化 worktree → 注册 ``project_dir``）由**分支**决定 —— 只有纯
      验证分支、且审核完备时才做。开发分支的验证跑在自己的目录里，不是跑在
      被验证对象的 worktree 里。

    2026-11-12：这段以前按分支分派（``detect() != verification`` 就整段跳
    过），于是开发分支永远走不到翻译与等价性门禁 —— 盘上的机器计划与当前计
    划书对不上时，启动会一路走到相位拒绝（409 ``stage_mismatch``），把「审过
    的东西和要验的东西不是同一批」这件事藏起来。

    Args:
        plan_id: plan id。
        plan_dir: plan 目录。
        review_ready: 「验证分支已就绪」（审核完备 + 基线与 ref 一致）。不就绪
            的纯验证分支不进「验证对象准备」这一段 —— 它的答案由既有的 409
            ``stage_mismatch`` 给出，不新增错误码。

    Returns:
        ``None`` 表示放行（继续既有循环）；``JSONResponse`` 表示中止（4xx）。
    """
    from plan_artifacts import (
        PlanSource,
        detect,
        resolve_plan_source,
    )

    artifacts = detect(plan_dir)
    verification_branch = artifacts.branch == BRANCH_VERIFICATION

    if verification_branch and not review_ready:
        # 审核不完备 / 基线与 ref 对不上 → 交给既有的 409 ``stage_mismatch``。
        return None

    if resolve_plan_source(plan_dir) is PlanSource.REVIEWED:
        # 计划准备：翻译 + 等价性门禁。门禁失败按既有语义回 422
        # ``verification_plan_equivalence_failed`` 并带 ``divergences``，**不
        # 落盘**、不回退到 LLM 自动生成 —— 审过的东西和要验的东西不是同一批
        # 时，这件事必须硬失败并说清楚差在哪。
        failure = _prepare_machine_plan(plan_id, plan_dir)
        if failure is not None:
            return failure

    if not verification_branch:
        # 开发分支（以及目录为空）走原路径：不建 worktree、不改写
        # project_dir、也不做基线漂移校验。
        return None

    return _materialise_verification_workspace(plan_id, plan_dir)


#: 计划书的体积上限（字节）。1 MiB 足够装下一份人写的计划书，而「读一份
#: 无限大的文件」在生产里没有意义 —— 它只会把一次请求变成一次内存炸弹。
MAX_PLAN_DOC_BYTES: int = 1 << 20

#: 计划书里单行的长度上限（字符）。一行上万字符说明这份文档不是给人看的，
#: 多半是别的东西被写进了计划书的位置。
MAX_PLAN_DOC_LINE_CHARS: int = 10_000


def _code_fences_balanced(text: str) -> bool:
    """代码围栏的个数是不是偶数。

    围栏成对是 markdown 的基本约定；个数是单数说明这份文档里套着半个代码
    块 —— 读它的人（和读它的模型）看到的边界是乱的。
    """
    fences = sum(
        1 for line in text.splitlines() if line.strip().startswith("```")
    )
    return fences % 2 == 0


def _read_plan_doc(
    plan_id: str,
    plan_dir: Path,
) -> Tuple[Optional[str], Optional[JSONResponse]]:
    """读计划书，并把「读不出来 / 不是合法文本 / 大得离谱」变成 4xx。

    计划书是**不可信输入**：它由模型写、由人审，落到盘上之后又被当成真源
    读回来。所以这一段挡的不是「写得对不对」，而是**读**的那几种坏法：文件读
    不出来、不是合法 UTF-8、体积失控、单行失控、代码围栏不成对。

    错误体里**不出现路径**：异常原文会把本机的绝对路径（连盘符带文件名）
    一起抄出去，而错误体会被贴进卡片、贴进日志、发给运维。

    Returns:
        ``(正文, 失败响应)``。两者恰有一个是 ``None``。
    """
    from plan_artifacts import PLAN_DOC_FILENAME

    doc_path = plan_dir / PLAN_DOC_FILENAME
    try:
        raw = doc_path.read_bytes()
    except OSError:
        return None, JSONResponse(
            status_code=422,
            content={
                "error": "verification_plan_invalid",
                "detail": "验证计划书读不出来（文件不存在或不可读）。",
                "plan_id": plan_id,
            },
        )

    if len(raw) > MAX_PLAN_DOC_BYTES:
        return None, JSONResponse(
            status_code=422,
            content={
                "error": "verification_plan_invalid",
                "detail": (
                    f"验证计划书太大（超过 {MAX_PLAN_DOC_BYTES} 字节上限）。"
                ),
                "plan_id": plan_id,
            },
        )

    try:
        text = raw.decode("utf-8")
    except UnicodeDecodeError:
        return None, JSONResponse(
            status_code=422,
            content={
                "error": "verification_plan_invalid",
                "detail": "验证计划书不是合法的 UTF-8 文本。",
                "plan_id": plan_id,
            },
        )

    if any(len(line) > MAX_PLAN_DOC_LINE_CHARS for line in text.splitlines()):
        return None, JSONResponse(
            status_code=422,
            content={
                "error": "verification_plan_invalid",
                "detail": (
                    f"验证计划书里有一行过长（超过 {MAX_PLAN_DOC_LINE_CHARS} "
                    "字符上限）。"
                ),
                "plan_id": plan_id,
            },
        )

    if not _code_fences_balanced(text):
        return None, JSONResponse(
            status_code=422,
            content={
                "error": "verification_plan_invalid",
                "detail": "验证计划书的代码围栏不成对。",
                "plan_id": plan_id,
            },
        )

    return text, None


def _publish_machine_plan(path: Path, payload: Dict[str, Any]) -> None:
    """把机器计划**原子地**发布到 ``path``。

    先写同目录下的临时文件，再改名：改名是原子的，所以读的人看到的要么是
    旧的那一份、要么是完整的新的一份，绝不会是半个 JSON —— 而半个 JSON 比
    没有更糟：它读得出来、看着像一份计划，于是验证轮去验一份不存在的计划。

    崩在半路时临时文件被删掉，目标文件保持原样。

    Raises:
        OSError: 写入或改名失败（调用方把它变成一个结构化的失败）。
    """
    text = json.dumps(payload, ensure_ascii=False, indent=2)
    tmp_path = path.with_name(path.name + ".tmp")
    try:
        tmp_path.write_text(text, encoding="utf-8")
        os.replace(tmp_path, path)
    except BaseException:
        try:
            tmp_path.unlink(missing_ok=True)
        except OSError:
            pass
        raise


def _prepare_machine_plan(plan_id: str, plan_dir: Path) -> Optional[JSONResponse]:
    """机器计划：盘上已有的那一份，或模型现译的那一份；两者都要与计划书相等。

    **先校验，后落盘**：等价性门禁报出差异时什么都不写 —— 一份与审核过的
    计划书对不上的机器计划留在盘上，只会成为下一个读它的人踩的坑。

    盘上已有机器计划时直接用它（不重复问一次模型）：它是上一轮管线写下的
    产物，而门禁会拿它与**当前**计划书逐条比对 —— 计划书改了，比对就会报出
    差异。

    Returns:
        ``None`` 表示机器计划就绪（已落盘）；``JSONResponse`` 表示中止。
    """
    from verification_plan_doc import StructureError, parse_plan_doc
    from verification_plan_translator import validate_equivalence

    text, failure = _read_plan_doc(plan_id, plan_dir)
    if failure is not None:
        return failure

    try:
        parsed = parse_plan_doc(text)
    except StructureError as exc:
        return JSONResponse(
            status_code=422,
            content={
                "error": "verification_plan_invalid",
                "detail": "验证计划书不满足十章节契约。",
                "plan_id": plan_id,
                "section": exc.section,
                "line": exc.line,
                "code": exc.code,
                "message": exc.message,
            },
        )

    machine_plan_path = plan_dir / MACHINE_PLAN_FILENAME
    existed = machine_plan_path.exists()
    machine_plan, failure = _machine_plan_for(plan_id, plan_dir, parsed, machine_plan_path)
    if failure is not None:
        return failure

    divergences = validate_equivalence(parsed, machine_plan)
    if divergences:
        return JSONResponse(
            status_code=422,
            content={
                "error": "verification_plan_equivalence_failed",
                "detail": (
                    "机器计划与审核过的验证计划书对不上（验证点集合 / 判据 / "
                    "执行范围 / 证据编号），不落盘。"
                ),
                "plan_id": plan_id,
                "divergences": [
                    {
                        "dimension": item.dimension,
                        "item_id": item.item_id,
                        "detail": item.detail,
                    }
                    for item in divergences
                ],
            },
        )

    if not existed:
        # 只有管线**自己**译出来的那一份才写盘：盘上已有的那一份原样留着。
        #
        # 落盘是**原子**的（先写临时文件，再改名）：崩在半路时目标文件要么
        # 是旧的、要么根本不存在，绝不会是半个 JSON。写失败是一个**服务端**
        # 的故障（不是文档非法），所以答案是 500 —— 422 在这里会说谎。
        try:
            _publish_machine_plan(machine_plan_path, machine_plan)
        except OSError:
            return JSONResponse(
                status_code=500,
                content={
                    "error": "verification_plan_write_failed",
                    "detail": "机器计划落盘失败（文件系统拒绝了这次写入）。",
                    "plan_id": plan_id,
                },
            )

    return None


def _machine_plan_for(
    plan_id: str,
    plan_dir: Path,
    parsed: Any,
    machine_plan_path: Path,
) -> Tuple[Optional[Dict[str, Any]], Optional[JSONResponse]]:
    """机器计划的来源：盘上已有的那一份，或模型现译的那一份。

    Returns:
        ``(机器计划, 失败响应)``。两者恰有一个是 ``None``。
    """
    from verification_plan_translator import TranslationError, translate

    if machine_plan_path.exists():
        try:
            loaded = json.loads(machine_plan_path.read_text(encoding="utf-8"))
        except OSError:
            return None, JSONResponse(
                status_code=422,
                content={
                    "error": "verification_plan_invalid",
                    "detail": "盘上的机器计划读不出来（文件不可读）。",
                    "plan_id": plan_id,
                },
            )
        except ValueError:
            return None, JSONResponse(
                status_code=422,
                content={
                    "error": "verification_plan_invalid",
                    "detail": "盘上的机器计划不是合法的 JSON。",
                    "plan_id": plan_id,
                },
            )
        if not isinstance(loaded, dict):
            return None, JSONResponse(
                status_code=422,
                content={
                    "error": "verification_plan_invalid",
                    "detail": "盘上的机器计划不是一个对象。",
                    "plan_id": plan_id,
                },
            )
        return loaded, None

    # 盘上没有 → 现译。模型只补**执行细节**，验证点集合以文档为准（翻译阶段
    # 零漂移：多一条、少一条、改 id，一律抛错）。
    tool = _server.create_coding_tool(cwd=str(plan_dir), scene="verification")
    try:
        translated = translate(parsed, _repo_facts(plan_dir), tool)
    except TranslationError as exc:
        return None, JSONResponse(
            status_code=422,
            content={
                "error": "verification_plan_translation_failed",
                "detail": str(exc),
                "plan_id": plan_id,
            },
        )
    except (QuotaWaitExhausted, SceneProviderUnavailable) as exc:
        # 2026-12-13（复审第三轮 finding 6）：配额耗尽不是「翻译失败」。
        # 422 说的是「这份计划书翻译不了」—— 一句关于**文档**的永久判断，
        # 把操作员引去查一份人审过、其实没毛病的计划书；而真相是「现在没有
        # provider 能接这个活」。所以这里给的是**等待**的答案：计划停驻在
        # ``waiting_for_quota``，调用方被告知稍后再来。
        return None, _quota_wait_translation_response(plan_id, exc, tool)
    return _with_evidence_refs(parsed, translated), None


def _quota_wait_translation_response(
    plan_id: str,
    exc: BaseException,
    tool: Any,
) -> JSONResponse:
    """翻译这一步撞上配额时的答案：**等**，不是 422。

    2026-12-13（复审第三轮 finding 6）。

    判断「这是不是配额」的不是这里 —— 是那**唯一**的分类器
    (:func:`coding_tool.quota_exhaustion_signal`),它读这条 scene 的 provider
    链与它们的实时读数。这里只问它一次，然后照它的答案走：

    * 是容量耗尽 → 计划停驻在 ``waiting_for_quota``，答 503「稍后再来」；
    * 不是（``no_tier_match`` / ``chain_unresolved`` 这类配置错误）→ 仍然答
      422「翻译失败」：配置错了，等是等不出来的。

    停驻写的是**计划自己的 routing 相位**：验证轮次此刻还没起
    （``init_round`` 在本函数之后才发生），所以没有轮次行可停驻 —— 而
    ``waiting_for_quota`` 这个相位是启动闸认得的（``start_verification``
    的相位闸把它列进可启动的来源相位），所以计划之后还能被启动。
    """
    signal = quota_exhaustion_signal_for_tool(exc, tool)
    if signal is None:
        # 不是容量耗尽：路由配置错了，等是等不出来的。
        return JSONResponse(
            status_code=422,
            content={
                "error": "verification_plan_translation_failed",
                "detail": str(exc),
                "plan_id": plan_id,
            },
        )
    try:
        import verification_loop

        verification_loop._move_plan_to_quota_wait(plan_id)
    except Exception:  # noqa: BLE001 — 停驻写不下去也不能把 503 变成 500
        _server.logger.exception(
            "[verification_quota_wait] the plan could not be parked in "
            "waiting_for_quota after the translation hit the quota wall "
            "plan=%s", plan_id,
        )
    _server.logger.warning(
        "[verification_quota_wait] the plan translation hit the provider "
        "quota wall — the plan waits instead of being told it cannot be "
        "translated plan=%s kind=%s wait_sec=%s providers=%s",
        plan_id,
        getattr(signal, "kind", "unknown"),
        getattr(signal, "wait_sec", 0.0),
        list(getattr(signal, "providers", None) or []),
    )
    return JSONResponse(
        status_code=503,
        content={
            "error": "verification_waiting_for_quota",
            "detail": (
                "provider 侧现在没有位子，这份审核过的验证计划书没有被翻译，"
                "验证轮次也没有开始。窗口回来之后重新启动即可。"
            ),
            "plan_id": plan_id,
            "kind": getattr(signal, "kind", "unknown"),
            "wait_sec": getattr(signal, "wait_sec", 0.0),
            "retry_after": 60,
        },
    )


def _repo_facts(plan_dir: Path) -> Dict[str, Any]:
    """仓库级事实：模型补执行细节时要用的那些。

    ``services`` 是空数组 —— 验证分支没有 ``tasks.json``，也就没有服务声明；
    端口那种事实不在这条分支上出现。

    ``test_files`` 是仓库里的测试文件清单：模型要写的是「一条可执行命令」，
    而命令指向哪个测试文件只有仓库知道。把清单给它，它就不必猜。
    """
    facts: Dict[str, Any] = {"services": [], "test_files": []}
    baseline = _recorded_baseline(plan_dir)
    if baseline is None:
        return facts
    repo_dir = Path(str(baseline.get("repo_dir") or "")).expanduser()
    if not repo_dir.is_dir():
        return facts
    facts["repo_root"] = str(repo_dir)
    tests_root = repo_dir / "tests"
    if not tests_root.is_dir():
        return facts
    found = sorted(
        str(path.relative_to(repo_dir))
        for path in tests_root.rglob("*.py")
        if path.is_file()
    )
    facts["test_files"] = found[:200]
    return facts


def _recorded_baseline(plan_dir: Path) -> Optional[Dict[str, Any]]:
    """计划状态里记录下来的基线；没有记录时返回 ``None``。

    与 :mod:`verification_gate` 读的是同一处 —— 基线只有这一个来源。
    """
    from plan_state import PlanState

    verification = PlanState(plan_dir).get_state().get("verification") or {}
    recorded = verification.get("baseline")
    return recorded if isinstance(recorded, dict) else None


def _with_evidence_refs(parsed: Any, translated: Dict[str, Any]) -> Dict[str, Any]:
    """给每条验证点的 ``expected_result`` 配上证据编号。

    机器格式的规范形式是 ``E1,E2 | 正文``：编号在前，正文在后。翻译搬的是
    文档里的**正文**，编号得由管线自己配上 —— 编号的来源是文档（审核过的那
    一份），不是模型。
    """
    by_id = {item.id: item for item in parsed.items}
    points: List[Dict[str, Any]] = []
    for entry in translated.get("verification_points") or []:
        vp = dict(entry)
        item = by_id.get(str(vp.get("id") or ""))
        if item is not None and item.evidence:
            refs = ",".join(sorted(item.evidence))
            vp["expected_result"] = f"{refs} | {item.expected_result}"
        points.append(vp)
    result = dict(translated)
    result["verification_points"] = points
    return result


def _materialise_verification_workspace(
    plan_id: str,
    plan_dir: Path,
) -> Optional[JSONResponse]:
    """基线 → 漂移校验 → 物化 worktree → 注册 ``project_dir``。

    漂移校验排在翻译**之后**是有意的：翻译要问一次模型，那是要花时间的，而
    PR head 在模型思考期间移动是完全现实的事。这次校验是权威的那一次 ——
    放行前那次只是不白花一次模型调用。

    Returns:
        ``None`` 表示工作区已就绪；``JSONResponse`` 表示中止。
    """
    from framework.ids import InvalidPlanIdError
    from verification_workspace import (
        BaselineError,
        RefResolutionError,
        WorkspaceConflictError,
        WorkspaceRootError,
        ensure_workspace,
        register_project_dir,
        resolve_baseline,
        resolve_ref_commit,
    )

    try:
        baseline = resolve_baseline(plan_dir)
    except BaselineError as exc:
        return JSONResponse(
            status_code=422,
            content={
                "error": "baseline_missing",
                "detail": str(exc),
                "plan_id": plan_id,
            },
        )

    try:
        current = resolve_ref_commit(baseline.repo_dir, baseline.ref)
    except RefResolutionError as exc:
        return JSONResponse(
            status_code=422,
            content={
                "error": "baseline_unresolvable",
                "detail": str(exc),
                "plan_id": plan_id,
            },
        )

    if current != baseline.commit_sha:
        # 与既有的 409 同一个形状：不新增错误码。
        return JSONResponse(
            status_code=409,
            content={
                "error": "conflict",
                "reason": "stage_mismatch",
                "detail": (
                    f"基线漂移：{baseline.ref} 现在解析到 {current}，"
                    f"而审核冻结的是 {baseline.commit_sha}。"
                ),
                "plan_id": plan_id,
            },
        )

    try:
        workspace = ensure_workspace(plan_id, baseline)
    except WorkspaceConflictError as exc:
        return JSONResponse(
            status_code=409,
            content={
                "error": "conflict",
                "reason": "workspace_conflict",
                "detail": str(exc),
                "plan_id": plan_id,
            },
        )
    except (RefResolutionError, BaselineError) as exc:
        return JSONResponse(
            status_code=422,
            content={
                "error": "baseline_unresolvable",
                "detail": str(exc),
                "plan_id": plan_id,
            },
        )
    except (WorkspaceRootError, InvalidPlanIdError) as exc:
        return JSONResponse(
            status_code=422,
            content={
                "error": "workspace_root_invalid",
                "detail": str(exc),
                "plan_id": plan_id,
            },
        )

    try:
        register_project_dir(plan_id, workspace.path)
    except (WorkspaceRootError, InvalidPlanIdError) as exc:
        return JSONResponse(
            status_code=422,
            content={
                "error": "workspace_root_invalid",
                "detail": str(exc),
                "plan_id": plan_id,
            },
        )

    _backfill_plan_lineage(plan_id, plan_dir, workspace.path)

    return None


def _backfill_plan_lineage(
    plan_id: str,
    plan_dir: Path,
    project_dir: Path,
) -> None:
    """搬仓之后立刻校验账本的血统。

    轮次账本**跟着 plan 目录走**，而 worktree 可以换：换仓之后账本里的
    ``head_sha`` 可能属于**另一条血统**（别的仓库，或别的历史）。这样的
    实例留着当审计留痕，但**不得**再作基线来源 —— 拿它算变更集等于把两棵
    不相干的树整个比一遍。

    校验读不出结论时**不动**账本：说不出来不等于判成了异血统。
    """
    from verification_lineage import backfill_lineage_status

    try:
        summary = backfill_lineage_status(plan_dir, project_dir)
    except Exception as exc:  # noqa: BLE001 — 校验失败不是致命的
        _server.logger.warning(
            "[verification] the round ledger's lineage could not be checked "
            "(plan_id=%s): %s",
            plan_id, exc,
        )
        return
    marked = summary.get("marked_foreign") or []
    if marked:
        _server.logger.warning(
            "[verification] %s round instance(s) of this plan are on another "
            "lineage and are no longer baseline sources (plan_id=%s)",
            len(marked), plan_id,
        )


def _persist_auto_loop_crash(plan_id: str, exc: BaseException) -> None:
    """把 auto-loop 的崩溃落成 ``plan_verification`` 的 failed 终态。

    2026-11-10（silent-stop 修复轮）：``start_verification`` 的
    auto-fix 分支里，auto-loop 崩溃时**只**改内存
    （``_verification_state``），从不调用
    ``_persist_verification_terminal``。内存是**进程内**的事实 ——
    线程一结束、进程一重启它就没了，而 ``plan_verification`` 的
    ``verification_status`` 还停在 ``running``。运维看到的就是一个
    「静默停止」的 plan：没有终态、没有失败原因、没有卡片。

    顺序是有讲究的：先改内存（UI 立刻读的那份），再落盘（线程结束
    之后唯一还站得住的事实）。

    落盘失败不能外抛 —— 这一段跑在 verification 线程里，抛出去只
    会换一个地方炸，而内存里的 failed 已经是运维看得见的事实了。

    落盘的**原因**只有异常类型，不含异常原文：原文里常常带着绝对路径
    （读的是哪个文件、哪个目录），而这一句会被写进终态、贴进卡片、发给
    运维。完整的栈在日志里（``_run_auto_loop_with_crash_persistence`` 记的
    那条 ``logger.exception``），排查时从日志看，不从终态看。
    """
    reason = f"auto_loop_crash: {type(exc).__name__}"
    state = _server._legacy_round_record(plan_id)
    if state:
        state.update({
            "verification_status": "failed",
            "stop_reason": reason,
            "updated_at": datetime.now().isoformat(),
        })
    try:
        _server._persist_verification_terminal(plan_id, "failed", reason)
    except Exception:  # noqa: BLE001 — best-effort：落盘失败也不能外抛
        _server.logger.exception(
            "failed to persist auto-loop crash for %s", plan_id
        )


def _run_auto_loop_with_crash_persistence(
    plan_id: str,
    plan_dir: Path,
    project_dir: Path,
    max_rounds: int,
    tool_type: Optional[str],
    start_round: int,
    resumed: Optional[bool] = None,
) -> None:
    """跑 auto-loop；崩了就把它落成 failed 终态。

    这是 ``_run_auto_verification_loop`` 外面唯一的一层壳：正常返回
    时它什么都不做（终态由 auto-loop 自己写），抛异常时它把 failed
    落进 ``plan_verification`` —— 崩溃不再等于「静默停止」。

    2026-12-24: ``resumed`` 是**调用方**的答案（「这一轮是续跑吗？」）。
    手动 ``/start`` 端点自己问了 ``_resolve_start_round``，那个答案必须
    一路带到派发处：自动入口自己答不了这个问题（它拿到的是轮次号，
    不是那个判断），于是被打断的**第 1 轮**被当成一轮全新的来跑，
    它已经答过的验证点又被派发了一遍。
    """
    try:
        _server._run_auto_verification_loop(
            plan_id, plan_dir, project_dir,
            max_rounds=max_rounds,
            tool=tool_type,
            start_round=start_round,
            resumed=resumed,
        )
    except Exception as exc:  # noqa: BLE001 — 崩溃也要落盘，不能只记日志
        _server.logger.exception("verification auto-loop crashed for %s", plan_id)
        _persist_auto_loop_crash(plan_id, exc)


# ---------------------------------------------------------------------------
# The generation a round owns the plan with
# ---------------------------------------------------------------------------
#
# 2026-11-13: a round that runs the verification is one executor's turn
# with the plan, and every turn has its own number.  The number is what
# tells a late ending from an on-time one: a round that wakes up after
# the next turn took over carries a number the row has moved past, and
# its ending is discarded instead of closing a plan that is not its own.
#
# See :mod:`state_authority`.


def _mint_round_generation(
    plan_id: str, token: str = ""
) -> Optional[Any]:
    """Mint the generation a round owns the plan with; return the handle.

    The handle carries the generation AND the token that belongs to it,
    so the round's ending can name both: the generation says *which*
    turn this is, and the token says *which* executor held it.

    ``token`` names the round itself when the caller already knows it
    (the auto-fix chain's round token, for instance).  Passing it keeps
    ONE identity in the system: the token the round carries is the
    token the row carries, and :func:`state_authority.stage_epoch_for`
    can then answer "which generation does this token belong to?" for
    the writer that kept the token but not the handle.

    ``None`` when the generation could not be minted AT ALL: the
    authority could not be reached.  That is not a refusal, so the
    caller has to decide what to do with it — and it may NOT let the
    round run: a round whose ending cannot be guarded would land
    whatever it says.

    **A refusal is not swallowed.**  :class:`state_authority.StageRefused`
    is the authority's own machine-decidable answer — "this round may
    not start here" — and the caller renders it in the one envelope
    every refusal travels in.  Swallowing it and running the round
    anyway would run a round whose ending cannot be guarded.
    """
    try:
        import state_authority as _state_authority
    except Exception:  # noqa: BLE001 — a broken install is not a refusal
        _server.logger.exception(
            "[verification] the state authority could not be loaded for "
            "plan=%s; the round cannot be guarded and must not run",
            plan_id,
        )
        return None

    try:
        handle = _state_authority.start_stage(
            plan_id, role="verification",
            token=str(token or "") or None,
        )
    except _state_authority.StageRefused:
        # The authority said no.  The caller renders the refusal — in
        # the one envelope, with the authority's own code.
        raise
    except Exception:  # noqa: BLE001 — the authority could not be reached
        _server.logger.exception(
            "[verification] could not mint the generation for plan=%s; the "
            "round cannot be guarded and must not run",
            plan_id,
        )
        return None
    _server.logger.info(
        "[verification] the round owns the plan plan=%s generation=%s",
        plan_id,
        handle.epoch,
    )
    return handle


def _mint_legacy_round_generation(plan_id: str) -> Optional[int]:
    """Mint the generation the single round owns the plan with.

    The single-round path (``auto_fix=False``) runs ONE round and ends
    with a terminal write.  That write is the round's ending, so it
    has to carry the round's generation.  The round has no token of its
    own, so the authority mints one.

    ``None`` when the generation could not be minted AT ALL — the
    authority could not be reached.  A round in that state must not
    run: its ending could not be guarded, and an ending that cannot be
    guarded lands whatever it says.

    A REFUSAL (the authority said no) is raised, not swallowed: it is
    machine-decidable, and the caller renders it in the one envelope
    every refusal travels in.
    """
    handle = _mint_round_generation(plan_id)
    if handle is None:
        return None
    return int(handle.epoch)


def _park_verification_round_for_quota(
    plan_id: str, round_n: int, exc: BaseException,
) -> None:
    """Park the verification round that ran out of provider quota.

    2026-12-12.  The route's own answer to "the providers ran dry" —
    and it is the SAME answer the auto-loop gives
    (:func:`verification_loop._park_round_for_quota_exhaustion`): the
    round is parked under ``waiting_for_quota``, its round number and
    the verdicts it already collected stay, and no terminal verdict is
    written.

    A second implementation would be a second answer to the same
    question, and the two would disagree about what a parked round
    looks like — the row, the side-channel snapshot and the in-memory
    facts are three places that have to say the same thing.

    2026-12-20 (vloop fixes, task 7): the park carries its METADATA
    too — how long the wait is (``wait_sec``), since when (``at``), and
    whether the meter could be read at all (``quota_unreadable``).  The
    signal this route is handed (``exc``) is where those facts come
    from; they are read off it and written to the row, to the
    in-memory record and to the side-channel snapshot, under one key.
    A park whose meter could not be read says so in its reason as
    well: that wait has no upper bound, and a reader that saw a plain
    "waiting for quota" would wait for a window that was never
    measured.

    The import is lazy: ``verification_loop`` reaches back into this
    module, and a module-level import in both directions is a cycle.
    """
    import verification_loop

    verification_loop._park_round_for_quota_exhaustion(
        plan_id, round_n, exc,
    )


def _release_unstarted_round_instance(plan_dir: Any, round_instance: int) -> bool:
    """Give back the instance number a round that **never started** was given.

    An instance number is handed out before the round begins, because the
    round needs it to write its scope record on.  When the round then
    does not start — the worker could not be spawned, the cycle raised
    before a single verification point ran — the instance on disk carries
    **nothing but a round number**.  That is a **placeholder**.

    A placeholder left on disk becomes the next round's "previous round"
    (the execution-order reading of that question).  The reuse judgement
    then reads an empty bucket out of it and answers "there is no
    previous round" — so the round that really ran is invisible and its
    conclusions are re-run for nothing.  That is the 2026-12-29 incident:
    instance 19 was a placeholder, and 129 verdicts were re-run behind it.

    **Only a placeholder is released.**  A round that got as far as
    standing on a tree wrote its own ``head_sha``, and a resumed round
    holds the instance the interrupted round already had — neither is a
    placeholder, and the record layer refuses to release them.

    Best effort: a release that cannot land is a warning, never an
    exception, and it never changes what the caller returns.
    """
    instance = int(round_instance or 0)
    if instance <= 0:
        return False
    try:
        from verification_round_scope import release_round_instance

        released = release_round_instance(plan_dir, instance)
    except Exception:  # noqa: BLE001 — 收不回来不是致命的
        _server.logger.warning(
            "[verification] the unstarted round's instance could not be "
            "released (plan=%s, instance=%s) — the placeholder stays on disk",
            plan_dir, instance,
        )
        return False
    if released:
        _server.logger.info(
            "[verification] the unstarted round's placeholder instance was "
            "released (plan=%s, instance=%s)", plan_dir, instance,
        )
    return bool(released)


@router.post("/api/verification/{plan_id}/start", deprecated=True)
def start_verification(
    plan_id: str,
    req: _server.StartVerificationRequest = None,
):
    """Start verification via the routing/verification repositories.

    **DEPRECATED (2026-12-08) — use**
    ``POST /api/plan/{plan_id}/lifecycle/start``.

    Terminal-plan guard (2026-12-24): a plan whose phase is ``completed``
    or ``archived`` is refused with ``409 {"error": "plan_completed"}``
    unless the body sends ``reopen_completed=true`` (which logs a warning
    naming the plan, endpoint and phase).  ``failed`` and ``stopped``
    keep their existing behaviour.

    This endpoint names the side in its URL, so a caller has to know
    whether it wants the execution side or the verification side before
    it can pick one. The facade says "start this plan" and the backend
    decides — by who is running right now, and by the plan's current
    phase. The endpoint keeps working (external callers still use it);
    it carries a ``Deprecation: true`` header, an OpenAPI ``deprecated``
    flag, and a warning in the log naming the successor.
    """
    # The deprecation warning goes on **first**: a caller that is told the
    # endpoint is on its way out has to be told it even when the start is
    # refused. (The ``Deprecation`` header rides on the route class, so
    # it is on the answer whatever the answer is.)
    log_deprecated_endpoint(
        _server.logger, "POST /api/verification/{plan_id}/start",
        LIFECYCLE_START_PATH, plan_id,
    )

    plan_dir = _server._plan_dir(plan_id)
    if not plan_dir.exists():
        raise HTTPException(404, {"error": "Plan not found", "detail": "The requested plan does not exist."})

    # 2026-12-24 (the terminal-state incident): a plan whose phase is
    # ``completed`` / ``archived`` is CLOSED.  Starting a round on it is
    # not a no-op — it writes a verdict and moves the plan off its
    # terminal phase — so the default answer is 409 ``plan_completed``,
    # and only an explicit ``reopen_completed=true`` re-opens it.  The
    # gate sits before any worktree/branch work so a refusal touches
    # nothing on disk.
    _reopen_completed = bool(getattr(req, "reopen_completed", False))
    _reopen_refusal = _closed_plan_reopen_gate(
        plan_id,
        plan_dir,
        reopen_completed=_reopen_completed,
        endpoint="POST /api/verification/{plan_id}/start",
    )
    if _reopen_refusal is not None:
        return _reopen_refusal

    # --- The stopping gate ---------------------------------------------
    # A plan that is being stopped cannot be started.  The stop is a
    # process: its own background layer is shutting the plan's work down
    # right now, and a start would race it — a second round on a plan
    # that is being torn down, and a resume point written from under the
    # running one.
    #
    # The gate is the FIRST thing this endpoint does to the plan, on
    # purpose: a refusal must not touch the plan's work — the branch
    # pipeline further down materialises a worktree, and a worktree
    # built on the way to the refusal is a worktree written over a plan
    # that is being shut down.
    #
    # The refusal names the reason.  "conflict" sends the operator to
    # look at the phase; "plan_user_stopping" says a stop is in progress
    # and that the start will work once the stop is over.  The phase the
    # stop came from is in the answer too: the operator has to be able
    # to tell a stopped round from a stopped repair without reading the
    # plan's row.
    _stop_record = _plan_stop_record(plan_id)
    if _stop_record is not None:
        return JSONResponse(
            status_code=409,
            content={
                "detail": {
                    "error": "plan_user_stopping",
                    "previous_phase": str(
                        getattr(_stop_record, "previous_phase", "") or ""
                    ),
                },
            },
        )

    # --- The framework-fix hold gate ------------------------------------
    # A plan whose work is held by a framework defect must not start a
    # verification round.  The code such a round would verify is the code
    # the framework itself broke, so the round fails for a reason that has
    # nothing to do with the plan's own work — and it spends the plan's
    # retry budget on it.  The hold is released when the fix is merged;
    # until then the right answer is "wait", not "run".
    #
    # The gate refuses BEFORE anything is written (the branch pipeline
    # further down materialises a worktree and rewrites ``project_dir``),
    # and a guard that cannot read the hold state refuses with 500 rather
    # than letting the start through.
    #
    # It sits next to the stopping gate and the round-lease witness: all
    # three are refusals, and a refusal must not touch the plan's work.
    # The hold gate comes first because it is the most specific answer
    # about the plan ("wait for a framework fix"); the round-lease witness
    # below answers the process-level question ("a round is running").
    _hold_refusal = framework_fix_hold_refusal(plan_id)
    if _hold_refusal is not None:
        return _hold_refusal

    # --- The round-lease witness (2026-11-25, 2026-11-27) ----------------
    # A plan whose round is running cannot be started again.  The
    # in-memory guard further down can only see THIS process: after a
    # backend restart it is empty, so a start beside a round that is
    # still running was admitted — the 2026-11-25 log shows exactly
    # that (``round_already_running — this run dispatched no VP`` next
    # to a 200 "started").
    #
    # The plan's round LEASE is the durable record of "a round owns this
    # plan right now": the holder refreshes its heartbeat every
    # ``_VERIFICATION_ROUND_LEASE_HEARTBEAT_SECONDS`` while the round
    # runs.  A lease whose holder (or whose live verification child) is
    # alive means a round is running.
    #
    # The lease is a **witness**, not a verdict (2026-11-27)
    # --------------------------------------------------------
    # It used to refuse here, on its own, with a prose body:
    # ``{"error": "Already running", "detail": ...}``.  That is a
    # sentence where the contract asks for a code — a caller cannot
    # branch on it, and ``body["error"]["code"]`` raises instead of
    # answering.  Worse, it answered the WRONG question: the lease was
    # asked before the phase, so the cell "the phase forbids this start
    # AND somebody is running" came back as "somebody is running", and
    # the caller could not tell a busy plan from a forbidden one.
    #
    # So the lease is handed to the ONE admission door further down as
    # a FACT — "another process holds this plan's executor" — and the
    # authority decides what it means, in the authority's own order:
    # the phase first, the executor second.  The two cells are then
    # told apart by their code: ``STATE_NOT_ALLOWED`` (the phase
    # forbids it) and ``EXECUTOR_RUNNING`` (the phase allows it and
    # somebody holds it).
    #
    # A STALE lease (old heartbeat, dead holder, no live verification
    # child) is not a witness at all: a dead round's leftover lock must
    # not lock the plan out of recovery.  The reset is what removes it;
    # the start only refuses to be blocked by it.
    #
    # A lease of THIS process is not a witness either.  The holder pid of
    # a round is the backend process itself, so a lease of ours says
    # nothing this process does not know better — and right after a
    # round of ours is judged dead its lease file can still be on disk
    # with a fresh heartbeat (the owning thread is on its way to its
    # ``finally``).  For a round of ours the in-memory guard further
    # down is the authority.
    #
    # The witness is READ here, next to the stopping gate, because a
    # refusal must not touch the plan's work — and the branch pipeline
    # further down materialises a worktree.  The refusal itself is
    # raised by the admission, which still runs before that pipeline.
    # framework-fix hold gate above is a third refusal of the same kind;
    # all of them are checked before anything is written.
    _lease = _round_lease_state(plan_dir)
    _lease_blocking = bool(_lease.get("blocking"))
    if _lease_blocking:
        # The holder's pid and heartbeat go to the LOG, not to the
        # response: the response is the authority's envelope
        # (``{"error": {"code", "current_phase", "version"}}``) and
        # nothing else.  A refusal that carries prose beside its code
        # is a refusal a caller has to parse.
        _server.logger.info(
            "[verification-start] the plan's round lease is held by "
            "another process: plan=%s holder_pid=%s heartbeat=%s age=%s",
            plan_id,
            _lease.get("holder_pid"),
            _lease.get("heartbeat"),
            _lease.get("age"),
        )

    try:
        _ensure_verification_plan(plan_id)
    except ArchivedPlanError:
        return JSONResponse(status_code=410, content={"error": "archived"})

    # 产物判定（五个调用点之一）。
    #
    # 2026-11-13（任务 7）：这里原来有一道「产物冲突 → 409
    # ``artifact_conflict``」的门禁 —— 两类产物同时存在时「没人裁决」，所以
    # 不许进 CAS。共存合法之后（:func:`plan_artifacts.detect` 按「任务优先」
    # 把「任务清单 + 计划书」归入 ``dev`` 分支），``detect`` 的输出域里**没有**
    # ``conflict`` 了 —— 那道门禁于是永远不会触发。
    #
    # 清理它不是为了改行为（行为从来没变过），而是为了让「验证启动不再被产物
    # 门拦」这件事在**源码里**看得见：留着它，下一个读代码的人会以为启动仍然
    # 会被产物状态拦下，而真相是这条 plan 走哪条路由**验证流水线自己的门**
    # 决定 —— 开发分支要求开发任务先完成（CAS 的源阶段仍是 ``executing``），
    # 纯验证分支要求审核完备（见 :func:`_verification_review_ready`）。
    artifacts = detect(plan_dir)

    # 只有**纯验证分支**才把 ``verification_plan_review`` 加进 CAS 的源阶段
    # 集合。共存目录的主分支是开发分支，所以它拿不到那个额外源阶段 ——
    # 开发任务没做完时 ``/start`` 仍然是 409 ``stage_mismatch``，
    # **不跳过执行**。
    _verification_branch = artifacts.branch == BRANCH_VERIFICATION

    # --- round budget resolution (2026-09-20) ---------------------------
    # An explicit ``max_rounds`` in the body wins — that is the supported
    # way to give a task its own iteration budget ("/start 是可以设置
    # 不同的预算的"). Only the *implicit* path defers to the plan.
    #
    # The default used to be resolved right here, which meant a plain
    # ``POST /start`` stamped ``DEFAULT_MAX_VERIFICATION_ROUNDS`` over
    # whatever the plan had been set up with — so bumping that constant
    # silently re-budgeted long-running plans in either direction (a
    # plan set up at 5 would be shrunk to 3; and after the 3→4 bump, a
    # plan set up at 3 would have been widened to 4). The
    # implicit path now falls back below, once the row has been read.
    requested_max_rounds = (
        req.max_rounds if req and req.max_rounds is not None else None
    )
    if requested_max_rounds is not None and not 1 <= requested_max_rounds <= 1000:
        raise HTTPException(400, {"error": "Invalid max_rounds", "detail": f"max_rounds must be between 1 and 1000, got {requested_max_rounds}."})

    # ---------------------------------------------------------------
    # 2026-09-14: deliberately NO workflow-phase precondition here.
    #
    # A pre-SQLite version of this endpoint read ``current_phase`` out
    # of ``plan_state.json`` and answered 400 "Invalid phase" for a
    # phase that does not permit starting. That check was dropped by
    # the SQLite-first rewrite, which made the routing CAS below
    # (``try_mark_phase``) the single decider: a plan whose routing
    # phase is not one of the accepted source phases gets
    # ``409 {"error": "conflict", "reason": "stage_mismatch"}``.
    #
    # 2026-09-17 (schema v5): this precondition used to be *unsound*,
    # because "routing stage" and "workflow phase" were two columns
    # that could disagree. They are one column now, so the CAS is a
    # total decider by construction.
    #
    # Re-adding the 400 was tried and reverted: it masked the CAS for
    # every plan whose routing state had drifted from its workflow
    # phase, which is the exact case VP-018 pins as a conflict. See
    # ``tests/integration/api/test_api_error_matrix.py``
    # (``verify_start x cas_predicate_fail`` → 409) and
    # ``state_machine/tests/integration/test_verification_routes.py``
    # (``test_start_verification_409_when_stage_mismatch``, seeded
    # with phase ``interview`` → 409). The five response-side tests
    # that still expected 400 were relics of the pre-SQLite endpoint.
    # ---------------------------------------------------------------

    # The *live round* is a different concern from the phase, and the
    # authority asks about it SECOND: the round's handle is the only
    # record that a verification round owns this plan, so without it a
    # caller racing the first ``/start`` gets a second orchestrator
    # thread spawned over the same plan. See
    # ``tests/test_verification_state_machine.py``
    # (``...rejects_already_running_with_409``).
    #
    # It is a FACT the admission below is told, not a verdict this
    # route renders.  The old order asked the thread first, so the cell
    # "the phase forbids it AND a round is running" answered "already
    # running" — and a caller could not tell a busy plan from a
    # forbidden one.
    #
    # 2026-11-28 (VP-047): the fact is now a **handle** fact.  The old
    # guard read the round's status string, and a status string is a copy
    # of an older moment: a round whose process died keeps saying
    # ``"running"`` forever, so every later start was refused with
    # ``EXECUTOR_RUNNING`` for a round nobody was running — while a live
    # round with no status string at all was not seen as running, and the
    # start admitted a second round over the same plan.  The handle is
    # the moment: a delegated round is a child process (``poll()``), the
    # legacy round is a thread (``is_alive()``).
    #
    # The fact is READ next to the routing row, not here: the phase and
    # the liveness have to be read together, and the reason why is
    # written where they are read.
    #

    # 2026-10-25: the verification branch's own entry ticket.
    #
    # A plan on the verification branch sits at ``verification_plan_review``
    # — the plan doc exists and waits for a human to accept / skip its
    # items. That phase is NOT one of the accepted source phases, so the
    # admission refuses the start with ``STATE_NOT_ALLOWED`` — the very
    # "the state machine let it through, the API says 409 forever"
    # shape the shared predicate exists to prevent.
    #
    # The predicate answers "is the verification branch ready?" — the
    # same question the state machine asks, so the two gates cannot
    # disagree. It enters the source set as **one more source phase**,
    # and only when it holds: a plan that is not ready keeps the old
    # source set and the old refusal.
    _review_ready = _verification_review_ready(plan_dir)

    # 2026-12-01: ONE name for the fact the two gates consult.
    #
    # The admission chain below and the routing CAS further down answer
    # the same question — "may this plan enter the verification flow
    # from ``verification_plan_review``?" — and they have to be handed
    # the SAME source-phase set.  A question guarded by two names
    # (``_verification_branch and _review_ready``) is two questions: the
    # chain asked one of them and the CAS asked the other, so the two
    # sides could answer differently and the endpoint would admit a
    # phase the CAS then refused.  The fact is therefore named once,
    # here, and both sides consult the name.
    #
    # The conjunction is not a new fact: ``_review_ready`` already
    # implies the branch — the first condition of
    # ``verification_gate.verification_branch_ready`` IS "the artefacts
    # on disk are the verification branch" — so the two names said one
    # thing all along, and this says it once.
    _verification_branch_ready = _verification_branch and _review_ready

    # 2026-10-20: the pause checkpoint, read before anything is
    # written. It is one of the two traces of an interrupted round (the
    # other is the ``plan_verification`` row's own status) and it is
    # what this start retires once it has honoured it.
    _checkpoint = _read_verification_checkpoint(plan_dir)

    # 2026-11-23: the checkpoint's ``kind`` names the half of the loop
    # that was interrupted.  Only a checkpoint of kind ``verification``
    # means this plan is carrying an interrupted verification round, so
    # only then may a phase the scheduler left behind count as a
    # legitimate source below.
    _verification_checkpoint = (
        isinstance(_checkpoint, dict)
        and _checkpoint.get("kind") == "verification"
    )

    # 2026-12-01: 从 ``queued`` 起步的单一条件。
    #
    # 纯验证分支（``_verification_branch_ready``）审核完成后进队列，
    # 与检查点无关；开发分支仍只认「带着被打断的验证轮次」
    # （``_verification_checkpoint``，2026-11-23 的语义一个字没动）。
    # 两条入口合并成一个 name，原因有二：
    #
    # 1. 一个相位只由一个条件贡献，admission 链与 CAS 两侧的
    #    ``IfExp.test`` 才能保持单一 name —— 静态守卫
    #    ``tests/unit/test_verification_start_round_quota.py`` 逐条
    #    读取 ``test``，且它的负控假定 ``queued`` 在 admission 侧
    #    只出现一次；
    # 2. 同一个相位不会被两个条件各加一次。
    _queued_source = _verification_branch_ready or _verification_checkpoint

    from state_machine.repositories.routing_repository import ConflictError, PlanNotFoundError
    from state_machine.repositories.verification_repository import (
        VerificationRepository,
    )

    conn = None
    try:
        conn, routing, verification = _server._open_verification_state()
    except (sqlite3.OperationalError, OSError) as exc:
        raise HTTPException(404, {"error": "Plan not found", "detail": str(exc)})

    # 2026-11-15: the plan's own routing phase decides whether the
    # parked source phase joins the source set below.  The CAS compares
    # the **routing** phase, so this read is the very fact the CAS will
    # compare against.
    #
    # It is read HERE — before the admission — so that the admission and
    # the CAS are given the SAME source set.  A plan parked at
    # ``waiting_for_quota`` has to be admitted by the phase gate, not
    # only tolerated by the CAS; a source phase that the CAS accepts and
    # the admission refuses is a start that is refused for a reason the
    # operator cannot see.  A plan with no routing row yet reads as no
    # phase at all, which is the same answer ``ensure_row()`` would give.
    _routing_row = routing.current(plan_id) or {}
    _quota_parked = (
        _routing_row.get("current_phase") == "waiting_for_quota"
    )

    # 2026-10-20 (2026-11-28 改写): a RECOVERED plan is not a running
    # round.  The round that owned it is gone — the backend was killed —
    # so the plan stays parked at ``verification_running`` while nothing
    # is running, and the guard turned every subsequent ``/start`` into
    # a permanent 409.
    #
    # The old proof was the in-memory ``recovered`` marker plus a
    # missing thread.  The marker no longer carries the admission: the
    # phase is the durable half of the proof, and the handle is the
    # other half.  A plan parked at ``verification_running`` whose round
    # has **no handle left** is a round that died — the phase says where
    # the crash left it, and the missing handle says that nobody is
    # working on it.  Two facts, one answer, and neither of them is a
    # status string.
    #
    # A plan whose round IS alive keeps the old source set: a round that
    # is genuinely running must not be re-entered.
    #
    # 2026-11-28 (VP-047): the liveness fact is read HERE, next to the
    # phase, because the two answers have to be read TOGETHER.  The
    # phase and the handle are published at two different moments — the
    # phase moves when the CAS commits, the handle when the round's
    # worker is spawned — and a reader that takes the phase first and the
    # handle second can be shown a phase that a concurrent start has
    # just committed while its handle is still unpublished.  That is the
    # shape of a plan left parked by a crash, and answering "recovered"
    # for it admits a SECOND round over a plan that already has one.
    #
    # Reading the two together closes the window: a phase this process
    # has just committed is always accompanied by this process's CLAIM
    # on the plan (taken before the CAS, given back once the handle is
    # published), so the reader sees the claim and knows the round is
    # starting rather than dead.
    _live_round_running = (
        _server._verification_process_is_alive(plan_id)
        or _server._verification_start_in_progress(plan_id)
    )
    #
    # 2026-11-28 (VP-015, repair-44): "no live handle" is NOT enough to
    # call a round dead.  It was: any plan parked at
    # ``verification_running`` without a live handle was read as a
    # crashed round and admitted — so a round this process had just
    # started (and whose thread then exited) was re-entered, and the
    # second start opened round 2 over the first round's own row.
    #
    # A round is re-entered only when the round that was there is
    # PROVABLY gone, and there are exactly two proofs:
    #
    # * the startup recovery marker (``recovered is True``) — the
    #   process that ran the round is gone and the recovery scan said
    #   so; or
    # * the round's OWN lease (``verification_round.lock``) — a hard
    #   kill leaves it on disk, so its presence IS the crash residue.
    #
    # Neither is a status string: both are facts about a process that
    # is not there any more.
    #
    # And a round that left NO trace at all is not a round that might
    # still be running: there is nothing to collide with, so the phase
    # is a leftover and the start is admitted.  The committed
    # contract pins this cell (a plan parked at ``verification_running``
    # with no round trace is admitted) — see
    # ``backend/tests/api/test_start_rejection_semantics.py``.
    #
    # What is NOT admitted is the middle: a round's trace is there —
    # this process's own record, its lease, or the plan's durable
    # round row — and nothing proves it died.  The phase then forbids
    # the start, and the refusal is ``STATE_NOT_ALLOWED``: the phase
    # is what refused, so the phase is what the code says.
    _round_record = _server._legacy_round_record(plan_id) or {}
    _round_left_a_lease = bool(_lease.get("present"))
    _round_row = verification.current(plan_id) or {}
    _round_left_a_trace = (
        bool(_round_record)
        or _round_left_a_lease
        or int(_round_row.get("round") or 0) > 0
    )
    _round_is_provably_gone = (
        _round_record.get("recovered") is True
        or _round_left_a_lease
    )
    _recovered = (
        str(_routing_row.get("current_phase") or "") == "verification_running"
        and not _live_round_running
        and (_round_is_provably_gone or not _round_left_a_trace)
    )

    # The phases a verification round may start from.  Spelled out HERE
    # so the admission below and the CAS further down cannot disagree
    # about it — they used to be two lists in two places, and a gate
    # that is written twice is a gate that is half true.
    #
    # 2026-08-26 audit: previously only ``executing`` and the
    # two terminal routing values were valid source states for
    # re-entering verification. This blocked Round 2 / Round 3
    # re-triggers after a verification round completed (PASSED,
    # FAILED, or loop-stopped) — those ARE the legitimate starting
    # points for the next round (the auto-loop inside
    # ``_run_auto_verification_loop`` already chains round → round; the
    # manual ``/start`` path needs the same source reachability so an
    # operator can drive Round 2 / Round 3 manually after a repair
    # commit). The downstream orchestrator's ``force_set_phase(
    # "verification")`` already handles the in-PlanState transition
    # from these terminal states; only the routing CAS gate needed
    # widening.
    #
    # 2026-09-17 (schema v5): the three old entries
    # (``terminal_failed``, ``terminal_done``, ``verification_idle``)
    # are spelled out as the phases they projected from. The routing
    # vocabulary collapsed four non-pass terminals into
    # ``terminal_failed`` and two pass terminals into ``terminal_done``,
    # so the pre-v5 gate accepted all six; listing them individually
    # preserves that reachability exactly instead of silently narrowing
    # it to ``failed`` / ``completed``.
    #
    # ``verification`` (formerly ``verification_idle``) is accepted
    # because ``POST /api/verification/{id}/stop`` CASes the phase back
    # to ``verification`` when the operator interrupts a round
    # mid-flight. After the stop, the next ``/start`` call must be able
    # to re-enter the verification flow without a manual routing patch.
    _source_phases = (
        "executing",
        "verification",
        "verification_failed",
        "verification_loop_stopped",
        "verification_passed",
        "failed",
        "stopped",
        # 2026-10-22: a plan parked in the REPAIR half of the loop is
        # resumed by the branches above (the repair executor is a
        # stateless scanner — "continue" is "spawn it once more").
        # This entry is the safety net for the case where those
        # branches do not apply: the plan is still re-enterable as a
        # verification round instead of being refused.
        "verification_repairing",
    )
    # 2026-10-20: a recovered plan is still parked at
    # ``verification_running`` — the process died before it could move
    # the routing row. Its own recovered in-memory state is the only
    # evidence that nothing is running, so in exactly that case the
    # current phase is an acceptable source. Every other plan keeps the
    # old source set: a round that is genuinely running must not be
    # re-entered.
    _source_phases = _source_phases + (
        ("verification_running",) if _recovered else ()
    )
    # 2026-10-25: the verification branch adds ONE more source phase,
    # and only when the branch is ready (see
    # ``_verification_branch_ready`` above — ONE name, so this side and
    # the CAS consult the same conditional). The shape is deliberately
    # the same as the ``_recovered`` entry above.
    #
    # 2026-12-01: 纯验证分支的「入场券」现在有两个相位，但一个相位只
    # 由一个条件贡献：``verification_plan_review`` 仍由这里贡献，
    # 新路的 ``queued`` 由下面的 ``_queued_source`` 单独贡献（详见
    # CAS 表达式处的注释）。
    _source_phases = _source_phases + (
        ("verification_plan_review",) if _verification_branch_ready else ()
    )
    # 2026-11-15: a plan parked for quota — every provider ran
    # out of capacity — is waiting for the window to reopen, and
    # the round it parked on is still the round it is on (the
    # row keeps its number and its verdicts).  Without this
    # entry the start was refused with ``409 stage_mismatch``
    # before the round resolution was ever reached, so the
    # parked round could never be resumed no matter what
    # ``_resolve_start_round`` answered.
    #
    # The entry is **conditional**, and the shape is deliberately
    # the same as the ``_recovered`` / ``_review_ready`` entries
    # above: the source phase joins the set only when the plan
    # is actually parked on it.  The development branch's source
    # set therefore stays item-for-item identical for every
    # plan that is not parked — the frozen tuple is not
    # widened, only a plan that needs it gets one more item.
    _source_phases = _source_phases + (
        ("waiting_for_quota",) if _quota_parked else ()
    )
    # 2026-11-23: the scheduler requeues a stopped plan to
    # ``queued`` before it admits it again, so an interrupted
    # verification round that is resumed through the scheduler
    # reaches this endpoint sitting on ``queued``.  Without this
    # entry the start was refused with
    # ``409 stage_mismatch`` every single time, and the
    # scheduler read that refusal as a permanent failure and
    # pruned the plan back to ``stopped`` — a plan that could
    # never be started again.
    #
    # The entry is conditional on ``_queued_source``, for the same
    # reason the entries above are conditional: a plan that is neither
    # carrying an interrupted verification round nor a ready pure
    # verification branch keeps the old source set item-for-item, and
    # is still refused with the existing ``409 stage_mismatch`` instead
    # of a new error code.
    #
    # 2026-12-01: 这一条现在由一个条件覆盖两侧 —— 开发分支（带着被
    # 打断的验证轮次检查点，2026-11-23 的语义一个字没动）与纯验证
    # 分支（审核完成 → queued，与检查点无关）。一个相位只由一个条件
    # 贡献，admission 链与 CAS 才能逐项对齐。
    _source_phases = _source_phases + (
        ("queued",) if _queued_source else ()
    )
    # 2026-12-24 (the terminal-state incident): ``completed`` / ``archived``
    # are closed phases.  They enter the source set ONLY when the caller
    # explicitly opted in with ``reopen_completed=true`` (the 409 gate
    # above already refused the default path).  See the CAS tuple below:
    # the same conditional appears there so the two gates cannot drift.
    _source_phases = _source_phases + (
        (("completed", "archived") if _reopen_completed else ())
    )

    # --- The admission: the phase first, the executor second ---------
    # The authority decides whether a round may start, and it decides
    # in ONE order: the phase first, the executor second.  A plan whose
    # phase does not allow the start is refused with
    # ``STATE_NOT_ALLOWED`` whether or not a round is running — the old
    # order asked the thread first, so that cell answered "already
    # running" and the caller could not tell a busy plan from a
    # forbidden one.
    #
    # The executor is running when EITHER witness says so: this
    # process's in-memory round, or another process's lease on the
    # plan.  Both are FACTS the admission is told — neither is a
    # verdict this route renders, and neither is a second gate here.
    # The order the authority asks them in is what tells the two cells
    # apart: "the phase forbids it AND somebody is running" answers
    # ``STATE_NOT_ALLOWED``, "the phase allows it AND somebody is
    # running" answers ``EXECUTOR_RUNNING``.
    #
    # The admission writes nothing: the row is not touched, no phase
    # moves, no version moves.  The phase move itself is the CAS
    # further down, which is a version-checked write inside the same
    # authority.
    #
    # It runs BEFORE the ``ensure_row`` below on purpose.  ``ensure_row``
    # is a write — a metadata write, but a write — and a refusal that
    # bumps the version is a refusal that moved the plan.  A plan that
    # has a row gets its refusal with nothing moved at all.
    import state_authority as _state_authority

    _executor_running = bool(_live_round_running or _lease_blocking)
    # The lease's holder pid and heartbeat fill in the audit trail
    # around the authority's own reason.  They are NOT part of the
    # response: the envelope carries the code, the phase and the
    # version, and nothing else.
    _executor_detail = (
        {
            "lease_holder_pid": _lease.get("holder_pid"),
            "lease_heartbeat": _lease.get("heartbeat"),
        }
        if _lease_blocking
        else None
    )
    _admission = _state_authority.admit_stage(
        plan_id,
        role="verification",
        allowed_source_phases=_source_phases,
        target_phase="verification_running",
        # The move is a MIRROR of a decision made elsewhere (the start
        # may begin from these phases), so the edge tables are not
        # consulted — exactly what the routing CAS has always done.
        enforce_transition=False,
        executor_running=_executor_running,
        executor_detail=_executor_detail,
    )
    if not _admission.ok and str(
        (_admission.detail or {}).get("reason") or ""
    ) == "the plan has no routing row":
        # 2026-11-11: a plan that has only a legacy ``plan_state.json``
        # has no routing row, and the authority cannot say anything
        # about a phase it cannot read.  Create the row and ask again.
        _server.PlanState(plan_dir).ensure_row()
        _admission = _state_authority.admit_stage(
            plan_id,
            role="verification",
            allowed_source_phases=_source_phases,
            target_phase="verification_running",
            enforce_transition=False,
            executor_running=_executor_running,
            executor_detail=_executor_detail,
        )
    if not _admission.ok:
        try:
            conn.close()
        except Exception:
            pass
        # ONE envelope, ONE code: the code says which fact it was, and
        # the phase and the version say which state refused.
        return JSONResponse(
            status_code=409,
            content=_state_authority.refusal_body(_admission),
        )

    # 2026-11-11: the routing CAS further down needs a ``plan_routing``
    # row to move — a plan that has only a legacy ``plan_state.json``
    # has none, and the CAS would answer ``PlanNotFoundError`` (404).
    # Constructing a ``PlanState`` no longer creates the row (that was
    # an accidental write every read-only use paid for), so the need is
    # stated here and asked for explicitly.
    _server.PlanState(plan_dir).ensure_row()

    # -----------------------------------------------------------------
    # 2026-10-22: a plan parked in the REPAIR half of the loop is
    # RESUMED, not re-verified.
    #
    # The repair executor is a stateless scanner: it re-reads
    # tasks.json + state.db and runs whatever is still pending. So
    # "continue the repair" is "spawn it once more" — no attach, no
    # replay of what already ran. Starting a VERIFICATION round here
    # instead would measure code the repair never touched.
    #
    # Two shapes, both decided by the routing row's phase:
    #   A. ``verification_repairing`` — the round finished and its
    #      repair tasks are waiting to be confirmed. The start routes
    #      the plan into ``executing`` (round+1) and spawns the
    #      executor.
    #   B. ``executing`` with pending repair tasks — the executor was
    #      already spawned (or died mid-flight) and the phase is
    #      already ``executing``. The round was already counted, so
    #      this start only spawns the executor again.
    # -----------------------------------------------------------------
    _repair_resume = _repair_resume_response(plan_id, plan_dir, conn, req)
    if _repair_resume is not None:
        return _repair_resume

    # 2026-10-25: the verification branch's pipeline, **before** the CAS.
    #
    # The order is the contract: the machine plan has to match the reviewed
    # document, the baseline still has to point at the reviewed commit, and
    # the round has to run inside the worktree of the object under
    # verification — all of that *before* the phase moves, so a failure
    # leaves nothing behind: the phase stays where it was, no worktree was
    # created, ``project_dir`` was not rewritten and no loop was started.
    #
    # The development branch goes through the original path untouched: no
    # worktree, no rewritten ``project_dir``, no model call.
    _prelude = _verification_branch_prelude(
        plan_id, plan_dir, review_ready=_review_ready,
    )
    if _prelude is not None:
        try:
            conn.close()
        except Exception:
            pass
        return _prelude

    # 2026-11-28 (VP-047): THIS request's claim on the plan.
    #
    # The claim is taken before the phase moves (at the CAS below) and
    # given back once the round's handle is published.  It is what a
    # concurrent start reads to tell "a round is starting here" from
    # "a round died here" — from the phase alone the two look
    # identical, and only one of them may be answered with a second
    # round.  The release is guarded by a flag because the claim is
    # taken INSIDE the try below: a failure that happens before the
    # claim must not give back a claim this request never took.
    _start_claimed = False

    def _release_start_claim() -> None:
        nonlocal _start_claimed
        if not _start_claimed:
            return
        _start_claimed = False
        _server._release_verification_start_claim(plan_id)

    try:
        current = verification.current(plan_id)
        # 2026-10-20: an interrupted round is RESUMED, not replaced.
        # ``_resolve_start_round`` answers "is there a round to pick up?"
        # from the two traces that survive an interruption — the
        # pause checkpoint and the row's own status — and returns the
        # round to run plus whether this start is a resume.
        next_round, resumed = _resolve_start_round(current, _checkpoint)

        # Implicit budget: keep the plan's own, else derive it from the
        # plan's verification-point count, else the project default.
        max_rounds = requested_max_rounds
        if max_rounds is None:
            _plan_budget = current.get("max_rounds") if current else None
            if isinstance(_plan_budget, int) and _plan_budget > 0:
                # The plan already carries a budget — it is the plan's own
                # contract and this path does not touch it.
                max_rounds = int(_plan_budget)
            else:
                # 2027-01-01: a plan that has never been budgeted gets a
                # budget DERIVED from how many verification points it has
                # (``max(4, ceil(0.75 × n_vps))``).  The old fixed default
                # of 4 covered only 44% of the plans in the historical
                # sample — the rest were cut off before they converged.
                #
                # The derivation reads the plan's own VP list
                # (``verification_plan.json``).  When that list cannot be
                # read (no plan yet, a malformed file) there is nothing to
                # derive from, and the old default stands.
                _derived_budget = verification_round_budget.derived_max_rounds(
                    plan_dir, unresolved_only=False,
                )
                max_rounds = (
                    _derived_budget
                    if _derived_budget is not None
                    else _server.DEFAULT_MAX_VERIFICATION_ROUNDS
                )
        # 2026-08-25: ceiling check. Without this guard, repeated
        # ``POST /start`` invocations (or a single retry after the
        # engine silently bumped the round inside ``_run_auto_verification_loop``)
        # can drive ``next_round`` past ``max_rounds`` and start
        # rounds that should already be considered terminal.
        # Operator escape hatch is the new
        # ``POST /api/verification/{plan_id}/reset_rounds`` endpoint.
        if next_round > max_rounds:
            try:
                conn.close()
            except Exception:
                pass
            return JSONResponse(
                status_code=409,
                content={
                    "error": "max_rounds_exceeded",
                    "detail": (
                        f"current round {next_round - 1} has already met "
                        f"max_rounds={max_rounds}; refusing to start round {next_round}"
                    ),
                    "action": (
                        "POST /api/verification/{plan_id}/reset_rounds "
                        "to reset the round counter (the budget is re-derived "
                        "from the verification points that have not passed "
                        "yet, so the plan gets a fresh batch of rounds)."
                    ),
                },
            )
        # 2026-11-28 (VP-047): this process CLAIMS the plan before it
        # moves the phase.  The claim is what a concurrent start reads
        # to tell "a round is starting here" from "a round died here" —
        # from the phase alone the two look identical, and only one of
        # them may be answered with a second round.  The claim is given
        # back once the round's handle is published (the handle is the
        # fact from then on); a claim that is never given back lapses on
        # its own, so it can never hold a plan hostage.
        _server._claim_verification_start(plan_id)
        _start_claimed = True
        # 上一相位在**写之前**读：CAS 的源集合是一**组**相位，而规则问的是
        # 「计划刚才在哪儿」—— 集合里有失败相位不等于计划当时就在失败相位上。
        try:
            _previous_phase = (routing.current(plan_id) or {}).get(
                "current_phase"
            )
        except Exception:  # noqa: BLE001 — 读不到就不知道从哪儿来
            _previous_phase = None
        routing.try_mark_phase(
            plan_id,
            # The source set is the one the admission above was given —
            # the SAME list, so the gate that refuses and the gate that
            # admits cannot be two different lists.
            #
            # 2026-11-26 (merge of origin/main@ae55ae26): the set is
            # spelled out HERE, in full, instead of being handed over as
            # the bare name ``_source_phases``.  The base branch reads
            # the CAS's source set out of THIS expression — it parses
            # the endpoint's own source rather than keeping a copy of
            # the list, precisely so the two cannot drift — and a bare
            # name leaves that reader with an EMPTY set, which fails
            # every parked-phase test.  The phases below are the same
            # ones ``_source_phases`` holds above: same phases, same
            # conditions, same order, so the tuple that reaches the CAS
            # is the tuple the admission was given.  The two spellings
            # have to move together.
            (
                "executing",
                "verification",
                "verification_failed",
                "verification_loop_stopped",
                "verification_passed",
                "failed",
                "stopped",
                "verification_repairing",
            )
            + (("verification_running",) if _recovered else ())
            # 2026-10-25: the verification branch adds ONE more source
            # phase, and only when the branch is ready (see
            # ``_verification_review_ready`` above). The shape is
            # deliberately the same as the ``_recovered`` entry above:
            # the development branch's source set stays item-for-item
            # identical, and a verification branch that is not ready
            # keeps the old source set — so it still answers the
            # existing ``409 stage_mismatch`` instead of a new error
            # code.
            #
            # 2026-11-13 (task 7): that extra source phase belongs to
            # the **pure verification branch** only. The branch is
            # decided here, from the one artefact judgement
            # (``detect``), instead of being implied by the readiness
            # predicate: a coexisting directory is a development branch
            # (``detect`` answers ``dev`` for "task list + plan doc"),
            # so it never gets ``verification_plan_review`` — its
            # development tasks still have to be finished before a
            # verification round may start.
            #
            # 2026-12-01: 纯验证分支的「入场券」现在有两个相位，但一个
            # 相位只由一个条件贡献：
            #
            # * ``verification_plan_review`` —— 存量兼容：计划还停在审核
            #   相位上时直接 ``/start``（老路一个字没动），由
            #   ``_verification_branch_ready`` 贡献；
            # * ``queued`` —— 新路：审核完成 → 进队列 → 调度器准入 →
            #   验证轮次，由下面的 ``_queued_source`` 单独贡献。计划坐在
            #   ``queued`` 上时**没有被打断过**（它是从没跑过的，不是恢复
            #   了什么），所以纯验证分支的这一路与检查点无关。
            #
            # 纯验证分支的 ``queued`` 仍以 readiness 为门槛，这不是巧合：
            # 前奏（``_verification_branch_prelude``）在 ``not
            # review_ready`` 时明确「交给既有的 409 stage_mismatch」，而
            # 那句话成立的前提是**当前相位不在源阶段集合里** —— 若分支
            # 未就绪时 ``queued`` 也进集合，验证轮次会在**旧目录**里跑
            # 起来，验的不是被审过的那一份东西。前奏不做那一步（不建
            # worktree、不改写 ``project_dir``），所以那条不变量必须由
            # 源阶段集合守住。（带检查点的计划仍按 2026-11-23 的入口
            # 放行 —— 那是恢复一条被打断的验证轮次，不是新起一轮。）
            #
            # 2026-12-01: ``verification_plan_review`` 的条件是
            # ONE name (``_verification_branch_ready``), the very name the
            # admission chain above consults.  It used to be spelled
            # ``_verification_branch and _review_ready`` here and
            # ``_review_ready`` there — two questions, asked of two
            # names, on two sides of the same gate.
            + (
                ("verification_plan_review",)
                if _verification_branch_ready
                else ()
            )
            + (("waiting_for_quota",) if _quota_parked else ())
            # 2026-11-23: the scheduler requeues a stopped plan to
            # ``queued`` before it admits it again, so an interrupted
            # verification round that is resumed through the scheduler
            # reaches this endpoint sitting on ``queued``.  Without
            # this entry the start was refused with
            # ``409 stage_mismatch`` every single time, and the
            # scheduler read that refusal as a permanent failure and
            # pruned the plan back to ``stopped`` — a plan that could
            # never be started again.
            #
            # The entry is conditional on ``_queued_source``, for the
            # same reason the entries above are conditional: a plan that
            # is neither carrying an interrupted verification round nor
            # a ready pure verification branch keeps the old source set
            # item-for-item, and is still refused with the existing
            # ``409 stage_mismatch`` instead of a new error code.
            #
            # 2026-12-01: 这一条现在由一个条件覆盖两侧 —— 开发分支
            # （带着被打断的验证轮次检查点，2026-11-23 的语义一个字没
            # 动）与纯验证分支（审核完成 → ``queued``，与检查点无关）。
            # 一个相位只由一个条件贡献，admission 链与 CAS 才能逐项
            # 对齐，静态守卫也才读得出一条唯一的入场边。
            + (
                ("queued",)
                if _queued_source
                else ()
            )
            # 2026-12-24 (the terminal-state incident): closed phases are
            # reachable only when the request explicitly opted in with
            # ``reopen_completed=true`` — same conditional as
            # ``_source_phases`` above.
            + (
                ("completed", "archived")
                if _reopen_completed
                else ()
            ),
            "verification_running",
        )
        # 相位真的动了 → 它可能离开了失败相位（``failed`` / ``stopped`` 都在
        # 源相位集合里），那条失败复核就在这一刻过期了。退役是**同一条规则**
        # （``failure_review`` 模块里的那个钩子），写在写落库之后。
        try:
            from failure_review import (
                retire_failure_reviews_on_phase_change,
            )

            retire_failure_reviews_on_phase_change(
                plan_id, _previous_phase, "verification_running",
            )
        except Exception:  # noqa: BLE001 — 一个问题退役不了不是失败。
            _server.logger.warning(
                "[verification] the failure reviews of plan %s could not be "
                "retired after the verification start",
                plan_id,
                exc_info=True,
            )
        verification.init_round(plan_id, round_n=next_round, max_rounds=max_rounds)
        if resumed:
            # 2026-10-20: the interrupted round's work is in the DB
            # row, not in the report (a killed round never wrote one)
            # and the checkpoint is still on disk. Rebuild the report
            # from the row, then retire the checkpoint — this start
            # has honoured it, and a resume must be single-shot.
            _rebuild_round_report(plan_id, plan_dir, next_round, verification)
            _consume_verification_checkpoint(plan_dir)
    except ConflictError as exc:
        try:
            conn.rollback()
        except sqlite3.OperationalError:
            pass
        # The conflict comes out of the authority: the phase refused it
        # (``STATE_NOT_ALLOWED``) or somebody else wrote the row first
        # (``VERSION_CONFLICT``).  ONE envelope, ONE code — and the
        # code is the one the conflict carries, so a conflict about the
        # **write** (the lock was not taken in time) is not dressed up
        # as "somebody else wrote the row".
        _release_start_claim()
        # The write itself did not land: the row is exactly where it
        # was, and the request could not do what it was asked to do.
        return JSONResponse(
            status_code=_conflict_status_code(exc),
            content=_conflict_envelope(exc),
        )
    except (PlanNotFoundError, KeyError):
        _release_start_claim()
        return JSONResponse(status_code=404, content={"error": "Plan not found", "detail": "The requested plan does not exist."})
    except sqlite3.OperationalError:
        import state_authority as _state_authority

        _release_start_claim()
        return JSONResponse(
            status_code=409,
            content=_state_authority.refusal_body(
                _state_authority.ApplyResult(
                    ok=False,
                    code=_state_authority.ReasonCode.VERSION_CONFLICT,
                    version=0,
                    phase=None,
                )
            ),
        )
    # 2026-08-25 audit: do NOT close ``conn`` here. The
    # ``verification`` (VerificationRepository) instance is bound to
    # this connection and is handed to the VerificationOrchestrator
    # below, which passes it through VerificationAgent ->
    # VerificationExecutor. The executor's per-VP ``_save_progress``
    # and ``_record_result`` paths call ``verif_repo.update_progress_state``
    # / ``verif_repo.append_verdict`` long AFTER this HTTP request
    # returns — they run in the verification thread that lives across
    # many minutes. Closing ``conn`` here used to surface as
    # ``ProgrammingError('Cannot operate on a closed database.')`` the
    # first time the executor tried to persist a verdict, which
    # silently broke the cross-process progress view. The connection
    # is now bound to ``_verification_state[plan_id]`` under
    # ``_state_db_conn`` and closed when the verification thread
    # terminates (see stop_verification / the verification thread
    # cleanup path).
    project_dir = _server._get_project_dir(plan_id)
    if not project_dir:
        # No round is going to run, so the claim this request took has
        # to go back — otherwise the plan would look "starting" for the
        # rest of the claim's life although nothing is starting.
        _release_start_claim()
        return JSONResponse(status_code=400, content={"error": "Missing project directory", "detail": "No project directory configured for this plan."})

    tool_type = req.tool if req else None
    force_verify = req.force if req else False
    # 2026-08-26 audit: ``req.auto_fix`` was defined in the schema
    # (``StartVerificationRequest.auto_fix = True``) but never read.
    # The auto-repair→rerun loop was only triggered from the post-execution
    # path (server.py:4674); manual ``POST /api/verification/{id}/start``
    # only ran one round. With ``auto_fix=True`` (the default), delegate
    # to ``_run_auto_verification_loop`` so the manual ``/start`` endpoint
    # chains round → round automatically. ``auto_fix=False`` preserves the
    # legacy single-round path so operators can pause between rounds.
    auto_fix = bool(req.auto_fix) if req else True
    # 2026-11-13: the round's GENERATION.  The single-round path ends
    # with a terminal write, and that write has to carry the round's
    # generation: a round that was overtaken must not close the plan.
    # The auto-fix path mints its own generation inside the auto-loop
    # (the loop owns the plan for its whole length), so it does not
    # need one here.
    round_epoch: Optional[int] = None
    round_token: str = ""
    round_stage: Optional[Any] = None
    # 2026-11-13 (process facts first): the round's EXECUTOR.
    #
    # A thread cannot be killed and has no exit status, so "is this
    # round still running?" and "how did it end?" had to be inferred
    # from a heartbeat that stopped or a log that went quiet.  When the
    # round is delegated, it runs in a **child process**: the parent
    # asks it with ``Popen.poll()`` and gets the kernel's own answer.
    delegated = _round_can_be_delegated(plan_dir)
    if not auto_fix:
        # 2026-11-27: a round that cannot be guarded must not run.
        #
        # The single-round path ends with a terminal write, and that
        # write is the round's ending — so it has to carry the round's
        # generation.  A round whose generation could not be minted has
        # no ending that CAN be guarded, and an ending that cannot be
        # guarded lands whatever it says.  So the start is REFUSED here,
        # in the one envelope every refusal travels in, rather than
        # letting a round run whose verdict nothing can hold it to.
        try:
            _stage = _mint_round_generation(plan_id)
        except _state_authority.StageRefused as _refused:
            try:
                conn.close()
            except Exception:  # noqa: BLE001 — closing must not raise
                pass
            # No round will run: the claim goes back (see the note at
            # the ``project_dir`` refusal above).
            _release_start_claim()
            return JSONResponse(
                status_code=409,
                content=_state_authority.refusal_body(_refused.result),
            )
        if _stage is None:
            # The authority could not be reached at all.  That is not a
            # refusal the authority made, so the envelope carries the
            # state the plan is actually in.
            #
            # 2026-11-28 (VP-049): the row is read BEFORE the
            # connection is closed.  The repository is bound to THIS
            # connection, so a read after the close raises instead of
            # answering — and an exception here is not a refusal: it
            # leaves the caller with a 500 and no envelope to branch
            # on, which is exactly what the contract promises never to
            # happen.  The connection is still returned below (no round
            # will run, so nothing else may hold it), but it is
            # returned AFTER the facts it still owes an answer about
            # have been read.
            _row = routing.current(plan_id) or {}
            try:
                conn.close()
            except Exception:  # noqa: BLE001 — closing must not raise
                pass
            _release_start_claim()
            return JSONResponse(
                status_code=409,
                content=_state_authority.refusal_body(
                    _state_authority.ApplyResult(
                        ok=False,
                        code=_state_authority.ReasonCode.STATE_NOT_ALLOWED,
                        version=int(_row.get("version") or 0),
                        phase=_row.get("current_phase"),
                    )
                ),
            )
        round_stage = _stage
        round_epoch = int(_stage.epoch)
        round_token = str(_stage.token or "")
    with _server._verification_lock:
        if delegated:
            # The handle table is the whole in-memory record of a
            # delegated round, and the connection is machinery that
            # lives beside it — neither of them belongs in a record
            # that claims to hold handle fields only.
            _server._bind_verification_connection(plan_id, conn)
        if auto_fix:
            # Defer ``_init_verification_state`` to the auto-loop
            # (server.py:4048) — otherwise the auto-loop's
            # "already running" early-return at server.py:4045
            # would short-circuit the auto-fix path. The CAS at
            # server.py:5272 already advanced ``plan_routing.stage``
            # to ``verification_running`` and ``init_round`` at
            # server.py:5295 already wrote the round to
            # ``plan_verification.round``, so the auto-loop's
            # own init_round call will idempotently overwrite
            # with the same round_n on its first iteration.
            #
            # We still need to register the long-lived SQLite
            # connection (used by ``/api/verification/{id}/progress``
            # and ``HeartbeatMonitor``) so the verification
            # thread can be observed and stopped.
            #
            # 2026-11-20 (VP-013): this branch is no longer the
            # ``elif`` of "delegated or not" — a DELEGATED round runs
            # the auto-fix chain too, and the chain is a thread in this
            # process, so the chain needs a record of its own.  It used
            # to be skipped for a delegated round, and the record it
            # writes (``_verification_legacy_state[plan_id]["thread"]``,
            # further down) then raised ``KeyError``: the delegated
            # round never had an entry to write into.
            _server._verification_legacy_state.setdefault(plan_id, {})
            _server._verification_legacy_state[plan_id]["_state_db_conn"] = conn
            # 2026-09-15: a fresh start clears any stop flag left by a
            # previous ``/stop`` — otherwise the new round's executor
            # would immediately skip every VP as "cancelled".
            try:
                import verification_cancel
                verification_cancel.clear(plan_id)
            except Exception:  # noqa: BLE001
                pass
            # 2026-09-14: scrub per-cycle fields left over from a
            # RECOVERED entry (see ``_recover_verification_states`` —
            # even with the recovery-time scrub, belt-and-suspenders
            # here because ``setdefault`` preserves whatever the dict
            # already held). A fresh verification run must not render
            # the previous cycle's repair_tasks / stop_reason on the
            # new round's card (cross-round bleed); the round-close
            # handler repopulates them for the CURRENT round.
            _fresh_vs = _server._verification_legacy_state[plan_id]
            _fresh_vs["repair_tasks"] = []
            _fresh_vs.pop("stop_reason", None)
            _fresh_vs.pop("repair_generation_error", None)
            # 2026-10-20: a RECOVERED entry still says "running" — the
            # process that was running it is gone, but the field did
            # not change with it. The auto-loop's duplicate-start guard
            # reads exactly that field, so leaving it would make the
            # resume a no-op: the loop would see a running round,
            # skip, and the plan would stay stuck where the crash left
            # it. The round this start is about to run IS the running
            # one, so the field is demoted to "pending" — the state
            # the plan is in between the request and the loop's own
            # initialisation.
            #
            # 2026-11-28 (VP-047): the phase now carries the first half
            # of that proof (where the crash left the plan) and the
            # handle the second (whether anybody is still working on
            # it), so ``_recovered`` decides for a plan parked at
            # ``verification_running``.  The plan the SHUTDOWN put back
            # in the queue is the one the phase cannot cover: its phase
            # says ``queued``, yet the round's own record — rebuilt from
            # disk by the startup recovery — still carries the
            # ``recovered`` marker and no thread.  The marker is a
            # process fact (the process that owned the round is gone),
            # so the demotion still asks for it.  Without this the
            # resume would be admitted, the auto-loop would read the
            # stale "running", skip the round, and the plan would sit
            # there with nothing running it.
            if _recovered or (
                _fresh_vs.get("recovered") is True
                and _fresh_vs.get("thread") is None
            ):
                _fresh_vs["verification_status"] = "pending"
            try:
                _round_row = verification.current(plan_id)
                if _round_row is not None:
                    _server._verification_legacy_state[plan_id]["verification_round"] = int(_round_row.get("round", 0))
            except Exception:
                pass
        elif not delegated:
            _server._init_verification_state(plan_id, max_rounds)
            # Seed the in-memory round counter from the SQLite row that
            # ``init_round`` just wrote; without this, the
            # ``/api/verification/{id}/progress`` endpoint reads
            # ``verification_round`` from the in-memory dict (which
            # defaults to 0) and reports a stale value even though the
            # underlying ``plan_verification.round`` column is correct.
            # 2026-08-25 audit.
            try:
                _round_row = verification.current(plan_id)
                if _round_row is not None:
                    _server._verification_legacy_state[plan_id]["verification_round"] = int(_round_row.get("round", 0))
            except Exception:
                pass
            # Bind the SQLite connection backing ``verification`` to the
            # in-memory state so the verification thread can keep using
            # the repository until the thread terminates. The
            # connection is closed in three places: (1)
            # stop_verification user stop, (2) the verification thread
            # cleanup path, (3) server shutdown.
            _server._verification_legacy_state[plan_id]["_state_db_conn"] = conn

    if delegated and not auto_fix:
        # The round's executor is a child process.  The parent does not
        # run the round: it starts the worker, keeps the handle, and
        # asks the process for its exit status when it comes back.
        #
        # The parent's half of that contract is :func:`reap_verification_round`
        # — it applies the facts the worker wrote and ends the round
        # through the authority.  It is not the executor: the executor
        # is the process, and killing the round kills THAT.
        try:
            # 这一轮的**轮次实例** —— 它就是这一轮的身份。轮次号会被重置
            # 归零，所以它不能当身份：交接（交给 worker 的结论）与复用判据
            # 都按实例说话，父侧不把实例号发下去，worker 就分不出「上一轮」
            # 是哪一轮。
            #
            # ``resumed`` 回答的是「这一轮是不是**续跑**同一轮实例」—— 续跑的
            # 那一轮沿用它已经有的实例号，它被打断前跑出来的那部分仍然是**它
            # 自己的**。这不是 ``round_number > 1``：一个全新的第 2 轮就是
            # 一个全新的轮次，不管它的号是几。
            try:
                from verification_round_scope import allocate_round_instance

                round_instance = allocate_round_instance(
                    plan_dir, next_round, resume=bool(resumed),
                )
            except Exception:  # noqa: BLE001 — 发不出实例号不是致命的
                _server.logger.warning(
                    "[verification] the round instance could not be allocated "
                    "(plan=%s, round=%s) — the round runs without an instance",
                    plan_id, next_round,
                )
                round_instance = 0
            handle = spawn_verification_round(
                plan_id, plan_dir, project_dir,
                epoch=round_epoch,
                token=round_token,
                round_number=next_round,
                max_rounds=max_rounds,
                tool_type=tool_type,
                force=force_verify,
                resumed=resumed,
                stage_handle=round_stage,
                round_instance=round_instance,
                continue_instance=bool(resumed),
            )
        except Exception as exc:  # noqa: BLE001 — a refused start is a 409
            if isinstance(exc, RoundInvalidatedError):
                # 2026-12-30: the round was written off before it could
                # start.  This is not a failure to start — it is the
                # mark saying "this round is over", and the refusal is
                # the mark being honoured.  The reason says so, so the
                # caller can tell a written-off round from a broken
                # spawn without reading the log.
                _server.logger.warning(
                    "[verification] the round was written off before it "
                    "could start; the start is refused plan=%s round=%s",
                    plan_id, exc.round_token,
                )
            else:
                _server.logger.exception(
                    "[verification] the round's worker could not be started "
                    "plan=%s", plan_id,
                )
            try:
                conn.close()
            except Exception:  # noqa: BLE001 — closing must not raise
                pass
            # The worker never started, so the instance this round was
            # given is a **placeholder** — a round number and nothing
            # else.  Give it back: a placeholder left on disk becomes the
            # next round's "previous round" and hides the round that
            # really ran.
            _release_unstarted_round_instance(plan_dir, round_instance)
            # The worker never started, so there is no handle to take
            # over from the claim: the claim goes back (see the note at
            # the ``project_dir`` refusal above).
            _release_start_claim()
            return JSONResponse(
                status_code=409,
                content={
                    "error": "conflict",
                    "reason": (
                        "round_invalidated"
                        if isinstance(exc, RoundInvalidatedError)
                        else "executor_start_failed"
                    ),
                    "detail": str(exc),
                },
            )

        # 2026-11-13 (process facts first): there is **no thread** here.
        #
        # A thread cannot be killed and has no exit status, so the round's
        # ending used to be a guess.  The worker is a child process
        # instead: the parent asks it with ``Popen.poll()`` and gets the
        # kernel's own answer.  The watchdog asks the same question on
        # every tick and ends the round when the answer arrives — see
        # :func:`reap_verification_round`.
        _server.logger.info(
            "[verification] the round's worker started plan=%s pid=%s "
            "generation=%s", plan_id, handle.pid, round_epoch,
        )
        # 2026-11-28 (VP-047): the worker's process handle is registered
        # by now (``spawn_verification_worker`` registers it before it
        # returns), so the handle is the fact from here on and the claim
        # has nothing left to guard.  Giving it back is what lets the
        # NEXT start read "no round is running" honestly — the handle
        # says "a round IS running" instead.
        _release_start_claim()
        return {
            "plan_id": plan_id,
            "status": "started",
            "project_dir": str(project_dir),
            "round": next_round,
            "resumed": resumed,
            # 2026-11-13: the executor's identity, so a caller can see
            # that the round is a process and not a thread.
            "executor_pid": handle.pid,
            "executor_epoch": round_epoch,
            "executor_token": round_token,
        }

    def _run():
        # 2026-08-26 audit: under ``auto_fix=True`` (default), delegate
        # to ``_run_auto_verification_loop`` so a manual ``/start`` after
        # a failed round automatically chains into repair → re-execute
        # → next round (until passed / max_rounds_reached /
        # same_failure_repeated / no_repair_tasks / user_stopped).
        # Under ``auto_fix=False``, keep the legacy single-round
        # semantics so operators can manually drive each round.
        #
        # 2026-11-10 (silent-stop): the delegation goes through
        # ``_run_auto_loop_with_crash_persistence`` — a crash of the
        # auto-loop has to land in ``plan_verification`` as ``failed``,
        # not only in the in-memory state (which dies with the thread).
        if auto_fix:
            _run_auto_loop_with_crash_persistence(
                plan_id, plan_dir, project_dir,
                max_rounds=max_rounds,
                tool_type=tool_type,
                start_round=next_round,
                # 2026-12-24: the round's "is this a resume?" answer is
                # THIS endpoint's answer — ``_resolve_start_round`` made
                # it.  It used to be dropped here, so the automatic entry
                # ran the round as a fresh one and re-answered the
                # verification points the interrupted round had already
                # answered.
                resumed=resumed,
            )
            return

        try:
            _server._verification_legacy_state[plan_id]["updated_at"] = datetime.now().isoformat()
            coding_tool = _server.create_coding_tool(
                tool_type, cwd=str(project_dir), scene="verification",
                logger=_server._verification_event_logger(plan_dir),
            )
            # ``req.max_parallel`` is accepted and **ignored** — see
            # ``StartVerificationRequest.max_parallel``. The round's
            # width is derived from the live provider fleet, so there
            # is no longer a number here for a request body to set.
            # Wire the SQLite VerificationRepository so the agent can
            # persist Phase 1 execution envelopes to
            # ``plan_verification.execution_results`` (task #3.5). The
            # repo was already opened earlier in this function via
            # ``_open_verification_state``.
            orch = _server.VerificationOrchestrator(
                plan_dir, project_dir, coding_tool=coding_tool,
                verif_repo=verification,
            )
            _server._verification_legacy_state[plan_id]["orchestrator"] = orch
            ps = _server.PlanState(plan_dir)
            ps.set_verification_max_rounds(max_rounds)
            current = ps.get_current_phase()
            if current not in (
                "verification", "verification_running",
                "verification_repairing",
                "verification_passed", "verification_failed",
                "verification_loop_stopped",
            ):
                try:
                    # 2026-12-21 (repair-01, PRD decision point 0 /
                    # VP-010 (1)): the round is named explicitly.  A
                    # ``begin_verification`` that names no round is
                    # refused — it used to write round 0 over the
                    # authoritative row, and the row is the single
                    # authority for the round.
                    ps.begin_verification(round_n=next_round)
                except ValueError:
                    pass
            # 2026-08-25: pass ``resume=True`` for round > 1 so the
            # executor reuses the verdict cache (already-PASSED
            # VPs are filtered out by ``BaseExecutor.run``'s
            # ``completed_set`` check) instead of re-running every
            # VP from scratch. Round 1 still starts with a clean
            # slate (resume=False) so a freshly-edited
            # ``verification_plan.json`` always gets re-evaluated
            # from scratch.
            #
            # Pre-2026-08-25 behaviour: every /start passed
            # ``resume=False`` (the default), which triggered
            # ``_clear_verification_state_files`` and re-ran all
            # 28 VPs each round even though only 1 VP actually
            # failed. Round 2 burned ~5 minutes and ~600k tokens
            # re-running 20 already-passed VPs before the user
            # noticed.
            #
            # 2026-10-20: a RESUMED round asks for the verdict cache
            # too, even when it is round 1. The verdicts in the cache
            # are the interrupted round's own — the VPs it had already
            # judged — so keeping them is what makes the resume pick
            # up where the interruption left off instead of redoing
            # the round from scratch. A round that is NOT a resume
            # keeps the old rule: only round > 1 inherits the cache.
            #
            # 2026-12-25 (review record F1): 这一轮**自己**的实例号在
            # 这里发下来，口径与 delegated 路（上面那处）一致。
            #
            # 为什么必须发：``resume`` 答的是「沿用裁决缓存吗」（verdict
            # cache 的语义），**不**答「这一轮是不是续跑同一轮实例」。一个
            # 全新的第 2 轮就是一轮全新的轮次，不管它的号是几 —— 于是
            # ``resume=(resumed or next_round > 1)`` 为真的那一支**不**能
            # 被当成「续跑同一实例」。
            #
            # 不发实例号的后果（review 记录的现场）：reset 之后旧周期的
            # 实例还在盘上，本轮若不自己发号，agent 侧按 ``resume=True``
            # 去取「同一轮次号已有的实例」，取到的是**旧周期第 2 轮**的
            # 实例 → 它的「上一轮」是旧周期第 1 轮 → 旧周期那条 PASSED
            # 进了本轮桶 → ``already_concluded_this_round`` → 那条验证点
            # **不被派发**（2026-12-24 content-hub 现场换了条路复现）。
            #
            # 发号用的 ``resume`` 只由「这一轮是不是真续跑」回答 —— 也就是
            # ``resumed``；``next_round > 1`` 不参与。
            try:
                from verification_round_scope import allocate_round_instance

                round_instance = allocate_round_instance(
                    plan_dir, next_round, resume=bool(resumed),
                )
            except Exception:  # noqa: BLE001 — 发不出实例号不是致命的
                _server.logger.warning(
                    "[verification] the round instance could not be allocated "
                    "(plan=%s, round=%s) — the round runs without an instance",
                    plan_id, next_round,
                )
                round_instance = 0
            try:
                report = orch.start_verification_cycle(
                    round_number=next_round,
                    force=force_verify,
                    resume=(resumed or next_round > 1),
                    round_instance=round_instance,
                )
            except Exception:
                # 这一轮**没跑起来** —— 它没写下自己的 commit，实例号留在盘上
                # 就是个**空壳**。空壳回收（只删空壳：跑过的不动）。
                _release_unstarted_round_instance(plan_dir, round_instance)
                raise
            result = orch.check_cycle_conditions(report, round_number=next_round)
            _status = result.get("status", "failed")
            # 2026-11-27: the round's ending goes through the GUARD.
            #
            # The verdict is TWO facts — the status on
            # ``plan_verification`` and the phase on ``plan_routing`` —
            # and both of them are the round's ending.  An ending that
            # does not carry the round's generation belongs to a round
            # that may no longer own the plan: a round that was
            # overtaken while it was working must not close the plan.
            #
            # So the verdict is written by a writer that NAMES the
            # generation.  The repository compares it with the row
            # inside the transaction that performs the write, and a
            # verdict from a superseded generation is discarded and
            # audited (``STALE_EPOCH``) — it lands nowhere.
            _guarded = VerificationRepository(conn, epoch=round_epoch)
            if not _guarded.complete_round(
                plan_id,
                {"status": _status},
                status=_status,
            ):
                # The round was overtaken.  Its verdict is not the
                # plan's to accept: not on the verification row, not on
                # the routing row, and not in the in-memory mirror.
                _server.logger.warning(
                    "[verification] the round's verdict was discarded "
                    "plan=%s generation=%s — the round was overtaken",
                    plan_id, round_epoch,
                )
                return
            v_state = _server._verification_legacy_state[plan_id]
            v_state.update({
                "verification_status": _status,
                "verification_round": next_round,
                "repair_tasks": result.get("repair_tasks", []),
                "stop_reason": result.get("stop_reason"),
                "updated_at": datetime.now().isoformat(),
            })
            # 2026-08-25: also persist the terminal status to
            # ``plan_verification.verification_status`` AND advance
            # ``plan_routing.stage`` out of
            # ``verification_running``. The previous
            # implementation only called ``complete_round`` here,
            # which writes to ``plan_verification.results`` but
            # never updated the canonical status column or the
            # routing row. After this thread exits, the next
            # ``/start`` call hits the ``verification_running``
            # branch in ``_verification_status_from_db``
            # (server.py:4984) and forces ``status="running"`` on
            # the response. Mirrors the helper called from
            # ``_run_auto_verification_loop``'s closure.
            #
            # 2026-11-27: this half carries the SAME generation as the
            # half above, and it comes second: a plan that must not be
            # closed must not have its phase moved out of the
            # verification family either.
            _server._persist_verification_terminal(
                plan_id,
                _status,
                result.get("stop_reason"),
                # 2026-11-13: the ending carries the round's
                # generation, so a round that was overtaken does not
                # close the plan.
                epoch=round_epoch,
            )
        except ValueError as exc:
            # 2026-08-19 audit: the previous blanket ``except Exception``
            # silently swallowed Illegal-transition errors raised when
            # the orchestrator's PlanState instance was stale (its
            # cached current_phase did not yet reflect a parallel
            # writer's update). Narrow the catch to ValueError so the
            # caller knows the phase did not advance — previously the
            # verdict PASSED but the stage stayed at verification_running.
            _server.logger.warning(
                "verification worker ValueError for %s: %s",
                plan_id, exc,
            )
            state = _server._legacy_round_record(plan_id)
            if state:
                state.update({"verification_status": "failed", "stop_reason": f"value_error: {exc}", "updated_at": datetime.now().isoformat()})
        except QuotaWaitExhausted as exc:
            # 2026-12-12: a provider chain that ran out of budget is NOT
            # a crashed round.  The arm below would write
            # ``verification_status='failed'`` — a terminal verdict on a
            # round that never said anything about the product, because
            # the provider had no room to say anything.
            #
            # The round is PARKED instead, under the same word the
            # execution side parks under and the same word the auto-loop
            # parks under: the round number and the verdicts it already
            # collected stay, and ``quota_resume.resume_verification``
            # continues that round in place once the window reopens.
            #
            # THIS ARM HAS TO COME BEFORE the generic one: the generic
            # arm is the one that would write the terminal status.
            _park_verification_round_for_quota(plan_id, next_round, exc)
        except Exception as exc:
            _server.logger.exception("Verification worker crashed for %s", plan_id)
            state = _server._legacy_round_record(plan_id)
            if state:
                state.update({"verification_status": "failed", "stop_reason": str(exc), "updated_at": datetime.now().isoformat()})
        finally:
            # 2026-08-25 audit: close the long-lived SQLite
            # connection that ``verif_repo`` was bound to. Without
            # this the connection leaks per verification cycle and
            # would eventually exhaust sqlite handles. The conn
            # lives in ``_verification_state[plan_id]["_state_db_conn"]``
            # from start_verification until the thread terminates.
            _state_for_cleanup = _server._legacy_round_record(plan_id)
            if _state_for_cleanup:
                _conn_to_close = _state_for_cleanup.pop("_state_db_conn", None)
                if _conn_to_close is not None:
                    try:
                        _conn_to_close.close()
                    except sqlite3.OperationalError:
                        pass

    # Usage-registry attribution: the verification worker makes LLM
    # calls (VP audits, repair generation) — bind plan_id for its thread.
    # The thread is named so the thread can be told apart in a log and
    # in a thread dump — and so a test double that runs threads inline
    # can tell THIS thread (the verification loop) apart from the
    # background workers the loop itself starts (the lease heartbeats):
    # running a heartbeat inline deadlocks, because its body waits for
    # an event only the caller can set.
    verification_thread = threading.Thread(
        target=_server._run_in_plan_ctx,
        args=(plan_id, _run),
        name=f"verification-loop-{plan_id}",
        daemon=True,
    )
    verification_thread.start()
    _server._verification_legacy_state[plan_id]["thread"] = verification_thread
    # 2026-11-28 (VP-047): the round's thread handle is published, so
    # the handle is the fact from here on and the claim has nothing
    # left to guard (see the note at the delegated path above).
    _release_start_claim()
    # 2026-10-20: the recovery marker has done its job. From here on
    # the live thread is what keeps a second ``/start`` out — and the
    # marker must not survive, or a later start would treat a plan
    # whose thread has died as a recoverable one.
    _server._verification_legacy_state[plan_id].pop("recovered", None)
    return {
        "plan_id": plan_id,
        "status": "started",
        # 2026-10-25: where the round actually runs. On the verification
        # branch that is the worktree of the object under verification (the
        # pipeline registered it), not the plan's old directory — so the
        # caller sees the same directory the executor will.
        "project_dir": str(project_dir),
        # 2026-10-20: the round this start runs and whether it picked
        # an interrupted round up (``resumed``) instead of starting
        # the next one. The round number is the contract a plan's
        # verdicts and report are written against, so a client that
        # polls the status must be able to see which round it is on.
        "round": next_round,
        "resumed": resumed,
    }


#: The root-cause chain's ledger file, relative to a plan directory.
#:
#: The same name the orchestrator writes it under
#: (``verification/orchestrator.py`` ``_ROOT_CAUSE_CHAIN_FILENAME``): the
#: reset has to delete exactly the file a round reads.
_ROOT_CAUSE_CHAIN_FILENAME = "verification_root_cause_chain.json"


def _plan_relative_report_path(
    plan_id: str, report_path: Any,
) -> Optional[str]:
    """The plan-relative path of a report the chain names — or ``None``.

    The chain's ``report_path`` is **repo-relative**: it is the value
    :func:`root_cause_task.root_cause_report_path` returns, i.e.
    ``plans/<plan_id>/reports/root-cause-<vp>.md``.

    Four shapes are refused, and the reason is the same for all of them:
    **the chain is data, and data does not get to name a file anywhere on
    the disk.**

    * an absolute path (``/etc/passwd``, ``C:\\...``) — it names a file
      outside the plan tree entirely;
    * a path with a ``..`` component — the same thing, one level up;
    * a path that is not under ``plans/<plan_id>/`` — it names some other
      plan's file, or a file outside the plans tree;
    * a path whose **tail** escapes the plan tree even though its head
      looks right (``plans/<plan_id>//etc/passwd``) — the prefix is only
      half of an address, and the other half is checked too.

    The prefix is judged on the **normalized** parts, and the tail is
    taken from that same normalized path — so an address that only looks
    in-tree after ``Path`` rewrote it (``//`` collapsed, ``.`` dropped)
    is refused rather than quietly reinterpreted: the ledger named one
    address, and the reset acts on that address or on none.

    A refused path is skipped, not an error: one bad entry in the ledger
    must not stop the reset from clearing the rest of it.
    """
    raw = str(report_path or "").strip()
    if not raw:
        return None
    candidate = Path(raw)
    # ``PureWindowsPath`` catches the drive-letter form that
    # ``Path.is_absolute`` does not on a POSIX host.
    if candidate.is_absolute() or PureWindowsPath(raw).is_absolute():
        return None
    # The ledger's addresses are repo-relative POSIX paths, so the
    # normalization is done with ``PurePosixPath`` — the result is the
    # same on every host, which is what the comparison below needs.
    posix = PurePosixPath(raw)
    if ".." in posix.parts or ".." in PureWindowsPath(raw).parts:
        return None
    # The prefix is judged on the normalized parts, not on a string
    # slice: ``plans/<plan_id>//etc/passwd`` *starts with* the prefix,
    # but its tail is an absolute path.
    if posix.parts[:2] != ("plans", str(plan_id)):
        return None
    # Normalization must not change the address. A path that only looks
    # in-tree after ``Path`` rewrote it (``//`` collapsed, ``.`` dropped)
    # is refused: silently rewriting the ledger's address would let a
    # tampered entry name a different file than the one it wrote down.
    if posix.as_posix() != raw:
        return None
    tail = posix.parts[2:]
    if not tail:
        return None
    relative = "/".join(tail)
    # The tail gets the same treatment as a whole address: an absolute
    # tail (``C:\\...`` on a Windows host) escapes the plan tree just as
    # surely as an absolute head does.
    if PurePosixPath(relative).is_absolute() or PureWindowsPath(relative).is_absolute():
        return None
    if ".." in PurePosixPath(relative).parts or ".." in PureWindowsPath(relative).parts:
        return None
    return relative


def _load_root_cause_chain(chain_path: Path) -> Dict[str, Any]:
    """The chain's ledger — an empty chain when it cannot be read.

    A ledger that is missing, unreadable or malformed is **not** an error:
    the reset's job is to clear it, and there is nothing to clear when
    there is nothing there. Raising would turn "the ledger was already
    gone" into a 500.
    """
    try:
        raw = chain_path.read_text(encoding="utf-8")
    except OSError:
        return {}
    try:
        payload = json.loads(raw)
    except (TypeError, ValueError):
        _server.logger.warning(
            "[reset] root-cause chain ledger is not valid JSON: %s",
            chain_path,
        )
        return {}
    if not isinstance(payload, dict):
        return {}
    return payload


def _is_inside_plan_dir(plan_root: Path, target: Path) -> bool:
    """Is ``target`` still inside ``plan_root`` after resolution?

    The containment check the delete itself makes, so that removing a
    file never rests on a single string-prefix check having been right.
    Symlinks are resolved on both sides: a path that only *looks* like
    it is under the plan directory but leaves it through a link is out
    of the plan tree too.
    """
    try:
        resolved = target.resolve()
    except (OSError, RuntimeError):
        # ``RuntimeError`` is what ``resolve()`` raises on a symlink loop
        # before Python 3.13 — an unreadable target is out of the plan
        # tree as far as the delete is concerned.
        return False
    if resolved == plan_root:
        return False
    return plan_root in resolved.parents


def _clear_root_cause_chain(plan_id: str, plan_dir: Path) -> List[str]:
    """Delete the chain's ledger and the reports it names.

    Returns the plan-relative paths that were actually deleted.

    The order is the ledger first: the ledger is the record of *which*
    reports the chain owned, and once it is gone those reports are
    orphans. The other order leaves a ledger pointing at files that are
    already gone, and the next round would re-derive "the diagnosis was
    delivered" from a file it can no longer read.

    Only the files the ledger names are deleted — **never** a glob of the
    reports directory: that directory also holds the reports of points
    that are no longer on the chain, and a reset has no business taking
    those with it.

    And only the files that are still **inside the plan directory**:
    the delete re-checks that for itself, so a target that somehow
    escapes the tree is skipped and logged rather than removed.

    A file that cannot be deleted is logged and skipped: one unwritable
    file must not turn the whole reset into a 500.
    """
    chain_path = plan_dir / _ROOT_CAUSE_CHAIN_FILENAME
    cleared: List[str] = []

    chain = _load_root_cause_chain(chain_path)
    vps = chain.get("vps")
    targets: List[str] = []
    if isinstance(vps, dict):
        for vp_id in sorted(vps):
            entry = vps.get(vp_id)
            if not isinstance(entry, dict):
                continue
            relative = _plan_relative_report_path(
                plan_id, entry.get("report_path"),
            )
            if relative is None:
                _server.logger.warning(
                    "[reset] skipping out-of-plan root-cause report_path "
                    "plan=%s vp=%s path=%s",
                    plan_id, vp_id, entry.get("report_path"),
                )
                continue
            if relative not in targets:
                targets.append(relative)

    if chain_path.exists():
        try:
            chain_path.unlink()
            cleared.append(_ROOT_CAUSE_CHAIN_FILENAME)
        except OSError:
            _server.logger.exception("[reset] unlink failed %s", chain_path)

    try:
        plan_root = plan_dir.resolve()
    except (OSError, RuntimeError):
        plan_root = Path(os.path.abspath(plan_dir))

    for relative in targets:
        target = plan_dir / relative
        # The delete re-checks containment itself: one string-prefix
        # check is not enough to keep a removal inside the plan tree.
        if not _is_inside_plan_dir(plan_root, target):
            _server.logger.warning(
                "[reset] skipping root-cause report outside the plan tree "
                "plan=%s path=%s target=%s",
                plan_id, relative, target,
            )
            continue
        # Only *files* are deleted. A ``report_path`` that names a
        # directory is not a report — and the contract says "delete the
        # files the ledger names", not "delete what the ledger points at".
        if not target.exists() or target.is_dir():
            continue
        try:
            target.unlink()
            cleared.append(relative)
        except OSError:
            _server.logger.exception("[reset] unlink failed %s", target)

    return cleared


@router.post("/api/verification/{plan_id}/reset")
def reset_verification(
    plan_id: str,
    req: Optional[_server.ResetVerificationRequest] = None,
):
    """Hard-reset a plan's verification state — direct writes, no transitions.

    2026-09-17::

        "手动重启的时候，不是让状态机自动的从一个点变到另外一个点，而是
         直接去重置这个状态……只要把状态搞定了，把应该要清除掉的东西清除
         掉，它应该是一个比较固定的流程。"

    Why "direct" and not the state machine: a restart is not a workflow
    step, and routing it through ``transition_to`` means every restart
    has to satisfy whatever transition table the current stage happens
    to allow — which is where the drift the user is describing comes
    from. A reset knows exactly what the state should be afterwards, so
    it writes that state.

    What a reset leaves behind (the "fixed procedure"):

    ===========================  ===============================================
    ``_verification_state``      in-memory entry dropped (status, results,
                                 stop_reason, orchestrator, thread — all gone)
    ``plan_verification``        ``pending``, round ← ``restart_at_round-1``,
                                 ``results``/``verdicts``/``runtime_state``/
                                 ``progress_state``/``execution_results``
                                 cleared,
                                 ``executor_state`` cleared EXCEPT the
                                 release ledger it carries (see below),
                                 ``verification_stop_reason`` cleared
    ``plan_routing``             ``current_phase='verification'`` (a phase
                                 ``/start`` accepts), ``current_phase``
                                 mirrored, ``version`` bumped
    ``plan_tasks``               pending ``RP-*`` → ``voided`` (never
                                 deleted: task data may only be voided or
                                 created, never rewritten)

    2026-10-16: the status written here was ``superseded`` and is now
    ``voided``. These repair rows had no work handed to breakdown
    children — their *premise* (the round's verdicts) was thrown away —
    so ``voided`` is the status whose resolver behaviour matches
    ("this will never run"), and ``superseded`` is now reserved for
    "go look at my children". The request field
    (``supersede_repair_tasks``) and the response key
    (``cleared.superseded_repair_tasks``) deliberately keep their old
    names: they are an external API contract with a test pinning them,
    and renaming a response key to match an internal status word is a
    breaking change for no functional gain.
    ``plans/<id>/`` on disk      per-round verification artifacts, when
                                 ``clear_artifacts``; ``verification_plan.json``
                                 only when ``clear_verification_plan``;
                                 the root-cause chain's ledger and the
                                 reports it names only when
                                 ``clear_root_cause_chain``
    ===========================  ===============================================

    2027-01-01: ``max_rounds`` is **re-derived**, not left alone.  The
    budget is a function of the work that is left: it is
    ``max(4, ceil(0.75 × n_unresolved))`` where ``n_unresolved`` is the
    number of verification points that have **not** passed yet.  A plan
    with 33 VPs of which 31 have passed gets a budget of 4 — not another
    25 rounds of work it does not need.  The derivation reads the report
    **before** ``clear_artifacts`` deletes it; when neither the VP list
    nor the report can be read, the plan keeps the budget it already had.

    2026-12-22 (VP-028): the release ledger is NOT cleared either.
    ``executor_state["released_rounds"]`` is the audit trail of the
    round numbers that were handed back — it is read for exactly one
    question ("does a checkpoint name a handed-back round?") and it is
    never cleared and never rewritten.  A reset therefore drops every
    OTHER key of the blob and writes the ledger back verbatim; a row
    that never released a round keeps the NULL it has today.

    Refuses with 409 while a verification round is live: that round
    owns the orchestrator and keeps writing state, so a reset under it
    would be immediately overwritten.

    2026-11-25: "live" is decided by the plan's round LEASE
    (``verification_round.lock``), not by this process's memory.  A
    backend restart empties ``_verification_state``, and a round that is
    still running was invisible to the old guard — the reset answered
    ``cancelled_live_round=true`` while the round kept running.  The
    lease is the durable record, so it is read first:

    * a LIVE lease refuses the reset with 409 — ``force=true`` included,
      because ending a round is ``/stop``'s job and not the reset's;
    * a STALE lease (heartbeat older than three heartbeat intervals,
      holder's pid gone, no live verification child left) is REMOVED
      here, with a WARNING that says it was stale: a dead round's
      leftover lock must not lock the plan out of recovery for good.

    The in-memory guard below still stands for what only this process
    can see; ``force=true`` cancels such an entry (a ghost of a round
    whose process is gone) and then resets.
    """
    plan_dir = _server._plan_dir(plan_id)
    if not plan_dir.exists():
        raise HTTPException(404, {"error": "Plan not found"})

    _archived = _archived_plan_response(plan_dir)
    if _archived is not None:
        return _archived

    # The framework-fix hold gate — a held plan must not be reset either.
    # A reset throws the round's state away and starts over; but this round
    # is waiting for a framework fix, not for a reset.  The gate sits
    # before anything is written, and a guard that cannot read the hold
    # state refuses with 500 rather than letting the reset through.
    _hold_refusal = framework_fix_hold_refusal(plan_id)
    if _hold_refusal is not None:
        return _hold_refusal

    req = req or _server.ResetVerificationRequest()

    # --- live-round guard -------------------------------------------------
    summary: Dict[str, Any] = {
        "plan_id": plan_id,
        "cancelled_live_round": False,
        "cleared": {},
    }

    # 2026-11-25: the ROUND LEASE is read FIRST, because it is the only
    # record that survives a backend restart.  The in-memory guard below
    # sees this process only: after a restart it is empty, and a round
    # that is still running (its own holder process outlived the
    # backend, or another backend holds it) is invisible to it — the
    # 2026-11-25 incident: ``reset`` answered
    # ``cancelled_live_round=true`` while the plan's lease was still
    # beating and its VP child ran for another half hour.
    #
    # A live lease refuses the reset — ``force=true`` included.  Ending a
    # round is ``/stop``'s job; a reset that cancels a round behind the
    # operator's back is the bug this guard exists to close.  A STALE
    # lease (old heartbeat, dead holder, no live VP child) is removed
    # here instead: a dead round's leftover lock must not lock the plan
    # out of recovery for good.
    #
    # A lease of THIS process is not evidence and never refuses: this
    # process knows whether it has a live round (the in-memory guard
    # below), and the moment a round of ours dies its lease file may
    # still be on disk with a fresh heartbeat — the thread that owns it
    # is on its way to its ``finally``.  Refusing there would block the
    # recovery the death sequence opens.
    lease = _round_lease_state(plan_dir)
    if lease["blocking"]:
        raise HTTPException(
            409,
            {
                "error": "Already running",
                "detail": (
                    "A verification round is live for this plan: it holds "
                    "the round lease (verification_round.lock) and its "
                    "heartbeat is fresh, so a reset now would be "
                    "overwritten by that round. Stop it first — /stop is "
                    "the only way to end a round."
                ),
                "lease_holder_pid": lease.get("holder_pid"),
                "lease_heartbeat": lease.get("heartbeat"),
            },
        )
    if lease["stale"]:
        summary["cleared"]["stale_round_lease"] = _clear_stale_round_lease(
            plan_dir, lease,
        )

    live = _server._legacy_round_record(plan_id) or {}
    live_status = str(live.get("verification_status") or "").lower()
    live_thread = live.get("thread")
    thread_alive = bool(live_thread is not None and live_thread.is_alive())
    if (live_status in ("running", "verification_running") or thread_alive):
        if not req.force:
            raise HTTPException(
                409,
                {
                    "error": "Already running",
                    "detail": (
                        "A verification round is live for this plan; it holds "
                        "the orchestrator and keeps writing state, so a reset "
                        "now would be overwritten. Stop it first, or pass "
                        '{"force": true} to cancel the round and reset.'
                    ),
                },
            )
        # Force: ask the round to unwind before we pull the floor out.
        # The cancel marker is checked at every round boundary and by the
        # sub-agent teardown, so this is the same path /stop uses.
        #
        # 2026-11-25: this path can only ever be reached for a round the
        # LEASE does not vouch for — a lease that is live has already
        # refused the reset above, force included.  What is left here is
        # the ghost of a round whose process is gone (a recovered
        # entry), where the cancel marker is all that is left to clear.
        #
        # We deliberately do NOT clear the marker afterwards: the round
        # we just cancelled may still be mid-VP, and clearing it would
        # let that thread sail past its own next boundary check. The next
        # ``/start`` clears it (server.py, the ``verification_cancel.clear``
        # line just before the auto-loop dispatch), so the plan is not
        # left permanently blocked.
        try:
            import verification_cancel
            verification_cancel.request_cancel(plan_id)
        except Exception:  # noqa: BLE001 — best effort; the reset matters more
            _server.logger.exception(
                "[reset] cancel signal failed plan=%s", plan_id,
            )
        summary["cancelled_live_round"] = True

    # --- in-memory --------------------------------------------------------
    dropped = _server._verification_legacy_state.pop(plan_id, None)
    if dropped is not None:
        # The entry may hold an open SQLite connection (the /start path
        # stashes one). Dropping the dict without closing it leaks the
        # handle for the life of the process.
        _conn_to_close = dropped.pop("_state_db_conn", None)
        if _conn_to_close is not None:
            try:
                _conn_to_close.close()
            except sqlite3.OperationalError:
                pass
    summary["cleared"]["in_memory_state"] = dropped is not None

    # --- SQLite (direct writes) ------------------------------------------
    conn = None
    try:
        try:
            conn, routing, verification = _server._open_verification_state()
        except (sqlite3.OperationalError, OSError) as exc:
            raise HTTPException(
                503, {"error": "state_db_unavailable", "detail": str(exc)},
            )

        row = verification.current(plan_id) or {}
        old_max_rounds = int(
            row.get("max_rounds") or _server.DEFAULT_MAX_VERIFICATION_ROUNDS
        )
        # 2027-01-01: the budget is RE-DERIVED from the verification points
        # that have not passed yet — ``max(4, ceil(0.75 × n_unresolved))``.
        # A plan with 33 VPs of which 31 have passed gets a budget of 4, not
        # another 25 rounds of work it does not need.
        #
        # This is computed **here**, before the disk artifacts are cleared
        # below: ``clear_artifacts`` deletes ``verification_report.json``,
        # and the report is where the verdicts live.  Read it after the
        # deletion and every plan looks unresolved.
        derived_budget = verification_round_budget.derived_max_rounds(
            plan_dir, unresolved_only=True,
        )
        # No data (no VP list, no report) → the plan keeps the budget it
        # already had.
        max_rounds = (
            derived_budget if derived_budget is not None else old_max_rounds
        )
        if req.restart_at_round > max_rounds:
            raise HTTPException(
                400,
                {
                    "error": "restart_round_above_cap",
                    "detail": (
                        f"restart_at_round={req.restart_at_round} exceeds the "
                        f"plan's max_rounds={max_rounds} (the budget "
                        f"re-derived from the verification points that have "
                        f"not passed yet)"
                    ),
                    "max_rounds": max_rounds,
                },
            )

        # ``reset_round_counter`` already does the transition-free write of
        # the counter + status + results.  The authoritative row
        # (``plan_verification``) is the only place the verification state
        # lives (architecture decision point 1); the
        # ``plan_routing.verification`` column is not a state source any
        # more (architecture decision point 3) — it holds the frozen
        # baseline, and a reset does not touch it.
        verification.reset_round_counter(
            plan_id,
            round_n=req.restart_at_round - 1,
            max_rounds=max_rounds,
        )

        # The rest of the verdict/runtime columns are not covered by the
        # helper. One direct UPDATE, no transition table involved.
        #
        # 2026-12-22 (VP-028): that write is KEY-SCOPED.  The release
        # ledger (``executor_state["released_rounds"]``) is an audit
        # trail — it is read for exactly one question ("does a
        # checkpoint name a handed-back round?") and it is never cleared
        # and never rewritten.  Nulling the whole column took the trail
        # with it, so the ledger is read, every other runtime key of
        # the blob is dropped, and the ledger is written back verbatim.
        # A row without a ledger still ends up NULL.
        now = datetime.now().isoformat()
        _clear_runtime_state_keeping_release_ledger(conn, plan_id, now)
        with conn:
            # The phase roll.  ``verification`` is the honest
            # "in the verification phase, nothing running" value AND one
            # of the phases the verify ``/start`` CAS admits, so the plan
            # is immediately restartable without another transition.
            #
            # The write goes through the state authority: the route says
            # what it wants the phase to become, the authority decides
            # whether that is allowed and owns the ``version`` counter
            # that the CAS readers snapshot.  The route used to write
            # ``plan_routing.current_phase`` itself, which moved the
            # phase without moving the version and without a line in the
            # audit trail — the authority never knew it had happened.
            #
            # 2026-09-17 (schema v5): the old direct write used to spell
            # the routING-only value ``verification_idle`` and leave
            # ``current_phase`` at ``verification_repairing`` — so a reset
            # plan read as "repairing" to the API and "idle" to the
            # scheduler. One column, one value now.
            #
            # 2026-11-04: the reset must NOT clear the ``verification``
            # column.  That column is not a state source any more
            # (architecture decision point 3) — it holds the frozen
            # baseline and the hash of the document it was frozen from,
            # and a whole-column clear took the baseline with it.  The
            # reset's verdict semantics live in the authoritative
            # ``plan_verification`` row, which ``reset_round_counter``
            # above already rewrote.
        # The phase history (``completed_phases``) is left alone: a reset
        # discards the verdicts, not the record of which phases the plan has
        # been through.
            phase_reset = _reset_routing_phase_to_verification(conn, plan_id)
        summary["cleared"]["verification_row"] = True
        # Whether the phase really moved.  It is reported separately from
        # ``verification_row`` (the verification row was cleared either
        # way) because a refused roll leaves the plan in the phase it was
        # in — a caller that only sees ``verification_row`` would believe
        # a plan is back at ``verification`` while it is still stuck.
        summary["cleared"]["verification_phase_reset"] = phase_reset
        summary["max_rounds"] = max_rounds
        summary["restart_at_round"] = req.restart_at_round

        # 2027-01-01: the re-derived budget has to reach the mirrors that
        # answer "how many rounds does this plan have".  The authoritative
        # row was already rewritten above; the plan-state mirror is what the
        # card builder and the status fallback read.
        #
        # The in-memory record is usually gone by now — this route drops
        # the legacy entry on purpose (a hard reset throws the round's
        # in-memory state away) — so the write is conditional, exactly like
        # in ``reset_rounds``: a plan that still has an entry gets the new
        # budget, a plan that does not is read from the row / plan-state.
        v_state = _server._legacy_round_record(plan_id)
        if v_state is not None:
            v_state["verification_max_rounds"] = max_rounds
        try:
            _server.PlanState(plan_dir).set_verification_max_rounds(max_rounds)
        except Exception:  # noqa: BLE001 — the row is the authority
            _server.logger.exception(
                "[reset] the plan-state mirror of the budget could not be "
                "written plan=%s", plan_id,
            )

        # --- pending repair tasks ----------------------------------------
        # Local name kept aligned with the response key below (which is
        # part of the pinned API surface) even though the status written
        # is now ``voided``.
        superseded: List[str] = []
        if req.supersede_repair_tasks:
            pending = _server._get_pending_repair_tasks(plan_id)
            if pending:
                ids = [t.get("id") for t in pending if t.get("id")]
                with conn:
                    conn.executemany(
                        "UPDATE plan_tasks SET status = 'voided', "
                        "failure_reason = ?, updated_at = ? "
                        "WHERE plan_id = ? AND task_id = ?",
                        [
                            (
                                "[reset] voided by verification reset — "
                                "generated from verdicts that were discarded",
                                now,
                                plan_id,
                                tid,
                            )
                            for tid in ids
                        ],
                    )
                superseded = ids
        summary["cleared"]["superseded_repair_tasks"] = superseded
    finally:
        if conn is not None:
            try:
                conn.close()
            except sqlite3.OperationalError:
                pass

    # 2026-10-16 (schema v6): the ``current_phase`` mirror that used to
    # live here is GONE — and its ``except`` clause with it.  That block
    # wrote ``plan_execution.current_phase='verification'`` on a SEPARATE
    # connection after the routing UPDATE above had already committed, and
    # swallowed any failure into a ``cleared.current_phase_mirror: false``
    # response key that nothing has ever read.  So the failure mode was
    # invisible in both directions: the response said "fine" to a caller
    # that never checked the key, and the mirror silently kept a stale
    # phase.  There is no second column left to disagree with.

    # --- disk artifacts ---------------------------------------------------
    removed: List[str] = []
    if req.clear_artifacts:
        # NOTE: ``verification_plan.json`` is deliberately absent. Its VP
        # ids are positional, so regenerating recycles them onto different
        # verification points and every VP-id-keyed artefact across the
        # batch boundary gets re-attributed. It is gated by its own flag
        # below — do not re-add it here.
        #
        # 2026-11-27: the loop-tracking file is read **before** it is
        # deleted, because two of its keys are safety counts and not
        # part of the verdict set:
        #
        #   * ``unjudged_streak`` — how many rounds in a row the chain
        #     could not be judged at all;
        #   * ``terminal_auto_streak`` — how many times the clock has
        #     been asked what happens to this plan at the terminal
        #     branch.
        #
        # Both are *how many times the machine has already answered for
        # this plan*.  A reset discards the verdicts (which points
        # failed, how often the same failure repeated) — that is what a
        # reset is for, and ``previous_failed_keys`` /
        # ``same_failure_counts`` still go with it, because inheriting
        # them would stop the very next round on a comparison against a
        # plan generation that no longer exists.  But a reset does not
        # un-ask the questions the machine already answered on the
        # plan's behalf: a plan that was answered by the clock twice
        # must not get two more free answers because somebody pressed
        # "rerun this round".  The counts are therefore written back
        # into the same file (atomically) after the deletion.
        safety_counts = _read_safety_counts(plan_dir)
        for rel in (
            "verification_report.json",
            "verification_execution_results.json",
            "verification_repair_tasks.json",
            # 2026-09-19: the cross-round same-failure tracking
            # (``previous_failed_ids`` + the repeat counter). It is what
            # makes the loop stop early, and it must NOT survive a reset:
            # the whole point of a reset is to discard the verdict set
            # being counted, so inheriting it would stop the very next
            # round on a comparison against a plan generation that no
            # longer exists.
            #
            # 2026-11-27: the two SAFETY counts in the same file do
            # survive it — see the note above.  The file is deleted and
            # written back with nothing but the counts in it.
            "verification_loop_tracking.json",
        ):
            target = plan_dir / rel
            if target.exists():
                try:
                    target.unlink()
                    removed.append(rel)
                except OSError:
                    _server.logger.exception("[reset] unlink failed %s", target)
        _write_safety_counts(plan_dir, safety_counts)
        for sub, pattern in (
            ("logs", "verification_*"),
            ("screenshots", "verification_*"),
        ):
            directory = plan_dir / sub
            if not directory.is_dir():
                continue
            for target in sorted(directory.glob(pattern)):
                if target.is_file():
                    try:
                        target.unlink()
                        removed.append(f"{sub}/{target.name}")
                    except OSError:
                        _server.logger.exception("[reset] unlink failed %s", target)

    # Gated on its own flag rather than ``clear_artifacts``: regenerating
    # the VP list is a different decision from discarding the round's
    # outputs, and it is the one that recycles VP ids. Default off.
    if req.clear_verification_plan:
        target = plan_dir / MACHINE_PLAN_FILENAME
        if target.exists():
            try:
                target.unlink()
                removed.append(MACHINE_PLAN_FILENAME)
            except OSError:
                _server.logger.exception("[reset] unlink failed %s", target)

    # Gated on its own flag, like ``clear_verification_plan``: the chain
    # is the plan's own history of where each point's root cause stood,
    # and clearing it is a decision — not a side effect of a reset. The
    # key is always present so a caller can read it without guarding for
    # its absence.
    chain_cleared: List[str] = []
    if req.clear_root_cause_chain:
        chain_cleared = _clear_root_cause_chain(plan_id, plan_dir)
    summary["cleared"]["root_cause_chain"] = chain_cleared

    summary["cleared"]["disk_artifacts"] = removed

    # 2026-09-18 C3: a reset ends the current cycle, so the services it
    # started are reaped here rather than left holding their ports for
    # the operator's next ``/start``. The ledger itself is *not* in the
    # ``clear_artifacts`` list on purpose — it is the input to this
    # reap, so deleting it first would strand the processes it records.
    _server._reap_managed_services(plan_id, plan_dir, "verification_reset")

    _server.logger.warning(
        "[reset] plan=%s hard-reset to verification, restart at round %d "
        "(artifacts removed=%d, superseded tasks=%d, force=%s, "
        "budget %d -> %d)",
        plan_id, req.restart_at_round, len(removed), len(superseded), req.force,
        old_max_rounds, max_rounds,
    )
    return summary


@router.post("/api/verification/{plan_id}/reset_rounds")
def reset_rounds(plan_id: str, req: _server.ResetRoundsRequest):
    """Operator escape hatch — give the plan another batch of rounds.

    Name (2026-09-16)
    -----------------
    Renamed from ``reset_max_rounds`` because it did not touch
    ``max_rounds``: it resets the round **counter**. See
    :class:`ResetRoundsRequest`.  (2027-01-01: the budget IS re-derived
    here now — but it is re-derived from the plan's own verification
    points, not set by the caller; the name still says what the
    operator asks for.)

    Semantics (2026-09-14 — inverted from the original)
    -----------------------------------------------------------------
    * 2027-01-01: the plan's ``max_rounds`` is **re-derived**, not
      immutable.  The budget is a function of the work that is left:
      ``max(4, ceil(0.75 × n_unresolved))``, where ``n_unresolved`` is
      the number of verification points that have **not** passed yet.  A
      plan with 33 VPs of which 31 have passed gets a budget of 4 — not
      another 25 rounds of work it does not need.  It used to be frozen
      for the life of the plan, and raising it was refused (the
      2026-08-25 incident: an operator lifted the cap and the counter
      together and round 6 ran for 47 minutes).
    * The request's ``new_max_rounds`` field is still **immutable**: it
      is accepted only when it equals the plan's current budget, and any
      other value is refused with 400 ``max_rounds_immutable``.  The
      budget moves on its own (from the verification points), not by
      request.
    * What this endpoint DOES is reset the round **counter** — the thing
      the ``/start`` ceiling check compares against the cap. With user
      authorization the operator can hand the plan a fresh batch so the
      auto-loop iterates up to the (re-derived) budget more times.

    Body::

        {}                       # restart at round 1 (default; full batch)
        {"reset_round_to": 1}    # next /start iterates rounds 1, 2, 3
        {"reset_round_to": 3}    # next /start runs round 3 only (1 left)

    ``reset_round_to`` is the round number the iteration **restarts at**
    (1-based, the same numbering the card shows): after the cap is hit,
    the counter resets to 1 and the next ``/start`` iterates from there.
    It is stored internally as completed-rounds =
    ``value - 1`` so ``/start`` begins exactly at that round, and it may
    not exceed the plan's budget (there is no round 4 of a 3-round
    budget).

    Side effects: the counter is written to ``plan_verification.round``
    (verdicts / runtime state survive — a reset is about budget, not
    about wiping progress), the row is left ``pending`` with no stop
    reason, the budget is re-derived and written alongside the counter,
    and the in-memory state is re-synced so the next ``/start``
    is admitted instead of 409-ing on a stale "already running" flag.

    Terminal-plan guard (2026-12-24): a plan whose phase is ``completed``
    or ``archived`` is refused with ``409 {"error": "plan_completed"}``
    unless the body sends ``reopen_completed=true`` (which logs a warning
    naming the plan, endpoint and phase).  A ``failed`` phase is NOT
    blocked — this endpoint remains the escape hatch for failed plans.

    Operator-only by convention (matches ``/start`` and ``/stop`` — no
    extra auth gate). Returns
    ``{"plan_id", "round" (stored counter), "restart_at_round",
    "rounds_remaining", "max_rounds", "new_max_rounds"}``.
    """
    plan_dir = _server._plan_dir(plan_id)
    if not plan_dir.exists():
        raise HTTPException(404, {"error": "Plan not found"})

    if req is None:
        raise HTTPException(
            400,
            {"error": "missing_body",
             "detail": "send {} (defaults) or {\"reset_round_to\": <int>"},
        )

    # 2026-12-24 (the terminal-state incident): a reset is the first half
    # of a resurrection — rewind the counter, then /start runs a fresh
    # round against a plan that is already done.  Refuse a closed plan
    # (``completed`` / ``archived``) by default with 409
    # ``plan_completed``; ``reopen_completed=true`` is the explicit opt-in
    # (logged).  A ``failed`` phase is untouched by this gate: reset is
    # the operator escape hatch for a failed plan.
    _reopen_refusal = _closed_plan_reopen_gate(
        plan_id,
        plan_dir,
        reopen_completed=bool(getattr(req, "reopen_completed", False)),
        endpoint="POST /api/verification/{plan_id}/reset_rounds",
    )
    if _reopen_refusal is not None:
        return _reopen_refusal

    # 2026-08-25: hard cap — refuse new_max_rounds above the
    # plan's *original* cap. We read the current value out of the
    # SQLite state-machine row (the canonical source of truth post
    # the refactor) before applying the change so an operator can't
    # escalate past the plan's setup cap by repeatedly calling this
    # endpoint. If the row has no max_rounds yet, fall back to the
    # plan_state.json value.
    #
    # The cap read and the actual update share a single
    # ``_open_verification_state`` connection — closing it between
    # the two calls would invalidate the ``VerificationRepository``
    # bound to it (it holds a reference to the closed connection
    # and the next call raises ``Cannot operate on a closed
    # database.``).
    try:
        conn, _routing, verification = _server._open_verification_state()
    except (sqlite3.OperationalError, OSError) as exc:
        raise HTTPException(404, {"error": "Plan not found", "detail": str(exc)})

    try:
        original_max_rounds: int
        try:
            existing_row = verification.summary(plan_id) or {}
            existing = existing_row.get("max_rounds")
            if isinstance(existing, int) and existing > 0:
                original_max_rounds = existing
            else:
                # Fall back to plan_state.json (legacy source).
                try:
                    ps_fb = _server.PlanState(plan_dir)
                    original_max_rounds = int(
                        ps_fb.get_state().get("verification", {}).get(
                            "max_rounds", _server.DEFAULT_MAX_VERIFICATION_ROUNDS,
                        ) or _server.DEFAULT_MAX_VERIFICATION_ROUNDS
                    )
                except Exception:
                    original_max_rounds = _server.DEFAULT_MAX_VERIFICATION_ROUNDS
        except Exception:
            original_max_rounds = _server.DEFAULT_MAX_VERIFICATION_ROUNDS

        # --- 2026-09-14: the caller's ``new_max_rounds`` is immutable;
        # the COUNTER is what we reset.  The budget itself is re-derived
        # below (2027-01-01) — but it is re-derived from the plan's own
        # verification points, never from the request.
        if (
            req.new_max_rounds is not None
            and req.new_max_rounds != original_max_rounds
        ):
            raise HTTPException(
                400,
                {
                    "error": "max_rounds_immutable",
                    "detail": (
                        f"max_rounds is the plan's budget and cannot be "
                        f"changed by request (requested {req.new_max_rounds}, "
                        f"plan's is {original_max_rounds}). This endpoint "
                        f"resets the round COUNTER instead — send "
                        f"{{\"reset_round_to\": 1}} for a fresh batch of "
                        f"rounds."
                    ),
                    "max_rounds": original_max_rounds,
                },
            )

        # 2027-01-01: the budget is re-derived from the verification points
        # that have **not** passed yet — ``max(4, ceil(0.75 × n_unresolved))``.
        # A plan with 33 VPs of which 31 have passed gets a budget of 4, not
        # another 25 rounds of work it does not need.
        #
        # No data (no VP list, no report) → the plan keeps the budget it
        # already had.
        derived_budget = verification_round_budget.derived_max_rounds(
            plan_dir, unresolved_only=True,
        )
        new_budget = (
            derived_budget if derived_budget is not None else original_max_rounds
        )

        # 2026-09-15: ``reset_round_to`` is the
        # 1-based round number the iteration RESTARTS at (a reset to 1 →
        # rounds 1..max run). The store keeps completed-rounds, so a
        # restart at round N is stored as N-1 and /start's
        # ``next_round = counter + 1`` lands on N exactly.
        restart_at_round = (
            req.reset_round_to if req.reset_round_to is not None else 1
        )
        if restart_at_round > new_budget:
            raise HTTPException(
                400,
                {
                    "error": "reset_round_to_exceeds_cap",
                    "detail": (
                        f"cannot restart at round {restart_at_round}: the "
                        f"plan's budget is {new_budget} rounds (re-derived "
                        f"from the verification points that have not passed "
                        f"yet). Send "
                        f"{{\"reset_round_to\": {new_budget}}} to "
                        f"use the last round of the budget."
                    ),
                    "max_rounds": new_budget,
                },
            )
        round_target = max(0, restart_at_round - 1)
        # Reset the counter (and write the re-derived budget alongside it)
        # and leave the row ``pending``: nothing runs until ``/start``
        # admits the next round.
        try:
            verification.reset_round_counter(
                plan_id, round_n=round_target, max_rounds=new_budget,
            )
        except AttributeError:
            # Older repository (pre-2026-09-14): fall back to the two
            # steps the new method wraps.
            verification.init_round(
                plan_id, round_n=round_target, max_rounds=new_budget,
            )

        # Re-sync the in-memory view: without this the next ``/start`` is
        # rejected by the "already running" guard (a recovered entry can
        # carry ``verification_status='running'``) and the dashboard keeps
        # showing the previous round's stop reason.
        v_state = _server._legacy_round_record(plan_id)
        if v_state is not None:
            v_state["verification_round"] = round_target
            v_state["verification_max_rounds"] = new_budget
            v_state["verification_status"] = "pending"
            v_state["stop_reason"] = None
            v_state["updated_at"] = datetime.now().isoformat()
        # The plan-state mirror keeps its own copy for the card builder.
        try:
            _server.PlanState(plan_dir).set_verification_max_rounds(
                new_budget
            )
        except Exception:
            pass
    finally:
        try:
            conn.close()
        except Exception:
            pass
    _server.logger.info(
        "[reset_round_counter] plan=%s restart at round %d (stored counter %d; "
        "budget %d -> %d)",
        plan_id, restart_at_round, round_target,
        original_max_rounds, new_budget,
    )
    return {
        "plan_id": plan_id,
        # Stored completed-rounds counter (what /start reads).
        "round": round_target,
        # 1-based round number the next /start begins iterating at —
        # the operator-facing number ("重置回 N").
        "restart_at_round": restart_at_round,
        "rounds_remaining": new_budget - round_target,
        "max_rounds": new_budget,
        # Backward-compat field: older callers read this key. It is the
        # plan's budget — the one this reset just installed.
        "new_max_rounds": new_budget,
    }


#: ``recent_n`` 的上限：未收敛清单是给人看的清单 —— 超过 100 条没人看，
#: 而它会实实在在地把响应体撑大。这是这条端点唯一的容量约束。
MAX_RECENT_N = 100


@router.get("/api/verification/convergence-summary")
def convergence_summary(window_days: int = 30, recent_n: int = 10):
    """回答运维唯一关心的那个问题：「现在收敛率多少？」

    取数与口径是分开的：这里只从 ``plan_verification`` 读出四列
    （``plan_id`` / ``verification_status`` / ``verification_stop_reason`` /
    ``updated_at``），分类与汇总交给 :func:`summarize`。判定表只有一份，
    两份口径早晚会漂。

    **只读**：这条端点不写 ``plan_verification``、不触发执行、不调用 LLM。
    它是「读现在」，不是「做点什么」—— 一旦它顺手刷新了 ``updated_at``，
    下一次再量的时候窗口的起点就被自己挪走了，数字会随「看」的次数而变。

    路由的位置：``backend/server.py`` 在文件末尾挂了 frontend 的 catch-all
    （``@app.get("/{path:path}")``），而路由匹配是**先注册先得**。本端点属于
    ``routes.verification`` 路由器，而那个路由器被 include 在 catch-all
    之前 —— 所以它轮得到自己。它同时注册在本路由器里那些带 ``{plan_id}``
    的路由之前，是多一道保险：将来若有人加一条 ``GET /api/verification/{id}``，
    这条字面量路径仍然是先匹配的那个。

    参数
    ----
    ``window_days``
        统计窗口（天），默认 30。``<= 0`` → 400：0 天或负数天的窗口回答不了
        「这段时间里收敛了几个」；与其给一个看起来像答案的数字，不如说清楚
        这个参数不成立。
    ``recent_n``
        未收敛清单最多保留多少条，默认 10，上限 100。超上限 → 400。

    返回
    ----
    :func:`summarize` 的整个 dict，外加回显的 ``window_days`` ——
    「rate 是 0.5」得说清楚是「这 30 天里的 0.5」。
    """
    if window_days <= 0:
        raise HTTPException(400, {
            "error": "invalid_window_days",
            "detail": (
                "window_days must be a positive number of days, "
                f"got {window_days}."
            ),
        })
    if recent_n > MAX_RECENT_N:
        raise HTTPException(400, {
            "error": "invalid_recent_n",
            "detail": f"recent_n must be <= {MAX_RECENT_N}, got {recent_n}.",
        })

    conn, _routing, _verification = _open_verification_state()
    try:
        raw_rows = conn.execute(
            "SELECT plan_id, verification_status, verification_stop_reason, "
            "updated_at FROM plan_verification"
        ).fetchall()
    finally:
        try:
            conn.close()
        except Exception:
            pass

    rows: List[Dict[str, Any]] = [
        {
            "plan_id": r[0],
            "verification_status": r[1],
            "verification_stop_reason": r[2],
            "updated_at": r[3],
        }
        for r in raw_rows
    ]

    summary = summarize(rows, window_days=window_days, recent_n=recent_n)
    summary["window_days"] = window_days
    return summary


@router.get("/api/verification/{plan_id}/status")
def get_verification_status(plan_id: str):
    """Return verification status sourced from the SQLite state machine."""
    # A plan that is stopping gets the stopping half of the answer on
    # top of it — the status says ``stopping``, the scope says which
    # work is shutting down, the previous phase says where it came from
    # and the survivors say what was still running.  A plan that is not
    # stopping keeps the answer it always published.
    #
    # The docstring above is the route's published description, and the
    # OpenAPI baseline is frozen: the explanation lives here so the
    # description stays byte-identical.
    plan_dir = _server._plan_dir(plan_id)
    if not plan_dir.exists():
        raise HTTPException(404, {"error": "Plan not found", "detail": "The requested plan does not exist."})
    try:
        return _stopping_status_answer(
            plan_id, _verification_status_from_db(plan_id),
        )
    except HTTPException:
        raise
    except (sqlite3.OperationalError, OSError) as exc:
        raise HTTPException(404, {"error": "Plan not found", "detail": str(exc)})


#: The suffix a rotated copy of a round log carries: ``<name>.1`` … ``<name>.N``.
#: The highest number holds the oldest lines.
_ROTATED_LOG_SUFFIX = re.compile(r"\.(\d+)$")


def _rotated_copy_index(path: Path) -> Optional[int]:
    """The copy number of a rotated log file, or ``None`` if it is not one.

    ``None`` for every file that is not a rotated copy: the round log's
    own name ends in ``.log``, and a file that merely looks like one
    (``…log.bak``) holds no entries of this log.
    """
    match = _ROTATED_LOG_SUFFIX.search(path.name)
    return int(match.group(1)) if match else None


def _log_mtime(path: Path) -> float:
    """The modification time of a log file, or ``0.0`` when it cannot be read.

    A log is rotated aside while the plan runs, so a file that was there
    a moment ago may be gone by the time it is read.  A reader that
    raised on that would take the progress endpoint down with it, and
    the file it lost is a file the plan has already moved on from.
    """
    try:
        return path.stat().st_mtime
    except OSError:
        return 0.0


def _log_family_candidates(base: Path) -> List[Path]:
    """The files one round log's entries live in, oldest copy first.

    The writer's rotation depth is the reader's depth
    (:func:`bounded_log.rotated_log_paths`), and a copy that is still
    on disk beyond that depth is included too — a copy that is there
    holds entries, and a reader that cannot reach it loses them.

    The order is chronological: the highest copy number holds the
    oldest lines and the live file holds the newest, so a reader that
    walks the candidates in order walks the entries in that order too.
    A candidate that is not there is left out — most plans never
    rotate, so most of the copies a reader looks for do not exist.
    """
    copies: Dict[int, Path] = {}
    for candidate in rotated_log_paths(base):
        index = _rotated_copy_index(candidate)
        if index is not None and candidate.is_file():
            copies[index] = candidate
    for candidate in base.parent.glob(f"{base.name}.*"):
        index = _rotated_copy_index(candidate)
        if index is not None and candidate.is_file():
            copies[index] = candidate

    family = [copies[index] for index in sorted(copies, reverse=True)]
    if base.is_file():
        family.append(base)
    return family


def _round_log_families(logs_dir: Path) -> List[List[Path]]:
    """Every round log's file family: the rotated copies, oldest first,
    then the live file.

    The verification round log is bounded and rotates (see
    :mod:`bounded_log`): the live file keeps the newest lines and
    everything before it lives in ``<name>.1`` … ``<name>.N``.  A
    reader that reads only the live file loses the entries a rotation
    moved aside — and what a rotation moves aside is the *old* half of
    the log: the ``vp_start`` of a VP that is still running.

    A family is rebuilt from its copies when the live file is gone (the
    per-round cleanup archives it): the copy's name carries the live
    file's name, so ``verification_1_x.log.1`` rebuilds
    ``verification_1_x.log``.  This mirrors
    ``verification_persistence.VerificationPersistenceManager._log_bases``.
    """
    bases: List[Path] = []
    seen = set()
    for path in sorted(logs_dir.glob("verification_*.log")):
        if path.is_file() and path not in seen:
            seen.add(path)
            bases.append(path)

    for copy_path in sorted(logs_dir.glob("verification_*.log.*")):
        if not copy_path.is_file():
            continue
        if _rotated_copy_index(copy_path) is None:
            continue
        base = copy_path.with_name(copy_path.name[: copy_path.name.rindex(".")])
        if base not in seen:
            seen.add(base)
            bases.append(base)

    families = [_log_family_candidates(base) for base in bases]
    # A family whose files all vanished between the two loops is empty,
    # and an empty family has no newest member to compare.
    return [family for family in families if family]


def _read_latest_vp_start(plan_dir: Path, vp_id: str) -> Optional[str]:
    """Scan the round log files for the most recent ``vp_start`` event
    whose ``verification_point_id`` matches ``vp_id``.

    Returns the ``timestamp`` field of that event (``"YYYY-MM-DDTHH:MM:SS.fff"``)
    or ``None`` if no matching event is found. Used to populate
    ``current_vp.started_at`` on the progress endpoint without
    re-parsing the full JSON state file.

    The log files are JSON-lines at
    ``plans/{id}/logs/verification_{round}_{timestamp}.log``; the
    file with the largest round number contains the most recent
    run, so we sort by round (numeric) and return the first match
    we find. Round 0 is treated as a real round.

    The round log rotates (see :mod:`bounded_log`), so the entries of
    one round live in a *family* of files: the rotated copies
    ``<name>.1`` … ``<name>.N`` and the live file.  All of them are
    scanned — a rotation moves the *old* entries out of the live file,
    and the entry this reader is looking for (the ``vp_start`` of a VP
    that is still running) is exactly one of those.
    """
    logs_dir = plan_dir / "logs"
    if not logs_dir.exists():
        return None

    log_files = [
        candidate
        for family in _round_log_families(logs_dir)
        for candidate in family
    ]
    if not log_files:
        return None

    # Sort by file mtime DESCENDING so the most-recently-written log is
    # scanned first and the first match returned IS the latest run.
    # 2026-09-07 fix (twice): the original ascending round sort returned
    # the OLDEST round's vp_start (e.g. yesterday's), which is what the
    # Feishu card rendered as "current VP started at" — making an
    # actively-running VP look hours old. A descending round sort is
    # still wrong because the round counter RESETS on restart (an old
    # round-3 file from yesterday outranks a fresh round-2 file from
    # today). mtime is the only monotonic signal: the in-flight round's
    # log is being actively appended, so it always sorts first.
    # (The sibling ``_read_all_vp_starts`` scans every file and lets
    # the LAST write win keyed by round — that one also needs the same
    # treatment, see its comment.)
    log_files.sort(key=_log_mtime, reverse=True)

    for log_file in log_files:
        try:
            with open(log_file, "r", encoding="utf-8") as f:
                for line in f:
                    line = line.strip()
                    if not line:
                        continue
                    try:
                        entry = json.loads(line)
                    except json.JSONDecodeError:
                        continue
                    if not isinstance(entry, dict):
                        continue
                    # See _read_all_vp_starts — log entries use
                    # ``event_type`` (verification_persistence.py:88),
                    # not ``event``. Same 2026-08-25 audit fix.
                    if entry.get("event_type") == "vp_start" and entry.get("verification_point_id") == vp_id:
                        ts = entry.get("timestamp")
                        if isinstance(ts, str):
                            return ts
        except OSError:
            continue
    return None


#: The cached ``vp_start`` scans, by the plan's directory.
#:
#: The value is the fingerprint of the log files the scan read and the
#: answer it gave.  The logs are append-only, so a fingerprint that has
#: not moved means the answer has not moved either.
_VP_STARTS_CACHE: Dict[str, Tuple[Tuple[Any, ...], Dict[str, str]]] = {}

#: The lock that guards the cache's bookkeeping.  It is held for the
#: bookkeeping only — never while the logs are being scanned.
_VP_STARTS_LOCK = threading.Lock()


def _read_all_vp_starts(plan_dir: Path) -> Dict[str, str]:
    """Return ``{vp_id: latest_started_at_iso}`` for every VP with a
    ``vp_start`` event in the verification round logs.

    Mirrors :func:`_read_latest_vp_start` but scans all VPs in a single
    log pass (and the innermost loop returns on the first match, so the
    same per-file cost stays bounded). Used by
    :func:`_build_verification_progress` to derive the
    per-VP ``running`` status without changing the executor's
    single-``current_vp`` persistence shape — the executor only
    remembers the "primary" current VP via a semaphore-bounded
    scheduler, but the logs already record every parallel ``vp_start``
    so the dashboard can display all in-flight VPs at once.

    The round log rotates (see :mod:`bounded_log`), so the entries of
    one round live in a *family* of files: the rotated copies
    ``<name>.1`` … ``<name>.N`` and the live file.  All of them are
    scanned — a rotation moves the *old* entries out of the live file,
    and a ``vp_start`` that was rotated out is still a ``vp_start``.

    The scan is **cached** against the log files themselves: the answer
    is a function of the files, and the files are append-only.  The
    fingerprint is every log file's name, size and modification time, so
    a log that grew, a log that was rotated and a log that was added are
    all noticed — and a scan that is repeated for a log that has not
    changed is not repeated.
    """
    logs_dir = plan_dir / "logs"
    if not logs_dir.exists():
        return {}

    log_files = [
        candidate
        for family in _round_log_families(logs_dir)
        for candidate in family
    ]
    if not log_files:
        return {}

    # Sort by file mtime ASCENDING so older logs are scanned first and
    # the LATEST file's vp_start wins the overwrite. 2026-09-07 fix:
    # the round-number key is NOT monotonic — the round counter resets
    # on verification restart, so yesterday's round-3 file outranked
    # today's round-2 file and supplied stale timestamps (same root
    # cause as the _read_latest_vp_start fix).
    log_files.sort(key=_log_mtime)

    fingerprint = _vp_starts_fingerprint(log_files)
    cache_key = str(plan_dir)
    with _VP_STARTS_LOCK:
        entry = _VP_STARTS_CACHE.get(cache_key)
        if entry is not None and entry[0] == fingerprint:
            return dict(entry[1])

    starts: Dict[str, str] = {}
    for log_file in log_files:
        try:
            with open(log_file, "r", encoding="utf-8") as f:
                for line in f:
                    line = line.strip()
                    if not line:
                        continue
                    try:
                        entry = json.loads(line)
                    except json.JSONDecodeError:
                        continue
                    if not isinstance(entry, dict):
                        continue
                    # Audit 2026-08-25: log entries use ``event_type``,
                    # not ``event`` (see verification_persistence.py
                    # line 88). The old ``event`` key never matched
                    # anything in production logs, so ``running_vp_ids``
                    # was always empty and the operator never saw a
                    # non-zero ``in_progress`` count in the card even
                    # while VPs were actively running.
                    if entry.get("event_type") != "vp_start":
                        continue
                    vp_id = entry.get("verification_point_id")
                    ts = entry.get("timestamp")
                    if isinstance(vp_id, str) and isinstance(ts, str):
                        # Logs are processed round-ascending so the
                        # LATEST ``vp_start`` wins — overwrites any
                        # older entry from an earlier round.
                        starts[vp_id] = ts
        except OSError:
            continue

    with _VP_STARTS_LOCK:
        _VP_STARTS_CACHE[cache_key] = (fingerprint, dict(starts))
    return starts


def _vp_starts_fingerprint(log_files: List[Any]) -> Tuple[Any, ...]:
    """The fingerprint of the round logs the scan reads.

    Every file's name, size and modification time: a log that grew, a
    log that was rotated away and a log that was added are all noticed.
    """
    marks: List[Any] = []
    for log_file in log_files:
        try:
            status = os.stat(log_file)
        except OSError:
            marks.append((str(log_file), 0, 0))
            continue
        marks.append((str(log_file), status.st_size, status.st_mtime_ns))
    return tuple(marks)


#: The placeholder the round log writes for an event that belongs to the
#: **round** rather than to one verification point.  The judgment
#: heartbeat is one of them: the judgment walks the round's verdicts, so
#: the event it writes names the round, not a point.
ROUND_LEVEL_VP_ID = "-"


def _verification_point_id(value: Any) -> Optional[str]:
    """The event's verification-point id — ``None`` when it names none.

    The round log writes ``"-"`` for the events that belong to the round
    itself (:data:`ROUND_LEVEL_VP_ID`).  ``"-"`` is **not** a verification
    point's id, and a label that says ``[-]`` names a point that does not
    exist: the operator reads it as ``VP-`` and goes looking for a
    verification point the plan has never had.

    So the placeholder is read as "no point" — and the activity says
    only what it can stand behind: 「⚖️ 正在复核验证结论」.
    """
    if not isinstance(value, str):
        return None
    text = value.strip()
    if not text or text == ROUND_LEVEL_VP_ID:
        return None
    return text


#: The merge-audit events that CLOSE an audit.  One of them after a
#: ``merge_audit_started`` means the audit is over — whatever the next
#: merge does, and the next merge lights the row again.
_MERGE_AUDIT_CLOSING_EVENTS = (
    "merge_audit_passed",
    "merge_audit_failed",
    "merge_audit_unavailable",
    "merge_audit_clean",
)


def _scan_latest_round_state(
    plan_dir: Path,
    since_ts: Optional[float] = None,
) -> Tuple[
    Dict[str, Dict[str, str]], Dict[str, Any], Dict[str, Any],
    Optional[Dict[str, Any]],
]:
    """One pass over the NEWEST round log →
    ``(vp_activity, judgment, last_vp_event, stage)``.

    ``vp_activity`` is ``{vp_id: {"start": iso|"", "complete": iso|""}}``.
    ``judgment`` is the most recent ``judgment_heartbeat``
    (``{"stage", "vp_id", "ts"}``), or ``{}`` if there was none.
    ``last_vp_event`` is the most recent ``vp_start`` / ``vp_complete``
    (``{"event_type", "vp_id", "ts"}``), or ``{}``.
    ``stage`` is the pre-flight step the round is in right now, or
    ``None``; :func:`_verification_round_activity` says what the stage
    is used for.

    All four come from the same file in the same pass on purpose. The
    VP lifecycle and the judgment phase are two views of one timeline; a
    reader that returns them separately has to re-parse the file for the
    second, and this runs on ``/api/verification/{id}/progress``, which
    the notifier polls continuously while a round is live. Round logs
    reach tens of megabytes on a long run, so the second pass is not
    free. The caller also needs ``last_vp_event`` to decide which of the
    two is genuinely the most recent thing that happened — that
    comparison cannot be made from either half alone.

    One round is not one file.  The round log rotates (see
    :mod:`bounded_log`): the live file keeps the newest lines and the
    rotated copies ``<name>.1`` … ``<name>.N`` hold the ones before
    them.  A ``vp_start`` is written early and its ``vp_complete``
    late, so a rotation can land exactly between the two — and a reader
    that reads one file sees half a VP, which is a VP that started and
    never finished, which is a VP that is running.  So the whole family
    of the newest round is read, oldest copy first, and only that
    round's family: the earlier rounds' entries are not the current
    ones.

    ``since_ts`` (2026-12-30) is the round's own start, and it is
    OPTIONAL on purpose: the watchdog asks "which VPs are in flight in
    THIS round", and it may only be answered from a log file this round
    wrote — the plan directory still holds the previous round's logs, and
    a ``vp_start`` the previous round never completed reads as "a VP is
    running" long after that round ended.  When ``since_ts`` is given
    and the newest log family on disk was written BEFORE it, this round
    has written no round log yet: there is nothing to report, and an
    empty activity is the honest answer.

    Every other caller passes nothing, and their behaviour is unchanged
    byte for byte: the progress endpoint and the cards keep reading the
    newest family on disk, which is the right answer for a reader that
    asks "what is the newest thing this plan wrote".
    """
    logs_dir = plan_dir / "logs"
    if not logs_dir.exists():
        return {}, {}, {}, None
    families = _round_log_families(logs_dir)
    if not families:
        return {}, {}, {}, None
    # The newest round is the family whose newest file was written last:
    # the round counter is not monotonic (it resets on restart), so the
    # modification time is what says which round is the current one.
    family = max(families, key=lambda members: max(_log_mtime(m) for m in members))
    if since_ts is not None and max(_log_mtime(m) for m in family) < since_ts:
        # The newest log on disk belongs to an EARLIER round: this round
        # has not written a round log yet, so it has no VP activity to
        # report.  Reading the older family's unpaired ``vp_start``
        # entries here is what made the watchdog kill a plan that had
        # only just begun (production, 2026-12-30 12:09: eight VPs from
        # the previous round were reported as "in flight" and killed).
        return {}, {}, {}, None
    activity: Dict[str, Dict[str, str]] = {}
    judgment: Dict[str, Any] = {}
    last_vp: Dict[str, Any] = {}
    stage: Optional[Dict[str, Any]] = None
    for log_file in family:
        try:
            with open(log_file, "r", encoding="utf-8") as f:
                for line in f:
                    line = line.strip()
                    if not line:
                        continue
                    try:
                        entry = json.loads(line)
                    except json.JSONDecodeError:
                        continue
                    if not isinstance(entry, dict):
                        continue
                    et = entry.get("event_type")
                    ts = entry.get("timestamp")
                    vp_id = entry.get("verification_point_id")
                    if et == "merge_audit_started":
                        # 2026-12-27: the merge audit announces that it
                        # has begun.  Until it does, the round's
                        # longest pre-flight window is invisible — the
                        # card said 「正在编排本轮验证点」 for fifteen
                        # minutes of model calls.  The event is written
                        # before the model is asked, so it is in the log
                        # for the whole of the asking.
                        stage = {
                            "kind": "merge_audit",
                            "merge_sha": _merge_audit_event_field(
                                entry, "merge_sha",
                            ),
                            "flagged_count": _merge_audit_event_field(
                                entry, "flagged_count",
                            ),
                            "ts": ts if isinstance(ts, str) else None,
                        }
                        continue
                    if et in _MERGE_AUDIT_CLOSING_EVENTS:
                        # The audit is over — that merge is done, and
                        # whatever comes next lights the row again.
                        stage = None
                        continue
                    if et == "judgment_heartbeat":
                        # Keep the LAST one, and only accept a usable
                        # timestamp — a heartbeat with a malformed ts is not
                        # a position in the timeline.
                        #
                        # The point id is read through the one rule that
                        # knows a placeholder from an id: the judgment
                        # heartbeat belongs to the **round**, so the log
                        # writes ``"-"`` for it.  Storing that verbatim
                        # would put ``[-]`` into the card's label.
                        if isinstance(ts, str):
                            judgment = {
                                "stage": (entry.get("data") or {}).get("stage")
                                if isinstance(entry.get("data"), dict) else None,
                                "vp_id": _verification_point_id(vp_id),
                                "ts": ts,
                            }
                        continue
                    if et not in ("vp_start", "vp_complete"):
                        continue
                    if not isinstance(vp_id, str) or not isinstance(ts, str):
                        continue
                    slot = activity.setdefault(vp_id, {"start": "", "complete": ""})
                    slot["start" if et == "vp_start" else "complete"] = ts
                    last_vp = {"event_type": et, "vp_id": vp_id, "ts": ts}
        except OSError:
            # A file that cannot be read costs that file and nothing
            # else: the round log is written while the plan runs, and
            # the entries the other files hold are still the answer.
            continue
    return activity, judgment, last_vp, stage


def _merge_audit_event_field(entry: Dict[str, Any], name: str) -> Any:
    """One field of a merge-audit event's ``data``.

    The event's payload is written by the audit, and a payload that is
    missing a field — or that is not a dict at all — must not take the
    reader down: a card that cannot be read is worse than a card that
    says less.
    """
    data = entry.get("data")
    if not isinstance(data, dict):
        return None
    return data.get(name)


def _read_latest_round_state(
    plan_dir: Path,
    since_ts: Optional[float] = None,
) -> Tuple[Dict[str, Dict[str, str]], Dict[str, Any], Dict[str, Any]]:
    """One pass over the NEWEST round log →
    ``(vp_activity, judgment, last_vp_event)``.

    A thin wrapper over :func:`_scan_latest_round_state`, which also
    returns the round's current pre-flight stage.  The three-value
    shape is kept because several readers unpack three values, and a
    fourth one would break every one of them for no gain: they want
    the VP lifecycle, not the stage.

    See :func:`_scan_latest_round_state` for why the whole round's log
    family is read in one pass, and for what ``since_ts`` means.
    """
    activity, judgment, last_vp, _stage = _scan_latest_round_state(
        plan_dir, since_ts=since_ts,
    )
    return activity, judgment, last_vp


def _read_latest_round_vp_activity(
    plan_dir: Path, since_ts: Optional[float] = None,
) -> Dict[str, Dict[str, str]]:
    """Return ``{vp_id: {"start": iso|"", "complete": iso|""}}`` from
    the NEWEST verification round log only.

    2026-09-14: the persisted
    ``plan_verification.progress_state`` carries terminal verdicts
    from the LAST round that wrote it. When a VP is re-run in the
    CURRENT round (e.g. round 2 re-running a VP that round 1's
    watchdog stamped failed), the stale verdict shadowed the live
    state — the progress payload showed the VP as ``failed`` while
    the orchestrator was actively re-verifying it, and
    ``current_vp`` came back ``None`` because the executor only
    persists its "primary" semaphore VP.

    The newest round log is the live truth: a ``vp_start`` with no
    subsequent ``vp_complete`` in that file means the VP is running
    RIGHT NOW, regardless of what the persisted verdicts say.

    ``since_ts`` (2026-12-30) narrows the answer to THIS round: the
    watchdog may only count a VP as in flight when the log that says so
    was written by the round that is running now.  See
    :func:`_scan_latest_round_state`.

    Thin wrapper over :func:`_read_latest_round_state` so both views of
    the round cost one pass. The judgment half is discarded here because
    every caller of this function wants only the VP lifecycle.
    """
    activity, _judgment, _last_vp = _read_latest_round_state(
        plan_dir, since_ts=since_ts,
    )
    return activity


def _running_vps_from_activity(
    activity: Dict[str, Dict[str, str]],
) -> set:
    """VP ids with a ``vp_start`` but no ``vp_complete`` in the
    activity map — i.e. mid-flight right now."""
    return {
        vp_id
        for vp_id, act in activity.items()
        if act.get("start") and not act.get("complete")
    }


#: Display labels for the round sub-steps, keyed by the ``kind`` this
#: module derives. Kept next to the derivation so adding a kind forces a
#: decision about how it reads; the card receives the finished string and
#: never has to know these names.
_VERIFICATION_ACTIVITY_LABELS = {
    "planning": "📋 正在编排本轮验证点",
    "running": "🔍 正在验证",
    "judging": "⚖️ 正在复核验证结论",
    "summarizing": "📊 正在汇总本轮结果",
    # 2026-12-27: the merge audit is the round's longest pre-flight
    # window — on a live plan, fifteen minutes of model calls over
    # twelve merges — and the card called all of it 「正在编排本轮验证点」.
    "merge_audit": "🔎 正在合并审计",
}

#: The round's sub-steps that are **model calls** — the windows in which
#: a model sub-agent is running even though **no verification point** is
#: in flight.
#:
#: 2026-12-29: the panel said 「并行 Agent 0」 for twenty minutes while
#: the judge was working.  The load counted verification points, and the
#: judge is not a verification point — so the one sub-agent that was
#: really busy was the one the number could not see.
#:
#: These three are the windows in which the round asks a model:
#:
#: * ``planning`` — the round's Phase 1 asks the model for the
#:   verification plan (:meth:`verification_agent.VerificationAgent.
#:   generate_verification_plan`, which calls the model with
#:   ``phase="planning"``);
#: * ``judging`` — the round's Phase 3 asks the model for the report
#:   (``_query_judgment_prompts``); the heartbeat that names this step
#:   is written immediately before that call, so the step is named for
#:   the whole of the call;
#: * ``merge_audit`` — the merge audit asks a model about the merged
#:   files.
#:
#: ``running`` is **not** in here: the verification points in flight are
#: already counted (``counts["in_progress"]``), and counting them twice
#: is how a panel invents agents.  ``summarizing`` is not in here
#: either: it is the executor's own bookkeeping between the last
#: verification point and the judgment — no model call of its own.
#:
#: One caveat, stated because it is a fact: ``planning`` is also what
#: the activity says when the round log cannot be read at all.  Then the
#: step may be a model call or may not — the log is the only witness,
#: and it is silent.
VERIFICATION_MODEL_STEP_KINDS = frozenset({
    "planning",
    "judging",
    "merge_audit",
})

#: How much of a VP title survives into an activity label. Titles run to
#: several clauses, and the label is rendered as one card row: an
#: untruncated title wraps until it is no longer a scannable status
#: line. Truncation is cosmetic — the full title is still available on
#: the VP's own row further down the card.
_VERIFICATION_ACTIVITY_TITLE_MAX = 60


def _flatten_vp_title(title: Any) -> str:
    """Collapse a VP title to a single bounded line for a label.

    Plan titles are prose and may contain newlines; the label is a
    one-line status string, so every whitespace run (including the
    newlines) becomes a single space before truncation.
    """
    if not isinstance(title, str):
        return ""
    flat = " ".join(title.split())
    if len(flat) <= _VERIFICATION_ACTIVITY_TITLE_MAX:
        return flat
    return flat[:_VERIFICATION_ACTIVITY_TITLE_MAX] + "…"


def _merge_audit_flagged_count(value: Any) -> Optional[int]:
    """How many files the merge audit is asking about, or ``None``.

    The count comes out of the round log, so it is data, not a number
    this module controls.  A value that is not a count shortens the
    label; it never raises, because a card that cannot be rendered is
    worse than a card that says one thing less.
    """
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        count = value
    elif isinstance(value, str) and value.strip():
        try:
            count = int(value.strip())
        except ValueError:
            return None
    else:
        return None
    return count if count >= 0 else None


def _merge_audit_activity_label(stage: Dict[str, Any]) -> str:
    """The merge audit's name on the card: which merge, how much of it.

    Both halves are optional — an event that carries neither still
    names the audit, which is the fact the operator needs; an event
    that carries one names that one.
    """
    label = _VERIFICATION_ACTIVITY_LABELS["merge_audit"]
    merge_sha = stage.get("merge_sha")
    if isinstance(merge_sha, str) and merge_sha.strip():
        # The short sha is what an operator can paste into a git
        # command; the full one is in the log.
        label += " `{}`".format(merge_sha.strip()[:8])
    count = _merge_audit_flagged_count(stage.get("flagged_count"))
    if count is not None:
        label += "（{} 个待审文件）".format(count)
    return label


def _verification_round_activity(
    running: set,
    activity: Dict[str, Dict[str, str]],
    judgment: Dict[str, Any],
    last_vp: Dict[str, Any],
    vp_titles: Optional[Dict[str, str]] = None,
    *,
    stage: Optional[Dict[str, Any]] = None,
) -> Optional[Dict[str, Any]]:
    """Describe what the verification round is doing when no VP is in flight.

    Returns ``{"kind", "label", "vp_id", "since"}`` or ``None``.

    Why this exists: ``current_vp`` is populated by the executor's
    semaphore-primary slot, so it is only set while a VP is executing.
    A round spends most of its wall-clock time elsewhere — planning the
    VP set, judging the verdicts, writing the report — and in those
    windows the card fell through to a bare "🔄 验证中" naming nothing.
    The round's two boundaries produce a nameless card each: one at
    round start before the first ``vp_start``, one at round close after
    the last ``vp_complete``.

    The judgment phase is the expensive case, and the reason it needs
    naming rather than merely tolerating. It walks the VPs one at a time
    and can run for a long stretch. Its heartbeats publish
    ``KIND_VP_STATE_CHANGED``, so the card IS rebuilt throughout — but
    nothing the card renders moves, so ``card_fingerprint`` matches and
    every one of those rebuilds is deduped away. Without this the card
    freezes for the whole phase showing a verdict from a phase that has
    already ended. Naming the sub-step makes the content differ, which
    is what lets the dedup do its job.

    ``running`` (the in-flight VP set) is passed in rather than re-derived
    so this and the ``current_vp`` fallback in the caller cannot disagree
    about which VPs are live. ``activity`` is the caller's already-parsed
    view of the same log — re-reading it here would double the cost of
    the poll this runs inside.

    ``vp_titles`` is the caller's already-loaded ``vp_id -> title`` map,
    passed in for the same reason: naming a VP is only useful if the name
    says WHAT is being reviewed, and a bare id (``[VP-006]``) does not.
    Reading the plan here instead would add a disk read to every poll of
    an endpoint that is already poll-driven. A missing entry degrades to
    the id-only label rather than failing the payload.

    ``stage`` is the round's current pre-flight step, as the log has it:
    ``{"kind", "merge_sha", "flagged_count", "ts"}`` while the merge
    audit is running, ``None`` otherwise.  It is what the round says
    about itself **before** the first VP exists — the merge audit is the
    one pre-flight step that costs model time (2026-12-27: fifteen
    minutes, twelve merges), and without it the card said
    「正在编排本轮验证点」 for the whole of it.
    """
    if running:
        # A VP is genuinely in flight. The caller already names it via
        # ``current_vp``; stay out of the way rather than emitting a
        # second, vaguer line about the same thing.
        return None

    if not activity:
        # No VP has started in this round yet. Either the round is being
        # planned, or it is in the merge audit, or the log is unreadable
        # — the first two are facts the card can name, the third is not.
        if stage and str(stage.get("kind") or "") == "merge_audit":
            since = stage.get("ts")
            return {
                "kind": "merge_audit",
                "label": _merge_audit_activity_label(stage),
                "vp_id": None,
                "since": since if isinstance(since, str) else None,
            }
        return {"kind": "planning",
                "label": _VERIFICATION_ACTIVITY_LABELS["planning"],
                "vp_id": None, "since": None}

    # ``judgment`` wins only if it is genuinely the most recent thing
    # that happened. A VP that started after the last heartbeat means the
    # round moved on (a re-check, or a second pass), and calling that
    # "judging" would name a phase that already ended.
    if judgment and (not last_vp or judgment["ts"] >= last_vp["ts"]):
        label = _VERIFICATION_ACTIVITY_LABELS["judging"]
        # The id is read through the one rule that knows a placeholder
        # from an id: the judgment heartbeat belongs to the **round**, so
        # the log writes ``"-"`` for it, and a label that says ``[-]``
        # names a verification point that does not exist.
        vp_id = _verification_point_id(judgment.get("vp_id"))
        if vp_id:
            label += f" `[{vp_id}]`"
            # The id alone does not say what is under review. The
            # title is appended here (rather than at the render
            # sites) so every consumer of this label — card body,
            # unified header, any future caller — names the same
            # thing, and so the card can never double-append it.
            title = _flatten_vp_title((vp_titles or {}).get(vp_id))
            if title:
                label += f" {title}"
        return {"kind": "judging", "label": label,
                "vp_id": vp_id, "since": judgment["ts"]}

    # Every VP in the round has reached a terminal state and nothing is
    # being judged: the orchestrator is aggregating verdicts.
    return {"kind": "summarizing",
            "label": _VERIFICATION_ACTIVITY_LABELS["summarizing"],
            "vp_id": None, "since": last_vp.get("ts")}


def _build_verification_progress(plan_id: str) -> dict:
    """Verification progress — wrapper owning the state-machine handle.

    The payload is built by :func:`_verification_progress_body`, which
    receives the open handle. The split exists so the connection is
    released in a ``finally``; the body is a 300-line read-through with
    a single terminal ``return`` and several error branches.
    """
    sm = _server._open_state_machine()
    try:
        return _verification_progress_body(plan_id, sm)
    finally:
        _server._close_state_machine(sm)


def _retired_vps_from_plan(plan_vps: List[dict]) -> Dict[str, str]:
    """The plan's retired VPs → the marker that retired each one.

    Mirrors ``VerificationExecutor._vp_retired_marker``: ``obsolete``
    wins over ``superseded_by`` — both mean "this VP is not run any
    more", and only the FAILED handling differs between them (obsolete
    → no bucket at all, superseded_by → skipped).
    """
    retired: Dict[str, str] = {}
    for vp in plan_vps or []:
        if not isinstance(vp, dict):
            continue
        if vp.get("obsolete"):
            marker = RETIRED_OBSOLETE
        elif vp.get("superseded_by"):
            marker = RETIRED_SUPERSEDED_BY
        else:
            continue
        vp_id = vp.get("id")
        if vp_id:
            retired[str(vp_id)] = marker
    return retired


def _obsolete_vps_from_plan(plan_vps: List[dict]) -> Set[str]:
    """The plan's **obsolete** VP ids — the ones the plan does not want.

    ``obsolete`` means "the plan no longer requires this criterion":
    the executor never dispatches it
    (:meth:`VerificationExecutor._build_items_from_plan` drops it) and
    it therefore never produces a verdict.  ``superseded_by`` (a parent
    that was split into children) is **not** included — that one has a
    verdict of its own and keeps its existing bucket rule (a FAILED
    parent belongs in the skipped bucket).

    :param plan_vps: the plan's VP list.
    :return: the ids of the obsolete VPs.
    """
    return {
        vp_id
        for vp_id, marker in _retired_vps_from_plan(plan_vps).items()
        if marker == RETIRED_OBSOLETE
    }


def _reuse_for_current_round(
    reuse: Any,
    verification_round: Any,
) -> Optional[Dict[str, Any]]:
    """The round's reuse judgement — but only when it is **this** round's.

    ``plan_verification.progress_state.reuse`` is written by
    :meth:`VerificationExecutor._run_reuse_preflight`, i.e. **after** the
    round has started.  Until it does, the column still holds the
    *previous* round's judgement — so a round that has just begun (or a
    round that was reset to 1) served a card carrying two different
    rounds at once::

        「🔄 当前轮次：round 1」        ← this round
        「♻️ 复用判断：复用 1 条 …」      ← last round's numbers

    A judgement is only true for the round that produced it, so it is
    served only for that round.  The card already renders no reuse
    line for a missing judgement, so ``None`` is the right answer.

    :param reuse: ``progress_state``'s ``reuse`` blob (any shape).
    :param verification_round: the round this payload reports.
    :return: the reuse payload when it belongs to this round, else
        ``None``.
    """
    if not isinstance(reuse, dict):
        return None
    reuse_round = reuse.get("round")
    if isinstance(reuse_round, bool):
        # A bool is not a round number — don't guess which one it is.
        return None
    if isinstance(reuse_round, str):
        reuse_round = reuse_round.strip()
        reuse_round = int(reuse_round) if reuse_round.isdigit() else None
    if not isinstance(reuse_round, int):
        # No round on the judgement → it cannot be attributed to one.
        return None
    if isinstance(verification_round, bool) or not isinstance(verification_round, int):
        return None
    if reuse_round != verification_round:
        return None
    return reuse


def _verdicts_by_vp_id(
    verification_row: Optional[Dict[str, Any]],
) -> Dict[str, Dict[str, Any]]:
    """The row's verdict table → ``{vp_id: verdict}`` (last write wins).

    ``plan_verification.verdicts`` is a **list** of ``{"vp_id", "status",
    ...}`` dicts — the executor appends one per judged VP. The legacy
    on-disk shape (``{vp_id: verdict}``) is accepted too.

    Duplicate verdicts for one VP are normalised here: the **last** one
    wins, mirroring the write side (the verdict map is a dict, so a
    later write overwrites the earlier one). Entries that cannot be
    attributed to a VP (no ``vp_id``) are dropped — a verdict without a
    subject says nothing about any bucket.
    """
    raw = (verification_row or {}).get("verdicts")
    entries: List[Tuple[Any, Any]] = []
    if isinstance(raw, dict):
        entries = list(raw.items())
    elif isinstance(raw, list):
        for entry in raw:
            if isinstance(entry, dict):
                entries.append((entry.get("vp_id"), entry))
    out: Dict[str, Dict[str, Any]] = {}
    for vp_id, verdict in entries:
        if not isinstance(verdict, dict):
            continue
        key = str(vp_id) if vp_id is not None else ""
        if not key:
            continue
        out[key] = verdict
    return out


def _verdicts_by_vp_id_for_plan(
    verification_repo: Any,
    plan_id: str,
    verification_row: Optional[Dict[str, Any]],
) -> Dict[str, Dict[str, Any]]:
    """The plan's verdicts by VP — the ledger first, the row second.

    2026-12-30: the verdicts live in ``plan_verdict_ledger`` (one row
    per verdict) and the ``plan_verification.verdicts`` column is empty
    from v8 on.  ``VerificationRepository.latest_verdicts`` reads the
    ledger and falls back to the column itself, so it is the one answer
    for both worlds.

    A repository that does not have the method (a fake in a test, the
    worker's fact repository) is answered from the row, the way it was
    before the ledger existed.
    """
    latest = getattr(verification_repo, "latest_verdicts", None)
    if callable(latest):
        try:
            mapping = latest(plan_id)
        except Exception:  # noqa: BLE001 — 读不到账本不是致命的
            mapping = None
        if mapping:
            return mapping
    return _verdicts_by_vp_id(verification_row)


#: ``actual_result`` / ``evidence_tail`` 的长度上限（飞书卡片的契约 ——
#: 卡片把原因渲染成一行引文，太长会把卡片撑爆）。
MAX_ACTUAL_RESULT_LEN = 500
MAX_EVIDENCE_TAIL_LEN = 300


def _stringify_evidence(evidence: Any) -> str:
    """把 ``evidence`` 统一成一段文本（它的形状不固定）。

    裁决侧写的是 ``dict``（``{"pytest": "..."}``），报告侧常见 ``str``，
    偶尔是 ``list[str]``。直接切片（``s[:300]``）对 ``dict`` 会抛
    ``TypeError`` —— 那会让整份报告的失败原因被 ``except`` 吞掉，
    操作员看到的是「有失败数、没原因」。
    """
    if evidence is None:
        return ""
    if isinstance(evidence, str):
        return evidence
    if isinstance(evidence, dict):
        try:
            return json.dumps(evidence, ensure_ascii=False)
        except (TypeError, ValueError):
            return str(evidence)
    if isinstance(evidence, (list, tuple)):
        return "；".join(str(item) for item in evidence)
    return str(evidence)


def _verdict_failure_reason(
    verdict: Optional[Dict[str, Any]],
) -> Tuple[str, str]:
    """一条裁决 → ``(失败原因, 证据尾巴)``，都按契约截断。

    原因优先取 ``actual_result``；没有就取 ``reasons`` 列表，用 ``；``
    拼接（裁决表里通常只有 ``reasons``）。两个都没有 → 返回空串，由调用方
    回退到 ``verification_report.json``。
    """
    if not isinstance(verdict, dict):
        return "", ""

    reason = ""
    actual = verdict.get("actual_result")
    if isinstance(actual, str):
        reason = actual.strip()
    if not reason:
        reasons = verdict.get("reasons")
        if isinstance(reasons, str):
            reason = reasons.strip()
        elif isinstance(reasons, (list, tuple)):
            reason = "；".join(
                str(item).strip() for item in reasons if str(item).strip()
            )

    evidence = _stringify_evidence(verdict.get("evidence")).strip()
    return reason[:MAX_ACTUAL_RESULT_LEN], evidence[:MAX_EVIDENCE_TAIL_LEN]


def _derive_vp_buckets(
    verification_row: Optional[Dict[str, Any]],
    plan_vps: List[dict],
    progress: Dict[str, Any],
    verdicts_by_vp_id: Optional[Dict[str, Dict[str, Any]]] = None,
) -> Dict[str, List[str]]:
    """The three terminal buckets — derived from the verdict table.

    ``progress_state``'s ``completed_vps`` / ``failed_vps`` /
    ``skipped_vps`` are a **cache**, not the truth. A historical bad row
    (one VP listed as both failed *and* completed) is served to the card
    verbatim, and the repair loop then re-runs a VP that is actually
    SKIPPED. The truth is the verdict table
    (``plan_verdict_ledger`` — the one-row-per-verdict table
    ``plan_verification.verdicts`` was split into on 2026-12-30) — the
    write side has derived its index lists from it since 2026-08-25
    (``VerificationExecutor._backfill_index_lists_from_verdicts``), and
    the rule itself lives in :mod:`verification_buckets`.

    The rules:

      * **映射非空** → the three lists are derived from the
        verdicts and ``progress_state``'s lists are ignored
        **entirely** (a row that has any verdict never falls back to
        the cached lists);
      * **映射为空**（真正的旧行）→ fall back to the stored lists.
        That fallback exists for the migration window only;
      * DEFERRED lands in no terminal bucket — it stays *pending*
        (Phase 2 will re-run it);
      * the plan's retired VPs follow the write side's rules (see
        :mod:`verification_buckets`).

    ``verdicts_by_vp_id`` is the ledger's answer (``{vp_id: verdict}``).
    It is optional: without it the row's own column is read, which is
    what a row written before the ledger existed carries.

    Deliberately **not** done here: judging whether a verdict is stale.
    ``_record_result`` writes the DB row without the command
    fingerprint, so ``verdict_provenance.is_stale`` would call every
    verdict stale and empty every bucket.
    """
    mapping = verdicts_by_vp_id
    if mapping is None:
        mapping = _verdicts_by_vp_id(verification_row)
    if not mapping:
        # 真正的旧行：只有缓存的三个列表。迁移窗口内保持旧行为。
        return {
            "completed_vps": list(progress.get("completed_vps") or []),
            "failed_vps": list(progress.get("failed_vps") or []),
            "skipped_vps": list(progress.get("skipped_vps") or []),
        }

    buckets = derive_index_buckets(
        mapping,
        retired=_retired_vps_from_plan(plan_vps),
    )
    return {
        "completed_vps": list(buckets[BUCKET_COMPLETED]),
        "failed_vps": list(buckets[BUCKET_FAILED]),
        "skipped_vps": list(buckets[BUCKET_SKIPPED]),
    }


def _judged_overlay(
    plan_dir: Path,
    verification_row: Optional[Dict[str, Any]],
) -> Optional[Dict[str, Any]]:
    """当前这一轮的 **Phase-3 判定结论**；没有就返回 ``None``。

    2026-12-30。判定结论住在 sidecar（``verification_judged_results``）里，
    不靠 ``verification_report.json`` —— 报告会被 base-drift 的空轮覆盖成
    ``BLOCKED`` + 空结果，也会在新一轮开工时被 ``snapshot_round_results`` +
    ``clear_round_results`` 清空。

    **闸门是轮次**：sidecar 记的轮次号必须与 ``plan_verification.round``
    一致。

      * 一致 → 这是**当前这一轮**的判定，读侧以它为准（最新最终判定）；
      * 不一致 → 那是上一轮（或更早）的判定，**不能**压住当前轮的进度，
        新一轮回到裁决表派生；
      * 一轮被 base-drift 拦下时轮次号不前进（那一轮没测到任何东西），
        所以那一轮的判定仍然是最近一次的最终判定 —— 判定结论不会因为
        后面来了一轮「什么都没测」的空轮而消失。

    没有行（``verification_row`` 为 ``None``）→ 没有判定：旧路径保持原样。

    :param plan_dir: 计划自己的目录。
    :param verification_row: ``plan_verification`` 行（读一次就够了）。
    :return: ``{"buckets", "reasons", "round", "recorded_at"}``，或 ``None``。
    """
    document = read_judged_results(plan_dir)
    if document is None:
        # 没有判定（还没判 / 判定被拒 / 降级 fallback / 文件坏了）。
        return None

    try:
        row_round = int((verification_row or {}).get("round") or 0)
    except (TypeError, ValueError):
        row_round = 0
    if row_round <= 0:
        # 这一行还没有轮次号 —— 判定认不出来对不上，不许压。
        return None
    if judged_round(document) != row_round:
        # 别的轮次的判定。
        return None

    return {
        "buckets": judged_buckets(document),
        "reasons": judged_reasons(document),
        "round": row_round,
        "recorded_at": judged_written_at(document),
    }


def _apply_judged_overlay(
    completed_vps: List[str],
    failed_vps: List[str],
    skipped_vps: List[str],
    judged: Dict[str, Any],
    plan_index: Dict[str, dict],
) -> Tuple[List[str], List[str], List[str]]:
    """把判定结论**盖在**裁决派生的三个桶上。

    规则（2026-12-30）：

      * sidecar 里**有**的验证点 → 它的桶就是判定给的桶；
      * 判定说 ``UNKNOWN`` / ``DEFERRED`` / ``INCONCLUSIVE`` → 不进任何
        终态桶（留在 pending）—— 「没验出结论」既不是成功也不是失败；
      * sidecar 里**没有**的验证点 → 保持裁决派生的桶（判定没说到它，
        裁决表是它唯一的证据）；
      * 计划里根本没有的 id → 不许进桶（否则 ``counts.completed`` 会
        超过 ``counts.total``）。

    :param completed_vps: 裁决派生的完成桶。
    :param failed_vps: 裁决派生的失败桶。
    :param skipped_vps: 裁决派生的跳过桶。
    :param judged: :func:`_judged_overlay` 的返回。
    :param plan_index: 计划里的验证点（``{vp_id: meta}``）。
    :return: ``(completed, failed, skipped)``。
    """
    judged_buckets_map: Dict[str, Optional[str]] = {
        vp_id: bucket
        for vp_id, bucket in (judged.get("buckets") or {}).items()
        if vp_id in plan_index
    }
    if not judged_buckets_map:
        return completed_vps, failed_vps, skipped_vps

    completed = [v for v in completed_vps if v not in judged_buckets_map]
    failed = [v for v in failed_vps if v not in judged_buckets_map]
    skipped = [v for v in skipped_vps if v not in judged_buckets_map]

    for vp_id, bucket in judged_buckets_map.items():
        if bucket == BUCKET_COMPLETED:
            completed.append(vp_id)
        elif bucket == BUCKET_FAILED:
            failed.append(vp_id)
        elif bucket == BUCKET_SKIPPED:
            skipped.append(vp_id)
        # ``None`` → 不进任何终态桶：留在 pending。

    return completed, failed, skipped


def _repair_stale_terminal_state(
    verification_repo: Any, plan_id: str, row: Optional[Dict[str, Any]]
) -> Optional[str]:
    """Heal a stale terminal state, using the row the caller already read.

    The repository takes the row as an argument so that the repair does
    not read the same row a second time — the row is a big one, and the
    read decodes twelve JSON columns.  A repository that does not know
    the argument is called the old way, so the behaviour is the same
    either way.
    """
    repair = verification_repo.repair_stale_terminal_state
    try:
        return repair(plan_id, row=row)
    except TypeError:
        return repair(plan_id)


def _verification_progress_body(
    plan_id: str, sm: Optional[Tuple[Any, ...]],
) -> dict:
    """Build the response payload for ``/api/verification/{plan_id}/progress``.

    Reads two on-disk artifacts (cross-server-restart compatible):

      * ``plan_verification.progress_state`` (via VerificationRepository)
       — the executor's scheduler view: ``current_vp``,
        ``completed_vps``, ``failed_vps``, ``skipped_vps``,
        ``updated_at``.  This replaces the legacy
        ``plan_dir/verification_progress_state.json`` read.
      * ``plan_dir/verification_plan.json`` — the VP list with
        titles (used to compute ``pending_vps`` and to populate
        ``current_vp.title``).

    The L1/L2/L3 layer concept was removed in 2026-06-13. For
    backward-compat with older API consumers the response still
    carries ``current_layer: None`` and ``layer_summaries: {}``;
    the per-VP ``current_vp.layer`` field is removed entirely.

    The three lifecycle fields (``verification_status`` /
    ``verification_round`` / ``stop_reason``) come from the
    ``plan_verification`` row — the same authoritative record
    ``GET /api/verification/{id}/status`` reads — so the two
    endpoints cannot answer the same question two ways.  The per-VP
    scheduler state lives in that row's ``progress_state`` column
    (parsed JSON via VerificationRepository.summary), so the response
    is identical whether the in-memory dict is populated or the server
    was just restarted.
    """
    plan_dir = _server._plan_dir(plan_id)

    # The handle was opened by _build_verification_progress, which
    # closes it; both the read-through auto-heal below and the
    # progress_state read further down share it.
    #
    # 2026-09-09 (unified card phase):
    # read-through auto-heal before serving /progress. If a prior
    # ``_persist_verification_terminal`` step 1 partial-wrote
    # ``results`` without updating ``verification_status``, the
    # card generator would otherwise still see ``pending`` and
    # render "🔄 验证中" forever. The repair writes the authoritative
    # ``plan_verification`` row, which is what this endpoint reads (see
    # the docstring above). It no longer mirrors the verdict into
    # ``plan_routing.verification`` — that column is not a state source
    # any more, so mirroring into it would be a second, unread answer.
    # ``progress_state`` is stored as a parsed JSON column on the
    # ``plan_verification`` SQLite row (via VerificationRepository).
    # The legacy on-disk JSON file is no longer written — reads must
    # go through the repository layer.
    #
    # The row is read **once**.  It is a big one — twelve JSON columns
    # are decoded on every read — and two places below want it: the
    # repair that heals a stale terminal state, and the progress state
    # and the verdict table the answer is built from.  Reading it twice
    # decoded those twelve columns twice for the same row.
    progress: Dict[str, Any] = {}
    verification_row: Optional[Dict[str, Any]] = None
    verification_repo: Any = None
    if sm is not None:
        _, _routing, _execution, verification_repo, _artifact = sm
        if verification_repo is not None:
            reader = getattr(verification_repo, "current", None) or getattr(
                verification_repo, "summary", None
            )
            if reader is not None:
                try:
                    verification_row = reader(plan_id)
                except Exception:
                    verification_row = None
            if verification_repo is not None and hasattr(
                verification_repo, "repair_stale_terminal_state"
            ):
                try:
                    previous = _repair_stale_terminal_state(
                        verification_repo, plan_id, verification_row
                    )
                    if previous is not None:
                        import logging
                        logging.getLogger(__name__).info(
                            "[verification_progress_read] auto-repair plan=%s "
                            "previous_status=%s",
                            plan_id, previous,
                        )
                        if verification_row is not None:
                            # The repair **wrote**: the row on hand is
                            # the one from before it, so the row is read
                            # again — the answer has to show the healed
                            # status.  This is the rare path; the
                            # everyday one reads the row once.
                            try:
                                verification_row = reader(plan_id)
                            except Exception:
                                verification_row = None
                except Exception as exc:
                    # Repair is best-effort; the read continues with the
                    # row as-is and PlanState's "pending" default will
                    # only matter if no verdict is recoverable.
                    import logging
                    logging.getLogger(__name__).warning(
                        "[verification_progress_read] repair failed plan=%s: %s",
                        plan_id, exc,
                    )

            if isinstance(verification_row, dict):
                column_value = verification_row.get("progress_state")
                if isinstance(column_value, dict):
                    progress = dict(column_value)

    # 2026-12-30: 裁决表在**账本**里（``plan_verdict_ledger``），旧的
    # ``plan_verification.verdicts`` 列从 v8 起是空的。映射在这里读一次，
    # 下面两处都用它（桶的来源与失败原因），不再各自去读那一列。
    verdicts_by_id: Dict[str, Dict[str, Any]] = _verdicts_by_vp_id_for_plan(
        verification_repo, plan_id, verification_row,
    )

    if not progress:
        # Either the state-machine has no row for this plan yet, or
        # the executor hasn't written any progress state.  Return
        # the legacy 404 so the dashboard falls back to /status.
        raise HTTPException(404, {"error": "verification not started"})

    # ``verification_plan.json`` uses the envelope key
    # ``verification_points`` (the agent writes this); the executor
    # itself uses ``vps`` in its in-memory plan. Accept both so the
    # endpoint works for plans from either pipeline.
    plan_vps: List[dict] = []
    plan_file = plan_dir / MACHINE_PLAN_FILENAME  # noqa: F841 — used below
    if plan_file.exists():
        try:
            with open(plan_file, "r", encoding="utf-8") as f:
                plan_data = json.load(f)
            if isinstance(plan_data, dict):
                if isinstance(plan_data.get("verification_points"), list):
                    plan_vps = list(plan_data["verification_points"])
                elif isinstance(plan_data.get("vps"), list):
                    plan_vps = list(plan_data["vps"])
        except (OSError, json.JSONDecodeError):
            plan_vps = []

    # Index by id for O(1) title lookup.
    #
    # 2026-12-27: the plan's **obsolete** VPs are not part of what this
    # payload shows.  The executor never dispatches them
    # (``VerificationExecutor._build_items_from_plan`` drops them) and
    # they never produce a verdict, so they used to sit in
    # ``pending_vps`` / ``counts.pending`` / ``counts.total`` for ever
    # — the progress bar could never reach 100%, and the total
    # contradicted the reuse judgement's own work-set count on the very
    # same card.
    #
    # ``superseded_by`` parents are **not** excluded: they carry a
    # verdict of their own and their bucket rule (a FAILED parent
    # belongs in the skipped bucket) is pinned by the write side.
    _obsolete_vp_ids = _obsolete_vps_from_plan(plan_vps)

    plan_index: Dict[str, dict] = {}
    for vp in plan_vps:
        if isinstance(vp, dict):
            vp_id = vp.get("id")
            if isinstance(vp_id, str):
                if vp_id in _obsolete_vp_ids:
                    continue
                plan_index[vp_id] = vp

    # 2026-10-23: the three terminal lists are **derived** from the
    # verdict table, not read from ``progress_state``'s cache — a
    # historical bad row (one VP listed as both failed and completed)
    # used to be served to the card verbatim. See
    # :func:`_derive_vp_buckets`.
    _buckets = _derive_vp_buckets(
        verification_row, plan_vps, progress, verdicts_by_id,
    )
    completed_vps: List[str] = list(_buckets["completed_vps"])
    failed_vps: List[str] = list(_buckets["failed_vps"])
    skipped_vps: List[str] = list(_buckets["skipped_vps"])

    # 2026-12-30：**最新最终判定**覆盖 Phase-2 的原始裁决。
    #
    # 上面那三个桶是从 ``plan_verification.verdicts`` 派生的 —— 那是
    # **Phase 2 执行器**的原始裁决。操作者要看的却是 **Phase 3 判定**
    # 之后的结论：判定层会把一条 FAILED 翻成 PASSED、把一条 PASSED 降成
    # PARTIAL。两个来源于是漂开（2026-12-30 现场：判定说 FAILED 5 +
    # PARTIAL 3，进度接口回答「失败 12」）。
    #
    # 判定结论住在 sidecar 里（``verification_judged_results``），不靠报告
    # —— 报告会被 base-drift 的空轮覆盖，也会在新一轮开工时被清空。
    #
    # 闸门是**轮次**：sidecar 记的轮次号必须与 ``plan_verification.round``
    # 一致，那才说明这是**当前这一轮**的判定。一轮被 base-drift 拦下时
    # 轮次号不前进（那一轮没测到任何东西，它的判定仍然是最近一次的最终
    # 判定）；一轮真的跑起来了，轮次号前进，旧的判定立刻失效 —— 新一轮
    # 回到裁决表派生。
    #
    # 没有判定时（这一轮还在跑 / 判定被拒 / 降级 fallback / 判定还没
    # 落盘）：sidecar 不存在或轮次对不上，**保持现状**。
    _judged = _judged_overlay(plan_dir, verification_row)
    if _judged is not None:
        completed_vps, failed_vps, skipped_vps = _apply_judged_overlay(
            completed_vps, failed_vps, skipped_vps, _judged, plan_index,
        )

    # 2026-12-27: the obsolete VPs leave the terminal lists too.
    # ``bucket_for_status`` only knows the *FAILED* rule for a retired
    # VP, so a ``PASSED`` verdict on an obsolete VP used to land in
    # ``completed_vps`` — the same VP counted as done *and* as
    # outstanding at the same time.  The legacy path (a row with no
    # verdicts, whose lists come from ``progress_state``'s cache) is
    # filtered here as well.
    completed_vps = [v for v in completed_vps if v not in _obsolete_vp_ids]
    failed_vps = [v for v in failed_vps if v not in _obsolete_vp_ids]
    skipped_vps = [v for v in skipped_vps if v not in _obsolete_vp_ids]

    current_vp_id = progress.get("current_vp")
    in_flight: Optional[str] = (
        current_vp_id if isinstance(current_vp_id, str) and current_vp_id else None
    )

    # ``pending_vps`` is everything in the plan that hasn't reached a
    # terminal state and isn't currently in flight. The in-flight VP
    # has its own field (``current_vp``) and would otherwise
    # double-count with ``counts.in_progress``. Derive from the plan
    # (source of truth for *all* VPs) rather than from the
    # executor's in-memory pending list, which is private to the
    # executor instance and not persisted.
    terminal = set(completed_vps) | set(failed_vps) | set(skipped_vps)

    # Scan the logs once for every VP's ``vp_start`` timestamp. It
    # fills the per-VP ``started_at`` below. It does **not** say which
    # VPs are running: it spans every round the plan ever ran, so a VP
    # that started in an earlier round would read as running for the
    # rest of the plan's life (2026-12-27 — a live plan reported one
    # VP "running" and another reported 21, while neither current
    # round log held a single ``vp_start``).
    vp_starts: Dict[str, str] = _read_all_vp_starts(plan_dir)

    # 2026-09-14: the persisted terminal
    # verdicts may belong to a PREVIOUS round that was interrupted
    # (e.g. the watchdog's stale-stamp). A VP with a vp_start but no
    # vp_complete in the CURRENT round's log is running RIGHT NOW —
    # it must show as running, not inherit the stale failed/completed
    # verdict. Drop it from the persisted terminal lists and add it
    # to the running set; the round's own vp_complete will re-write
    # the verdict when it lands.
    #
    # 2026-12-27: the running set is the CURRENT round's, and only the
    # current round's. It used to be every VP that had ever started and
    # was not in a terminal bucket — which is a set that only ever
    # grows, because a DEFERRED verdict lands in no terminal bucket and
    # a VP that started in round 1 keeps its ``vp_start`` forever. Such
    # a VP read as running for the rest of the plan's life, and the
    # stale id also blanked the round's sub-step (see
    # :func:`_verification_round_activity`, which answers "nothing" when
    # it is handed a running set) — so the card fell back to a bare
    # "🔄 验证中" and named nothing at all.
    _latest_activity, _latest_judgment, _latest_vp_event, _latest_stage = (
        _scan_latest_round_state(plan_dir)
    )
    _running_now = _running_vps_from_activity(_latest_activity)
    running_vp_ids: set = set(_running_now)
    if _running_now:
        completed_vps = [v for v in completed_vps if v not in _running_now]
        failed_vps = [v for v in failed_vps if v not in _running_now]
        skipped_vps = [v for v in skipped_vps if v not in _running_now]
        # The persisted ``current_vp`` only mirrors the executor's
        # "primary" semaphore VP and is often None/stale; fall back
        # to the earliest-started currently-running VP so the card
        # can name what is being verified.
        if not in_flight:
            in_flight = sorted(
                _running_now,
                key=lambda v: (_latest_activity.get(v) or {}).get("start") or "",
            )[0]

    # 2026-12-27: only the VPs this payload shows can be "running".
    #
    # An obsolete VP was dispatched in an earlier round (before the plan
    # retired it) and will never be dispatched again — but its
    # ``vp_start`` is still in the log, so the log scan still sees it
    # and it used to be reported as "in progress" for ever, inflating
    # ``counts.in_progress`` past the number of VPs the payload lists.
    #
    # The **derivation** of ``running_vp_ids`` is not touched here (that
    # is another fix's ground); this is only the display set: the VPs
    # ``verification_plan.json`` still asks for.  A retired VP is not in
    # ``plan_index`` any more, so it leaves here too.
    running_vp_ids = {
        vp_id for vp_id in running_vp_ids if vp_id in plan_index
    }

    # 2026-10-23: the verdict table is the **primary** source of the
    # failure reason (same source as the failure bucket). The report
    # below is only the fallback.  The mapping was read once, above
    # (the ledger — 2026-12-30).

    # 2026-08-26: surface failed-VP ``actual_result`` so the Feishu
    # card can render a red reason box per failing VP. The plan-index
    # only carries the static plan metadata (title / method / layer);
    # the actual failure text lives in ``verification_report.json``
    # which is written by the orchestrator at round close. We scan
    # the latest report once and attach ``actual_result`` (truncated
    # to 500 chars so the card stays compact) + a short evidence
    # tail to each failed VP entry below. The file may be missing
    # mid-round (orchestrator hasn't flushed yet) — that's expected
    # and ``failure_details_by_id`` simply stays empty.
    #
    # 2026-10-23: the report is now only a **fallback**. The failure
    # reason must come from the same source as the failure bucket —
    # the verdict table (``plan_verification.verdicts``). The two
    # sources drift apart: the report is rewritten by later judging
    # rounds (a plan whose report ended up "17 PASSED" still had 11
    # failures in the bucket), so a report-derived reason matched
    # nothing and the card showed a bare ``🔴 [VP-001] · 标题``.
    failure_details_by_id: Dict[str, Dict[str, str]] = {}
    try:
        report_files = sorted(
            plan_dir.glob("verification_report*.json"),
            key=lambda p: p.stat().st_mtime,
            reverse=True,
        )
        if report_files:
            with report_files[0].open("r", encoding="utf-8") as _rf:
                _report = json.loads(_rf.read())
            # 2026-09-12: the top-level
            # ``verification_results`` may be empty when
            # ``snapshot_round_results`` + ``clear_round_results`` ran
            # at round start and the new round hasn't re-populated the
            # top-level field yet. Fall back to ``rounds[-1].results``
            # so the Feishu card still surfaces actual_result text
            # for failed VPs that live in the previous round snapshot.
            _results_lists: List[List[Dict[str, Any]]] = []
            _top = _report.get("verification_results", []) or []
            if _top:
                _results_lists.append(_top)
            _rounds_field = _report.get("rounds") or []
            if (
                not _top
                and isinstance(_rounds_field, list)
                and _rounds_field
            ):
                _last = _rounds_field[-1] if isinstance(_rounds_field[-1], dict) else {}
                _last_results = _last.get("results") or []
                if isinstance(_last_results, list) and _last_results:
                    _results_lists.append(_last_results)
            for _results_list in _results_lists:
                for _vr in _results_list:
                    _vid = _vr.get("id")
                    # 2026-09-06 audit: surface FAILED AND SKIPPED entries
                    # that carry a non-empty actual_result. SKIPPED entries
                    # that came from a hard BLOCK (e.g. binary_freshness
                    # pre-flight) carry their reason in actual_result —
                    # without this branch the operator sees the count but
                    # not the reason, and the Feishu card "⏭ 跳过 VP"
                    # section only renders id+title.
                    if not _vid or _vr.get("status") not in ("FAILED", "SKIPPED", "BLOCKED"):
                        continue
                    _ar = _stringify_evidence(
                        _vr.get("actual_result")
                    ).strip()
                    if _ar:
                        failure_details_by_id[_vid] = {
                            "actual_result": _ar[:MAX_ACTUAL_RESULT_LEN],
                            "evidence_tail": _stringify_evidence(
                                _vr.get("evidence")
                            )[:MAX_EVIDENCE_TAIL_LEN],
                        }
    except Exception:
        # Defensive: a corrupt report file must not break /progress.
        pass

    pending_vps: List[str] = [
        vp_id
        for vp_id in plan_index.keys()
        if vp_id not in terminal and vp_id not in running_vp_ids
    ]

    current_vp_payload: Optional[dict] = None
    # 2026-12-27: a retired VP is never really running, so it must not
    # be named as the in-flight one either.
    if in_flight and in_flight not in _obsolete_vp_ids:
        vp_meta = plan_index.get(in_flight, {})
        current_vp_payload = {
            "id": in_flight,
            "title": vp_meta.get("title", ""),
            "started_at": _read_latest_vp_start(plan_dir, in_flight),
        }

    # Counts: the dashboard keys on ``in_progress`` (1 if and only
    # if a VP is mid-flight) and on the lengths of the index lists
    # for the rest. ``skipped`` is exposed separately so the
    # progress bar can show a distinct segment without re-deriving
    # it from the plan.
    completed_set = set(completed_vps)
    failed_set = set(failed_vps)
    skipped_set = set(skipped_vps)
    vps: List[Dict[str, Any]] = []
    for vp_id, vp_meta in plan_index.items():
        if vp_id in completed_set:
            status = "completed"
        elif vp_id in failed_set:
            status = "failed"
        elif vp_id in skipped_set:
            status = "skipped"
        elif vp_id in running_vp_ids:
            status = "running"
        else:
            status = "pending"
        entry: Dict[str, Any] = {
            "id": vp_id,
            "title": vp_meta.get("title", ""),
            "status": status,
            "started_at": vp_starts.get(vp_id),
            "method": vp_meta.get("method", ""),
            "layer": vp_meta.get("layer", ""),
        }
        # 2026-12-26: 这条结论**属于哪一轮**、**是什么时候判出来的**。
        #
        # 操作者看到「5 个失败 VP」时问的正是「这些是**陈旧**的结论还是
        # **本轮**刚跑出来的结论」。轮次号答不了这个问题 —— 同一轮被重启
        # 打断后续跑时，失败结论与正在跑的那一批**轮次号是同一个**。判定
        # 时间才答得了：它比打断时刻早，说明这条结论是打断之前留下的。
        #
        # 取值来自裁决表（``verdicts_by_id``）—— 与失败桶、失败原因**同一个
        # 源**，不会两处答案。
        #
        # **缺省而不是 ``None``**：旧结论没有这两个字段，缺省就是「不知道」，
        # 卡片与前端照旧显示 —— 不许为一个没有时间戳的旧结论编一个时间。
        verdict = verdicts_by_id.get(vp_id)
        if isinstance(verdict, dict):
            round_no = verdict.get(VERDICT_ROUND_FIELD)
            if isinstance(round_no, bool):
                round_no = None
            elif isinstance(round_no, str):
                round_no = round_no.strip()
                round_no = int(round_no) if round_no.isdigit() else None
            if isinstance(round_no, int):
                entry["verdict_round"] = round_no
            recorded_at = verdict.get(VERDICT_RECORDED_AT_FIELD)
            if isinstance(recorded_at, str) and recorded_at.strip():
                entry["verdict_recorded_at"] = recorded_at.strip()
        # 2026-12-30：判定覆盖之后，**显示出来的结论**是判定给的。
        #
        # ``verdict_round`` / ``verdict_recorded_at`` 说的是**原始裁决**
        # （Phase 2 执行器写的那一条），它们一个字都不改 —— 那是另一个
        # 事实，抹掉它就没人能回答「这条原始裁决是哪一轮跑出来的」。
        #
        # 判定自己的轮次与时间另起两个字段：它们回答的是「**显示出来的**
        # 这个结论是哪一轮、什么时候判的」。操作者问的是这个
        # （2026-12-26 的原话：「到底是陈旧的信息还是现在实打实的信息」）。
        if _judged is not None and vp_id in (_judged.get("buckets") or {}):
            entry["judgment_round"] = _judged.get("round")
            _judged_at = _judged.get("recorded_at")
            if isinstance(_judged_at, str) and _judged_at.strip():
                entry["judgment_recorded_at"] = _judged_at.strip()
        # Attach the failure reason for failed VPs.
        #
        # 2026-10-23: the reason comes from the **same source as the
        # bucket** — the verdict table (``plan_verification.verdicts``,
        # read through ``_verdicts_by_vp_id``). ``verification_report.
        # json`` is only a fallback for the rows that predate the
        # verdict table (and for verdicts that carry no reason at
        # all). The two used to be independent, and the report is
        # rewritten by later judging rounds — a plan whose report had
        # been rewritten to "17 PASSED" still had 11 failures in the
        # bucket, so the card showed a bare ``🔴 [VP-001] · 标题``
        # with no reason at all.
        #
        # 2026-12-30: when the bucket came from the **judgment**, the
        # reason comes from the judgment too — same source as the
        # bucket, the rule that has been in force since 2026-10-23.
        # The verdict table is the fallback (the judgment wrote no
        # reason), and the report is the fallback of the fallback.
        if status == "failed":
            reason, evidence_tail = _verdict_failure_reason(
                verdicts_by_id.get(vp_id)
            )
            details = failure_details_by_id.get(vp_id, {})
            _judged_reason = (
                (_judged.get("reasons") or {}).get(vp_id)
                if _judged is not None else None
            )
            if _judged_reason:
                reason = _judged_reason
            if not reason:
                reason = details.get("actual_result", "")
            if not evidence_tail:
                evidence_tail = details.get("evidence_tail", "")
            if reason:
                entry["actual_result"] = reason
            if evidence_tail:
                entry["evidence_tail"] = evidence_tail
        vps.append(entry)

    in_progress_count = len(running_vp_ids)
    counts = {
        "total": len(plan_index),
        "completed": len(completed_vps),
        "failed": len(failed_vps),
        "skipped": len(skipped_vps),
        "in_progress": in_progress_count,
        "pending": len(pending_vps),
    }

    # The three lifecycle fields — status, round and stop reason — are
    # owned by ``plan_verification``: the row
    # ``GET /api/verification/{id}/status`` reads (architecture decision
    # point 2 — consumers read only authoritative values).
    #
    # Until 2026-11-04 this read the in-memory dict first and fell back
    # to ``PlanState.get_state()["verification"]`` — the
    # ``plan_routing.verification`` MIRROR column: a copy the
    # verification loop used to write on its way past.  The mirror
    # stopped receiving writes (architecture decision point 3), so that
    # fallback could only answer with a stale value — a plan whose
    # authoritative row said "passed / round 2" reported whatever the
    # mirror last held.  This was the mirror's last reader.
    #
    # ``sm is None`` — no state database at all — keeps the PlanState
    # fallback: there is no authoritative row to read, and the plan
    # state is then the only thing that knows anything.
    #
    # ``stop_reason`` in particular: 2026-09-19 added it to the payload
    # so clients can tell *why* a loop ended (the notifier's header
    # resolver keys on ``stop_reason == "max_rounds_reached"``), and
    # the authoritative value has always been the
    # ``plan_verification.verification_stop_reason`` column.
    verification_status: Optional[str] = None
    verification_round: Optional[int] = None
    stop_reason: Optional[str] = None
    if sm is not None:
        _conn, routing_repo, _execution, _verification_repo, _artifact = sm
        record = verification_row if isinstance(verification_row, dict) else {}
        # /status reads the same row and normalizes the same way: the
        # two endpoints must not answer the same question two ways.
        verification_status = _normalize_verification_status(
            record.get("verification_status") or "not_started"
        )
        verification_round = record.get("round", 0)
        stop_reason = record.get("verification_stop_reason")
        # A plan whose phase says "verification is running" IS running:
        # the round row is stamped when the round *ends*, the phase is
        # what says one is in flight.  Same rule as /status.
        try:
            route = (
                routing_repo.current(plan_id)
                if routing_repo is not None
                else None
            )
        except Exception:
            route = None
        if (
            isinstance(route, dict)
            and route.get("current_phase") == "verification_running"
        ):
            verification_status = "running"
        # The read side of "an ended plan is not still verifying": a
        # plan whose phase is terminal has ended, so a row that still
        # says "running" is the half that is wrong.  The rule is the
        # one the writer uses (see ``plan_state``), so a read and a
        # write cannot answer differently about one plan.
        verification_status, stop_reason = normalized_verification_verdict(
            str((route or {}).get("current_phase") or ""),
            verification_status,
            stop_reason,
            verification_in_flight=_server._plan_verification_in_flight(
                plan_id
            ),
        )
    else:
        try:
            ps = _server.PlanState(plan_dir)
            v = ps.get_state().get("verification", {}) or {}
            verification_status = v.get("status", "not_started")
            verification_round = v.get("round", 0)
            stop_reason = v.get("stop_reason")
        except Exception:
            verification_status = "not_started"
            verification_round = 0

    # ``current_vp`` above answers "which VP is executing". This answers
    # "what is the round doing when none is" — planning, judging,
    # summarizing. Additive on purpose: several tests pin ``current_vp``'s
    # existing semantics (including its being None outside a VP), and the
    # card needs both. Gated on the round being live so a terminal plan's
    # payload is byte-for-byte what it was before.
    round_activity: Optional[dict] = None
    if str(verification_status or "").lower() in ("running", "in_progress"):
        try:
            round_activity = _verification_round_activity(
                running_vp_ids, _latest_activity, _latest_judgment,
                _latest_vp_event,
                # ``plan_index`` was read from disk earlier in this
                # same request and already carries each VP's title
                # (it is what ``current_vp_payload`` reads at
                # line ~1828). Handing it over keeps the sub-step as
                # namable as the in-flight VP without a second read.
                {
                    vid: (vp or {}).get("title") or ""
                    for vid, vp in plan_index.items()
                },
                # The round's pre-flight stage, from the same single
                # pass over the same log: the merge audit is running
                # right now, and the card has to say so.
                stage=_latest_stage,
            )
        except Exception:
            _server.logger.exception(
                "[verification_progress] round_activity failed plan=%s", plan_id,
            )

    # The plan's outstanding human decisions.  The same block the plan
    # summary and the execution progress carry, so a consumer that
    # polls the progress endpoints reads the same shape it reads from
    # the summary.  Imported here rather than at module scope:
    # ``routes.plans`` reaches back into the sibling route modules,
    # and a module-level import between them would be a cycle.
    from routes.plans import _pending_decisions_block

    # The envelope: the same snapshot every other outlet renders.  The
    # frontend polls this endpoint, so a poller that cannot compare its
    # answer with the card's cannot notice that they differ.
    rendered = plan_status.render_status(
        _verification_snapshot(plan_id), "verification",
    )

    return {
        **rendered,
        "plan_id": plan_id,
        "verification_status": verification_status,
        "verification_round": verification_round,
        "stop_reason": stop_reason,
        "current_vp": current_vp_payload,
        "activity": round_activity,
        "completed_vps": completed_vps,
        "failed_vps": failed_vps,
        "skipped_vps": skipped_vps,
        "pending_vps": pending_vps,
        "vps": vps,
        # Always present — an empty block means "nothing is
        # outstanding", which is an answer, not a missing key.
        "pending_decisions": _pending_decisions_block(plan_id),
        # 2026-09-11 plan v12 (cards.py repair_tasks):
        # ``repair_tasks`` comes from two layers — first the in-memory
        # ``_verification_state`` (live, may be empty after server
        # restart), then the on-disk
        # ``plans/{id}/verification_repair_tasks.json`` snapshot (set
        # by :func:`_run_auto_verification_loop` after each round).
        # The disk version wins when present because it survives
        # server restarts; the in-memory fallback covers the brief
        # window between orchestrator write and disk flush.
        "repair_tasks": _load_repair_tasks_for_progress(plan_id),
        # 2026-09-14: parents the repair-phase judge
        # split into sub-VPs. Rendered on the card so a round with no
        # repair tasks reads as "拆分了 VP" rather than as a silent
        # no-op; durable because it is derived from
        # ``verification_plan.json`` (``superseded_by``).
        "vp_splits": _load_vp_splits_for_progress(plan_id),
        # L1/L2/L3 layer concept was removed 2026-06-13. These
        # two keys are kept in the response shape for backward
        # compat with older API consumers (the bridge card builder
        # ignores them; dashboards that read them get empty values).
        "current_layer": None,
        "layer_summaries": {},
        "counts": counts,
        # 2026-12-22: the round's **cross-round reuse judgement** — which
        # verification points it took from the previous round and which
        # ones it runs again, each with a normalised reason.  It is
        # ``None`` when the round has not judged yet (the first round has
        # no previous round to reuse from).
        #
        # 2026-12-27: it is also ``None`` when the judgement belongs to
        # **another** round.  The judgement is written by the executor's
        # pre-flight, i.e. after the round has started — until then the
        # column still holds the *previous* round's numbers, and serving
        # them put two different rounds on one card (「当前轮次：round 1」
        # next to last round's reuse numbers).  The judgement is only
        # true for the round that produced it.
        "reuse": _reuse_for_current_round(
            progress.get("reuse"), verification_round
        ),
        "last_updated_at": progress.get("updated_at"),
    }


def _load_vp_splits_for_progress(plan_id: str) -> List[Dict[str, Any]]:
    """Return the VP splits visible on the progress payload / Feishu card.

    2026-09-14: when the repair-phase judge decides a
    VP is too big, the VP is *split* rather than repaired — the card must
    show which VPs were split, into what, and why. Otherwise
    the round's missing repair tasks look like a silent no-op.

    Primary source is ``verification_plan.json`` itself: the splitter
    stamps the parent with ``superseded_by`` + ``split_reason`` and
    inserts the children right after it, so the split is durable across
    restarts without a new artifact. The in-memory
    ``_verification_state[plan_id]["vp_splits"]`` record (written by the
    auto-loop right after the round) fills in the judge's ``hint`` and is
    the only source while a plan file write is still in flight.

    Returns ``[]`` when nothing was split — the common case.
    """
    out: List[Dict[str, Any]] = []
    seen: set = set()
    plan_file = _server._plan_dir(plan_id) / MACHINE_PLAN_FILENAME
    try:
        if plan_file.exists():
            with open(plan_file, "r", encoding="utf-8") as f:
                data = json.load(f)
            entries = data
            if isinstance(data, dict):
                entries = (
                    data.get("verification_points")
                    or data.get("vps")
                    or []
                )
            for entry in entries or []:
                if not isinstance(entry, dict):
                    continue
                children = entry.get("superseded_by")
                if not isinstance(children, list) or not children:
                    continue
                parent_id = str(entry.get("id", "") or "")
                if not parent_id or parent_id in seen:
                    continue
                seen.add(parent_id)
                out.append({
                    "vp_id": parent_id,
                    "title": entry.get("title", ""),
                    "child_vp_ids": [str(c) for c in children],
                    "reason": entry.get("split_reason", ""),
                    "hint": entry.get("split_hint", ""),
                })
    except (OSError, json.JSONDecodeError):
        out = []
    mem_state = _server._legacy_round_record(plan_id) or {}
    for record in mem_state.get("vp_splits") or []:
        if not isinstance(record, dict):
            continue
        vp_id = str(record.get("vp_id", "") or "")
        if not vp_id:
            continue
        if vp_id in seen:
            # Enrich the plan-derived record with the judge's hint.
            for existing in out:
                if existing["vp_id"] == vp_id and not existing.get("hint"):
                    existing["hint"] = record.get("hint", "")
                    existing["reason"] = (
                        existing.get("reason") or record.get("reason", "")
                    )
            continue
        seen.add(vp_id)
        out.append({
            "vp_id": vp_id,
            "title": "",
            "child_vp_ids": [
                str(c) for c in (record.get("child_vp_ids") or [])
            ],
            "reason": record.get("reason", ""),
            "hint": record.get("hint", ""),
        })
    return out


def _load_repair_tasks_for_progress(plan_id: str) -> List[Dict[str, Any]]:
    """Return the accumulated repair_tasks for ``verification_progress``.

    Three-layer read (2026-09-11 plan v12 + 2026-09-12 RP-* persistence
    fix):

    1. In-memory ``_verification_state[plan_id]["repair_tasks"]`` (live,
       may be empty after server restart or when the round generated
       zero tasks).
    2. On-disk ``plans/{id}/verification_repair_tasks.json`` snapshot.
       Supports BOTH the legacy v1 schema (``{round, tasks}``) and
       the new v2 round-accumulation schema (``{rounds: [...]}``);
       v2 reads aggregate tasks from EVERY recorded round, deduping
       by ``id`` and preferring the latest copy so an empty round N
       does not erase round N-1's pending RP-* tasks.
    3. State-machine ``plan_tasks`` rows whose ``task_group`` starts
       with ``repair`` (the orchestrator's authoritative write path —
       survives even when the on-disk JSON file is missing or
       truncated). This is the layer that answers the open question
       directly: prior repair tasks are NEVER deleted or overwritten.

    Layer 3 wins because it is the only source that always reflects
    the truth in the framework's primary state-machine store.
    Layers 1 + 2 fill gaps before the state.db row is committed.

    Returns an empty list when no source has data.
    """
    out: List[Dict[str, Any]] = []
    seen_ids: set = set()

    def _append_tasks(tasks: Any) -> None:
        if not isinstance(tasks, list):
            return
        for t in tasks:
            if not isinstance(t, dict):
                continue
            tid = str(t.get("id", ""))
            if tid and tid in seen_ids:
                continue
            if tid:
                seen_ids.add(tid)
            out.append(t)

    # 1) Disk snapshot — preferred over in-memory.
    try:
        rt_path = _server._plan_dir(plan_id) / "verification_repair_tasks.json"
        if rt_path.exists():
            with rt_path.open("r", encoding="utf-8") as rf:
                rt_data = json.load(rf)
            if isinstance(rt_data, dict):
                # v2 schema — accumulate across rounds so an empty
                # round N does NOT erase round N-1's RP-* entries.
                rounds = rt_data.get("rounds")
                if isinstance(rounds, list):
                    # Walk rounds in order so the LATEST copy of a
                    # task wins (a later round may have refreshed
                    # status, title, or acceptance_criteria).
                    for entry in rounds:
                        if not isinstance(entry, dict):
                            continue
                        _append_tasks(entry.get("tasks"))
                else:
                    # v1 legacy schema — single top-level ``tasks``.
                    _append_tasks(rt_data.get("tasks"))
    except Exception:
        # Corrupt file → fall through to in-memory.
        pass

    # 2) In-memory — fills gaps when disk snapshot was for a prior
    # round and the live round has generated a fresh list.
    #
    # 2026-11-20 (VP-013): the in-memory round's record lives in the
    # legacy table, and the reader goes through the ladder — so a
    # record that a legacy writer filed in the old place is still
    # found.
    try:
        mem = _server._legacy_round_record(plan_id) or {}
        mem_tasks = mem.get("repair_tasks")
        if isinstance(mem_tasks, list):
            _append_tasks(mem_tasks)
    except Exception:
        pass

    # 3) state.db.plan_tasks rows whose task_group starts with
    # "repair" — authoritative, survives any disk-side wipe or
    # orchestrator write to the wrong DB. The orchestrator stamps
    # ``task_group="repair-round-N"`` (v9 refactor) on every repair
    # task written via ``add_task``; legacy RP-* rows from pre-v9
    # also match because they share the same prefix convention.
    try:
        from state_machine.db.connection import open as _open_db
        from state_machine.db.schema import migrate as _migrate
        from state_machine.repositories.plan_task_repository import (
            PlanTaskRepository,
        )
        sm_conn = _open_db(_server._state_db_path())
        try:
            _migrate(sm_conn)
            for row in PlanTaskRepository(sm_conn).iter_by_task_group_prefix(
                plan_id, "repair",
            ):
                if not isinstance(row, dict):
                    continue
                # Normalise to the same shape the readers expect:
                # {id, title, description, status, task_group, round,
                # failed_vp_id, ...}.
                _append_tasks([row])
        finally:
            try:
                sm_conn.close()
            except Exception:
                pass
    except Exception:
        # state.db unavailable — layers 1 + 2 are still authoritative
        # for the round that just ran.
        pass

    return out


@router.get("/api/verification/{plan_id}/progress")
def get_verification_progress(plan_id: str):
    """Get VP-granularity + layer-granularity verification progress.

    Returns 404 if the executor hasn't written a progress state
    file yet (``verification_progress_state.json`` absent under
    ``plan_dir``) — the dashboard falls back to ``/status`` in that
    case. Otherwise the response is the same shape whether the
    in-memory ``_verification_state`` is populated or the server
    was just restarted: the live state lives on disk in
    ``verification_progress_state.json`` (one write per
    ``vp_status_changed`` event), so cross-process recovery is
    automatic.

    Schema::

        {
          "plan_id": str,
          "verification_status": str,           # "running" | "passed" | ...
          "verification_round": int,
          "stop_reason": Optional[str],         # why the loop ended, e.g.
                                                # "max_rounds_reached" /
                                                # "same_failure_repeated_after_max_attempts"
                                                # (2026-09-19)
          "current_vp": {                       # None when no VP in flight
            "id": str,
            "title": str,
            "started_at": Optional[str]
          },
          "completed_vps": [str, ...],
          "failed_vps": [str, ...],
          "skipped_vps": [str, ...],
          "pending_vps": [str, ...],
          "current_layer": None,                # legacy field, always None
          "layer_summaries": {},                # legacy field, always empty
          "counts": {
            "total": int, "completed": int, "failed": int,
            "skipped": int, "in_progress": int, "pending": int
          },
          "last_updated_at": Optional[str]
        }
    """
    plan_dir = _server._plan_dir(plan_id)
    if not plan_dir.exists():
        raise HTTPException(404, {"error": "Plan not found", "detail": "The requested plan does not exist."})
    return _build_verification_progress(plan_id)


@router.get("/api/verification/{plan_id}/repair_tasks")
def get_verification_repair_tasks(plan_id: str):
    """Get repair tasks generated by the verification cycle.

    2026-09-11 plan v12 (cards.py repair_tasks): reads the on-disk
    ``plans/{id}/verification_repair_tasks.json`` snapshot first
    (survives server restart), then falls back to the in-memory
    ``_verification_state[plan_id]["repair_tasks"]`` for the live
    round's freshly generated list.
    """
    plan_dir = _server._plan_dir(plan_id)
    if not plan_dir.exists():
        raise HTTPException(404, {"error": "Plan not found", "detail": "The requested plan does not exist."})

    tasks: List[Dict[str, Any]] = []
    seen_ids: set = set()

    def _append_tasks(items: Any) -> None:
        if not isinstance(items, list):
            return
        for t in items:
            if not isinstance(t, dict):
                continue
            tid = str(t.get("id", ""))
            if tid and tid in seen_ids:
                continue
            if tid:
                seen_ids.add(tid)
            tasks.append(t)

    # 1) Disk snapshot (preferred — survives restart). 2026-09-12
    # plan: support v2 round-accumulation schema (aggregate across
    # rounds, dedupe by id) AND legacy v1 single-round schema.
    try:
        rt_path = plan_dir / "verification_repair_tasks.json"
        if rt_path.exists():
            with rt_path.open("r", encoding="utf-8") as rf:
                rt_data = json.load(rf)
            if isinstance(rt_data, dict):
                rounds = rt_data.get("rounds")
                if isinstance(rounds, list):
                    for entry in rounds:
                        if not isinstance(entry, dict):
                            continue
                        _append_tasks(entry.get("tasks"))
                else:
                    _append_tasks(rt_data.get("tasks"))
    except Exception:
        pass

    # 2) In-memory (fills gaps for live round).
    #
    # ``or {}``: a plan with no live round has no record at all, and the
    # ladder answers that with ``None``.  The read is a lookup, not a
    # claim that the record exists — a missing record means "nothing in
    # memory", and the disk snapshot above is still worth reading.
    state = _server._legacy_round_record(plan_id) or {}
    _append_tasks(state.get("repair_tasks") or [])

    # 3) state.db.plan_tasks rows whose task_group starts with
    # "repair" — authoritative layer that survives disk wipes
    # (mirrors the third layer in
    # :func:`_load_repair_tasks_for_progress`).
    try:
        from state_machine.db.connection import open as _open_db
        from state_machine.db.schema import migrate as _migrate
        from state_machine.repositories.plan_task_repository import (
            PlanTaskRepository,
        )
        sm_conn = _open_db(_server._state_db_path())
        try:
            _migrate(sm_conn)
            for row in PlanTaskRepository(sm_conn).iter_by_task_group_prefix(
                plan_id, "repair",
            ):
                if isinstance(row, dict):
                    _append_tasks([row])
        finally:
            try:
                sm_conn.close()
            except Exception:
                pass
    except Exception:
        # state.db unavailable — layers 1 + 2 still authoritative
        # for the round that just ran.
        pass

    formatted = []
    for task in tasks:
        formatted.append({
            "id": task.get("id", ""),
            "title": task.get("title", ""),
            "description": task.get("description", ""),
            "test_command": task.get("test_command", ""),
            "failure_reason": task.get("failure_reason", ""),
        })

    return {"tasks": formatted}


# ---------------------------------------------------------------------------
# What a stop leaves behind (2026-10-20)
# ---------------------------------------------------------------------------

#: The report the repair chain reads. Its per-VP key is
#: ``verification_results`` — NOT ``verification_points``, which belongs
#: to ``verification_plan.json`` (see
#: ``verification/verification_report_reader.py``, which reads this key
#: and nothing else).
_REPORT_FILENAME = "verification_report.json"

#: The plan's VP list — the universe a round's verdicts are drawn from.
#:
#: The filename itself is :data:`plan_artifacts.MACHINE_PLAN_FILENAME`, imported
#: at the top of this module. It used to be copied here as
#: ``_VP_PLAN_FILENAME``, which gave "what is this file called" two answers.


def _load_report(plan_dir: Path) -> Dict[str, Any]:
    """The plan's verification report, or ``{}`` when it is unusable.

    A missing report is the NORMAL case for a round that has not closed
    yet (the report is written at round close); a corrupt one is the
    abnormal case. Both degrade to ``{}`` — the snapshot's job is to
    ADD the round's verdicts, and it can do that on top of an empty
    document. A torn report must not cost the round its verdicts.
    """
    report_path = Path(plan_dir) / _REPORT_FILENAME
    try:
        with open(report_path, "r", encoding="utf-8") as f:
            data = json.load(f)
    except FileNotFoundError:
        return {}
    except (OSError, ValueError, UnicodeDecodeError):
        # ``ValueError`` covers ``json.JSONDecodeError``.
        return {}
    return data if isinstance(data, dict) else {}


def _verdict_vp_id(verdict: Any) -> str:
    """The VP a verdict belongs to (``""`` when it names none).

    The executor writes ``vp_id`` (``verification_executor.py``);
    older rows and hand-written fixtures use ``id``. Both spellings are
    accepted so a snapshot never drops a verdict over a key name.
    """
    if not isinstance(verdict, dict):
        return ""
    for key in ("vp_id", "id"):
        value = verdict.get(key)
        if value:
            return str(value)
    return ""


def _round_vp_ids(
    plan_dir: Path, extra: Optional[List[str]] = None,
) -> List[str]:
    """Every VP the round was working on, in plan order.

    The VP list in ``verification_plan.json`` is the universe; the
    in-flight sub-agents (``extra``) are folded in because a plan whose
    VP list has not been written yet can still have VPs running.
    """
    ids: List[str] = []
    seen = set()
    try:
        with open(
            Path(plan_dir) / MACHINE_PLAN_FILENAME, "r", encoding="utf-8",
        ) as f:
            plan_data = json.load(f)
    except (OSError, ValueError, UnicodeDecodeError):
        plan_data = {}
    if isinstance(plan_data, dict):
        for vp in plan_data.get("verification_points") or []:
            vp_id = str(vp.get("id") or "") if isinstance(vp, dict) else ""
            if vp_id and vp_id not in seen:
                seen.add(vp_id)
                ids.append(vp_id)
    for vp_id in extra or []:
        if vp_id and vp_id not in seen:
            seen.add(vp_id)
            ids.append(vp_id)
    return ids


def _persist_round_snapshot(
    plan_id: str,
    plan_dir: Path,
    round_n: int,
    verdicts: List[Dict[str, Any]],
) -> Dict[str, Any]:
    """Write the round's verdicts into ``verification_report.json``.

    Why this exists
    ---------------
    The report was written only when a round closed NORMALLY. A round
    that the operator stopped never wrote one, so the two consumers of
    the report saw nothing: the repair chain
    (``verification/verification_report_reader.py`` → ``extract_failed_vps``)
    found no failures to repair, and the plan's directory looked exactly
    like a plan that had never been verified. The stop threw the round's
    verdicts away.

    The snapshot closes that gap by writing the verdicts the round had
    already reached — the ones the executor persisted per VP — into the
    report, under the key the reader actually reads.

    It MERGES, it does not rewrite:

    * ``verification_results`` is merged by VP id. An entry that is
      already there keeps its place and its ``title`` (the report's own
      copy of the VP title is better than anything this function could
      invent) while its verdict is refreshed; a VP with no entry yet is
      appended.
    * ``execution_profile`` / ``rounds`` / ``requirement_deviations`` /
      ``round1_stable_vps`` are left exactly as they were — they belong
      to the round that wrote them, and the snapshot knows nothing about
      them.
    * ``_metadata`` is refreshed: ``current_round`` names the round the
      verdicts belong to, ``generated_at`` says when the snapshot was
      taken.

    The write is atomic (tempfile + ``os.replace``), so a reader never
    sees a half-written report — and a write that fails leaves the
    previous report intact rather than a truncated one.
    """
    report = _load_report(plan_dir)

    existing = report.get("verification_results")
    results: List[Any] = list(existing) if isinstance(existing, list) else []
    index_by_id: Dict[str, int] = {}
    for position, entry in enumerate(results):
        if isinstance(entry, dict) and entry.get("id"):
            index_by_id[str(entry["id"])] = position

    for verdict in verdicts or []:
        vp_id = _verdict_vp_id(verdict)
        if not vp_id:
            continue
        reasons = verdict.get("reasons") or []
        if isinstance(reasons, str):
            reasons = [reasons]
        evidence = verdict.get("evidence")
        entry: Dict[str, Any] = {
            "id": vp_id,
            "status": str(verdict.get("status") or ""),
            "title": "",
            "actual_result": "; ".join(str(reason) for reason in reasons),
            "evidence": json.dumps(
                evidence if evidence is not None else {},
                ensure_ascii=False,
            ),
        }
        position = index_by_id.get(vp_id)
        if position is None:
            index_by_id[vp_id] = len(results)
            results.append(entry)
            continue
        previous = results[position]
        if isinstance(previous, dict):
            entry["title"] = str(previous.get("title") or "")
        results[position] = entry

    report["verification_results"] = results

    metadata = report.get("_metadata")
    metadata = dict(metadata) if isinstance(metadata, dict) else {}
    metadata["current_round"] = int(round_n)
    metadata["generated_at"] = datetime.now().isoformat()
    report["_metadata"] = metadata

    # ``verification_persistence.update_report`` injects an empty
    # ``execution_profile`` when a writer omits it, because the bridge
    # UI keys on the field being present. A snapshot that creates the
    # report from scratch must not produce a shape the other writer
    # would never produce.
    if not isinstance(report.get("execution_profile"), dict):
        report["execution_profile"] = {}

    from utils.atomic_io import atomic_write_json
    atomic_write_json(
        Path(plan_dir) / _REPORT_FILENAME, report, logger=_server.logger,
    )
    _server.logger.info(
        "[stop_verification] persisted round snapshot plan=%s round=%s "
        "verdicts=%d", plan_id, round_n, len(results),
    )
    return report


def _interrupted_task_rows(
    vp_ids: List[str], *, reason: str = "user_stopped"
) -> List[Dict[str, Any]]:
    """The rows a paused round owes.

    A task the stop cut short is **interrupted**, never **failed**.
    The difference is the whole point of a pause: an interrupted task
    is work a later ``/start`` still owes and will do, while a failed
    one is work the plan has been told will not happen.  Writing
    ``failed`` here would tell the operator that the round's work was
    written off when it was only put down for a moment — and the resume
    would then skip it.

    The reason travels with the row: the checkpoint says why the round
    was interrupted, and a row that disagrees with it is a lie inside
    the document (see :func:`_interrupted_tasks_with_reason`).
    """
    return [
        {
            "task_id": str(vp_id),
            "status": "interrupted",
            "phase": "verification",
            "session_id": None,
            "strategy": "verification_round_resume",
            "reason": reason,
        }
        for vp_id in (vp_ids or [])
    ]


def _stop_verification_worker(plan_id: str) -> bool:
    """Stop the plan's verification worker process, if it has one.

    A thread cannot be killed: a stop could only ask it to stop, and a
    round wedged in a syscall would keep running (and keep spending)
    after the operator pressed stop.  A child process can be signalled,
    so the stop is a real stop: SIGTERM first, SIGKILL when the term is
    ignored, and the process group — the child leads its own session,
    so one signal reaches everything it started.

    2026-11-20 (VP-013): the group is found by the **token on the
    child's command line**, not by a remembered pid.  A pid is not an
    identity: pids are recycled, so a pid read out of a record may
    belong to a stranger by the time the signal goes out, and killing
    that stranger is the worst thing this function could do.  The token
    is written into the command line of the process it belongs to, and
    the command line stays readable from the process table — so the
    group is *found*, and the kill is aimed at something that is
    provably the round's own.

    The handle's own process is the fallback: it is the one process the
    parent started and therefore the one process whose pid cannot have
    been recycled under it.

    Returns whether a worker was signalled.  A plan whose round runs
    in-process has no worker, and that is not an error.
    """
    handle = _server._verification_handle(plan_id)
    if not isinstance(handle, dict):
        return False
    process = handle.get("process")
    if process is None:
        return False
    token = str(handle.get("token") or "").strip()
    try:
        if process.poll() is not None:
            # Already gone: signalling it now would signal a recycled
            # pid, which is somebody else's process.
            return False
    except Exception:  # noqa: BLE001 — a poll that fails says nothing
        return False

    try:
        import executor_runtime
    except Exception:  # noqa: BLE001 — the runtime is always there
        _server.logger.exception(
            "[stop_verification] the executor runtime could not be "
            "imported plan=%s", plan_id,
        )
        return False

    plan_dir = _server._plan_dir(plan_id)
    signalled = False

    # 2026-11-20 (VP-013): the group is found BY THE TOKEN.  This is
    # the identity the round writes on its own command line, and the
    # process table is the only place that still holds it once the
    # child is gone.
    if token:
        try:
            killed = executor_runtime.kill_group_by_token(
                token,
                plan_dir=plan_dir,
                plan_id=plan_id,
                epoch=int(handle.get("epoch") or 0),
            )
        except Exception:  # noqa: BLE001 — the kill must not take the stop down
            _server.logger.exception(
                "[stop_verification] the worker's process group could not "
                "be found by its token plan=%s", plan_id,
            )
            killed = 0
        if killed:
            signalled = True

    # The fallback: the process the parent started, and the group the
    # kernel gave it.  The group travels with the HANDLE — the record
    # holds the five fields a reader needs, and the group is the
    # kernel's own answer, so it is asked of the handle.
    #
    # 2026-11-20 (VP-013): the runtime's own kill chain is used when
    # the handle is there — it is the chain that hands the handle's
    # process group down to the signals, and the group is what reaches
    # everything the round started.
    worker_handle = _server._verification_worker_handle(plan_id)
    pgid = 0
    try:
        pgid = int(getattr(worker_handle, "pgid", 0) or 0)
    except (TypeError, ValueError):
        pgid = 0
    try:
        if worker_handle is not None:
            executor_runtime.kill_escalating(worker_handle)
        else:
            executor_runtime.kill_process_escalating(
                process,
                plan_dir=plan_dir,
                token=token,
                epoch=int(handle.get("epoch") or 0),
                plan_id=plan_id,
                pgid=pgid or None,
            )
        signalled = True
    except Exception:  # noqa: BLE001 — the kill must not take the stop down
        _server.logger.exception(
            "[stop_verification] the verification worker could not be "
            "killed plan=%s", plan_id,
        )
    return signalled


# ---------------------------------------------------------------------------
# The verification worker: the round's executor, as a child process
# ---------------------------------------------------------------------------
#
# 2026-11-13 (process facts first).  A verification round used to run
# in a **thread** of the backend process.  A thread cannot be killed
# and it has no exit status, so the two questions the rest of the
# system kept asking — "is the round still running?" and "how did the
# round end?" — had to be *inferred*: from a heartbeat that stopped,
# from a log that went quiet.  An inference is not a fact, and an
# inference goes stale.
#
# The round now runs in a **child process** (``verification_worker``).
# The parent asks the child with ``Popen.poll()`` / ``waitpid`` and
# gets an exit code or a signal — the kernel's own answer.  Everything
# the child learned about the round travels back as **facts**
# (``executor_facts``), and the parent applies them: the child has no
# business writing the plan's state.
#
# The three pieces below are the parent's side of that contract:
# :func:`spawn_verification_worker` starts the child and files its
# handle, :func:`wait_verification_worker` waits for it, and
# :func:`pump_verification_facts` applies what the child reported.

#: The backend package root — the directory the worker is started in.
#:
#: It comes from the backend process (``server._BACKEND_DIR``) rather
#: than from this file's own path: a route module may be extracted into
#: a package one directory deeper, and a root derived from ``__file__``
#: would then point at the wrong place while still looking correct.
#: ``server._BACKEND_DIR`` is the same directory on every machine that
#: checks the tree out.
def _backend_dir() -> Any:
    """The directory the worker is started in."""
    return _server._BACKEND_DIR

#: Which executor this deployment runs the round with.
#:
#: ``legacy`` keeps the old in-process round, ``subprocess`` forces the
#: child, and ``auto`` — the default — hands a plan that HAS a
#: verification plan to the child.  A plan without one has no round to
#: hand over, so it keeps the in-process round.
_ENV_EXECUTOR = "PDT_VERIFICATION_EXECUTOR"


def _verification_executor_mode() -> str:
    """Which executor this deployment runs a verification round with."""
    raw = str(os.environ.get(_ENV_EXECUTOR, "") or "").strip().lower()
    if raw in ("legacy", "inline", "thread"):
        return "legacy"
    if raw in ("subprocess", "worker", "process"):
        return "subprocess"
    return "auto"


def _running_under_pytest() -> bool:
    """Whether this process is a pytest session.

    The PRD asks for exactly this split: "lifecycle tests run in-process
    by default (the same state machine, no fork); only a few e2e tests
    start a real process".  A pytest session's plans are fixtures — a
    real child process would run the real engine against them — so the
    suite keeps the in-process round unless it asks for the child
    explicitly (``PDT_VERIFICATION_EXECUTOR=subprocess``).
    """
    import sys

    if "pytest" in sys.modules:
        return True
    return bool(os.environ.get("PYTEST_CURRENT_TEST"))


def _round_can_be_delegated(plan_dir: Any) -> bool:
    """Whether this plan's round may run in a child process.

    The round is defined by the plan's verification plan; a plan that
    has none has no round to hand to a worker, and it keeps the
    in-process round.  An operator can say which one they want with
    ``PDT_VERIFICATION_EXECUTOR``.

    The default (``auto``) hands the round to the child **outside** a
    pytest session: in production the executor is a process, and the
    suite keeps the in-process round so its fixtures stay fixtures.
    """
    mode = _verification_executor_mode()
    if mode == "legacy":
        return False
    if mode == "subprocess":
        return True
    if _running_under_pytest():
        return False
    try:
        return (Path(plan_dir) / MACHINE_PLAN_FILENAME).is_file()
    except OSError:  # noqa: BLE001 — an unreadable dir is "no round"
        return False


def _fact_seq_reached(plan_dir: Any) -> int:
    """The sequence number the plan's facts have reached.

    The fact file is one file per plan and it **accumulates**: the
    child's facts are numbered after the ones already there, so the
    parent's pump can tell this round's facts from an earlier round's.
    Applying an earlier round's verdicts a second time would double
    them, and a doubled verdict is a lie about how many points the
    round judged.
    """
    import executor_facts

    try:
        rows = list(executor_facts.read_facts(plan_dir))
    except Exception:  # noqa: BLE001 — an unreadable file is "no facts"
        return 0
    reached = 0
    for row in rows:
        if not isinstance(row, dict):
            continue
        try:
            reached = max(reached, int(row.get("seq") or 0))
        except (TypeError, ValueError):
            continue
    return reached


#: worker 沙箱目录的名名前缀。沙箱是验证 worker 写自己那份 state DB 副本的
#: 地方：权威库不能被子进程的写碰到，结论以事实回传给父进程。
_WORKER_SANDBOX_PREFIX = "pdt-verification-worker-"

#: 静止多久的 worker 沙箱算作遗留（秒）。一天的沙箱一定属于一个已经结束的
#: 轮次 —— 还在跑的轮次每一刻都在写它。
_STALE_SANDBOX_SECONDS = 24 * 60 * 60

#: VP 的临时探针根目录的名名前缀。验证点子代理要建隔离拷贝、探针树、临时
#: 仓库 —— 那些目录归框架所有：**一轮一个根**，轮次结束就删（见
#: ``_release_worker_sandbox``），建新根之前先把一天前就静止的旧根清掉（见
#: ``_sweep_stale_vp_scratch_roots``）。
#:
#: 根**不按轮号命名**。轮号会回退（重跑、修复轮），按轮号命名的根会在两轮
#: 之间撞名 —— 上一轮的残留被当成本轮的东西读。``mkdtemp`` 的随机后缀天生
#: 避开这件事：同一个计划、同一个轮号，两次建根也是两个目录。
_VP_SCRATCH_PREFIX = "pdt-vp-scratch-"

#: The file the parent writes beside the worker's sandbox database: the
#: verdicts the worker is handed over — the **earlier rounds'** ones (the
#: cross-round reuse judgement's input) and, on a resume, this round's
#: own.  The worker has no state stack and cannot read the database, so
#: this is how it gets the history back.  It lives inside the sandbox
#: directory and is deleted with it.
_WORKER_RESUME_VERDICTS_FILENAME = "worker-resume-verdicts.json"


def _sandbox_is_in_use(directory: Path, cutoff: float) -> bool:
    """Whether the sandbox's own files were written after ``cutoff``.

    目录自己的 mtime 只在**增删**条目时变，而 sqlite 写 ``-wal`` / ``-shm``
    是在写一个**已经存在**的文件 —— 目录的 mtime 于是会旧下去，尽管里面
    的文件刚刚被写过。所以"静止"要问里面的文件，而不只问目录。
    """
    try:
        children = list(directory.iterdir())
    except OSError:
        return False
    for child in children:
        try:
            if child.stat().st_mtime >= cutoff:
                return True
        except OSError:
            continue
    return False


def _sweep_stale_worker_sandboxes(temp_dir: Optional[str] = None) -> List[str]:
    """Delete the sandbox directories that have been sitting still for a day.

    沙箱属于**一轮**。轮次结束之后，那份副本就一文不值了 —— 判决早就以事实
    的形式回传给父进程了 —— 但目录自己不会消失，于是每一轮都在磁盘上留下
    一份完整的 state DB 副本，一轮接一轮地堆着。

    只删**静止**的目录：里面还在写文件的沙箱属于一个还在跑的轮次，而还在跑
    的轮次不是垃圾。删不掉也不算错 —— 目录留着，下一次清扫再试。

    Args:
        temp_dir: The directory to sweep; defaults to the system temp dir.

    Returns:
        The names of the directories that were deleted.
    """
    import tempfile

    base = Path(temp_dir or tempfile.gettempdir())
    try:
        entries = list(base.iterdir())
    except OSError:
        return []

    cutoff = time.time() - _STALE_SANDBOX_SECONDS
    removed: List[str] = []
    for entry in entries:
        if not entry.name.startswith(_WORKER_SANDBOX_PREFIX):
            continue
        try:
            if entry.is_symlink() or not entry.is_dir():
                continue
            if entry.stat().st_mtime >= cutoff:
                continue
            if _sandbox_is_in_use(entry, cutoff):
                continue
        except OSError:
            continue
        shutil.rmtree(entry, ignore_errors=True)
        removed.append(entry.name)
    return removed


def _sweep_stale_vp_scratch_roots(temp_dir: Optional[str] = None) -> List[str]:
    """Delete the VP scratch roots that have been sitting still for a day.

    语义与 :func:`_sweep_stale_worker_sandboxes` **完全一致**，只是对象换了：
    沙箱是 worker 写自己那份 state DB 副本的地方，VP 的 scratch 根是验证点
    子代理建隔离拷贝 / 探针树的地方。两者都是"一轮一份、轮次结束即无价值"，
    两者都不受框架约束 —— 子代理自己建的目录，框架不认，也就不收。

    静止的判据与沙箱共用同一个 helper（``_sandbox_is_in_use``）：目录自己的
    mtime 只在**增删**条目时变，所以"静止"要问里面的文件。

    只删**静止**的根：里面还在写文件的根属于一个还在跑的轮次 —— 正在跑的
    轮次不是垃圾。删不掉也不算错 —— 目录留着，下一次清扫再试。

    Args:
        temp_dir: The directory to sweep; defaults to the system temp dir.

    Returns:
        The names of the directories that were deleted.
    """
    import tempfile

    base = Path(temp_dir or tempfile.gettempdir())
    try:
        entries = list(base.iterdir())
    except OSError:
        return []

    cutoff = time.time() - _STALE_SANDBOX_SECONDS
    removed: List[str] = []
    for entry in entries:
        if not entry.name.startswith(_VP_SCRATCH_PREFIX):
            continue
        try:
            if entry.is_symlink() or not entry.is_dir():
                continue
            if entry.stat().st_mtime >= cutoff:
                continue
            if _sandbox_is_in_use(entry, cutoff):
                continue
        except OSError:
            continue
        shutil.rmtree(entry, ignore_errors=True)
        removed.append(entry.name)
    return removed


def _remove_worker_sandbox(directory: Optional[str]) -> None:
    """Delete a worker sandbox directory, if there is one.

    Best-effort by design: a sandbox that will not go is a directory on
    disk, not a reason to fail the round that just ended.  The same
    helper deletes the round's VP scratch root — both are "a directory
    that belongs to this round", and both are worthless once the round
    is over.
    """
    if not directory:
        return
    try:
        shutil.rmtree(str(directory), ignore_errors=True)
    except Exception:  # noqa: BLE001 — a sandbox that stays is not a crash
        pass


def _release_worker_sandbox(handle: Any) -> None:
    """Delete the directories the worker's handle carries.

    The handle is the parent's handle on the worker, so **both** go with
    it: the **sandbox** (the child's writes live in it) and the **VP
    scratch root** (the sub-agent's isolated copies and probe trees live
    in it).  The round's conclusions came back as facts long before.
    """
    if handle is None:
        return
    _remove_worker_sandbox(str(getattr(handle, "sandbox_dir", "") or ""))
    _remove_worker_sandbox(str(getattr(handle, "scratch_dir", "") or ""))


def _worker_sandbox_db() -> Optional[str]:
    """A scratch copy of the state database for the child to write to.

    The child runs the real verification engine, and the engine writes:
    it opens the round, it moves the phase, it records the verdicts.
    None of that may reach the authoritative database — the child's
    writes are the child's, and the authority is the parent's.

    So the child gets a **copy**.  Its writes land there and nowhere
    else, and what the round concluded travels back as facts, which the
    parent applies against the real database.

    ``None`` when there is nothing to copy: a plan whose state database
    does not exist yet has no state for the child to copy, and the
    child is pointed at the operator's own path instead — the plan
    would have no row to work with either way.
    """
    import sqlite3 as _sqlite3
    import tempfile

    try:
        from config_paths import resolve_state_db_path
        from state_machine.db.connection import open as open_db

        source = Path(resolve_state_db_path())
        if not source.exists():
            return None
        conn = open_db(source)
    except Exception:  # noqa: BLE001 — no copy means no sandbox
        _server.logger.exception(
            "[verification] the state database could not be copied for "
            "the worker",
        )
        return None

    # 新沙箱建起来之前，先把一天前就静止的旧沙箱清掉。建之前清，而不是建
    # 之后清：正在用的沙箱不动，正在建的沙箱也不动。
    _sweep_stale_worker_sandboxes()
    # 同一把清扫的第二把：**VP 的临时探针根**（验证点子代理建隔离拷贝的地方）。
    # 同样是"建之前清" —— 正在跑的轮次正在往它的根里写，那不是垃圾。
    _sweep_stale_vp_scratch_roots()

    target_dir: Optional[Path] = None
    try:
        target_dir = Path(tempfile.mkdtemp(prefix=_WORKER_SANDBOX_PREFIX))
        # The copy's *name* is irrelevant — the child is handed the exact
        # path through ``PDT_STATE_DB_PATH``, and the canonical database
        # file name belongs to the resolver module alone.
        target = target_dir / "worker-scratch.db"
        destination = _sqlite3.connect(str(target))
        try:
            conn.backup(destination)
        finally:
            destination.close()
        return str(target)
    except Exception:  # noqa: BLE001 — no copy means no sandbox
        _server.logger.exception(
            "[verification] the state database could not be copied for "
            "the worker",
        )
        # 拷贝失败 → 刚建出来的那个目录也不能留在磁盘上。
        if target_dir is not None:
            shutil.rmtree(target_dir, ignore_errors=True)
        return None
    finally:
        try:
            conn.close()
        except Exception:  # noqa: BLE001 — closing must not raise
            pass


def _write_worker_resume_verdicts(
    sandbox_db: Optional[str],
    plan_id: str,
    round_number: int,
    *,
    include_current_round: bool = False,
    round_instance: int = 0,
    plan_dir: Any = None,
) -> Optional[str]:
    """Write the handed-over verdicts beside the worker's sandbox DB.

    A round runs in a **fresh** worker process, so the in-memory table of
    the previous one is gone.  The verdicts it recorded live in the
    parent's authoritative state database — and in the sandbox copy made
    for this worker.  The worker deliberately has no state stack (it does
    not import ``sqlite3`` or the repositories), so it cannot read that
    copy itself: the parent reads the copy here and writes it to a JSON
    sidecar the worker's :class:`verification_worker.FactVerifRepo` loads.

    交接着**两样**东西：

    * **上一轮实例**的结论 —— 最近一个**真的跑过验证**的实例
      （:func:`verification_round_scope.previous_scoped_instance`）。它们是
      **跨轮复用**的输入：执行器按实例入桶，才读得到「上一轮那一个桶」。
      少了一样，复用判据永远读到空桶，``reused_from_round`` 恒为 0。
      **跳空壳**：实例号是在轮次开始之前发下去的，而轮次可能没开始
      （预检拒绝了它、worker 没起来）—— 那种实例在盘上只剩一个轮次号。
      按执行顺序读，它正好挡在真正跑过的那一轮前面，worker 的「上一轮桶」
      于是又是空的（2026-12-29 现场：实例 19 是空壳）。
    * **本轮实例**的结论 —— 只在**续跑**时给（``include_current_round``）：
      续跑的是被中断的那一轮，它自己已经跑出来的那部分必须回到它手里，
      否则它把跑过的再跑一遍。一轮**不是**续跑时它自己什么都还没跑，
      本轮的那一份它没有。

    **按实例筛，不按轮次号筛。** 轮次计数器可以被 ``reset_rounds`` 重置：
    重置之后同一个轮次号指着**两轮**不同的轮次（2026-12-24 的 content-hub
    现场：旧周期的第 4 轮与新周期的第 4 轮共用一个轮次号）。按轮次号筛，
    旧周期那条 PASSED 就会被当成「本轮已判」交出去，于是本轮该跑的验证点
    根本没被派发。

    每条交出去的条目都带着它自己的**实例号**（``instance``）—— worker 侧
    按它入桶，两边对「这条结论属于哪一轮」不会各答一个。

    Returns the sidecar path, or ``None`` when there is nothing to hand
    over (no sandbox, no row, or the read/write failed) — the round then
    re-runs its verification points, which is the safe direction.
    """
    if not sandbox_db:
        return None
    try:
        from state_machine.db.connection import open as open_db
        from state_machine.repositories.verification_repository import (
            VerificationRepository,
        )

        conn = open_db(sandbox_db)
        try:
            # 2026-12-30: 账本（``verdicts()``）是裁决的去处 —— 旧的
            # ``plan_verification.verdicts`` 列从 v8 起是空的。
            entries = [
                v
                for v in VerificationRepository(conn).verdicts(str(plan_id))
                if isinstance(v, dict)
            ]
        finally:
            conn.close()
    except Exception:  # noqa: BLE001 — no sidecar means no handover
        _server.logger.exception(
            "[verification] the round's persisted verdicts could not be "
            "read for the worker",
        )
        return None

    # 盘上的轮次**实例** —— 「上一轮」与「本轮」都是按它说的。
    try:
        from verification_round_scope import (
            instance_of_verdict,
            legacy_round_instances,
            load_round_instances,
            previous_scoped_instance,
        )
    except Exception:  # noqa: BLE001 — 读不到口径不是致命的
        _server.logger.exception(
            "[verification] the round instance helpers could not be loaded",
        )
        return None

    instances: Dict[int, Dict[str, Any]] = {}
    legacy_map: Dict[int, int] = {}
    if plan_dir is not None:
        try:
            instances = load_round_instances(plan_dir)
            legacy_map = legacy_round_instances(plan_dir)
        except Exception:  # noqa: BLE001 — 读不到记录不是致命的
            _server.logger.warning(
                "[verification] the round instances could not be read for "
                "the worker (plan_id=%s)",
                plan_id,
            )

    current_instance = int(round_instance or 0)
    previous_instance = 0
    if current_instance > 0:
        # 「上一轮」= 最近一个**真的跑过验证**的实例（跳空壳）——
        # 口径与执行器那一侧同一份（``verification_executor.
        # _reuse_previous_instance``），否则父侧交出去的桶是空的，而
        # worker 读的也正是那个桶。
        found = previous_scoped_instance(instances, current_instance)
        previous_instance = int(found or 0)

    # (实例, vp) → 那一条。**按实例**分开存：同一个 VP 在两轮各有一条
    # 结论时，两条都要留着 —— 复用判据要的正是「上一轮那一条」。
    latest: Dict[Tuple[int, str], Dict[str, Any]] = {}
    for entry in entries:
        vp_id = str(entry.get("vp_id") or "")
        if not vp_id:
            continue
        instance = instance_of_verdict(
            entry, legacy_map=legacy_map, instances=instances,
        )
        if instance <= 0:
            # 分不出它属于哪一轮 → 不交出去（安全的一侧：这一轮重跑，
            # 而不是拿一条身份不明的结论替本轮说话）。
            continue
        if instance == previous_instance:
            pass
        elif instance == current_instance and include_current_round:
            # 续跑的这一轮：它自己已经跑出来的那部分必须回到它手里。
            pass
        else:
            # 既不是上一轮，也不是（续跑时的）本轮 → 不交出去。
            continue
        # Within one round a later verdict replaces an earlier one
        # (``keeps_previous_conclusion`` only protects a cross-round
        # DEFERRED from replacing a conclusion).  The executor hydrates
        # one final state per VP, so the latest one is the whole answer.
        key = (instance, vp_id)
        latest.pop(key, None)
        handed = dict(entry)
        # 条目带上它自己的**实例号** —— worker 侧按它入桶，两边对「这条结论
        # 属于哪一轮」不会各答一个。旧数据没有这个字段时由上面那张翻译表
        # 补上；补不上的（0）不交出去。
        handed["instance"] = instance
        latest[key] = handed

    sidecar = Path(sandbox_db).parent / _WORKER_RESUME_VERDICTS_FILENAME
    try:
        sidecar.write_text(
            json.dumps(list(latest.values()), ensure_ascii=False),
            encoding="utf-8",
        )
    except OSError:  # noqa: BLE001 — no sidecar means no handover
        _server.logger.exception(
            "[verification] the round's persisted verdicts could not be "
            "written for the worker",
        )
        return None
    return str(sidecar)


def _verification_worker_env(
    plan_id: str,
    plan_dir: Any,
    project_dir: Any = None,
    *,
    epoch: int,
    token: str,
    round_number: int = 1,
    max_rounds: int = 0,
    tool: Optional[str] = None,
    force: bool = False,
    resume: bool = False,
    round_instance: int = 0,
    auto_fix: bool = True,
    runner: Optional[str] = None,
    state_db_path: Optional[str] = None,
    seq_start: int = 0,
    scratch_root: Optional[str] = None,
    resume_verdicts: Optional[str] = None,
) -> Dict[str, str]:
    """The environment the parent writes for the worker.

    Everything the worker needs is here, because the parent is the one
    that knows it: which plan, which generation, which round, which
    tree, where the fact channel stands, and — importantly — which
    database the child may write to.
    """
    import verification_worker as _worker

    env: Dict[str, str] = {
        _worker.ENV_PLAN_ID: str(plan_id),
        # 2026-12-09 — the usage registry resolves a plan from the
        # ``PDT_PLAN_ID`` env var when no context says which plan the
        # call belongs to (that is how the executor subprocess is
        # attributed; see ``routes/execution.py``).  The worker is a
        # subprocess too, so it needs the same variable: without it
        # ``current_plan_id()`` resolved nothing inside the worker and
        # every verification dispatch was dropped by
        # ``record_llm_call`` — the plan's ledger stayed empty of
        # verification rows while the tokens were spent.
        "PDT_PLAN_ID": str(plan_id),
        _worker.ENV_EPOCH: str(int(epoch)),
        _worker.ENV_TOKEN: str(token),
        _worker.ENV_PLAN_DIR: str(plan_dir),
        _worker.ENV_ROUND: str(int(round_number)),
        _worker.ENV_MAX_ROUNDS: str(int(max_rounds or 0)),
        _worker.ENV_AUTO_FIX: "1" if auto_fix else "0",
        _worker.ENV_FORCE: "1" if force else "0",
        _worker.ENV_RESUME: "1" if resume else "0",
        # 轮次**实例** —— 这一轮的身份。轮次号会被 ``reset_rounds`` 归零，
        # 所以它不能当身份：worker 侧要靠它分出「本轮」与「上一轮」。
        _worker.ENV_ROUND_INSTANCE: str(int(round_instance or 0)),
        _worker.ENV_SEQ_START: str(int(seq_start or 0)),
        "PYTHONUNBUFFERED": "1",
    }
    if project_dir:
        env[_worker.ENV_PROJECT_DIR] = str(project_dir)
    if tool:
        env[_worker.ENV_TOOL] = str(tool)
    if runner:
        env[_worker.ENV_RUNNER] = str(runner)
    if state_db_path:
        # The child's writes go HERE, not to the operator's database.
        env["PDT_STATE_DB_PATH"] = str(state_db_path)
    if scratch_root:
        # 验证点子代理的临时探针根：隔离拷贝、探针树、临时仓库都建在它
        # 下面，轮次结束它被删掉。没有它，子代理就在 /tmp 的根下自己建
        # 目录 —— 而那些目录没人认领，也就永远留在那里。
        env[_worker.ENV_VP_SCRATCH_ROOT] = str(scratch_root)
    if resume_verdicts:
        # The verdicts the parent handed over, read out of the sandbox
        # copy: the worker has no state stack, so this sidecar is the only
        # way its executor sees what the earlier rounds decided (and, on a
        # resume, what the interrupted worker process already decided).
        # 2026-12-21: it carries the **earlier rounds'** verdicts too —
        # they are the cross-round reuse judgement's input.
        env[_worker.ENV_RESUME_VERDICTS] = str(resume_verdicts)
    return env


class RoundInvalidatedError(RuntimeError):
    """The round this start belongs to has already been written off.

    2026-12-30 (the kill-leftovers incident).  The watchdog judges a
    round dead by writing a durable mark into the plan directory (see
    :mod:`zombie_rounds`): the round may not take the plan back and it
    may not write an ending for it.  A round that was written off and
    then **started anyway** is the defect this exception exists for —
    the mark says "this round is over", and a start that ignores it
    spends the plan's money on a round the plan has moved past.  In the
    incident the round was judged dead at 12:09:31 and its worker
    started at 12:10:43 with the very token that had been invalidated,
    and ran for seventeen minutes.

    It is a refusal, not a crash: the caller answers 409 and the round
    never begins.  Nothing about the plan's terminal state changes —
    the verdict the watchdog wrote stays the verdict.
    """

    def __init__(self, plan_id: str, round_token: str) -> None:
        super().__init__(
            "the round %s of plan %s was written off and may not start"
            % (round_token or "?", plan_id)
        )
        self.plan_id = str(plan_id)
        self.round_token = str(round_token)


def spawn_verification_worker(
    plan_id: str,
    plan_dir: Any,
    project_dir: Any = None,
    *,
    epoch: int,
    token: str,
    round_number: int = 1,
    max_rounds: int = 0,
    tool: Optional[str] = None,
    force: bool = False,
    resume: bool = False,
    round_instance: int = 0,
    continue_instance: bool = False,
    auto_fix: bool = True,
    runner: Optional[str] = None,
    stage_handle: Optional[Any] = None,
) -> Any:
    """Start the round's executor: a child process, not a thread.

    The handle that comes back is the round's identity from now on:
    the parent polls it for the exit status, the watchdog asks it
    whether the round is still alive, and the stop path signals it.

    ``stage_handle`` is the generation the round owns the plan with.
    The pid is bound to it here — the process is known only after the
    spawn, and a row that says "the executor of this generation is pid
    1234" is what a recovery scan needs.

    **A round that has been written off does not start.**  The check is
    the first thing this function does, before it creates anything: a
    round the watchdog judged dead may not come back to life just
    because it reached the spawn a moment after the judgement.  The
    refusal is :class:`RoundInvalidatedError`, and the caller turns it
    into a 409 — the start is refused, and the plan's terminal state
    (the watchdog's own verdict) is left exactly as it was.
    """
    if _server._round_is_invalidated(plan_id, token):
        raise RoundInvalidatedError(plan_id, token)

    import executor_runtime
    import verification_worker

    sandbox = _worker_sandbox_db()
    # 2026-12-21（缺陷 2）：交接**每一轮都写** —— 一轮不是续跑时它自己还没
    # 结论，但**更早几轮**的结论必须到达它，否则跨轮复用读不到任何东西。
    # 本轮的那一份只在续跑时给（续跑的是被中断的那一轮）。
    resume_verdicts = _write_worker_resume_verdicts(
        sandbox,
        plan_id,
        round_number,
        # 交接里带不带「本轮自己已经跑出来的那部分」——那是**续跑**才有的
        # 东西。一轮**不是**续跑时它自己什么都还没跑，本轮的那一份它没有。
        include_current_round=continue_instance,
        round_instance=round_instance,
        plan_dir=plan_dir,
    )
    # 2026-11-20 (VP-013): the fact channel is one file per plan and it
    # accumulates.  The child continues the history from where it
    # stands, and the parent's pump starts from the same number — so
    # this round's facts are applied once, and an earlier round's facts
    # are not applied a second time.
    seq_start = _fact_seq_reached(plan_dir)
    # 这一轮的 **VP 临时探针根**。父进程建，轮次结束随 handle
    # 一起删 —— 验证点子代理在它下面建隔离拷贝 / 探针树（prompt 里写死了
    # 这个路径）。名字由 ``mkdtemp`` 给随机后缀，不按轮号命名：轮号会回退。
    import tempfile as _tempfile

    scratch_root = _tempfile.mkdtemp(prefix=_VP_SCRATCH_PREFIX)
    env = _verification_worker_env(
        plan_id,
        plan_dir,
        project_dir,
        epoch=epoch,
        token=token,
        round_number=round_number,
        max_rounds=max_rounds,
        tool=tool,
        force=force,
        resume=resume,
        round_instance=round_instance,
        auto_fix=auto_fix,
        runner=runner,
        state_db_path=sandbox,
        seq_start=seq_start,
        scratch_root=scratch_root,
        resume_verdicts=resume_verdicts,
    )
    spec = executor_runtime.ExecutorSpec(
        # 2026-11-20 (process facts first): the token travels on the
        # child's **command line**, not only in its environment.  The
        # environment dies with the process that set it, and the process
        # table shows only the command line — so a token that only ever
        # rode in the environment left the kill ladder and the orphan
        # reaper with nothing to match on, and neither could reach the
        # executors this backend actually starts.
        argv=verification_worker.cli_argv(
            plan_id, int(epoch), str(token),
        ),
        plan_dir=str(plan_dir),
        log_name="verification_worker.log",
        token=str(token),
        role=executor_runtime.ROLE_EXECUTOR,
        epoch=int(epoch),
        cwd=str(_backend_dir()),
        env=env,
        plan_id=str(plan_id),
    )
    try:
        handle = executor_runtime.spawn(spec)
    except Exception:
        # 进程没起来 → 沙箱也没有存在的理由：没人会往里写，轮次也不会从
        # 里面读出任何结论。VP 的探针根同理 —— 没人会往它下面建目录。
        if sandbox:
            _remove_worker_sandbox(str(Path(sandbox).parent))
        _remove_worker_sandbox(scratch_root)
        raise
    handle.fact_seq_start = int(seq_start)
    # 沙箱目录跟着 handle 走 —— 父进程只有拿着 handle 才知道该在 worker 结束
    # 时删掉哪个目录。副本的判决早就以事实的形式回来了，副本本身一文不值。
    handle.sandbox_dir = str(Path(sandbox).parent) if sandbox else ""
    # VP 探针根同样跟着 handle 走：轮次一结束，根里的隔离拷贝就一文不值 ——
    # 判定读的是证据目录里的东西，不是临时拷贝。
    handle.scratch_dir = str(scratch_root)
    # The record's role is the *stage* role — what this turn of the plan
    # is ("verification").  The process-ledger role is a different
    # vocabulary (the worker is an "executor" there), and it is the
    # ledger's, not the record's.
    _server._register_verification_handle(
        plan_id, handle,
        role=str(getattr(stage_handle, "role", "") or ""),
    )
    _bind_worker_pid(stage_handle, handle)
    _server.logger.info(
        "[verification] the round's worker started plan=%s pid=%s epoch=%s",
        plan_id, handle.pid, epoch,
    )
    return handle


def _bind_worker_pid(stage_handle: Optional[Any], handle: Any) -> None:
    """Bind the worker's pid to the generation the round owns.

    The binding stays inside the generation: the counter does not
    move, because the process being described is the process of the
    generation that is already current.
    """
    if stage_handle is None:
        return
    try:
        import state_authority as _state_authority

        _state_authority.bind_pid(
            stage_handle,
            int(handle.pid),
            datetime.now().isoformat(),
        )
    except Exception:  # noqa: BLE001 — a missing binding is not a crash
        _server.logger.exception(
            "[verification] the worker's pid could not be bound to the "
            "round's generation plan_id=%s", getattr(handle, "pid", "?"),
        )


#: The pump cursor's sidecar — the file name **inside** the plan directory.
#:
#: The live pump (see :func:`wait_verification_worker`) reads the fact
#: file forward and keeps the byte offset it stopped at.  That offset is
#: written here, so a parent that lost its handle (a restart) knows
#: where the facts got to and does not apply them a second time.
#:
#: It is **derived data**: the sequence number is the fact's identity, so
#: a lost or damaged sidecar costs a re-read — never a wrong answer.
FACT_PUMP_CURSOR_FILENAME = "verification_fact_pump_cursor.json"

#: How often the live pump reads the fact file while the worker runs.
#:
#: Five seconds is a compromise: the parent's poll loop is 50 ms, so this
#: is a hundred polls' worth of history, and a round that produces one
#: verdict a minute is reflected in the database within seconds.
LIVE_PUMP_INTERVAL_SECONDS = 5.0


def _round_report_from_payload(payload: Any) -> Optional[Dict[str, Any]]:
    """The round's report out of a fact's ``report`` field.

    The fact carries the report **wrapped**: ``{"report": <the report>}``,
    and the engine runner's fact carries a ``judgment`` beside it.  The
    report is what is inside — this is where the wrapper comes off, so
    that every reader of a round's report reads the same thing.
    """
    if not isinstance(payload, dict):
        return None
    return payload.get("report")


def _last_round_report_fact(
    plan_dir: Any, *, round_number: Optional[int] = None,
) -> Optional[Dict[str, Any]]:
    """The round's own report, read back off the fact file.

    The **last** resort.  The handle carried the report, and the fact
    file still has it: a round that measured something has written its
    report down, and a plan whose cursor has moved past that fact can
    still read it.  The cursor says what has been **applied**, not what
    has been **written**.

    Only **this round's** report counts.  The fact file accumulates over
    the whole plan, so an earlier round's report is not this round's
    answer — the round number is what tells them apart, and the last
    one of them is the round's own latest word.

    ``None`` when this round wrote no report — a round that really
    measured nothing must still be caught by the guard.
    """
    import executor_facts
    import verification_worker as _worker

    try:
        rows = executor_facts.read_facts(plan_dir)
    except Exception:  # noqa: BLE001 — a fact file that cannot be read says nothing
        _server.logger.exception(
            "[verification] the fact file could not be read for the "
            "round's report plan_dir=%s", plan_dir,
        )
        return None

    found: Optional[Dict[str, Any]] = None
    for row in rows:
        if not isinstance(row, dict):
            continue
        if str(row.get("kind") or "") != _worker.FACT_ROUND_REPORT:
            continue
        if round_number is not None:
            try:
                if int(row.get("round")) != int(round_number):
                    continue
            except (TypeError, ValueError):
                continue
        candidate = _round_report_from_payload(row.get("report"))
        if candidate is not None:
            found = candidate
    return found


def _live_pump_facts(handle: Any) -> Tuple[int, int]:
    """Apply the facts the worker has written so far — without waiting for it.

    The round's progress has to be visible **while** the round runs: a
    round that takes an hour and shows nothing until it ends is a round
    nobody can steer.  The worker writes its verdicts and its progress
    as facts; this reads them and applies them, so the database, the
    ``/progress`` endpoint and the card all show the round's real state.

    The cursor lives on the handle (``fact_seq_applied`` /
    ``fact_offset_applied``): the sequence number says which facts have
    been applied, the byte offset says where the file was read up to.
    """
    spec = getattr(handle, "spec", None)
    plan_dir = getattr(spec, "plan_dir", None)
    if plan_dir is None:
        plan_dir = getattr(handle, "plan_dir", None)
    if plan_dir is None:
        return 0, 0
    plan_id = getattr(spec, "plan_id", None)
    if not plan_id:
        try:
            plan_id = Path(str(plan_dir)).name
        except Exception:  # noqa: BLE001 — an unusable path says nothing
            plan_id = ""
    applied, last_seq, _report, new_offset = pump_verification_facts_incremental(
        str(plan_id or ""),
        plan_dir,
        after_seq=_fact_seq_cursor(handle),
        after_offset=_fact_offset_cursor(handle),
    )
    try:
        handle.fact_seq_applied = last_seq
        handle.fact_offset_applied = new_offset
        # 2027-01-01: the live pump must not **swallow** the round's
        # report.
        #
        # The report is a fact like any other, and the live pump applies
        # facts — so a tick that lands between "the child wrote its
        # report" and "the child exited" consumes the report and then
        # forgets it.  The pump that runs after the exit reads nothing
        # (the cursor says the report is applied), and the round reads
        # as "measured nothing" — a round that measured everything and
        # lost its paper on the way out.
        #
        # So the report is kept on the handle, and the pump that runs
        # after the exit falls back to it.  A tick that carried no
        # report does not erase the one that did.
        if _report is not None:
            handle.round_report = _round_report_from_payload(_report)
    except Exception:  # noqa: BLE001 — a handle that cannot carry it is not fatal
        pass
    return applied, last_seq


def wait_verification_worker(
    handle: Any,
    *,
    budget_seconds: Optional[float] = None,
    pump_interval_seconds: float = LIVE_PUMP_INTERVAL_SECONDS,
) -> Optional[int]:
    """Wait for the worker to exit and return its exit status.

    ``None`` means the budget ran out — the child is still running, so
    the round is still running and nothing may be concluded about it
    yet.  Any other value is the child's own status: ``0`` for a round
    that finished, a positive number for a round that failed, and a
    negative number for a round a signal killed.

    While the child runs, the facts it writes are applied **as they
    arrive** — every ``pump_interval_seconds``.  That is the whole
    point: the verdicts and the progress reach the database while the
    round is still going, so the dashboard and the card show the round's
    real state instead of an empty one until the child exits.

    The pump decides nothing.  A pump that fails is logged and
    forgotten: the exit status is the fact, and the pump must neither
    interrupt the wait nor delay the moment the exit is noticed.
    """
    import time

    process = getattr(handle, "process", None)
    if process is None:
        return None
    deadline = None if budget_seconds is None else time.time() + budget_seconds
    try:
        interval = float(pump_interval_seconds)
    except (TypeError, ValueError):
        interval = LIVE_PUMP_INTERVAL_SECONDS
    last_pump = time.time()
    while True:
        try:
            code = process.poll()
        except Exception:  # noqa: BLE001 — a poll that fails says nothing
            return None
        if code is not None:
            return code
        if deadline is not None and time.time() >= deadline:
            return None
        if time.time() - last_pump >= interval:
            last_pump = time.time()
            try:
                _live_pump_facts(handle)
            except Exception:  # noqa: BLE001 — the pump must not break the wait
                _server.logger.warning(
                    "[verification] the live fact pump failed plan=%s",
                    getattr(getattr(handle, "spec", None), "plan_id", "?"),
                    exc_info=True,
                )
            # The child may have exited while the pump ran: ask again, so
            # the exit is not noticed a whole interval late.
            try:
                code = process.poll()
            except Exception:  # noqa: BLE001 — a poll that fails says nothing
                return None
            if code is not None:
                return code
        time.sleep(0.05)


def _quota_exhaustion_fact(plan_dir: Any) -> Optional[Dict[str, Any]]:
    """The quota-exhaustion fact the child wrote — or ``None``.

    2026-12-12.  The kind of the wait and how long the window says is
    coming cross the process boundary on the child's own fact.  The
    parent parks the round with the child's answer and not with a
    guess, so this reads the fact rather than deriving one.

    The LAST such fact wins: a plan's facts accumulate, and the most
    recent exhaustion is the one the round stopped on.

    ``None`` when the child wrote no such fact — a crash, a plan whose
    facts cannot be read, or a round that ended some other way.
    """
    import executor_facts
    import verification_worker as _worker

    try:
        rows = list(executor_facts.read_facts(plan_dir))
    except Exception:  # noqa: BLE001 — an unreadable fact file is no fact
        return None
    found: Optional[Dict[str, Any]] = None
    for row in rows:
        if not isinstance(row, dict):
            continue
        if str(row.get("kind") or "") != _worker.FACT_ROUND_QUOTA_EXHAUSTED:
            continue
        found = row
    if found is None:
        return None
    return {
        key: value for key, value in found.items()
        if key not in ("epoch", "seq", "kind")
    }


def _quota_exhaustion_signal_from_fact(
    payload: Optional[Dict[str, Any]],
) -> QuotaWaitExhausted:
    """The typed signal the child's quota fact describes.

    The child cannot raise an exception in the parent, so it says so
    with a fact; this rebuilds the signal from that fact, so the parent
    parks with the child's OWN answer — the kind of the wait and how
    long the window says is coming — and not with a guess.

    The readings come across too.  They are the part of the answer that
    says WHICH provider was dry, and a parent that rebuilt the verdict
    without them would park the round with the evidence dropped — which
    is the question the park is asked to answer, hours later.
    """
    data = payload if isinstance(payload, dict) else {}
    return QuotaWaitExhausted(
        providers=list(data.get("providers") or []),
        waited_sec=float(data.get("waited_sec") or 0.0),
        kind=str(data.get("wait_kind") or "") or None,
        wait_sec=float(data.get("wait_sec") or 0.0),
        readings=list(data.get("readings") or []),
    )


def _fact_pump_cursor_path(plan_dir: Any) -> Optional[Path]:
    """The pump cursor's path — or ``None`` when there is no plan directory."""
    if plan_dir is None:
        return None
    try:
        text = str(plan_dir)
    except Exception:  # noqa: BLE001 — an unusable path says nothing
        return None
    if not text:
        return None
    return Path(text) / FACT_PUMP_CURSOR_FILENAME


def _read_fact_pump_cursor(plan_dir: Any) -> Optional[Dict[str, Any]]:
    """The pump cursor on disk — or ``None``.

    ``None`` for every way a read can fail: no file, an unreadable file,
    a file that is not JSON, a file that is not an object.  A sidecar
    that cannot be read is treated as "there is no cursor" — the caller
    then falls back to the behaviour it had before the sidecar existed.
    """
    target = _fact_pump_cursor_path(plan_dir)
    if target is None:
        return None
    try:
        raw = target.read_text(encoding="utf-8")
    except Exception:  # noqa: BLE001 — an unreadable sidecar is no cursor
        return None
    try:
        data = json.loads(raw)
    except Exception:  # noqa: BLE001 — a broken sidecar is no cursor
        return None
    if not isinstance(data, dict):
        return None
    return data


def _write_fact_pump_cursor(
    plan_dir: Any, *, last_seq: int, offset: int,
) -> None:
    """Write the pump cursor, atomically.  Never raises.

    The write is a temporary file plus ``os.replace``, so a reader sees
    either the previous cursor or the new one — never half of one.
    """
    target = _fact_pump_cursor_path(plan_dir)
    if target is None:
        return
    payload = {"last_seq": int(last_seq or 0), "offset": int(offset or 0)}
    temporary = target.with_name(
        "{0}.{1}.tmp".format(target.name, os.getpid())
    )
    try:
        with open(temporary, "w", encoding="utf-8") as handle:
            json.dump(payload, handle, ensure_ascii=False, indent=2)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temporary, target)
    except Exception:  # noqa: BLE001 — a cursor that cannot be written is not fatal
        try:
            os.unlink(temporary)
        except OSError:
            pass
        _server.logger.warning(
            "[verification] the fact pump cursor could not be written plan=%s",
            target,
            exc_info=True,
        )


def _read_fact_rows_for_pump(
    plan_dir: Any, *, after_seq: int,
) -> Tuple[List[Dict[str, Any]], int]:
    """The fact rows the pump should consider — and where the read stopped.

    Two ways to read the fact file:

    * **incrementally** — from the byte offset the last pump stopped at.
      The sidecar carries that offset, and it is only trusted when the
      sequence number it carries is at or behind the cursor this call
      starts from: then every line before that offset has been applied
      already, and reading the rest is enough.
    * **in full** — when there is no usable sidecar: the first pump of a
      round, a plan whose sidecar is gone, a sidecar that claims a
      cursor this call is not at yet.

    The second value is the byte offset the read stopped at — ``0`` when
    the file was read in full, because a full read does not say where it
    stopped.
    """
    import executor_facts

    cursor = _read_fact_pump_cursor(plan_dir)
    if cursor is not None:
        try:
            offset = int(cursor.get("offset") or 0)
            cursor_seq = int(cursor.get("last_seq") or 0)
        except (TypeError, ValueError):
            offset, cursor_seq = 0, 0
        if offset > 0 and cursor_seq <= int(after_seq or 0):
            rows, new_offset = executor_facts.read_facts_from(
                plan_dir, byte_offset=offset,
            )
            return list(rows), new_offset
    return list(executor_facts.read_facts(plan_dir)), 0


def _apply_collected_verification_facts(
    plan_id: str,
    plan_dir: Any,
    rows: Any,
    *,
    after_seq: int = 0,
    mark_stage: bool = True,
) -> Tuple[int, int, Optional[Dict[str, Any]]]:
    """Turn the fact rows into state — the half both pumps share.

    A fact that has already been applied is skipped: the sequence number
    is the fact's identity, and applying it twice would write the same
    verdict twice.

    ``mark_stage=False`` is what the **live** pump uses: it applies
    facts while the round is running, and the round's stage must stay
    "waiting for the worker" — a pump that re-stamped the stage would
    make the round look like it had moved on when it had not.
    """
    import verification_worker as _worker

    applied = 0
    last_seq = int(after_seq or 0)
    verdicts: List[Dict[str, Any]] = []
    progress: Optional[Dict[str, Any]] = None
    results: Optional[Dict[str, Any]] = None
    report: Optional[Dict[str, Any]] = None
    reuse: Optional[Dict[str, Any]] = None

    for row in rows:
        if not isinstance(row, dict):
            continue
        try:
            seq = int(row.get("seq") or 0)
        except (TypeError, ValueError):
            continue
        if seq <= last_seq:
            # Already applied: the fact's identity says so.
            continue
        kind = str(row.get("kind") or "")
        if kind == _worker.FACT_VERDICT_APPENDED:
            verdict = row.get("verdict")
            if isinstance(verdict, dict):
                verdicts.append(verdict)
        elif kind == _worker.FACT_PROGRESS_UPDATED:
            candidate = row.get("progress")
            if isinstance(candidate, dict):
                progress = candidate
        elif kind == _worker.FACT_EXECUTION_RESULTS:
            candidate = row.get("results")
            if isinstance(candidate, dict):
                results = candidate
        elif kind == _worker.FACT_ROUND_REPORT:
            candidate = row.get("report")
            if isinstance(candidate, dict):
                report = candidate
        elif kind == _worker.FACT_REUSE_JUDGED:
            candidate = row.get("reuse")
            if isinstance(candidate, dict):
                reuse = candidate
        applied += 1
        last_seq = seq

    if verdicts or progress or results or reuse:
        _apply_verification_facts(
            plan_id, verdicts=verdicts, progress=progress, results=results,
            reuse=reuse, plan_dir=plan_dir, mark_stage=mark_stage,
        )
    return applied, last_seq, report


def pump_verification_facts(
    plan_id: str,
    plan_dir: Any,
    *,
    after_seq: int = 0,
) -> Tuple[int, int, Optional[Dict[str, Any]]]:
    """Apply the facts the worker wrote, and return the round's report.

    This is the parent's **fact pump**: the child's claims become the
    plan's state here, in the parent's process, against the parent's
    database.  A fact that has already been applied is skipped — the
    sequence number is the fact's identity, and applying it twice would
    write the same verdict twice.

    Returns ``(applied, last_seq, report)``:

    * ``applied`` — how many facts this call applied;
    * ``last_seq`` — the sequence number of the last fact applied,
      which is where the next pump continues from;
    * ``report`` — the round's report, when the worker sent one.

    The read is **incremental** when the plan carries a usable pump
    cursor (see :func:`_read_fact_rows_for_pump`) and a full read
    otherwise.  Either way the facts that were already applied are not
    applied a second time.
    """
    try:
        rows, new_offset = _read_fact_rows_for_pump(
            plan_dir, after_seq=after_seq,
        )
    except Exception:  # noqa: BLE001 — a missing fact file is "no facts"
        _server.logger.exception(
            "[verification] the fact file could not be read plan=%s",
            plan_id,
        )
        rows, new_offset = [], 0

    applied, last_seq, report = _apply_collected_verification_facts(
        plan_id, plan_dir, rows, after_seq=after_seq,
    )
    if new_offset > 0:
        _write_fact_pump_cursor(plan_dir, last_seq=last_seq, offset=new_offset)
    return applied, last_seq, report


def pump_verification_facts_incremental(
    plan_id: str,
    plan_dir: Any,
    *,
    after_seq: int = 0,
    after_offset: int = 0,
) -> Tuple[int, int, Optional[Dict[str, Any]], int]:
    """Apply the facts written since ``after_offset`` — the **live** pump.

    The difference from :func:`pump_verification_facts` is the read: this
    one starts at a byte offset and reads only what arrived since.  The
    fact file of a long plan grows past tens of megabytes, and re-parsing
    all of it every few seconds would spend the parent's time reading
    history instead of reading what is new.

    Returns ``(applied, last_seq, report, new_offset)``: the same three
    as the full pump, plus the byte offset the next call starts from.

    The stage is **not** marked: the live pump runs while the round is
    running, and the round's stage must stay "waiting for the worker".
    """
    import executor_facts

    try:
        offset = max(0, int(after_offset or 0))
    except (TypeError, ValueError):
        offset = 0
    try:
        rows, new_offset = executor_facts.read_facts_from(
            plan_dir, byte_offset=offset,
        )
    except Exception:  # noqa: BLE001 — a missing fact file is "no facts"
        _server.logger.exception(
            "[verification] the fact file could not be read plan=%s",
            plan_id,
        )
        rows, new_offset = [], offset

    applied, last_seq, report = _apply_collected_verification_facts(
        plan_id, plan_dir, rows, after_seq=after_seq, mark_stage=False,
    )
    _write_fact_pump_cursor(plan_dir, last_seq=last_seq, offset=new_offset)
    return applied, last_seq, report, new_offset


def _apply_verification_facts(
    plan_id: str,
    *,
    verdicts: Optional[List[Dict[str, Any]]] = None,
    progress: Optional[Dict[str, Any]] = None,
    results: Optional[Dict[str, Any]] = None,
    reuse: Optional[Dict[str, Any]] = None,
    plan_dir: Any = None,
    mark_stage: bool = True,
) -> None:
    """Write the worker's claims into the plan's own state.

    The parent is the authority, so the parent writes — with the same
    repository the in-process round uses, so the two paths cannot drift
    apart in what a verdict looks like once it has landed.

    ``plan_dir`` is where the round's stage sidecar lives.  It is
    optional: a caller that has no plan directory simply gets no stage
    marks, and the marks are a witness anyway — they judge nothing.

    ``mark_stage=False`` is what the **live** pump uses.  The live pump
    runs while the round is running; the round is still *waiting for the
    worker* while it runs, and a pump that re-stamped the stage would
    make the round look like it had moved on when it had not — the
    stage would then name a step the round has not entered, and the
    stall check would watch the wrong thing.
    """
    if not verdicts and progress is None and results is None and reuse is None:
        return

    def _mark(stage: str, **details: Any) -> None:
        """Record where the round is — unless the caller asked us not to."""
        if not mark_stage:
            return
        verification_round_stage.mark_stage(plan_dir, plan_id, stage, **details)

    try:
        conn, _routing, verification = _server._open_verification_state()
    except Exception:  # noqa: BLE001 — a closed state means "not applied"
        _server.logger.exception(
            "[verification] the state could not be opened to apply the "
            "worker's facts plan=%s", plan_id,
        )
        return
    try:
        # 2026-12-17: 每条 verdict 之后都打一个点。
        #
        # 这一段是那次卡死最可能发生的地方之一：verdict 是逐条落库的，每一条
        # 都要开事务、写行、提交。卡在某一条上时，**每条**都打点才能让 age
        # 从那一条开始算 —— 只在循环前打一个点的话，age 会从循环开始算，看起来
        # 像是循环本身慢，而不是某一条 verdict 卡住。
        verdict_list = list(verdicts or [])
        total = len(verdict_list)
        _mark("applying_verdicts", total=total)
        for index, verdict in enumerate(verdict_list, start=1):
            try:
                verification.append_verdict(plan_id, dict(verdict))
            except Exception:  # noqa: BLE001 — one bad verdict is not fatal
                _server.logger.exception(
                    "[verification] a verdict could not be applied plan=%s",
                    plan_id,
                )
            _mark("applying_verdicts", index=index, total=total)
        _mark("verdicts_applied", total=total)
        if progress is not None:
            _mark("applying_progress")
            try:
                verification.update_progress_state(
                    plan_id,
                    progress.get("current_vp"),
                    list(progress.get("completed_vps") or []),
                    list(progress.get("failed_vps") or []),
                    list(progress.get("skipped_vps") or []),
                )
            except Exception:  # noqa: BLE001 — the mirror is best-effort
                _server.logger.exception(
                    "[verification] the progress view could not be "
                    "applied plan=%s", plan_id,
                )
            _mark("progress_applied")
        if results is not None:
            _mark("applying_results")
            try:
                verification.save_execution_results(plan_id, dict(results))
            except Exception:  # noqa: BLE001 — the envelope is best-effort
                _server.logger.exception(
                    "[verification] the execution envelope could not be "
                    "applied plan=%s", plan_id,
                )
            _mark("results_applied")
        if reuse is not None:
            _mark("applying_reuse")
            try:
                verification.update_reuse_state(plan_id, dict(reuse))
            except Exception:  # noqa: BLE001 — the judgement is best-effort
                _server.logger.exception(
                    "[verification] the reuse judgement could not be "
                    "applied plan=%s", plan_id,
                )
            _mark("reuse_applied")
    finally:
        try:
            conn.close()
        except Exception:  # noqa: BLE001 — closing must not raise
            pass
        _mark("facts_closed")


def finish_verification_stage(
    plan_id: str,
    *,
    epoch: Optional[int],
    token: str = "",
    outcome: str = "",
    seq: Optional[int] = None,
) -> Any:
    """End the round's generation through the one authoritative door.

    ``state_authority.finish_stage`` is where a stage's ending goes:
    it compares the generation inside the transaction, refuses a stale
    one, and retires the generation so a second ending inside the same
    generation cannot happen.
    """
    try:
        import state_authority
    except Exception:  # noqa: BLE001 — the authority is always there
        _server.logger.exception(
            "[verification] the authority could not be imported plan=%s",
            plan_id,
        )
        return None
    try:
        result = state_authority.finish_stage(
            outcome=str(outcome or ""),
            plan_id=plan_id,
            role="verification",
            epoch=epoch,
            token=str(token or "") or None,
            seq=seq,
        )
    except Exception:  # noqa: BLE001 — a refused ending is not a crash
        _server.logger.exception(
            "[verification] the round's ending could not be written "
            "plan=%s epoch=%s", plan_id, epoch,
        )
        return None
    _server.logger.info(
        "[verification] the round's ending was written plan=%s epoch=%s "
        "outcome=%s", plan_id, epoch, outcome,
    )
    return result


def spawn_verification_round(
    plan_id: str,
    plan_dir: Any,
    project_dir: Any = None,
    *,
    epoch: Optional[int],
    token: str,
    round_number: int = 1,
    max_rounds: int = 0,
    tool_type: Optional[str] = None,
    force: bool = False,
    resumed: bool = False,
    stage_handle: Optional[Any] = None,
    runner: Optional[str] = None,
    round_instance: int = 0,
    continue_instance: bool = False,
) -> Any:
    """Start the round's executor and return its handle.

    The executor is a **process**: the parent polls it for its exit
    status, the watchdog asks it whether the round is still alive, and
    the stop path signals it.  Its record goes into the handle table
    (``server._verification_state``) — the process, the role, the
    generation, the token, the plan directory and the process group,
    and nothing else.  The process is the answer to "is the round
    running?"; a status string beside it would be a second answer, and
    the second answer is the one that goes stale.

    ``round_instance`` is the round's **identity** - the round number is
    not one (the counter can be reset back to 1, so the same number then
    names two different rounds).  The worker needs it to tell "this
    round" from "the previous one"; ``continue_instance`` says whether
    this round **continues** an interrupted one, so the conclusions it
    reached before the interruption stay its own.
    """
    handle = spawn_verification_worker(
        plan_id, plan_dir, project_dir,
        epoch=int(epoch or 0),
        token=token,
        round_number=round_number,
        max_rounds=max_rounds,
        tool=tool_type,
        force=force,
        resume=resumed,
        stage_handle=stage_handle,
        runner=runner,
        round_instance=round_instance,
        continue_instance=continue_instance,
    )
    # 2026-12-22: the **pump cursor** starts on the handle.
    #
    # The sequence number says which facts have been applied; the byte
    # offset says where the fact file was read up to.  Both start where
    # this round's own facts start, and the live pump advances them as
    # it applies facts (see :func:`_live_pump_facts`).
    try:
        handle.fact_seq_applied = _fact_seq_start(handle)
        handle.fact_offset_applied = 0
    except Exception:  # noqa: BLE001 — a handle that cannot carry it is not fatal
        pass
    return handle


def _round_was_cancelled(plan_id: str) -> bool:
    """Whether the operator stopped this plan.

    A round the operator stopped on purpose was **interrupted**, not
    failed: an interrupted task is work a later ``/start`` still owes
    and will do, while a failed one is work the plan has been told will
    not happen.  The difference is the whole point of a pause.
    """
    try:
        import verification_cancel

        return bool(verification_cancel.is_cancelled(plan_id))
    except Exception:  # noqa: BLE001 — a missing flag says "not cancelled"
        return False


def _round_was_interrupted_by_shutdown(plan_id: str, plan_dir: Any = None) -> bool:
    """Whether the server's own shutdown ended this round.

    2026-12-23 (the content-hub incident).  The worker's exit used to
    be read as a crash unless the OPERATOR had stopped the plan, and
    the crash verdict landed on a round the server had taken down with
    it: ``failed`` / ``post_repair_verification_crashed`` on a plan
    whose verification round was still in flight.

    The answer lives in :func:`verification_loop._verification_shutdown_evidence`
    — the in-process mark the shutdown leaves on the plan's own
    verification record, and the checkpoint on disk.  The import is
    lazy for the same reason the other lazy imports here are:
    ``verification_loop`` reaches back into this module.

    Never raises: this runs on the verdict path, where an exception
    would cost the round its verdict.
    """
    try:
        import verification_loop

        return bool(
            verification_loop._verification_shutdown_evidence(plan_id, plan_dir)
        )
    except Exception:  # noqa: BLE001 — an unreadable mark says "not proven"
        _server.logger.exception(
            "[verification] the shutdown evidence could not be read "
            "plan=%s; treating the round as crashed", plan_id,
        )
        return False


def run_verification_round_in_child(
    plan_id: str,
    plan_dir: Any,
    project_dir: Any = None,
    *,
    round_number: int = 1,
    max_rounds: int = 0,
    tool_type: Optional[str] = None,
    force: bool = False,
    resumed: bool = False,
    token: str = "",
    epoch: Optional[int] = None,
    runner: Optional[str] = None,
    budget_seconds: Optional[float] = None,
    round_instance: int = 0,
    continue_instance: bool = False,
) -> Dict[str, Any]:
    """Run ONE verification round in a child process, and report it.

    The round's **measurement** is the round's own work — it runs the
    verification points — and it has to be a **process**: a thread
    cannot be killed and it has no exit status, so "is the round still
    running?" and "how did it end?" would have to be *inferred* from a
    heartbeat that stopped or a log that went quiet.  An inference is
    not a fact, and an inference goes stale.

    The **judgment** — whether the plan repairs and re-runs — stays in
    the parent: that is the chain's work, and the chain lives here.

    What comes back is therefore the child's own answer:

    * ``status`` — ``"round_finished"`` (the child measured and
      stopped), ``"interrupted"`` (the operator stopped the plan),
      ``"interrupted_by_shutdown"`` (2026-12-23: the server's own
      shutdown killed the child), ``"failed"`` (the child died on its
      own), ``"quota_exhausted"`` (the provider chain ran out of
      budget) or ``"running"`` (the budget ran out and the child has
      not said anything yet);
    * ``report`` — what the child measured (it arrives as a **fact**);
    * ``exit_code`` — the child's own status: the fact.
    """
    import executor_runtime
    import verification_worker

    # 2026-12-17: every step of this function says where it is.
    #
    # 2026-12-17 的事故：worker 在 13:48:44 退出，进度视图最后一次写入是
    # 14:00:45，下一次状态变化已经是 15:07:16 —— 中间 **66.5 分钟**没有
    # 任何数据库写入、日志、ledger 事件或文件改动。线程卡在哪一行没人说得
    # 出来：父进程持有 waiter claim，看门狗按设计保持沉默。
    #
    # 所以这里每一步都打一个点：卡住时能立刻知道卡在哪一步，而且所有线程
    # 的栈会被 dump 到计划目录下。打点是**只读旁路**：不改任何判定，不改
    # 返回结构，写失败也不影响这一轮。
    try:
        handle = spawn_verification_worker(
            plan_id, plan_dir, project_dir,
            epoch=int(epoch or 0),
            token=token,
            round_number=round_number,
            max_rounds=max_rounds,
            tool=tool_type,
            force=force,
            resume=resumed,
            runner=runner or verification_worker.ROUND_RUNNER,
            round_instance=round_instance,
            continue_instance=continue_instance,
        )
    except RoundInvalidatedError:
        # 2026-12-30: the round was written off before it could start.
        # The structured answer says so, and says that there is nothing
        # to judge: the round never began, so it measured nothing, and
        # the mark that wrote it off also refuses any ending that would
        # replace the watchdog's verdict.
        _server.logger.warning(
            "[verification] the delegated round was written off before it "
            "could start plan=%s round=%s", plan_id, token,
        )
        return {
            "status": "round_invalidated",
            "report": None,
            "exit_code": None,
            "facts_applied": 0,
            "last_seq": 0,
        }
    verification_round_stage.mark_stage(
        plan_dir, plan_id, "spawned",
        worker_pid=_worker_pid_of(handle),
        epoch=int(epoch or 0),
        token=str(token or ""),
    )

    # The parent is on the hook for this round from here on: the chain
    # waits for the child's exit code and judges the round itself.  The
    # watchdog must not conclude it meanwhile — the ending the watchdog
    # would write comes from a report nobody judged, and a round that
    # was measured but not judged has no verdict to write down.
    _server._claim_verification_round(plan_id)
    verification_round_stage.mark_stage(
        plan_dir, plan_id, "waiting_worker_exit",
        worker_pid=_worker_pid_of(handle),
    )
    try:
        exit_code = wait_verification_worker(
            handle, budget_seconds=budget_seconds,
        )
        verification_round_stage.mark_stage(
            plan_dir, plan_id, "worker_exited", exit_code=exit_code,
        )
        if exit_code is None:
            # The child has not said anything yet: nothing may be
            # concluded about the round.  A quiet child is not a dead
            # child.
            verification_round_stage.mark_stage(
                plan_dir, plan_id, "worker_budget_exhausted",
                worker_pid=_worker_pid_of(handle),
            )
            return {
                "status": "running",
                "report": None,
                "exit_code": None,
                "handle": handle,
                "facts_applied": 0,
                "last_seq": 0,
            }

        # The exit fact: how this generation ended belongs on the ledger,
        # and only the parent may write it.
        try:
            executor_runtime.wait_and_record(handle)
        except Exception:  # noqa: BLE001 — a missing fact is not a crash
            _server.logger.exception(
                "[verification] the round worker's exit could not be recorded "
                "plan=%s", plan_id,
            )
        verification_round_stage.mark_stage(
            plan_dir, plan_id, "exit_recorded", exit_code=exit_code,
        )

        verification_round_stage.mark_stage(plan_dir, plan_id, "pumping_facts")
        applied, last_seq, payload = pump_verification_facts(
            plan_id, plan_dir, after_seq=_fact_seq_cursor(handle),
        )
        verification_round_stage.mark_stage(
            plan_dir, plan_id, "facts_pumped",
            applied=applied, last_seq=last_seq,
        )
        report = _round_report_from_payload(payload)
        if report is None:
            # 2027-01-01: the live pump may have consumed the round's
            # report already — the tick that landed between the child's
            # write and its exit.  The handle kept it.
            report = getattr(handle, "round_report", None)
        if report is None:
            # The last resort: the report is still on disk, whatever the
            # cursor says.
            report = _last_round_report_fact(
                plan_dir, round_number=round_number,
            )

        status = "round_finished"
        quota_exhaustion: Optional[Dict[str, Any]] = None
        if exit_code != 0:
            if exit_code == verification_worker.EXIT_QUOTA_WAIT:
                # 2026-12-12: the child stopped because the provider
                # chain ran out of budget.  It is NOT a failed round:
                # the round never concluded anything about the product,
                # it just stopped and comes back.  The generic
                # ``"failed"`` below would be read as a crash by the
                # caller, and the caller answers a crash by writing
                # ``post_repair_verification_crashed`` — a terminal
                # verdict on a round that only ran out of budget.
                #
                # So the status says what happened, and the fact the
                # child wrote carries the kind of the wait and how
                # long the window says is coming.
                status = "quota_exhausted"
                quota_exhaustion = _quota_exhaustion_fact(plan_dir)
                _server.logger.warning(
                    "[verification] the round ran out of provider quota "
                    "plan=%s round=%s kind=%s wait_sec=%s",
                    plan_id, round_number,
                    (quota_exhaustion or {}).get("wait_kind"),
                    (quota_exhaustion or {}).get("wait_sec"),
                )
            else:
                status = "failed"
            if exit_code < 0 and _round_was_cancelled(plan_id):
                # The operator stopped the plan while the round was
                # running: the round was interrupted, not failed.  A
                # later ``/start`` resumes it, and a failed round would
                # not.
                status = "interrupted"
                _server.logger.warning(
                    "[verification] the round was interrupted by the "
                    "operator's stop plan=%s round=%s", plan_id,
                    round_number,
                )
            elif _round_was_interrupted_by_shutdown(plan_id, plan_dir):
                # 2026-12-23: the SERVER's own shutdown killed the
                # worker.  That is an INTERRUPTION, not a crash: the
                # round never said anything about the product, and the
                # crash verdict the caller writes for a failed round
                # (``post_repair_verification_crashed``) is a terminal
                # answer about a round that was merely put down.
                #
                # The status says which interruption it was, so the
                # caller can tell the server's shutdown from the
                # operator's stop — the two resume differently.
                status = "interrupted_by_shutdown"
                _server.logger.warning(
                    "[verification] the round was interrupted by the "
                    "server's shutdown plan=%s round=%s exit_code=%s",
                    plan_id, round_number, exit_code,
                )

        # The round is over: its handle goes away, so nobody reads a
        # process that is gone as if it were running.
        #
        # The worker's sandbox goes with it: the child's writes live in
        # there, and the round's conclusions came back as facts already.
        verification_round_stage.mark_stage(plan_dir, plan_id, "releasing_sandbox")
        _release_worker_sandbox(handle)
        verification_round_stage.mark_stage(plan_dir, plan_id, "sandbox_released")
        _server._clear_verification_handle(plan_id)
        verification_round_stage.mark_stage(plan_dir, plan_id, "handle_cleared")

        return {
            "status": status,
            "report": report,
            "exit_code": exit_code,
            "facts_applied": applied,
            "last_seq": last_seq,
            "quota_exhaustion": quota_exhaustion,
        }
    finally:
        verification_round_stage.mark_stage(plan_dir, plan_id, "round_returned")
        _server._release_verification_round(plan_id)
        verification_round_stage.mark_stage(plan_dir, plan_id, "claim_released")
        # The live stage is over: the plan leaves the in-memory registry.
        # The sidecar stays — it is the last evidence of where the round
        # was when it ended.
        verification_round_stage.clear_stage(plan_id)


def _worker_pid_of(handle: Any) -> Optional[int]:
    """The worker's pid — or ``None`` when the handle cannot say.

    The pid is what an operator needs to find the child in ``ps``; a
    handle that cannot give one is not a reason to fail the round.
    """
    try:
        pid = getattr(handle, "pid", None)
        return int(pid) if pid is not None else None
    except Exception:  # noqa: BLE001 — an unknown pid is just unknown
        return None


def _fact_seq_start(handle: Any) -> int:
    """The sequence number the plan's facts had reached when this ran.

    The fact file is one file per plan and it **accumulates**: the
    child's facts are numbered after the ones already applied, so the
    parent's pump knows which lines are this round's and which are an
    earlier round's.  Applying an earlier round's verdicts a second
    time would double them.
    """
    try:
        return int(getattr(handle, "fact_seq_start", 0) or 0)
    except (TypeError, ValueError):
        return 0


def _fact_seq_cursor(handle: Any) -> int:
    """The sequence number the pump has applied for this round so far.

    The **live** pump advances this cursor on the handle as it applies
    facts, so the pump that runs after the worker exits continues from
    where the live pump stopped instead of from the beginning of the
    round: every fact is applied once.

    A handle that carries no cursor answers where its own round started
    — the same number the pump used before the live pump existed.
    """
    try:
        applied = int(getattr(handle, "fact_seq_applied", 0) or 0)
    except (TypeError, ValueError):
        applied = 0
    if applied > 0:
        return applied
    return _fact_seq_start(handle)


def _fact_offset_cursor(handle: Any) -> int:
    """The byte offset the live pump has read up to — ``0`` when unknown."""
    try:
        return max(0, int(getattr(handle, "fact_offset_applied", 0) or 0))
    except (TypeError, ValueError):
        return 0


def _routing_last_applied_seq(plan_id: str) -> Optional[int]:
    """The plan's persisted fact cursor, read through the reader that owns it.

    The route does not read the routing row itself: the cursor's
    vocabulary belongs to :mod:`verification_loop`, which owns the one
    reader of it, and the route asks that reader here.  The route still
    holds no SQL against the routing table — it names the row, and the
    reader fetches it.

    ``None`` means **unknown** — the reader could not say where the
    facts got to.  It is NOT ``0``: ``0`` is a real cursor (the plan
    has applied no fact yet), and the two mean opposite things.
    """
    # The import is inside the function: ``verification_loop`` reaches
    # back into ``server``, so a module-level edge would close a cycle.
    try:
        import verification_loop
    except Exception:  # noqa: BLE001 — a missing reader says "unknown"
        _server.logger.exception(
            "[verification_cursor] the cursor reader could not be imported "
            "plan=%s", plan_id,
        )
        return None
    reader = getattr(verification_loop, "_read_plan_applied_cursor", None)
    if reader is None:
        _server.logger.warning(
            "[verification_cursor] the cursor reader is missing plan=%s",
            plan_id,
        )
        return None
    try:
        value = reader(plan_id)
    except Exception:  # noqa: BLE001 — a failed read says "unknown"
        _server.logger.exception(
            "[verification_cursor] the plan's cursor could not be read "
            "plan=%s", plan_id,
        )
        return None
    if value is None:
        return None
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def _round_end_seq(
    plan_id: str, last_seq: Any, applied: Any
) -> Optional[int]:
    """The sequence number the round's ending may carry — or ``None``.

    The ending goes through the authority, and the authority has a
    replay guard: a sequence number that is not greater than the
    plan's stored cursor is taken as a fact that has ALREADY been
    applied.  The guard answers ``ok`` and writes NOTHING — not the
    cursor, not even the phase's ending.  A round would then end
    without its ending landing, and nothing would say why.

    So the ending carries a sequence number only when it is CERTAINLY
    not a replay:

    * nothing was applied → there is no sequence number to carry;
    * the pump's last sequence number is missing or is not a number →
      there is nothing to carry;
    * the plan's cursor is unknown → it cannot be told whether this
      sequence number is a replay, so nothing is offered;
    * the sequence number is not strictly past the cursor → it IS a
      replay, so nothing is offered.

    ``None`` is the safe answer in every one of those cases: the
    ending still lands (the phase still finishes), it simply does not
    claim to have moved the cursor.
    """
    try:
        applied_count = int(applied)
    except (TypeError, ValueError):
        return None
    if applied_count <= 0:
        return None
    try:
        sequence = int(last_seq)
    except (TypeError, ValueError):
        return None
    if sequence <= 0:
        return None
    cursor = _routing_last_applied_seq(plan_id)
    if cursor is None:
        return None
    if sequence <= cursor:
        return None
    return sequence


#: The stop reason a round gets when it exited cleanly but its report
#: carries **no verdict at all**.
#:
#: 2026-12-09: this word exists because of a production incident.  A
#: round whose report said ``FAILED`` — 89 verification points, 86
#: PASSED / 1 FAILED / 2 deferred, with both ``overall_status`` and
#: ``final_verdict`` reading ``FAILED`` — was judged **passed**, and the
#: plan was closed as ``completed``.  The cause was this: the round
#: runner sends only the report (the judgment is the parent's job), and
#: the old code read "the child said nothing about the verdict" as
#: "passed" whenever the child exited ``0``.  Five minutes later the
#: repair that came to write the failure was refused with
#: ``STALE_EPOCH`` — the generation had been retired by that very
#: "passed".
#:
#: So the fallback is a **failure**.  A round that says nothing about
#: the deliverable has not said the deliverable is good, and a verdict
#: nobody wrote must never be the one that closes a plan.
VERIFICATION_REPORT_WITHOUT_VERDICT = "verification_report_without_verdict"


def _round_verdict_text(payload: Dict[str, Any]) -> str:
    """The verdict the round's payload carries — its text, or ``""``.

    Two envelopes wrap the report, and this function looks through
    both.  The worker emits ``{"report": report}``
    (:func:`verification_worker.round_runner`), and the fact row wraps
    that once more, so the report body is found at
    ``payload["report"]`` or at ``payload["report"]["report"]``.  A
    payload with no report envelope at all **is** the report.

    The verdict is read with the persistence layer's own rule —
    :meth:`verification_persistence.VerificationPersistenceManager._derive_final_verdict`
    — so the key order (``final_verdict`` → ``overall_status`` →
    ``verdict`` → ``status``) and the "the verdict may be a dict" rule
    are the framework's, not a second copy of them that can drift.
    """
    report = payload.get("report")
    if not isinstance(report, dict):
        # No report envelope: the payload itself is the report.
        report = payload
    candidates = [report]
    nested = report.get("report")
    if isinstance(nested, dict):
        candidates.append(nested)
    for candidate in candidates:
        text = VerificationPersistenceManager._derive_final_verdict(candidate)
        if text:
            return text
    return ""


def _verdict_status(verdict_text: str) -> str:
    """The round's status for a verdict text — fail-safe by construction.

    ``normalize_result_verdict`` is the framework's own rule for "what
    does this word mean" (``verification_persistence``): it maps the
    spellings it knows onto ``passed`` / ``failed`` / ``skipped`` /
    ``unknown``, and it **raises** for a spelling it does not know.

    ``PARTIAL`` is the one word that needs a decision of its own: it is
    not in that vocabulary, and it is **not** a pass — some of the
    verification points failed.  It is recorded as ``failed`` (fail
    safe): the round did not verify the deliverable, so the chain must
    not close the plan as if it had.

    So: only a verdict that resolves to ``passed`` is a pass.  Every
    other word — ``failed``, ``partial``, ``skipped``, ``unknown``, a
    spelling nobody knows — is a failure.  There is no third answer
    here: this function turns "what the report said" into "the status
    the plan may be closed with", and a status it cannot vouch for must
    not be the one that closes a plan.
    """
    try:
        resolved = normalize_result_verdict(verdict_text)
    except ValueError:
        # A spelling nobody knows is not a pass.
        return "failed"
    if resolved == "passed":
        return "passed"
    return "failed"


def _judge_round(
    report: Optional[Dict[str, Any]], *, exit_code: Optional[int]
) -> Dict[str, Any]:
    """The round's outcome: what the child judged, and how it ended.

    The child sends both halves: the round's report (what was
    measured) and the judgment it reached about it.  The judgment is
    what the ending is written from; the exit code is what says
    whether the round got to keep that judgment at all.

    A child that exited with anything but ``0`` has not reached a
    verdict — whatever it managed to say, the round failed.

    A child that exited with ``0`` has said how the round **ended**,
    not that the round **passed**.  The round runner sends no judgment
    half at all (the judgment is the parent's job), so the verdict is
    read from the report the child sent — and a report that carries no
    verdict is a **failure** (see
    :data:`VERIFICATION_REPORT_WITHOUT_VERDICT`), never a pass.
    """
    payload: Dict[str, Any] = dict(report or {})
    judgment = payload.get("judgment")
    if not isinstance(judgment, dict):
        judgment = payload
    outcome: Dict[str, Any] = dict(judgment)
    status = str(outcome.get("status") or "")
    stop_reason = str(outcome.get("stop_reason") or "")
    if exit_code is None:
        # The child has not said anything yet: nothing may be
        # concluded about the round.
        status = status or "running"
    elif exit_code != 0:
        import verification_worker as _worker

        if exit_code == _worker.EXIT_QUOTA_WAIT:
            # 2026-12-12: the child stopped because the provider chain
            # ran out of budget.  That is not a failed round: the round
            # never concluded anything about the product, it stopped
            # and comes back.  The status says so, so the caller parks
            # the round instead of writing a terminal verdict on it.
            status = "quota_exhausted"
            stop_reason = stop_reason or "waiting_for_quota"
        else:
            status = "failed"
            if exit_code < 0:
                # ``Popen`` reports a signalled child as a negative
                # signal number.
                stop_reason = stop_reason or "verification_worker_killed"
            else:
                stop_reason = stop_reason or "verification_worker_failed"
    else:
        # The child exited cleanly.  A clean exit says the round
        # ENDED; it says nothing about the round PASSED.
        #
        # 2026-12-09: the old line here was ``status = status or
        # "passed"``, and it closed a plan whose verification report
        # said FAILED.  The verdict is read from the report instead,
        # and a report with no verdict is a failure — never a pass.
        if not status:
            verdict_text = _round_verdict_text(payload)
            if verdict_text:
                status = _verdict_status(verdict_text)
            else:
                status = "failed"
                stop_reason = (
                    stop_reason or VERIFICATION_REPORT_WITHOUT_VERDICT
                )
    outcome["status"] = status
    outcome["stop_reason"] = stop_reason
    outcome["exit_code"] = exit_code
    outcome["report"] = payload.get("report")
    return outcome


def reap_verification_round(
    plan_id: str, state: Optional[Dict[str, Any]]
) -> Optional[Dict[str, Any]]:
    """Conclude a delegated round whose child process is gone.

    ``None`` means the child is still running: it has not said
    anything yet, so nothing may be concluded about the round.  A
    quiet log is an inference, and an inference must not end a round
    that is still going — the exit status is the fact, and there is no
    exit status yet.

    Otherwise the child's own exit status is the fact, and the round
    is ended from it: the facts the child wrote are applied here, in
    the parent's process, against the parent's database, and the
    ending is written through the authority — the generation the round
    owned is retired there, so a second ending inside the same
    generation cannot happen.
    """
    import executor_runtime

    process = _server._process_of(state)
    if process is None:
        return None
    try:
        exit_status = process.poll()
    except Exception:  # noqa: BLE001 — a poll that fails says nothing
        return None
    if exit_status is None:
        return None

    plan_dir = _server._plan_dir(plan_id)
    epoch = int((state or {}).get("epoch") or 0) or None

    # The exit fact: how this generation ended belongs on the ledger,
    # and only the parent may write it.
    handle = _server._verification_worker_handle(plan_id)
    if handle is not None:
        try:
            executor_runtime.wait_and_record(handle)
        except Exception:  # noqa: BLE001 — a missing fact is not a crash
            _server.logger.exception(
                "[verification] the worker's exit could not be recorded "
                "plan=%s", plan_id,
            )

    # Where the pump continues from.  A LIVE handle knows: it carries
    # the sequence number its own round started from, which is exactly
    # what this round's facts follow — and, once the live pump has run,
    # the sequence number it has already applied.  A handle that is
    # GONE — a restart, where the process table did not survive — does
    # not, and then the plan's own persisted cursor is the answer: it is
    # where the facts had reached when the last ending landed.  Without
    # it the pump would re-apply every fact the plan has ever applied,
    # and a verdict applied twice is a verdict written twice.
    #
    # The pump's own sidecar is the second witness: the live pump wrote
    # the sequence number it had applied there, so a restart that lost
    # the handle still knows where the facts got to.  The **larger** of
    # the two wins: skipping a fact that was never applied loses it, and
    # applying one twice writes it twice — the larger cursor is the one
    # that cannot lose a fact.
    #
    # An UNKNOWN cursor (the row is not there, the read failed) keeps
    # the old fallback of 0: re-applying facts is wasteful, skipping
    # facts that were never applied loses them.
    after_seq = _fact_seq_cursor(handle)
    if handle is None:
        candidates: List[int] = []
        persisted = _routing_last_applied_seq(plan_id)
        if persisted is not None:
            candidates.append(int(persisted))
        sidecar = _read_fact_pump_cursor(plan_dir)
        if sidecar is not None:
            try:
                candidates.append(int(sidecar.get("last_seq") or 0))
            except (TypeError, ValueError):
                pass
        after_seq = max(candidates) if candidates else 0

    applied, last_seq, report = pump_verification_facts(
        plan_id, plan_dir, after_seq=after_seq,
    )
    outcome = _judge_round(report, exit_code=int(exit_status))
    outcome["facts_applied"] = applied
    outcome["last_seq"] = last_seq

    status = str(outcome.get("status") or "")
    stop_reason = str(outcome.get("stop_reason") or "")
    if status == "quota_exhausted":
        # 2026-12-12: the delegated round stopped because the provider
        # chain ran out of budget.  The round is PARKED, not concluded:
        # no terminal verdict is written, the round number and the
        # verdicts it already collected stay, and the resume picks the
        # round up in place.
        #
        # The terminal write below must NOT run for this status: it
        # would close the plan on a round that only ran out of budget.
        _park_verification_round_for_quota(
            plan_id, 0, _quota_exhaustion_signal_from_fact(
                _quota_exhaustion_fact(plan_dir)
            ),
        )
        outcome["status"] = status
        outcome["stop_reason"] = stop_reason
        # 2026-12-12 (review round 2, finding 3): the round's handle and
        # its connection go away here too, exactly as they do on every
        # other exit path below.  This branch used to return BEFORE the
        # cleanup, and the two things it left behind were not harmless:
        #
        # * the handle — the watchdog tips every 30 seconds, and a handle
        #   whose child process is gone made it enter the reap AGAIN.
        #   The second reap pumped the facts from the START (the handle
        #   carries the sequence number its own round started from), so
        #   the round's verdicts were applied a second and a third time
        #   and the verdict count grew with every tick;
        # * the connection — the plan's long-lived state.db connection
        #   was never released on this path, and every parked round
        #   leaked one.
        #
        # The round is parked, not running: the child is gone, so nobody
        # may read a process that is not there as if it were still
        # running, and the resume opens its own connection.
        #
        # The worker's sandbox goes with the handle: the child is gone,
        # so nobody will write into that copy again.
        _release_worker_sandbox(handle)
        _server._clear_verification_handle(plan_id)
        _release_verification_connection(plan_id)
        return outcome
    # 2026-11-20 (VP-013): the round's own token.  It names the round
    # this ending belongs to, and the zombie check needs it: a round the
    # watchdog declared dead has been written off already, and whatever
    # its child said on the way out is not the plan's to accept.
    round_token = str((state or {}).get("token") or "").strip()
    if (
        status == "failed"
        and int(exit_status) < 0
        and _round_was_cancelled(plan_id)
    ):
        # The operator stopped the plan while the round was running.
        # The round was **interrupted** — it is not a failed round, and a
        # failed round is not one a later ``/start`` resumes.
        status = "interrupted"
        outcome["status"] = status
        _server.logger.warning(
            "[verification] the delegated round was interrupted by the "
            "operator's stop plan=%s exit_code=%s", plan_id, exit_status,
        )
    elif status == "failed" and _round_was_interrupted_by_shutdown(
        plan_id, plan_dir,
    ):
        # 2026-12-23: the SERVER's own shutdown killed the worker.  The
        # round was interrupted, not failed — it said nothing about the
        # product, and the terminal write below would answer for a round
        # that was merely put down.  The checkpoint the shutdown left
        # behind and the next boot's recovery scan own the plan.
        status = "interrupted"
        outcome["status"] = status
        _server.logger.warning(
            "[verification] the delegated round was interrupted by the "
            "server's shutdown plan=%s exit_code=%s", plan_id, exit_status,
        )
    dead_round = _server._round_is_invalidated(plan_id, round_token)
    if dead_round:
        _server.logger.warning(
            "[verification] the round was declared dead; its verdict is not "
            "the plan's to accept plan=%s round=%s", plan_id, round_token,
        )
    elif status and status not in ("running", "interrupted"):
        try:
            _server._persist_verification_terminal(
                plan_id, status, stop_reason, epoch=epoch,
                round_token=round_token or None,
            )
        except Exception:  # noqa: BLE001 — a refused ending is not a crash
            _server.logger.exception(
                "[verification] the round's verdict could not be written "
                "plan=%s", plan_id,
            )
        if epoch is not None:
            # The ending goes through the authority: it compares the
            # generation inside the transaction and retires it, so a
            # second ending inside the same generation cannot happen.
            #
            # The sequence number goes with it, so the authority writes
            # the plan's cursor forward in the SAME transaction as the
            # ending.  The route writes no cursor of its own: a replay
            # sequence number would be swallowed by the authority's
            # guard, and the ending with it — which is why the number is
            # only offered when it is certainly not a replay.
            finish_verification_stage(
                plan_id, epoch=epoch, outcome=status, token=round_token,
                seq=_round_end_seq(plan_id, last_seq, applied),
            )

    # The round is over: its handle and its record go away, so nobody
    # reads a process that is gone as if it were running.
    #
    # 2026-11-20 (VP-013): only the **handle** goes away here.  The
    # legacy table is the in-process round's own record (its thread,
    # its facts) — a delegated round's reaping is not that round's
    # business, and dropping the entry here took the record away from
    # a thread that was still running.
    #
    # The worker's sandbox goes with the handle: the child is gone, so
    # the copy of the state database it wrote into is worth nothing.
    _release_worker_sandbox(handle)
    _server._clear_verification_handle(plan_id)
    _release_verification_connection(plan_id)
    return outcome


def _release_verification_connection(plan_id: str) -> None:
    """Close the plan's long-lived state.db connection, if any."""
    conn = _server._release_verification_connection(plan_id)
    if conn is None:
        return
    try:
        conn.close()
    except Exception:  # noqa: BLE001 — closing must not raise
        pass


def _interrupted_tasks_with_reason(
    interrupted_tasks: List[Dict[str, Any]], reason: Optional[str]
) -> List[Dict[str, Any]]:
    """Stamp the pause's reason onto every interrupted task.

    A task-level reason that contradicts the checkpoint-level one is a
    lie inside the document: the resume reads both as the same fact.
    The caller's reason therefore wins — the rows are re-stamped rather
    than trusted, because a row that says "user_stopped" next to a
    checkpoint that says "base_drift_conflicts" cannot both be true.
    """
    stamped: List[Dict[str, Any]] = []
    for task in interrupted_tasks or []:
        if isinstance(task, dict):
            stamped.append({**task, "reason": reason})
        else:
            # Not a mapping: ``pause_state`` turns such an entry into a
            # row of nulls anyway — keep it one, but with the reason
            # filled in, so every row tells the same story.
            stamped.append({"reason": reason})
    return stamped


def _write_verification_checkpoint(
    plan_dir: Path,
    *,
    project_dir: Optional[str],
    round_n: int,
    verdicts: List[Dict[str, Any]],
    interrupted_tasks: List[Dict[str, Any]],
    reason: Optional[str] = None,
) -> Dict[str, Any]:
    """Record the interrupted verification round in ``pause_state.json``.

    ``pause_state.write_pause_checkpoint`` owns the document shape (and
    the fixed key set of an interrupted-task entry); the verdict list is
    verification-specific, so it is added on top of the document the
    module wrote and the file is rewritten atomically. Two writes, one
    of them a superset: a crash between them leaves a checkpoint
    without the verdicts — still a valid checkpoint, just a poorer one.

    The verdict list is what makes the pause worth anything: it is the
    round's work, already done, that a resume must not redo.

    ``reason`` is the caller's own truth about *why* the round was
    interrupted: ``/stop`` says ``user_stopped``, another caller may
    say something else entirely (the base drifted, the verdicts
    conflict). It is written verbatim — this function does not get to
    rewrite the caller's reason into its own favourite. A missing
    reason is written as ``null`` and logged as
    ``pause_reason_unavailable`` rather than guessed at, because a
    guessed reason is indistinguishable from a real one once it is on
    disk.
    """
    from pause_state import checkpoint_path, write_pause_checkpoint
    from utils.atomic_io import atomic_write_json

    if reason is None:
        _server.logger.warning(
            "pause_reason_unavailable: the verification pause of round %s "
            "records no reason; the checkpoint stores null",
            round_n,
        )

    checkpoint = write_pause_checkpoint(
        plan_dir,
        kind="verification",
        project_dir=project_dir,
        reason=reason,
        interrupted_tasks=_interrupted_tasks_with_reason(
            interrupted_tasks, reason,
        ),
        unfinished_tasks=[],
        verification_round=int(round_n),
    )
    checkpoint["verdicts"] = list(verdicts or [])
    atomic_write_json(
        checkpoint_path(plan_dir), checkpoint, logger=_server.logger,
    )
    return checkpoint


def _surviving_vp_ids(handles: List[Any]) -> List[str]:
    """The VPs whose process is still alive after the stop's hard kill.

    Why this exists
    ---------------
    The stop's kill is best-effort, and its log line says what it
    *intended* to kill, not what it killed: a sub-agent whose process
    the kill could not reach keeps running, and its verdict lands
    minutes later.  A production round did exactly that — fifteen VPs
    were "killed" at 15:14 and produced their verdicts between 15:13
    and 15:36 — while the routing row said the plan was parked.

    The kill escalates SIGTERM → SIGKILL and waits for the process to
    go, so a process that is still there afterwards is a process the
    kill did not reach.  That is the signal this function reports.

    Two things are deliberately NOT survivors:

    * a handle with no process on it — there is nothing running that
      the handle names;
    * a liveness that cannot be read — "I could not look" is not
      evidence that the round is still busy, and refusing to park a
      plan on a reading failure would strand plans that did stop.

    A pid the kernel handed back to somebody else in the meantime
    would be a false survivor; the window is the kill's own seconds,
    and the only process that could take that pid is another
    sub-agent of the same round — which is still work that did not
    stop.
    """
    survivors: List[str] = []
    for handle in handles:
        vp_id = getattr(handle, "vp_id", "") or ""
        try:
            pid = int(getattr(handle, "pid", 0) or 0)
        except (TypeError, ValueError):
            continue
        if pid <= 0:
            continue
        try:
            import process_reaper

            alive = bool(process_reaper._alive(pid))
        except Exception:  # noqa: BLE001 — an unreadable pid is not a busy one
            alive = False
        if alive:
            survivors.append(vp_id)
    return survivors


#: The plan-level phase a stop parks the plan at while the stop is in
#: progress.  ``plan_state`` owns the vocabulary; this is the one name
#: this module writes (G1 — one plan-level stopping phase, shared by
#: execution / verification / repair).
_USER_STOPPING_PHASE = "user_stopping"


def _stop_survivors(plan_id: str) -> List[Dict[str, Any]]:
    """The live processes this plan's verification work still has.

    A snapshot of the plan's own process tree — the registered
    verification sub-agents and the repair executor — taken while the
    stop is being issued.  It is what the operator is told is still
    running, and it is the evidence the background layer works from.
    """
    import verification_quiesce

    try:
        return list(verification_quiesce.survivors_snapshot(plan_id))
    except Exception:  # noqa: BLE001 — a scan that fails is an empty scan
        _server.logger.exception(
            "[stop_verification] survivor scan failed plan=%s", plan_id,
        )
        return []


def _stopping_answer(
    plan_id: str,
    *,
    previous_phase: str,
    survivors: List[Dict[str, Any]],
    round_n: int = 0,
    interrupted_vp_count: int = 0,
    reason: str = "user_stopped",
) -> Dict[str, Any]:
    """The answer a stop gives while the stop is still in progress.

    ``status`` is ``stopping`` — not ``stopped``: the plan is on its
    way down and the answer says so.  ``survivors`` says what was
    still running when the stop was asked for, and ``previous_phase``
    says which half of the verification chain the stop came from, so a
    caller can tell a stopped round from a stopped repair.

    The pause contract is unchanged (G6): the stop is a pause, the
    round and its verdicts are on disk, and a later ``/start`` resumes
    this round.
    """
    import stop_state

    return {
        "status": "stopping",
        "plan_id": plan_id,
        "stop_scope": stop_state.SCOPE_VERIFICATION,
        "previous_phase": previous_phase,
        "survivors": list(survivors or []),
        "stopped_at": datetime.now().isoformat(),
        "reason": reason,
        "current_round": round_n,
        "paused": True,
        "round": round_n,
        "interrupted_vp_count": interrupted_vp_count,
        # Whether the plan still had work running when the stop was
        # asked for.  A stop that is still in progress is a stop of a
        # plan that is still busy — the answer says both.
        "still_running": bool(survivors),
    }


def _stopping_status_answer(
    plan_id: str, payload: Dict[str, Any],
) -> Dict[str, Any]:
    """The status answer, with the stopping half when the plan is stopping.

    A plan that is stopping is not a plan with a status: it is a plan on
    its way down.  The answer has to say so — ``verification_status`` is
    ``stopping`` (not ``running``: the work is being taken down; not
    ``stopped``: the stop has not finished), ``stop_scope`` names the
    work that is shutting down, ``previous_phase`` says which phase the
    stop came from, and ``survivors`` names what was still running when
    the reader asked.

    A plan that is NOT stopping keeps the answer it always published —
    the same keys, the same values — so a reader never has to wonder
    whether a missing field means "no stop" or "this build does not
    report it".  The stopping fields are **absent** on such a plan, not
    null: a reader that sees ``survivors: null`` on every plan learns to
    ignore them.
    """
    record = _plan_stop_record(plan_id)
    if record is None:
        return payload

    answer = dict(payload)
    answer["verification_status"] = "stopping"
    answer["stopping"] = True
    answer["stop_scope"] = str(getattr(record, "scope", "") or "")
    answer["previous_phase"] = str(getattr(record, "previous_phase", "") or "")
    answer["survivors"] = _stop_survivors(plan_id)
    return answer


def _start_stop_supervisor(plan_id: str) -> None:
    """Hand the stop over to the background supervisor.

    The supervisor owns the quiet window: it waits for the plan to fall
    silent, sweeps what is left (the cooperative dispatch stop first,
    signals only for what ignores that), and calls the finalize
    callback with the verdict.

    One supervisor per plan: the module reuses a running one instead of
    starting a second judge of the same silence, so a stop that is
    asked for twice stays one stop.
    """
    import stop_supervisor

    try:
        stop_supervisor.start(plan_id, finalize=_finalize_verification_stop)
    except Exception:  # noqa: BLE001 — a stop without a supervisor is still a stop
        _server.logger.exception(
            "[stop_verification] could not start the stop supervisor "
            "plan=%s", plan_id,
        )


#: The finalize callback re-checks for silence before it believes the
#: plan is quiet.  The supervisor already waited for its own quiet
#: window; this is the net for the gap between that verdict and the
#: write that follows it — a plan that starts new work in that gap is
#: not quiet, and the phase must not claim that it stopped.
_FINALIZE_QUIET_SECONDS = 0.5
_FINALIZE_MIN_SCANS = 1
_FINALIZE_MAX_SECONDS = 3.0
_FINALIZE_POLL_SECONDS = 0.1


def _finalize_quiet_check(plan_id: str) -> Tuple[bool, List[Any]]:
    """Is the plan really quiet right now?  ``(quiet, survivors)``.

    Two steps, cheapest first:

    1. **a scan** — a plan that still has work running must not make
       the callback sit in a wait window before it says so;
    2. **the wait** — the supervisor's quiet window closed a moment
       before this callback ran, and a plan that starts new work in that
       gap is not quiet.

    A check that fails is not a verdict: the plan is reported as busy,
    because "I could not tell" is not "it stopped".
    """
    import verification_quiesce

    try:
        survivors = list(verification_quiesce.survivors_snapshot(plan_id))
    except Exception:  # noqa: BLE001 — a failed scan is not a quiet verdict
        _server.logger.exception(
            "[stop_verification] the survivor scan failed plan=%s", plan_id,
        )
        return False, []
    if survivors:
        return False, survivors

    try:
        result = verification_quiesce.wait_for_quiescence(
            plan_id,
            quiet_seconds=_FINALIZE_QUIET_SECONDS,
            min_scans=_FINALIZE_MIN_SCANS,
            max_seconds=_FINALIZE_MAX_SECONDS,
            poll_interval=_FINALIZE_POLL_SECONDS,
        )
    except Exception:  # noqa: BLE001 — a failed wait is not a quiet verdict
        _server.logger.exception(
            "[stop_verification] the silence re-check failed plan=%s", plan_id,
        )
        return False, []

    if result.quiet:
        return True, []
    return False, list(result.survivors)


def _record_verification_stopped(verification, plan_id: str) -> None:
    """Record "the operator stopped this plan" on the verification row.

    The verification row is the **only** durable trace that a plan was
    stopped by hand: the routing row says where the plan IS, the
    execution row says how a run ended, and neither of them says
    "somebody pressed stop".  A stop that loses the race for the
    routing row must still leave this trace behind — otherwise the plan
    silently loses the fact that it was ever stopped.

    Two writes, in this order: the row itself (the durable one), then
    the in-memory mirror (the fast one a reader sees first).  Neither
    is allowed to raise: a stop that cannot be recorded must not turn
    into a crash of the background layer.

    The mirror write is conditional, and the condition is the
    process-facts-first rule (2026-11-13): a record that still has a
    process behind it belongs to a DELEGATED round, and that record is
    a handle record — it answers "is the round running?", not "what was
    the round's verdict".  The durable row above is the one that says
    "the operator stopped this plan"; the mirror only carries the
    status for a round that runs in this process.
    """
    try:
        verification.mark_stopped(plan_id, "user_stopped")
    except Exception:  # noqa: BLE001 — the phase is the important write
        _server.logger.exception(
            "[stop_verification] could not write the verification row "
            "plan=%s", plan_id,
        )
    state = _server._legacy_round_record(plan_id)
    if state and _server._process_of(state) is None:
        # 2026-11-13 (process facts first): a DELEGATED round's record
        # is a handle record — the process, the token, the generation and
        # the start time.  It has no status string, and writing one
        # would put a second answer to "is the round running?" into the
        # record: an answer that is read as truth long after the process
        # it describes is gone.  The stop says the round is over by
        # taking the record away (below), not by writing into it.
        state.update({
            "verification_status": "loop_stopped",
            "stop_reason": "user_stopped",
            "updated_at": datetime.now().isoformat(),
        })


def _finalize_verification_stop(plan_id: str) -> None:
    """The background layer's verdict on a stop.

    Called by the supervisor once the plan has fallen silent (or once
    the hard limit was reached).  Two cases, and the difference is the
    whole point of the phase:

    * **the plan is quiet** — it is parked at the phase it came from (a
      paused round at ``verification``, a stopped repair at
      ``verification_repairing``), the verification row is written
      terminal, the services the round started are reaped, and the stop
      record is cleared;
    * **the plan is not quiet** — the phase stays ``user_stopping``,
      because a plan that is still working is not a stopped plan, and
      the stop record stays too, because the stop is still in progress.

    The phase write is a CAS on ``user_stopping``: a plan another path
    has already moved is not overwritten — that row is no longer the
    stop's to write.  The stop record is cleared anyway: the stop is
    over, whatever the plan did afterwards.

    Losing that race does **not** make the stop a no-op: the
    verification row is marked stopped either way
    (:func:`_record_verification_stopped`), because that row is the
    only durable trace that the operator stopped this plan.  A stop
    that lost the race for the phase but left no trace at all is how a
    stopped plan ends up looking like a plan that was merely queued.

    The callback is handed the plan id alone, and the supervisor's
    survivors ride on it (see ``stop_supervisor._bind_finalize``).  A
    non-empty handover is a verdict of its own — the plan was not quiet
    — so it is honoured without a second look: the phase stays
    ``user_stopping`` and nothing is written terminal.  An empty handover
    is not a verdict, so the survivors are looked up here
    (:func:`_finalize_quiet_check`) before anything is parked.
    """
    import stop_state

    # The survivors the supervisor hands over ride on the plan id when
    # the callback takes the plan id alone (see ``stop_supervisor``).
    # They are read BEFORE the id is flattened to a plain string.
    survivors = list(getattr(plan_id, "survivors", []) or [])
    plan_id = str(plan_id)

    if survivors:
        # The supervisor could not stop this work — at the hard limit
        # that is exactly what it hands over.  A plan that is still
        # working is not a stopped plan: the phase stays put, the stop
        # record stays (the stop is still in progress), and nothing is
        # written terminal.
        _server.logger.warning(
            "[stop_verification] the supervisor handed over live work — "
            "the phase stays '%s' plan=%s survivors=%s",
            _USER_STOPPING_PHASE, plan_id, len(survivors),
        )
        return

    quiet, survivors = _finalize_quiet_check(plan_id)
    if not quiet:
        _server.logger.warning(
            "[stop_verification] the plan is still busy — the phase "
            "stays '%s' plan=%s survivors=%s",
            _USER_STOPPING_PHASE, plan_id, len(survivors),
        )
        return

    record = stop_state.get(plan_id)
    previous_phase = record.previous_phase if record is not None else ""
    target_phase = (
        "verification_repairing"
        if previous_phase == "verification_repairing"
        else "verification"
    )

    try:
        conn, routing, verification = _open_verification_state()
    except (sqlite3.OperationalError, OSError):
        _server.logger.exception(
            "[stop_verification] could not open the state db plan=%s",
            plan_id,
        )
        return

    try:
        try:
            routing.try_mark_phase(
                plan_id, (_USER_STOPPING_PHASE,), target_phase,
            )
        except Exception:  # noqa: BLE001 — another path owns the row now
            _server.logger.warning(
                "[stop_verification] the plan was moved by another path — "
                "the phase was yielded to it, but the verification row is "
                "marked stopped plan=%s", plan_id,
            )
            # 相位让给了另一条路径（这一轮被打断的 verdict 写入把 routing 行
            # 从 ``user_stopping`` 挪回了它自己的相位），但**操作者停过这条
            # 计划**这件事必须留下痕迹 —— 验证行是「它被停过」的唯一持久
            # 证据。没有它，这条计划在列表里就只是一条失败 / 等待的计划，
            # 「停过」这个事实凭空消失。
            #
            # 注意：这里**不动 CAS**。相位仍然不覆盖别人的写（那条路径对
            # 自己的相位负责）；这次只保证验证行记下「操作者停过」。
            _record_verification_stopped(verification, plan_id)
            # The stop is over: the row is not ours to write any more,
            # but the record must not gate the next run.
            stop_state.clear(plan_id)
            return
        _record_verification_stopped(verification, plan_id)
    finally:
        conn.close()

    # The services the round started are reaped now and not before: the
    # round owned them, and the round is really over now.
    try:
        _server._reap_managed_services(
            plan_id, _server._plan_dir(plan_id), "verification_stopped",
        )
    except Exception:  # noqa: BLE001 — the reap never raises by design
        _server.logger.exception(
            "[stop_verification] could not reap the managed services "
            "plan=%s", plan_id,
        )

    # The stop is over: the record must not gate the next run.
    stop_state.clear(plan_id)


@router.post("/api/verification/{plan_id}/stop", deprecated=True)
def stop_verification(plan_id: str):
    """Ask for the plan's verification work to stop — and answer fast.

    **DEPRECATED (2026-12-08) — use**
    ``POST /api/plan/{plan_id}/lifecycle/stop``.

    This endpoint names the side in its URL, so a caller has to know
    whether it wants the execution side or the verification side before
    it can pick one. The facade says "stop this plan" and the backend
    decides — by who is running right now. The endpoint keeps working
    (external callers still use it); it carries a ``Deprecation: true``
    header, an OpenAPI ``deprecated`` flag, and a warning in the log
    naming the successor.

    2026-11-20 — this endpoint used to do its killing on the request
    thread and then answer ``{"status": "stopped"}``: the routing row
    was CASed back to ``verification`` (or back to ``verification_running``
    when a sub-agent survived the kill) and the verification row was
    written ``loop_stopped`` — while the round was still burning
    tokens.  The answer and the plan's truth were two different things.

    A stop is a process, not an instant, and the process has an order
    (G2 — close the gate first, then issue the stop layer by layer):

    1. **close the gate** — the routing row is CASed to the plan-level
       ``user_stopping`` phase and the stop record is written.  From
       here the plan says "a stop is in progress", and the spawn gate
       refuses to start new work for it;
    2. **issue the stop, layer by layer** — the cancel flag goes up
       first (the executor skips every VP it has not started), then the
       repair executor gets its SIGTERM (its own handler stops its
       sub-agents cooperatively), and the background supervisor takes
       the rest: it stops this plan's live dispatches cooperatively and
       escalates to signals only for what ignores that;
    3. **answer ``stopping``** — the request comes back in milliseconds,
       with the work that was still running.

    The phase is NOT flipped to a stopped phase here (G3): that
    decision belongs to the background layer, once the plan is really
    quiet.  A phase that claims the work stopped while it is still
    running is the bug this endpoint used to have.

    The response is still a pause, not a discard: it reports paused,
    round and interrupted_vp_count, and a later /start reads the
    checkpoint through _resolve_start_round and resumes this round.
    The round's verdicts are not lost either: before the request
    returns, _write_verification_checkpoint records the round, those
    verdicts and the interrupted VPs in pause_state.json.
    """
    # The deprecation warning goes on **first**: a caller that is told the
    # endpoint is on its way out has to be told it even when the stop is
    # refused. (The ``Deprecation`` header rides on the route class, so
    # it is on the answer whatever the answer is.)
    log_deprecated_endpoint(
        _server.logger, "POST /api/verification/{plan_id}/stop",
        LIFECYCLE_STOP_PATH, plan_id,
    )

    plan_dir = _server._plan_dir(plan_id)
    if not plan_dir.exists():
        raise HTTPException(404, {"error": "Plan not found", "detail": "The requested plan does not exist."})

    # VP-020: archived plans are read-only, and this must be decided
    # before the "not running" precondition below — otherwise an
    # archived plan with no live round reports 400 instead of 410 and
    # the operator reads it as an ordinary state error.
    archived = _archived_plan_response(plan_dir)
    if archived is not None:
        return archived

    import stop_state
    from state_machine.repositories.routing_repository import ConflictError, PlanNotFoundError
    from state_machine.repositories.verification_repository import VerificationRepository

    # 2026-08-25 audit: prefer the thread-owned connection so the
    # orchestrator's ``verif_repo`` stays usable. Fall back to a
    # fresh short-lived connection if no thread-owned one exists
    # (server restart between start and stop).
    _stop_state = _server._legacy_round_record(plan_id)
    owned_conn = bool(_stop_state and _stop_state.get("_state_db_conn") is not None)

    # 2026-09-14: "not running" is decided by the routing CAS below,
    # not by ``_verification_state``. A pre-SQLite version of this
    # endpoint answered 400 here; the SQLite rewrite made the CAS the
    # single decider, so a plan whose stage is not
    # ``verification_running`` is refused — with the ONE envelope every
    # refusal travels in, ``{"error": {"code", "current_phase",
    # "version"}}``, and the code ``STATE_NOT_ALLOWED``.
    # Re-adding the 400 was tried and reverted — it masked the conflict
    # signal VP-018 pins for every write consumer. See
    # ``tests/integration/api/test_api_error_matrix.py``
    # (``verify_stop x normal_plan`` / ``verify_stop x cas_predicate_fail``
    # → 409) and ``state_machine/tests/integration/test_verification_routes.py``
    # (``test_stop_verification_409_when_not_running``).

    try:
        conn, routing, verification = _server._open_verification_state()
    except (sqlite3.OperationalError, OSError) as exc:
        raise HTTPException(404, {"error": "Plan not found", "detail": str(exc)})

    if owned_conn:
        conn = _stop_state["_state_db_conn"]
        from state_machine.repositories.routing_repository import RoutingRepository
        verification = VerificationRepository(conn)
        routing = RoutingRepository(conn)

    try:
        # 2026-10-21: the source set is the phases a verification
        # round can actually be *in flight* at — not just
        # ``verification_running``. A round that reached
        # ``verification_repairing`` still has a running
        # ``plan_verification`` row, and the operator's stop is
        # exactly as legitimate there. With only
        # ``verification_running`` the CAS raises ``ConflictError`` on
        # that phase and the endpoint answers 409, leaving the
        # routing row parked where it was; ``/start`` (:597-614) does
        # not accept it as a source either, so it answers 409
        # ``stage_mismatch`` too. Both doors refuse, so the plan was
        # stuck forever — unrecoverable through the API. (Measured, not
        # inferred: ``tests/integration/api/
        # test_verification_stop_from_repair_phase.py`` pins both.) The
        # same set is already used by ``force_verification_terminal``
        # (:3070) and by the dead-end rollback in
        # ``verification_loop.py`` (:2993), so this is the recognised
        # vocabulary for "verification work stopped halfway", not a new
        # one. The TARGET phase stays ``verification``: the round is
        # paused, not finished. ``/start``'s own source whitelist is
        # deliberately left alone — a plan that is genuinely still
        # running must not become re-enterable.
        #
        # 2026-10-22: the source set no longer spells out
        # ``verification_rerunning`` — that phase left the vocabulary
        # (it was a dead state). A row that still holds the historical
        # value is matched through the alias table, so a stop on such a
        # row still lands; the literal itself is not in the source set
        # any more.
        from plan_state import LEGACY_PHASE_ALIASES, normalize_phase

        _row = routing.current(plan_id) or {}
        _row_phase = _row.get("current_phase")
        # A row may still carry a historical phase; the read path
        # normalizes it onto the phase that replaced it.
        _phase = normalize_phase(_row_phase)

        # --- the stop is already in progress -------------------------
        # A stop that is asked for twice is ONE stop (G1): the second
        # request says so again, and it does not start a second
        # supervisor — the module reuses the running one.
        if _phase == _USER_STOPPING_PHASE:
            _record = stop_state.get(plan_id)
            _row_v = verification.current(plan_id) or {}
            _round = int(_row_v.get("round") or 0)
            if not owned_conn:
                conn.close()
            _start_stop_supervisor(plan_id)
            return _stopping_answer(
                plan_id,
                previous_phase=(
                    _record.previous_phase if _record is not None else ""
                ),
                survivors=_stop_survivors(plan_id),
                round_n=_round,
            )

        # 2026-10-21: the source set is the phases a verification
        # round can actually be *in flight* at — not just
        # ``verification_running``. A round that reached
        # ``verification_repairing`` still has a running
        # ``plan_verification`` row, and the operator's stop is
        # exactly as legitimate there. With only
        # ``verification_running`` the CAS raises ``ConflictError`` on
        # that phase and the endpoint answers 409, leaving the
        # routing row parked where it was; ``/start`` (:597-614) does
        # not accept it as a source either, so it answers 409
        # ``stage_mismatch`` too. Both doors refuse, so the plan was
        # stuck forever — unrecoverable through the API. (Measured, not
        # inferred: ``tests/integration/api/
        # test_verification_stop_from_repair_phase.py`` pins both.) The
        # same set is already used by ``force_verification_terminal``
        # (:3070) and by the dead-end rollback in
        # ``verification_loop.py`` (:2993), so this is the recognised
        # vocabulary for "verification work stopped halfway", not a new
        # one.
        #
        # 2026-10-22: the source set no longer spells out
        # ``verification_rerunning`` — that phase left the vocabulary
        # (it was a dead state). A row that still holds the historical
        # value is matched through the alias table, so a stop on such a
        # row still lands; the literal itself is not in the source set
        # any more.
        _source_phases = ("verification_running", "verification_repairing")
        if (
            isinstance(_row_phase, str)
            and _row_phase in LEGACY_PHASE_ALIASES
        ):
            _source_phases = _source_phases + (_row_phase,)

        # 2026-10-22: the REPAIR EXECUTOR is a separate subprocess
        # (``cli.py --recover``) and this stop used to leave it
        # running: the hard kill below only reaches the VERIFICATION
        # sub-agents registered in ``sub_agent_registry``. So a stop
        # request parked the plan at ``verification`` while the repair
        # kept running — the plan kept changing code after the stop was
        # asked for.
        #
        # The repair executor is identified by ``_source ==
        # "repair_execution"`` on the shared ``_execution_state``
        # record; the MAIN executor never sets ``_source``, so an
        # ``executing`` plan with any other source is NOT a repair
        # execution and keeps its old behaviour (409 — this stop only
        # ever owned verification work).
        _exec_state = _server._execution_state.get(plan_id) or {}
        _repair_execution_stop = (
            _row_phase == "executing"
            and _exec_state.get("_source") == "repair_execution"
        )
        if _repair_execution_stop:
            # The repair executor runs in the ``executing`` phase, but
            # the verification chain's name for that half is
            # ``verification_repairing`` — the phase the plan is parked
            # at when the repair is stopped, and the phase it goes back
            # to when it falls silent.  So that is the phase this stop
            # comes from.
            _source_phases = ("executing",)
            _previous_phase = "verification_repairing"
        else:
            _previous_phase = _phase if isinstance(_phase, str) else ""

        # --- close the gate -------------------------------------------
        # The routing row is parked at the plan-level stopping phase:
        # from here the plan says "a stop is in progress", and the
        # spawn gate refuses to start new work for it.  The phase is
        # NOT flipped to a stopped phase here — that is the background
        # layer's decision (G3), made when the plan is really quiet.
        routing.try_mark_phase(
            plan_id,
            _source_phases,
            _USER_STOPPING_PHASE,
        )
    except ConflictError as exc:
        try:
            conn.rollback()
        except sqlite3.OperationalError:
            pass
        if not owned_conn:
            conn.close()
        # A stop refused because the phase does not allow it answers in
        # the SAME envelope the start refusals use — ONE envelope, ONE
        # closed code — so a caller reads one shape on every door.
        # And a conflict about the **write** (the lock was not taken in
        # time) is a 500: the write did not land, so the stop did not
        # happen — the row is exactly where it was.
        return JSONResponse(
            status_code=_conflict_status_code(exc),
            content=_conflict_envelope(exc),
        )
    except (PlanNotFoundError, KeyError):
        if not owned_conn:
            conn.close()
        return JSONResponse(status_code=404, content={"error": "Plan not found", "detail": "The requested plan does not exist."})

    # --- the stop record: what the background layer works from -------
    # The record is written once per plan: a second stop returns the
    # FIRST record instead of replacing it, so the dispatch baseline
    # stays the one that was taken when the stop really began (G1).
    import verification_cancel
    try:
        stop_state.begin(
            plan_id,
            stop_state.SCOPE_VERIFICATION,
            previous_phase=_previous_phase,
            dispatch_baseline=verification_cancel.dispatch_total(plan_id),
        )
    except Exception:  # noqa: BLE001
        _server.logger.exception(
            "[stop_verification] could not write the stop record plan=%s",
            plan_id,
        )

    # --- layer 1: the cancel flag -------------------------------------
    # The flag goes up BEFORE anything is killed: a killed executor
    # fires ``on_complete`` immediately, and that callback re-enters
    # verification unless the flag is already set.
    try:
        verification_cancel.request_cancel(plan_id)
    except Exception:  # noqa: BLE001
        _server.logger.exception(
            "[stop_verification] cancel flag failed plan=%s", plan_id,
        )

    # --- layer 2: the repair executor gets its SIGTERM ----------------
    # SIGTERM and nothing else (G2c): the executor has its own signal
    # handler, and it stops its sub-agents cooperatively — a SIGKILL
    # would take that chance away.
    if _previous_phase == "verification_repairing":
        try:
            _sigterm_repair_executor(plan_id)
        except Exception:  # noqa: BLE001
            _server.logger.exception(
                "[stop_verification] could not SIGTERM the repair executor "
                "plan=%s", plan_id,
            )

    # 2026-10-20 — read the round BEFORE the connection is closed.
    # The ledger is the only place the round's verdicts live: the
    # executor appends them per VP, and nothing else keeps them. A stop
    # that does not read them here throws the round's work away (this
    # is what made a stopped round indistinguishable from a plan that
    # had never been verified).
    # 2026-12-30: 账本（``verdicts()``）取代那一列 —— 从 v8 起那一列是空的。
    # 行本身还要读：轮次号在它上面（见下面）。
    row = verification.current(plan_id) or {}
    verdicts = [
        verdict
        for verdict in verification.verdicts(plan_id)
        if isinstance(verdict, dict)
    ]

    # Only close the fallback connection; thread-owned conn lives
    # until the verification thread terminates.
    if not owned_conn:
        conn.close()

    # The in-memory state is read for the round number; the terminal
    # write (``loop_stopped``) belongs to the finalize — the round is
    # not over yet while the answer goes out.
    #
    # 2026-11-13 (process facts first): a DELEGATED round's record is a
    # handle record — the process, the token, the generation and the
    # start time.  It has no status string, and writing one would put a
    # second answer to "is the round running?" into the record: an
    # answer that is read as truth long after the process it describes
    # is gone.  The stop says the round is over by taking the record
    # away (below), not by writing into it.
    state = _server._legacy_round_record(plan_id)

    # The round the stop interrupted. The DB row is authoritative (it
    # survives a backend restart); the in-memory state is the fallback
    # for a plan whose row has no round yet.
    round_n = int(row.get("round") or 0) or int(
        (state or {}).get("verification_round") or 0
    )

    # The in-flight VPs are read BEFORE the snapshot: the background
    # layer stops them, and the snapshot must describe the round as it
    # was when the operator pressed stop.
    #
    # The HANDLES are kept, not just their ids: the stop has to be able
    # to say afterwards whether the work it claimed to stop really
    # stopped (see ``_stop_survivors``).
    try:
        _stop_handles = list(_server.sub_agent_registry.all_handles(plan_id))
    except Exception:  # noqa: BLE001
        _stop_handles = []
    _running_vp_ids = [
        getattr(_h, "vp_id", "") or "" for _h in _stop_handles
    ]

    # The VPs the stop cut short: every VP of the round that never
    # reached a verdict. This is what a resume still owes, so it is
    # what the checkpoint records.
    _judged_vp_ids = {vid for vid in (_verdict_vp_id(v) for v in verdicts) if vid}
    _interrupted_vp_ids = [
        vp_id for vp_id in _round_vp_ids(plan_dir, _running_vp_ids)
        if vp_id not in _judged_vp_ids
    ]

    # The work that is still running — the answer's ``survivors``.
    # Read BEFORE the background layer starts stopping anything, so it
    # describes the plan as it was when the operator pressed stop.
    _survivors = _stop_survivors(plan_id)

    if not _repair_execution_stop:
        # 2026-10-22: in the repair case what is being stopped is the
        # REPAIR EXECUTOR, not a verification round. The round already
        # ended (it failed and produced the repair tasks); the executor
        # subprocess is what is still running.
        #
        # So that case does NOT write a verification checkpoint: a
        # checkpoint says "this verification round was interrupted,
        # resume it", and no round was interrupted here. A stale
        # checkpoint would make the NEXT ordinary ``/start`` resume
        # that old round instead of starting a new one.
        #
        # 2026-10-20 — the snapshot is written BEFORE the background
        # layer stops the work. A verdict that lands after this point
        # would never reach the report; a snapshot taken after the stop
        # would describe a round that no longer exists.
        _persist_round_snapshot(plan_id, plan_dir, round_n, verdicts)

        # Where the round was verifying. Best-effort: the checkpoint is
        # still a valid checkpoint without it, and a project_dir lookup
        # that fails (a state.db that cannot be opened) must not take the
        # stop down with it.
        _project_dir: Optional[str] = None
        try:
            _resolved_project_dir = _server._get_project_dir(plan_id)
        except Exception:  # noqa: BLE001
            _resolved_project_dir = None
        if _resolved_project_dir:
            _project_dir = str(_resolved_project_dir)

        _write_verification_checkpoint(
            plan_dir,
            project_dir=_project_dir,
            round_n=round_n,
            verdicts=verdicts,
            # The operator pressed stop — that is the caller's truth about
            # why this round was interrupted, and the checkpoint says so.
            reason="user_stopped",
            interrupted_tasks=_interrupted_task_rows(
                _interrupted_vp_ids, reason="user_stopped",
            ),
        )

        # 2026-09-15 — a stop must actually STOP the work.
        #
        # The CAS above only parks the routing row; the verification thread
        # kept running: the in-flight VP sub-agent stayed alive (tokens + CPU)
        # and the thread carried on into the next round, re-stamping the stage
        # the operator had just parked (which then blocked the next ``/start``
        # with ``409 stage_mismatch``). Two layers close that gap:
        #
        #   1. hard kill — SIGTERM the registered sub-agent subprocesses and
        #      sweep the orphaned pytest/bash children they disowned;
        #   2. cooperative cancel — the executor skips every not-yet-started
        #      VP (and reports an interrupted attempt as SKIPPED), and the
        #      auto-loop exits instead of running judgment → repair → next
        #      round. ``/start`` clears the flag.
        try:
            import verification_cancel
            verification_cancel.request_cancel(plan_id)
        except Exception:  # noqa: BLE001
            _server.logger.exception(
                "[stop_verification] cancel flag failed plan=%s", plan_id,
            )
        # 2026-11-20 (abbae73) — the request thread does NOT kill the
        # round's processes.  The kill belongs to the background layer:
        # ``_cleanup_dead_verification_processes`` has its only production
        # call site in the watchdog, and taking it here would take the
        # survivor away before the finalize could look at it — the stop
        # would then park a plan whose work was still running, which is
        # exactly the "said it stopped and kept running" defect the
        # finalize chain exists to kill.  The background layer owns the
        # kill ladder and the quiet window; the phase is flipped by
        # ``_finalize_verification_stop`` alone.

        # 2026-11-13 (process facts first): the round's own EXECUTOR is a
        # child process when the round was delegated, and a stop that left
        # it running would be a lie: the round would keep working — and keep
        # spending — after the stop was requested.  A process can be
        # signalled (SIGTERM, then SIGKILL); a thread could only be asked,
        # and an ask is not a stop.
        #
        # 2026-11-20 (VP-013): the executor's **token** — the one on the
        # child's own command line — is taken before the handle goes away.
        # It is the round's identity in the process table: a pid is not (pids
        # are recycled), and the environment is not either (it dies with the
        # process that set it).  The command line is what is left.
        _executor_token = str(
            (_server._verification_handle(plan_id) or {}).get("token") or ""
        ).strip()
        try:
            if _stop_verification_worker(plan_id):
                _server.logger.warning(
                    "[stop_verification] killed the round's worker process "
                    "plan=%s", plan_id,
                )
        except Exception:  # noqa: BLE001 — the kill must not take the stop down
            _server.logger.exception(
                "[stop_verification] the worker's kill failed plan=%s", plan_id,
            )

        # 2026-11-20 (VP-013): the round's orphans.  The kill above took the
        # group the child led; whatever is left of the round is a process
        # nobody is waiting for, and the token on the command line is what
        # finds it.  This is the same identity the kill ladder used, and it
        # is the only one that survives the process itself — which is why a
        # stop asks for it by name rather than by pid.
        if _executor_token:
            try:
                import executor_runtime as _executor_runtime

                _reaped = _executor_runtime.reap_orphans(_executor_token)
                if _reaped:
                    _server.logger.warning(
                        "[stop_verification] reaped the round's orphaned "
                        "processes plan=%s count=%s", plan_id, _reaped,
                    )
            except Exception:  # noqa: BLE001 — a reaper must not take the stop down
                _server.logger.exception(
                    "[stop_verification] the orphan reaper failed plan=%s",
                    plan_id,
                )

        # The round is over, so its record goes away.  It is NOT written
        # off as failed: the pause checkpoint above is what a later
        # ``/start`` resumes, and the routing row is parked at
        # ``verification``.  Taking the record away also keeps the watchdog
        # from writing an ending for a round the operator stopped — a
        # stopped round is a pause, and a pause is not a death.
        #
        # 2026-11-20 (VP-013): "was this round delegated?" is decided by the
        # **handle table** — the table that holds the round's executor.  The
        # legacy record is the in-process round's own facts, and it says
        # nothing about whether a child process exists; asking it used to
        # answer the wrong question, and the answer decided whether the
        # round's record was taken away.
        try:
            _was_delegated = _server._verification_handle(plan_id) is not None
            # The worker was killed above, so nobody will write into its
            # sandbox again — the copy of the state database goes with the
            # handle it belonged to.
            _release_worker_sandbox(
                _server._verification_worker_handle(plan_id)
            )
            _server._clear_verification_handle(plan_id)
            if _was_delegated:
                _server.logger.warning(
                    "[stop_verification] the round's executor record is gone "
                    "plan=%s — a delegated round is paused, never written off "
                    "as failed", plan_id,
                )
            _release_verification_connection(plan_id)
        except Exception:  # noqa: BLE001 — a stale record is not a crash
            _server.logger.exception(
                "[stop_verification] the round's record could not be cleared "
                "plan=%s", plan_id,
            )

        # 2026-11-08 — the phase has to be TRUE when the stop answers.
        #
        # A sub-agent whose process the kill could not reach keeps
        # running, and its verdict lands minutes later.  Parking the
        # routing row at ``verification`` in that case tells the rest of
        # the system the plan is parked when it is not:
        # ``/api/system/active`` drops it, capacity sees a free slot, and
        # the scheduler may hand that slot to somebody else while the
        # round keeps spending.
        #
        # 2026-11-20 (abbae73) — so the phase is NOT flipped here.  The
        # row stays at the plan-level stopping phase, and only
        # ``_finalize_verification_stop`` may park it — after a fresh
        # silence check that still sees the survivors.
    # --- the background layer takes the rest --------------------------
    # The supervisor owns the quiet window: it waits for the plan to
    # fall silent, stops this plan's live dispatches cooperatively,
    # escalates to signals for whatever ignores that, and finally calls
    # ``_finalize_verification_stop`` — which is where the phase is
    # flipped (G3).  Nothing on this request waits for any of it.
    _start_stop_supervisor(plan_id)

    return _stopping_answer(
        plan_id,
        previous_phase=_previous_phase,
        survivors=_survivors,
        round_n=round_n,
        interrupted_vp_count=len(_interrupted_vp_ids),
        reason=(
            "user_stopped_at_repair_execution"
            if _repair_execution_stop else "user_stopped"
        ),
    )


@router.post("/api/verification/{plan_id}/force_terminal")
def force_verification_terminal(plan_id: str):
    """Operator escape hatch — synchronously CAS a plan out of any
    ``verification_*`` stage (running / rerunning / repairing) into
    ``failed`` and persist the verification_status update.

    2026-09-06:
    Use this for plans that the new watchdog hasn't yet recovered
    (e.g. the 12-hour-stuck ``2026-09-04 plan``
    before the backend picks up the new code). Returns 200 on success
    with the new stage in the response body so callers can verify the
    transition before issuing follow-up requests; returns 409 if the
    plan is already in an incompatible stage (already terminal, or in a
    non-verification stage like ``executing``); returns 404 if the plan
    does not exist in ``plan_routing``.

    Side effects:
      1. ``RoutingRepository.try_mark_phase`` SQL CAS — fires
         ``KIND_PLAN_PHASE_CHANGED`` on the state bus.
      2. ``_persist_verification_terminal`` — fires ``KIND_PLAN_CLOSED``
         via ``VerificationRepository.complete_round``.
      3. Feishu notifier (already subscribed to both events) rebuilds
         the card within seconds: status flips from "still verifying"
         to "failed".

    The endpoint is synchronous on purpose — operators who manually
    call this for a stuck plan want to see the change in
    ``GET /api/plan/{id}/summary`` immediately, not after a background
    task completes. The CAS itself is one SQL UPDATE so latency is
    dominated by SQLite write time (sub-millisecond on local disk).
    """
    _server._validated_plan_id(plan_id)   # uniform contract — see that function
    from state_machine.db.connection import open as open_db
    from state_machine.db.schema import migrate as migrate_schema
    from state_machine.repositories.routing_repository import (
        ConflictError as RoutingConflictError,
        PlanNotFoundError as RoutingPlanNotFoundError,
        RoutingRepository,
    )

    conn = open_db(_server._state_db_path())
    try:
        migrate_schema(conn)
        repo = RoutingRepository(conn)
        try:
            # 2026-10-22: ``verification_rerunning`` left the phase
            # vocabulary (it was a dead state), so it is no longer
            # spelled out here. A row that still holds the historical
            # value is matched through the alias table, so the escape
            # hatch still reaches it.
            from plan_state import LEGACY_PHASE_ALIASES

            _source_phases = (
                "verification_running",
                "verification_repairing",
            )
            _raw_phase = (repo.current(plan_id) or {}).get("current_phase")
            if (
                isinstance(_raw_phase, str)
                and _raw_phase in LEGACY_PHASE_ALIASES
            ):
                _source_phases = _source_phases + (_raw_phase,)
            repo.try_mark_phase(
                plan_id,
                _source_phases,
                "failed",
            )
        except RoutingPlanNotFoundError:
            return JSONResponse(
                status_code=404,
                content={
                    "error": "plan_not_found",
                    "plan_id": plan_id,
                    "detail": "No plan_routing row for this plan_id.",
                },
            )
        except RoutingConflictError as exc:
            # 409 means the plan is not currently in any of the
            # verification_* source-stages — could already be terminal,
            # could be in executing / ready, etc. Don't transition
            # anything. Caller can decide what to do based on
            # current_phase in the response.
            return JSONResponse(
                status_code=409,
                content={
                    "error": "stage_mismatch",
                    "reason": _conflict_reason(exc),
                    "current_phase": exc.current_phase,
                    "plan_id": plan_id,
                },
            )
    finally:
        try:
            conn.close()
        except Exception:
            pass

    # Persist the verification_status column + fire KIND_PLAN_CLOSED.
    # ``_persist_verification_terminal`` is best-effort — it has its
    # own try/except around the routing CAS (which we already won
    # above), so on the second CAS attempt (it'll see
    # failed → not in source-phases) it just swallows the
    # ConflictError. ``complete_round`` will still fire
    # KIND_PLAN_CLOSED so the Feishu card updates regardless.
    _server._persist_verification_terminal(plan_id, "failed", "user_force_terminal")

    # Update in-memory state so /api/verification/{id}/status reflects it
    # on the very next call (without waiting for the next heartbeat
    # tick to re-read the DB).
    state = _server._legacy_round_record(plan_id)
    forced_at = datetime.now().isoformat()
    if state:
        state["verification_status"] = "failed"
        state["stop_reason"] = "user_force_terminal"
        state["updated_at"] = forced_at
        state["ended_at"] = forced_at

    # Record in watchdog stats so the operator can see this was a
    # user-driven force-terminal, distinct from the three automatic
    # stop_reasons emitted by ``_lazy_check_verification``.
    _server._record_watchdog_action(plan_id, "user_force_terminal")

    return {
        "plan_id": plan_id,
        "current_phase": "failed",
        "stop_reason": "user_force_terminal",
        "forced_at": forced_at,
    }


@router.post("/api/verification/{plan_id}/postprocess/resume")
def resume_postprocess_route(plan_id: str):
    """Continue a plan parked at ``postprocess_failed`` — with a budget.

    ``postprocess_failed`` is a **parking** phase, not a terminal one:
    the finishing stage (收尾阶段) failed a required item, the plan is
    parked, and a human decides whether to run the stage again.  The
    phase graph has always said so (``postprocess_failed →
    post_processing`` is a legal edge), but until now **nothing could
    take that edge** — the plan was a dead end: one finishing failure
    and the plan could never move again.

    This route is that missing edge, and it is deliberately narrow:

    * only ``postprocess_failed`` may be resumed — any other phase is a
      409, because resuming a stage that is not parked is not a resume
      but a second run of something else;
    * the number of resumes is **capped** (:data:`MAX_RETRIES` — 2).
      The budget lives in the plan's own directory
      (``postprocess_retries.json``) and is spent one unit per resume;
      a third attempt is refused with a 409 and the numbers in the
      answer;
    * nothing here triggers a resume by itself.  A5 forbids repeating
      an action behind a human's back, so the only way to spend the
      budget is this explicit call.

    Concurrency: no extra lock is needed.  The phase is moved to
    ``post_processing`` **before** the stage is started, so a second
    call arriving afterwards reads ``post_processing`` in the phase
    check above and is refused with a 409 — the phase move is what
    serialises the two calls, not a mutex.

    Answers:
      * 404 — there is no such plan;
      * 409 — the plan is not parked at ``postprocess_failed``, or the
        resume budget is used up;
      * 200 — the stage was started (in the background).
    """
    _server._validated_plan_id(plan_id)   # uniform contract

    plan_dir = _server._plan_dir(plan_id)
    if not plan_dir.exists():
        raise HTTPException(
            404,
            {
                "error": "Plan not found",
                "plan_id": plan_id,
                "detail": "没有这个 plan：磁盘上没有这个计划的目录。",
            },
        )

    # --- 1. the phase, read the way ``force_terminal`` reads it --------
    from state_machine.db.connection import open as open_db
    from state_machine.db.schema import migrate as migrate_schema
    from state_machine.repositories.routing_repository import (
        RoutingRepository,
    )

    conn = open_db(_server._state_db_path())
    try:
        migrate_schema(conn)
        current_phase = (RoutingRepository(conn).current(plan_id) or {}).get(
            "current_phase"
        )
    finally:
        try:
            conn.close()
        except Exception:
            pass

    from postprocess.state import POSTPROCESS_FAILED, POST_PROCESSING

    if current_phase != POSTPROCESS_FAILED:
        raise HTTPException(
            409,
            {
                "error": "phase_mismatch",
                "plan_id": plan_id,
                "current_phase": current_phase,
                "detail": (
                    f"只有 postprocess_failed 才能续跑；"
                    f"current_phase={current_phase!r}。"
                ),
            },
        )

    # --- 2. the budget: one unit per resume, capped -------------------
    from postprocess.retry_budget import (
        MAX_RETRIES,
        RetryBudgetExhausted,
        claim_retry,
    )

    try:
        retry_index = claim_retry(
            plan_dir, reason="operator resumed the finishing stage",
        )
    except RetryBudgetExhausted as exc:
        raise HTTPException(
            409,
            {
                "error": "retry_budget_exhausted",
                "plan_id": plan_id,
                "retries_used": exc.retries_used,
                "max_retries": exc.max_retries,
                "detail": (
                    f"续跑额度已用完，需要人工介入："
                    f"retries_used={exc.retries_used}, "
                    f"max_retries={exc.max_retries}。"
                ),
            },
        )

    # --- 3. move the phase off the parking phase ----------------------
    # The same shape the gate uses (``verification_loop.py``): the legal
    # edge first, and a force when the edge is not there after all.
    ps = _server.PlanState(plan_dir)
    try:
        ps.transition_to(POST_PROCESSING)
    except ValueError:
        ps.force_set_phase(POST_PROCESSING)

    # --- 4. start the stage (in the background) -----------------------
    # The import is inside the function: ``verification_loop`` reaches
    # back into ``server``, so a module-level edge would close a cycle.
    import verification_loop as _verification_loop

    def _park_the_plan_again(exc: BaseException) -> None:
        """The resumed stage never started — park the plan again.

        The resume moved the plan off ``postprocess_failed`` and then
        the stage's thread died before it took the plan over (a lazy
        import that failed, a requirement book that cannot be loaded).
        The plan would stay at ``post_processing`` with nothing running
        behind it, and that is a dead end: the start route refuses that
        phase, and the resume route refuses it too.

        So the plan goes back to the **parking** phase it came from,
        and the budget says what happened: the unit was spent (it is
        spent before the stage starts), and this attempt did not even
        get the stage off the ground.
        """
        parked = _park_postprocess_phase(plan_id, plan_dir)
        try:
            from postprocess.retry_budget import record_failed_resume

            record_failed_resume(
                plan_dir, reason=f"the finishing stage did not start: {exc}",
            )
        except Exception:  # noqa: BLE001 — a failed record is not a failed park
            _server.logger.exception(
                "[postprocess] plan=%s could not record the failed resume "
                "in the retry budget",
                plan_id,
            )
        _server.logger.error(
            "[postprocess] plan=%s the resumed finishing stage died before "
            "it started (%s); the plan was %s",
            plan_id, exc,
            "parked again" if parked else "NOT parked again",
        )

    _verification_loop.resume_postprocess(
        plan_id, on_failure=_park_the_plan_again,
    )

    return {
        "plan_id": plan_id,
        "resumed": True,
        "retry_index": retry_index,
        "retries_left": MAX_RETRIES - retry_index,
        "phase": POST_PROCESSING,
    }


#: The phases a plan may be in when the finishing stage is started by
#: hand.  Both say "the verification is over"; the verdict itself is
#: read separately (``plan_verification.verification_status``), because
#: ``completed`` is also where a plan lands when its *execution*
#: finished.
_POSTPROCESS_STARTABLE_PHASES = ("completed", "verification_passed")


def _park_postprocess_phase(plan_id: str, plan_dir: Path) -> bool:
    """Put a plan whose finishing stage never started back on the parking phase.

    A plan that is parked at ``postprocess_failed`` is waiting for a
    human, and the resume route is the door that takes it from there.
    A plan left at ``post_processing`` with nothing running behind it
    is waiting for nobody: the start route refuses that phase, and the
    resume route refuses it too — so the plan has no way out of it.

    So the phase goes back to the parking phase.  The **history** is
    not touched: the plan did not really leave ``postprocess_failed``,
    and a ``post_processing`` recorded as "a phase the plan has been
    through" would tell the operator the finishing stage closed the
    plan (「✅ 收尾成功」) when it never even started.

    Returns:
        ``True`` when the phase really went back.
    """
    from postprocess.state import POSTPROCESS_FAILED, POST_PROCESSING
    from state_machine.db.connection import open as open_db
    from state_machine.db.schema import migrate as migrate_schema
    from state_machine.repositories.routing_repository import RoutingRepository

    try:
        conn = open_db(_server._state_db_path())
    except Exception:  # noqa: BLE001 — no state, no park
        _server.logger.exception(
            "[postprocess] plan=%s could not open the state database to "
            "park the plan again",
            plan_id,
        )
        return False
    try:
        migrate_schema(conn)
        moved = RoutingRepository(conn).try_mark_phase(
            plan_id,
            (POST_PROCESSING,),
            POSTPROCESS_FAILED,
            # The plan did not really go anywhere — the history stays.
            keep_history=True,
        )
    except Exception:  # noqa: BLE001 — a refused park is not a crash
        _server.logger.exception(
            "[postprocess] plan=%s could not park the plan again",
            plan_id,
        )
        return False
    finally:
        try:
            conn.close()
        except Exception:  # noqa: BLE001 — a closed handle is not a failure
            pass
    return bool(moved)

#: The budget this route gives its two read-only git calls.
#:
#: The base-drift module's own default is 120 seconds, which is right
#: for the background verification thread — that thread may wait.  This
#: route is a **synchronous request handler**: two git calls with that
#: budget would hold a request thread for up to four minutes on a
#: hung directory.  The check here is a yes/no question about one ref,
#: so it gets a short budget; the operator's own, shorter, timeout is
#: kept (the effective budget is the smaller of the two).
_POSTPROCESS_BASE_CHECK_TIMEOUT_SEC = 10


def _postprocess_refusal_body(
    refusal: dict,
    plan_id: str,
    current_phase: Optional[str],
) -> dict:
    """Add the plan's own facts to a refusal body.

    Every 409 this route answers carries the same three keys — the
    machine-readable ``error``, the plan it is about, and the phase the
    plan is in — so a caller can act on the answer without parsing the
    prose.
    """
    body = dict(refusal)
    body.setdefault("plan_id", plan_id)
    body.setdefault("current_phase", current_phase)
    return body


#: The synthetic verification-point id the audit events of this route
#: carry.  The event is about the **plan**, not about one verification
#: point — the audit writer's own contract says a plan-level event
#: uses a synthetic id (see ``verification_persistence.write_audit_event``).
_POSTPROCESS_AUDIT_VP_ID = "plan-postprocess-start"


def _write_postprocess_audit(
    plan_dir: Path,
    plan_id: str,
    event_type: str,
    previous_phase: Optional[str],
    new_phase: str,
    **extra: Any,
) -> bool:
    """Write this route's decision into the plan's durable audit trail.

    The authority's own audit row says **that** a forced phase move
    happened and **what** it moved: its actor is the compare-and-set
    itself (``Actor(role="routing_repository")``) and its reason is
    the CAS's generic one.  It cannot say that an *operator* forced a
    terminal plan into the finishing stage through this endpoint —
    the authority does not know who asked.  This record is the one
    that says so: it names the endpoint, the phase the plan came from
    and the phase it went to.

    Returns:
        ``True`` when the record reached the disk.

    A record that could **not** be written is logged, not raised: the
    phase has already moved and the stage is already running, so
    failing the request here would answer "could not start" about a
    stage that did start, and would leave the plan in a state the
    operator cannot retry from.
    """
    payload: Dict[str, Any] = {
        "plan_id": plan_id,
        "endpoint": "POST /api/verification/{plan_id}/postprocess/start",
        "previous_phase": previous_phase,
        "new_phase": new_phase,
    }
    payload.update(extra)
    try:
        from verification_persistence import write_audit_event

        written = write_audit_event(
            plan_dir, _POSTPROCESS_AUDIT_VP_ID, event_type, payload,
        )
    except Exception as exc:  # noqa: BLE001 — an unwritable trail is not a failed start
        _server.logger.error(
            "[postprocess] plan=%s could not write the audit record "
            "(%s): %s",
            plan_id, event_type, exc,
        )
        return False
    if not written:
        _server.logger.error(
            "[postprocess] plan=%s could not write the audit record (%s)",
            plan_id, event_type,
        )
    return bool(written)


def _postprocess_finished_refusal(plan_id: str, plan_dir: Path):
    """Has the finishing stage already run this plan?

    The terminal report (``plans/{id}/postprocess_report.json``) is the
    stage's own answer: it is written once, at the end, and it says what
    the stage concluded.  A plan that has one has **run** the stage, and
    running it again is not a start — it is a repeat.

    The repeat is not harmless.  ``PostProcessOrchestrator.start()``
    recomputes the **first round** from scratch, and a progress file
    whose fingerprint no longer matches the requirement book's means
    **nothing** is settled any more: every item runs again, the outward
    ones (a push, a pull request) included.  So a plan whose book was
    edited after the stage finished would push again and open a second
    pull request for work that was already delivered.

    This gate therefore refuses a plan that already carries a terminal
    report.  The way to run the stage again is the one the stage itself
    offers: a parked plan (``postprocess_failed``) is continued through
    ``POST /api/verification/{id}/postprocess/resume``, which reconciles
    the progress file against the report and repeats only what is
    unfinished.  A plan that wants a clean re-run has to clear the
    progress file and the report first — deliberately, by a human.

    A plan with **no report but a progress file** is the same danger
    with less evidence: the stage ran, it wrote what it had settled,
    and it never got to the end.  The progress file alone is enough to
    make a re-run unsafe — the outward actions it records as done may
    have been done — and an edited book makes it certain: the file's
    fingerprint no longer matches, so nothing in it counts as settled
    and every item runs again.  So the answer is the same: refuse, and
    say which door to use instead.

    Returns ``None`` when the stage has not run at all, and the refusal
    body when it has.  A report that cannot be read is **not** read as
    "no report": the difference between "the stage never ran" and "the
    stage's answer was destroyed" is the difference between a clean
    start and a silent repeat.
    """
    from postprocess.progress import PROGRESS_FILENAME
    from postprocess.report import ReportError, read_report

    try:
        report = read_report(plan_id, plans_dir=Path(plan_dir).parent)
    except ReportError as exc:
        return {
            "error": "postprocess_report_unreadable",
            "detail": (
                f"这个计划的收尾报告读不出来（{exc}）——报告坏了不等于收尾"
                f"没跑过，先查清报告再启动收尾阶段。"
            ),
        }
    if report is not None:
        terminal_status = report.get("terminal_status")
        return {
            "error": "already_finished",
            "detail": (
                f"这个计划的收尾阶段已经跑过了（postprocess_report.json 的 "
                f"terminal_status={terminal_status!r}），再启动一次会把要求书"
                f"从头重跑一遍（包括 external 的 push/PR）。"
                f"要重跑请先清理 plans/{plan_id}/postprocess_progress.json 与 "
                f"postprocess_report.json；停在 postprocess_failed 的计划请用 "
                f"POST /api/verification/{plan_id}/postprocess/resume 续跑。"
            ),
        }

    progress_file = Path(plan_dir) / PROGRESS_FILENAME
    if not progress_file.exists():
        return None
    # The stage ran and left what it had settled behind.  It never
    # finished (there is no report), so the plan is in the middle of
    # something — and a start would take the book from the top.
    return {
        "error": "postprocess_unfinished",
        "detail": (
            f"这个计划的收尾阶段跑过但没有跑完（{progress_file.name} 在，"
            f"报告不在）：progress 文件记着上一次跑到了哪里，而报告才是这一"
            f"阶段的终局答案；再启动一次会把要求书从头重跑一遍——要求书"
            f"改过的话，上一次的判定对不上新要求书，连 external 的 push/PR "
            f"都会再做一遍。"
            f"要重跑请先清理 plans/{plan_id}/postprocess_progress.json 与 "
            f"postprocess_report.json；停在 postprocess_failed 的计划请用 "
            f"POST /api/verification/{plan_id}/postprocess/resume 续跑。"
        ),
    }


class _ProjectDirUnreadable(RuntimeError):
    """The plan's project directory could not be read out of the state DB.

    Not the same fact as "this plan has no project directory": the
    first is a question that could not be answered, the second is an
    answer.  The base-alignment gate treats them differently — the
    plan with no tree goes on, the unreadable one is refused — so the
    two are kept apart on purpose (see :func:`_resolve_project_dir`).
    """


def _resolve_project_dir(plan_id: str, conn: Any) -> Optional[Path]:
    """The plan's project directory — or ``None`` when it has none.

    This route does not use ``server._get_project_dir``: that helper
    swallows the state database's failures (``execution_repo.summary``
    raises → ``None``; the database cannot be opened → ``None``) and
    answers ``None`` for all of them, which is the same answer it gives
    for "this plan has no project directory".  The two are not the same
    fact, and the gate below treats them differently, so the resolver
    keeps them apart.

    The cache is consulted first (``server._execution_state``), exactly
    as the shared helper does.

    The **connection** is the caller's, and it is the one the route
    already holds for this request: the plan's execution row is read
    through the same connection the route reads the routing row and the
    verdict through.  Opening a second connection (and migrating it
    again) for the same question is a second SQLite connection per
    request for nothing — and the row it reads is the same row.

    Returns:
        The project directory, or ``None`` when the plan really has
        none.

    Raises:
        _ProjectDirUnreadable: The plan's execution row could not be
            read.  The reason travels with the exception — the answer
            says what went wrong.
    """
    cached = _server._execution_state.get(plan_id)
    if cached and cached.get("project_dir"):
        return Path(cached["project_dir"])

    from state_machine.repositories.execution_repository import (
        ExecutionRepository,
    )

    try:
        row = ExecutionRepository(conn).summary(plan_id)
    except Exception as exc:  # noqa: BLE001 — a failing read is not an absent plan
        raise _ProjectDirUnreadable(
            f"读不出计划的执行行（{exc}）"
        ) from exc
    if isinstance(row, dict) and row.get("project_dir"):
        return Path(row["project_dir"])
    return None


#: The answer "the classification did not finish inside the budget".
#:
#: It is a sentinel of its own and not one of the base-drift module's
#: three states: a tree that could not be classified **in time** is a
#: different fact from a tree the module could not classify at all, and
#: the answer says which one it is.
_POSTPROCESS_TREE_CLASSIFY_TIMEOUT = object()

#: The answer "another classification is still in flight".
#:
#: A third fact, and the one that keeps the process from running out of
#: threads: a classification that hangs leaves its worker behind (see
#: :class:`_ClassifySlots`).
_POSTPROCESS_TREE_CLASSIFY_BUSY = object()


class _ClassifySlots:
    """How many tree classifications may be in flight at the same time.

    A classification that hangs — a mount that never answers ``stat`` —
    leaves its worker thread behind: the request thread gives up on it
    after the budget, but the worker is still walking the mount.  One
    hung request is a fact; a hundred of them are a process that runs
    out of threads, and every one of them was a retry of the same
    request.  So the number of classifications in flight is **bounded**,
    and a request that finds the bound reached is refused instead of
    adding one more thread to the pile.

    The bound is not 1 on purpose: a worker that is still walking a
    mount holds its slot until the mount answers again, so a bound of 1
    would refuse every later start — including the ones that had
    nothing to do with that mount — until the mount came back.

    The slot is given back by the **worker** that took it, in its
    ``finally``: the request thread gives up on the worker, not the
    other way round, so the count follows the workers that are really
    still walking.
    """

    def __init__(self, limit: int) -> None:
        self._limit = limit
        self._lock = threading.Lock()
        self._in_flight = 0

    def take(self) -> bool:
        """Take a slot; ``False`` when the bound is reached."""
        with self._lock:
            if self._in_flight >= self._limit:
                return False
            self._in_flight += 1
            return True

    def give_back(self) -> None:
        """Give the slot back — the worker is done walking."""
        with self._lock:
            self._in_flight -= 1

    @property
    def in_flight(self) -> int:
        """How many classifications are in flight right now."""
        with self._lock:
            return self._in_flight


#: How many tree classifications may be in flight at the same time.
#:
#: A classification that hangs — a mount that never answers ``stat`` —
#: leaves its worker thread behind (see :class:`_ClassifySlots`), and a
#: hundred retries of the same request would leave a hundred of them.
_POSTPROCESS_CLASSIFY_MAX_INFLIGHT = 4

#: The slots the base-alignment gate's classifications take.
_POSTPROCESS_CLASSIFY_SLOTS = _ClassifySlots(_POSTPROCESS_CLASSIFY_MAX_INFLIGHT)


def _classify_work_tree_within_budget(
    project_dir: Any,
    inside: Any,
    budget_sec: int,
) -> Any:
    """Ask the base-drift module what kind of tree this is — in budget.

    The classification is a **filesystem** question: the module walks
    up from the directory and asks whether this directory — or any
    ancestor of it — carries the markers of a repository.  That walk
    has no timeout of its own, and the route's git budget does not
    cover it: a hung mount answers ``stat`` never, and the request
    thread waits for it for as long as the mount hangs.

    So the whole call runs on a **daemon thread** and the request
    thread waits for it with a budget.  When the budget runs out, the
    answer is "the question could not be answered": the worker thread
    is abandoned — it may still be walking the mount, and being a
    daemon it does not hold the process — and the request thread is
    released.

    The number of workers that may be walking at the same time is
    **bounded** (see :class:`_ClassifySlots`): a request that finds
    the bound reached does not start another worker, it is told that
    the question is already being asked and cannot be answered.

    Args:
        project_dir: The directory to classify.
        inside: git's own answer about the directory, when there is one.
        budget_sec: How long the request thread may wait, in seconds.

    Returns:
        The base-drift module's own state, or
        ``_POSTPROCESS_TREE_CLASSIFY_TIMEOUT`` when the budget ran out,
        or ``_POSTPROCESS_TREE_CLASSIFY_BUSY`` when the bound of
        in-flight classifications was reached.
    """
    import base_drift

    if not _POSTPROCESS_CLASSIFY_SLOTS.take():
        # The bound is reached: another classification is still walking
        # a mount.  Starting one more would add one more thread to a
        # pile that is already too big — the answer is "cannot tell",
        # and the request does not wait for a question that is already
        # being asked.
        return _POSTPROCESS_TREE_CLASSIFY_BUSY

    outcome: Dict[str, Any] = {}
    finished = threading.Event()

    def _classify() -> None:
        try:
            outcome["state"] = base_drift.classify_work_tree(
                project_dir, inside
            )
        except Exception as exc:  # noqa: BLE001 — handed to the caller
            outcome["error"] = exc
        finally:
            finished.set()
            # The slot belongs to the worker: it gives it back when it
            # is done walking, not when the request gives up on it.
            _POSTPROCESS_CLASSIFY_SLOTS.give_back()

    threading.Thread(
        target=_classify,
        name="pdt-postprocess-classify",
        daemon=True,
    ).start()
    if not finished.wait(timeout=budget_sec):
        return _POSTPROCESS_TREE_CLASSIFY_TIMEOUT
    if "error" in outcome:
        # The module refused to answer.  That is what it did before this
        # call was bounded too, and the answer is the same: the refusal
        # travels to the caller.
        raise outcome["error"]
    state = outcome.get("state")
    if state is None:
        # The worker died without an answer (a ``BaseException``, say).
        # "Cannot say" is the honest answer, and it is the one the
        # module's own ``unknown`` state carries.
        return base_drift.WORK_TREE_UNKNOWN
    return state


def _postprocess_base_alignment_refusal(
    plan_id: str,
    plan_dir: Path,
    conn: Any = None,
):
    """Read-only: is the plan's branch still on top of its base?

    The finishing stage delivers **the tree that is in the working
    directory when it runs**.  A tree that is behind the upstream base
    is a tree nobody verified: the round that passed judged a tree that
    is not the one about to be delivered, because the base moved under
    it.

    The normal entry into the finishing stage
    (``verification_loop._close_base_alignment_gate``) answers that by
    **merging** the base in and **starting another verification round**
    — the merged tree is a tree nobody has verified yet.  This route
    re-runs nothing by contract, so it cannot merge and cannot verify
    again: it asks the question **read-only** and refuses the start
    when the answer is "the branch is behind".  Aligning the base is
    the operator's next step, and that step ends in a verification round
    of its own — which is exactly what this route must not spend.

    The question is asked with ``git merge-base --is-ancestor <base>
    HEAD``: the base is an ancestor of ``HEAD`` exactly when the branch
    carries it.  The base ref is the one the base-drift configuration
    names (``origin/main`` by default, overridable per plan through
    ``base_drift.json`` and per deployment through ``PDT_BASE_DRIFT_BASE``),
    and the check is made against the **locally known** ref: this route
    fetches nothing, so a stale local ref can under-report the drift.

    The answers, and what each of them does:

    * **aligned** — the base is an ancestor of ``HEAD``: the stage may
      start;
    * **behind** — the base is *not* an ancestor of ``HEAD``: the tree
      is stale, and the start is refused with a 409 that says to align
      the base first;
    * **no tree** — the plan has no project directory at all, or git
      could not answer and the directory belongs to **no repository at
      all** (neither itself nor any ancestor of it carries the markers
      of one): there is no branch and no base, so there is nothing to be
      stale.  The stage goes on, and a warning says the question was not
      answered;
    * **cannot tell** — everything else: the base ref does not resolve
      (it was never fetched, or it is named differently), git refused
      the repository (``detected dubious ownership``), the project
      directory is gone, the project directory could not be read out of
      the state database at all, the directory **belongs to** a
      repository that git nevertheless could not answer for (a git
      binary that is not there, a timeout, a broken repository — its
      ``.git`` may sit in an ancestor directory, and it may be a bare
      repository whose ``HEAD`` is damaged), or the directory is not a
      work tree at all (a bare repository, or the ``.git`` directory
      itself).  The tree *is* a git tree (or should be) and nothing
      proves it is aligned, so the start is refused rather than
      guessed at.

    The distinction between the last two is the one that matters, and
    the rule that draws it is this one:

    The rule is one sentence: when ``git rev-parse --is-inside-work-tree``
    exits non-zero, the answer comes from the **filesystem** and never
    from git's wording — a directory that belongs to **no repository at
    all** (neither itself nor any ancestor of it carries the markers of
    one) means "there is no tree here", and the stage goes on **even when
    git is missing or timed out**; a directory that **does** belong to a
    repository means the question could not be answered, and every such
    failure is refused with a 409 ``base_alignment_unknown``.

    The classification itself is not written out a second time here: it
    is the base-drift module's own public function
    (``base_drift.classify_work_tree``), so this route and the normal
    entry into the stage answer this question with the same rule.

    The classification runs **within a budget**, because it is a
    filesystem question and the filesystem does not always answer: the
    module walks up from the directory, and a hung mount answers
    ``stat`` never.  The two git calls above have a short budget of
    their own for the same reason — this is a request thread, not the
    background verification thread — and the classification gets that
    same short budget.  A classification that did not finish inside it
    is one more "cannot tell": 409 ``base_alignment_unknown``, and the
    worker thread that is still walking the mount is abandoned (it is
    a daemon, so it does not hold the process either).

    Answering the question by *allowing* the start would turn a broken
    check into a silently disabled gate — which is exactly what the
    normal entry into the stage refuses to do (``STATUS_FAILED`` there
    ends the round; see ``backend/verification_loop.py``'s
    ``_close_base_alignment_gate``).
    """
    import base_drift

    try:
        config = base_drift.BaseDriftConfig.from_plan_dir(plan_dir)
    except Exception:  # noqa: BLE001 — a broken config is not a broken gate
        config = base_drift.BaseDriftConfig()
    if not config.enabled:
        # The operator switched the check off (environment or the
        # plan's own base_drift.json).  An explicit off-switch is an
        # explicit decision, and this route does not overrule it.
        return None

    try:
        project_dir = _resolve_project_dir(plan_id, conn)
    except _ProjectDirUnreadable as exc:
        # The project directory could not be read out of the state
        # database.  That is **not** "this plan has no project
        # directory" — it is "the question could not be answered" —
        # and the contract of this gate is that an unanswerable
        # question refuses the start instead of switching the gate
        # off.
        _server.logger.error(
            "[postprocess] plan=%s has no readable project directory: %s",
            plan_id, exc,
        )
        return {
            "error": "base_alignment_unknown",
            "detail": (
                f"这个计划的项目目录读不出来（{exc}），因此无法确认分支是否对齐"
                f"基准；先修好状态库（state.db 可读、plan_execution 行读得出），"
                f"再启动收尾阶段。"
            ),
        }
    if not project_dir:
        _server.logger.warning(
            "[postprocess] plan=%s has no project directory — the base "
            "alignment could not be checked; the finishing stage goes on",
            plan_id,
        )
        return None

    # The project directory has to be **there**.  A checkout that was
    # deleted is not "a directory that belongs to no repository": the
    # classification asks the filesystem whether this directory — or an
    # ancestor of it — carries the markers of a repository, and a
    # directory that is not there answers that question with the
    # markers of the **parent** (or with nothing at all).  So a deleted
    # checkout would be classified as "no repository" and let through —
    # while the plan's tree, the tree the finishing stage would
    # deliver, is gone.  The gate's own words say the opposite: "the
    # project directory is gone" is a "cannot tell", and a "cannot
    # tell" is refused.
    if not project_dir.exists():
        _server.logger.error(
            "[postprocess] plan=%s has no project directory on disk (%s) — "
            "the tree that would be delivered is gone; the start is refused",
            plan_id, project_dir,
        )
        return {
            "error": "base_alignment_unknown",
            "detail": (
                f"这个计划的项目目录（{project_dir}）在磁盘上已经不存在了——"
                f"要交付的那棵树没了，因此无法确认分支是否对齐基准；"
                f"先把项目目录指到一个存在的 checkout，再启动收尾阶段。"
            ),
        }

    base_ref = base_drift.resolve_base_ref(config.base_ref)
    # The two git calls below run on a **request thread**: this route is
    # a synchronous HTTP handler, and a hung git would hold that thread
    # for the whole budget.  The background verification thread may
    # afford the base-drift module's own (much longer) timeout; a
    # request thread may not — hence this route's own, short one.
    timeout_sec = min(config.timeout_sec, _POSTPROCESS_BASE_CHECK_TIMEOUT_SEC)
    inside = base_drift.run_git(
        project_dir,
        ["rev-parse", "--is-inside-work-tree"],
        timeout_sec,
    )
    # The classification is the base-drift module's own: one rule, one
    # place.  ``base_drift.classify_work_tree`` is the very function
    # the normal entry into the stage asks, so this route cannot drift
    # away from it — there is no second copy of the rule to keep in
    # step.
    #
    # The decision is made from git's **exit code** and from the
    # filesystem — never from git's own wording.  A git that speaks
    # another language says "not a git repository" in that language,
    # and a gate that reads English would then refuse the very case it
    # is supposed to let through.
    #
    # The truth source is the base-drift module's own predicate: it
    # walks **up** from the directory and asks whether the directory —
    # or any ancestor of it — carries the markers of a repository (a
    # ``.git`` directory, a ``.git`` file, a bare repository's
    # ``HEAD``/``objects``/``refs``), and it counts a broken symlink
    # as a marker (``lexists``).
    #
    # A route-local "is there a .git right here" check would answer
    # "no repository" for a **subdirectory of a clone** whose metadata
    # is broken — the clone's ``.git`` lives in the parent, and git
    # still says "not a git repository" for the subdirectory.  That is
    # a broken tree, not the absence of one.
    state = _classify_work_tree_within_budget(
        project_dir, inside, timeout_sec,
    )
    if state is _POSTPROCESS_TREE_CLASSIFY_TIMEOUT:
        # The budget ran out: the question could not be answered.  The
        # worker thread may still be walking the mount, but the request
        # thread is released — and an answer that cannot be given is
        # refused, not guessed at.
        _server.logger.warning(
            "[postprocess] plan=%s could not classify the tree of %s "
            "within %s seconds — the answer is not known, so the start "
            "is refused",
            plan_id, project_dir, timeout_sec,
        )
        return {
            "error": "base_alignment_unknown",
            "detail": (
                f"这个计划的项目目录（{project_dir}）的判定没有在 "
                f"{timeout_sec} 秒内答完（挂死的挂载点会让文件系统查询一直"
                f"等下去）——因此无法确认分支是否对齐基准；"
                f"先把这个目录挂好（或把它从挂死的挂载点上解下来），"
                f"再启动收尾阶段。"
            ),
        }
    if state is _POSTPROCESS_TREE_CLASSIFY_BUSY:
        # The bound of in-flight classifications is reached: other
        # requests are already walking a mount that does not answer.
        # One more worker would be one more thread in a pile that is
        # already too big, so this request is told the question is
        # already being asked.
        _server.logger.warning(
            "[postprocess] plan=%s did not start a tree classification: %s "
            "are already in flight (the filesystem is not answering) — the "
            "start is refused",
            plan_id, _POSTPROCESS_CLASSIFY_SLOTS.in_flight,
        )
        return {
            "error": "base_alignment_unknown",
            "detail": (
                f"已经有 {_POSTPROCESS_CLASSIFY_SLOTS.in_flight} 个目录判定"
                f"还在进行中（文件系统没有回答，多半是挂死的挂载点）——"
                f"再判一个只会多一个卡死的线程，因此这次启动被拒绝；"
                f"等挂载点恢复之后再来启动收尾阶段。"
            ),
        }
    if state == base_drift.WORK_TREE_NO_REPOSITORY:
        # No repository anywhere up the tree: there is no branch
        # and no base — nothing to be stale, whatever git's
        # complaint was and whatever language it said it in.  The
        # stage goes on, and a warning says the question was not
        # answered.
        _server.logger.warning(
            "[postprocess] plan=%s is not in a git repository (%s) — "
            "there is no base to be behind; the finishing stage goes on",
            plan_id, project_dir,
        )
        return None
    if state == base_drift.WORK_TREE_UNKNOWN:
        # A repository is here (this directory or an ancestor of it)
        # and git could not say whether it is a work tree: a timeout, a
        # refused repository (``detected dubious ownership``), a git
        # binary that is not there, a repository whose metadata is
        # broken.  The tree *is* a git tree (or should be) and nothing
        # proves it is aligned — so the start is refused rather than
        # guessed at.
        stderr = (inside.stderr or "").strip()
        return {
            "error": "base_alignment_unknown",
            "detail": (
                f"这个计划的项目目录（{project_dir}）在一个 git 仓库里"
                f"（仓库元数据在它自己或某个祖先目录里），但 git 没能把它"
                f"当成一个工作树（git 说：{stderr or '没有更多说明'}）—— "
                f"仓库的元数据坏了，或者它根本不是工作树；"
                f"因此无法确认分支是否对齐基准；先修好这个目录"
                f"（git fsck，或者重新 clone），再启动收尾阶段。"
            ),
        }
    if state == base_drift.WORK_TREE_BROKEN:
        # git answered, and the answer is "you are not inside a work
        # tree": the directory is a **bare** repository, or it is the
        # ``.git`` directory itself.  There is no working tree here at
        # all, so there is no branch whose relation to its base could
        # be asked about — and a tree that is not there is not a tree
        # that is aligned.  Refused, not waved through.
        return {
            "error": "base_alignment_unknown",
            "detail": (
                f"这个计划的项目目录（{project_dir}）不是 git 工作树"
                f"（git 说：{(inside.stdout or '').strip() or '没有更多说明'}）"
                f"—— 可能是 bare 仓库，或者把 .git 目录本身当成了项目目录；"
                f"因此无法确认分支是否对齐基准；先把项目目录指到工作树"
                f"（git rev-parse --is-inside-work-tree 应当回答 true），"
                f"再启动收尾阶段。"
            ),
        }
    # ``WORK_TREE_ALIGNED``: the directory is a work tree.  What is
    # left to ask is whether it carries its base.

    probe = base_drift.run_git(
        project_dir,
        ["merge-base", "--is-ancestor", base_ref, "HEAD"],
        timeout_sec,
    )
    if probe.returncode == 0:
        return None
    if probe.returncode == 1:
        return {
            "error": "base_drift",
            "detail": (
                f"这个计划的分支落后于基准 {base_ref}（HEAD 不是 {base_ref} "
                f"的后代），要在落后的树上执行要求书，先把基准对齐"
                f"（合并 {base_ref} 并重新验证）再启动收尾阶段。"
            ),
        }
    return {
        "error": "base_alignment_unknown",
        "detail": (
            f"这个计划的项目目录在 git 仓库里，但基准 {base_ref} 解析不了"
            f"（git 说：{(probe.stderr or '').strip() or '没有更多说明'}），"
            f"因此无法确认分支是否对齐基准；先 fetch 基准或改 "
            f"base_drift.json / PDT_BASE_DRIFT_BASE 指到正确的基准，再启动收尾阶段。"
        ),
    }


def _rollback_postprocess_phase(
    plan_id: str,
    routing: Any,
    previous_phase: str,
) -> bool:
    """Put the phase back where it was when the stage could not start.

    The claim is taken **before** the stage is started, so a start that
    throws would otherwise leave the plan parked at ``post_processing``
    with nothing running behind it — and every retry would then be
    refused with a 409 that says "it is already running".  A plan in
    that state has no way back.

    So the claim is given back: the same CAS that took it moves it back
    to the phase it came from.  A rollback that is itself refused is
    reported and the caller still answers 5xx — the original failure is
    the one the operator has to hear about.

    The write says ``keep_history=True``: the **phase history** is not
    touched.  The history is "every phase the plan has LEFT", and the
    card reads it to tell 「✅ 收尾成功」 (the finishing stage closed
    this plan) from 「✅ 已完成」 (the plan went straight from
    verification to done).  A plan whose finishing stage never started
    has not been through the finishing stage, so recording
    ``post_processing`` there would be a lie the operator reads on the
    card — and the same goes for the claim that took it: the plan did
    not really leave ``completed`` either, so the give-back leaves the
    history exactly as the claim found it.
    """
    from state_machine.repositories.routing_repository import ConflictError
    from postprocess.state import POST_PROCESSING

    try:
        routing.try_mark_phase(
            plan_id,
            (POST_PROCESSING,),
            previous_phase,
            # The plan did not really go anywhere — the history stays.
            keep_history=True,
        )
        return True
    except ConflictError as exc:
        _server.logger.error(
            "[postprocess] plan=%s could not be given its phase back "
            "(%s) — the plan may stay at %s",
            plan_id, exc, POST_PROCESSING,
        )
    except Exception:
        _server.logger.exception(
            "[postprocess] plan=%s could not be given its phase back",
            plan_id,
        )
    return False


def _give_back_postprocess_claim(
    plan_id: str,
    plan_dir: Path,
    routing: Any,
    previous_phase: str,
    error: str,
) -> bool:
    """Put the phase back where it came from, and write down what happened.

    Two callers, one fact.  The route calls this when the stage could
    not be started at all (the thread never came up), and the stage's
    own thread calls it when the finishing subsystem died **before** the
    stage took the plan over (a lazy import that failed, a requirement
    book that cannot be loaded, an orchestrator that cannot be built).
    Both are the same fact — **the claim was taken and the stage never
    started** — so both write the same two audit events, under the same
    names: an event that calls a refused give-back a give-back
    contradicts the phase the plan is actually in.

    Args:
        plan_id: The plan the claim was taken for.
        plan_dir: The plan's own directory — where the audit trail is.
        routing: The repository the give-back is written through.  The
            caller's own connection may already be closed when this runs
            from the stage's thread, so that caller opens its own.
        previous_phase: The phase the claim came from.
        error: What went wrong, as text — the audit record's ``error``.

    Returns:
        ``True`` when the phase really went back.
    """
    from postprocess.state import POST_PROCESSING

    given_back = _rollback_postprocess_phase(
        plan_id, routing, previous_phase,
    )
    # The event name says what actually happened: a give-back that was
    # **refused** is not a give-back, and an audit trail that calls it
    # one contradicts the answer the operator reads ("the phase could
    # not go back — check by hand").
    _write_postprocess_audit(
        plan_dir,
        plan_id,
        (
            "postprocess_start_failed_given_back"
            if given_back
            else "postprocess_start_failed_not_given_back"
        ),
        previous_phase,
        POST_PROCESSING,
        rolled_back=given_back,
        error=error,
    )
    return given_back


def _conflict_status_code(exc: Exception) -> int:
    """The status a routing conflict travels in.

    A conflict about the **row** — the phase is not the one the caller
    expected, or the row moved under the compare-and-set — means
    somebody else wrote the plan: 409, and the caller re-reads and
    tries again.  A conflict about the **write** — the lock was not
    taken in time, the authority refused the move — means this write
    did not land and the row is untouched: 500, because this request
    could not do what it was asked to do.

    The split comes from the same source as the finishing stage's own
    route (:func:`_conflict_is_about_the_row`), so one rule decides
    for every door.
    """
    return 409 if _conflict_is_about_the_row(exc) else 500


def _conflict_is_about_the_row(exc: Any) -> bool:
    """True when the conflict says "the row is not what you read".

    ``ConflictError`` carries the authority's own reason code when the
    conflict is about the **write**: the lock was not taken in time
    (``PLAN_LOCK_TIMEOUT``), the authority refused the move
    (``STATE_NOT_ALLOWED``), the database said no.  A conflict without
    a code is about the row's **state**: the phase is not the one the
    caller expected, or the row kept moving under the compare-and-set.

    The two are different answers, and the difference is the whole
    point: the first one means "somebody else wrote the row — answer
    409 and let the caller read it again", the second one means "this
    write did not land and the row is untouched — answer 500".  A
    ``VERSION_CONFLICT`` is the first kind: the row moved.

    Args:
        exc: The ``ConflictError`` the claim raised.

    Returns:
        ``True`` when the conflict is about the row's state.
    """
    from state_authority import ReasonCode

    code = getattr(exc, "code", None)
    if code is None:
        return True
    return code == ReasonCode.VERSION_CONFLICT


@router.post("/api/verification/{plan_id}/postprocess/start")
def start_postprocess_route(plan_id: str):
    """Start the finishing stage (收尾阶段) for a plan that already passed.

    The gap this route fills
    ------------------------
    The finishing stage is entered from **one** place: the verification
    gate in ``verification_loop._handle_passed_round``.  That gate asks
    whether the plan declares a requirement book
    (``postprocess.spec.has_postprocess_spec``) **at the moment the round
    passes**, and a plan that had no book then went straight to
    ``completed`` — the finishing stage never ran, and nothing would run
    it later.  A plan whose book is written *after* the verdict is
    therefore stranded: it passed, it is over as far as the workflow is
    concerned, and the book nobody ever read.

    This route is the missing exit for that case: the operator writes
    the book and then says so explicitly.  It **re-runs nothing** — no
    verification round, no verification report, no repair queue, no round
    budget.  The verdict is read, not produced.

    The gates
    ---------
    The route refuses anything it cannot vouch for, and it refuses it
    **before** anything is written or started:

    1. **the phase** — only ``completed`` and ``verification_passed``
       may start.  Both are "the verification is over" phases;
       ``postprocess_failed`` is a *parking* phase and has its own
       route (``/postprocess/resume``, which spends a retry budget);
       anything else (``verification_running``, ``executing``, ``failed``,
       ``stopped``) is a plan that has not finished verifying, so
       starting its finishing stage would judge it against a book while
       the verdict is still being written;
    2. **the verdict** — ``plan_verification.verification_status`` must
       be exactly ``passed``.  A plan at phase ``completed`` whose
       verification row says anything else (or that has no row at all)
       is refused: ``completed`` is also where a plan lands when the
       *execution* finished, so the phase alone does not say the
       verification passed.  Legacy ``completed`` plans — the ones that
       predate the verification row — are therefore refused too, which
       is deliberate: this route runs a judgement, and a judgement needs
       a verdict to judge from;
    3. **the book** — ``plans/{id}/postprocess.json`` must exist *and*
       be a legal requirement book (``load_spec``).  The two failures
       get two different answers, because they are two different facts:
       a plan with **no** book is told to write one (409
       ``no_postprocess_spec``), while a plan whose book is **there but
       illegal** is told which entry is wrong (409
       ``postprocess_spec_invalid`` — the loader names the entry).  A
       malformed book is not a book, and a stage started with one would
       run with empty criteria;
    4. **the stage has not already run** — a plan that carries a
       terminal report (``postprocess_report.json``) has run the stage,
       and ``start()`` would recompute the whole book from scratch (an
       edited book matches no settled verdict, so every item runs again
       — the outward ones included).  A plan with a **progress file but
       no report** has run the stage too, and only half of it: the
       progress file records what was settled, and a re-run that does
       not match it repeats the outward actions.  Both are refused here
       (409 ``already_finished`` / ``postprocess_unfinished``); the
       reconciliation path for a parked plan is ``/postprocess/resume``,
       and a clean re-run is a deliberate act of clearing the progress
       file and the report;
    5. **the base is aligned** — the finishing stage delivers the tree
       that is in the working directory, and a tree that is behind the
       upstream base is a tree nobody verified.  The check is
       **read-only** (``git merge-base --is-ancestor <base> HEAD``) and
       a branch that is behind its base is refused with a 409 that says
       to align the base first.  It does **not** merge and it does
       **not** verify again: this route re-runs nothing by contract,
       and the normal entry into the stage
       (``verification_loop._close_base_alignment_gate``) owns the
       merge-and-verify road.  The base ref is the one the base-drift
       configuration names (``origin/main`` by default).  A base ref
       that does not resolve, a refused repository (``detected dubious
       ownership``), a project directory that could not be read out of
       the state database, a repository whose metadata is broken, a bare
       repository — each of those is a question that could not be
       answered, and a question that could not be answered is refused
       (409 ``base_alignment_unknown``) rather than allowed.  The
       decision never reads git's own wording: it is made from the
       **exit code** and from the filesystem (the base-drift module's
       own predicate, the one the normal entry into the stage uses),
       so a git that speaks another language answers the same way.

       The rule that draws the line is written down **once** — in the
       docstring of ``_postprocess_base_alignment_refusal``, which is the
       code that implements it.  (It used to be written out here as well,
       and the two copies could drift apart: a rule that is stated twice
       is a rule that is stated once, with the second copy wrong.)

       The classification is not written out a second time here: it is the
       base-drift module's own public function
       (``base_drift.classify_work_tree``), so this route and the normal
       entry into the stage answer this question with the same rule.  The
       two git calls run with a short timeout of their own: this is
       a synchronous request handler, not the background verification
       thread.  So does the classification: it is a **filesystem**
       question — the module walks up from the directory and asks whether
       this directory, or any ancestor of it, carries the markers of a
       repository — and a hung mount answers ``stat`` never.  The whole
       classification therefore runs on a worker thread with the same
       short budget, and a classification that did not finish inside it
       is a question that could not be answered: 409
       ``base_alignment_unknown``.  The number of such workers is
       **bounded**: a request that finds the bound reached is refused
       too, rather than adding one more thread to a pile of threads that
       are all still walking a mount that does not answer.

    Concurrency: the phase move **is** the mutual exclusion, and it is
    one atomic compare-and-set.  ``RoutingRepository.try_mark_phase``
    moves the row from ``completed`` / ``verification_passed`` to
    ``post_processing`` only while the row still says so **and** still
    carries the version this request read, inside the transaction that
    performs the write — so of two calls arriving at the same time,
    exactly one wins and the other is refused with a 409
    ``phase_mismatch``.  There is no read-then-write window in
    which two calls both pass the gate: the gate *is* the write.

    The version is not decoration: every write to the routing row moves
    it, so a version that still matches proves that **nothing** was
    written since this request read the row — and therefore that the
    phase this request read is the phase the claim starts from.  That
    is what makes the give-back exact.

    The phase this route answers with is the phase the CAS actually
    wrote: a write that did not land is not reported as a phase.  If
    the stage cannot be started after the claim was taken, the claim is
    given back (the phase returns to where it came from) and the route
    answers 5xx — a plan parked at ``post_processing`` with nothing
    running behind it would have no way back at all.

    The stage touches the finishing subsystem **inside its own
    thread**, so a broken subsystem (a lazy import that fails, a
    requirement book that cannot be loaded, an orchestrator that cannot
    be built) fails long after this route has answered 200.  The claim
    is given back then as well — the phase returns to where it came
    from, and the plan's own audit trail says so — because a plan
    parked at ``post_processing`` with nothing running behind it has no
    way back at all: every retry would be a 409 that says "it is
    already running", and ``/postprocess/resume`` would refuse it too.

    A conflict is not one answer but two, and the route tells them
    apart.  A conflict about the **row** — the phase is not the one
    this request read, or the row moved under the compare-and-set —
    means somebody else wrote the plan: 409 ``phase_mismatch``, with
    the phase that is there now.  A conflict about the **write** — the
    lock was not taken in time, the authority refused the move, the
    database said no — means this request's write did not land and the
    row is untouched: 500 ``postprocess_claim_failed``, and the answer
    says that, instead of claiming that the phase was changed.

    The audit trail: the authority's own audit row records **that** a
    forced phase move happened and **what** it moved, but its actor is
    the compare-and-set itself, so it cannot say **that an operator**
    forced a terminal plan into the finishing stage through this
    endpoint.  This route therefore writes its own record into the
    plan's durable audit trail (``plans/{id}/logs/audit_events.jsonl``)
    — one entry per start and one per give-back — naming the
    endpoint, the phase the plan came from and the phase it went to.
    The start's entry is written **before** the stage is started, so the
    trail reads in the order the things happened: the operator started
    the stage, and the failure (if there is one) follows it.

    The **phase history** is not part of that claim and is not touched:
    the claim and the give-back both leave ``completed_phases`` exactly
    as they found it, because the plan did not really leave the phase it
    came from.  A ``post_processing`` recorded there would tell the
    operator's card that the finishing stage closed the plan
    (「✅ 收尾成功」) when it never even started.

    Answers:
      * 404 — there is no such plan (no directory, or no routing row:
        the workflow does not know it);
      * 410 — the plan is archived: a plan whose directory name sorts
        at or before the archive cutoff is read-only, and every write
        endpoint that targets one answers 410 without touching the
        four ``plan_*`` tables;
      * 409 — the plan is not in a phase that may start the stage, the
        verification did not pass, the plan declares no requirement book
        (``no_postprocess_spec``) or declares an illegal one
        (``postprocess_spec_invalid``), the stage has already run
        (``already_finished`` — it finished, or ``postprocess_unfinished``
        — it only half did), the branch is behind its base (or its
        alignment could not be established), or the plan was written
        between the read and the claim;
      * 500 — the claim could not be written (the write itself failed —
        a lock that was not taken in time, a refused move; that is not
        "the phase was changed"), or the stage could not be started
        (the phase is given back first);
      * 200 — the stage was started (in the background).
    """
    _server._validated_plan_id(plan_id)   # uniform contract

    plan_dir = _server._plan_dir(plan_id)
    if not plan_dir.exists():
        raise HTTPException(
            404,
            {
                "error": "Plan not found",
                "plan_id": plan_id,
                "detail": "没有这个 plan：磁盘上没有这个计划的目录。",
            },
        )

    # VP-020: an archived plan is read-only.  Every write endpoint that
    # targets one answers 410 and leaves the four ``plan_*`` tables
    # untouched.  This endpoint belongs to that set: it moves the phase
    # and starts a stage whose requirement book may carry a push or a
    # pull request, and it writes an audit record into the plan's own
    # directory.  The guard sits **before** anything is written — and
    # before the phase gate below, so an archived plan does not read as
    # an ordinary phase error (409) to an operator who has to be told
    # the truth: this plan is closed.
    archived = _archived_plan_response(plan_dir)
    if archived is not None:
        return archived

    from postprocess.spec import SPEC_FILENAME, SpecError, load_spec
    from postprocess.state import POSTPROCESS_FAILED, POST_PROCESSING
    from state_machine.repositories.routing_repository import (
        ConflictError,
        PlanNotFoundError,
    )

    # --- one connection, one snapshot --------------------------------
    # The phase and the verdict come from the same connection and the
    # same read pass: the phase says the verification is over, the
    # verdict says it passed, and a plan is judged on both at once.
    #
    # It is also the **only** connection this request opens: the
    # project directory is read through it too (see
    # :func:`_resolve_project_dir`), because a second SQLite
    # connection per request — and a second ``migrate`` on top of it —
    # buys nothing: it is the same database and the same row.
    try:
        conn, routing, verification = _server._open_verification_state()
    except Exception as exc:  # noqa: BLE001 — an unreadable state is not a verdict
        # The state database could not be opened.  The plan's directory
        # exists (checked above), so the plan is there — but nothing
        # about it can be read: not its phase, not its verdict, and not
        # the tree it would deliver.  A question that cannot be
        # answered is refused, not guessed at.
        _server.logger.error(
            "[postprocess] plan=%s could not open the state database: %s",
            plan_id, exc,
        )
        raise HTTPException(
            409,
            {
                "error": "base_alignment_unknown",
                "plan_id": plan_id,
                "current_phase": None,
                "detail": (
                    f"打不开状态库（{exc}），因此无法确认这个计划的相位、"
                    f"验证结论与分支是否对齐基准；先修好状态库"
                    f"（state.db 可读），再启动收尾阶段。"
                ),
            },
        )
    try:
        row = routing.current(plan_id)
        if row is None:
            # No routing row: there is no plan in the state machine, so
            # there is no phase to read and no verdict to vouch for.
            # The plan's *directory* may well exist (an imported plan, a
            # half-created one) — but the workflow does not know this
            # plan, and the answer for that is 404, not a 409 that
            # talks about a phase that does not exist either.
            raise HTTPException(
                404,
                {
                    "error": "Plan not found",
                    "plan_id": plan_id,
                    "detail": (
                        f"没有这个 plan：状态库里没有这个计划的行"
                        f"（目录在，但工作流不认识它）。"
                    ),
                },
            )
        current_phase = row.get("current_phase")
        # The version comes from the **same row, in the same read**.
        # The claim is made against this snapshot, so a row that was
        # written between this read and the claim is refused rather
        # than claimed from a phase nobody read.
        snapshot_version = row.get("version")
        verification_status = (
            verification.current(plan_id) or {}
        ).get("verification_status")

        # --- 1. the phase --------------------------------------------
        # ``verification_passed`` is the verification family's own
        # terminal phase; ``completed`` is the workflow's.  Both say
        # "the verdict is in", and the verdict itself is read in step 2.
        if current_phase not in _POSTPROCESS_STARTABLE_PHASES:
            if current_phase == POSTPROCESS_FAILED:
                # A parked plan has its own door: the resume route,
                # which spends a retry budget and answers with the
                # numbers.
                detail = (
                    f"这个计划停在 postprocess_failed，要续跑收尾阶段请用 "
                    f"POST /api/verification/{plan_id}/postprocess/resume；"
                    f"current_phase={current_phase!r}。"
                )
            else:
                detail = (
                    f"只有 completed 或 verification_passed 才能启动收尾阶段；"
                    f"current_phase={current_phase!r}。"
                )
            raise HTTPException(
                409,
                {
                    "error": "phase_mismatch",
                    "plan_id": plan_id,
                    "current_phase": current_phase,
                    "detail": detail,
                },
            )

        # --- 2. the verdict: it must really have passed --------------
        # ``completed`` is also where a plan lands when its *execution*
        # finished, so the phase alone does not say the verification
        # passed.  The authoritative answer is the ``plan_verification``
        # row.
        if verification_status != "passed":
            raise HTTPException(
                409,
                {
                    "error": "verification_not_passed",
                    "plan_id": plan_id,
                    "current_phase": current_phase,
                    "verification_status": verification_status,
                    "detail": (
                        f"只有验证通过了才能启动收尾阶段；"
                        f"verification_status="
                        f"{verification_status!r}。"
                    ),
                },
            )

        # --- 3. the requirement book: it must exist and be legal -----
        # Two different facts, and they get two different answers: a
        # plan that has **no** book needs one written, while a plan
        # whose book is **there but illegal** needs the one bad entry
        # fixed.  The old answer lumped them together ("no requirement
        # book — write the file"), which sent the operator to write a
        # file that was already there.
        book_file = plan_dir / SPEC_FILENAME
        if not book_file.exists():
            raise HTTPException(
                409,
                {
                    "error": "no_postprocess_spec",
                    "plan_id": plan_id,
                    "current_phase": current_phase,
                    "detail": (
                        f"这个计划没有收尾要求书：先写 "
                        f"plans/{plan_id}/postprocess.json 再启动收尾阶段。"
                    ),
                },
            )
        try:
            load_spec(plan_dir)
        except SpecError as exc:
            # The loader names the entry that is wrong — that is what
            # makes the message worth reading — so the answer carries
            # it verbatim.
            raise HTTPException(
                409,
                {
                    "error": "postprocess_spec_invalid",
                    "plan_id": plan_id,
                    "current_phase": current_phase,
                    "detail": (
                        f"这个计划的收尾要求书写坏了（{exc}）——"
                        f"文件在，但里面有一项不是合法的要求；"
                        f"先把它改成一本能加载的要求书，再启动收尾阶段。"
                    ),
                },
            )
        except Exception as exc:  # noqa: BLE001 — an unreadable book is an illegal one
            raise HTTPException(
                409,
                {
                    "error": "postprocess_spec_invalid",
                    "plan_id": plan_id,
                    "current_phase": current_phase,
                    "detail": (
                        f"这个计划的收尾要求书读不出来（{exc}）——"
                        f"先把它改成一本能加载的要求书，再启动收尾阶段。"
                    ),
                },
            )

        # --- 4. the stage has not already finished --------------------
        refusal = _postprocess_finished_refusal(plan_id, plan_dir)
        if refusal is not None:
            raise HTTPException(
                409,
                _postprocess_refusal_body(refusal, plan_id, current_phase),
            )

        # --- 5. the base is aligned (read-only) ------------------------
        # The connection is the one this request already holds: the
        # plan's project directory is read through it, so the request
        # opens the state database once and not twice.
        refusal = _postprocess_base_alignment_refusal(
            plan_id, plan_dir, conn,
        )
        if refusal is not None:
            raise HTTPException(
                409,
                _postprocess_refusal_body(refusal, plan_id, current_phase),
            )

        # --- 6. the claim: ONE atomic compare-and-set -----------------
        # The write IS the gate: it moves the row only while the row
        # still says ``completed`` / ``verification_passed`` **and**
        # still carries the version this request read, and it does
        # that inside the transaction that performs it.  Two calls
        # arriving together therefore have exactly one winner, and the
        # loser never saw a phase it could both pass.
        #
        # The write is a **force** in the phase graph's terms:
        # ``completed → post_processing`` and ``verification_passed →
        # post_processing`` are both illegal edges (the first is
        # terminal, the second is a security boundary), so this is not
        # a step of the workflow — it is the operator's decision, and
        # the CAS writes it without consulting the frozen edge tables.
        #
        # What the authority's audit row records: the actor role is
        # ``routing_repository`` (the compare-and-set is its own actor
        # — the authority does not know who asked), the reason is the
        # CAS's generic one, and the expectation carries the phase and
        # the version the write was made against.  So that row says
        # **that** a forced phase move happened and **what** it moved
        # — but it cannot say **that an operator forced it through
        # this endpoint**.  The record that says that is this route's
        # own: the plan's durable audit trail gets one entry per
        # start (and one per give-back), naming the endpoint, the
        # phase the plan came from and the phase it went to — see
        # ``_write_postprocess_audit``.
        #
        # Why the **version** and not only the phase: the phase
        # predicate alone cannot tell "the plan is still where the
        # gate found it" from "the plan went somewhere else and came
        # back".  The version is the authority's own counter, and
        # every write that goes through it moves it — so a version
        # that still matches proves that **nothing** was written to
        # the row since this request read it, and therefore that the
        # phase this request read is the phase the claim starts from.
        # That is what makes the give-back (below) correct: it puts
        # the phase back where the claim came from, not where a
        # concurrent writer happened to leave it.
        try:
            claimed = routing.try_mark_phase(
                plan_id,
                _POSTPROCESS_STARTABLE_PHASES,
                POST_PROCESSING,
                expected_version=snapshot_version,
                # The plan did not really go anywhere: the finishing
                # stage is an interlude, and the phase history says
                # "every phase the plan has LEFT".  The claim leaves the
                # history alone, and so does the give-back — so a plan
                # whose stage never ran carries no ``post_processing``
                # in its history, and the card does not claim a
                # finishing stage that did not happen.
                keep_history=True,
            )
        except ConflictError as exc:
            if _conflict_is_about_the_row(exc):
                # Somebody else wrote the plan between the read above and
                # this write: another request, the watchdog, an operator
                # forcing a phase — the conflict does **not** say which,
                # and this answer must not pretend it knows.  The row is
                # untouched, so the loser answers the same way the phase
                # gate does, and the phase it reports is the phase that is
                # there now.
                raise HTTPException(
                    409,
                    {
                        "error": "phase_mismatch",
                        "plan_id": plan_id,
                        "current_phase": exc.current_phase or current_phase,
                        "detail": (
                            f"这个计划的相位在闸门读过之后被改动了"
                            f"（current_phase="
                            f"{exc.current_phase or current_phase!r}），"
                            f"因此收尾阶段没有启动；重新发起一次请求即可。"
                        ),
                    },
                )
            # The write itself did not land: the lock was not taken in
            # time, the authority refused the move, the database said no.
            # That is **not** "the phase was changed" — the row may well
            # be exactly where this request read it — and an answer that
            # says otherwise sends the operator looking for a writer that
            # was never there.  So this is a 500, and the detail says what
            # went wrong instead of inventing a story about the phase.
            _server.logger.error(
                "[postprocess] plan=%s could not claim the finishing stage: "
                "%s",
                plan_id, exc,
            )
            raise HTTPException(
                500,
                {
                    "error": "postprocess_claim_failed",
                    "plan_id": plan_id,
                    "current_phase": exc.current_phase or current_phase,
                    "detail": (
                        f"启动收尾阶段失败：认领那一次写没有落库（{exc}）——"
                        f"这是写失败，不是「相位被别人改动」；"
                        f"本次请求读到的相位是 "
                        f"{exc.current_phase or current_phase!r}，"
                        f"收尾阶段没有启动。"
                    ),
                },
            )
        except PlanNotFoundError:
            raise HTTPException(
                404,
                {
                    "error": "Plan not found",
                    "plan_id": plan_id,
                    "detail": "没有这个 plan：状态库里没有这个计划的行。",
                },
            )
        except Exception as exc:  # noqa: BLE001 — the claim is the truth
            _server.logger.exception(
                "[postprocess] plan=%s could not claim the finishing stage",
                plan_id,
            )
            raise HTTPException(
                500,
                {
                    "error": "postprocess_claim_failed",
                    "plan_id": plan_id,
                    "current_phase": current_phase,
                    "detail": f"启动收尾阶段失败：{exc}",
                },
            )
        if not claimed:
            # The version this request read is no longer the version on
            # the row: somebody wrote the plan between the read and the
            # claim.  The row was left exactly as it was, so the answer
            # is the one the phase gate gives — and the phase it
            # reports is the phase that is **there now**, read again,
            # not the one this request read.
            fresh = routing.current(plan_id) or {}
            raise HTTPException(
                409,
                {
                    "error": "phase_mismatch",
                    "plan_id": plan_id,
                    "current_phase": fresh.get("current_phase"),
                    "detail": (
                        f"这个计划在闸门读过之后又被写了一次"
                        f"（current_phase="
                        f"{fresh.get('current_phase')!r}），"
                        f"因此收尾阶段没有启动；重新发起一次请求即可。"
                    ),
                },
            )

        # --- 7. start the stage (in the background) -------------------
        # The import is inside the function: ``verification_loop`` reaches
        # back into ``server``, so a module-level edge would close a
        # cycle.  It is inside the ``try`` as well: an import that
        # fails is a stage that did not start, and a stage that did not
        # start must give the claim back — a plan parked at
        # ``post_processing`` with nothing running behind it could never
        # be started again (every retry would be a 409).
        #
        # The phase change is **not** announced here: the compare-and-set
        # that took the claim announces it (the authority's Transition
        # carries the event, and the authority publishes it after the
        # commit).  Publishing it a second time would fire the same
        # event twice for one phase change.
        def _give_the_claim_back(exc: BaseException) -> None:
            """The stage died in its own thread — give the claim back.

            The finishing subsystem is touched **inside** the stage's
            thread, so a broken subsystem (a lazy import that fails, a
            requirement book that cannot be loaded, an orchestrator that
            cannot be built) fails long after this request has answered
            200.  The ``try``/``except`` around the call below cannot
            see it: the exception never comes back out of the thread.

            So the claim would stay taken: the plan would sit at
            ``post_processing`` with nothing running behind it, no
            report would ever be written, every retry would be refused
            with a 409 that says "it is already running", and
            ``/postprocess/resume`` would refuse it too.  This callback
            is what hands the claim back.

            It runs on the stage's thread, **after** this request's own
            connection was closed — so it opens its own.
            """
            try:
                conn2, routing2, _verification2 = _open_verification_state()
            except Exception:  # noqa: BLE001 — no state, no give-back
                _server.logger.exception(
                    "[postprocess] plan=%s could not open the state "
                    "database to give the finishing stage's claim back",
                    plan_id,
                )
                return
            try:
                given_back = _give_back_postprocess_claim(
                    plan_id, plan_dir, routing2, current_phase, str(exc),
                )
            finally:
                conn2.close()
            _server.logger.error(
                "[postprocess] plan=%s the finishing stage died before it "
                "started (%s); the claim was %s",
                plan_id, exc,
                "given back" if given_back else "NOT given back",
            )

        # The plan's own durable audit trail gets the record the authority's
        # audit row cannot: **that an operator** forced a terminal plan into
        # the finishing stage, from where, and to where.
        #
        # It is written **before** the stage is started, so the trail reads
        # in the order the things happened: the operator started the stage,
        # and — when the start fails — the failure follows it.  A trail
        # that recorded the failure first and the start second would say
        # the opposite of what happened, and a reader of the trail would
        # conclude that the stage never started when it did.
        audit_written = _write_postprocess_audit(
            plan_dir,
            plan_id,
            "postprocess_started_by_operator",
            current_phase,
            POST_PROCESSING,
        )
        _server.logger.info(
            "[postprocess] plan=%s enters the finishing stage (phase=%s, "
            "started by the operator; previous_phase=%s; audit=%s)",
            plan_id, POST_PROCESSING, current_phase,
            "written" if audit_written else "NOT written",
        )

        try:
            import verification_loop as _verification_loop

            _verification_loop._start_postprocess(
                plan_id, on_failure=_give_the_claim_back,
            )
        except Exception as exc:  # noqa: BLE001 — the stage did not start
            # The claim is given back: a plan parked at
            # ``post_processing`` with nothing running behind it could
            # not be started again (every retry would be a 409).
            #
            # The phase it goes back to is ``current_phase`` — the
            # phase the gate read.  It is also the phase the claim
            # came **from**: the claim was made against the version
            # this request read, and every write to the row moves that
            # version, so a claim that landed proves that nothing was
            # written in between.  Giving the phase back is therefore
            # putting the plan where the claim actually started, not
            # where a concurrent writer happened to leave it.
            given_back = _give_back_postprocess_claim(
                plan_id, plan_dir, routing, current_phase, str(exc),
            )
            _server.logger.exception(
                "[postprocess] plan=%s could not start the finishing stage",
                plan_id,
            )
            # The phase this answer reports is the phase that is on the
            # row **now** — read again, not remembered.  A give-back
            # that was refused leaves the plan at ``post_processing``,
            # and an answer whose structured field says ``completed``
            # while its prose says "the plan may stay at
            # ``post_processing``" is an answer that contradicts itself:
            # a caller that reads the field (that is what it is for)
            # would be told the plan is retryable when it is not.
            fresh_phase = (routing.current(plan_id) or {}).get(
                "current_phase"
            ) or current_phase
            raise HTTPException(
                500,
                {
                    "error": "postprocess_start_failed",
                    "plan_id": plan_id,
                    "current_phase": fresh_phase,
                    "detail": (
                        f"收尾阶段没能启动（{exc}）；"
                        + (
                            f"相位已经退回 {fresh_phase!r}，可以重试。"
                            if given_back
                            else f"相位没能退回，计划停在 "
                                 f"{fresh_phase!r}，请人工检查。"
                        )
                    ),
                },
            )
    finally:
        conn.close()

    return {
        "plan_id": plan_id,
        "started": True,
        "phase": POST_PROCESSING,
    }
