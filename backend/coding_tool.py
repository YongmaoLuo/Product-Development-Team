"""
Coding Tool Interface
==================

Abstract base class for AI coding tools and implementations.
"""

import copy
import hashlib
import itertools
import json
import logging
import math
import os
import signal
import subprocess
import tempfile
import threading
import time
import urllib.error
import urllib.request
import uuid
import contextvars
from abc import ABC, abstractmethod
from pathlib import Path
from typing import Any, Callable, Dict, FrozenSet, Iterable, List, Mapping, Optional, Tuple, Union
from concurrent.futures import ThreadPoolExecutor, TimeoutError as FuturesTimeoutError
# 2026-10-26 (merge): 本分支删掉了这一行 —— 它原来只服务于
# ``_quota_reset_seconds_for``，而那个函数被本分支删了。main 那边保留了它，
# 并且新写的 ``_quota_wake_soonest_reset`` 真的要用 ``datetime``：两边合在
# 一起时，import 跟着被删、用法跟着被合进来，于是模块一 import 就 NameError。
# 这里把 import 补回来：它是纯增量（本分支自己不用 ``datetime``），
# 保住 main 那段新代码的语义。
from datetime import datetime, timezone
from contextlib import contextmanager

from utils.process import kill_process_group
from utils.secret_files import private_dir, redact_all, write_private_json
# The plan context (stdlib only, no backend imports): the plan's id, and
# nothing else.  See ``_plan_context_env`` for why the plans root is not
# among them.
from plan_env import PLAN_ID_ENV, plan_env
# 2026-11-18 — the plan's mode (stdlib only, no backend imports): the
# value the cost gate, the executor and the verification sub-agent all
# have to agree on.  The parsing lives in ``plan_mode`` so this module
# cannot answer "test" where the gate answers "production".  See
# ``_stamp_plan_mode`` for how it reaches a child process.
from plan_mode import PLAN_MODE_ENV, resolve_mode
# Sub-agent sandbox wrapping (2026-10-06). Dependency-free (stdlib only)
# and it imports nothing from this module, so a top-level import is safe.
import claude_sandbox
# 2026-11-04 — the deployment-level operator requirements (``PDT.md``
# family).  Dependency-free at module scope (stdlib only); it reaches for
# ``server`` lazily *inside* a function, so a top-level import here carries
# no cycle risk even though ``server`` imports this module.
import pdt_requirements
# Capacity gating for scene-routed dispatch (2026-09-17). This module is
# dependency-free (stdlib only), so a top-level import carries no cycle
# risk — unlike ``provider_routing`` / ``provider_order``, which pull in
# the SQLite consumer layer and stay lazily imported at the call site.
from dynamic_provider_concurrency import (
    DEFAULT_COOLDOWN_SEC,
    DEFAULT_QUOTA_COOLDOWN_SEC,
    compute_dynamic_limit,
    get_shared_tracker,
    looks_like_quota_exhaustion,
    quota_allows_dispatch,
    quota_remaining_pct,
)
from quota_watchdog import get_shared_quota_watchdog as _shared_quota_watchdog
# How long to park a provider that just refused (2026-10-24). The module
# is stdlib-only apart from ``dynamic_provider_concurrency`` and
# ``provider_order``, and imports nothing from here — so a top-level
# import carries no cycle risk, unlike ``provider_order``, which stays
# lazily imported at the call site.
from capacity_wait import (
    ENV_QUOTA_TOPUP_PARK_SEC,
    WAIT_MANUAL_TOPUP,
    WAIT_RATE_LIMITED,
    WAIT_UNKNOWN,
    WAIT_WINDOW,
    QuotaWaitExhausted,
    resolve_quota_wait,
    topup_park_sec,
)
# Per-plan LLM-call attribution registry (2026-09-21). Pure logging side
# channel — record failures must never break a dispatch, so the registry
# swallows its own errors and we never let them propagate either.
from usage_registry import (
    current_plan_id,
    current_task_allowed_files,
    current_task_id,
    current_task_is_readonly,
    current_task_report_path,
)
# 2026-12-15 — the sub-agent ledger's own failure. A run that reported
# no usage cannot be written into that ledger, and the dispatch says so
# instead of writing a row of zeros.
from usage_registry import SubagentUsageError
from usage_registry import record_llm_call as _record_usage_entry
from file_lock_protocol import socket_path
# 2026-10-22: the type a cancelled dispatch raises. Dependency-free
# (stdlib only), so a top-level import carries no cycle risk.
from verification_cancel import VerificationCancelled
# 2026-10-23: the harness layer. Which backend this process drives is
# decided once, at start-up, by ``harness.registry`` — this module asks
# the registry for the answer and never decides for itself. Both
# imports are dependency-free (stdlib only), so a top-level import
# carries no cycle risk.
from harness import contract
from harness.contract import (
    Harness,
    HarnessConfigError,
    HarnessInvocation,
    PermissionMode,
    SessionMode,
    SessionRef,
    TaskInvocation,
    accounting_usage,
    check_context_ceiling,
    estimate_tokens,
    record_subagent_usage,
)
from harness.registry import get_runtime_config
from harness.runner import (
    ACTIVITY_LOG_ENV_KEY,
    HEARTBEAT_EVIDENCE_MISSING,
    HEARTBEAT_LOG_EVENT,
    HEARTBEAT_SOURCE_HOOK_ACTIVITY_LOG,
    HEARTBEAT_SOURCE_STREAM_EVENTS,
    HEARTBEAT_STATE_UNKNOWN,
    SANDBOX_APPLIED,
    STDERR_EVENT,
    ActivityHeartbeat,
    Runner,
    _harness_name,
    carried_the_conversation,
)
# 2026-10-25 — the pinned key → real session id mapping. The module
# knows no adapter: the claude path must be able to reach the mapping
# without the mcode adapter being imported, so the mapping lives in a
# module that imports neither. ``SessionIdNotResumable`` is the answer
# a backend gives when the id it was handed names no conversation it
# can re-open — the signal that the two ids are different things and
# that the mapping is what says which conversation the key stands for.
from harness.session_map import (
    SessionIdNotResumable,
    plan_session_map,
)
# 2026-11-20: the plan-level stop record — "this plan is being
# stopped, from here, with this baseline". Dependency-free (stdlib
# only) like the flag next door, so a top-level import carries no
# cycle risk either.  See ``_assert_spawn_allowed`` for what the
# dispatch does with it.
import stop_state

logger = logging.getLogger(__name__)


# ---------------------------------------------------------------------------
# The one backend this process drives (2026-10-23)
# ---------------------------------------------------------------------------
# Five kinds of dispatch happen in this module — the plain text query,
# the JSON query, the sub-agent query, the retry that follows an
# unusable answer, and the recovery that re-opens a session. Each of
# them used to build its own command line, and each of them decided for
# itself which backend it was talking to. Five decisions, five places to
# forget one, five ways for a run to answer as one backend while
# another part of the process believed it was talking to the other.
#
# There is one decision now, and it is made once, when the process
# starts: ``harness.registry`` reads the backend variable, refuses
# anything it does not recognise, and hands back the adapter. This
# module keeps that adapter in ``_HARNESS`` and gives it out through
# :func:`current_harness` — the only way to reach the backend from
# above this layer.
#
# Two properties make one decision enough:
#
#   * **the answer does not move.** The adapter is resolved when this
#     module is imported, so a process cannot change backend halfway
#     through a run because the environment moved under it — and an
#     operator who named a backend this process cannot honour finds out
#     at start-up, not after the first dispatch has been paid for;
#   * **there is one object.** Every dispatch reads the same adapter
#     through the same accessor, so "which backend is this process
#     driving" has exactly one answer in the codebase, and the answer
#     is an object rather than a name somebody has to compare.

#: The harness this process drives. Resolved once, when this module is
#: imported, and never re-resolved.
_HARNESS: Harness = get_runtime_config().harness


def current_harness() -> Harness:
    """The harness every dispatch in this process uses.

    This is the only way to reach the backend from above this layer: a
    caller that wants to know which backend it is driving asks here,
    rather than reading the environment or comparing backend names
    (arch decision point 2 — no business logic branches on *which*
    backend it is; the backend answers what it can do).

    Returns:
        The one harness this process drives.
    """
    return _HARNESS


def _environment_delta(env: Dict[str, str]) -> Dict[str, str]:
    """The difference between ``env`` and the inherited environment.

    The runner merges a delta on top of its own copy of the inherited
    environment, so the delta is exactly this difference: the keys this
    dispatch added, and the keys whose value it changed. Nothing else
    travels -- the inherited environment is the runner's business, not
    the dispatch's.

    A key the dispatch *removed* cannot be expressed by an add-only
    delta: there is no value that says "not set". The closest honest
    answer is the empty value -- the key is still there, but it says
    nothing -- which is what the removal was for in the first place.

    Args:
        env: The environment this dispatch wants the child to run with.

    Returns:
        The keys that differ from the inherited environment, and their
        values.
    """
    delta: Dict[str, str] = {}
    for key, value in env.items():
        if os.environ.get(key) != value:
            delta[key] = value
    for key in os.environ:
        if key not in env:
            delta[key] = ""
    return delta


#: The prefix the Anthropic provider block travels under.  The routed
#: provider's endpoint, its credentials and its model names all reach
#: the child as environment variables named this way.
_ANTHROPIC_ENV_PREFIX = "ANTHROPIC_"


def _takes_provider_env(harness: Harness) -> bool:
    """Whether this backend's child reads the Anthropic provider block.

    The routed provider's endpoint, credentials and model names travel
    to the child as environment variables named ``ANTHROPIC_*``.  The
    claude CLI reads them; the other CLI reads its own configuration
    and does not recognise them, so one of them left in its environment
    points the run back at the provider this backend is meant to have
    left.

    The question belongs to the adapter, and the contract carries no
    capability for it yet, so it is asked of the adapter's *type*: a
    check that names no backend, compares no backend name and reads no
    environment variable — the same shape as
    :func:`_takes_settings_file`.  Only the adapter that owns the
    convention answers "yes", so a backend added later is handed no
    Anthropic credentials until it says that it wants them.

    Args:
        harness: The adapter this dispatch runs against.

    Returns:
        Whether the provider block belongs in this run's environment.
    """
    # The import is deferred on purpose, for the reason given in
    # ``_takes_settings_file`` above.
    from harness.claude import ClaudeHarness

    return isinstance(harness, ClaudeHarness)


def _takes_settings_file(harness: Harness) -> bool:
    """Whether this backend's command line can carry a settings file.

    The settings file is the claude CLI's own convention: a JSON file
    of environment overrides it reads at start-up. The other CLI has no
    such flag and refuses a command line that carries one — so a
    dispatch that drives it must neither write the file nor put the
    flag on its command line.

    The question belongs to the adapter, and the adapter that owns the
    convention is the one that answers "yes". The contract carries no
    capability for it yet, so the question is asked of the adapter's
    *type*: a check that names no backend, compares no backend name and
    reads no environment variable. When the contract grows a
    ``settings_file`` capability, this becomes a capability read and the
    import below goes away with it.

    Args:
        harness: The adapter this dispatch runs against.

    Returns:
        Whether a settings file may be written and named on the command
        line.
    """
    # The import is deferred on purpose. ``harness.registry`` keeps the
    # adapters out of the import graph so that a process which only asks
    # a question about its configuration does not pay for one, and this
    # module reaches for the registry's answer the same way.
    from harness.claude import ClaudeHarness

    return isinstance(harness, ClaudeHarness)


#: The capabilities the ``--settings`` payload carries.
#:
#: The payload is one CLI's own convention, and it is how that CLI is
#: told three things at start-up: which writes the run may make (the
#: guard hook, the lock broker and the run's own declaration), which
#: endpoint to talk to (the routed provider and its credentials) and how
#: hard to think (the pinned effort).  A backend that takes no such file
#: has to deliver the same three by channels of its own -- otherwise the
#: run it starts is missing a guardrail, and nothing about it says so.
_SETTINGS_CAPABILITIES: Tuple[str, ...] = (
    "write_guard",
    "provider",
    "effort",
)


def _settings_free_channels(harness: Harness) -> Dict[str, str]:
    """The channel each capability travels on, for a backend with no settings file.

    The question belongs to the adapter: what the other backend does
    with the write guard, with the provider and with the effort is
    written down where that backend keeps it.  The contract carries no
    capability for it yet, so the question is asked of the adapter's
    *type* -- a check that names no backend, compares no backend name
    and reads no environment variable, the same shape as
    :func:`_takes_settings_file`.

    Args:
        harness: The adapter this dispatch runs against.

    Returns:
        The channel each capability travels on, keyed by the
        capability's name.  Empty when this backend has no channel of
        its own for any of them.
    """
    # The import is deferred on purpose, for the reason given in
    # ``_takes_settings_file`` above.
    from harness.mcode import McodeHarness

    if isinstance(harness, McodeHarness):
        return {
            "write_guard": (
                "the MiniMax plugin hook, which reads the guard's "
                "environment out of the dispatch context "
                "(harness.mcode.guard_env)"
            ),
            "provider": (
                "the MiniMax account this backend is bound to, which "
                "reaches the child as the profile the launcher reads "
                "(harness.mcode.McodeHarness._profile_env)"
            ),
            "effort": (
                "the --effort flag on the command line the adapter "
                "builds (harness.mcode.McodeHarness.build_invocation)"
            ),
        }
    return {}


def _check_settings_capabilities(harness: Harness) -> None:
    """Whether this backend can carry what the settings payload carries.

    The ``--settings`` file is one backend's own convention, and for that
    backend the file IS the channel: nothing else has to be checked,
    and nothing else is checked here.

    A backend that takes no such file has to deliver the same
    capabilities by channels of its own, and one that cannot is refused
    the dispatch -- by name, and before the command line exists, so no
    child is spawned under a boundary nobody could keep.  A run that
    quietly loses the write guard (or the provider, or the effort) is a
    run that looks like it worked.

    Args:
        harness: The adapter this dispatch runs against.

    Raises:
        HarnessConfigError: This backend has no channel for one of the
            capabilities the settings payload carries.
    """
    if _takes_settings_file(harness):
        return

    channels = _settings_free_channels(harness)
    missing = [
        capability
        for capability in _SETTINGS_CAPABILITIES
        if capability not in channels
    ]
    if not missing:
        return

    error = HarnessConfigError(
        f"reason=capability_missing: the {_harness_name(harness)!r} backend "
        f"takes no settings file and has no channel of its own for "
        f"{', '.join(missing)}. The settings payload is what carries the "
        f"write guard, the provider and the effort to a child, so a run "
        f"here would have none of them. The dispatch is refused before a "
        f"command line exists, so no child is spawned."
    )
    # The payload the refusals in this layer carry: the reason the
    # dispatch was refused, and the capability that is missing.  The
    # message says both in words as well, so a reader that only has the
    # text still sees them.
    error.reason = "capability_missing"
    error.capability = missing[0] if len(missing) == 1 else tuple(missing)
    raise error


#: The channels a post-tool-use accounting can travel on.
#:
#: The contract owns this vocabulary: the names below are the
#: contract's own, not a copy of them.  A copy is a second rule, and a
#: second rule is one that can disagree with the first -- the copy this
#: module used to carry did not know the ``plugin`` channel, so a
#: declaration the contract accepted was refused here, and the refusal
#: named a channel the backend had never declared.
HOOK_CHANNELS = contract.HOOK_CHANNELS

#: The channels that carry a row to the ledger.  The ``native`` channel
#: is the backend's own hook writing it; the ``plugin`` channel is the
#: hook inside a plugin package the CLI loads; the
#: ``stream_equivalent`` channel is this dispatch writing it from the
#: usage the run's canonical result event carries.  The channel that is
#: not in here carries nothing, and a run whose cost travels on it
#: cannot be accounted for.
HOOK_CHANNELS_WITH_A_ROW = contract.HOOK_CHANNELS_WITH_A_ROW

#: The channel this dispatch writes the ledger row from itself.
HOOK_CHANNEL_STREAM_EQUIVALENT = contract.HOOK_CHANNEL_STREAM_EQUIVALENT

#: The channel a backend that has no hook of its own declares.
HOOK_CHANNEL_UNAVAILABLE = contract.HOOK_CHANNEL_UNAVAILABLE

#: The name of the capability that says which channel a backend's
#: post-tool-use accounting travels on.
POST_TOOL_USE_CAPABILITY = contract.POST_TOOL_USE_CAPABILITY


def _post_tool_use_channel(harness: Harness) -> str:
    """Which channel this backend's post-tool-use accounting travels on.

    A sub-agent run's cost is written down by somebody: either by the
    backend's own hook, which runs after every tool call, or by this
    dispatch, which writes the row from the usage the run's canonical
    result event carries.  Which of the two it is is the backend's own
    declaration, and not this module's guess.

    The declaration is read from the adapter's capability set -- the
    same set a reader asks when it wants to know what the backend can
    do -- so the answer the dispatch acts on and the answer the
    capability set advertises are one answer and not two.  A backend
    that declares no channel has none: there is no table of backends
    here to fall back on, because such a table would be a second rule,
    and a second rule is one that can disagree with the first.

    The declaration is read as it was made.  A channel the contract
    does not know is still the channel the backend declared, and
    replacing it with another one is a misreport: the reader would then
    believe the backend said something it did not say.

    Args:
        harness: The adapter this dispatch runs against.

    Returns:
        The channel this backend's accounting travels on.
    """
    declared = contract.post_tool_use_channel(harness.capabilities())
    if declared is not None:
        return declared
    return HOOK_CHANNEL_UNAVAILABLE


def _check_post_tool_use_channel(
    harness: Harness, *, is_sub_agent: bool
) -> None:
    """Whether a sub-agent run's cost has a channel to be written down by.

    The question is asked in one place -- the contract's, next to the
    gate that asks the same question about the other hook channel --
    and this asks it there.  A dispatch that kept an answer of its own
    would be a second rule, and the two could disagree about the same
    declaration: which is how a declaration the contract accepts ends
    up refused here, with the refusal naming a channel the backend
    never declared.

    Args:
        harness: The adapter this dispatch runs against.
        is_sub_agent: Whether this dispatch is a sub-agent run.

    Raises:
        HarnessConfigError: This backend has no channel for the
            post-tool-use accounting.
    """
    contract.assert_post_tool_use_channel(
        harness.capabilities(),
        backend=_harness_name(harness),
        is_sub_agent=is_sub_agent,
    )


def _subagent_usage_refusal(detail: str) -> SubagentUsageError:
    """The refusal a sub-agent run that cannot be accounted for gets.

    The run happened, so its cost is real, and a row nobody writes is a
    cost nobody can reconcile against the proxy's own ledger later.
    The refusal names the reason and the capability rather than leaving
    the ledger short by one row in silence.

    Args:
        detail: What was missing, in words.

    Returns:
        The error to raise, carrying the reason and the capability.
    """
    error = SubagentUsageError(
        f"reason=capability_missing: {detail}. The capability that is "
        f"missing is {POST_TOOL_USE_CAPABILITY}."
    )
    error.reason = "capability_missing"
    error.capability = POST_TOOL_USE_CAPABILITY
    return error


def _harness_advisor(harness: Harness, advisor: Optional[str]) -> Optional[str]:
    """The advisor this run should consult, when the backend has one.

    A backend that has no advisor is told nothing: the request carries
    no advisor at all, so no flag appears on a command line that could
    not honour it.  A backend that has one is told which model to
    consult -- the default when the caller named none -- so that the
    decision is on the record rather than left to the CLI.

    The import is deferred on purpose, for the reason given in
    ``_takes_settings_file`` above.

    Args:
        harness: The adapter this dispatch runs against.
        advisor: The advisor the caller named, or ``None``.

    Returns:
        The advisor to consult, or ``None`` when this backend has none.

    Raises:
        HarnessConfigError: The advisor is one this backend does not
            know.  The refusal happens before the command line exists,
            so nothing is spawned under a setting nobody asked for.
    """
    from harness.mcode import McodeHarness, resolve_advisor

    if not isinstance(harness, McodeHarness):
        return None
    return resolve_advisor(advisor)


def _harness_effort(
    harness: Harness,
    scene: Optional[str],
    model: Optional[str],
) -> Optional[str]:
    """The reasoning effort this run should use, when the backend takes one.

    The answer comes out of the routing configuration, read through the
    very same lookup the claude side uses -- a scene maps onto a tier,
    and a tier pins an effort for a provider.  So a pin means the same
    thing on both backends, and the two sides speak the same
    vocabulary.

    The provider asked about is the one this run is on: the provider
    half of the model the run was asked to use.  A run with no model
    names no provider, and a provider nobody configured pins no
    effort.

    A configuration that cannot be read pins no effort: a broken table
    must not crash a dispatch, and an effort nobody pinned is not a
    reason to run with one somebody else pinned.

    Args:
        harness: The adapter this dispatch runs against.
        scene: The scene this run belongs to.
        model: The model this run was asked to use.

    Returns:
        The effort to run with, or ``None`` when there is none.
    """
    from harness.mcode import McodeHarness

    if not isinstance(harness, McodeHarness):
        return None
    if not scene or not model:
        return None
    provider = model.split("/", 1)[0].strip()
    if not provider:
        return None
    try:
        import provider_routing

        overrides = (
            provider_routing.resolve_provider_overrides(scene, provider) or {}
        )
    except Exception:
        return None
    effort = overrides.get("effort")
    if not isinstance(effort, str) or not effort.strip():
        return None
    return effort.strip()


def _mcode_quota_failure(
    harness: Harness,
    payload: Any,
    status: str,
) -> Optional["McodeQuotaFailure"]:
    """The capacity failure a MiniMax run ended with, when it ended with one.

    A MiniMax account that ran out is **not** a claude provider that is
    busy. The claude answer is a wait, measured in minutes, on a
    provider that was never involved; the answer here is another
    account. The refusal is therefore read out of the MiniMax
    envelope, classified by the MiniMax adapter's own vocabulary, and
    raised as the adapter's own failure -- never as the claude
    ``ApiError`` that the provider-fallback path catches and waits on.

    A refusal that is not about capacity is not a failure of this kind:
    it stays an ordinary error and travels on as itself.

    Args:
        harness: The adapter this dispatch runs against.
        payload: The canonical payload of the run's result event.
        status: The status the run reported, when it reported one.

    Returns:
        The failure, or ``None`` when this is not a MiniMax run or the
        refusal is not about capacity.
    """
    # The import is deferred on purpose, for the reason given in
    # ``_takes_settings_file`` above.
    from harness.mcode import (
        McodeHarness,
        classify_mcode_quota_failure,
        mcode_failure_text,
    )

    if not isinstance(harness, McodeHarness):
        return None

    text = mcode_failure_text(payload)
    if not text:
        return None

    return classify_mcode_quota_failure(text, status, profile=harness.profile)


def _rotate_mcode_account(
    harness: Harness,
    failure: "McodeQuotaFailure",
) -> str:
    """Move the MiniMax backend onto the next account.

    The accounts are the ones this machine has -- the profile tool
    enumerates them -- and the order they may be used in is the
    provider-to-account mapping, which is where the run's own account
    came from. The rotation itself is recorded by the adapter, so
    "which account ran this" is answerable after the fact.

    A machine that cannot enumerate its accounts has no account to
    rotate onto, and that is an explicit failure rather than a wait:
    there is nothing to wait for, and the wait would be on the wrong
    thing.

    Args:
        harness: The adapter this dispatch runs against.
        failure: The refusal that asked for the rotation.

    Returns:
        The name of the account the backend now runs on.

    Raises:
        McodeProfileExhausted: There is no account left to rotate
            onto.
    """
    from harness.mcode import (
        McodeHarness,
        McodeProfileExhausted,
        rotate_mcode_profile,
    )
    from mcode_profiles import list_profiles, load_startup_mapping

    if not isinstance(harness, McodeHarness):
        raise McodeProfileExhausted(current=failure.profile)

    try:
        profiles = list_profiles()
        mapping = load_startup_mapping(profiles)
    except HarnessConfigError as exc:
        raise McodeProfileExhausted(current=failure.profile) from exc

    rotated = rotate_mcode_profile(
        harness.profile,
        profiles,
        mapping,
        reason=failure.kind,
    )
    harness.use_profile(rotated)
    return rotated.name


def _rotate_mcode_account_and_record(
    harness: Harness,
    failure: "McodeQuotaFailure",
    *,
    audit_logger: Optional[Any] = None,
    attempt: int = 1,
    max_retries: Optional[int] = None,
    backoff_sec: float = 0.0,
) -> str:
    """Move the dispatch onto the next MiniMax account and record it.

    Two paths meet a MiniMax refusal: the direct dispatch and the
    resume path. Both answer it the same way -- move onto another
    account -- and both have to say WHICH account they moved to,
    because that is the answer to "which account ran this". The
    rotation and its audit event therefore live HERE, and both paths
    call this function, so the audit trail cannot grow a second copy
    of the same event that drifts from the first.

    Args:
        harness: The adapter this dispatch runs against.
        failure: The refusal that asked for the rotation.
        audit_logger: The execution logger that records the rotation,
            or ``None`` when the run has no ledger to write to.
        attempt: Which rotation of the refusal chain this is.
        max_retries: The bound of the rotation policy, when the caller
            has one.
        backoff_sec: How long the caller waits before it runs on the
            next account.

    Returns:
        The name of the account the dispatch now runs on.

    Raises:
        McodeProfileExhausted: There is no account left to rotate
            onto. That is the final answer, and it names the account
            that is missing.
    """
    rotated = _rotate_mcode_account(harness, failure)
    logger.warning(
        "[MCODE ACCOUNT ROTATION] account=%s -> %s reason=%s — "
        "retrying on the next account in %.0fs",
        failure.profile,
        rotated,
        failure.kind,
        backoff_sec,
    )
    if audit_logger is not None:
        audit_logger.warning(
            "coding_mcode_account_rotation",
            f"[mcode] account {failure.profile} refused "
            f"({failure.kind}); rotating to {rotated} and "
            f"retrying",
            data={
                "from_profile": failure.profile,
                "to_profile": rotated,
                "reason": failure.kind,
                "attempt": attempt,
                "max_retries": max_retries,
                "backoff_sec": backoff_sec,
            },
        )
    return rotated


def _session_run_must_stream(harness: Harness) -> bool:
    """Whether a run that continues a conversation must produce the stream.

    What a run has to produce is a fact about the call, and the call
    comes in two kinds:

    * a **one-shot query** — one question, one answer. The terminal
      envelope *is* that answer, on every backend, and the dispatch
      above has always read it from there. A promise such a run cannot
      keep would turn every one-shot call into a failure.
    * a **session-style run** — the call continues a conversation. On
      the MiniMax Code backend the work of a continued conversation
      travels in the event stream: the items the agent completed are
      the conversation's turns, and a run that ends with only its
      terminal envelope has thrown that work away. The architecture's
      decision point 3 says such a run is a ``stream_events``
      capability failure — refused explicitly, never answered with a
      summary. The promise is therefore made for that backend, and
      :meth:`harness.runner.Runner.run` enforces it.

    The question belongs to the adapter, and the contract carries no
    capability for it yet, so it is asked of the adapter's *type*: a
    check that names no backend, compares no backend name and reads no
    environment variable — the same shape as
    :func:`_takes_settings_file`. When the contract grows a
    ``session_stream`` capability, this becomes a capability read and
    the import below goes away with it.

    Args:
        harness: The adapter this dispatch runs against.

    Returns:
        Whether a run that continues a conversation under this adapter
        has to produce the stream.
    """
    # The import is deferred on purpose, for the reason given in
    # ``_takes_settings_file`` above.
    from harness.mcode import McodeHarness

    return isinstance(harness, McodeHarness)


def _utc_timestamp() -> str:
    """The current UTC time, in the format the sub-agent ledger stores.

    ``%Y-%m-%dT%H:%M:%SZ`` is the format
    ``coding_tool_hooks/post_tool_use.sh`` writes, so a row written
    here and a row written by that hook are read the same way.

    Returns:
        The timestamp, in UTC.
    """
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _check_tool_whitelist(
    harness: Harness, allowed_tools: Optional[Iterable[str]]
) -> None:
    """Whether this dispatch may narrow the tools the run may use.

    Narrowing the tool set is a request the command line may or may
    not be able to carry.  One backend has a flag that says it and the
    other has none: there, a restriction cannot be expressed on the
    command line at all, so the honest answer is to refuse the
    dispatch rather than run it unrestricted.

    The refusal names the backend, the capability that answers the
    question, and the restriction that could not be honoured, so the
    caller can see *why* the dispatch did not run instead of guessing.

    The check happens above the provider walk, on purpose: a refusal
    raised after the walk would leave the provider slot it took
    unreleased.

    Args:
        harness: The adapter this dispatch runs against.
        allowed_tools: The tools the dispatch may use. Empty means the
            dispatch asks for no restriction, which every backend can
            honour.

    Raises:
        HarnessConfigError: The backend cannot restrict the tool set.
    """
    tools = list(allowed_tools or ())
    if not tools:
        return

    capabilities = harness.capabilities()
    if capabilities.tool_whitelist:
        return

    raise HarnessConfigError(
        f"the {_harness_name(harness)!r} backend cannot restrict the "
        f"tools a dispatch may use: its capabilities() report "
        f"tool_whitelist=False, so the restriction "
        f"allowed_tools={tools!r} cannot be honoured; refusing to run "
        f"the dispatch unrestricted"
    )


def _check_context_ceiling(
    harness: Harness, prompt: Optional[str], system_instruction: Optional[str]
) -> Optional[int]:
    """Whether this dispatch fits in the backend's context window.

    A backend that declares a window has one for a reason: a request
    that is longer than the window cannot be answered in full.  What
    happens then differs between backends -- one compacts the
    conversation and carries on, the other fails the run -- so the
    ceiling is asked for rather than assumed, and the answer is the
    backend's own.

    The check sits above the provider walk, on purpose, for the same
    reason the tool whitelist check does: a refusal raised after the
    walk would leave the provider slot it took unreleased.

    A backend that declares no ceiling is not asked about one: there
    is no window to measure against, and a guess would be worse than
    no answer.

    Args:
        harness: The adapter this dispatch runs against.
        prompt: The prompt the run will be given.
        system_instruction: The text appended to the system prompt.

    Returns:
        The estimate in tokens, or ``None`` when the backend declares
        no ceiling.

    Raises:
        HarnessConfigError: The request does not fit the window.
    """
    ceiling_getter = getattr(harness, "context_ceiling", None)
    if ceiling_getter is None:
        return None
    ceiling = ceiling_getter()
    if ceiling is None:
        return None
    return check_context_ceiling(ceiling, prompt, system_instruction)


# ---------------------------------------------------------------------------
# The activity heartbeat (2026-12-15)
# ---------------------------------------------------------------------------
# The dispatch watches one thing: whether the child is still doing
# something.  What that thing is called differs between the backends —
# one agent writes a hook activity log, the other writes its own event
# stream — so the heartbeat is defined as the *observable behaviour*
# rather than as a file, and the source that produced the last sign of
# life is carried in the execution log.
#
# Two rules make that definition safe:
#
#   * a run that produced no evidence at all is reported as
#     ``evidence_missing`` — never as a run that is doing fine;
#   * a missing source never buys the run more time.  The silence is
#     counted from the run's start when no sign ever arrived, so the
#     watchdog judges a silent run stuck exactly as it judges a run
#     whose log went quiet.
#
# The tracker itself lives in the harness layer (``harness.runner``),
# which knows no backend; this module supplies the two observations a
# dispatch can make — the child's stream, and the activity log the
# child's hooks write.


def log_heartbeat_source(
    logger,
    report: Optional[Dict[str, Any]],
    *,
    task_id: Optional[str] = None,
    event: str = HEARTBEAT_LOG_EVENT,
) -> bool:
    """Write a run's heartbeat into the execution log.

    The annotation says which source the run's liveness was measured
    against, so that a reader of a stuck run can tell whether the
    watchdog had evidence to work with.  A run with no report at all is
    written as missing evidence rather than skipped: the absence of a
    source is a fact, and a fact that is only ever implicit is a fact
    nobody can act on.

    Nothing here may cost a dispatch.  A run without an execution log
    has nowhere to write, and a logger that raises while writing costs
    the record and nothing else.

    Args:
        logger: The execution log, or ``None`` when there is none.
        report: The run's heartbeat report.
        task_id: The task the run belonged to, when it belonged to one.
        event: The event name to write it under.

    Returns:
        Whether the record was written.
    """
    if logger is None:
        return False
    data: Dict[str, Any] = dict(report) if report else {
        "heartbeat_source": HEARTBEAT_EVIDENCE_MISSING,
        "heartbeat_state": HEARTBEAT_STATE_UNKNOWN,
        "heartbeat_silent_sec": None,
    }
    message = (
        f"Heartbeat: source={data.get('heartbeat_source')} "
        f"state={data.get('heartbeat_state')} "
        f"silent={data.get('heartbeat_silent_sec')}s"
    )
    try:
        logger.info(event, message, task_id=task_id, data=data)
    except Exception:  # noqa: BLE001 — a bad logger is not a bad dispatch
        return False
    return True


# ---------------------------------------------------------------------------
# The dispatch's watch on the child (2026-10-23)
# ---------------------------------------------------------------------------
# The dispatch used to read the child's stream itself, in a loop that
# also decided what a line meant, stamped a clock on it, forwarded the
# tool activity to the main log and stopped at the end of the turn.
# Reading the stream is the runner's job now, so the loop moved down
# there -- and the three things the loop did *besides* reading had to
# come back up, because a dispatch that cannot see its own child is a
# dispatch that cannot be stopped, timed or diagnosed.
#
# The two classes below are that: a stream that is watched while it is
# read, and a runner that watches it.


class _WatchedStream:
    """The child's standard output, watched while it is read.

    The runner reads the child's stream through this object instead of
    the pipe itself. Three things happen per line, and all three used
    to happen in the read loop this class stands in for:

    * **The clock is stamped.** The two watchers measure *silence*,
      and silence is only knowable if something notices every line.
    * **The activity is forwarded.** A sub-agent that spends half an
      hour in ``pytest`` says so on its stream; forwarding it to the
      main log is what makes the wait legible. Without it a 30-minute
      run is invisible until the dispatch returns.
    * **The line is handed on unchanged.** The adapter above this
      class decides what a line meant; this class only watches.

    The line is parsed twice — once here, for the log, and once by the
    adapter, for the run's events. That is the price of the split: the
    runner's parser is the adapter's business and returns the whole
    stream at once, so a line-by-line answer is not available from it.
    A line that cannot be parsed is not an error here: the adapter
    reports it as an event of its own, and this class stays quiet.
    """

    def __init__(self, stream: Any, owner: "_DispatchRunner") -> None:
        """Wrap a stream.

        Args:
            stream: The child's standard output.
            owner: The runner that watches the stream.
        """
        self._stream = stream
        self._owner = owner
        self._iterator: Optional[Any] = None

    def __iter__(self) -> "_WatchedStream":
        return self

    def __next__(self) -> str:
        if self._iterator is None:
            # The pipe is asked for its iterator on the first line, not
            # in the constructor: the read loop this class stands in for
            # asked the pipe for it at the start of the loop, so a pipe
            # that refuses to be iterated -- a stand-in in a test, for
            # instance -- fails where it failed before.
            self._iterator = iter(self._stream)
        raw = next(self._iterator)
        self._owner.note_line(raw)
        return raw

    def close(self) -> None:
        """Close the pipe underneath.

        The runner closes every pipe of the child once it has been
        reaped. A stream that has no ``close`` of its own -- a stand-in
        in a test, for instance -- is simply left alone: closing it is
        tidiness, and tidiness is not worth an exception.
        """
        close = getattr(self._stream, "close", None)
        if close is None:
            return
        try:
            close()
        except Exception:  # pragma: no cover - already closed
            pass


class _DispatchRunner(Runner):
    """The runner, with one dispatch's watch on the child.

    What this adds to the runner
    ============================

    The runner spawns a harness, reads its stream and reaps it. A
    dispatch needs three more things from that window, and all three
    are about *this* run rather than about harnesses in general:

    * **the child itself**, so that ``/stop`` can reach it while it is
      in flight;
    * **the two watchers** that measure silence -- the idle watcher
      closes the stream, the total watcher kills the group -- and the
      clock they share;
    * **the reap**, which has to happen before the credential on disk
      is replaced.

    The runner's own read step is where the child is visible, so this
    subclass overrides that step and does the watching around it. The
    rest of the runner -- the sandbox decision, the environment merge,
    the spawn, the summary -- is inherited unchanged.

    Why the watchers live here
    =========================

    They measure the child's silence, and the child's silence is only
    knowable while its stream is being read. The read happens in the
    runner, so the watchers have to be there too: a watcher in the
    dispatch could only look at a clock, and would have to guess
    whether the last line arrived before or after the child was
    spawned.

    The clock is stamped twice, in this order: ``last_line_time``
    first (the idle watcher needs it early) and ``total_started_at``
    second. The order is not cosmetic -- see the note in
    :meth:`_collect_events`.
    """

    def __init__(
        self,
        tool: "ClaudeCodingTool",
        harness: Harness,
        idle_sec: int,
        total_sec: int,
        plan_id: Optional[str],
        scene: Optional[str] = None,
        activity_log_path: Optional[str] = None,
    ) -> None:
        """Prepare the watch.

        Args:
            tool: The tool the dispatch belongs to. It owns the
                process handle, the activity log and the shutdown.
            harness: The adapter whose parser reads the stream.
            idle_sec: Seconds of silence before the stream is closed.
            total_sec: Seconds of silence before the child is killed.
            plan_id: The plan this dispatch belongs to, if any.
            scene: The scene this dispatch belongs to. It decides
                whether the 429 stream breaker is armed for it.
            activity_log_path: The hook activity log the child's own
                hooks write to, if this dispatch has one.  A dispatch
                whose agent has no hooks has no such file, and that is
                not an error: the child's stream is the equivalent
                source of the heartbeat.
        """
        super().__init__()
        self.tool = tool
        self.harness = harness
        self.idle_sec = idle_sec
        self.total_sec = total_sec
        self.plan_id = plan_id
        #: The run's activity heartbeat.  It counts the silence of the
        #: run as a whole -- the child's stream and the activity log
        #: the child's hooks write -- and it names the source the last
        #: sign of life came from.  The threshold is the total watcher's
        #: cap: past it, the run is stuck.
        self.heartbeat = ActivityHeartbeat(threshold_sec=float(total_sec))
        #: The hook activity log this dispatch's child writes to, when
        #: it has one.
        self._activity_log_path = activity_log_path
        #: What the activity log looked like the last time it was
        #: read: its modification time and its size, so that an
        #: append is a new sign of life and a file that merely exists
        #: is not.
        self._activity_log_signature: Optional[Tuple[int, int]] = None
        #: The shared silence clock. A list because the two watchers
        #: and the reader all share it, exactly as they did when they
        #: were closures over one list.
        self.last_line_time: List[float] = [0.0]
        #: When the total watcher started. The silence it measures is
        #: counted from here, never from before it.
        self.total_started_at: List[float] = [0.0]
        #: Set by the idle watcher when it closed the stream.
        self.idle_fired = threading.Event()
        #: Set by the total watcher when it fired.
        self.total_fired = threading.Event()
        #: Whether the total watcher killed the child.
        self.total_triggered = False
        #: Why the read ended, when it ended badly.
        self.read_error: Optional[BaseException] = None
        #: The child, while it is in flight.
        self.process: Optional[Any] = None
        # ------------------------------------------------------------------
        # 2026-10-27 — the 429 stream-level stall breaker.
        #
        # The incident this is wired for: a sub-agent's stream emitted
        # ``api_error`` lines and nothing else for 38 minutes. The CLI
        # retries the 429 internally, so the child stayed alive and every
        # error line refreshed ``last_line_time`` — the exact quantity the
        # idle watchdog measures. The watchdog therefore never fired, and
        # the dispatch sat there for the better part of an hour.
        #
        # The breaker asks a different question from the watchdog's: not
        # "has it gone quiet?" but "has it been erroring for a long time
        # WITHOUT producing anything?". The state machine is the one from
        # the same change (see :class:`_StreamStallBreaker`): a streak of
        # consecutive ``api_error`` events that span a window, with a
        # production line (``assistant`` / ``user``) clearing both.
        #
        # The breaker is ARMED per scene. ``execution`` is the default
        # (the scene whose dispatch is a long unattended run, and the one
        # nobody is watching); the operator can name others through
        # ``PDT_429_BREAKER_SCENES``. A scene that is not armed still
        # REPORTS the stall — the observation is worth having anywhere —
        # but it is not broken, because a stall in a scene whose
        # dispatch somebody is watching is not the same emergency.
        #
        # It lives HERE, in the runner's watch, because that is where the
        # child's lines are seen while they are still being read: the
        # stream is the adapter's to parse, but the stall has to be
        # noticed mid-stream — a stall noticed after the run ended could
        # not break anything.
        # ------------------------------------------------------------------
        self._breaker = _StreamStallBreaker(
            window_sec=breaker_window_sec(),
            streak=breaker_streak(),
        )
        #: The scene this dispatch belongs to. Resolved the way ``query()``
        #: resolves it: a per-call scene wins over the instance's.
        self._breaker_scene = (
            scene if scene is not None else getattr(tool, "scene", None)
        )
        #: When the stream last produced something. The breaker's own
        #: window starts at the FIRST error of a streak; this one starts
        #: at the last production line, and it is what the report below
        #: calls "no output for N seconds".
        self._last_production_ts: List[float] = [time.monotonic()]
        #: Consecutive ``api_error`` events in this stream. Tracked here
        #: so the report can name the retry count without reaching into
        #: the breaker's private state; the rules are the breaker's own
        #: (an error counts, a production line clears, anything else is
        #: neither), so the two counts always agree.
        self._api_error_streak: List[int] = [0]

    # -- the watch ---------------------------------------------------------

    def note_line(self, raw: str) -> None:
        """One line of the child's output arrived.

        The clock is stamped, the line is remembered for the watchdog,
        and the activity it reports is forwarded to the main log.

        Args:
            raw: The line, as the child wrote it.
        """
        self.last_line_time[0] = time.monotonic()
        text = raw.strip()
        # 2026-12-15 — the child's own stream is a sign of life.  It is
        # the *equivalent* of the hook activity log for a run whose
        # agent has no hooks: the same fact, said the same way.  The
        # heartbeat counts both, so the watchdog measures the run's
        # silence rather than one backend's silence.
        self.heartbeat.observe_stream(at=self.last_line_time[0])
        # 2026-10-27 — feed the stream to the 429 stall breaker. This
        # has to happen for EVERY line and BEFORE the events below are
        # forwarded, because the breaker's decision is about the stream
        # as a whole, not about any one line's content.
        #
        # ``now`` is the moment the line was read (the clock is stamped
        # at the top of every line), so the breaker's window is measured
        # against the stream's own clock rather than a second, slightly
        # later reading of it.
        self._observe_stall(text, self.last_line_time[0])
        # Mirror to the tool, so the sub-agent watchdog can tell an
        # active sub-agent (still streaming tool calls / text) apart
        # from a wedged one (no stdout output for the threshold
        # window). The tool owns the mirror -- it is the tool the
        # watchdog reads -- so it records the line itself.
        self.tool._note_output_line(raw, self.last_line_time[0])

        if not text:
            return
        try:
            events = self.harness.parse_stream([text])
        except Exception:  # pragma: no cover - a parser that raises
            return
        for event in events:
            self._forward(event)

    def poll_activity_log(self) -> Optional[str]:
        """Read the hook activity log and record a sign of life if it grew.

        The log is the child's own account of the tool calls it made:
        every tool call leaves a line in it, and the line's timestamp is
        when the call happened.  A backend whose agent has no hooks
        never writes it, and then this returns ``None`` every time --
        that is not a failure, it is a run whose heartbeat comes from
        its stream instead.

        An *empty* log is not evidence either.  The file is created when
        the dispatch starts, so a file that exists but has nothing in
        it says only that the dispatch started.

        Returns:
            The source that was recorded, or ``None`` when the log did
            not move.
        """
        path = self._activity_log_path
        if not path:
            return None
        try:
            stat = os.stat(path)
        except OSError:
            # No such log: this run's agent has no hooks.  Its stream is
            # the heartbeat, and the watchdog still watches it.
            return None
        signature = (stat.st_mtime_ns, stat.st_size)
        if signature == self._activity_log_signature:
            return None
        self._activity_log_signature = signature
        if stat.st_size <= 0:
            # An empty log is the dispatch's own start, not activity.
            return None
        # The log is stamped in wall-clock time and the heartbeat counts
        # in monotonic time, so the age of the write is converted into
        # the tracker's clock: "now, less how long ago it was written".
        age = max(0.0, time.time() - stat.st_mtime)
        at = max(self.heartbeat.started_at, time.monotonic() - age)
        self.heartbeat.observe(HEARTBEAT_SOURCE_HOOK_ACTIVITY_LOG, at=at)
        return HEARTBEAT_SOURCE_HOOK_ACTIVITY_LOG

    def _observe_stall(self, text: str, now: float) -> None:
        """Feed one line of the child's output to the 429 stall breaker.

        The line is the raw one the child wrote, and it is read the way
        the old read loop read it: ``type`` and ``subtype`` decide
        whether the line is a production line (which clears the streak)
        or an ``api_error`` (which extends it).

        Args:
            text: The line, stripped.
            now: The moment it arrived.
        """
        if not text:
            return
        try:
            payload = json.loads(text)
        except (TypeError, ValueError):
            # A line that is not JSON is not an event; the adapter
            # reports it as one of its own and the breaker stays quiet.
            return
        if not isinstance(payload, dict):
            return
        event_type = str(payload.get("type") or "")
        event_subtype = str(payload.get("subtype") or "")
        if event_type in ("assistant", "user"):
            # A production line: the stream is alive, and everything the
            # breaker was counting is stale.
            self._last_production_ts[0] = now
            self._api_error_streak[0] = 0
        elif event_type == "system" and event_subtype == "api_error":
            self._api_error_streak[0] += 1
        if self._breaker.observe(event_type, event_subtype, now):
            self._break_stalled_stream(now)

    def _break_stalled_stream(self, now: float) -> None:
        """The stall condition is met — report it, and break the stream.

        The break is the graceful one: the child is shut down through
        :meth:`ClaudeCodingTool._graceful_shutdown` (stdin EOF, wait,
        SIGTERM the group, SIGKILL the group as a last resort) and never
        killed outright. A SIGKILL here would leave the child's own
        children running and the process group orphaned — the thing the
        graceful path exists to prevent.

        Both watchers are cancelled BEFORE the shutdown: the total
        watcher escalates to SIGKILL, and a SIGKILL racing our own
        shutdown would both violate the contract above and make the
        report describe a kill that the breaker did not ask for.

        Raises:
            ApiError: When the scene is armed. The message is
                :data:`STREAM_BREAKER_TEXT`, which classifies as an
                exhausted provider, so the caller parks this provider
                and moves on to the next one.
        """
        silent_sec = max(0.0, float(now) - float(self._last_production_ts[0]))
        armed = self._breaker_scene in breaker_scenes()
        data = {
            "scene": self._breaker_scene,
            "armed": armed,
            "retries": self._api_error_streak[0],
            "streak_required": self._breaker.streak_required,
            "window_sec": self._breaker.window_sec,
            "silent_sec": round(silent_sec, 3),
            "provider": getattr(self.tool, "current_call_provider", None),
        }
        message = (
            "Provider stream stalled: {retries} consecutive api_error "
            "event(s) and no output for {silent:.1f}s "
            "(window {window:.0f}s, scene {scene!r}, armed={armed})"
        ).format(
            retries=data["retries"],
            silent=silent_sec,
            window=self._breaker.window_sec,
            scene=self._breaker_scene,
            armed=armed,
        )
        # Two sinks on purpose: the structured logger is what the
        # plan's execution log reads, and the module logger is what
        # a console tail shows. Both carry the event name, so
        # "was this stall seen?" is one grep either way.
        if self.tool.logger:
            self.tool.logger.warning(
                "provider_429_stream_breaker_observed", message, data=data,
            )
        logger.warning(
            "[PROVIDER 429 STREAM BREAKER] provider_429_stream_breaker_observed %s",
            message,
        )
        if not armed:
            # This scene is not armed for the breaker. The stall is
            # reported and the stream keeps being read — the caller
            # may still get an answer out of it.
            return
        if self.tool.logger:
            self.tool.logger.error(
                "provider_429_stream_breaker_tripped",
                "Breaking the stalled provider stream: " + message,
                data=data,
            )
        logger.error(
            "[PROVIDER 429 STREAM BREAKER] provider_429_stream_breaker_tripped %s",
            message,
        )
        self.idle_fired.set()
        self.total_fired.set()
        if self.process is not None:
            self.tool._graceful_shutdown(self.process)
        raise ApiError(
            message=STREAM_BREAKER_TEXT,
            status="429",
            retry_after=None,
        )

    def _forward(self, event: Any) -> None:
        """Forward the activity one event reports to the main log.

        The events are the adapter's own, so what is read out of them
        is what the adapter understood them to mean: a tool the agent
        called, and the answer that tool gave.

        Args:
            event: One event of the child's stream.
        """
        payload = event.raw if isinstance(event.raw, dict) else {}
        message = payload.get("message")
        content = message.get("content") if isinstance(message, dict) else None
        if not isinstance(content, list):
            return
        for block in content:
            if not isinstance(block, dict):
                continue
            block_type = block.get("type")
            if block_type == "tool_use":
                self._log_tool_use(block)
            elif block_type == "tool_result":
                self._log_tool_result(block)

    def _log_tool_use(self, block: Dict[str, Any]) -> None:
        """Log the tool the agent is about to call.

        Args:
            block: The tool-use block of the event.
        """
        tool_name = block.get("name", "?")
        tool_input = block.get("input", {}) or {}
        # Compact form: tool name + first 200 chars of input JSON. We
        # deliberately omit full input to avoid logging sensitive data
        # (the input can contain arbitrary user-provided content in
        # some tools).
        try:
            input_summary = json.dumps(tool_input, ensure_ascii=False)[:200]
        except Exception:
            input_summary = "<unserialisable>"
        logger.info(
            "[CLAUDE STREAM] tool_use name=%s input=%s",
            tool_name,
            input_summary,
        )

    def _log_tool_result(self, block: Dict[str, Any]) -> None:
        """Log what a tool answered.

        Args:
            block: The tool-result block of the event.
        """
        tool_use_id = block.get("tool_use_id", "?")
        result_body = block.get("content", "")
        # ``content`` is either a string or a list of content blocks.
        # Normalise.
        if isinstance(result_body, list):
            result_body = "".join(
                b.get("text", "") if isinstance(b, dict) else str(b)
                for b in result_body
            )
        # Truncate to 300 chars -- pytest emits thousands of ``PASSED``
        # lines and we don't want each one in the main log.
        summary = str(result_body)[:300]
        logger.info(
            "[CLAUDE STREAM] tool_result tool_use_id=%s content=%r",
            tool_use_id,
            summary,
        )

    # -- the runner's read step --------------------------------------------

    def _after_spawn(self, process: Any) -> None:
        """Publish the child the moment it exists, and register it.

        The runner spawns the child and then feeds it; this hook is
        the one moment in between.  It is where the child becomes
        reachable:

        * the process handle is published, so ``/stop`` can reach it;
        * the dispatch is registered, so a cooperative stop can find it.

        The registration has to happen BEFORE the prompt is written, and
        that order is the contract: a child that is still waiting for
        its prompt is a child whose work can be taken back, and one
        that has already been fed has already begun work a stop would
        have to interrupt rather than prevent.

        The 2026-10-26 note still holds: the child leads its own
        process group, so the executor's own SIGTERM never reaches it.
        Registering the tool is what makes it reachable for a
        cooperative stop -- the executor's signal handler calls
        ``stop_all_live_dispatches``, which walks this registry and
        stops each registered child itself.

        Args:
            process: The child the runner just started.
        """
        self.process = process
        with self.tool._process_lock:
            self.tool._current_process = process
        register_live_dispatch(self.tool)

    def _after_run(self, process: Any) -> None:
        """The run is over: the tool no longer owns a live dispatch.

        The counterpart of :meth:`_after_spawn`.  The child is gone --
        or is about to be reaped by the runner -- so there is nothing
        left for a stop to find: leaving the tool registered would
        make the next stop try to stop a child that is already dead,
        and would count it as a process it stopped.

        It runs on the failure paths too, which is the whole point: a
        dispatch that died between the spawn and the read is still a
        dispatch that ended.

        Args:
            process: The child the run ended with.
        """
        unregister_live_dispatch(self.tool)

    def _collect_events(self, harness: Harness, process: Any) -> List[Any]:
        """Read the child's stream, watched.

        The runner's read step is where the child is watched: the
        dispatch is registered, the two watchers are started, and the
        child is reaped when the read is over.  (The child itself was
        published the moment it was spawned -- see
        :meth:`_after_spawn`.)

        The two clock stamps happen here, in this order, and both
        before any watcher thread starts:

        * ``last_line_time`` first -- the idle watcher needs it, and
          it is the clock every silence measurement is counted from;
        * ``total_started_at`` second -- the total watcher measures
          silence from *its own* start, so a child that was quiet
          before the watcher existed cannot be counted as quiet now.

        The order is not cosmetic. A stamp taken after a thread has
        started races with that thread's own first stamp, and a watcher
        whose baseline was taken from a stale clock fires
        immediately -- with an elapsed time that is impossible. Both
        stamps are taken here, before a single thread exists, so the
        race cannot happen.

        Args:
            harness: The adapter whose parser reads the stream.
            process: The child.

        Returns:
            The events of the run.
        """
        # 2026-10-22 — register the dispatch so ``/stop`` can find and
        # kill it. The handle is registered AFTER the spawn succeeded
        # (there is nothing to kill before that) and BEFORE the output
        # is read (the read is what blocks for minutes, and it is
        # exactly the window the operator's stop has to be able to
        # interrupt).
        #
        # Every failure here is swallowed: the registry is a watchdog
        # aid, and a dispatch that cannot be watched must still run.
        # The same is true of the unregister below.
        registry, handle = _register_dispatch(self.tool, self.plan_id)

        read_completed = False
        try:
            self.last_line_time = [time.monotonic()]
            self.total_started_at = [time.monotonic()]

            process.stdout = _WatchedStream(process.stdout, self)
            self._start_watchers(process)
            try:
                events = super()._collect_events(harness, process)
                read_completed = True
                return events
            except ValueError as exc:
                # A closed pipe surfaces as a ValueError. The read loop
                # this replaces caught it and turned it into a timeout
                # rather than letting it escape as a crash.
                self.read_error = exc
                read_completed = True
                return []
        finally:
            # Cancel BOTH watchers no matter how the read ended.
            # Otherwise the watcher thread stays alive for the life of
            # the process, holding a reference to a dead child and
            # eventually signalling a (possibly recycled) pid.
            self.idle_fired.set()
            self.total_fired.set()
            # Reap the child, then let the dispatch drop the
            # credential. The order is fixed by
            # ``utils.secret_files``: the guard hook reads the settings
            # file on every tool call, so the credential may only be
            # replaced once the child is gone.
            try:
                self.tool._graceful_shutdown(process)
            finally:
                # The handle is cleared only when the read ended
                # normally. An exception that escapes the read loop
                # (the 429 breaker's ``ApiError``, a hard timeout) leaves
                # it in place, exactly as it did when this module owned
                # the spawn: the handle is what a later ``cleanup()``
                # needs in order to reap the child, and clearing it here
                # would drop the last reference to a child nobody has
                # collected yet.
                if read_completed:
                    with self.tool._process_lock:
                        self.tool._current_process = None
                _unregister_dispatch(registry, self.plan_id, handle)
                # 2026-10-26 — same for the live-dispatch registry: the
                # child has just been reaped, so there is nothing left
                # for a stop to find. Leaving the tool registered would
                # make the next stop try to stop a child that is already
                # gone.
                unregister_live_dispatch(self.tool)

    # -- the watchers ------------------------------------------------------

    def _start_watchers(self, process: Any) -> None:
        """Start the two watchers that measure silence.

        Args:
            process: The child they watch.
        """
        if self.idle_sec > 0:
            threading.Thread(
                target=self._idle_timer, args=(process,), daemon=True
            ).start()
        if self.total_sec > 0:
            threading.Thread(
                target=self._total_timer, args=(process,), daemon=True
            ).start()

    def _idle_timer(self, process: Any) -> None:
        """Close the stream after ``idle_sec`` seconds of silence.

        2026-09-14 — this watcher stamps its own start and clamps the
        silence baseline to it. ``last_line_time`` is shared with the
        total watcher and is stamped before this thread exists, so any
        delay in between (a process freeze, a slow ``Thread.start()``,
        a clock discontinuity) used to make this watcher see more
        "silence" than had actually occurred. With ``idle_sec=1800``
        that read as "idle for the whole window" and closed stdout
        immediately, which the read loop then reported as an idle
        timeout.

        Args:
            process: The child to stop reading.
        """
        started_at = time.monotonic()
        while not self.idle_fired.is_set():
            baseline = max(self.last_line_time[0], started_at)
            elapsed = time.monotonic() - baseline
            remaining = self.idle_sec - elapsed
            if remaining <= 0:
                break
            self.idle_fired.wait(timeout=max(0.1, remaining))
        if not self.idle_fired.is_set():
            try:
                process.stdout.close()
            except Exception:
                pass

    def _watchdog_silence(self, started_at: float, now: Optional[float] = None) -> float:
        """How long the run has been silent, for the total watcher.

        The silence is measured from the last sign of life the run
        gave -- from its stream, or from the activity log its own
        hooks wrote -- and from the watcher's own start when the run
        has never said anything at all.

        That last part is the guard against the failure this watcher
        used to be able to fall into: a run whose activity log does
        not exist (because its agent has no hooks) is a run that has
        said nothing, and a run that has said nothing for longer than
        the cap is stuck.  A missing source never buys a run more time.

        Args:
            started_at: When the watcher started.
            now: The moment to measure at. Defaults to now.

        Returns:
            The seconds of silence.
        """
        moment = time.monotonic() if now is None else float(now)
        last = self.heartbeat.last_heartbeat_at
        baseline = last if last is not None else started_at
        return max(0.0, moment - max(baseline, started_at))

    def _report_stuck(self) -> None:
        """Say, in the execution log, that the run was judged stuck.

        The record names the source the verdict was based on, so that a
        reader of a killed run can tell whether the watchdog had
        evidence to work with.
        """
        logger_ = getattr(self.tool, "logger", None)
        if logger_ is None:
            return
        report = self.heartbeat.report()
        try:
            logger_.warning(
                HEARTBEAT_LOG_EVENT,
                f"Watchdog judged the run stuck: "
                f"source={report.get('heartbeat_source')} "
                f"silent={report.get('heartbeat_silent_sec')}s",
                data=report,
            )
        except Exception:  # noqa: BLE001 — a bad logger is not a bad run
            pass

    def _total_timer(self, process: Any) -> None:
        """Kill the child after ``total_sec`` seconds of silence.

        2026-09-08 plan — the legacy implementation waited a fixed
        ``total_sec`` regardless of subprocess activity. That hard
        wall-clock cap was the right call for "wedged provider emits
        thinking-deltas forever", but it broke legitimate long-running
        subprocesses (e.g. ``pytest backend/tests/`` with 1,482 tests
        -- runs 30+ min, well past the 15-min default cap).

        New behaviour: the timer fires only when there's been NO
        stdout for ``total_sec`` seconds. Every line the reader pulls
        from the stream updates ``last_line_time``, which the timer
        consults. Effect:

          * Active subprocess (pytest emitting progress): the idle
            window never elapses -> timer never fires.
          * Hung subprocess (no output for 15 min): timer fires
            exactly like the legacy hard cap.
          * Wedged provider that emits only thinking-deltas (text
            events without tool calls): each text event also resets
            the timer.

        The cap value itself (``total_sec``) is unchanged -- 15 min by
        default. It is a hard bound, not a per-task tuning knob.

        2026-09-14 (bogus-HardTimeout fix) — the watcher's own start
        is stamped as the first statement of its body, and the silence
        baseline is clamped to it: the watcher may only account for
        silence that began while it was already running.

        2026-12-15 — the silence is now the *run's* silence, not one
        file's: the heartbeat counts the child's stream and the hook
        activity log together, and the hook log is read here, once per
        wake-up.  A run whose agent has no hooks therefore has a
        heartbeat all the same (its stream), and a run whose hooks have
        gone quiet is judged exactly as before.

        Args:
            process: The child to kill.
        """
        started_at = time.monotonic()
        try:
            while not self.total_fired.is_set():
                # The hook activity log is a sign of life that does not
                # arrive on stdout, so it is read here rather than in
                # the reader.
                self.poll_activity_log()
                time_since_progress = self._watchdog_silence(started_at)
                if time_since_progress > self.total_sec:
                    # No progress for the full cap -> fire.
                    break
                # Otherwise wait until the cap would elapse *from the
                # last progress point*, then re-check.
                remaining = self.total_sec - time_since_progress
                # Cap each wake-up at 1s so we react quickly to
                # ``total_fired.set()`` from the read loop on clean EOF.
                self.total_fired.wait(timeout=min(remaining, 1.0))
        except Exception:
            return
        # The loop also exits when ``total_fired`` is set by the reader
        # (clean EOF, the idle watcher closing stdout, an escaped
        # error). Without this guard the watcher flagged every such
        # exit as "the cap fired", and a subprocess that died before
        # producing any text was reported as a bogus
        # ``HardTimeoutError``.
        if self.total_fired.is_set():
            return
        # The cap was exceeded. Two-step unblock:
        # 1. Force-kill the entire process group so the subprocess
        #    stops writing to the pipe. Without this, an actively
        #    streaming LLM would keep filling the kernel pipe buffer
        #    and the reader would block on read() of buffered data for
        #    the full buffer-drain window (~seconds).
        # 2. Close stdout from the parent's side so the reader sees
        #    the closed pipe immediately after draining whatever's left
        #    in the buffer.
        # We deliberately do NOT use ``_graceful_shutdown`` here
        # because it calls ``process.wait(timeout=120)`` which would
        # block the watcher thread for up to 120s. The watcher is only
        # useful if it returns quickly so the reader can detect the
        # closed pipe and raise TimeoutError.
        self.total_triggered = True
        # 2026-12-15 — the verdict, and the evidence it was based on.
        self._report_stuck()
        try:
            kill_process_group(process, sig=signal.SIGKILL)
        except Exception:
            # Fallback to direct kill if group kill fails
            try:
                process.kill()
            except Exception:
                pass
        try:
            process.stdout.close()
        except Exception:
            pass


# ---------------------------------------------------------------------------
# Dispatch registration + cancellation (2026-10-22)
# ---------------------------------------------------------------------------
# A ``claude`` dispatch is a subprocess, and a subprocess is only
# interruptible if somebody can find it. Until now the *verification
# judgment / repair-task generation* call was the one LLM call with no
# way in: the VP sub-agents register themselves in
# ``sub_agent_registry`` (so ``/stop`` can SIGTERM them), and the repair
# generation call — which happens in the server process, in the
# auto-loop thread, after the round has already produced its report —
# registered nothing. So an operator who pressed ``/stop`` during the
# repair call watched the call keep running to completion.
#
# Two things make it interruptible:
#
#   1. the dispatch registers its handle, so ``/stop``'s existing kill
#      path (``_cleanup_dead_verification_processes`` →
#      ``_kill_sub_agent_process``) can reach ``tool._current_process``
#      and take the subprocess down;
#   2. the dispatch notices that it was cancelled and says so, with a
#      type of its own (:class:`verification_cancel.VerificationCancelled`),
#      so that "the operator stopped this" is never recorded as "this
#      failed".
#
# Both are opt-in per plan: a dispatch with no plan attached behaves
# exactly as it did before, byte for byte.

#: Monotonic counter behind the registry's ``vp_id``. See
#: :func:`_register_dispatch` for why the id has to be unique per
#: dispatch rather than fixed.
_DISPATCH_SEQ = itertools.count(1)


def _dispatch_plan_id() -> Optional[str]:
    """The plan this dispatch belongs to, or ``None``.

    ``usage_registry.current_plan_id()`` reads the ``PDT_PLAN_ID``
    environment variable as its fallback and a per-thread context
    variable first. Both are the same question — "which plan is this
    call for?" — and the environment variable alone is not enough:
    ``PDT_PLAN_ID`` is set on the *executor* subprocess
    (``routes/execution.py``), while the verification and repair calls
    run inside the server process, where the plan arrives on the
    context variable that ``plan_usage_context`` binds for the
    verification worker and the auto-loop thread. Gating on the
    environment variable alone would therefore have registered nothing
    at all in the process that actually makes these calls — a change
    that is green and does nothing. The context variable is what the
    environment variable is a fallback for, so asking the registry
    helper keeps the two from drifting.

    ``None`` means "not a plan dispatch" — every non-plan scenario
    keeps its current behaviour exactly.
    """
    try:
        return current_plan_id()
    except Exception:  # noqa: BLE001 — attribution must never break a call
        return None


def _dispatch_cancelled(plan_id: Optional[str]) -> bool:
    """True when the operator has cancelled ``plan_id``'s round."""
    if not plan_id:
        return False
    try:
        import verification_cancel
        return bool(verification_cancel.is_cancelled(plan_id))
    except Exception:  # noqa: BLE001 — a missing flag is not a cancellation
        return False


def _cancellation_message(plan_id: str, what: str) -> str:
    """The wording a cancellation of a plan dispatch carries.

    One place, so that "the operator stopped this" reads the same way
    whether the round was already stopped when the dispatch started, or
    the dispatch could not register itself and therefore refuses to run.
    """
    return f"verification cancelled for plan {plan_id!r} while {what}"


def _raise_if_cancelled(plan_id: Optional[str], what: str) -> None:
    """Raise :class:`VerificationCancelled` when the round was stopped.

    The flag itself is read through :func:`_dispatch_cancelled`, which
    imports ``verification_cancel`` lazily — the module is stdlib-only,
    but a dispatch that has no plan never needs it.
    """
    if not plan_id or not _dispatch_cancelled(plan_id):
        return
    raise VerificationCancelled(plan_id, _cancellation_message(plan_id, what))


def _assert_spawn_allowed(plan_id: Optional[str], what: str) -> None:
    """Refuse to spawn a process for a plan that is being stopped.

    2026-11-20. The cancellation flag was read at three call sites,
    and the one that mattered most — the dispatch registration — was
    read *after* ``subprocess.Popen`` had already created the child.
    There is nothing to kill before the child exists, so that check
    could only ever refuse a dispatch whose process was already
    running: the gate was open at exactly the moment it could have
    been closed, and a process the operator had asked to stop kept
    running.

    So the gate is closed **before** the spawn.  A dispatch for a plan
    that is stopping raises
    :class:`verification_cancel.VerificationCancelled` and **no
    process is created at all** — there is nothing to reap, nothing to
    watch, and nothing left over for a later stop to count.

    Two independent facts can say "this plan is stopping", and this
    gate reads both:

    * ``stop_state.is_stopping(plan_id)`` — the plan-level record.  It
      names the plan, so a stop of one plan never reaches sideways
      into another plan's work;
    * ``verification_cancel.is_cancelled(plan_id)`` — the round-level
      cancel flag, which is what the dispatch path already consulted.

    An unreadable registry is not a stop: both predicates are
    documented never to raise, and a flag that cannot be read must not
    turn every dispatch into a refusal (the same rule
    :func:`_dispatch_cancelled` already follows).

    A dispatch with **no plan** attached is not gated at all.  There
    is no plan to stop, and the CLI without a plan — plus the unit
    tests and the vendor tools — must keep working exactly as before.
    """
    if not plan_id:
        return

    try:
        stopping = bool(stop_state.is_stopping(plan_id))
    except Exception:  # noqa: BLE001 — an unreadable registry is not a stop
        stopping = False

    if not stopping and not _dispatch_cancelled(plan_id):
        return

    # The audit line: which plan was refused, and what it was refused
    # for.  A refusal that leaves no trace is indistinguishable from a
    # dispatch that never happened.
    logger.warning(
        "[spawn_gate] rejected plan=%s what=%s", plan_id, what,
    )
    raise VerificationCancelled(plan_id, _cancellation_message(plan_id, what))


def _register_dispatch(scoped_tool, plan_id: Optional[str]):
    """Register ``scoped_tool``'s in-flight subprocess under ``plan_id``.

    Returns ``(registry, handle)`` — ``(None, None)`` when there is
    nothing to register (no plan, or another owner already holds this
    tool's handle).

    **Fail-closed (2026-11-20).** Registration used to be best-effort:
    every failure was swallowed and the dispatch carried on without a
    watchdog handle, on the reasoning that "the registry is a watchdog
    aid and a dispatch that cannot be watched must still run". That
    reasoning is what the incident was made of — the dispatch registered
    nothing, so the operator's ``/stop`` had no handle to reach, so the
    stop could not kill the process the dispatch had just started, and
    that process ran on after the operator had asked for it to stop.

    So a **plan** dispatch now refuses to run unwatched:

    * a round that has already been cancelled raises *before* the
      registry is touched at all — there is nothing to register and
      nothing to run;
    * a registration that fails raises instead of returning an empty
      pair.

    Both raise :class:`verification_cancel.VerificationCancelled`, the
    type every layer above the dispatch already treats as "the operator
    stopped this" rather than "this broke" — so the failure is not
    recorded as a failed round, and no repair task is manufactured out
    of a round the operator has stopped.

    A dispatch with **no plan** attached is unchanged: it still returns
    ``(None, None)`` and still runs, exactly as before. The fail-closed
    rule is scoped to the plan dispatches — the ones the watchdog is
    responsible for.

    **The process is recorded too.** The dispatch has just started a
    subprocess, and the facts that identify it — the pid, the process
    group it leads, the kernel's start time and the command line — are
    only knowable *now*. They go onto the handle and onto the plan's
    process ledger, so a backend that dies leaves a record of what it
    started instead of an orphan nobody can name. The record is
    written whether or not this call is the one that *created* the
    handle: the VP sub-agent, the binary-rebuild agent and the
    service-restart agent all register their own handle before they
    dispatch, and the process that is running belongs to that handle
    either way.

    **Why the ``vp_id`` is unique per dispatch.** ``register_sub_agent``
    is idempotent on ``(plan_id, vp_id, attempt)``: re-registering the
    same pair does *not* add a second handle, it REFRESHES the existing
    one (rewriting its ``scoped_tool``, timestamps and stage) and
    returns it. So a fixed ``vp_id`` would mean that two concurrent
    dispatches under the same plan share one handle: the second
    registration overwrites the first's ``scoped_tool``, and the first
    subprocess becomes unreachable through the registry — the one thing
    the handle exists for. A monotonic counter gives every dispatch its
    own id, so N concurrent dispatches are N handles and each one still
    points at the tool whose process it owns.

    **Why ``attempt=0``.** The ``attempt`` field exists for the VP
    sub-agent's own retry bookkeeping (one handle per attempt, so a
    killed attempt is distinguishable from the one that replaced it).
    Here the dispatch counter already distinguishes one dispatch from
    the next, so the attempt is always the first — and a non-zero
    attempt would only add a second key component that never varies.

    **Why an existing handle for the same tool suppresses a second
    registration.** The VP sub-agent, the binary-rebuild agent and the
    service-restart agent all register their *own* handle with the
    tool they are about to dispatch on, and then dispatch on it. A
    second handle for the same tool would double the watchdog's view of
    one subprocess and break the invariant that one live handle means
    one live subprocess. When the tool already has a live handle under
    this plan, the dispatch leaves the registry alone — the handle
    stays the owner's, and the process is recorded against *it*.
    """
    if not plan_id:
        return None, None
    # 2026-11-20 — fail-closed. The cancellation is read *before* the
    # registry is touched: a round the operator has already stopped has
    # nothing to register, and nothing that may run.
    _raise_if_cancelled(plan_id, "registering the dispatch")
    try:
        from sub_agent_registry import sub_agent_registry

        owner_handle = None
        for existing in sub_agent_registry.all_handles(plan_id):
            if getattr(existing, "scoped_tool", None) is scoped_tool:
                owner_handle = existing
                break

        if owner_handle is not None:
            # The tool's owner registered this handle already. It stays
            # theirs — the watchdog reaches the subprocess through it —
            # so the dispatch registers nothing of its own. The process
            # is still recorded, against the owner's handle.
            handle = owner_handle
            owned = False
        else:
            handle = sub_agent_registry.register_sub_agent(
                plan_id,
                f"llm-dispatch-{next(_DISPATCH_SEQ)}",
                0,
                scoped_tool=scoped_tool,
            )
            owned = True

        _record_dispatch_process(plan_id, handle, scoped_tool)

        if not owned:
            return None, None
        return sub_agent_registry, handle
    except VerificationCancelled:
        # A cancellation raised from inside the registry calls is the
        # operator's stop, not a broken registry — it has to reach the
        # caller as itself, never converted into a registration failure.
        raise
    except Exception as exc:  # noqa: BLE001 — fail-closed (2026-11-20)
        # The dispatch cannot be watched, so it must not run: the
        # operator's stop would have nothing to reach, which is exactly
        # how the incident happened. Log it as an error (it is a
        # failure, not a note) and refuse the dispatch.
        logger.error(
            "[dispatch-register] could not register the dispatch for plan "
            "%s; failing closed — the dispatch will not run",
            plan_id, exc_info=True,
        )
        raise VerificationCancelled(
            plan_id,
            _cancellation_message(plan_id, "registering the dispatch"),
        ) from exc


def _dispatch_process_facts(scoped_tool) -> Optional[Dict[str, Any]]:
    """The facts that identify the process the dispatch just started.

    Read from the kernel rather than guessed:

    * the **pid** comes from the ``Popen`` the dispatch just made;
    * the **process group** comes from ``getpgid`` — the dispatch
      starts the child with ``start_new_session=True``, so it leads a
      group of its own and a kill has to target that group rather than
      the process alone, or the child's own children survive;
    * the **start time** and the **command line** come from the
      identity probe. Pids are recycled, so the pid alone does not
      name a process: the start time is what tells our process from
      somebody else's process that happens to have the same number.

    ``None`` when there is no process to describe — the dispatch has
    not started one, or the tool does not expose it.
    """
    process = getattr(scoped_tool, "_current_process", None)
    pid = getattr(process, "pid", None)
    if not isinstance(pid, int) or pid <= 0:
        # Not a pid the kernel can be asked about: the tool has no
        # process, or it is a stand-in whose ``pid`` is not a number.
        # There is nothing to identify, so there is nothing to record.
        return None

    pgid: Optional[int]
    try:
        pgid = os.getpgid(int(pid))
    except (OSError, TypeError, ValueError):
        pgid = None
    if not pgid:
        # ``start_new_session=True`` makes the child a session leader,
        # so its group is its own pid.
        pgid = int(pid)

    create_time: Optional[float] = None
    cmdline: Tuple[str, ...] = ()
    cwd = getattr(scoped_tool, "cwd", "") or ""
    try:
        import process_identity

        identity = process_identity.probe(int(pid))
    except Exception:  # noqa: BLE001 — a probe is best-effort
        identity = None
    if identity is not None:
        create_time = getattr(identity, "create_time", None)
        cmdline = tuple(getattr(identity, "cmdline", ()) or ())
        cwd = getattr(identity, "cwd", None) or cwd

    return {
        "pid": int(pid),
        "pgid": int(pgid),
        "create_time": create_time,
        "cmdline": cmdline,
        "cwd": str(cwd),
    }


def _record_dispatch_process(plan_id: str, handle, scoped_tool) -> None:
    """Put the process the dispatch just started on the handle and the ledger.

    Best-effort throughout: a ledger that cannot be written must not
    stop a dispatch that is otherwise fine. The handle is still given
    the process facts even when the ledger write fails — the exit
    event needs the pid, and the watchdog needs to know which process
    the handle owns.
    """
    facts = _dispatch_process_facts(scoped_tool)
    if facts is None:
        return
    try:
        from sub_agent_registry import sub_agent_registry

        sub_agent_registry.attach_process(plan_id, handle, **facts)
    except Exception:  # noqa: BLE001 — the ledger must never break a call
        logger.warning(
            "[dispatch-register] could not record the dispatch process "
            "for plan %s; continuing",
            plan_id, exc_info=True,
        )


def _unregister_dispatch(registry, plan_id: Optional[str], handle) -> None:
    """Drop a handle registered by :func:`_register_dispatch`.

    Best-effort and idempotent: ``unregister`` removes by identity and
    tolerates a handle that is already gone, so calling it twice (once
    on the read loop's exit and once on the exception arm) is safe.

    **The ledger's ``exit`` event is written by the registry's own
    cleanup** — ``registry.unregister`` — which this function calls.
    It is deliberately not written here: the registry's unregister is
    the one place every sub-agent's exit passes through, including the
    owners that register their own handle (the VP sub-agent, the
    rebuild agent, the service-restart agent) and the watchdog's kill
    path. A second writer here would be a second place to keep in
    step with the ledger.
    """
    if registry is None or handle is None or not plan_id:
        return
    try:
        registry.unregister(plan_id, handle)
    except Exception:  # noqa: BLE001 — cleanup must never break a call
        logger.warning(
            "[dispatch-unregister] could not unregister the dispatch "
            "handle for plan %s; continuing",
            plan_id, exc_info=True,
        )


# ---------------------------------------------------------------------------
# Live dispatch registry + cooperative stop (2026-10-26)
# ---------------------------------------------------------------------------
# The ``claude`` child is spawned with ``start_new_session=True``, so it
# sits in its **own** process group. A SIGTERM the executor receives
# therefore never reaches it — the executor's signal handler has to stop
# the child itself. If it does not, the server's ``_kill_process_tree``
# waits out the whole grace window and then hard-kills the group:
# ``hard_killed`` flips to True and a resumable stop degrades into a
# full rerun.
#
# So the executor needs two things that did not exist before:
#
#   1. a **registry** of the tools that currently own a live dispatch
#      (:data:`_LIVE_DISPATCH_TOOLS`), so a stop can find *every* child
#      that is running. ``cleanup()`` only ever knew about one tool's
#      own ``_current_process``, and nothing a signal handler could
#      call;
#   2. an **entry point** a signal handler can call
#      (:func:`stop_all_live_dispatches`), which stops every registered
#      child cooperatively.
#
# "Cooperatively" means: close the child's stdout first — the CLI sees
# the broken pipe and exits on its own — and only escalate to signals if
# it does not. The whole sequence is bounded by a budget split
# 0.35 / 0.25 / 0.10, i.e. 0.7 of the budget in total. The caller
# derives that budget from the server's grace window
# (``PDT_STOP_GRACE_SECONDS``); the 0.7 factor is what keeps the
# sequence *inside* it.

#: The tools that currently own an in-flight dispatch subprocess.
#:
#: Keyed by ``id(tool)`` so that registering the same tool twice is
#: idempotent (one tool → one entry) while the value keeps the tool
#: itself — which is what the stop path needs in order to reach
#: ``_current_process``. Removal is by identity, so a stale id can
#: never unregister a *different* tool that happens to reuse it.
_LIVE_DISPATCH_TOOLS: Dict[int, Any] = {}

#: Which plan each registered live dispatch belongs to (2026-11-20).
#:
#: Keyed by ``id(tool)`` exactly like :data:`_LIVE_DISPATCH_TOOLS`, and
#: it only ever holds an entry for a tool that was registered **with** a
#: plan.  A dispatch registered without one — the CLI without a plan,
#: the vendor tools — has no entry here at all, and that is what keeps
#: it out of every plan-scoped stop: "belongs to no plan" is not
#: "belongs to every plan".
#:
#: It is a separate map rather than a second value in the tool table
#: because the tool table is read by the global stop and by the
#: existing tests as a plain ``id -> tool`` mapping; changing its shape
#: would reach code that has no use for the attribution.
_LIVE_DISPATCH_PLANS: Dict[int, str] = {}

#: Guards :data:`_LIVE_DISPATCH_TOOLS`. Registration happens on the
#: dispatch thread and the stop path runs on the signal-handling
#: thread, so the two genuinely race.
_LIVE_DISPATCH_LOCK = threading.Lock()

#: Default budget (seconds) for one cooperative stop sequence.
_STOP_BUDGET_DEFAULT_SECONDS = 10.0

#: Bounds for the budget. The lower bound keeps every stage long enough
#: to mean something; the upper bound keeps a fat-fingered caller from
#: parking the stop path for minutes.
_STOP_BUDGET_MIN_SECONDS = 2.0
_STOP_BUDGET_MAX_SECONDS = 60.0

#: How the budget is split between the three stages. They add up to
#: 0.70 — deliberately below 1.0, because the budget itself is derived
#: from the server's grace window (``PDT_STOP_GRACE_SECONDS``, default
#: 10s): the sequence has to finish inside that window, or the server
#: hard-kills the group, which is exactly the outcome this sequence
#: exists to avoid.
_STOP_STAGE_CLOSE_FRACTION = 0.35
_STOP_STAGE_TERM_FRACTION = 0.25
_STOP_STAGE_KILL_FRACTION = 0.10

#: Bounds for the **plan-scoped** stop budget (2026-11-20).  They are
#: not the global stop's bounds: a plan-scoped stop runs as part of a
#: stop request for one plan, and the other plans' work has to keep
#: running while it does.  The lower bound is therefore generous — a
#: budget that is too short turns a cooperative exit into a SIGKILL —
#: and the upper bound keeps a fat-fingered caller from parking the
#: stop path for minutes.
_PLAN_STOP_BUDGET_DEFAULT_SECONDS = 45.0
_PLAN_STOP_BUDGET_MIN_SECONDS = 30.0
_PLAN_STOP_BUDGET_MAX_SECONDS = 60.0


def register_live_dispatch(tool, plan_id: str = "") -> None:
    """Record ``tool`` as the owner of a live dispatch subprocess.

    Registration is best-effort by construction: the registry is a
    watchdog aid, and a dispatch that cannot be watched must still run.
    Registering the same tool twice is idempotent — one tool owns one
    child, so it gets one entry.

    ``plan_id`` names the plan the dispatch belongs to, and it is what
    makes a **plan-scoped** stop possible: with it, the registry can
    answer "which dispatches belong to this plan" instead of only
    "which dispatches exist".  An empty ``plan_id`` means the dispatch
    belongs to no plan, and such a dispatch is in nobody's scope — a
    plan-scoped stop must never reach it.

    The attribution follows the tool: re-registering a tool under
    another plan moves it, and re-registering it without a plan takes
    it out of every plan's scope.
    """
    try:
        with _LIVE_DISPATCH_LOCK:
            key = id(tool)
            _LIVE_DISPATCH_TOOLS[key] = tool
            if plan_id:
                _LIVE_DISPATCH_PLANS[key] = plan_id
            else:
                # A registration without a plan is a registration into
                # no plan: the attribution is dropped rather than left
                # behind, so the dispatch cannot be reached by a
                # plan-scoped stop any more.
                _LIVE_DISPATCH_PLANS.pop(key, None)
    except Exception:  # noqa: BLE001 — a watchdog aid must never break a call
        logger.warning(
            "[live-dispatch] could not register a live dispatch; continuing",
            exc_info=True,
        )


def unregister_live_dispatch(tool) -> None:
    """Drop ``tool`` from the live-dispatch registry.

    Best-effort and idempotent: unregistering a tool that is not (or no
    longer) registered is a no-op, so the clean path, the timeout path
    and ``cleanup()`` can all call it without coordinating.

    The plan attribution goes with the tool.  An attribution that
    outlived its tool would name a plan whose dispatch is already gone,
    and a plan-scoped stop would keep taking on a child that no longer
    exists.
    """
    try:
        with _LIVE_DISPATCH_LOCK:
            key = id(tool)
            # Identity check: a recycled ``id()`` must not let a stale
            # caller unregister the tool that owns the id now.
            if _LIVE_DISPATCH_TOOLS.get(key) is tool:
                _LIVE_DISPATCH_TOOLS.pop(key, None)
                # The attribution is dropped together with the tool it
                # belongs to — and only then: a recycled id means the
                # tool table holds somebody else's tool now, and that
                # tool's attribution has to stay.
                _LIVE_DISPATCH_PLANS.pop(key, None)
    except Exception:  # noqa: BLE001 — cleanup must never break a call
        logger.warning(
            "[live-dispatch] could not unregister a live dispatch; continuing",
            exc_info=True,
        )


def _normalize_stop_budget(total_seconds) -> float:
    """Return a usable stop budget in seconds.

    The budget arrives from the caller (the executor's CLI parses the
    environment; this function only defends). A value that is not a
    number, not finite, or not positive falls back to the default, and
    every value is clamped into ``[2, 60]`` seconds. A bad budget must
    not turn into "skip the grace period and SIGKILL immediately" — the
    opposite of what the cooperative stop is for.
    """
    try:
        budget = float(total_seconds)
    except (TypeError, ValueError):
        budget = _STOP_BUDGET_DEFAULT_SECONDS
    if not math.isfinite(budget) or budget <= 0:
        budget = _STOP_BUDGET_DEFAULT_SECONDS
    return min(max(budget, _STOP_BUDGET_MIN_SECONDS), _STOP_BUDGET_MAX_SECONDS)


def _normalize_plan_stop_budget(total_seconds) -> float:
    """Return the plan-scoped stop budget in seconds.

    Clamped into ``[30, 60]``.  A value that is not a number, not
    finite, or not positive falls back to the default (45 s), which is
    inside the range.

    The clamping is deliberately not the global stop's ``[2, 60]``: a
    plan-scoped stop has to give the child a real chance to leave on
    its own terms, and the other plans' work keeps running beside it.
    A budget that is too short does not shorten the stop, it changes
    what the stop does — a cooperative exit becomes a SIGKILL.
    """
    try:
        budget = float(total_seconds)
    except (TypeError, ValueError):
        budget = _PLAN_STOP_BUDGET_DEFAULT_SECONDS
    if not math.isfinite(budget) or budget <= 0:
        budget = _PLAN_STOP_BUDGET_DEFAULT_SECONDS
    return min(
        max(budget, _PLAN_STOP_BUDGET_MIN_SECONDS),
        _PLAN_STOP_BUDGET_MAX_SECONDS,
    )


def _wait_for_exit(process, timeout: float) -> bool:
    """True when ``process`` is gone within ``timeout`` seconds.

    Never raises. A ``TimeoutExpired`` means "still alive" — that is
    the answer the caller needs, not an error. Any other failure is
    swallowed and reported as "still alive" too: the process' fate is
    exactly what is unknown here, and the escalation that follows is
    harmless.
    """
    try:
        process.wait(timeout=max(0.0, float(timeout)))
    except subprocess.TimeoutExpired:
        return False
    except Exception:  # noqa: BLE001 — best-effort stop, never raises
        return False
    return True


def _cooperative_stop_process(
    process,
    total_seconds: float = _STOP_BUDGET_DEFAULT_SECONDS,
) -> bool:
    """Stop one dispatch subprocess cooperatively.

    The sequence is three stages inside one budget:

    1. close the child's stdout and wait ``0.35 × budget`` — the CLI
       sees the broken pipe and exits on its own;
    2. SIGTERM the child's **process group** and wait ``0.25 × budget``
       — it had its chance to leave on its own terms;
    3. SIGKILL the group and wait ``0.10 × budget`` — the corpse is
       reaped.

    Returns ``False`` when the child left without needing a SIGKILL
    (a cooperative stop) and ``True`` when it had to be killed (the
    caller needs to know: a hard-killed child is not a clean stop).
    """
    budget = _normalize_stop_budget(total_seconds)
    close_wait = budget * _STOP_STAGE_CLOSE_FRACTION
    term_wait = budget * _STOP_STAGE_TERM_FRACTION
    kill_wait = budget * _STOP_STAGE_KILL_FRACTION

    # Stage 1 — close stdout. The child writes to it; with the read end
    # gone it gets EPIPE and stops. This is the cheapest possible stop
    # and it needs no signal at all.
    try:
        stdout = getattr(process, "stdout", None)
        if stdout is not None:
            stdout.close()
    except Exception:  # noqa: BLE001 — a closed/absent stdout is fine
        pass

    if _wait_for_exit(process, close_wait):
        return False

    # Stage 2 — SIGTERM the whole group. The child leads its own group
    # (``start_new_session=True``), so the group signal reaches its
    # descendants too; a direct ``process.terminate()`` would leave
    # them behind.
    try:
        kill_process_group(process, sig=signal.SIGTERM, wait_timeout=0)
    except Exception:  # noqa: BLE001 — the escalation below still runs
        pass
    if _wait_for_exit(process, term_wait):
        return False

    # Stage 3 — SIGKILL the group. The child ignored SIGTERM, so there
    # is nothing left to be polite about.
    try:
        kill_process_group(process, sig=signal.SIGKILL, wait_timeout=0)
    except Exception:  # noqa: BLE001 — best-effort, never raises
        pass
    _wait_for_exit(process, kill_wait)
    return True


def _process_still_running(process) -> bool:
    """True when ``process`` is still running.

    ``poll()`` is the kernel's own answer, and after a stop attempt it
    is the only one that counts: the stop sequence's return value says
    whether the child had to be *killed*, not whether it *died*.

    A process that cannot be asked is reported as still running.  The
    two mistakes are not symmetric — calling a dead child a survivor
    costs the caller a warning, while calling a live child a dead one
    hides a subprocess that outlived the stop.
    """
    try:
        poll = getattr(process, "poll", None)
        if callable(poll):
            return poll() is None
    except Exception:  # noqa: BLE001 — best-effort, never raises
        return True
    return True


def _stop_live_dispatches(
    budget: float,
    plan_id: Optional[str] = None,
) -> Tuple[int, List[Any]]:
    """Stop live dispatches; return ``(handled, survivors)``.

    ``plan_id=None`` is the **global** stop: every registered dispatch
    is taken on.  A plan id restricts the walk to the dispatches
    registered under that plan — and to those alone: a dispatch that
    belongs to no plan is in nobody's scope.

    ``handled`` counts the dispatches whose process the stop actually
    took on; ``survivors`` are the tools whose process was still
    running when it finished.  The two answer different questions: "how
    many did I take on" and "what is still out there".
    """
    with _LIVE_DISPATCH_LOCK:
        if plan_id is None:
            tools = list(_LIVE_DISPATCH_TOOLS.values())
        else:
            tools = [
                tool
                for key, tool in _LIVE_DISPATCH_TOOLS.items()
                if _LIVE_DISPATCH_PLANS.get(key) == plan_id
            ]

    handled = 0
    survivors: List[Any] = []
    for tool in tools:
        try:
            with tool._process_lock:
                process = getattr(tool, "_current_process", None)
        except Exception:  # noqa: BLE001 — one bad tool must not stop the rest
            continue
        if process is None:
            continue
        try:
            _cooperative_stop_process(process, budget)
        except Exception:  # noqa: BLE001 — one bad process must not stop the rest
            # The stop itself blew up, so nothing is known about the
            # child: it is reported as a survivor, because a survivor
            # is the answer that keeps it visible.
            survivors.append(tool)
            continue
        handled += 1
        if _process_still_running(process):
            survivors.append(tool)
    return handled, survivors


def stop_all_live_dispatches(
    total_seconds: float = _STOP_BUDGET_DEFAULT_SECONDS,
) -> int:
    """Stop every live dispatch's subprocess; return how many were handled.

    This is the entry point a signal handler calls: it walks the
    registry, stops each registered tool's ``_current_process``
    cooperatively, and reports how many processes it took on. It never
    raises — a stop path that crashes leaves the child running, which
    is the failure mode this whole mechanism exists to prevent.

    It stops **every** plan's dispatches: this is the executor's own
    signal handler, which has to take down whatever it started.  A stop
    that is scoped to one plan is
    :func:`stop_live_dispatches_for_plan`.
    """
    budget = _normalize_stop_budget(total_seconds)
    handled, _survivors = _stop_live_dispatches(budget, plan_id=None)
    return handled


def stop_live_dispatches_for_plan(
    plan_id: str,
    total_seconds: float = _PLAN_STOP_BUDGET_DEFAULT_SECONDS,
) -> List[Any]:
    """Stop the live dispatches of ``plan_id``; return the survivors.

    The plan-scoped counterpart of :func:`stop_all_live_dispatches`:
    it walks the registry, picks the dispatches registered under
    ``plan_id`` and stops those cooperatively — the same sequence, the
    same "stdout first, signals only if the child does not leave"
    order — so a child that can leave on its own is never signalled.

    What it does **not** do is touch another plan's dispatches.  A
    dispatch registered without a plan belongs to no plan and is
    therefore out of scope here as well.

    Returns the tools whose process was still running when the stop
    finished: the empty list means every dispatch of the plan is gone.
    The list is the answer to "what is still out there for this plan",
    which is what a stop request has to report back.

    An unknown plan is a no-op — nothing is registered under it, so
    nothing is stopped and the empty list is returned.
    """
    if not plan_id:
        return []
    budget = _normalize_plan_stop_budget(total_seconds)
    _handled, survivors = _stop_live_dispatches(budget, plan_id=plan_id)
    return survivors


# ---------------------------------------------------------------------------
# Reusable sessions for iteration loops
# ---------------------------------------------------------------------------
# An iteration loop — "that answer was unusable, ask again", "here is the
# validator's objection, fix the list" — is one question asked more than
# once. Answered in a fresh session each time, the sub-agent re-reads
# every file the prompt names, and these prompts name files by path
# rather than inlining their bodies, so that work is paid for again on
# every round. Re-opening the previous session keeps it in the
# transcript instead.
#
# The opt-in rides on a context variable rather than on a new keyword
# argument. Every ``query_json`` implementation, and every call site that
# does not want a reused session, stays byte-identical; a caller opts in
# only by routing its loop through :func:`query_json_in_session`. A tool
# with no sessions to re-open — a vendor CLI without a transcript, or a
# test double — simply never reads the variable, so it keeps behaving
# exactly as it does today.
#
# The handle is also what solves the chicken-and-egg a bare session id
# cannot: on the first round the caller has no id to pass, and the id the
# CLI actually used is picked inside the dispatch. The tool writes that
# id back into the handle and the next round reads it out, so a caller
# never has to guess which id is live.


class JsonSession:
    """A resumable JSON-call session, owned by the caller's loop.

    One per loop rather than one per call: the loop's second question is
    the first question again, and this is what makes it so.

    ``pinned_session_id`` (2026-10-22) is the id the caller wants this
    session to *have*, for a session that does not exist yet. The
    distinction it draws is the one the CLI draws: ``--session-id <id>``
    CREATES a session under that id, ``--resume <id>`` RE-OPENS one
    that already exists. A handle that only carried the id it wants
    could not say which of the two it meant, so a caller that wants a
    deterministic id — one derived from the plan and the step, so that
    a ``/start`` after a ``/stop`` can re-open the same conversation —
    had no way to ask for the first dispatch. With a pinned id, the
    first dispatch creates the session under it and every later
    dispatch (in this process or the next) resumes it.

    ``stage`` (2026-10-26) says *where the id came from*, which the two
    ids above cannot say on their own: a caller that finds a session id
    on a handle cannot tell "this session already exists and is being
    re-opened" from "this id is what the next dispatch will create the
    session under". The CLI draws the same line (``--resume`` re-opens,
    ``--session-id`` creates), and so does the dispatcher's
    ``task_session_bound`` event, which wants to record which one
    happened. So the handle carries it:

    * ``"resumed"`` — the id names a session that exists and is
      re-opened;
    * ``"pinned"`` — the id is derived, and the first dispatch creates
      the session under it;
    * ``None`` — no id was bound, so there is nothing to label. This is
      also what every existing caller gets, since ``stage`` defaults to
      ``None`` and construction without it is unchanged.

    ``resume_anchor`` (2026-11-08) is the one line that says what the
    session is FOR, and it travels with the session rather than with
    the prompt because the prompt is not always sent. A dispatch that
    continues a session — the provider switched, the rate limit was
    waited out — re-opens the transcript and sends
    :data:`RESUME_CONTINUATION_PROMPT` INSTEAD of the question, because
    the question is already in the transcript. That cue names no task:
    it says "carry on", and the model has to work out what it is
    carrying on from whatever the transcript holds. When the transcript
    belongs to a different job, the model carries on with the wrong one
    and answers about the wrong subject — which is what the round-24
    verification attempt did (VP-028's attempt came back with a verdict
    about VP-038).

    The anchor is the identity the transcript cannot supply. It is
    optional and defaults to ``None``, and a dispatch with no anchor
    sends exactly what it sent before the field existed — the field is
    inert until somebody fills it in.
    """

    __slots__ = ("session_id", "pinned_session_id", "stage", "resume_anchor")

    def __init__(self, session_id: Optional[str] = None,
                 pinned_session_id: Optional[str] = None,
                 stage: Optional[str] = None,
                 resume_anchor: Optional[str] = None):
        self.session_id = session_id
        self.pinned_session_id = pinned_session_id
        self.stage = stage
        self.resume_anchor = resume_anchor

    def __repr__(self) -> str:  # pragma: no cover - debugging aid
        return (
            f"JsonSession(session_id={self.session_id!r}, "
            f"pinned_session_id={self.pinned_session_id!r}, "
            f"stage={self.stage!r}, "
            f"resume_anchor={self.resume_anchor!r})"
        )


#: The session the call in flight should re-open, when its caller asked
#: for one. ``None`` means "fresh session", which is what every existing
#: caller gets and what stays the default.
_JSON_SESSION: "contextvars.ContextVar[Optional[JsonSession]]" = (
    contextvars.ContextVar("coding_json_session", default=None)
)


def current_json_session() -> Optional[JsonSession]:
    """The session handle bound to the call in flight, if any.

    The public way for a tool implementation — or a test double — to see
    that its caller asked for a session, and to write the id of the
    session that actually answered back onto that handle.  The handle is
    read at the dispatch, not at the signature, so a ``query_json`` that
    knows nothing about sessions keeps working.

    Outside a session-bound call this is ``None``, which means "fresh
    session" — what every caller that never opted in sees.
    """
    return _JSON_SESSION.get()


def query_json_in_session(tool, session: Optional[JsonSession], /, *args, **kwargs) -> dict:
    """``tool.query_json(*args, **kwargs)`` with ``session`` bound for that call.

    Entering with an empty handle opens a fresh session under an id the
    tool pins. Leaving, the handle carries whichever session actually
    produced the reply — including one a provider fallback had to switch
    to, and including a reply that failed to parse, since that session
    exists and re-asking inside it is the point of the loop.

    Arguments are forwarded exactly as written, positionally or by
    keyword, so ``tool`` cannot tell this from a direct call — and a
    ``query_json`` that takes neither ``scene`` nor ``allowed_tools``
    keeps working.
    """
    token = _JSON_SESSION.set(session)
    try:
        return tool.query_json(*args, **kwargs)
    finally:
        _JSON_SESSION.reset(token)


def query_in_session(tool, session: Optional[JsonSession], /, *args, **kwargs) -> str:
    """``tool.query(*args, **kwargs)`` with ``session`` bound for that call.

    The ``query_json`` twin (see :func:`query_json_in_session`) for the
    plain-text path. One per loop rather than one per call: a loop that
    re-asks — the second interview turn, a second repair pass over the
    same file — otherwise re-reads everything the first ask already
    read, and the prompts name files by path rather than inlining them.

    Same contract, same handle, same context variable. ``query`` takes
    neither ``scene``-nor-``allowed_tools``-shaped extras nor a session
    of its own: the handle is read at the dispatch, not at the
    signature, so every existing ``query`` caller is untouched.
    """
    token = _JSON_SESSION.set(session)
    try:
        return tool.query(*args, **kwargs)
    finally:
        _JSON_SESSION.reset(token)


#: The skills the dispatch in flight cannot be done without.
#:
#: A workflow phase depends on a repository skill -- the material the
#: runtime loads when the model asks for it by name -- and that
#: dependency is a property of the *phase*, not of one call: every
#: dispatch the phase makes carries the same requirement.  So it is
#: declared once, where the phase is, and read at the dispatch.
#:
#: The handle is a context variable, so the requirement travels with
#: the thread that declared it and does not leak into a dispatch that
#: belongs to another phase.
_REQUIRED_SKILLS: contextvars.ContextVar[Optional[Tuple[str, ...]]] = (
    contextvars.ContextVar("coding_tool_required_skills", default=None)
)


def current_required_skills() -> Tuple[str, ...]:
    """The skills the dispatch in flight cannot be done without.

    Returns:
        The names of the skills, in the order they were declared.  An
        empty tuple means the dispatch in flight depends on nothing in
        particular.
    """
    return _REQUIRED_SKILLS.get() or ()


def _resolve_required_skills(
    required_skills: Optional[Iterable[str]],
) -> Tuple[str, ...]:
    """The skills this dispatch requires: the caller's, or the phase's.

    A caller that names them says what the task cannot be done
    without.  A caller that names none is running inside a phase that
    has already declared its dependency, and the dispatch carries that
    declaration -- the requirement belongs to the phase, not to one
    call.

    Args:
        required_skills: The skills the caller named, or ``None``.

    Returns:
        The names, in the order they were given.
    """
    if required_skills:
        return tuple(required_skills)
    return current_required_skills()


@contextmanager
def require_skills(required_skills: Iterable[str]):
    """Declare the skills the dispatches inside this block cannot be done without.

    The declaration is what a backend reads: a backend that cannot
    load one of them refuses the dispatch by name, before a command
    line exists, rather than running the task with the skill quietly
    absent.

    Args:
        required_skills: The skills the task cannot be done without.

    Yields:
        Nothing -- the block exists for the declaration it carries.
    """
    token = _REQUIRED_SKILLS.set(tuple(required_skills))
    try:
        yield
    finally:
        _REQUIRED_SKILLS.reset(token)


class ApiError(Exception):
    """Raised when the LLM API returns an error (e.g., rate limit, auth failure)."""

    def __init__(self, message: str, status: str = "unknown", retry_after: Optional[int] = None):
        super().__init__(message)
        self.status = status
        self.retry_after = retry_after

    def to_dict(self) -> dict:
        return {
            "type": "api_error",
            "status": self.status,
            "message": str(self),
            "retry_after": self.retry_after,
        }

    def __str__(self) -> str:
        return f"[API_ERROR:{self.status}] {super().__str__()}"


class EmptyResponseError(RuntimeError):
    """The subprocess exited without ever emitting an assistant message.

    Why this is its own type (2026-09-17)
    -------------------------------------
    A clean exit with empty stdout used to be returned as ``""``. The
    JSON callers handed that to ``parse_llm_json``, which raised
    ``JSONDecodeError: no JSON object / array boundaries found`` — a
    *symptom* wearing the costume of a *cause*. A repair generation died
    that way, and the reported error said the model had produced
    unparseable text when in fact nothing had been produced at all.

    Worse, the caller could not tell the two apart, so it always picked
    the same retry: ``--resume <session_id>``. But a session that never
    replied was never created, and resuming a non-existent session fails
    in ~0.4s with ``Invalid session ID`` — the retry was structurally
    guaranteed to fail. Raising a distinct type lets the retry layer
    choose *fresh session* instead, and carries the facts needed to
    actually diagnose the case: exit code, stderr, wall-clock.

    The stderr attribute is the important one — this used to be read
    into ``stderr_data`` and then thrown away on the empty path.
    """

    def __init__(
        self,
        message: str,
        *,
        provider: Optional[str] = None,
        returncode: Optional[int] = None,
        stderr: str = "",
        elapsed_sec: float = 0.0,
        stdout_len: int = 0,
    ):
        super().__init__(message)
        self.provider = provider
        self.returncode = returncode
        self.stderr = stderr
        self.elapsed_sec = elapsed_sec
        self.stdout_len = stdout_len

    def to_dict(self) -> dict:
        return {
            "type": "empty_response",
            "provider": self.provider,
            "returncode": self.returncode,
            "stderr": self.stderr[:500],
            "elapsed_sec": round(self.elapsed_sec, 1),
            "stdout_len": self.stdout_len,
            "message": str(self),
        }


# The user turn sent when a provider switch re-opens a session the previous
# attempt left unfinished.
#
# ``--resume`` restores the *conversation*; this string is the only new user
# turn that comes with it. Re-sending the original prompt would put the same
# instructions into the session twice — paying for every token of a long task
# prompt a second time and leaving the model to work out which copy is
# current — so the prompt is deliberately absent here and replaced by a
# continuation cue.
#
# The session is normally killed *mid-flight*, so "where you stopped" is a
# real question rather than a courtesy: a tool call may have been issued and
# its effect (a file written, a test run started, a process spawned) is
# invisible to the model. "Check before redoing" is what keeps a resumed agent
# from duplicating side effects it cannot see.
RESUME_CONTINUATION_PROMPT = (
    "Your previous turn in this session was cut off before you finished — "
    "the process running you was terminated mid-task, so the last action you "
    "started may or may not have completed.\n"
    "Continue the task from where you stopped. Do not restart it and do not "
    "redo steps you already completed: for any step whose result is not "
    "visible in this conversation, check its actual current state before "
    "deciding whether it needs to be done again. Then finish the task and "
    "report the outcome."
)


#: Prepended to a re-ask that runs in the session the same caller just
#: used. It is deliberately not the cue above: that one describes a turn
#: cut off mid-task and asks the model to pick the task back up, which is
#: what a provider switch is. A re-ask is a *new* ask about the same
#: subject, carrying whatever changed since — a validator's objection,
#: the reason the last answer was rejected — and that has to travel with
#: the turn or the model re-answers the question it was just asked.
#:
#: The caller's prompt is re-sent here on purpose. What the restored
#: transcript saves is the reading, the greps and the test runs behind
#: that prompt, not the question itself, and those are the expensive part.
RESUME_REASK_PROMPT = (
    "This is a follow-up in the session you have just answered. The files "
    "you read, the commands you ran and their output are all still in this "
    "conversation — build on them rather than starting over.\n\n"
    "Here is the new request:\n\n"
)

# Appended to every JSON-path prompt so a reply stays machine-parseable.
# A resumed turn needs it as much as a first turn does: the restored
# context ends on the previous attempt's own output, so the format
# instruction is not redundant just because the task prompt is.
JSON_ONLY_SUFFIX = (
    "\n\nIMPORTANT: Return ONLY the JSON object requested, no markdown fencing."
)


def _resume_anchor_suffix(session_handle: Any) -> str:
    """The identity anchor a CONTINUATION turn carries, or ``""``.

    2026-11-08 (VP-028). The continuation cue above names no task — it
    says "carry on" and leaves the model to work out what it is carrying
    on from the restored transcript. When the transcript belongs to a
    different job, that guess is wrong and the answer comes back about
    the wrong subject. The anchor is the identity the transcript cannot
    supply: one line naming what this session is deciding.

    It is appended only to a CONTINUATION, never to a re-ask: a re-ask
    sends the new question itself, and the question is the task book.

    A handle with no anchor contributes nothing at all — not even a
    separator — so a dispatch that does not use the field sends exactly
    what it sent before the field existed.
    """
    anchor = getattr(session_handle, "resume_anchor", None) or ""
    if not anchor:
        return ""
    return "\n\n" + anchor


class SceneProviderUnavailable(RuntimeError):
    """A scene-routed call had no provider the scene's tier table approves.

    Why this exists
    ---------------
    A scene (e.g. ``execution``) names a tier, a tier names regexes over
    CC Switch provider display names, and the tier table is an
    *allowlist*: a provider that no tier names is not approved to serve
    that scene. The scene chain is therefore the exclusive candidate set
    while a scene is in effect.

    The hole this closes: when the chain resolved to nothing usable the
    dispatch used to continue anyway — into ``provider_priority`` (which
    is the whole optimizer chain with no tier filtering), then into the
    constructor's run-level ``base_url`` / ``auth_token``, then into the
    parent process env. Every one of those is a provider the scene never
    approved, and the outcome was invisible: ``current_call_provider``
    was stamped ``"parent"``, so the usage ledger recorded a call whose
    endpoint no ledger column described. A tier table that does not cover
    a provider is a configuration fact, and silently serving the call
    from outside the table turns that fact into an invisible one.

    So the call fails instead, and says why. The attributes exist so a
    caller can distinguish the three ways a chain comes up empty without
    parsing prose:

      * ``reason`` — ``"chain_unresolved"`` (resolution raised),
        ``"no_tier_match"`` (no CC Switch name matches any pattern in the
        scene's tier), ``"all_candidates_skipped"`` (every name was
        excluded, parked in quota cooldown, or unavailable),
        ``"no_capacity"`` (every reachable candidate's local pool has no
        width left at all — shut, parked, or scaled to zero by its
        remaining budget). Note what ``"no_capacity"`` does **not** mean:
        a pool that is merely FULL is queued for rather than failed on,
        because a slot is a lease that comes back on the holder's own
        timeline, so the word covers "nobody here can serve at all" and
        not "everybody here is busy".
      * ``tier`` / ``chains`` — the tiers the scene resolves to.
      * ``candidates`` — what the chain offered, before filtering.

    It is a distinct type rather than a reused ``ApiError`` because no
    HTTP request was ever made: ``ApiError`` means "a provider answered
    and refused", which drives the provider-fallback retry that excludes
    the failed provider and walks to the next one. There is no next
    provider here — the whole candidate set was empty — so that retry
    policy would be answering a question that was never asked. Reusing it
    would also let the dispatch record the failure as a provider error,
    which is precisely the misattribution being removed.
    """

    def __init__(
        self,
        message: str,
        *,
        scene: str,
        reason: str,
        tier: Optional[str] = None,
        chains: Optional[List[List[str]]] = None,
        candidates: Optional[List[str]] = None,
    ):
        super().__init__(message)
        self.scene = scene
        self.reason = reason
        self.tier = tier
        self.chains = chains or []
        self.candidates = candidates or []

    def to_dict(self) -> dict:
        return {
            "type": "scene_provider_unavailable",
            "scene": self.scene,
            "reason": self.reason,
            "tier": self.tier,
            "chains": self.chains,
            "candidates": self.candidates,
            "message": str(self),
        }


def _scene_chain_unavailable(
    scene: str,
    diag: dict,
    event_logger: Optional[object] = None,
) -> SceneProviderUnavailable:
    """Build (and log) the fail-closed error for a scene that approved nobody.

    Returns the exception rather than raising it, so the ``raise`` stays
    visible at the call site — the reader of the dispatch path sees where
    the call dies, not just a helper called three blocks earlier.

    Logging goes to both sinks on purpose. The module logger is always
    present, and the structured ``event_logger`` is what the plan's
    execution log and the operator dashboard read; a failure that only
    reaches one of them is invisible to whoever has to act on it. Both
    records carry the same scene / reason / candidates so the two can be
    joined.
    """
    reason = diag.get("reason") or "chain_unresolved"
    tier = diag.get("tier")
    chains = diag.get("chains") or []
    chain = diag.get("chain") or []
    candidates = diag.get("candidates") or []
    tier_txt = f" (tier {tier!r})" if tier else ""

    if reason == "no_tier_match":
        detail = (
            f"no CC Switch provider name matches any pattern in the scene's "
            f"own tier{tier_txt} — the chain is empty by configuration, so "
            f"every provider on this machine is unapproved for this scene"
        )
    elif reason == "all_candidates_skipped":
        detail = (
            f"the scene's chain offered {chain or '[]'} but every candidate "
            f"was excluded, parked in quota cooldown, or unavailable"
        )
    elif reason == "no_capacity":
        detail = (
            f"every reachable candidate {candidates} has no local width "
            f"left at all — shut, parked, or scaled to zero by its "
            f"remaining budget "
            f"({diag.get('waited_sec')}s). A pool that is merely full is "
            f"not this: that is queued for, because a slot comes back "
            f"when the agent holding it finishes"
        )
    elif reason == "chain_unresolved":
        detail = (
            f"resolving the chain raised: {diag.get('error')!r}"
        )
    else:
        detail = f"chain resolution ended as {reason!r}"

    message = (
        f"Scene {scene!r} has no dispatchable provider{tier_txt}: {detail}. "
        f"Not dispatching: with a scene in effect the provider must be one "
        f"the scene's tier table approves, and neither the priority chain, "
        f"nor the run-level provider, nor the parent process environment is "
        f"on that list. Fix the scene/tier mapping in provider_routing.yaml, "
        f"or run this phase without a scene."
    )
    exc = SceneProviderUnavailable(
        message,
        scene=scene,
        reason=reason,
        tier=tier,
        chains=chains,
        candidates=candidates or chain,
    )
    payload = exc.to_dict()
    logger.error("[SCENE PROVIDER UNAVAILABLE] %s", message)
    if event_logger is not None:
        event_logger.error("provider_scene_chain_empty", message, data=payload)
    return exc


def _no_provider_unavailable(
    diag: dict,
    event_logger: Optional[object] = None,
) -> RuntimeError:
    """Build (and log) the fail-closed error for a call with no provider.

    The scene-less sibling of :func:`_scene_chain_unavailable`.

    Why this exists
    ---------------
    The dispatch used to answer "no provider was selected" with the
    parent process configuration. That answer is not a provider: the
    parent process carries a MODEL (``ANTHROPIC_MODEL``) but no
    ``ANTHROPIC_BASE_URL``, so the child process resolves the ENDPOINT
    from its own ``~/.claude/settings.json`` — which on this fleet points
    at the CC Switch proxy. The child therefore ran against one provider
    while the model named another.

    Claude Code's own precedence makes this certain: ``--settings`` >
    ``~/.claude/settings.json`` > the process environment. A model in the
    process environment and an endpoint in the user's settings file is
    exactly the pair that cannot be reconciled, so the dispatch must not
    create it. There is no safe "degraded" answer here — the call either
    has an endpoint that owns the model, or it must not run.

    Returns the exception rather than raising it, so the ``raise`` stays
    visible at the call site — same contract as
    :func:`_scene_chain_unavailable`.
    """
    scene = diag.get("scene")
    provider_priority = list(diag.get("provider_priority") or [])
    excluded = list(diag.get("excluded") or [])
    message = (
        f"No provider is available for this call and no endpoint was "
        f"pinned: scene={scene!r}, "
        f"provider_priority={provider_priority!r}, "
        f"excluded={excluded!r}, "
        f"scene_diag={diag!r}. Not dispatching: a model without an "
        f"endpoint of its own lets the child process resolve the "
        f"endpoint from its own settings (~/.claude/settings.json), "
        f"which is a DIFFERENT provider than the model that was asked "
        f"for. Select a provider, or pass an explicit base_url."
    )
    if event_logger is not None:
        event_logger.error(
            "provider_unavailable",
            message,
            data={
                "scene": scene,
                "provider_priority": provider_priority,
                "excluded": excluded,
                "scene_diag": diag,
            },
        )
    return RuntimeError(message)


class ProviderSlotWaitExpired(RuntimeError):
    """A saturated pool was queued for longer than the slot wait, and the wait ran out.

    What this is NOT
    ----------------
    It is not a failed dispatch, and no caller may record one from it. The
    call never reached a provider: nothing was sent, nothing was refused,
    and no evidence exists that anything is wrong with the work. What
    happened is that every provider this scene approves was at its local
    concurrency cap for longer than ``PROVIDER_SLOT_WAIT_SEC``, and the
    caller would rather have its slot back than keep holding whatever it
    was holding while it sleeps.

    Why a distinct type
    -------------------
    Because the layers above have to treat it as a *signal* rather than a
    verdict, and the only way to guarantee that is for the signal to be
    something they cannot catch by accident. Every generic
    ``except Exception`` between here and the verification gate would
    otherwise turn this into a ``FAILED`` verdict — the one thing this
    ticket exists to prevent. It is a sibling of :class:`RuntimeError`, not
    of :class:`ApiError`, so the provider-fallback machinery does not
    exclude a provider and walk to the next one: no provider failed, and
    excluding the whole tier would make the next attempt no better off.

    Who catches it
    --------------
    The verification fan-out. It releases both capacity gates (the
    ``finally`` already there does it) and puts the verification point back
    on the queue, so a point that could not get a slot is re-queued rather
    than failed. A caller with no such concept sees the exception like any
    other dispatch error, which is strictly better than the unbounded wait
    it replaces.
    """

    def __init__(
        self,
        message: str,
        *,
        scene: str,
        waited_sec: float,
        rounds: int,
        bound_sec: float,
        candidates: Optional[List[str]] = None,
        requested_sec: Optional[float] = None,
    ):
        super().__init__(message)
        self.scene = scene
        #: How long the point was actually asleep holding its gates — the
        #: elapsed time the bound is measured on.
        self.waited_sec = float(waited_sec)
        self.rounds = int(rounds)
        self.bound_sec = float(bound_sec)
        self.candidates = list(candidates or [])
        #: How long the queue asked to wait, which is a different number and
        #: is not what expired. Kept because it is the one that explains the
        #: round count, and because the two diverge whenever a step was cut
        #: short by a wake.
        self.requested_sec = (
            float(requested_sec) if requested_sec is not None else None
        )

    def to_dict(self) -> dict:
        return {
            "type": "provider_slot_wait_expired",
            "scene": self.scene,
            "waited_sec": round(self.waited_sec, 1),
            "requested_sec": (
                round(self.requested_sec, 1)
                if self.requested_sec is not None else None
            ),
            "rounds": self.rounds,
            "bound_sec": self.bound_sec,
            "candidates": self.candidates,
            "message": str(self),
        }


class SettingsTemplateMissing(RuntimeError):
    """The ``--settings`` template is gone AND this instance never read one.

    What happened (observed once)
    ------------------------------
    ``SubagentConfig.write_tmp_settings`` puts the template in a fresh
    ``private_dir()`` (``~/.pdt-scratch/pdt-subagent-*/``). Anything
    that sweeps that root — a boot-time cleaner, another run's TTL, an
    operator's ``rm`` — takes the template with it. The dispatch then
    forwarded the now-dangling path verbatim::

        claude ... --settings /Users/…/pdt-subagent-vw_xtnmf/subagent_settings_<uuid>.json

    The CLI validates ``--settings`` *before* any model call, so it
    died in 0.2s with ``Error: Settings file not found`` on stderr and
    no assistant text — which the read loop could only report as
    ``Claude sub-process exited without assistant text``. That message
    points at the provider and at the model; the fault is a local file
    that was swept. One task died, and four downstream tasks stalled
    behind it.

    Why the raise, rather than "just run without ``--settings``"
    -----------------------------------------------------------------
    Because the template carries the sub-agent's guardrails: the
    ``PreToolUse``/``PostToolUse`` hooks and the ``PDT_*`` env block
    that ``file_lock_broker`` and the Edit/Write containment guard read.
    Starting without it is a sub-agent with no hook and no lock broker,
    running normally — the exact failure this repo already names as the
    worse outcome in ``claude_sandbox.py`` ("a sandbox that quietly
    disables itself is the worse outcome"). A loud error beats an
    invisible, permanent hole in the guardrail, so the missing template
    is reported as an error that names the path it could not find.

    Why ``RuntimeError``, and not ``ApiError`` (this is load-bearing)
    -----------------------------------------------------------------
    The provider-fallback handler in ``_query_internal_m1`` is an
    ``except ApiError``, and on a hit it does three things: excludes the
    provider, calls ``_park_provider_after_error`` to sideline it for a
    cooldown, and re-dispatches with ``_call(excluded=...)``. For this
    fault that is wrong three times over:

      1. The next provider dies identically. The template is gone for
         the whole process, not per provider, so the fallback converts
         one 0.2s corpse into one per provider in the scene chain.
      2. It parks a *healthy* provider. A swept local file is evidence
         of nothing about the endpoint, so the cooldown is a lie that
         outlives the run and pushes later work off a working provider.
      3. It hides the cause. Each hop re-reads as "provider N failed",
         and the one true line — which path was missing — never reaches
         the log the operator is reading.

    So it is a sibling of :class:`RuntimeError`, the same deliberate
    choice as :class:`ProviderSlotWaitExpired`: it must fall through to
    the ``except Exception`` arm that logs and re-raises, with the
    missing path in the message, instead of being converted into a
    provider rotation. ``_run_interactive_resilient`` retries only
    :class:`EmptyResponseError`, so this propagates on the first raise
    rather than being retried.

    Who catches it
    --------------
    The task layer, as a named failure that says which file to look at.
    When the template *was* readable at least once on this instance the
    cached copy in ``self._settings_template_cache`` heals the dispatch
    and this never fires; it is the no-cache fallback for an instance
    whose very first read came up empty.
    """

    def __init__(self, message: str, *, path: str):
        super().__init__(message)
        #: The dangling template path, verbatim, so the caller can act on
        #: it without parsing the message.
        self.path = path


def _slot_wait_expired(
    scene: str,
    waited_sec: float,
    rounds: int,
    bound_sec: float,
    candidates: Optional[List[str]] = None,
    event_logger: Optional[object] = None,
    requested_sec: Optional[float] = None,
) -> ProviderSlotWaitExpired:
    """Build (and log) the give-up signal for a queue that outlived its bound.

    Returns the exception rather than raising it, so the ``raise`` stays
    visible at the call site inside the queue loop — the reader of that loop
    sees exactly where a VP gives its slot wait up, which is the one place
    the difference between "waiting" and "working" is unambiguous.

    Logged to both sinks for the same reason as
    :func:`_scene_chain_unavailable`: the module logger is always present,
    and the structured ``event_logger`` is what the plan's execution log and
    the operator dashboard read. Before the verification call sites started
    passing a logger, the second one did not exist on this path at all.
    """
    listed = list(candidates or [])
    # ``:g`` rather than ``:.0f``: the figure is configurable, so a bound of
    # 0.2s must not read as "0s" in the one message that exists to say which
    # bound fired.
    message = (
        f"Scene {scene!r} held its slot wait for {waited_sec:g}s over "
        f"{rounds} rounds for "
        f"a free provider slot and none of {listed} handed one back; the "
        f"bound is {bound_sec:g}s (PROVIDER_SLOT_WAIT_SEC). Handing the "
        f"slot wait back rather than holding a capacity slot while asleep — "
        f"this is not a failed dispatch and must not be recorded as one."
    )
    exc = ProviderSlotWaitExpired(
        message,
        scene=scene,
        waited_sec=waited_sec,
        rounds=rounds,
        bound_sec=bound_sec,
        candidates=listed,
        requested_sec=requested_sec,
    )
    payload = exc.to_dict()
    logger.warning("[PROVIDER SLOT WAIT EXPIRED] %s", message)
    if event_logger is not None:
        event_logger.warning(
            "provider_slot_wait_expired", message, data=payload,
        )
    return exc


# Project-specific guardrails: a sub-agent may only Edit/Write inside its own
# project_dir (plus the shared plans/ directory and the system temp dir).
# This is a *containment* rule, not a formal-repo-specific one: verification
# self-heal sub-agents used to edit whatever ``project_dir`` pointed at — when
# that was the production repo the sub-agent rewrote production code
# (2026-08-26 VP-023 incident: 17 files modified in the formal checkout).
# With containment, pointing project_dir at a dev checkout (a dev checkout)
# guarantees the sub-agent physically cannot touch the formal repo.
# Paths may be overridden via environment variables for testing or
# non-standard layouts.  When the env var is unset we resolve the
# default against THIS file's location (``backend/coding_tool.py``)
# so the hook works in any clone (formal repo, exec repo, CI
# checkout, container).  The previous hardcoded
# ``<repo-root>`` default
# would silently mis-direct the hook on any other machine.
_THIS_DIR = Path(__file__).resolve().parent
_REPO_ROOT = _THIS_DIR.parent
_FORMAL_REPO_PATH = Path(os.environ.get(
    "PDT_FORMAL_REPO_PATH", str(_REPO_ROOT)
)).resolve()


def _plan_context_env() -> dict:
    """The plan context the coding agent's settings payload carries.

    **One fact: the plan's id.**  The plans root is deliberately not
    among them.

    The executor already put the whole plan context into the
    environment — ``cli.py`` does ``os.environ.update(plan_env(plan_id,
    plan_dir.parent))`` with an absolute root, before it starts
    anything — so every process below the executor inherits it, and the
    sub-agent gets it for free.  Writing the root into the settings
    payload as well bought nothing and cost something: the payload's
    ``env`` is applied to the child environment, so it *overrides* what
    the child inherited.  It therefore stamped the **backend's** view of
    the root — the one this module resolved at import time — onto any
    process that ran this code, including a test run in a worktree that
    had no business writing into the production tree at all.

    The plan's id is kept because it is a fact about *which* plan this
    is, and a child that does not know it cannot derive the plan's
    directory.  The root is not a fact about the plan; it is a fact
    about where the plans live, and every process that needs it already
    has it in the environment it was started with.
    """
    return plan_env(os.environ.get(PLAN_ID_ENV), None)

# PreToolUse hook that enforces "edit inside your own project_dir only",
# and then asks the file-lock broker for the file before allowing it.
#
# Stage 1 — containment. Allows Edit/Write when the target path is inside
# any of:
#   * PDT_PROJECT_DIR  — the sub-agent's own checkout (e.g. a dev checkout)
#   * PDT_PLANS_DIR    — shared plan state files
#   * temp dirs       — /tmp, /private/tmp, $TMPDIR (scratch files)
# When PDT_PROJECT_DIR is empty (no cwd known) the hook falls back to the
# legacy behaviour: block writes to the checkout the backend runs from only.
#
# Stage 2 — the lock. Containment answers "may this edit ever happen"; the
# broker answers "may it happen *now*". Before this stage existed, the
# executor only locked the files a task had **declared**; a sub-agent that
# decided mid-task to touch an undeclared file wrote it holding nothing.
# The hook is the only place that sees the real target at the moment of
# the write, which is why the lock lives here.
#
# Only the project dir is brokered. plans/ and scratch space are shared
# state files with their own writers and their own contracts; pulling them
# into a project-file lock would serialise unrelated machinery against
# sub-agents for no gain.
#
# Degradation is deliberate and asymmetric. A *busy* file blocks the edit
# (exit 2, message on stderr) because waiting is exactly what the caller
# should do. An *unreachable* broker allows the edit with a warning: the
# executor having died is not the sub-agent's fault and must not brick it.
# The honest limit of this stage is that a hook killed while queued (by a
# harness-level hook timeout shorter than the wait) degrades to
# fail-open — which is why the declared-file locks are taken inside the
# executor, where no hook timeout applies.
#
# Stage 3 — the read-only task. Containment answers "may this edit ever
# happen"; the broker answers "may it happen *now*"; this one answers "was
# this task ever supposed to write at all".
#
# A task's ``files_to_modify`` is a contract, and until 2026-10-17 nothing
# enforced it at the point of the write. A task that declared nothing (or
# only a sentinel) got its claim set re-derived by sweeping its own prose
# for file names — per task, so two undeclared siblings produced DISJOINT
# guessed sets, the conflict graph read that as "no overlap", and the two
# ran concurrently while touching the same files. The graph orders declared
# claims, so a wrong claim set is not a missed warning, it is a wrong
# schedule; the broker was left to serialise the resulting pile-up one
# unordered acquire at a time, which is how two siblings each holding A and
# wanting B deadlocked.
#
# So the declaration is now checked where it is spent. When it is not a
# concrete list of paths, the task is read-only and this hook says so on
# every write. The environment variable is stamped per task (never a
# process-wide setting), so a read-only sibling does not constrain a task
# that did declare its files — and, because the refusal happens before the
# broker acquire, it leaves no lock row behind.
#
# Stage 4 — the declaration is the permission, not just the claim.
# Stage 3 answers "may this task ever write"; this one answers "may it
# write THIS file", and that is what makes the deadlock fix structural
# rather than probabilistic.
#
# The production incident this closes: two sibling tasks each declared one
# set of paths, and each set was disjoint, so the sorted pre-fetch at task
# start — which is the only ordering the executor can apply — had nothing
# to order. Both sub-agents then went on to write files OUTSIDE their
# declarations, and each such write was acquired here, one at a time, in
# the order the LLM happened to edit. That is textbook AB-BA, and it spun
# for 26 minutes against a 300s timeout that no one was going to sit
# through twice. Sorting cannot help: the executor only knows the declared
# set, and the actual touched set is not a subset of it. What closes it is
# making the touched set a SUBSET of the declared one — refuse the write
# instead of locking it. A task's lock set is then fixed before it runs,
# and there is no incremental acquisition left to interleave.
#
# ``PDT_ALLOWED_WRITE_FILES`` is stamped per task from the same context
# as ``PDT_READONLY_TASK`` (``usage_registry.current_task_allowed_files``)
# and holds the declaration verbatim. A task with no slip at all is not
# checked, which is what keeps the refiner's own queries and the
# verification agents — none of which run under a task scope — working.
#
# The hook script is written to a per-process tmpfile once and re-execed
# via ``python3 <file>``. This avoids the multi-line-inside-``python3 -c``
# quoting hazards that bit us in 2026-08-26 (newline-collapsed nested-if
# blew up under ``subprocess.run(..., shell=True)``).

#: The module that DECIDES a write.
#:
#: Both backends ask it: the claude hook through the launcher below, the
#: MiniMax Code plugin through its own hook.  One rule set, one set of
#: verdicts -- two rule sets is two verdicts, and the guard would mean
#: whatever the backend you happened to pick says it means.
_GUARD_DECISION_MODULE = (
    Path(__file__).resolve().parent / "verification_write_guard.py"
)

#: The launcher the claude backend installs as a PreToolUse hook.
#:
#: The RULES live in :data:`_GUARD_DECISION_MODULE`.  This script is the
#: carrier: it forwards the payload and the task's facts, and relays the
#: verdict (exit 0 allows the call, exit 2 refuses it, the reason goes to
#: standard error where the sub-agent reads it).
#:
#: It used to BE the rules -- an inline script carrying its own copy of
#: the containment, read-only, declaration and lock checks.  The MiniMax
#: Code plugin then ran a second copy of them, and the two backends could
#: disagree about the same write.
_EDIT_WRITE_FORMAL_REPO_GUARD_TEMPLATE = '''\
"""The Edit/Write guard the claude backend installs as a PreToolUse hook.

The DECISION is made by ``backend/verification_write_guard.py`` -- the
same module the MiniMax Code plugin runs, so the two backends cannot
drift apart.  This script is only the carrier: it hands the decision the
payload and the task's facts, and it relays the verdict.

The variables the decision reads, and the ones this script forwards:
"PDT_PROJECT_DIR", "PDT_FORMAL_REPO_PATH", "PDT_PLANS_DIR",
"PDT_READONLY_TASK", "PDT_ALLOWED_WRITE_FILES", "PDT_DECLARED_MANIFEST_HASH",
"PDT_REPORT_PATH", "PDT_LOCK_BROKER", "PDT_LOCK_CLI", "PDT_LOCK_TASK_ID",
"PDT_UNDECLARED_WRITE_DIR", "PDT_LOCK_TIMEOUT".

The declaration is the PERMISSION, matched by COVERAGE (2026-12-21): a
directory entry is a CLAIM on the subtree it names, so "backend/app/db/"
covers "backend/app/db/schema.py" and NOT "backend/app/db2/x.py", while a
one-file claim covers exactly one file ("backend/a.py" never authorises
"backend/a.py.bak" or "backend/ab.py").

The rule itself lives in ``backend/file_claims.py`` -- the one place that
says what a claim covers -- and the DECISION module applies it, so this
carrier does not need a second copy of it: two copies of the rule drift,
and the drift shows up as permission.  (2026-12-23, base merge: the base
side kept an inline copy of the rule in this script, because at the time
the guard ran as a standalone process and could not import the backend
package.  The carrier makes that obsolete -- the decision module lives in
the package and CAN import it -- so the inline copy is gone and the
coverage rule is applied once, in the module both backends ask.)
"""

import os
import subprocess
import sys

#: Where the decision lives -- this checkout's own module, so the guard
#: cannot answer with another checkout's rules.
MODULE = __PDT_GUARD_MODULE__

#: The variables the decision reads.  Exactly these are forwarded, so the
#: decision sees the task's facts and nothing else.
DECISION_ENV = (
    "PDT_PROJECT_DIR",
    "PDT_FORMAL_REPO_PATH",
    "PDT_PLANS_DIR",
    "PDT_READONLY_TASK",
    "PDT_ALLOWED_WRITE_FILES",
    "PDT_DECLARED_MANIFEST_HASH",
    "PDT_REPORT_PATH",
    "PDT_LOCK_BROKER",
    "PDT_LOCK_CLI",
    "PDT_LOCK_TASK_ID",
    "PDT_UNDECLARED_WRITE_DIR",
    "PDT_LOCK_TIMEOUT",
)

#: What the decision needs from the interpreter's own environment: the
#: temporary root it decides "scratch space" by, and the home directory
#: it resolves "~" against.
INTERPRETER_ENV = ("PATH", "HOME", "TMPDIR", "LANG", "LC_ALL")


def main():
    try:
        payload = sys.stdin.read()
    except Exception:
        payload = ""
    # The write branch is this script's whole purpose, so it is the
    # default.  An explicit "--mode write" -- which is how the MiniMax
    # Code plugin calls the guard -- is forwarded unchanged.
    args = list(sys.argv[1:]) or ["--mode", "write"]
    env = {}
    for name in DECISION_ENV + INTERPRETER_ENV:
        value = os.environ.get(name)
        if value is not None:
            env[name] = value
    try:
        proc = subprocess.run(
            [sys.executable, MODULE] + args,
            input=payload,
            capture_output=True,
            text=True,
            env=env,
        )
    except Exception as exc:
        # A guard that cannot answer must not answer "yes".
        print("[pdt] the write guard failed (" + type(exc).__name__
              + "); refusing the edit.", file=sys.stderr)
        sys.exit(2)
    if proc.stdout:
        sys.stdout.write(proc.stdout)
    if proc.stderr:
        sys.stderr.write(proc.stderr)
    # The decision answers 0 or 2.  Anything else is a decision that did
    # not answer, and that must not answer "yes" either.
    sys.exit(0 if proc.returncode == 0 else 2)


main()
'''

_EDIT_WRITE_FORMAL_REPO_GUARD_SRC = _EDIT_WRITE_FORMAL_REPO_GUARD_TEMPLATE.replace(
    "__PDT_GUARD_MODULE__", repr(str(_GUARD_DECISION_MODULE))
)


def _materialise_guard_script(path: Path) -> None:
    """Write the guard script so a reader can never see it half-written.

    The reader is a ``python3 <path>`` subprocess, and EVERY process that
    imports this module re-materialises the same tmpfile
    (``_EDIT_WRITE_FORMAL_REPO_GUARD`` is built at module level, below).
    An in-place ``write_text`` truncates before it writes, so a hook that
    starts inside that window executes a 0-byte script: no output, exit 0
    -- the guard silently allows the edit it exists to refuse.

    Measured on CI (run 39014769298, shard root-4): one read-only refusal
    test got exit 0 with empty stderr while another test's subprocess
    imported ``agent`` -> ``coding_tool`` and rewrote this path.
    ``os.replace`` is atomic on POSIX, so a reader sees either the
    previous complete script or the new complete one.

    The scratch name carries the pid AND a per-write unique id. The pid
    alone is not enough, because a process is not the same thing as a
    writer: a parallel test run has several processes, but ONE process
    can also have several writers at once (the repository's own
    concurrency test re-materialises this script from threads). Two
    writers that share a scratch path do not merely tidy up badly --
    writer B truncates the file writer A is about to publish, so A can
    publish a half-written guard (readers then see a 0-byte script, the
    exact CI symptom above) and B afterwards finds its scratch file
    already renamed away (``FileNotFoundError``).

    So every write owns its scratch path: pid to keep writers of
    different processes apart, plus a unique id so two writers inside
    one process never collide. The publish stays ``os.replace``, which
    is what makes "a reader never sees a half-written script" true. No
    lock is used: uniqueness plus an atomic replace is the guarantee,
    and locking would serialise the writes instead of fixing them.

    Because every write now has a name of its own, a write that FAILS
    would strand a scratch file nobody will ever collect -- the old
    pid-only name could strand at most one. So a failed write removes
    its own scratch file and re-raises; the published path keeps the
    previous complete script either way.
    """
    tmp = path.with_name(
        path.name + "." + str(os.getpid()) + "." + uuid.uuid4().hex + ".tmp"
    )
    try:
        tmp.write_text(_EDIT_WRITE_FORMAL_REPO_GUARD_SRC, encoding="utf-8")
        os.replace(tmp, path)
    except BaseException:
        try:
            tmp.unlink()
        except OSError:
            pass
        raise


def _ensure_guard_hook_path() -> Path:
    """Materialise the containment guard script to a stable tmpfile and
    return its path. Created lazily on first call, then cached per
    process; the write itself is atomic because other processes rewrite
    the same path -- see :func:`_materialise_guard_script`.

    The name carries a digest of the module the launcher points at.  The
    launcher names an ABSOLUTE path (the checkout that materialised it),
    so one shared name would let two checkouts overwrite each other's
    launcher -- and a guard that answers with another checkout's rules is
    a second set of rules.
    """
    global _GUARD_HOOK_PATH
    if _GUARD_HOOK_PATH is not None:
        return _GUARD_HOOK_PATH
    digest = hashlib.sha256(
        str(_GUARD_DECISION_MODULE).encode("utf-8")
    ).hexdigest()[:8]
    p = (
        Path(tempfile.gettempdir())
        / ("pdt_edit_write_containment_guard-%s.py" % digest)
    )
    _materialise_guard_script(p)
    _GUARD_HOOK_PATH = p
    return p


_GUARD_HOOK_PATH: Optional[Path] = None  # initialised lazily above


def _stamp_readonly_task(settings_data: dict, lock_task_id: Optional[str]) -> None:
    """Tell this sub-agent's guard hook that its task is read-only (2026-10-17).

    The file-declaration contract, enforced at the write: a task whose
    ``files_to_modify`` is not a concrete list of paths may not Edit/Write
    anything. The executor computes that verdict and binds it to the
    per-task context (``usage_registry.plan_usage_context(task_read_only=
    ...)``); this turns it into the env var the guard script reads.

    Extracted from the settings assembly so the seam can be tested without
    spawning a CLI. It is the ONLY place ``PDT_READONLY_TASK`` is set.

    Two guards, both deliberate:

    * ``lock_task_id`` must be set. The stamp rides a task context, so a
      call made outside one — the refiner's own queries, the verification
      sub-agents — is never marked. That makes the no-task case fail
      OPEN, matching this hook's existing asymmetric degradation: a false
      refusal bricks a task that was going to succeed, a missed refusal is
      merely the status quo.
    * it never CLEARS the key. ``settings_data`` is rebuilt per dispatch
      from the pristine template (``_settings_template_cache`` holds the
      pre-mutation copy), so a read-only task cannot leak the stamp onto
      the next task that shares this process.
    """
    if not lock_task_id:
        return
    if current_task_is_readonly():
        settings_data["env"]["PDT_READONLY_TASK"] = "1"


def _stamp_report_path(
    settings_data: dict, lock_task_id: Optional[str]
) -> None:
    """Hand this sub-agent the ONE file it is still allowed to write (2026-10-19).

    The report deliverable. A report task declares no ``files_to_modify``,
    so ``_stamp_readonly_task`` marks it read-only and the guard refuses
    every Edit / Write -- the exact Write that produces its report
    included. This stamp is the other half: the single path the guard
    lets through before the read-only refusal, so "read-only" means
    "changes no source file", not "cannot do its job".

    Sits next to ``_stamp_readonly_task`` and ``_stamp_allowed_write_files``
    for the same reason they do — the seam is otherwise only reachable by
    spawning a CLI, and a seam nobody can reach is a seam nobody tests.

    The same two guards apply, and for the same reasons:

    * ``lock_task_id`` must be set. The path is a task's permission; the
      refiner's own queries and the verification sub-agents run without a
      task and must keep the plain read-only refusal.
    * it never CLEARS the key: ``settings_data`` is rebuilt per dispatch
      from the pristine template, so one report task cannot leak its
      carve-out onto the next task sharing this process.

    ``None`` (a code task) leaves the key ABSENT rather than writing
    ``""``. An empty string would be read by the guard as "no report
    path issued" anyway, but an absent key is what makes "this sub-agent
    was never told about a report" distinguishable from "the report
    path happened to be blank".
    """
    if not lock_task_id:
        return
    report_path = current_task_report_path()
    if report_path:
        settings_data["env"]["PDT_REPORT_PATH"] = report_path


def _stamp_allowed_write_files(
    settings_data: dict, lock_task_id: Optional[str]
) -> None:
    """Hand this sub-agent the task's declaration as a permission slip
    (2026-10-19).

    ``PDT_READONLY_TASK`` answers "may this task ever write"; this answers
    "may it write exactly these", and the guard enforces it before taking
    any lock. Together they make the touched set a subset of the declared
    set, which is what fixes a task's lock set before it runs — the
    structural half of the deadlock fix (the other half being the
    broker's wait-for cycle detector).

    Extracted next to :func:`_stamp_readonly_task` for the same reason
    that one was: the seam is otherwise only reachable by spawning a CLI,
    and a seam that can only be tested end-to-end is a seam nobody tests.

    Three guards, all deliberate:

    * ``lock_task_id`` must be set, exactly as for the read-only stamp.
      A slip is a task's permission; without a task there is nothing to
      permit, and the refiner's own queries and the verification
      sub-agents run without one.
    * ``None`` (no slip issued) leaves the key ABSENT rather than
      writing ``[]``. An empty list would read as "this task may touch
      nothing" and refuse every write — including the ones a read-only
      stamp is already there to explain properly.
    * it never CLEARS the key, for the same reason the read-only stamp
      does not: ``settings_data`` is rebuilt per dispatch from the
      pristine template.
    * ``PDT_DECLARED_MANIFEST_HASH`` rides along with the slip and is
      gated by exactly the same ``allowed is not None``: a hash of
      nothing would claim a declaration that was never issued, and the
      guard would stamp it into every refusal marker.
    """
    if not lock_task_id:
        return
    allowed = current_task_allowed_files()
    if allowed is not None:
        settings_data["env"]["PDT_ALLOWED_WRITE_FILES"] = json.dumps(allowed)
        # The declaration's own identity, so a refusal can name WHICH
        # declaration was in force when the task reached outside it. Two
        # attempts that reach for two different files may be two halves
        # of one slowly-repaired declaration, or two unrelated sloppiness
        # — and today the marker's path is the only thing recorded, so
        # the executor cannot tell them apart. Sorted so the hash is a
        # function of the declaration as a SET: the declaration is a set
        # of files, so the order the planner happened to emit them in
        # must not read as a different declaration. NOT resolved: the
        # guard's matching is lexical, so resolving here would hash
        # something the guard never compared against.
        manifest = "\n".join(sorted(str(x) for x in allowed))
        settings_data["env"]["PDT_DECLARED_MANIFEST_HASH"] = (
            hashlib.sha256(manifest.encode()).hexdigest()[:16]
        )


def _stamp_plan_mode(settings_data: dict, plan_mode: Optional[str]) -> None:
    """Tell this sub-agent's child which mode the plan runs in (2026-11-18).

    A plan may declare that it runs in ``test`` mode: the pipeline is
    exercised, but the run must not touch anything real.  The child has
    to be told, because a child that does not know runs for real --
    which is the one outcome a ``test`` plan must never produce.

    The channel is the ``--settings`` payload's ``env``, not the
    process environment: the CLI folds its settings scopes into
    ``process.env`` late enough to win over what the child inherited,
    so a value written here is the value the child sees.

    Three guards, all deliberate:

    * **no mode means no key.**  ``None`` (and an empty string) leave
      the key ABSENT rather than writing ``""`` or ``production``: an
      ordinary coding task is not part of a plan, and must not be told
      it runs in a mode it was never given.  An absent key is also what
      makes "this sub-agent was never told" distinguishable from "the
      mode happened to be blank".

    * **the value is resolved, never passed through.**  A mode nobody
      recognises becomes ``production`` -- the mode that must be safe
      to assume -- by :func:`plan_mode.resolve_mode`, the one parser in
      the codebase.  A child must never see a value its siblings would
      read as something else.

    * it never CLEARS the key: ``settings_data`` is rebuilt per dispatch
      from the pristine template, so one dispatch's mode cannot leak
      onto the next one sharing this process.

    Extracted next to :func:`_stamp_readonly_task` for the same reason
    that one was: the seam is otherwise only reachable by spawning a
    CLI, and a seam nobody can reach is a seam nobody tests.
    """
    if plan_mode is None:
        return
    if isinstance(plan_mode, str) and not plan_mode.strip():
        return
    resolved, _is_fallback = resolve_mode(plan_mode)
    env = settings_data.setdefault("env", {})
    env[PLAN_MODE_ENV] = resolved


def _build_guard_hook() -> Dict[str, str]:
    """Return the PreToolUse matcher dict for the Edit|Write guard."""
    return {
        "type": "command",
        "command": f"python3 {_ensure_guard_hook_path()}",
    }


# Kept as a string for backwards-compat callers (tests import
# ``_EDIT_WRITE_FORMAL_REPO_GUARD``). New code should use
# ``_build_guard_hook()``.
_EDIT_WRITE_FORMAL_REPO_GUARD = _build_guard_hook()["command"]


# 2026-09-24: ``ProviderSpec`` / ``PROVIDER_REGISTRY`` REMOVED.
#
# They existed to map a local kebab-case *provider id* onto the row label
# the provider has in CC Switch (``cc_switch_name``). That indirection
# bought nothing: scene routing already matches providers by REGEX OVER
# THEIR NAMES (``provider_routing.yaml``), so the name *is* the identity.
# Carrying a second, locally-invented key alongside it meant every name
# had to be declared twice — once in ``_base.yaml`` as an id, once in the
# DB — and the two could drift while both looked authoritative.
#
# There is now exactly one way to name a provider: the name it has in CC
# Switch. Nothing in this repository invents provider ids.


def _format_cap_seconds(value: float) -> str:
    """Render a wall cap for a human-readable log line.

    A whole cap stays whole (``2700.0`` -> ``2700``) because that is
    the number the operator configured and the number they will read
    back.  A fractional cap keeps up to three decimals instead of
    being rounded to a whole second, because ``0.4`` rounded to
    ``0`` would put ``0s`` in the log — a cap of zero seconds, which
    never existed.

    The ``rstrip`` pair is safe for round numbers: the decimal point
    stops the first strip, so ``100.000`` -> ``100.`` -> ``100`` and
    never ``1``.
    """
    return f"{float(value):.3f}".rstrip("0").rstrip(".")


class _QueryProgressReporter:
    """Heartbeat for a dispatch that is waiting (2026-11-01).

    ``_query_json_internal`` dispatches an LLM call and writes NOTHING
    while it waits.  A plan whose directory mtime has not moved is
    therefore ambiguous: the round may be alive and waiting on a
    provider, or the worker may be wedged.  From the outside the two
    cannot be told apart, and the difference is what decides whether a
    plan gets declared dead.

    This reporter breaks the tie from the inside.  It writes one
    ``coding_query_progress`` line per interval into the same
    ``execution.log`` the run already uses::

        coding_query_progress elapsed_sec=120 scene=verification prompt_chars=154321

    so the gap between two lines is bounded and "is it still there?"
    is answerable from the log.

    The contracts:

    * ``logger is None`` starts NO thread and writes nothing.  A tool
      without a logger must not grow a background thread just because
      it was wired up.  The ONE exception is a dispatch that carries a
      wall cap: the cap needs a timer of its own, so a capped dispatch
      grows a thread even with no logger — it just writes nothing.
    * The interval is bounded on both sides — 1 s .. 120 s — so the
      heartbeat can neither flood the log nor go quiet for longer than
      the cap allows.  The default is 60 s and
      ``PDT_CODING_QUERY_PROGRESS_SECONDS`` moves it.
    * ``__exit__`` stops the thread and joins it, so the reporter never
      outlives the dispatch it is reporting on.

    2026-11-01 — the WALL CAP
    -------------------------
    A heartbeat says "still here".  It does not say "and I will stop
    here".  A dispatch could keep a healthy heartbeat for hours, so the
    reporter grew a second duty: when the dispatch has been in flight
    for longer than ``wall_cap_seconds``, the reporter ends it — it
    writes ``coding_query_wall_timeout`` and calls
    ``on_wall_timeout``, which is the tool's kill path.

    The cap is ``None`` for every dispatch that did not ask for one,
    and a ``None`` cap changes nothing at all: no timer, no kill, no
    event.
    """

    #: Environment variable that moves the interval.
    ENV_INTERVAL = "PDT_CODING_QUERY_PROGRESS_SECONDS"
    #: Used when neither the caller nor the environment says otherwise.
    DEFAULT_INTERVAL_SEC = 60.0
    #: The heartbeat may never be rarer than this.
    MAX_INTERVAL_SEC = 120.0
    #: …nor busier than this.
    MIN_INTERVAL_SEC = 1.0
    #: The event name written into the log.
    EVENT_NAME = "coding_query_progress"
    #: The rendered prefix, so the line is greppable the way the other
    #: query events are.
    EVENT_PREFIX = "[CODING_QUERY_PROGRESS]"
    #: The phase a heartbeat belongs to, when the caller names none.
    DEFAULT_PHASE = "elapsed"
    #: The event name written when the wall cap fires.
    EVENT_WALL_TIMEOUT = "coding_query_wall_timeout"
    #: How long ``stop()`` waits for the thread to finish.
    JOIN_TIMEOUT_SEC = 2.0

    def __init__(
        self,
        logger,
        *,
        tool=None,
        scene: str = "",
        interval: Optional[float] = None,
        wall_cap_seconds: Optional[float] = None,
        on_wall_timeout=None,
        phase: Optional[str] = None,
        clock: Optional[Any] = None,
    ):
        self.logger = logger
        self.phase = phase if phase is not None else self.DEFAULT_PHASE
        # The clock is injectable so a test can decide what "elapsed"
        # means without waiting for it.
        self._clock = clock if clock is not None else time.monotonic
        self.tool = tool
        self.scene = scene or ""
        self.interval = self._resolve_interval(interval)
        self.wall_cap_seconds = self._resolve_wall_cap(wall_cap_seconds)
        self._on_wall_timeout = on_wall_timeout
        self._wall_timeout_fired = False
        self._wall_timeout_elapsed = 0.0
        self._wall_lock = threading.Lock()
        self._prompt_chars: Optional[int] = None
        # The tool's view of the prompt is read ONCE, here: a second
        # dispatch on the same tool must not be able to change what
        # this reporter says about the one it is reporting on.
        self._tool_prompt_chars = (
            int(getattr(tool, "current_prompt_chars", 0) or 0)
            if tool is not None
            else 0
        )
        self._stop = threading.Event()
        self._thread: Optional[threading.Thread] = None
        self._started_at = 0.0

    # -- the interval ---------------------------------------------------

    @classmethod
    def _resolve_interval(cls, interval: Optional[float]) -> float:
        """The effective interval, clamped to the allowed band.

        The caller's value wins over the environment, and the clamp is
        applied to whichever won — the knob moves the interval, it
        does not lift the bound.  A value that is not a number falls
        back to the default rather than to a crash inside a dispatch.
        """
        if interval is None:
            raw = os.environ.get(cls.ENV_INTERVAL)
            if raw is not None and str(raw).strip():
                try:
                    interval = float(str(raw).strip())
                except (TypeError, ValueError):
                    interval = None
        if interval is None:
            interval = cls.DEFAULT_INTERVAL_SEC
        try:
            interval = float(interval)
        except (TypeError, ValueError):
            interval = cls.DEFAULT_INTERVAL_SEC
        if not math.isfinite(interval):
            # ``nan`` compares False against every bound and would slip
            # through the clamps below; a NaN timeout also makes the
            # wait return at once, which would turn the heartbeat into
            # a busy loop.
            interval = cls.DEFAULT_INTERVAL_SEC
        if interval > cls.MAX_INTERVAL_SEC:
            interval = cls.MAX_INTERVAL_SEC
        if interval < cls.MIN_INTERVAL_SEC:
            interval = cls.MIN_INTERVAL_SEC
        return interval

    # -- the wall cap ----------------------------------------------------

    @staticmethod
    def _resolve_wall_cap(wall_cap_seconds: Optional[float]) -> Optional[float]:
        """The effective wall cap, or ``None`` for "no ceiling".

        A cap that is not a number, or that is not positive, is treated
        as "no opinion" rather than as a cap: a zero cap would kill
        every dispatch on its first tick, and a cap that cannot be
        parsed must not take the dispatch down with it.
        """
        if wall_cap_seconds is None:
            return None
        try:
            cap = float(wall_cap_seconds)
        except (TypeError, ValueError):
            return None
        if cap <= 0:
            return None
        return cap

    @property
    def wall_timeout_fired(self) -> bool:
        """True once the wall cap has expired.

        The flag is set BEFORE the kill, so a dispatch that dies
        because of the cap can tell that the cap is why.
        """
        with self._wall_lock:
            return self._wall_timeout_fired

    @property
    def wall_timeout_elapsed(self) -> float:
        """How long the dispatch had been in flight when the cap fired."""
        with self._wall_lock:
            return self._wall_timeout_elapsed

    # -- the prompt it is reporting on -----------------------------------

    @property
    def prompt_chars(self) -> int:
        """Size of the prompt the in-flight dispatch is carrying.

        The tool owns the fact (it is the one dispatching), so the
        reporter asks it — once, at construction — and a caller that
        knows better can override it with :meth:`set_prompt_chars`.
        """
        if self._prompt_chars is not None:
            return self._prompt_chars
        return self._tool_prompt_chars

    def set_prompt_chars(self, count: int) -> None:
        """Record the size of the prompt this dispatch is carrying."""
        try:
            self._prompt_chars = max(0, int(count))
        except (TypeError, ValueError):
            self._prompt_chars = 0

    # -- the thread -----------------------------------------------------

    @property
    def thread(self) -> Optional[threading.Thread]:
        """The heartbeat thread, or ``None`` when none was started."""
        return self._thread

    def start(self) -> "_QueryProgressReporter":
        """Start the heartbeat.  Idempotent.

        A reporter with no logger starts no thread — UNLESS it carries
        a wall cap, which needs a timer of its own: a cap nobody can
        enforce is not a cap.
        """
        if self.logger is None and self.wall_cap_seconds is None:
            return self
        if self._thread is not None and self._thread.is_alive():
            return self
        self._stop.clear()
        self._started_at = self._clock()
        self._thread = threading.Thread(
            target=self._run,
            name="pdt-query-progress",
            daemon=True,
        )
        self._thread.start()
        return self

    def stop(self) -> None:
        """Stop the heartbeat and wait for the thread to finish."""
        self._stop.set()
        thread = self._thread
        if thread is not None and thread.is_alive():
            thread.join(timeout=self.JOIN_TIMEOUT_SEC)

    def _run(self) -> None:
        while not self._stop.is_set():
            if self._stop.wait(self._next_wait()):
                return
            if self._wall_cap_expired():
                self._fire_wall_timeout()
                return
            self._emit()

    def _elapsed(self) -> float:
        """How long the dispatch has been in flight, in seconds."""
        if not self._started_at:
            return 0.0
        return round(max(0.0, self._clock() - self._started_at), 1)

    def _next_wait(self) -> float:
        """How long to sleep before the next tick.

        The heartbeat interval, SHORTENED so that the tick lands on the
        cap: a 5 s cap with a 60 s heartbeat would otherwise be
        enforced a minute late, which is the difference between a
        ceiling and a suggestion.
        """
        wait = self.interval
        if self.wall_cap_seconds is not None:
            remaining = self.wall_cap_seconds - self._elapsed()
            wait = min(wait, max(0.0, remaining))
        return wait

    def _wall_cap_expired(self) -> bool:
        """True when the dispatch has outstayed its wall cap."""
        if self.wall_cap_seconds is None:
            return False
        return self._elapsed() >= self.wall_cap_seconds

    def _fire_wall_timeout(self) -> None:
        """End the dispatch: write the event, then kill the process group.

        The order matters.  The flag is set first, so a dispatch that
        dies because of the kill can tell that the cap is why; the
        event is written before the kill, so the log says WHY the
        dispatch died rather than only that it died.
        """
        elapsed = self._elapsed()
        with self._wall_lock:
            if self._wall_timeout_fired:
                return
            self._wall_timeout_fired = True
            self._wall_timeout_elapsed = elapsed

        cap_text = _format_cap_seconds(self.wall_cap_seconds)
        try:
            if self.logger is not None:
                self.logger.error(
                    self.EVENT_WALL_TIMEOUT,
                    f"coding query outstayed its wall cap "
                    f"({cap_text}s) and was killed",
                    data={
                        "scene": self.scene,
                        "prompt_chars": self.prompt_chars,
                        "cap_sec": self.wall_cap_seconds,
                        "elapsed_sec": round(elapsed, 1),
                    },
                )
        except Exception:
            # The event is best-effort: a logger that raised must not
            # stop the kill below from happening.
            pass

        if self._on_wall_timeout is not None:
            try:
                self._on_wall_timeout()
            except Exception:
                # Same: the kill is the load-bearing part, and the
                # dispatch's own failure path reports what happened.
                pass

    def _emit(self) -> None:
        if self.logger is None:
            return
        elapsed = self._elapsed()
        data = {
            "elapsed_sec": elapsed,
            "phase": self.phase,
            "scene": self.scene,
            "prompt_chars": self.prompt_chars,
        }
        try:
            self.logger.info(
                self.EVENT_NAME,
                f"{self.EVENT_PREFIX} {json.dumps(data, ensure_ascii=False)}",
                data=data,
            )
        except Exception:
            # A heartbeat that raised would take the observability
            # down with it, and the dispatch must not care about the
            # log.  The next tick tries again.
            pass

    # -- context manager ------------------------------------------------

    def __enter__(self) -> "_QueryProgressReporter":
        return self.start()

    def __exit__(self, exc_type, exc, tb) -> bool:
        self.stop()
        return False

class CodingTool(ABC):
    """Abstract base class for AI coding tools."""

    # 2026-09-15 — ONE unified budget for every LLM call.
    #
    # ``query(..., timeout=N)`` REPLACES these windows rather than nesting
    # inside them: N becomes both the adaptive silence cap and the
    # wall-clock guard for that call. That is how healthy-but-slow calls
    # died early — e.g. ``timeout=60`` on the old per-VP supplement review turned
    # a working Vendor A response into 17/30 silent degradations on the
    # a production plan (CC Switch logged 100% provider success throughout: we
    # were aborting our own requests). Callers should therefore OMIT
    # ``timeout`` and inherit the defaults below; only add an explicit
    # value when an operation genuinely needs a SHORTER bound, and prefer
    # a named, documented constant over a magic number.
    DEFAULT_TOTAL_TIMEOUT = 900   # 15 min of stdout silence → watcher fires
    DEFAULT_IDLE_TIMEOUT = 1800   # 30 min without any stdout line → close pipe

    @abstractmethod
    def query(self, prompt: str, system_instruction: Optional[str] = None,
              retries: int = 3, timeout: Optional[int] = None,
              required_skills: Optional[list] = None) -> str:
        """
        Query the AI coding tool.

        Args:
            prompt: The prompt to send to the AI
            system_instruction: Optional system instruction
            retries: Number of retry attempts
            timeout: Optional timeout in seconds
            required_skills: The skills the task cannot be done without.
                A backend that cannot load one of them refuses the
                task by name instead of running it without.  ``None``
                means "nothing in particular", which is what every
                caller that says nothing has always meant.

        Returns:
            AI response as string
        """
        pass

    @abstractmethod
    def query_json(self, prompt: str, system_instruction: Optional[str] = None,
                 retries: int = 3, timeout: Optional[int] = None,
                 required_skills: Optional[list] = None) -> dict:
        """
        Query the AI coding tool and expect JSON response.

        Args:
            prompt: The prompt to send to the AI
            system_instruction: Optional system instruction
            retries: Number of retry attempts
            timeout: Optional timeout in seconds
            required_skills: The skills the task cannot be done without.
                A backend that cannot load one of them refuses the task
                by name instead of running the task without it.

        Returns:
            AI response as dict
        """
        pass

    def _apply_pdt_requirements(
        self,
        system_instruction: Optional[str],
        scene: Optional[str] = None,
    ) -> Optional[str]:
        """把部署级「操作者要求」注入到 system 提示的**最前**。

        统一入口：四个实现（Claude / Vendor C 的 ``query`` 与
        ``query_json``）都走这里，所以"注进去的那块"在任何一条路径上都是
        同一块 —— 逐个实现各写一遍，迟早有一处漏。

        scene 的取法：**per-call scene 优先**，否则回落到实例上的
        ``self.scene``，两者都没有时按 base 层注入（未知 scene 只吃 base，
        不报错）。Vendor C 没有 per-call scene 形参（签名不许变），所以它
        只读实例值。

        没有生效的要求文件时逐字节原样返回入参 —— 机制在没有要求文件时
        不该在 system 提示上留下任何痕迹，连一个多余换行都不加。
        """
        effective_scene = scene if scene is not None else getattr(self, "scene", None)
        return pdt_requirements.inject(system_instruction, effective_scene)

    @staticmethod
    def _estimate_tokens(text: Optional[str]) -> int:
        """Roughly estimate token count from text length.

        Uses a blended heuristic: English ~4 chars/token, CJK ~1.5 chars/token.
        Falls back to len/3 for mixed content. This is intentionally fast
        (no tiktoken dependency) and good enough for log diagnostics.

        2026-11-04 — 从 ``ClaudeCodingTool`` 上移到基类：日志钩子是所有
        provider 共用的观测点，长在子类上就别家 provider 用不了。

        2026-12-14 — 尺子本身搬进 ``harness.contract``：派发前的上下文上限
        检查和这里的日志诊断必须用同一个数字，否则「诊断说放得下、检查说
        放不下」两句都是真的，两句都不是依据。
        """
        return estimate_tokens(text)

    def _log_query_context(self, prompt: str, system_instruction: Optional[str],
                          phase: str = "query", scene: Optional[str] = None) -> None:
        """Log prompt + system context size in tokens for diagnostics.

        2026-11-04 — 从 ``ClaudeCodingTool`` 上移到基类，并带上**本轮生效的
        要求文件**。

        为什么上移：可见性是每个 provider 都需要的观测点，日志钩子原先只长
        在 ``ClaudeCodingTool`` 上 —— 别家 provider 想记同一件事就得再复制
        一遍，复制出来的版本迟早漏字段。

        为什么带 scene：注入用的是**本轮**的 scene。日志里的哈希必须与真正
        注入的那一块一致，否则"可见性"只是看着像可见。取法与注入一致：
        per-call scene 优先，否则回落到实例上的 ``self.scene``；基类没有
        ``scene`` 属性，所以用 ``getattr`` 回落而不是直接 ``self.scene``。

        没有生效的要求文件时**不写**那两个键 —— 不写一对空值，因为空值会被
        读成"生效了，只是空的"。
        """
        logger = getattr(self, "logger", None)
        if not logger:
            return
        prompt_tokens = self._estimate_tokens(prompt)
        sys_tokens = self._estimate_tokens(system_instruction)
        total_tokens = prompt_tokens + sys_tokens
        data = {
            "phase": phase,
            "prompt_tokens_est": prompt_tokens,
            "system_tokens_est": sys_tokens,
            "total_tokens_est": total_tokens,
            "prompt_chars": len(prompt),
            "system_chars": len(system_instruction) if system_instruction else 0,
        }

        effective_scene = scene if scene is not None else getattr(self, "scene", None)
        described = pdt_requirements.describe(effective_scene)
        if described:
            data["pdt_requirements_files"] = described.get("files", [])
            data["pdt_requirements_sha256"] = described.get("sha256", "")

        logger.info(
            f"coding_{phase}_context",
            f"Context size: prompt={prompt_tokens} sys={sys_tokens} total={total_tokens} tokens (~{len(prompt)} chars)",
            data=data,
        )


#: HTTP-ish statuses that mean "this provider cannot serve the call right
#: now, try another one" rather than "the request is wrong". 429 is the
#: rate-limit / quota case; 402 is a billing rejection; 503/529 are the
#: upstream-overloaded answers Anthropic-compatible gateways return.
_CAPACITY_ERROR_STATUSES = frozenset({"429", "402", "503", "529"})


def _is_mcode_refusal(exc: BaseException) -> bool:
    """True when ``exc`` is one of the MiniMax Code CLI's own refusals.

    A MiniMax refusal is a fact about an *account* — this account's
    budget is gone, or there is no account left to run on — and the
    claude capacity path answers a fact about a *provider*: it parks
    that provider for minutes and waits for it. An account that ran
    out is answered with another account, never with a wait on a
    provider that was never involved.

    The refusal therefore has to be recognised by its TYPE, before any
    wording is read. Its own message ("the MiniMax account ...
    refused: quota (usage limit reached)") says exactly what the
    claude text classifier reads as a provider quota exhaustion, so a
    wording guard would have to guess which backend a refusal came
    from — and would answer "claude 429" for every mcode refusal that
    happens to name a limit.

    The adapter is imported lazily, so that ``coding_tool`` does not
    pull the MiniMax adapter into its import graph. When the adapter
    cannot be imported there is no MiniMax refusal in flight either —
    the refusals are defined there — so the claude classification goes
    on unchanged rather than losing its own answer.
    """
    try:
        from harness.mcode import McodeProfileExhausted, McodeQuotaFailure
    except Exception:  # pragma: no cover - import cycle guard
        return False
    return isinstance(exc, (McodeProfileExhausted, McodeQuotaFailure))


def is_capacity_error(exc: BaseException) -> bool:
    """True when ``exc`` says the PROVIDER is unavailable, not the request.

    A caller that sees this must rotate providers (or retry later) —
    retrying the same provider with the same prompt cannot help.

    The MiniMax Code CLI's refusals are excluded here: they say that
    an *account* is empty, and the answer to that is another account,
    not a wait on a provider that was never involved. They are
    recognised by their type, before the message is read at all.
    """
    if _is_mcode_refusal(exc):
        return False
    status = str(getattr(exc, "status", "") or "").strip()
    if status in _CAPACITY_ERROR_STATUSES:
        return True
    try:
        from dynamic_provider_concurrency import looks_like_quota_exhaustion
    except Exception:  # pragma: no cover - import cycle guard
        return False
    return looks_like_quota_exhaustion(str(exc))


#: The scenes whose quota exhaustion is PARKED — waited out and resumed —
#: rather than failed.
#:
#: ``execution`` parks into the plan's ``tasks.json`` under
#: ``stop_reason="waiting_for_quota"``; the ``verification`` scene parks
#: into the plan's verification row under the same word.  Both scenes
#: have a reader that can pick the work up again, so both may answer
#: "the providers ran dry" with "stop here and come back".
#:
#: PRD, architecture and refine have NO such reader.  A park they cannot
#: resume is an unhandled exception wearing a park's coat, so their hard
#: caps stay visible through the
#: ``provider_quota_manual_topup_required`` log line instead.
#:
#: One list, read by the one gate that decides whether a fleet at a hard
#: cap may escalate (:func:`_raise_if_all_blocked_are_manual_topup`).
#: A second list would be a second answer to "who can be parked".
QUOTA_PARK_SCENES = frozenset({"execution", "verification"})

#: The reasons a scene can be unable to dispatch to that mean "the
#: provider side has no room right now" rather than "the routing
#: configuration is wrong".
#:
#: ``all_candidates_skipped`` is deliberately treated as a wait even
#: though it can also mean "the rules excluded every candidate": a wait
#: that ends in a recoverable ``waiting_for_quota`` is safer than an
#: immediate failure that strands everything downstream of the task, and
#: the reason travels in the log so an operator can tell the two apart.
#:
#: ``no_tier_match`` and ``chain_unresolved`` are NOT in here: they are
#: configuration errors, and waiting cannot fix a tier table that
#: approves nobody.
CAPACITY_WAIT_REASONS = frozenset({
    "all_candidates_skipped",
    "no_capacity",
})


def _is_capacity_chain_exhausted(exc: BaseException) -> bool:
    """Does ``exc`` say the provider chain ran out of budget?

    Two shapes, and they are the executor's own two shapes — the same
    pair :meth:`agent.AutonomousAgent._query_with_capacity_wait` waits
    on:

    * an :class:`ApiError` the capacity predicate recognises — the
      provider answered and said it had no room.  A capacity ApiError
      only ESCAPES a dispatch once the chain has nobody left to rotate
      to, so an escaping one IS the exhausted chain: the tool rotates
      through the chain first and only lets the refusal out at the end.
    * a :class:`SceneProviderUnavailable` whose reason is one of
      :data:`CAPACITY_WAIT_REASONS` — every provider the scene approves
      is parked or out of width.  The configuration reasons are not
      waits.

    Everything else is not a quota exhaustion, and the caller's own
    handling of it stands.
    """
    if isinstance(exc, SceneProviderUnavailable):
        return exc.reason in CAPACITY_WAIT_REASONS
    if isinstance(exc, ApiError):
        return is_capacity_error(exc)
    return False


def _quota_row_for(
    names: List[str],
    quota_map: Optional[Mapping[str, Any]],
):
    """The live reading for the first provider that HAS one.

    The first provider with a row, not the first provider: a chain
    member that CC Switch cannot meter must not hide the row of a
    member it can.  ``None`` when nobody has a reading, and the wait
    resolver answers that with the conservative default.
    """
    if not quota_map:
        return None
    for name in names:
        try:
            row = quota_map.get(name)
        except Exception:
            row = None
        if row is not None:
            return row
    return None


def quota_exhaustion_signal(
    exc: BaseException,
    *,
    providers: Optional[Iterable[str]] = None,
    quota_map: Optional[Mapping[str, Any]] = None,
) -> Optional[QuotaWaitExhausted]:
    """The typed "the provider chain ran out of budget" answer for ``exc``.

    ``None`` means "this is not a quota exhaustion" — the caller keeps
    its own handling of the failure.

    This is the ONE place a provider refusal becomes the typed
    exhaustion signal, and it is shared: the executor waits on the same
    signal (:meth:`agent.AutonomousAgent._query_with_capacity_wait`
    raises it) and the verification side parks on it
    (:func:`verification_loop._park_verification_round_for_quota`).  A
    second place that decided "this is a quota problem" would be a
    second answer to the same question, and the two would disagree the
    first time a provider said something new.

    The KIND and the LENGTH are read from the live quota reading and
    from nowhere else — never from the vendor's own wording.  A refusal
    that says "insufficient balance" is not a hard cap: the reading says
    which window ran out (and when it comes back), and a reading that
    cannot be read gets the conservative default and does NOT claim that
    a person has to act.  See :func:`capacity_wait.resolve_quota_wait`
    for the one classifier that decides it.

    Args:
        exc: The failure the dispatch raised.
        providers: The providers the chain is made of, when the caller
            knows them.  They are the names the reading is looked up
            under, and they are what the signal carries.
        quota_map: The live reading, provider name → quota row.  Passed
            in rather than fetched here, so this function does no I/O.

    Returns:
        The signal, or ``None`` when ``exc`` is not a quota exhaustion.
    """
    if isinstance(exc, QuotaWaitExhausted):
        # Already the typed answer.  It is passed through unchanged so
        # there is exactly ONE signal type in the product.
        return exc
    if not _is_capacity_chain_exhausted(exc):
        return None

    names: List[str] = []
    for name in providers or ():
        text = str(name).strip()
        if text and text not in names:
            names.append(text)

    wait = _chain_quota_wait(names, quota_map, exc)
    # ``waited_sec`` stays 0: this signal says the chain is out, it does
    # not claim that anything was waited out.  ``kind`` is the authority
    # (the class derives the top-up flag from it), and ``wait_sec``
    # carries how long the window says is coming.
    #
    # The readings travel with the verdict: the verdict says the chain
    # ran dry, the readings say WHO was dry — which is the question an
    # operator asks hours later, when the park is being explained.
    return QuotaWaitExhausted(
        providers=names,
        waited_sec=0.0,
        kind=wait.kind,
        wait_sec=wait.seconds,
        readings=_quota_readings(quota_map, names),
    )


def _quota_readings(
    quota_map: Optional[Mapping[str, Any]],
    names: Optional[Iterable[str]],
) -> List[Dict[str, Any]]:
    """The per-provider readings behind a quota verdict.

    A verdict with no readings says "the chain ran out" and leaves the
    reader to guess whether every provider was really empty or only one
    of them was.  So the rows travel with the verdict.

    Never raises: the readings are evidence, and evidence that cannot be
    collected must not take the verdict down with it.
    """
    try:
        from provider_order import quota_reading_snapshot

        return quota_reading_snapshot(quota_map, list(names or []))
    except Exception:  # noqa: BLE001 — evidence is optional, the verdict is not
        return []


def quota_exhaustion_signal_for_tool(
    exc: BaseException,
    tool: Any,
) -> Optional[QuotaWaitExhausted]:
    """The typed exhaustion signal for ``exc``, read against ``tool``.

    2026-12-13 (review round 3, finding 6).  The classifier above is the
    ONE decision ("is this the chain running dry?"); this is the CONTEXT
    that decision needs to answer well — which providers the scene routes
    to, and what the live reading says about them.

    That context used to be resolved separately by every caller, and a
    second copy of a resolution is a second answer to "which providers
    does this scene route to".  So the resolution lives HERE, next to the
    classifier, and the callers ask this function instead.

    Args:
        exc: The failure the dispatch raised.
        tool: The model tool the call went through.  ``None`` is allowed
            and means "no context" — the answer is then the conservative
            one ("we cannot tell how long"), which is the honest answer
            when the scene cannot be read.

    Returns:
        The signal, or ``None`` when ``exc`` is not a quota exhaustion.
    """
    scene = ""
    try:
        scene = getattr(tool, "scene", "") or ""
    except Exception:  # noqa: BLE001 — a broken tool names no scene
        scene = ""
    if not isinstance(scene, str):
        scene = ""
    provider = ""
    try:
        provider = str(getattr(tool, "current_call_provider", "") or "")
    except Exception:  # noqa: BLE001 — a broken tool names no provider
        provider = ""
    # The chain: the SHARED resolver, the one the executor uses.
    names: List[str] = []
    try:
        from provider_routing import provider_chain_for_scene

        for name in provider_chain_for_scene(scene):
            if name not in names:
                names.append(name)
    except Exception:  # noqa: BLE001 — no chain is not a verdict
        names = []
    # The provider that refused is part of the chain even when the
    # routing table could not be read: it says where the refusal came
    # from, and the classifier is the one that decides what that is
    # worth.
    if provider and provider not in names:
        names.append(provider)
    quota_map: Mapping[str, Any] = {}
    try:
        from provider_order import load_provider_quota_map

        quota_map = load_provider_quota_map() or {}
    except Exception:  # noqa: BLE001 — no reading is not a verdict
        quota_map = {}
    try:
        return quota_exhaustion_signal(
            exc,
            providers=names,
            quota_map=quota_map,
        )
    except Exception:  # noqa: BLE001 — a broken answer is no answer
        return None


def _chain_quota_wait(
    names: List[str],
    quota_map: Optional[Mapping[str, Any]],
    exc: BaseException,
):
    """The wait for the WHOLE chain — one answer for the chain.

    2026-12-12.  The kind and the length of the wait are read from the
    LIVE quota reading, and the reading has to be read for the CHAIN:
    one provider's reading cannot say whether the fleet is at a hard
    cap, and it cannot say which window is coming when the provider
    that refused is a label nobody meters.

    The rule is the executor's own
    (:func:`_raise_if_all_blocked_are_manual_topup`):

    * EVERY member of the chain at a hard cap → the fleet is out of
      budget and a person has to put it back.  One member short of
      that — on a window, on a rate limit, or on a reading nobody could
      take — keeps the answer off "somebody has to act", because a
      window comes back by itself;
    * otherwise the answer is the chain's REAL window: the first
      member whose reading names one, with the time left on it.  A
      rate limit is a real answer too, and it comes after the window
      because a window is the longer truth;
    * nothing the chain can pin down → the conservative default, and
      the answer is an UNKNOWN: a member whose reading is missing is an
      unknown, not a hard cap, so the chain must not answer "somebody
      has to act" on a reading it does not have.  The member that HAS a
      reading is the one that gets to say so (a member nobody can meter
      must not hide the reading of a member it can) — but only as an
      unknown.

    Args:
        names: The chain — the provider names the scene routes to.
        quota_map: The live reading, provider name → quota row.
        exc: The refusal that was classified.

    Returns:
        The wait answer for the chain.  Never raises.
    """
    text = str(exc)
    status = str(getattr(exc, "status", "") or "")
    if not names:
        return resolve_quota_wait("", text, status, None)

    waits = []
    for name in names:
        row = None
        if quota_map:
            try:
                row = quota_map.get(name)
            except Exception:  # noqa: BLE001 — an unreadable row is no row
                row = None
        waits.append(resolve_quota_wait(name, text, status, row))

    if all(wait.kind == WAIT_MANUAL_TOPUP for wait in waits):
        return waits[0]
    for wait in waits:
        if wait.kind == WAIT_WINDOW:
            return wait
    for wait in waits:
        if wait.kind == WAIT_RATE_LIMITED:
            return wait
    # 2026-12-12 (review round 2, finding 4): the chain is NOT all hard
    # caps — that case answered above — so at least one member is an
    # UNKNOWN: a member whose reading is missing, unreadable, or names
    # nothing.  An unknown is NOT a hard cap, and the chain must not
    # answer "somebody has to top up" while one member's reading is
    # missing: "we cannot tell" is not "somebody has to act", and a
    # verdict that claimed a top-up on a missing reading pages somebody
    # for a rate limit.
    #
    # This is the executor's own rule, and the two sides must not
    # disagree about the same chain:
    # :func:`_raise_if_all_blocked_are_manual_topup` requires EVERY
    # member to be a hard cap before it claims one — so a chain the
    # executor refuses to escalate must not carry a manual-topup verdict
    # here either.  Before this, the fallback below returned the FIRST
    # member that HAD a reading, which for ``[A hardcap, B no reading]``
    # was A's manual_topup — the exact disagreement the rule forbids.
    #
    # The member that HAS a reading is still the one that gets to say so
    # (a member nobody can meter must not hide the reading of a member it
    # can), but its answer is now bounded by the unknown: the chain stays
    # off the hard-cap verdict and says what it can actually pin down.
    unknown_with_reading = None
    unknown_any = None
    for name, wait in zip(names, waits):
        if wait.kind != WAIT_UNKNOWN:
            continue
        if unknown_any is None:
            unknown_any = wait
        if unknown_with_reading is None and _quota_row_for(
            [name], quota_map
        ) is not None:
            unknown_with_reading = wait
    if unknown_with_reading is not None:
        return unknown_with_reading
    if unknown_any is not None:
        return unknown_any
    return waits[0]


#: The local system errors that mean "this machine cannot run the call
#: at all": the working directory the dispatch was going to run in is
#: gone, is not a directory, or cannot be entered. They are answers
#: about the LOCAL environment, not about the provider.
_DETERMINISTIC_LOCAL_ERRORS = (
    FileNotFoundError,
    NotADirectoryError,
    PermissionError,
)


def is_deterministic_local_error(exc: BaseException) -> bool:
    """True when ``exc`` says the LOCAL environment cannot run the call.

    The three system errors named here are answers about the machine:
    the working directory does not exist, is not a directory, or cannot
    be entered. Nothing about a retry changes any of those, so a caller
    that sees this must raise rather than re-dispatch — a second
    attempt into the same missing directory costs a whole dispatch plus
    a second copy of the prompt, and buries the real cause under a
    "retrying" log line.

    Every other error stays somebody else's to handle: a provider
    refusal, a timeout and a programming mistake all mean something
    different, and none of them is settled by the filesystem's answer.
    """
    return isinstance(exc, _DETERMINISTIC_LOCAL_ERRORS)


def _quota_wake_probe_sec() -> float:
    """Seconds between two probes of a closed quota window.

    One figure, and it is deliberately *not* a countdown to the
    ``resets_at`` the reading carries. A countdown is the right answer
    only for a window that reopens on a schedule, and the schedule is
    exactly what a plan upgrade does not follow: buying capacity makes
    the budget come back at a moment no ``resets_at`` was ever going to
    name, so a wake that had parked itself on that stamp would keep
    waiting through a window that had already opened. The one thing
    that covers it is looking again on a fixed beat.

    So the probe does not consult the reading at all. Five minutes is
    the existing short cooldown — reused rather than redeclared so the
    probe cadence and the park length cannot drift apart — and it buys
    the same thing either way: at most one missed probe of delay after
    a window reopens, against a wake that is still watching a week
    later.

    The price is real and it is paid off the wire. Each probe is one
    forced read of the quota payload, and that payload is fetched from
    an endpoint that fans out to every provider at once rather than
    asking one. The figure below is therefore a network cost paid per
    five minutes, per process (the payload is behind a single in-flight
    barrier), for as long as the window stays shut.
    """
    try:
        from dynamic_provider_concurrency import DEFAULT_COOLDOWN_SEC
    except Exception:  # pragma: no cover - import cycle guard
        return 300.0
    return float(DEFAULT_COOLDOWN_SEC)


#: The longest a wake will sleep on a *named* reopen, in seconds. Half
#: an hour: the escape hatch that keeps the argument in
#: :func:`_quota_wake_probe_sec` alive without paying for it on every
#: round. A plan upgrade brings the budget back at a moment no
#: ``resets_at`` was ever going to name, so a wake that slept for a week
#: would keep waiting through a window that had already opened — but
#: half an hour of lateness on the discovery of a plan upgrade is
#: acceptable, and half an hour of it is the whole price.
_QUOTA_WAKE_MAX_SEC_DEFAULT = 1800.0


def _quota_wake_cap_sec() -> float:
    """The ceiling on a wake that sleeps on a named reopen."""
    raw = os.environ.get("PDT_QUOTA_WAKE_MAX_SEC", _QUOTA_WAKE_MAX_SEC_DEFAULT)
    try:
        return float(raw)
    except (TypeError, ValueError):
        return _QUOTA_WAKE_MAX_SEC_DEFAULT


def _quota_wake_soonest_reset(
    blocked: Any, quota_map: Any
) -> Optional[Tuple[datetime, float]]:
    """``(resets_at, seconds)`` of the soonest reopen among ``blocked``.

    The soonest is the one the wait is actually about: if the whole
    fleet is shut, what matters is the first moment any of it can serve
    again, because that is when the wait could plausibly end.

    Only a *future* moment counts. A stamp already in the past is a
    reading that has not caught up with the refresh, and counting it
    would size a wait of zero — which is how a wake turns into a hot
    loop against the provider's usage endpoint. So a past stamp is not
    a candidate, and a provider that names no moment at all is not one
    either.
    """
    if not quota_map:
        return None
    soonest: Optional[Tuple[datetime, float]] = None
    for name in blocked or ():
        try:
            quota = quota_map.get(name)
        except AttributeError:
            return None
        if quota is None:
            continue
        resets_at = getattr(quota, "exhausted_resets_at", None)
        if not isinstance(resets_at, datetime):
            continue
        now = (
            datetime.now(resets_at.tzinfo)
            if resets_at.tzinfo
            else datetime.now()
        )
        seconds = (resets_at - now).total_seconds()
        if seconds <= 0:
            continue
        if soonest is None or seconds < soonest[1]:
            soonest = (resets_at, seconds)
    return soonest


def _tiers_missing_for(names: Any, quota_map: Any) -> Dict[str, List[str]]:
    """Which gated windows each named provider's reading did not carry.

    Recorded, never decided on. A provider whose reading carries only
    the burst window has no week reading at all — which is a fact about
    the *reading*, not about the budget — so the point of putting it in
    a log line is to let an operator tell "no budget" from "no
    reading". Providers whose reading carried every gated window are
    left out: the line is about the exception.
    """
    out: Dict[str, List[str]] = {}
    if not quota_map:
        return out
    for name in names or ():
        try:
            quota = quota_map.get(name)
        except AttributeError:
            return out
        if quota is None:
            continue
        missing = list(getattr(quota, "tiers_missing", ()) or ())
        if missing:
            out[name] = missing
    return out


def _quota_wake_weekly_only(blocked: Any, quota_map: Any) -> bool:
    """True when every blocked provider is bound shut by its week alone.

    The burst window and the week are two independent budgets. A
    provider whose week is empty cannot be dispatched to no matter what
    its burst window does, so when *every* blocked provider is bound
    that way, no burst-window reopen is going to save the queue: the
    next moment anything can serve again is the week, and a wait that
    looked like it was waiting on the burst window was waiting on the
    wrong thing.

    The reading's own name for this is ``binding_tier`` — the exhausted
    tier that reopens last and therefore owns that provider's
    ``exhausted_resets_at``. A provider bound on ``five_hour`` is not
    in this case: its burst window *is* the thing that has to come
    back, and a reopen of it does put the queue back in play.

    One blocked provider with no reading at all is enough to say "not
    this case": a provider whose binding tier is unknown is not
    evidence that only the week can save the queue.
    """
    if not quota_map:
        return False
    names = list(blocked or ())
    if not names:
        return False
    for name in names:
        try:
            quota = quota_map.get(name)
        except AttributeError:
            return False
        if quota is None:
            return False
        if getattr(quota, "binding_tier", None) != "weekly_limit":
            return False
    return True


def _quota_wake_delay(blocked: Any, quota_map: Any) -> Tuple[float, str]:
    """(seconds, reason) —— 下一次探测之前睡多久，以及为什么。

    Three answers, and the second one says which it is.

    ``soonest_reset``
        The reading named a moment at which one of the blocked
        providers comes back, so the wait is sized on it: the soonest
        reopen plus a small margin, clamped to
        :data:`_QUOTA_WAKE_MAX_SEC_DEFAULT`. Sleeping until the window
        is actually open costs one wake instead of two, and a probe
        that lands before the meter has caught up costs the wait
        anyway.

    ``weekly_only``
        Every blocked provider is bound shut by its week alone, so no
        burst-window reopen can save the queue and the next moment
        anything can serve again is the week. The delay is the number
        the ``soonest_reset`` answer would give — only the reason is
        different — so this is a label, not a policy: it tells an
        operator that the wait is not waiting on the burst window,
        which is the whole difference between "ten minutes" and "three
        days" when both windows are empty.

    ``probe``
        No named moment: the reading said nothing about when this
        window reopens, or said a moment already in the past. That is
        the case :func:`_quota_wake_probe_sec` exists for — a plan
        upgrade comes back at a moment no ``resets_at`` was going to
        name — so the wait falls back to the fixed beat.

    The cap is what keeps the first answer honest: a window a week out
    is not slept through, because the window might be bought back long
    before it rolls. Thirty minutes is the most a wake will ever spend
    on a single named reopen, and the argument that made the fixed
    beat necessary still holds at that scale.
    """
    soonest = _quota_wake_soonest_reset(blocked, quota_map)
    if soonest is None:
        return _quota_wake_probe_sec(), "probe"
    _resets_at, seconds = soonest
    cap = _quota_wake_cap_sec()
    delay = max(5.0, min(seconds + 2.0, cap))
    if _quota_wake_weekly_only(blocked, quota_map):
        return delay, "weekly_only"
    return delay, "soonest_reset"


class WorkClock:
    """A budget that stops spending while its holder is parked.

    A dispatch that is waiting for a provider's quota window to reopen
    is not working, but it is also not free — it holds a thread and a
    coroutine while it waits. If the budget that bounds the work is
    kept running across that wait, the wait spends it: a caller that
    waits out a week-long window would have blown an hour-long cap long
    before the window did, and the time-out would be answered by a
    second, tool-less caller asked to guess the outcome from the logs.

    The budget is therefore split in two — work time and parked time —
    and only the first is ever charged to it. Parking stops the
    countdown; resuming starts it again from where it stopped rather
    than from where it would have been. :meth:`remaining` is the only
    question the bounded side asks, and it is answered in the same
    units either way.

    Thread-safe, because the pause and the resume are raised from the
    worker thread that is doing the waiting while the budget is read
    from the event loop that owns the deadline. Both are idempotent:
    a second park before a resume does not bank the segment twice.
    """
    def __init__(
        self,
        budget_seconds: float,
        monotonic: Optional[Callable[[], float]] = None,
    ) -> None:
        self._budget = float(budget_seconds)
        self._monotonic = monotonic or time.monotonic
        self._lock = threading.Lock()
        self._spent = 0.0
        self._segment_start = self._monotonic()
        self._parked_at: Optional[float] = None
        self._on_resume: Optional[Callable[[], None]] = None

    def park(self) -> None:
        """Stop spending the budget until :meth:`resume`."""
        with self._lock:
            if self._parked_at is not None:
                return
            now = self._monotonic()
            self._spent += now - self._segment_start
            self._parked_at = now

    def resume(self) -> None:
        """Start spending again from the amount already banked."""
        with self._lock:
            if self._parked_at is None:
                return
            self._parked_at = None
            self._segment_start = self._monotonic()
        callback = self._on_resume
        if callback is not None:
            # Raised on a thread that is not the one waiting on the
            # budget, so whoever bound this must be prepared for that.
            callback()

    @property
    def is_parked(self) -> bool:
        """True while the holder is asleep rather than working.

        This is the only question anything outside this class needs to
        ask about a parked budget, and it is asked by something that has
        to tell "waiting for a provider's window" apart from "hung": a
        dispatch parked here is not spending the budget and has no
        subprocess to kill, so a staleness sweep that treated it like a
        hung call would discard the handle that protects the *real* stall
        — the one that is genuinely stuck once the window reopens. The
        answer is a plain bool rather than duck-typed so a stand-in tool
        whose ``_work_clock`` is a test double cannot answer it by
        accident.
        """
        with self._lock:
            return self._parked_at is not None

    def bind_resume(self, callback: Optional[Callable[[], None]]) -> None:
        """Register what to do when the budget starts running again.

        The bounded side is asleep on a timer until the work finishes
        or the budget runs out, and a resume that happened in between
        would otherwise go unnoticed until that timer expired. This is
        how it gets a prompt answer instead of the whole wait.
        """
        self._on_resume = callback

    def remaining(self) -> float:
        """Seconds of work still available; never negative."""
        with self._lock:
            if self._parked_at is not None:
                spent = self._spent
            else:
                spent = self._spent + (self._monotonic() - self._segment_start)
        return max(0.0, self._budget - spent)


#: Longest a bounded side sits in one wait before it looks at its clock
#: again. One second: short enough that a budget's deadline lands within
#: a second of the truth even when the dispatch was asleep for part of
#: the slice, long enough that an hours-long wait costs one wakeup a
#: second rather than one per millisecond.
LAYER2_SLICE_SEC: float = 1.0


def _result_under_work_clock(future, clock) -> Any:
    """``future.result(timeout=…)`` bounded by the clock's *work* time.

    The synchronous twin of :func:`verification_subagent._await_under_work_clock`,
    and it exists for the same reason. ``Future.result(timeout=N)`` spends
    N on wall time, which is the wrong unit here: the dispatch on the other
    side can park itself on a provider's closed quota window and stay there
    for as long as that window says, and the whole wait was being charged
    to the caller's own budget. That is what the parking in
    :meth:`_run_claude_interactive` stops, but it only stops it for the
    readers that ask the clock — and ``future.result`` is a number, so it
    asked nothing. The dispatch came off the wait at 11:22, did the work,
    and the timeout that had expired at 10:47 took the answer with it.

    The number is therefore replaced by a question asked again each pass,
    and the question is not "has this slice ended" but "has the *budget*
    ended". The two come apart whenever the dispatch parks in the middle
    of a slice: the slice is wall time, the budget is not, and a wait
    that stopped halfway through the second one left most of the first
    one unspent. Asking the budget is what makes a parked wait free
    instead of merely slow — and asking it again is what stops the
    opposite error, where the same fixed slice gets mistaken for the
    deadline and kills a dispatch a tenth of a second after its window
    reopened.

    Slicing rather than one long wait is forced by the API: a blocking
    ``Future.result`` cannot be woken on two things at once the way
    :func:`asyncio.wait` can, so the only way to notice a resume is to
    come back and look. A dispatch that never parks behaves exactly as
    it did before — same budget, same deadline, same ``TimeoutError`` —
    and pays one wakeup per second for the privilege of being able to
    tell those two cases apart.

    The wait is deliberately unbounded: a parked clock reports its
    frozen remainder, which is never zero on entry, so the loop keeps
    going for as long as the window stays shut. Only
    ``FuturesTimeoutError`` is handled here. ``HardTimeoutError`` is a
    subclass of it and must reach the caller untouched for auto-split
    routing; it arrives from ``future.result`` already wrapped, which is
    the same thing ``future.result(timeout=…)`` always delivered.
    """
    while True:
        remaining = clock.remaining()
        if remaining <= 0.0:
            # Nothing left to spend. A parked clock is frozen, so a zero
            # that arrives while parked is permanent — there is no slice
            # left to wait on, and looping on zero would spin.
            raise FuturesTimeoutError("work budget exhausted")
        try:
            return future.result(timeout=min(remaining, LAYER2_SLICE_SEC))
        except FuturesTimeoutError:
            left = clock.remaining()
            if left <= 0.0:
                # The budget, not the slice, is what ended this. That is
                # the timeout the caller has always been told about.
                raise
            if future.done():
                # Finished inside the slice and the expiry won the race
                # for the lock. The answer is there; take it rather than
                # reporting a timeout for work that completed.
                return future.result()
            # The slice ended with budget in hand. Either the dispatch is
            # parked — and the frozen remainder means this wait is free
            # and has no ceiling — or it resumed part-way through the
            # slice and this slice's tail was parked. Both say the same
            # thing: wait again on what is left.
            continue


@contextmanager
def _dispatch_work_clock(tool, budget_seconds: float):
    """The clock this dispatch's own budget is spent on.

    ``_run_claude_interactive`` parks ``self._work_clock`` and nothing
    else, so for :func:`_result_under_work_clock` to see a park there has
    to BE a clock on the tool. One usually is: the verification sub-agent
    hands its sub-agents a ``WorkClock`` covering the hard cap, and that
    is the budget the wait is correctly parked against. Everything else
    — the rebuild agent, every plain ``query(..., timeout=N)`` — arrives
    with nothing, which is why a ``timeout=300`` dispatch could be killed
    at 300s by a clock that had been stopped for most of it.

    An absent clock is therefore adopted for the length of the call, on
    the caller's own figure, and put back afterwards. Adoption is
    one-way: an existing clock wins, because whoever handed it over
    declared the budget for this dispatch and their declaration is the
    one that should be spent.
    """
    existing = getattr(tool, "_work_clock", None)
    if existing is not None:
        yield existing
        return
    clock = WorkClock(budget_seconds)
    tool._work_clock = clock
    try:
        yield clock
    finally:
        # Exactly what was there before, which is ``None``. Left set,
        # this clock would go on answering ``is_parked`` for a dispatch
        # that has finished — and the heartbeat sweep asks that question
        # of every handle it holds.
        tool._work_clock = None


def _child_pgid(proc) -> Optional[int]:
    """The child's process-group id, or ``None`` when it has none.

    Read **before** the group is signalled: once the leader is gone,
    ``os.getpgid`` cannot answer for it any more, and the question
    "is the group still alive?" needs the group's id, not the leader's.

    A pid that is not a genuine integer is refused (``None``): a mocked
    process would otherwise resolve to the caller's own group, and the
    group-existence check that follows would then be asking about the
    backend itself.
    """
    pid = getattr(proc, "pid", None)
    if not isinstance(pid, int) or isinstance(pid, bool) or pid <= 1:
        return None
    try:
        pgid = os.getpgid(pid)
    except OSError:
        return None
    if pgid <= 1:
        # 0 is the caller's own group and 1 is "every process the
        # caller may signal" — neither names a group this may ask
        # about.
        return None
    return pgid


def _group_is_gone(pgid: Optional[int]) -> bool:
    """True when the process group has no member left.

    ``killpg(pgid, 0)`` is the only question that asks about the
    **group** rather than about one process: it succeeds while any
    member is alive and fails with ``ESRCH`` once the group is empty.
    The group's leader being gone says nothing about the members — the
    CLI's own children (a shell, a pytest run) sit in the same group,
    and a kill that only reached the leader leaves them running.

    ``None`` (no group to ask about) counts as gone: there is nothing
    left to be alive.
    """
    if pgid is None:
        return True
    try:
        os.killpg(pgid, 0)
    except ProcessLookupError:
        return True
    except PermissionError:
        # The group exists — it is just not ours to signal.
        return False
    except OSError:
        return True
    return False


def _quota_wake_sleep(seconds: float) -> None:
    """Wait before re-probing a quota-blocked dispatch.

    Its own function so the wait can be replaced rather than served.
    The numbers this path deals in are minutes, so a test that let them
    through would test nothing but the patience of the suite; a test
    that wants the decision instead patches this name and reads back
    what was asked for.

    Every wait on the closed-window path goes through here, the probe
    interval included, so a test drives the cadence of a multi-round
    wait without serving a single second of it. The park wait and the
    saturated-pool queue share the seam for the same reason — all three
    waits are uninterruptible and all three run for minutes at a time, so
    all three are substitutable.

    The production body is the ordinary blocking sleep and there is no
    flag, mode or keyword that makes it behave differently, so the
    substitution cannot leak into a run: the seam is the module-level
    name, resolved at call time, and replacing it is something a test
    does on purpose.
    """
    if seconds > 0:
        time.sleep(seconds)


def _rate_limit_sleep(seconds: float) -> None:
    """Wait out one step of a provider's rate-limit backoff.

    Its own function so the wait can be replaced rather than served,
    for the same reason :func:`_quota_wake_sleep` is one: the numbers
    this path deals in are tens of seconds, so a test that let them
    through would test nothing but the patience of the suite. A test
    that wants the decision instead patches this name and reads back
    what was asked for.

    The production body is the ordinary blocking sleep and there is no
    flag, mode or keyword that makes it behave differently, so the
    substitution cannot leak into a run: the seam is the module-level
    name, resolved at call time, and replacing it is something a test
    does on purpose.
    """
    if seconds > 0:
        time.sleep(seconds)


#: Shortest and longest single step of the "wait for this tier to come
#: back" loop.
#:
#: The floor is what keeps the wait from turning into a spin: a park can
#: have a couple of seconds left, or none at all by the time the figure is
#: read, and a step of zero would re-derive the same empty answer as fast
#: as the clock allows. The ceiling is what keeps it from turning into one
#: uninterruptible sleep: a quota refusal parks for half an hour, and a
#: thread parked for half an hour cannot notice that another dispatch
#: already re-parked the provider, that the caller gave up, or that the
#: chain on disk changed underneath it.
PARK_WAKE_MIN_STEP_SEC: float = 1.0
PARK_WAKE_MAX_STEP_SEC: float = 30.0


def _park_wake_step_sec(cooldown, providers) -> float:
    """Seconds to wait before re-deriving a scene's candidates.

    The SOONEST park in the tier, because that is the soonest moment the
    pool can serve again; waiting out the longest would hold a dispatch
    behind a row that came back minutes ago. Bounded by the floor and the
    ceiling above.

    The quota reading is not consulted, and that is the whole difference
    between this and the closed-window wake. A park is a deadline this
    process wrote itself, on the timescale of that deadline, so the
    deadline is the answer. A closed window belongs to somebody else's
    account and reopens on no schedule the dispatcher was told about,
    which is why that path probes on a fixed beat instead. Two waits,
    two clocks, one per kind of thing being waited on.
    """
    soonest = 0.0
    for provider in providers:
        remaining = cooldown.remaining(provider)
        if remaining > 0.0 and (soonest == 0.0 or remaining < soonest):
            soonest = remaining
    return max(PARK_WAKE_MIN_STEP_SEC, min(soonest, PARK_WAKE_MAX_STEP_SEC))


#: Shortest and longest single step of the "wait for this pool to hand a
#: slot back" loop.
#:
#: The floor is the same shape of argument as the park wake's floor and is
#: worth as much: a slot can be free the instant the check that said it was
#: full ran, so a step of zero would re-ask the tracker as fast as the
#: clock allows and never move a single agent. The ceiling is what keeps a
#: saturated pool from becoming one uninterruptible sleep — a thread asleep
#: for half a minute cannot notice that the holder finished, that the chain
#: on disk changed, or that the caller underneath it gave up.
SLOT_WAKE_MIN_STEP_SEC: float = 1.0
SLOT_WAKE_MAX_STEP_SEC: float = 30.0


def _slot_wake_step_sec(round_index: int) -> float:
    """Seconds to wait before asking a saturated pool again for a slot.

    A third clock, and the only one of the three that reads *nothing*.

    The park wake asks the cooldown how long its longest remaining park is,
    because that deadline is the answer and the process wrote it itself. The
    closed-window wake probes on a fixed beat, because that window belongs
    to somebody else's account and reopens on no schedule anybody here was
    told about. A slot is neither: it is a lease held inside this process by
    an agent that finishes when it finishes, so there is no deadline to read
    and no stamp to count down to — the only honest input is how long the
    wait has already been running, and what a longer one implies.

    So the step doubles per round and is then held flat: a pool that has
    been saturated for four rounds is held by agents that are still running,
    and the odds of a slot appearing within the next second are worse than
    they were at round zero. Doubling buys the check back the moment it is
    cheap — a slot freed while the loop slept is noticed within one step — and
    the ceiling stops the tail from becoming a thirty-second poll against a
    table that is obviously not moving.
    """
    rounds = max(0, int(round_index))
    # The exponent is clamped so the shift itself cannot grow without
    # bound on a caller that hands in a large round number; the ceiling
    # already fixes the answer long before that would matter.
    scaled = SLOT_WAKE_MIN_STEP_SEC * (2 ** min(rounds, 16))
    return max(SLOT_WAKE_MIN_STEP_SEC, min(scaled, SLOT_WAKE_MAX_STEP_SEC))


#: The operator's number for a rate-limit park.
ENV_PROVIDER_COOLDOWN_SEC = "PDT_PROVIDER_COOLDOWN_SEC"

#: The operator's number for a quota park — a window, or a refusal the
#: reading cannot corroborate. It also covers a hard cap: before the
#: kinds existed there was one quota park, and an operator who had set
#: it was parking their hard caps with it.
ENV_PROVIDER_QUOTA_COOLDOWN_SEC = "PDT_PROVIDER_QUOTA_COOLDOWN_SEC"


def _operator_seconds(name: str) -> Optional[float]:
    """The operator's number for ``name``, or ``None``.

    ``None`` means "there is no usable number here": the variable is
    unset, blank, or not a number at all. A number that is not usable
    is not obeyed — it falls back to what the reading says — because a
    knob set to ``"soon"`` is a typo, and a typo that silently parks a
    provider for the wrong length is worse than one that is ignored.

    A negative number is floored at zero rather than obeyed as "wait a
    very long time": it is a mistake either way, and zero at least says
    "do not park this provider" out loud.
    """
    raw = os.environ.get(name)
    if not raw:
        return None
    try:
        return max(0.0, float(raw))
    except (TypeError, ValueError):
        return None


def _provider_quota_for(provider: str):
    """The live reading for ``provider``, or ``None``.

    ``None`` means "there is no reading to be had", and it covers the
    three ways that can be true: the caller named no provider, the
    quota map could not be fetched, or the map has no row for this
    provider. The wait resolver answers all three the same way — the
    half hour, and no claim that a person has to act — so they are not
    worth telling apart here.

    The import is lazy because :mod:`provider_order` pulls in the
    SQLite consumer layer, and this module is imported by everything.
    """
    if not provider:
        return None
    try:
        from provider_order import load_provider_quota_map
    except Exception:  # pragma: no cover - import cycle guard
        return None
    try:
        quota_map = load_provider_quota_map()
    except Exception:
        return None
    try:
        return quota_map.get(provider)
    except Exception:
        return None


def _retry_blocked_by_quota(provider: str) -> bool:
    """True when the live reading says ``provider`` must not be asked again.

    A rate limit is waited out on the SAME provider — but only when that
    provider still has something to wait with. A provider whose meter
    says nothing is left, or whose week has gone missing, is not slow:
    it is empty. Four waits (5s / 10s / 20s / 40s) on an empty provider
    buy nothing, and every one of them delays the move to a provider
    that can serve the work. So the reading is asked BEFORE the first
    wait, not after the last one.

    Three answers block the retry, and they are three readings of two
    facts:

    * :func:`quota_allows_dispatch` says no — the provider is
      exhausted, or its weekly window went missing on a provider known
      to carry one;
    * :func:`quota_remaining_pct` reports ``0.0`` — the burst window is
      empty; and
    * :func:`compute_dynamic_limit` therefore computes ``0`` — there is
      no capacity left to dispatch into.

    The last two are the same fact read twice, and both are asked
    because the cap is what the dispatch layer would honour: a provider
    the cap calls empty must not be asked again.

    The answer is deliberately **fail-open**. No reading at all means
    "nothing is known", and nothing known is not evidence of an empty
    budget: CC Switch cannot meter every provider, and a provider it
    cannot meter serves traffic perfectly well. Only an affirmative
    reading blocks the retry, so a provider with no row keeps the old
    behaviour byte for byte.

    Args:
        provider: The provider a retry would ask. Empty means the
            retry cannot be attributed to one, and nothing is known
            about one.

    Returns:
        ``True`` when the reading says the provider is out of budget;
        ``False`` when it says otherwise — including when there is no
        reading at all.
    """
    if not provider:
        return False
    quota = _provider_quota_for(provider)
    if quota is None:
        # No reading. Not evidence of an empty budget.
        return False
    if not quota_allows_dispatch(quota):
        return True
    headroom = quota_remaining_pct(quota)
    if headroom is None:
        # The reading exists but says nothing about the burst window.
        # An unknown budget is not a zero budget.
        return False
    try:
        limit = compute_dynamic_limit(provider, headroom)
    except Exception:
        # A cap that cannot be computed is not a cap of zero.
        return False
    return limit <= 0


def _cooldown_seconds_for(exc: BaseException, provider: str = "") -> float:
    """Park duration for ``exc``; env-overridable for operators/tests.

    The park length follows the *kind* of refusal, and the kind is
    settled before anything else is consulted:

    * A refusal that does not read as "out of budget" is a rate limit.
      It keeps its fixed short park (:data:`DEFAULT_COOLDOWN_SEC`) and
      the live reading is not consulted at all. A full meter is a fact
      about the budget; a rate limit is a fact about the traffic, and
      neither one makes the other true. Letting the meter into this
      branch would park a provider for the length of a window it never
      spent.
    * A refusal that does read as "out of budget" is handed to
      :func:`capacity_wait.resolve_quota_wait` together with the live
      reading, and the answer is one of three waits: the exact time
      left on a window that names its reset time; the long park that a
      balance a person has to top up earns (logged, because a silent
      long park is indistinguishable from a hang); or the half hour for
      a refusal the reading cannot corroborate.

    The operator's number wins over all of it, which is the point of
    having one: an operator who knows better than the reading does not
    have to wait for a restart to be obeyed.
    """
    if not looks_like_quota_exhaustion(str(exc)):
        override = _operator_seconds(ENV_PROVIDER_COOLDOWN_SEC)
        if override is not None:
            return override
        return float(DEFAULT_COOLDOWN_SEC)

    wait = resolve_quota_wait(
        provider,
        str(exc),
        str(getattr(exc, "status", "") or ""),
        _provider_quota_for(provider),
    )

    if wait.kind == WAIT_MANUAL_TOPUP:
        # The budget is gone because it was *paid for* and is not
        # coming back on a timer, so no length of waiting brings it
        # back. The top-up knob is the specific one and wins; the older
        # quota knob still applies, so an operator who had set it keeps
        # being obeyed.
        override = _operator_seconds(ENV_QUOTA_TOPUP_PARK_SEC)
        if override is None:
            override = _operator_seconds(ENV_PROVIDER_QUOTA_COOLDOWN_SEC)
        seconds = topup_park_sec() if override is None else override
        logger.warning(
            "provider_quota_manual_topup_required provider=%s park_sec=%s",
            provider, seconds,
        )
        return float(seconds)

    if wait.kind in (WAIT_WINDOW, WAIT_UNKNOWN):
        override = _operator_seconds(ENV_PROVIDER_QUOTA_COOLDOWN_SEC)
        if override is not None:
            return override
        if wait.kind == WAIT_WINDOW:
            # The window is a fact and a constant is a guess: park for
            # exactly the time that is left on it.
            return float(wait.seconds)
        # The reading could not say what ran out, so the half hour it
        # has always been — and no claim that a person has to act.
        return float(DEFAULT_QUOTA_COOLDOWN_SEC)

    if wait.kind == WAIT_RATE_LIMITED:
        # A rate limit cannot reach here (the branch above only holds
        # for a refusal that reads as an exhaustion), but the mapping is
        # written down rather than assumed.
        return float(DEFAULT_COOLDOWN_SEC)
    # Any kind the resolver may grow later: the half hour it has always
    # been, and no claim that a person has to act.
    return float(DEFAULT_QUOTA_COOLDOWN_SEC)


def _raise_if_all_blocked_are_manual_topup(
    blocked,
    quota_map,
    *,
    scene: str = "execution",
    waited_sec: float = 0.0,
) -> None:
    """Raise when every blocked provider is a balance a person must top up.

    The closed-window wait below is unbounded, and that is right for a
    *window*: a quota window is somebody else's meter on their own
    clock, and a plan upgrade can bring the budget back at a moment no
    ``resets_at`` was ever going to name. Probing for that is how the
    dispatch finds the budget again.

    A hard cap is a different animal. A balance that was paid for and
    spent is not coming back on any timer — the answer cannot change
    until a person tops it up, so probing every five minutes for the
    rest of the run buys nothing at all. This is the point where
    "wait and retry" stops being a plan, and the plan has to say so:
    :class:`capacity_wait.QuotaWaitExhausted` is what the agent turns
    into a ``waiting_for_quota`` marker, so the task stays alive and
    re-dispatchable instead of being failed for something a person has
    to do.

    The verdict is deliberately all-or-nothing:

    * one provider on a *window* among the blocked ones is a reason to
      keep waiting — that provider comes back by itself, and paging
      somebody to buy credits because of a different row in the same
      fleet is asking for the wrong thing;
    * a provider whose reading is missing, unreadable, or names no
      window is an *unknown*, not a hard cap. "We cannot tell" is not
      "somebody has to act", and a verdict that claimed a top-up on a
      missing reading would page somebody for a rate limit.

    Only the scenes that can PARK escalate. PRD, architecture and refine
    have nobody to receive a ``waiting_for_quota`` marker, so raising
    there turns a parked plan into an unhandled exception; their hard
    caps stay visible through the
    ``provider_quota_manual_topup_required`` log line instead. The
    execution scene parks into ``tasks.json`` and the verification
    scene parks into the plan's verification row — see
    :data:`QUOTA_PARK_SCENES` for the one list of them.

    Args:
        blocked: The providers the dispatch is blocked on. An empty
            list means nothing is blocked, and nothing is raised.
        quota_map: The live reading, provider name → quota row.
        scene: The workflow scene the dispatch belongs to.
        waited_sec: How long the dispatch has already waited, reported
            on the exception.

    Raises:
        QuotaWaitExhausted: Every blocked provider is a hard cap.
    """
    if scene not in QUOTA_PARK_SCENES:
        # Nobody in this scene can receive the marker; see above.
        return
    names = [str(name) for name in (blocked or []) if str(name).strip()]
    if not names:
        return
    for name in names:
        quota = None
        if quota_map:
            try:
                quota = quota_map.get(name)
            except Exception:
                quota = None
        wait = resolve_quota_wait(name, "", "", quota)
        if wait.kind != WAIT_MANUAL_TOPUP:
            # A window, a rate limit or an unknown: keep waiting.
            return
    raise QuotaWaitExhausted(
        providers=names,
        needs_manual_topup=True,
        waited_sec=float(waited_sec),
        # The readings travel with the verdict: the verdict says the
        # chain ran dry, the readings say WHO was dry.
        readings=_quota_readings(quota_map, names),
    )


def _park_provider_after_error(provider: str, exc: BaseException) -> float:
    """Park ``provider`` when ``exc`` is a capacity error; return seconds.

    Returns ``0.0`` when nothing was parked (not a capacity error, or
    the cooldown module is unavailable).
    """
    if not provider or not is_capacity_error(exc):
        return 0.0
    seconds = _cooldown_seconds_for(exc, provider)
    if seconds <= 0:
        return 0.0
    try:
        from dynamic_provider_concurrency import get_shared_cooldown
    except Exception:  # pragma: no cover - import cycle guard
        return 0.0
    try:
        get_shared_cooldown().park(
            provider, seconds=seconds, reason=str(exc)[:300],
        )
    except Exception:
        return 0.0
    return seconds


def _provider_is_parked(provider: str) -> bool:
    """True when ``provider`` is inside its cooldown window right now.

    The park IS the record of "this provider is not to be used at the
    moment", and it is the only record of it that expires: a cooldown
    entry carries its own deadline, so a provider that was parked comes
    back by itself when the window rolls. The exclusion set is the other
    record of the same fact, and it does not expire — it rides down the
    retry chain and is only rebuilt when the chain is rebuilt, so a
    provider written into it stays out of the candidate set until
    something else rebuilds the set. One fact, two books, and only one
    of them can let a provider come back.

    So the question is asked of the cooldown, which is the ledger that
    can answer it. The answer is read from the cooldown's ACTUAL state
    rather than from what a parking call reported: a parking call that
    only returns a number has parked nothing, and a provider that was
    not parked still has to be excluded by hand.

    Returns ``False`` when the cooldown module cannot be reached or
    cannot answer. An unreadable ledger is not a claim that anything is
    parked, and treating it as one would drop providers out of the pool
    for a reason nobody can name.
    """
    if not provider:
        return False
    try:
        from dynamic_provider_concurrency import get_shared_cooldown
    except Exception:  # pragma: no cover - import cycle guard
        return False
    try:
        return bool(get_shared_cooldown().is_parked(provider))
    except Exception:
        return False


def _readmit_providers_for_quota_wait(
    excluded: set,
    scene_chain,
    quota_map,
    readmitted: set,
    is_parked=None,
):
    """Let back in the providers that were excluded for no quota reason.

    The exclusion set and the park are two books for one fact, and only
    one of them can let a provider come back. The park carries its own
    deadline, so a parked provider returns by itself; the exclusion set
    does not expire at all — it rides down the retry chain and is only
    rebuilt when the chain is rebuilt, so a provider written into it
    stays out of the candidate set until something else rebuilds the
    set.

    That is what this function is for. The failure handler writes a
    provider into ``excluded`` for whatever reason the failure
    carried, and a reason that has nothing to do with quota — a
    transient API error, say — is over the moment the error is. The
    exclusion does not know that, and rides on. It is invisible while
    the fleet still has a candidate, and it is not invisible when the
    remaining candidates all go into a quota wait: the call then waits
    for budget to come back with a provider that still has budget
    sitting outside the pool.

    So before such a wait, the providers that were excluded for a
    non-quota reason are let back in — once each, and only the ones
    that can actually serve:

    * a provider whose own reading says it is out of budget stays out.
      The wait is about that very fact, so reading it back in would
      make the call wait on the thing it is already waiting for;
    * a provider whose park has not expired stays out. The park is the
      ledger of "not to be used right now", and it expires by itself;
    * a provider with no reading at all comes back. "No reading" is the
      absence of a fact, not a verdict — a provider dropped out of the
      pool on no evidence is dropped out for no reason.

    "Once" is load-bearing. The readmission is not a way to keep a
    provider out and then let it back in indefinitely: a provider that
    has been readmitted once is not readmitted again, so the exclusion
    still stands from then on.

    Args:
        excluded: The exclusion set, read and modified in place. A
            readmitted provider is discarded from it.
        scene_chain: The chain the call dispatches along, in the order
            it wants tried. A provider the chain does not name is
            never readmitted — it is not in the pool.
        quota_map: The live reading, provider name → quota row. Its
            ``exhausted`` flag is the only verdict read; a missing
            provider or an unreadable map is an unknown, not a
            verdict.
        readmitted: The providers already let back in, added to in
            place. This is what makes the readmission happen once.
        is_parked: The parked-provider test, defaulting to
            :func:`_provider_is_parked`. Injected by tests.

    Returns:
        The providers readmitted by this call, in the chain's order.
    """
    parked = is_parked or _provider_is_parked
    admitted = []
    for name in scene_chain:
        if name not in excluded or name in readmitted:
            continue
        if parked(name):
            continue
        quota = None
        if quota_map:
            try:
                quota = quota_map.get(name)
            except Exception:
                quota = None
        if quota is not None and bool(getattr(quota, "exhausted", False)):
            continue
        excluded.discard(name)
        readmitted.add(name)
        admitted.append(name)
    return admitted


#: The event an operator greps for when a capacity failure was
#: classified without a live reading to stand on. It reports *how* the
#: answer was reached and never changes it: the bucket the caller gets
#: is the same with and without this line.
CAPACITY_DEGRADATION_EVENT = "capacity_classified_without_live_reading"


def _module_log() -> logging.Logger:
    """The module-level logger, read when it is needed.

    A caller — or a test — may replace ``coding_tool.logger``, so the
    global is read at call time rather than captured at import time.
    """
    return logger


def _capacity_read_degradation_reason(provider: str) -> Optional[str]:
    """Why there is no live reading for ``provider`` — ``None`` if there is one.

    Two readings exist, and either of them can be missing:

      * the file-backed 5-hour usage table, whose failure vocabulary is
        ``file_missing`` / ``permission_denied`` / ``parse_error`` /
        ``invalid_shape`` / ``provider_absent``;
      * the quota map CC Switch reports, whose vocabulary is
        ``quota_unreachable`` / ``quota_bad_payload`` / ``provider_absent``.

    Both are asked through the module-level accessors the readers
    already leave behind, so this asks the disk and the network no
    question at all: it only repeats what the last read already said.
    A classification runs on every refused dispatch, and a second read
    would be a second answer to a question that has one.

    The table is asked first, because a table that cannot be read is
    what most often leaves the classification resting on the prose
    alone; the quota leg's own reason is the fallback for when the
    table is there and holds this provider. Whichever answer comes
    back is the *same* answer the reader gave — this does not invent a
    vocabulary of its own.
    """
    try:
        from provider_order import (
            last_quota_read_reason,
            last_usage_read_reason,
        )
    except Exception:  # pragma: no cover - import cycle guard
        return None

    for accessor in (last_usage_read_reason, last_quota_read_reason):
        try:
            reason = accessor(provider)
        except Exception:
            continue
        if reason:
            return reason
    return None


def _write_capacity_event(
    target: Any,
    event: str,
    message: str,
    data: Dict[str, Any],
) -> None:
    """Write one event to ``target``, whichever shape ``target`` has.

    Two shapes are in use in this module: the module logger (a stdlib
    logger, which takes a message) and the structured execution logger
    (which takes an event name, a message and a ``data`` payload). The
    message carries the event name and the three fields in its text as
    well, so a plain-text grep finds the same facts the structured
    record holds — and a sink that only understands one of the two
    shapes still receives the whole story.

    A sink that raises must not break the classification: the report
    is a side channel, and the caller is waiting on an answer.
    """
    try:
        target.warning(event, message, data=data)
        return
    except TypeError:
        # Not the structured shape — fall through to the flat one.
        pass
    except Exception:
        return
    try:
        target.warning(message)
    except Exception:
        pass


def _report_capacity_degradation(
    provider: str,
    reason: str,
    bucket: str,
    sink: Optional[Any] = None,
) -> None:
    """Report that a capacity failure was classified without a live reading.

    Two sinks, as elsewhere in this module: the module logger is always
    there, and the structured sink is what the plan's execution log
    reads. The line carries the event name and the three fields in its
    text as well, so the two sinks can be joined by a grep.
    """
    event = CAPACITY_DEGRADATION_EVENT
    message = f"{event} provider={provider} reason={reason} bucket={bucket}"
    data = {"provider": provider, "reason": reason, "bucket": bucket}
    targets = [_module_log()]
    if sink is not None and sink is not targets[0]:
        targets.append(sink)
    for target in targets:
        _write_capacity_event(target, event, message, data)


def _classify_provider_failure(
    exc: BaseException,
    provider: str = "",
    logger: Optional[Any] = None,
) -> str:
    """Which kind of provider failure ``exc`` is.

    Four answers, in the order
    :func:`dynamic_provider_concurrency.classify_capacity_failure`
    fixes: ``"exhausted"`` (the budget is gone), ``"rate_limited"``
    (slow down, ask again shortly), ``"fatal"`` (the request itself is
    wrong, so no other provider will fix it) and ``"other"`` (anything
    else — the bucket that keeps the old rotate-to-the-next-provider
    behaviour).

    The live usage reading is folded in here, and it outranks the prose
    the provider sent: a meter that says the budget is gone is not a
    guess, while the wording of a 429 is. A reading that cannot be
    fetched is not a reading that says "exhausted" — it leaves the prose
    in charge, so an unreachable CC Switch can only ever make the
    classification *less* aggressive, never more.

    A classification made without a live reading is therefore a
    classification made on the prose alone, and until now it said
    nothing about that. This function now reports it: the event
    :data:`CAPACITY_DEGRADATION_EVENT` is written with the provider, the
    reason the reading was missing and the bucket that was decided.
    The answer itself does not move — the reading is still folded in
    first, and the order of the checks is untouched.

    One answer does move, and only this wrapper moves it: an empty
    status is read as ``rate_limited``. A provider failure that carries
    no status code at all — ``status`` is ``None``, ``""`` or
    whitespace — used to land in ``other``, and ``other`` is the bucket
    that discards a provider outright, even when that provider still
    has budget to spend. A missing status is not evidence of a bad
    request; it is evidence that the provider answered without one,
    which is what an overloaded upstream looks like from here. So the
    empty status goes to the existing backoff (5s / 10s / 20s / 40s) on
    the SAME provider, and only a refusal that survives every wait
    excludes it. A status that IS present keeps its own bucket, the
    prose still outranks the status, and the live reading still
    outranks both.

    The rule lives here and not in
    :func:`dynamic_provider_concurrency.classify_capacity_failure`
    because that function has another caller (``capacity_wait``) whose
    contract must not change.

    Args:
        exc: The failure to classify.
        provider: The provider the failure came from. Empty means the
            failure cannot be attributed to one, and then nothing is
            reported: an event about "somebody" names nobody.
        logger: Where the report goes. ``None`` means the module
            logger, which is always present.
    """
    from dynamic_provider_concurrency import classify_capacity_failure

    exhausted = False
    try:
        from provider_order import load_provider_quota_map
        quota = load_provider_quota_map().get(provider)
        exhausted = bool(getattr(quota, "exhausted", False))
    except Exception:
        exhausted = False
    status_text = str(getattr(exc, "status", "") or "").strip()
    bucket = classify_capacity_failure(
        str(exc),
        status_text,
        live_exhausted=exhausted,
    )
    if bucket == "other" and not status_text:
        # An empty status is not a bad request — it is an answer that
        # carried no code. Wait the provider out before dropping it.
        bucket = "rate_limited"
    if provider:
        reason = _capacity_read_degradation_reason(provider)
        if reason:
            _report_capacity_degradation(provider, reason, bucket, sink=logger)
    return bucket


# ---------------------------------------------------------------------------
# The 429 stream-level stall breaker (2026-10-27)
# ---------------------------------------------------------------------------
#
# The incident this exists for: a sub-agent's stream emitted
# ``api_error`` lines and nothing else for 38 minutes. The CLI was
# retrying the 429 internally, so the process was alive and every line
# it wrote refreshed ``last_line_time`` — the exact quantity the idle
# watchdog measures. The watchdog therefore never fired, and the
# dispatch sat there for the better part of an hour.
#
# Silence is not the only way a stream can be dead, and it was not the
# shape this failure had: the stream was LOUD. What it lacked was
# PRODUCTION. So the breaker asks a different question from the
# watchdog's — not "has it gone quiet?" but "has it been erroring for a
# long time without producing anything?".
#
# The state machine below is deliberately pure: it takes an event, a
# subtype and a timestamp, and answers a question. No thread, no clock,
# no subprocess — so it can be tested without a subprocess and without a
# clock, and so that the decision it makes is reproducible from the
# event stream alone.
#
# What it must NOT be is a "kill on 429" switch. A 429 is not one
# failure but four (the CLI retries it internally), so three of them
# inside a minute is a provider that is busy — not a stream that is
# wedged. Hence the two thresholds: a COUNT of consecutive errors and a
# WINDOW they have to span. Both are the operator's to set.

#: The operator's window: how long a stream may keep erroring without
#: producing anything before the breaker trips. Zero (or less) switches
#: the breaker off.
ENV_BREAKER_WINDOW_SEC = "PDT_429_BREAKER_SEC"

#: The operator's count: how many consecutive errors the breaker needs
#: before it may trip.
ENV_BREAKER_STREAK = "PDT_429_BREAKER_STREAK"

#: The operator's scene list: the scenes the breaker is armed for.
ENV_BREAKER_SCENES = "PDT_429_BREAKER_SCENES"

#: The default window — a minute of nothing but errors is a stall.
_BREAKER_WINDOW_SEC_DEFAULT = 60.0

#: The default count — one 429 is a busy provider, three is a pattern.
_BREAKER_STREAK_DEFAULT = 3

#: The default scenes. ``execution`` is the scene whose dispatch is a
#: long unattended run, so it is the one whose stream nobody watches.
_BREAKER_SCENES_DEFAULT: FrozenSet[str] = frozenset({"execution"})


def breaker_window_sec() -> float:
    """The operator's stall window, in seconds.

    ``PDT_429_BREAKER_SEC`` — how long a stream may error without
    producing anything before the breaker trips.

    Unset, blank or unreadable falls back to a minute rather than to
    "trip on the next error": a knob set to a word is a typo, and a
    typo that breaks every stream is worse than a typo that is ignored.
    A value of zero (or less) is obeyed — it is how the operator turns
    the breaker off without removing it.
    """
    raw = os.environ.get(ENV_BREAKER_WINDOW_SEC)
    if raw is None or not raw.strip():
        return _BREAKER_WINDOW_SEC_DEFAULT
    try:
        return float(raw)
    except (TypeError, ValueError):
        return _BREAKER_WINDOW_SEC_DEFAULT


def breaker_streak() -> int:
    """How many consecutive errors the breaker needs before it trips.

    ``PDT_429_BREAKER_STREAK`` — unset, blank or unreadable falls back
    to three. A value below one is raised to one: a breaker that needs
    zero errors is not a breaker, it is a switch.
    """
    raw = os.environ.get(ENV_BREAKER_STREAK)
    if raw is None or not raw.strip():
        return _BREAKER_STREAK_DEFAULT
    try:
        value = int(raw)
    except (TypeError, ValueError):
        return _BREAKER_STREAK_DEFAULT
    return max(1, value)


def breaker_scenes() -> FrozenSet[str]:
    """The scenes the breaker is armed for.

    ``PDT_429_BREAKER_SCENES`` — a comma- or space-separated list of
    scene names. Unset falls back to ``{"execution"}``; a list that
    names nothing also falls back, because "no scene" is not a
    configuration — it is a typo that would silently disarm the
    breaker everywhere.
    """
    raw = os.environ.get(ENV_BREAKER_SCENES)
    if raw is None:
        return _BREAKER_SCENES_DEFAULT
    names = frozenset(name for name in raw.replace(",", " ").split() if name)
    return names or _BREAKER_SCENES_DEFAULT


class _StreamStallBreaker:
    """Has this stream been erroring for a long time without producing?

    The rule, in one sentence: a stall is ``streak`` consecutive
    ``api_error`` events that span at least ``window_sec`` seconds
    without a production line in between.

    The three kinds of event the stream carries, and what each does to
    the state:

    * a **production** line (``assistant`` / ``user``) ends the streak
      and restarts the window. The stream is alive, and everything the
      breaker was counting is stale;
    * an **error** (``system`` with subtype ``api_error``) counts
      towards the streak and starts the window if this is the first
      error of the run;
    * anything else (``system/init``, ``result``, ...) is neither. It
      must not count towards the streak and it must not clear it
      either — a stream event that says nothing about production is not
      evidence of production.

    The window is measured from the FIRST error of the current streak,
    not from the last production line. That choice matters: a stream
    that produced something a while ago and then answered three rate
    limits in three seconds is busy, not wedged, and measuring from the
    old production line would break it on the strength of a silence
    that had nothing to do with the errors.

    Args:
        window_sec: How long the errors must span. Zero or less
            disables the breaker entirely.
        streak: How many consecutive errors are needed.
    """

    def __init__(self, window_sec: float, streak: int):
        self.window_sec = float(window_sec)
        self.streak_required = max(1, int(streak))
        #: How many errors in the current run.
        self._streak = 0
        #: When the current run started, i.e. when its first error
        #: arrived. ``None`` until there is one.
        self._base: Optional[float] = None

    def observe(self, event_type: str, subtype: str, now: float) -> bool:
        """Feed one stream event in; ``True`` means "break this stream".

        Args:
            event_type: The stream-json event type (``"system"``,
                ``"assistant"``, ``"user"``, ...).
            subtype: The event's subtype. For a ``"system"`` event this
                is what says ``api_error`` from ``init``.
            now: The current time on the caller's clock
                (``time.monotonic()`` in production). It is passed in
                rather than read here so the state machine stays pure
                and testable without a clock.

        Returns:
            ``True`` when this event completes a stall — at least
            ``streak`` consecutive errors spanning at least
            ``window_sec`` seconds.
        """
        if self.window_sec <= 0:
            # Disabled by the operator. Nothing is counted and nothing
            # is reported: a breaker that is off must not even keep
            # state, or turning it back on would resume a stale
            # streak.
            return False

        if event_type in ("assistant", "user"):
            # A production line. The streak ends here and the window
            # starts over: the next error is measured against the last
            # thing the stream actually produced.
            self._streak = 0
            self._base = None
            return False

        if event_type == "system" and subtype == "api_error":
            self._streak += 1
            if self._base is None:
                self._base = float(now)
            if (
                self._streak >= self.streak_required
                and (float(now) - self._base) >= self.window_sec
            ):
                return True
            return False

        # Everything else is neither production nor an error.
        return False


#: The message the stall breaker raises as.
#:
#: The wording is load-bearing: it carries 「用量上限」, which is one of
#: the exhaustion markers in
#: ``dynamic_provider_concurrency.EXHAUSTION_ERROR_MARKERS``. The
#: classification reads the PROSE before the status, so this ApiError —
#: whose status is ``429`` — is classified as ``exhausted`` rather than
#: as a rate limit. That is the bucket that parks the provider and moves
#: the dispatch on to the next one, which is exactly what a stream that
#: has been erroring for minutes without producing anything needs. A
#: plain ``429`` would have earned the short rate-limit park and a retry
#: against the same dead stream.
STREAM_BREAKER_TEXT = (
    "Provider stream stalled on repeated 429 api_error events with no "
    "output inside the stall window (用量上限 reached). The child process "
    "was terminated gracefully; the dispatch moves on to another provider."
)


#: The wall-clock cap for ONE verification LLM query (2026-11-01).
#:
#: The heartbeat makes a waiting dispatch VISIBLE — one
#: ``coding_query_progress`` line per interval — but visible is not
#: bounded: a dispatch could keep a healthy heartbeat for hours and the
#: operator watching the log would see nothing wrong.  This is the
#: ceiling that ends it: a query that outstays the cap has its process
#: group killed and fails with ``HardTimeoutError``, the class the
#: verification layer routes into auto-split / auto-refine.
#:
#: The number is not arbitrary.  It sits ABOVE the 900 s silence
#: threshold (a dispatch that keeps printing is not silent, and killing
#: it would kill a healthy call) and BELOW the 3600 s watchdog hard
#: cap (otherwise the outer watchdog would fire first and this cap
#: would be decoration).
VERIFICATION_LLM_QUERY_CAP_SECONDS: float = 2700.0

#: The environment variable that overrides the cap.
VERIFICATION_LLM_QUERY_CAP_ENV = "PDT_VERIFICATION_LLM_TIMEOUT_SECONDS"


def _verification_query_cap_seconds() -> float:
    """The wall cap for one verification LLM query, in seconds.

    The environment override wins over the default.  A value that is
    not a number, or that is not positive, falls back to the default
    rather than to a dispatch that dies on its first tick.
    """
    raw = os.environ.get(VERIFICATION_LLM_QUERY_CAP_ENV)
    if raw is None or not str(raw).strip():
        return VERIFICATION_LLM_QUERY_CAP_SECONDS
    try:
        value = float(str(raw).strip())
    except (TypeError, ValueError):
        return VERIFICATION_LLM_QUERY_CAP_SECONDS
    if value <= 0:
        return VERIFICATION_LLM_QUERY_CAP_SECONDS
    return value


#: The environment variable that carries the working root into the child
#: process.  The CLI folds its settings scopes into the process
#: environment last, so the same name is also written into the
#: ``--settings`` payload; the child therefore reads one authoritative
#: value — and it is always *this* tool's root, never one inherited
#: from the server's environment.
WORK_ROOT_ENV = "PDT_WORK_ROOT"


class ClaudeCodingTool(CodingTool):
    """Claude Code CLI tool using stdin/stdout stream-json protocol.

    Implements three-layer hang protection:
    1. Event idle timeout — if no stream-json line arrives within N seconds,
       close stdout pipe to unblock the read loop.
    2. Graceful shutdown — stdin EOF → wait → SIGTERM → SIGKILL.
    3. Stderr capture — on process failure, stderr is included in the error.
    4. Cross-thread process kill — when ThreadPoolExecutor timeout fires,
       the underlying claude sub-process is explicitly killed to prevent leaks.
    """

    # NOTE: DEFAULT_IDLE_TIMEOUT / DEFAULT_TOTAL_TIMEOUT are inherited from
    # ``CodingTool`` (2026-09-15) so every tool class shares one budget —
    # do not re-declare them here.
    MAX_TIMEOUT_RETRIES = 2      # max provider fallback retries on timeout
    # 2026-10-22 — how long a rate-limited provider is waited out before
    # the dispatch gives up on it and rotates to the next one.
    #
    # A 429 that reads as a *rate limit* (the vendor's code ``2062``)
    # is not a dead provider: the window reopens in seconds, and the
    # old behaviour — park the provider for the quota window, exclude
    # it and re-dispatch elsewhere — threw away a healthy provider
    # over a refusal that a coffee break would have cleared. So the
    # wait comes first, on the SAME provider, growing as the provider
    # keeps saying no: 5s, 10s, 20s, 40s. Only when the last of those
    # is also refused does the provider get parked and swapped.
    #
    # The growing figures are the point: a provider that answers a
    # refusal after 10 seconds is being asked too fast, and the wait
    # that clears it grows with the number of refusals already spent.
    #
    # 2026-10-27 — the ladder was cut in half: 5s, 10s, 20s, 40s. The
    # old one (10s, 20s, 40s, 80s) cost 150 seconds to give up on ONE
    # provider, and the incident that prompted this change had a
    # sub-agent sitting on a single refusal for 38 minutes while a
    # healthy provider sat idle behind it in the chain. The chain comes
    # first: a refusal that clears itself in seconds is worth a short
    # wait, and a wait measured in minutes is just a slow way of not
    # trying the next provider.
    RATE_LIMIT_BACKOFF_SEC = (5.0, 10.0, 20.0, 40.0)
    # 2026-09-17 — an empty reply (subprocess exited, no assistant text)
    # is retried on a FRESH session, not with ``--resume``: the session
    # id we asked for was never created, so resuming it can only fail
    # again (~0.4s, "Invalid session ID" — measured). Two retries with a
    # 2s/4s backoff rides out the transient cases (provider 5xx burst,
    # momentary connection failure) without accumulating a long delay.
    MAX_EMPTY_RESPONSE_RETRIES = 2
    EMPTY_RESPONSE_RETRY_BACKOFF_SEC = 2.0
    # 2026-12-18 — the budget of the ACCOUNT ROTATION, in the same
    # shape as the empty-response retry's. The rotation used to be
    # bounded by the account pool: when the pool ran out, the rotation
    # raised, and that was the end of it. That bound is a fact about
    # the machine rather than a decision of this policy — the same
    # refusal could be retried twice on one machine and twenty times on
    # the next — so the budget is written down here instead.
    #
    # The wait between two accounts is written down with it, for the
    # same reason the empty-response wait is: a retry that fires the
    # instant the refusal came back asks the next account for the same
    # thing at the same moment, and the wait grows with the attempt
    # number.
    MAX_MCODE_QUOTA_RETRIES = 2
    MCODE_QUOTA_RETRY_BACKOFF_SEC = 2.0
    # How long ONE attempt at taking a provider slot polls for it before
    # the dispatch re-decides. Overridable per-process with
    # PDT_PROVIDER_SLOT_WAIT_SEC.
    #
    # It is no longer a bound on the queue: a saturated tier is waited out
    # for as long as it takes (see ``_slot_wake_step_sec``), because a
    # slot is a lease inside this process that the agent holding it will
    # hand back when it finishes. What this bounds is a single attempt's
    # own polling, so a dispatch hands a long queue over to its parked
    # step-by-step wait quickly enough to be responsive and slowly enough
    # not to re-check a free slot in a loop. Setting it to 0 makes every
    # attempt a single look.
    PROVIDER_SLOT_WAIT_SEC = 300.0
    GRACEFUL_STOP_TIMEOUT = 120  # seconds to wait after stdin close

    # 2026-09-08: HARD cap constant. Subclasses (verification_subagent)
    # enforce an absolute 1-hour wall-clock ceiling via this constant; the
    # inner adaptive timer (DEFAULT_TOTAL_TIMEOUT=900s) is the primary
    # kill signal but can be skipped on truly pathological cases.
    HARD_WALL_CLOCK_TIMEOUT_SECONDS: int = 3600

    # 2026-11-01 — the WALL CAP for one dispatch of this tool.
    #
    # ``None`` (the default) means "no ceiling": the tool behaves
    # exactly as it did before this attribute existed.  A number means
    # "a dispatch that has been in flight for this many seconds is
    # killed and fails with a ``HardTimeoutError``" — the verification
    # scene sets it, because a heartbeat that says "still here" for
    # four hours is not a heartbeat, it is a slow leak.
    #
    # It is a CLASS attribute on purpose: a tool built without
    # ``__init__`` (several tests do that) must not blow up on an
    # attribute that has a default.
    query_wall_cap_seconds: Optional[float] = None
    # The reporter watching the dispatch in flight, when there is one.
    # The reporter owns the cap's timer; this is how the dispatch
    # itself finds out that the cap fired (the failure has to surface
    # where the dispatch can see it).
    _current_query_reporter: Optional["_QueryProgressReporter"] = None

    # --- Prompt compaction (mirrors Claude Code context compression) ---
    MAX_PROMPT_TOKENS = 180_000   # target ceiling; leaves 20K headroom below 200K limit
    MAX_TOKENS_PER_FILE = 15_000  # per-file truncation cap (mirrors POST_COMPACT_MAX_TOKENS_PER_FILE)
    COMPACT_BUFFER_TOKENS = 5_000 # safety buffer after compaction

    # Auto-compact window handed to the CLI for every sub-agent, in tokens.
    # Distinct from MAX_PROMPT_TOKENS above: that one caps the *initial*
    # prompt PDT sends, this one caps the *session* the CLI accumulates
    # across turns. CLAUDE_CODE_AUTO_COMPACT_WINDOW takes a plain integer in
    # [100000, 1000000] -- a suffixed "384k" reads as 384 and clamps to the
    # floor. The effective window is still min(this, model's context window).
    SUBAGENT_AUTO_COMPACT_WINDOW = "384000"

    TRUNCATION_MARKER = (
        "\n\n[... content truncated for context limit; "
        "use Read on the file path if you need the full text]"
    )
    FILE_BLOCK_RE = r'FILE:\s*(?P<path>[^\n]+)\n```[\w]*\n(?P<content>[\s\S]*?)\n```'

    @staticmethod
    def _normalize_model_type(value: Optional[str]) -> str:
        if value is None:
            return "medium"
        v = str(value).strip().lower()
        if v in ("complex", "high", "hard", "advanced"):
            return "complex"
        return "medium"

    @staticmethod
    def _get_live_provider_priority() -> Optional[List[str]]:
        """Read the provider priority chain at call time (hot-reload friendly).

        The ONLY source is the ``PDT_PROVIDER_PRIORITY`` env var — a
        comma-separated list of provider names as they appear in CC
        Switch (e.g. ``"Vendor A Pro,Vendor D API"``). Reading it per
        call means an operator can reorder the chain without restarting
        the backend.

        Two older sources are deliberately gone:

        * ``_base.yaml``'s ``provider_priority`` block — the file is
          product content shipped to every user, while a priority chain
          is one operator's deployment. It also contradicted the
          provider optimizer, whose whole job is to own that order: a
          list compiled into a shipped file would silently outrank the
          runtime decision.
        * ``~/.pdt/config.yaml`` — never written by anything, and not
          under the documented config directory. Deployment-specific
          configuration lives in ``.config/`` (see README.md).

        Returns ``None`` — not an empty list — when nothing is set, so
        the caller can tell "unconfigured" apart from "configured, empty"
        (both end up meaning "no chain", but only one is a mistake).
        """
        env_pri = os.environ.get("PDT_PROVIDER_PRIORITY")
        if env_pri:
            result = [p.strip() for p in env_pri.split(",") if p.strip()]
            if result:
                return result
        return None

    # 2026-09-13: _resolve_model REMOVED. Model management is delegated
    # entirely to CC Switch — the selected provider row's own
    # ANTHROPIC_* model env block is forwarded verbatim by the dispatch
    # walk, and scene → provider routing (provider_routing.py) decides
    # which provider candidates a call may use. The complex/medium
    # model_map tiering had degenerated to identical values anyway.

    def __init__(self, model: Optional[str] = None, logger=None, api_key: Optional[str] = None,
                 model_type: Optional[str] = None, model_map: Optional[Dict] = None,
                 provider_priority: Optional[list] = None,
                 mcp_config: Optional[str] = None,
                 settings: Optional["Path"] = None,
                 hook_stdin: Optional[Dict] = None,
                 base_url: Optional[str] = None,
                 auth_token: Optional[str] = None,
                 scene: Optional[str] = None,
                 concurrency_tracker=None,
                 plan_mode: Optional[str] = None,
                 *,
                 cwd: Union[str, Path],
                 advisor: Optional[str] = None):
        # Default: inherit from parent process env (no override).
        # Only when explicitly passed do we override the child process.
        self.model = model
        self.api_key = api_key
        # advisor: the model a run may consult for a second opinion.
        #
        # ``None`` means the caller named none, and the backend's own
        # default applies; ``"off"`` means "consult nobody", and is a
        # decision like any other -- it is put on the command line
        # rather than dropped, so a run that consulted nobody says so.
        # A backend that has no advisor is told nothing: the value only
        # reaches a command line that could honour it.
        self.advisor = advisor
        # 2026-10-29 — the working root is a contract, not a default.
        #
        # ``cwd`` is a required keyword: a tool cannot be born without
        # a named tree, because ``subprocess.Popen(cwd=None)`` runs the
        # child in the backend server's working directory — the checkout
        # the server was started from, and the checkout a review's
        # citations were read from when this repair's incident
        # happened.
        #
        #   * a named tree: the caller says which checkout this call is
        #     about.  ``self.cwd`` keeps the value as it was named (the
        #     child is started there and the file-lock broker derives
        #     its socket from it), and ``self.work_root`` records the
        #     tree's *realpath* — the canonical name, so two spellings
        #     of one checkout can never be read as two checkouts.
        #   * an explicit ``cwd=None``: a caller who meant to name a
        #     checkout and named nothing.  That is refused here, at
        #     once: the child would silently run in the server's
        #     directory — the checkout the review's citations were read
        #     from in the incident this closes.
        #   * an empty ``cwd``: the same mistake spelled differently.
        #     ``Path("").resolve()`` is the process's own directory.
        #
        # The message is EXACTLY ``explicit cwd required``: that string
        # is the contract, and a caller (or a test) that matches on it
        # must not have to match a paragraph to find it.  What to do
        # about it rides along as a note, so the traceback still says
        # it while the message stays the contract's own words.
        if cwd is None:
            err = ValueError("explicit cwd required")
            err.add_note(
                "ClaudeCodingTool must be told which checkout to run in "
                "— cwd=None would make the child process inherit the "
                "backend server's working directory. Name the tree the "
                "call is about."
            )
            raise err
        if not str(cwd).strip():
            err = ValueError("explicit cwd required")
            err.add_note(
                "ClaudeCodingTool must be told which checkout to run in "
                "— an empty cwd resolves to the backend server's working "
                "directory."
            )
            raise err
        self.cwd = cwd
        self.work_root = str(Path(cwd).resolve())
        self.logger = logger
        # base_url / auth_token: explicit SubagentConfig-driven env
        # overrides (decision 2/3 plumbing). When passed, the
        # subprocess ANTHROPIC_BASE_URL / ANTHROPIC_AUTH_TOKEN env
        # vars come from this pair and bypass provider selection
        # (so the SubagentConfig's provider is the single
        # source of truth).
        self.base_url = base_url
        self.auth_token = auth_token
        # mcp_config: path to a JSON file (or inline JSON string) of MCP
        # server definitions, passed to `claude -p` via --mcp-config.
        # The Claude subprocess does NOT auto-read ~/.claude.json's
        # mcpServers block — it must be injected explicitly. Used by
        # VerificationAgent._execute_ui_validation to load puppeteer.
        self.mcp_config = mcp_config
        # settings: path to a SubagentConfig-written tmpfile (decision 2/3).
        # When set, the file is passed to the Claude subprocess via
        # `--settings <path>` so the SDK can resolve ANTHROPIC_* env
        # overrides and PostToolUse hook scripts without polluting
        # ~/.claude/settings.json.
        self.settings = settings
        # _settings_template_cache: the template payload exactly as read
        # off disk, before this module stamps PDT_* keys or appends the
        # guard hook onto it.
        #
        # Why the tool keeps a copy of a file it does not own: the
        # template lives in a ``private_dir()`` that anything sweeping
        # ``~/.pdt-scratch`` can take away mid-run. Once gone it cannot
        # be rebuilt — the hooks and the ``defer_provider_config``
        # payload only exist in that file, and ``self.settings`` is a
        # path string, not the content. Caching the pristine payload at
        # read time is the only copy that survives the sweep, and it is
        # what lets a later dispatch on THIS instance self-heal instead
        # of handing the CLI a dangling path.
        #
        # Instance-level on purpose: the empty-output retry loop calls
        # ``_run_claude_interactive`` again on the same ``self``, so a
        # template that vanished between two attempts of one task is
        # still recoverable.
        self._settings_template_cache: Optional[dict] = None
        # hook_stdin: pass-through payload (decision 4) forwarded to
        # PostToolUse hooks (e.g. task_type, task_summary). Stored on
        # the instance so the subprocess invoker can append it to the
        # hook's stdin stream.
        self.hook_stdin = hook_stdin or {}
        # scene: workflow scene for provider routing (2026-09-13).
        # ``None`` means no scene routing, so the dispatch falls back to
        # ``provider_priority``; when set, every dispatch re-resolves the
        # scene chain via ``provider_routing.resolve_provider_chain``
        # (hot-reload friendly) and uses its candidates exclusively.
        self.scene = scene
        # 2026-11-18: the plan's mode, when this tool belongs to a plan
        # that declared one.  ``None`` means "this tool is not part of a
        # plan" -- an ordinary coding task carries no mode, and the
        # settings payload must not grow one.  When it IS set, the value
        # is stamped into the payload's ``env`` (see ``_stamp_plan_mode``)
        # so the child process runs in the mode its plan asked for.
        self.plan_mode = plan_mode
        # 2026-11-10 — the wall cap for a verification query is a
        # CONSTRUCT-TIME default, not something a caller has to
        # remember to set.  It used to be applied by a helper in the
        # verification loop, at two call sites, which meant every
        # OTHER way of building a verification tool (the scoped clone
        # the sub-agent builds per VP, for one) silently lost the cap:
        # a tool with no cap never expires, and a dispatch that never
        # expires is the thing this cap exists to prevent.
        #
        # Only the ``verification`` scene is capped.  Every other scene
        # keeps the class default ``None`` — "no ceiling" — so a tool
        # outside verification does not grow a kill path it never had.
        if self.scene == "verification":
            self.query_wall_cap_seconds = _verification_query_cap_seconds()
        # current_call_model: the ANTHROPIC_MODEL env value stamped on
        # the child process for the in-flight call (usage-registry
        # metadata). Set per dispatch inside _run_claude_interactive.
        self.current_call_model: Optional[str] = None
        # model_type: retained as inert task metadata (planner's
        # complex/medium annotation). 2026-09-13: it no longer routes
        # model selection — model management is delegated to CC Switch
        # (the provider row's own env block) and scene → provider
        # routing selects the tier.
        self.model_type = self._normalize_model_type(model_type)
        self.model_map = model_map or {}
        # provider_priority resolution (re-read on every
        # _run_claude_interactive, never cached):
        #   1. an explicit provider_priority=... argument (tests / overrides)
        #   2. the PDT_PROVIDER_PRIORITY env var
        # There is no third source. Entries are provider NAMES as CC
        # Switch spells them — see the note above ``class CodingTool``.
        # An unconfigured chain stays empty, which the dispatch reads as
        # "no chain to walk" and hands the call to the parent process
        # config (with no CC Switch, that is the user's own Claude Code
        # settings).
        if provider_priority:
            self.provider_priority = [str(p) for p in provider_priority]
        else:
            self.provider_priority = [
                str(p) for p in (self._get_live_provider_priority() or [])
            ]
        # Inherit mode (2026-09-24): CC Switch is a *plugin*, not a
        # prerequisite. When it is absent there are no provider rows to
        # read, no chain to order and nothing to fail over between — the
        # user's own Claude Code configuration is already the answer, and
        # the only correct behaviour is to not interfere with it.
        # Resolved once per tool instance: the answer cannot change while
        # a run is in flight, and probing per dispatch would put a sqlite
        # open in front of every LLM call.
        self.inherit_providers: bool = self._detect_inherit_mode()
        # The child this dispatch is running, while it is running. The
        # runner owns the child; the tool keeps the handle so that
        # ``/stop`` can reach it. It is typed loosely on purpose: the
        # spawn itself belongs to the runner now, so this module never
        # constructs the object, it only carries it.
        self._current_process: Optional[Any] = None
        self._process_lock = threading.Lock()
        # Concurrency slot bookkeeping for capacity-gated scene routing
        # (2026-09-17). Defaults to the process-wide tracker the FastAPI
        # lifespan publishes (``RuntimeState.dynamic_tracker``); a
        # per-call private tracker would count only this tool's own work
        # and the per-provider caps would not bind.
        self._concurrency_tracker = concurrency_tracker or get_shared_tracker()
        # 2026-10-29 — why each excluded provider was excluded.
        #
        # The exclusion set only ever held the provider's NAME, so the
        # reason was gone by the time the provider came back: the
        # readmission event could say "Vendor A is back" but not
        # "Vendor A is back from the 500 that took it out". This is that
        # memory: provider -> the kind of the failure it was excluded
        # for (``other`` / ``rate_limited`` / ``exhausted`` / ``fatal``,
        # or ``timeout`` for the timeout fallback).
        #
        # It is written in exactly one place — the moment a provider is
        # appended to the exclusion set — and it is read for DIAGNOSIS
        # ONLY. No routing decision reads it: the failure kind still
        # decides what happens to a provider (park / wait / exclude /
        # give up) exactly as before. A provider that is missing from
        # here is read as ``"unknown"``.
        self._excluded_provider_kinds: Dict[str, str] = {}
        # 2026-10-29 — the providers already let back in by the quota
        # wait, and the bound that makes the readmission happen ONCE.
        #
        # The readmission undoes an exclusion that has expired: a
        # provider dropped for a transient error is let back in when
        # the fleet is about to wait for budget it still has. It is not
        # a way of keeping a provider out and then letting it in for as
        # long as the caller keeps failing, so the names that have been
        # readmitted are kept here and are not readmitted again.
        #
        # The ledger lives on the tool, NOT on the dispatch: every
        # retry builds a fresh ``_run_claude_interactive``, and a
        # per-dispatch ledger would let a provider that fails again be
        # let back in on every single retry — "excluded, readmitted,
        # failed, excluded, readmitted" for as long as the call lasts.
        # It is cleared once per USER-level dispatch instead (see
        # ``query`` and ``query_json``), so a provider that failed once
        # in this call may come back once, and a second failure stands.
        self._quota_readmitted_providers: set = set()
        # How long a dispatch waits for a free pool slot before giving up
        # and falling back to the parent config. Bounded well inside the
        # 900s default total timeout / 1800s executor task timeout so
        # queueing alone can never trip a timeout.
        try:
            self.provider_slot_wait_sec = float(
                os.environ.get("PDT_PROVIDER_SLOT_WAIT_SEC", "")
                or self.PROVIDER_SLOT_WAIT_SEC
            )
        except (TypeError, ValueError):
            self.provider_slot_wait_sec = float(self.PROVIDER_SLOT_WAIT_SEC)
        # Watchdog-visible signal: monotonic timestamp of the most recent
        # stdout line read from the current subprocess. The sub-agent
        # registry watchdog uses this to distinguish "LLM hang, stdout
        # silent" (truly stuck) from "long pytest run, stdout streaming"
        # (still making progress, do not kill). None means no subprocess
        # has produced output yet this call.
        self._last_output_ts: Optional[float] = None
        # The budget bounding this call, when something upstream owns one
        # and wants parked time excluded from it. None is the ordinary
        # case — a caller with no budget of its own — and every use
        # below is guarded, so an unset clock simply means nothing here
        # is accounted to anyone. See WorkClock.
        self._work_clock: Optional["WorkClock"] = None
        # 2026-09-14: the LAST stdout line itself, so
        # callers can surface real progress (pytest's progress bar, tool
        # names) instead of only knowing "something arrived". The
        # verification sub-agent pumps this into its attempt log, which
        # is what the staleness watchdog measures — a live pytest that
        # keeps printing progress lines can no longer look stalled.
        self._last_output_line: str = ""
        # 2026-12-15 — the last dispatch's heartbeat: which source the
        # run's liveness was measured against, and whether the watchdog
        # judged it stuck.  The executor reads it to write the task's
        # own row of the execution log.
        self.last_heartbeat_report: Optional[Dict[str, Any]] = None
        # Per-call state: which provider was just attempted in the current
        # _run_claude_interactive call. NOT a sticky "permanent skip" flag — every
        # call re-evaluates Vendor B/Vendor A availability fresh (see
        # _run_claude_interactive below). A previous failure must never permanently
        # blacklist a provider.

    @staticmethod
    def _load_api_key_from_env() -> Optional[str]:
        """Load ANTHROPIC_API_KEY from environment or the CWD's .env file.

        This is a utility for callers to discover the key explicitly;
        the CodingTool itself does NOT auto-inject it — only explicit
        api_key=... triggers injection.

        We deliberately only check the immediate CWD's ``.env`` and
        do NOT walk up the parent chain. Walking up risks leaking a
        key from a parent project's ``.env`` when the test (or the
        tool) runs in a subdirectory — e.g. CI running the backend
        suite from ``backend/`` would otherwise pick up the project
        root's ``.env`` and surface a key in test runs that
        ``monkeypatch.delenv`` already cleared from the environment.
        """
        key = os.environ.get("ANTHROPIC_API_KEY")
        if key:
            return key

        dotenv = Path.cwd() / ".env"
        if dotenv.exists():
            try:
                with open(dotenv, "r", encoding="utf-8") as f:
                    for line in f:
                        line = line.strip()
                        if line.startswith("ANTHROPIC_API_KEY="):
                            return line[len("ANTHROPIC_API_KEY="):].strip().strip('"').strip("'")
            except Exception:
                pass
        return None

    @staticmethod
    def _detect_inherit_mode() -> bool:
        """True when providers should be inherited from Claude Code itself.

        CC Switch is a *plugin*. It is how one operator manages a fleet
        of providers; it is not something this project may assume exists.
        On a machine without it there are no provider rows, no chain to
        order and nothing to fail over between — but there is still a
        working Claude Code, which is the only reason any of this runs at
        all. So the answer is not to degrade gracefully through a
        provider walk that can only fail; it is to step out of the way.

        ``PDT_PROVIDER_MODE`` pins the mode (``inherit`` or ``cc-switch``),
        so an operator can force it and a test can set it without having
        to fabricate a database or its absence.
        """
        override = os.environ.get("PDT_PROVIDER_MODE", "").strip().lower()
        if override == "inherit":
            return True
        if override == "cc-switch":
            return False
        try:
            from cc_switch import probe

            return not probe().available
        except Exception:  # noqa: BLE001 - a probe must never take the fleet down
            # The probe contract is "never raises"; if that is ever
            # broken, assume CC Switch is present. That preserves the
            # behaviour of every deployment that has one, and the ones
            # that do not are a subset of the ones that do.
            return False

    @staticmethod
    def _load_provider_from_db(provider_name: Optional[str] = None) -> dict:
        """Resolve a provider's connection config.

        Two distinct questions, two distinct answer sources:

        * **With a name** — "what are the credentials for the provider
          CC Switch calls ``X``?" Reads the cc-switch SQLite DB row
          named exactly ``X`` and nothing else. A named provider with no
          row is *unavailable*, and that is the honest answer: the one
          thing we must not do is answer a named lookup from the ambient
          environment, because the environment describes *an* endpoint
          and never says which provider it belongs to (see
          :meth:`_load_provider_from_env`).

        * **With no name** — "which provider is this process already
          configured for?" There is nothing to look up, so the ambient
          environment (``ANTHROPIC_BASE_URL`` / ``ANTHROPIC_AUTH_TOKEN``)
          IS the configuration. This is the no-CC-Switch path.

        Returns:
            ``{"base_url": ..., "api_key": ..., "models": {...}}`` on
            success, or an empty dict when the relevant source has no
            usable entry.
        """
        if provider_name:
            cfg = ClaudeCodingTool._load_provider_from_cc_switch_db(provider_name)
            if cfg.get("base_url") and cfg.get("api_key"):
                return cfg
            return {}

        cfg = ClaudeCodingTool._load_provider_from_env()
        if cfg.get("base_url") and cfg.get("api_key"):
            return cfg
        return {}

    @staticmethod
    def _load_cc_switch_current_provider() -> Optional["ProviderConfig"]:
        """The provider CC Switch is *currently routing* Claude traffic to.

        2026-09-21: the legacy walk still answers "which provider?" by
        asking CC Switch for the one it is actually routing to. CC
        Switch owns the routing decision, so its current selection is
        the only honest answer for which provider a scene-less dispatch
        should use.

        Resolution: ``~/.cc-switch/settings.json::currentProviderClaude``
        (the provider id) → the matching ``providers`` row for
        ``app_type='claude'`` → its ``settings_config.env`` block.
        Falls back to the row flagged ``is_current``, then to ``None``.

        Returns a dispatchable :class:`cc_switch.ProviderConfig`, or
        ``None`` when CC Switch is not reachable / has no current
        provider. Never raises — callers treat a falsy result as "ask
        someone else".
        """
        from cc_switch import current_provider

        return current_provider()

    @staticmethod
    def _load_provider_from_cc_switch_db(provider_name: str) -> dict:
        """Source 1: the CC Switch row named ``provider_name``.

        The name is used verbatim — it IS the provider's identity (see
        the note above ``class CodingTool``). Finding the row and parsing
        it belong to :mod:`cc_switch`, which hands back a normalized
        :class:`cc_switch.ProviderConfig`; what stays here is the
        projection into the flat shape the dispatch walks,
        plus the rule that a row is only usable when it carries *both*
        an endpoint and a credential.

        Returns ``{"base_url", "api_key", "models"}``, or an empty dict
        when there is no such row or it cannot drive a sub-agent.
        """
        from cc_switch import CCSwitchError, get_provider

        try:
            cfg = get_provider(provider_name)
        except CCSwitchError:
            # This sits on the dispatch path, where "there is no usable
            # CC Switch row for this provider" is an ordinary answer that
            # the caller already handles by falling through. A missing or
            # unreadable database is the same answer — not an error, and
            # certainly not one that should abort a dispatch.
            return {}
        if cfg is None or not cfg.is_dispatchable():
            return {}
        return {
            "base_url": cfg.base_url,
            "api_key": cfg.api_key,
            "models": cfg.models,
        }

    @staticmethod
    def _load_provider_from_env() -> dict:
        """The provider the *process environment itself* describes.

        Reads ``ANTHROPIC_BASE_URL`` / ``ANTHROPIC_AUTH_TOKEN`` and
        rejects the PROXY MANAGED sentinel (both the spaced and
        underscored spellings) — it would route the sub-agent through
        cc-switch's currently-active provider instead of the one this
        walk selected, defeating any explicit ordering.

        This source is deliberately **nameless**: the environment
        describes *an* endpoint, never which provider it belongs to.
        That is why :meth:`_load_provider_from_db` only consults it when
        no provider name was requested. Answering a named lookup from
        here would hand back one provider's endpoint under another
        provider's name — a call logged as
        ``vendor-a-pro`` with a hard-coded ``m2.7`` model was in fact
        billed by CC Switch to vendor-d-lite.
        """
        base_url = os.environ.get("ANTHROPIC_BASE_URL", "")
        auth_token = os.environ.get("ANTHROPIC_AUTH_TOKEN", "")
        # Reject the PROXY MANAGED sentinel explicitly — it would
        # route through cc-switch's currently-active provider,
        # defeating the explicit fallback ordering. The caller can
        # still get PROXY MANAGED by setting ANTHROPIC_BASE_URL /
        # ANTHROPIC_AUTH_TOKEN directly (no env-rejection happens
        # then).
        #
        # Both spellings are rejected:
        #   * "PROXY MANAGED" (with space) — cc-switch legacy format
        #   * "PROXY_MANAGED" (with underscore) — cc-switch writes
        #     this form when the proxy is active and the app's
        #     environment-checker warns about it (see
        #     feedback-claude-proxy-managed-sentinel.md)
        if not base_url or not auth_token:
            return {}
        normalized = auth_token.strip().upper().replace("_", " ")
        if normalized == "PROXY MANAGED":
            return {}
        return {
            "base_url": base_url,
            "api_key": auth_token,
            "models": {},  # no model mapping available from env
        }

    @staticmethod
    def _check_provider_availability(provider_name: str) -> Tuple[bool, dict]:
        """Can this provider serve a call right now?

        ``provider_name`` is the provider's CC Switch name — the scene
        chain and the priority chain both yield names verbatim, so there
        is nothing to translate. Availability is satisfied by a usable
        ``base_url`` + ``api_key`` in the DB row.

        The ``/v1/models`` network probe that used to live here is gone.
        It fired once per candidate per dispatch with a 10s timeout, so a
        chain of unavailable providers could add tens of seconds of
        latency to a call that was going to fall back anyway — and it
        answered a question the answer to which is already known to be
        unreliable (CC Switch's own logs showed 100% provider success
        while the probe reported failures). A provider that has a row but
        is actually unreachable now fails at the request, where the
        dispatch's error handling can see the real status code.

        Returns ``(is_available, config_dict)`` with
        ``{"base_url", "api_key", "models"}`` from the row, or
        ``(False, {})`` when there is no usable row.
        """
        cfg = ClaudeCodingTool._load_provider_from_db(provider_name)
        if cfg.get("base_url") and cfg.get("api_key"):
            return True, cfg
        return False, {}

    # 2026-09-24: the per-provider availability wrappers REMOVED.
    #
    # ``_check_vendor-b_availability`` / ``_check_vendor_a_pro_availability``
    # / ``_check_vendor-b_glm_availability`` each hard-coded one operator's
    # provider name, and the dispatch resolved them by *deriving a method
    # name from the provider key* (``vendor-b-pro`` → ``getattr(tool,
    # "_check_vendor-b_glm_availability")``). That made a provider's
    # existence depend on a Python method existing — the opposite of what
    # the config file is for. One checker, keyed by name, replaces all
    # three.
    #
    # The peak-hour policy these wrappers once carried now lives ONLY in
    # the producer's rule engine, which expresses it as a
    # priority demotion. The demotion reaches this layer through the
    # chain ORDER — the walk simply takes the first available provider,
    # so a demoted provider is picked last without this module knowing
    # anything about peak hours.

    # ================================================================
    # Interactive mode (M1 migration)
    # ================================================================
    #
    # Background: tasks_generator / prd_generator etc. invoke the LLM
    # via ``query_json`` which delegates to ``_run_claude_interactive``. The previous
    # design used ``--print`` mode (single-shot, no conversation state,
    # no Read/Bash/Edit tool access). Smoke v11+ surfaced the failure
    # mode: the LLM could not call Read to fetch the upstream PRD/
    # arch/test content and instead returned ``{"error": "..."}`` or
    # ``{"tasks": []}`` ~33% of the time.
    #
    # The fix (M1): invoke Claude Code in **interactive** mode (the
    # default; no ``--print``). Interactive mode exposes the full Read/
    # Bash/Edit tool set, lets the LLM multi-turn Read the upstream
    # docs, and supports ``--resume <session_id>`` for follow-up calls.
    #
    # Stream-json OUTPUT is still used (--output-format stream-json) so
    # the parent process can read assistant events as a JSON event
    # stream. INPUT goes through plain text stdin — interactive mode's
    # default. The LLM naturally terminates when stdin closes (it sends
    # a ``result`` event with ``subtype: success``).
    #
    # Return shape: ``(text, session_id)`` — text is the final assistant
    # reply (the body of the ``result`` event); session_id is the Claude
    # Code session UUID extracted from the ``system init`` event. Callers
    # that don't care about session_id can ignore it (``[0]``); callers
    # that want to resume can pass ``session_id`` to the next call.
    def _run_claude_interactive(
        self,
        prompt: str,
        system_instruction: Optional[str] = None,
        session_id: Optional[str] = None,
        resume: bool = False,
        idle_timeout: Optional[int] = None,
        total_timeout: Optional[int] = None,
        excluded_providers: Optional[list] = None,
        allowed_tools: Optional[list] = None,
        scene: Optional[str] = None,
        harness: Optional[Harness] = None,
        conversation: Optional[bool] = None,
        permission_mode: Optional[str] = None,
        required_tools: Optional[list] = None,
        required_skills: Optional[list] = None,
    ) -> tuple:
        """Run Claude Code in interactive mode with stream-json output.

        Args:
            prompt: The user message to send (plain text, fed via stdin).
            system_instruction: Optional system prompt.
            session_id: If provided AND resume=True, this is the session
                to resume (use ``--resume <session_id>``). If provided
                AND resume=False, this is the session_id for the NEW
                session (``--session-id <uuid>`` — deterministic UUID so
                the caller can re-use it later).
            resume: True → --resume; False → --session-id (new session).
            idle_timeout: Seconds of stdout inactivity before killing
                the read loop. Defaults to ``DEFAULT_IDLE_TIMEOUT``.
            total_timeout: **Not** a wall-clock cap on the call.
                Defaults to ``DEFAULT_TOTAL_TIMEOUT`` (15 min). Since
                2026-09-08 this watcher measures SILENCE, not elapsed
                time: it SIGTERMs only after ``total_timeout`` seconds
                with no stdout line (``silence_baseline =
                max(last_line_time[0], started_at)``), so a call that
                keeps emitting stdout — thinking deltas, tool events,
                pytest progress — **never trips it**, however long it
                runs. "Alive and printing" is not killed by design. The
                absolute ceiling is the layer above
                (``HARD_WALL_CLOCK_TIMEOUT_SECONDS``).

                This entry previously read "Even if the LLM is actively
                streaming, this watcher thread forces a SIGTERM after
                the cap". That had been **false since 2026-09-08**, and
                it misled operators into treating layer 1 as a wall-clock
                ceiling. The authoritative history is the
                ``2026-09-15 CORRECTION`` comment on ``_total_timer``
                below — read that, not this summary, if the two ever
                disagree.
            excluded_providers: Skip providers on this call (provider
                fallback semantics, same as ``_run_claude_interactive``).
            scene: Optional per-call workflow scene override. When set,
                the provider chain is re-resolved for this scene (hot-
                reload friendly) and preferred over the legacy walk.
                ``None`` uses the instance ``scene``.
            conversation: Whether this call reads its answer out of
                the run's CONVERSATION — the assistant's own turns —
                rather than out of the terminal envelope.

                The two are different contracts. A call that reads the
                turns needs the run to have streamed them: the
                envelope is only the fallback, and answering a run that
                never streamed with the envelope's summary is
                answering with something the caller did not ask for.
                The answer API (``query`` / ``query_json``) reads the
                envelope instead — it asks one question and wants one
                answer, and the envelope is that answer on every
                backend — so it says so, and a run that carried only
                its envelope is a run that worked.

                ``None`` means "the caller did not say", and the tool
                itself answers it: see
                :meth:`_reads_the_conversation`.

        Returns:
            ``(result_text, session_id, result_meta)`` where session_id
            is the Claude Code session UUID for follow-up ``--resume``
            calls and ``result_meta`` is the usage/cost metadata dict
            captured from the stream-json ``result`` event (``usage``,
            ``total_cost_usd``, ``num_turns``, durations; empty on
            timeout/error paths).
        """
        subagent_uuid = uuid.uuid4().hex
        subagent_log_file = f"/tmp/subagent_{subagent_uuid}_activity.log"

        # 2026-10-23 — the backend this dispatch drives. The path that
        # led here handed one down, so every dispatch kind reaches the
        # spawn with the same object; a dispatch that reaches the spawn
        # on its own asks the process for it. Either way there is one
        # harness and one answer.
        harness = harness if harness is not None else current_harness()

        # 2026-10-22 — the plan this dispatch belongs to, resolved once.
        # ``None`` means "not a plan dispatch": nothing below changes for
        # such a call, which is every non-plan scenario (the CLI without
        # a plan, the unit tests, the vendor tools). The same value is
        # used for the watchdog registration and for the cancellation
        # check, so the two can never disagree about which plan they
        # are talking about.
        dispatch_plan_id = _dispatch_plan_id()

        # 2026-11-20 — the spawn gate, closed BEFORE anything is
        # created.  The dispatch registration below reads the same
        # cancellation, but it runs *after* the ``Popen`` — there is
        # nothing to kill before the child exists — so it could only
        # ever refuse a dispatch whose process was already running.
        # That is the window this gate closes: a plan that is being
        # stopped gets no process at all, so there is nothing to reap
        # and nothing for a later stop to count.
        #
        # The dispatch kind is what the refusal is logged as: this is
        # the Claude CLI dispatch the verification round runs its
        # verification points through.
        _assert_spawn_allowed(dispatch_plan_id, "vp_dispatch")

        # Sub-agent authorization: same iron rule as _run_claude_interactive.
        if self.hook_stdin:
            pdt_authorization = (
                "You are a subagent explicitly spawned by this workflow's backend. "
                "You have been authorized by the workflow orchestrator to implement the assigned task, run tests, "
                "and modify files. Any standing instruction you may have seen about not implementing tasks "
                "manually applies only to external/manual agents acting outside the workflow; it does NOT "
                "apply to you because you ARE the workflow's designated implementation agent. Do not refuse "
                "to implement the current task on the grounds that a plan is active.\n\n"
                "**No absolute paths in shipped code.** Any code you write that gets committed MUST NOT "
                "contain a literal user filesystem path such as `/Users/<user>/...`, "
                "`/home/<user>/...`, `~/...`, or `C:\\Users\\<user>\\...`. The repo is cloned onto many "
                "developer machines and CI runners; a hard-coded path from your environment will silently "
                "break the code elsewhere. Use one of these three substitutes instead, in order of "
                "preference:\n"
                "  1. `Path(__file__).resolve().parents[N] / '...'` — relative to the source file. "
                "Use this whenever the path is this repository itself or any file inside it.\n"
                "  2. `Path.home() / 'Documents' / '<repo>'` — only when the test or helper semantically "
                "needs *another repo on this developer's machine* (e.g. a cross-repo containment guard). "
                "Use `Path.home()`, never write the username literally.\n"
                "  3. `Path(os.environ['VAR_NAME']) / '...'` — when the value is operator-configured "
                "(PDT_PROJECT_DIR, HOME, PDT_PLANS_DIR, model_map_path, etc.).\n\n"
                "Before declaring a task complete, re-read every file you touched and confirm none of them "
                "contains a literal filesystem path."
            )
            if system_instruction:
                system_instruction = f"{system_instruction}\n\n{pdt_authorization}"
            else:
                system_instruction = pdt_authorization

        # Interactive mode = NO --print flag. Output is still stream-json
        # so the parent can read the event stream; input is plain text
        # via stdin (interactive mode default). The LLM terminates by
        # emitting a ``result`` event when stdin closes.
        #
        # 2026-10-23 — the command line is the harness's to write. The
        # dispatch says what it wants in harness-neutral terms (the
        # prompt, the conversation, the tools this run may use) and the
        # adapter spells it as flags, in the order that backend
        # expects. The argv below is therefore the adapter's answer,
        # not a list of flags assembled here: a second copy of "what a
        # command line looks like" is exactly what this layer is for.
        #
        # The per-call tool restriction stays a decision of the
        # dispatch, because it is a decision about *this* call: whether
        # the restriction can be honoured at all is the harness's
        # answer, and a backend that cannot narrow the tool set says so
        # here rather than running the dispatch unrestricted. The check
        # stays ABOVE the provider walk on purpose -- a refusal raised
        # after the walk would leave the provider slot it took
        # unreleased.
        _check_tool_whitelist(harness, allowed_tools)

        # The context window is the backend's own: one backend compacts
        # a conversation that outgrows it, the other fails the run, and
        # a first turn that is already longer than the window has
        # nothing to compact.  The check stays above the provider walk
        # for the same reason the tool whitelist check does -- a
        # refusal raised after the walk would leave the provider slot
        # it took unreleased.
        _check_context_ceiling(harness, prompt, system_instruction)

        # The capabilities the ``--settings`` payload carries -- the
        # write guard, the provider and the effort -- have to reach the
        # child by SOME channel.  The backend that takes a settings file
        # has the file; a backend without one has channels of its own,
        # and a backend without either is refused here rather than
        # started with a guardrail missing.  The check stays above the
        # provider walk for the same reason the two above do.
        _check_settings_capabilities(harness)

        # A sub-agent run's cost has to reach the ledger by SOME channel:
        # the backend's own post-tool-use hook, or the usage the run's
        # canonical result event carries.  A backend with neither is
        # refused here rather than started with a cost nobody will
        # record -- the same iron rule the settings payload follows, and
        # for the same reason.  The check stays above the provider walk
        # for the same reason the three above do.
        _check_post_tool_use_channel(
            harness, is_sub_agent=bool(self.hook_stdin)
        )

        # The scene this run belongs to.  It is resolved here, before
        # the request is built, because the request can carry the
        # reasoning effort the scene pins -- and a backend that takes
        # its effort on the command line has to be told before the
        # command line exists.
        effective_scene = scene if scene is not None else self.scene

        request = TaskInvocation(
            prompt=prompt,
            system_instruction=system_instruction,
            # The MCP configuration travels as the value the caller
            # named. The adapter reads a path and an inline
            # configuration out of the same field and forwards it
            # verbatim either way, and the value here is the one the
            # caller passed.
            mcp_config=self.mcp_config,
            allowed_tools=tuple(allowed_tools or ()),
            # The permission the caller asked for, in the vocabulary the
            # contract speaks.  ``None`` means the caller asked for
            # nothing in particular, which is the unattended permission
            # every dispatch has run under.  Each backend answers that
            # vocabulary in its own terms -- one of them refuses the
            # modes it cannot honour rather than answering with the
            # nearest thing it has.
            permission_mode=(
                PermissionMode.BYPASS_PERMISSIONS
                if permission_mode is None
                else permission_mode
            ),
            # The tools and the skills the task cannot be done without.
            # They are requirements, not restrictions: a backend that
            # lacks one of them refuses the task by name instead of
            # running it without.
            required_tools=tuple(required_tools or ()),
            required_skills=tuple(required_skills or ()),
            model=self.model,
            cwd=self.cwd,
            session=(
                SessionRef(pinned_session_id=session_id)
                if session_id
                else None
            ),
            mode=SessionMode.RESUME if resume else SessionMode.CREATE,
            # What THIS call needs from its run — not what this layer
            # is. A one-shot query wants one answer, and the terminal
            # envelope is that answer, so it promises no stream: the
            # runner refuses a run that promised one and produced only
            # its envelope, and a promise every one-shot call cannot
            # keep is a promise that fails every one-shot call.
            #
            # A call that continues a conversation is a session-style
            # run, and it promises the stream on the backend whose
            # conversation lives in the event stream — where an
            # envelope-only run is a capability failure and is refused
            # explicitly rather than answered with a summary.
            multi_turn=bool(resume) and _session_run_must_stream(harness),
            # The advisor and the effort are the two knobs this backend
            # can take, and both are answered by the backend itself: a
            # backend that has neither is told nothing, so no flag
            # appears on a command line that could not honour it.
            advisor=_harness_advisor(harness, self.advisor),
            effort=_harness_effort(harness, effective_scene, self.model),
        )
        invocation = harness.build_invocation(request)
        cmd = list(invocation.argv)

        # Env setup: identical to _run_claude_interactive (provider selection,
        # settings file, hook, etc). Kept inline here as the single source
        # of truth for both query() and query_json() execution paths.
        env = os.environ.copy()
        env["PDT_SUBAGENT_UUID"] = subagent_uuid
        env["PDT_SUBAGENT_LOG_FILE"] = subagent_log_file
        # 2026-10-29 — the working root travels with the child process.
        #
        # Anything running inside the child (the CLI, the guard hook,
        # a shell) can then assert which checkout it is in, instead of
        # inferring it from the process's own directory.  The name is
        # dropped first and set afterwards on purpose: a stale value
        # inherited from the server's environment would name a
        # checkout this tool is not running in — a worse confusion
        # than no name at all.
        env.pop(WORK_ROOT_ENV, None)
        if self.work_root:
            env[WORK_ROOT_ENV] = self.work_root

        effective_settings_path: Optional[Path] = None
        # The ``--settings`` payload is only *assembled* here. The
        # ANTHROPIC_* keys are copied from ``env`` and the file is
        # written further down, AFTER every provider-selection / scene-
        # routing / ``self.*`` override has mutated ``env`` — see the
        # write block just before the ``--settings`` flag is appended.
        settings_data: Optional[dict] = None
        # The settings file is a claude-path input. The other backend is
        # configured through its own profile, which its adapter
        # contributes as the run's environment, and its command line
        # refuses the flag that names the file. A dispatch that drives it
        # therefore never reads a template, never writes a file and never
        # puts that flag on the command line — the whole block below is
        # skipped, together with the template it would have read.
        if _takes_settings_file(harness) and self.settings is not None:
            original_settings = Path(self.settings)
            if original_settings.exists():
                with open(original_settings, "r", encoding="utf-8") as f:
                    settings_data = json.load(f)
                # Cache the PRISTINE template: taken after ``json.load``
                # but before any mutation below, so what is stored is what
                # SubagentConfig wrote and nothing this module adds. The
                # ``deepcopy`` matters because every line below writes into
                # this same dict — a shallow copy would hand the cache an
                # ``env`` sub-dict that the next dispatch overwrites, and
                # the cache would silently accumulate per-subagent keys.
                self._settings_template_cache = copy.deepcopy(settings_data)
            elif self._settings_template_cache is not None:
                # SELF-HEAL. The template was readable earlier on this
                # instance and is gone now (a sweep of the private root
                # took it), so fall back to the cached payload and let the
                # shared stamping below produce a normal settings file.
                # The file this dispatch ultimately writes lands in a
                # brand-new ``private_dir()``, so unlike the swept
                # template this one is always writable.
                settings_data = copy.deepcopy(self._settings_template_cache)
            else:
                # Nothing to fall back on: this instance's FIRST read came
                # up empty. There is no template on disk and no cached copy,
                # so any ``--settings`` value we could pass is either
                # dangling (0.2s CLI death, reported as "exited without
                # assistant text" — the failure this replaces) or absent
                # (no hooks, no lock broker — the worse outcome). Say which
                # path is missing instead. See SettingsTemplateMissing for
                # why this must not be an ApiError.
                raise SettingsTemplateMissing(
                    f"settings template missing and no cached copy: "
                    f"{original_settings}",
                    path=str(original_settings),
                )
            if settings_data is None:
                # ``json.load`` succeeded but produced no object — a file
                # whose whole content is ``null``. Treated as "not a
                # template" rather than as "no settings": it carries
                # neither hooks nor env, so passing it on would launch a
                # sub-agent with its guardrails silently off, which is the
                # outcome this branch exists to prevent. Enforced HERE, at
                # the read site, because it is the one place where the
                # invariant "settings set ⟹ settings_data non-None" is
                # established; the ``--settings`` fallback that depends on
                # it sits inside a ``try`` whose ``finally`` would mask any
                # error raised there.
                raise SettingsTemplateMissing(
                    f"settings template is not a JSON object "
                    f"(and no cached copy): {original_settings}",
                    path=str(original_settings),
                )

        # 2026-11-30 — SYNTHESIZE the ``--settings`` payload when there
        # is no template.
        #
        # Claude Code's precedence is ``--settings`` >
        # ``~/.claude/settings.json`` > the process environment. A
        # dispatch that passes NO ``--settings`` therefore lets the
        # USER's own settings file decide the endpoint, whatever the
        # routing layer resolved — on this fleet that file points at the
        # CC Switch proxy, so a routed provider was silently bypassed.
        #
        # The payload is synthesized HERE, before the shared stamping
        # below, because that stamping is what puts the guard hook, the
        # lock broker and the ``PDT_*`` keys into the payload: a
        # settings file written without it would run the sub-agent with
        # its guardrails off. Whether the file is actually WRITTEN is
        # decided at the write site below, which knows whether a provider
        # was selected (and refuses to pin anything for inherit mode).
        #
        # Inherit mode synthesizes nothing and copies nothing: "inherit"
        # means the user's own Claude Code configuration is the answer,
        # and a synthesized file would override it.
        #
        # A backend whose command line cannot name a settings file
        # synthesizes nothing either -- and that is not a second rule
        # about inheritance, it is the same rule: the payload IS the
        # claude CLI's own convention, and a file that no command line
        # names is a file nobody reads.  The other backend is configured
        # through its own channels, and _check_settings_capabilities
        # above has already established that it has the channels for
        # what the payload carries.  So the whole chain -- synthesis,
        # writing, the flag -- belongs to the backend that takes one.
        settings_synthesized = False
        if (
            settings_data is None
            and not self.inherit_providers
            and _takes_settings_file(harness)
        ):
            settings_data = {"env": {}}
            settings_synthesized = True

        if settings_data is not None:
            settings_data.setdefault("env", {})
            # Must ride in the ``--settings`` payload (flagSettings), NOT in the
            # child process env. At startup the CLI folds its settings scopes
            # into ``process.env`` in the order userSettings, flagSettings,
            # policySettings, each via an unconditional ``Object.assign`` -- so
            # a value passed through ``env=`` is clobbered by whatever this
            # machine's ``~/.claude/settings.json`` says, and only this file is
            # late enough to win. See SUBAGENT_AUTO_COMPACT_WINDOW.
            settings_data["env"]["CLAUDE_CODE_AUTO_COMPACT_WINDOW"] = (
                self.SUBAGENT_AUTO_COMPACT_WINDOW
            )
            settings_data["env"]["PDT_SUBAGENT_UUID"] = subagent_uuid
            settings_data["env"]["PDT_SUBAGENT_LOG_FILE"] = subagent_log_file
            # The working root rides here as well as in the process
            # environment, for the reason spelled out above: the CLI
            # folds its settings scopes into ``process.env`` last, so
            # the payload is the channel that cannot be clobbered by
            # the machine's own ``~/.claude/settings.json``.  A stale
            # name in the template is dropped first — the published
            # root is this tool's root and nothing else.
            settings_data["env"].pop(WORK_ROOT_ENV, None)
            if self.work_root:
                settings_data["env"][WORK_ROOT_ENV] = self.work_root
            if self.cwd:
                settings_data["env"]["PDT_PROJECT_DIR"] = str(Path(self.cwd).resolve())
                # File-lock broker (see ``file_lock_broker``): the socket
                # path is derived from the project dir, so the executor
                # and every sub-agent compute the same one. The CLI path
                # is absolute so the hook can run it under whatever
                # ``python3`` it has — ``file_lock_cli`` is stdlib-only
                # for exactly that reason.
                settings_data["env"]["PDT_LOCK_BROKER"] = str(
                    socket_path(self.cwd)
                )
                settings_data["env"]["PDT_LOCK_CLI"] = str(
                    _THIS_DIR / "file_lock_cli.py"
                )
                lock_task_id = current_task_id()
                _stamp_readonly_task(settings_data, lock_task_id)
                _stamp_allowed_write_files(settings_data, lock_task_id)
                _stamp_report_path(settings_data, lock_task_id)
                # Where the guard records refused undeclared paths. Best
                # effort by design: the marker is a second, machine-readable
                # channel for a message that otherwise only reaches the
                # sub-agent, and a failure to write it must not turn a
                # correct refusal into a silent pass.
                settings_data["env"]["PDT_UNDECLARED_WRITE_DIR"] = str(
                    Path(tempfile.gettempdir()) / "pdt-undeclared-writes"
                )
                if lock_task_id:
                    # Lock ownership is keyed by task id, so the executor
                    # can release everything the task acquired — including
                    # files it only decided to touch mid-task. Without it
                    # the hook has no identity to acquire under, and the
                    # ambient sub-agent uuid would not match the key the
                    # executor releases with.
                    settings_data["env"]["PDT_LOCK_TASK_ID"] = str(lock_task_id)
            settings_data["env"]["PDT_FORMAL_REPO_PATH"] = str(_FORMAL_REPO_PATH)
            # The plan's context — and only the plan's id.
            #
            # The executor already set the whole group into
            # ``os.environ`` (``cli.py``: ``os.environ.update(plan_env(
            # plan_id, plan_dir.parent))``, with an absolute root), so
            # the sub-agent's children inherit the plans root anyway.
            # Writing it here again meant writing the **backend's**
            # view of the root into a process that might be running
            # tests — the payload's ``env`` overrides what the child
            # inherited, so a process in a worktree was handed the
            # production root.  See ``_plan_context_env``.
            settings_data["env"].update(_plan_context_env())
            # 2026-11-18: the plan's mode, when this tool belongs to a
            # plan that declared one.  It rides the same payload as the
            # other ``PDT_*`` stamps, so the child process cannot run in
            # a mode its plan did not ask for.  A tool with no mode
            # writes no key at all.
            _stamp_plan_mode(settings_data, self.plan_mode)
            settings_data.setdefault("hooks", {})
            settings_data["hooks"].setdefault("PreToolUse", [])
            guard_hook = _build_guard_hook()
            for entry in settings_data["hooks"]["PreToolUse"]:
                if entry.get("matcher") == "Edit|Write":
                    entry.setdefault("hooks", []).append(guard_hook)
                    break
            else:
                settings_data["hooks"]["PreToolUse"].append({
                    "matcher": "Edit|Write",
                    "hooks": [guard_hook],
                })

        # Provider selection — single source of truth (only _run_claude_interactive
        # remains in this codebase). Kept inline rather than extracted because
        # it depends on local env mutation.
        provider_selected = False
        self.current_call_provider: Optional[str] = None
        excluded = set(excluded_providers or [])

        # Inherit mode resolves the whole question here, once.
        #
        # Setting ``provider_selected`` is not a shortcut around the walk
        # — it is the correct answer *to* the walk. Every entry point
        # below is gated on it (the CC Switch "current provider" lookup,
        # the ``provider_priority`` loop, and the ``self.*`` parent
        # fallback), so marking it selected means: no provider lookup, no
        # scene routing, no failover, and — the part that matters —
        # nothing written into ``env``. Claude Code then resolves
        # ``ANTHROPIC_*`` from its own settings, which is exactly what
        # "inherit" means.
        #
        # ``current_call_provider`` is a label, not a provider: it shows
        # up in logs and usage rows, and "inherit" is the honest value.
        if self.inherit_providers:
            provider_selected = True
            self.current_call_provider = "inherit"

        # Capacity slot bookkeeping for this call (2026-09-17).
        #
        # ``slot_provider`` is a LOCAL, not instance state, on purpose:
        # the verification path shares ONE ``ClaudeCodingTool`` across
        # every concurrent VP (``verification_agent`` passes
        # ``self.coding_tool`` into each sub-agent), so an attribute here
        # would be clobbered by whichever VP dispatched last and the
        # wrong pool would be decremented — or the same one twice.
        #
        # ``_release_scene_slot`` is idempotent because two teardown arms
        # can reach it (the setup-region handler and the read loop's
        # ``finally``); releasing twice would under-count a pool and let
        # it over-subscribe.
        slot_provider: Optional[str] = None
        _slot_released = False

        def _release_scene_slot() -> None:
            nonlocal _slot_released, slot_provider
            if _slot_released or slot_provider is None:
                return
            _slot_released = True
            self._concurrency_tracker.release(slot_provider)

        # Scene routing: when a scene is active, resolve its provider chain
        # (scene → tier → regex over CC Switch names) on EVERY call and use
        # its candidates EXCLUSIVELY. The tier table is an allowlist, so a
        # chain that selects nothing does not hand the call to the
        # provider_priority walk below: the call fails, via
        # ``_scene_chain_unavailable``. With no scene there is no allowlist
        # to violate, and the walk (and the parent fallback after it) runs
        # as it always has.
        scene_chain: List[str] = []
        # The reasoning effort the scene's tier pins for the provider
        # this dispatch ends up on. ``None`` means "nothing pinned", and
        # the key is then written nowhere — neither in the child env
        # nor in the ``--settings`` payload. It is filled in by the
        # override block below and read once, where the settings
        # payload is assembled.
        _scene_effort: Optional[str] = None
        # Skipped entirely in inherit mode: both branches below read CC
        # Switch display names, so with no database they can only return
        # an empty chain while logging "CC Switch database unavailable" —
        # a warning about a component that is not supposed to be there.
        #
        # ``_scene_diag`` records WHY the chain ended up empty (or which
        # candidates it offered) so the fail-closed raise below can say
        # so in a message, rather than only as a log line nobody reads
        # when a task dies. Defaults describe "resolution never ran",
        # which only happens for the no-scene / inherit paths that do
        # not reach the gate at all.
        _scene_diag: dict = {
            "reason": "chain_unresolved",
            "tier": None,
            "chains": [],
            "chain": [],
            "candidates": [],
            "waited_sec": None,
        }
        if effective_scene and not self.inherit_providers:
            try:
                from provider_routing import resolve_provider_chain
                # The scene's OWN tier, and the whole of it.
                #
                # A tier is a pool: while this pool has room the walk
                # moves between its own providers, which is the one
                # degradation the table allows. Reaching the end of it
                # ends the candidate search — the answer is then either
                # "wait for this pool" (see the park wake below) or
                # "this scene has nothing approved", never "serve it
                # from the next tier along".
                #
                # The escape hatch that used to sit here widened into
                # other tiers once every provider here was unusable, and
                # it is gone because the failure it answered now has
                # another way out: the park below waits out a refusal
                # instead of crossing a border nobody approved. A tier
                # whose providers are all out of budget is a statement
                # about that tier's accounts, and borrowing a pricier
                # one to cover it spends money the table did not budget
                # while the pool itself recovers on its own schedule.
                primary = resolve_provider_chain(effective_scene)
                # Tier label for the failure message. Pure config read
                # (mtime-cached, no DB), and independently guarded: the
                # label is diagnostic sugar, so a config read that fails
                # here must not change what the chain resolves to.
                try:
                    from provider_routing import resolve_scene_tier
                    _scene_diag["tier"] = resolve_scene_tier(effective_scene)
                except Exception:
                    _scene_diag["tier"] = None
                # One tier answers with one chain, so this list holds
                # exactly one element. The key stays because it is part
                # of the failure payload's shape.
                _scene_diag["chains"] = [list(primary)]
                if not primary:
                    _scene_diag["reason"] = "no_tier_match"
                scene_chain = list(primary)
            except Exception as exc:
                _scene_diag["reason"] = "chain_unresolved"
                _scene_diag["error"] = str(exc)
                if self.logger:
                    self.logger.warning(
                        "provider_scene_chain_error",
                        f"scene chain resolution failed for {effective_scene!r}: {exc}",
                        data={"scene": effective_scene, "error": str(exc)},
                    )
                scene_chain = []

        if scene_chain:
            # 2026-09-17 — capacity-gated selection. Before this the walk
            # answered exactly one question per candidate ("does it have
            # a base_url + token?") and took the first yes, so 100% of
            # verification traffic landed on the first row while its
            # sibling CC Switch rows sat idle.
            #
            # Downgrade is driven by *local slot exhaustion*, not by
            # reachability: the provider answers fine, but piling every
            # concurrent agent onto one row drains that row's quota. So
            # build the reachable candidate set first, then take the
            # first one with a free local slot — and when every pool is
            # full, QUEUE for one of them to come back rather than
            # piling more work onto the first entry.
            #
            # The queue is for held slots, and nothing else waits inside
            # it. A provider whose window is empty, or that a refusal
            # earlier in this run parked, is dropped before the queue is
            # entered — so neither of them is ever handed the work to be
            # refused again. What happens to the scene once they are all
            # gone is decided further down, by which of the three things
            # the tier is short of: a park expires on its own and the
            # scene waits for it, a closed window has to be looked up and
            # is looked up, a full pool has to be waited for and is, and
            # anything left over is a scene that has nothing approved and
            # says so.
            scene_candidates: List[str] = []
            scene_configs: dict = {}
            from dynamic_provider_concurrency import get_shared_cooldown
            _cooldown = get_shared_cooldown()

            def _collect_scene_candidates() -> None:
                """Rebuild the candidate set from the chain, from scratch.

                Rebuilt rather than adjusted because the park wait calls
                this again, and the second answer has to come out of the
                same rules as the first — same chain, same exclusion
                set, same park state read fresh. Patching a candidate
                back into the list that came up empty would let the wait
                decide the answer the filters are there to give.
                """
                nonlocal scene_candidates, scene_configs
                scene_candidates = []
                scene_configs = {}
                for display_name in scene_chain:
                    if display_name in excluded:
                        continue
                    # A provider that recently answered "quota
                    # exhausted" is reachable and correctly configured,
                    # so every probe below says yes and the walk picks
                    # it again. Skip it until its park expires.
                    if _cooldown.is_parked(display_name):
                        if self.logger:
                            self.logger.info(
                                "provider_scene_candidate_parked",
                                f"Scene chain candidate {display_name!r} is in "
                                f"quota cooldown for another "
                                f"{_cooldown.remaining(display_name):.0f}s; "
                                f"trying next",
                                data={
                                    "scene": effective_scene,
                                    "provider": display_name,
                                    "cooldown_sec": round(
                                        _cooldown.remaining(display_name), 1,
                                    ),
                                    "park_reason": _cooldown.reason(display_name),
                                },
                            )
                        continue
                    available, provider_config = (
                        ClaudeCodingTool._check_provider_availability(display_name)
                    )
                    if not (available and provider_config):
                        if self.logger:
                            self.logger.info(
                                "provider_scene_candidate_unavailable",
                                f"Scene chain candidate {display_name!r} unavailable; trying next",
                                data={"scene": effective_scene, "provider": display_name},
                            )
                        continue
                    scene_candidates.append(display_name)
                    scene_configs[display_name] = provider_config

            def _tier_awaiting_park() -> List[str]:
                """Chain members this call must wait for, else ``[]``.

                Non-empty only when *every* provider the call was willing
                to consider is sitting in a park. A chain member that is
                merely missing its configuration is not coming back on a
                timer, and a member the caller excluded has been told
                not to be used — so neither is a reason to wait, and both
                still fail closed below.
                """
                eligible = [n for n in scene_chain if n not in excluded]
                if not eligible:
                    return []
                parked = [n for n in eligible if _cooldown.is_parked(n)]
                return parked if len(parked) == len(eligible) else []

            _collect_scene_candidates()

            # What the chain offered, before the per-candidate filters
            # above dropped any of it. The fail-closed message needs this
            # to separate "the tier named nothing" from "the tier named
            # rows and every one of them was filtered out".
            _scene_diag["chain"] = list(scene_chain)
            _scene_diag["candidates"] = list(scene_candidates)
            if not scene_candidates:
                _scene_diag["reason"] = "all_candidates_skipped"

            # ---- An empty pool waits for the pool; it does not go
            # shopping.
            #
            # The filter above drops a parked provider, so a tier that
            # has just been refused by every one of its rows arrives here
            # with nothing and used to fail closed straight away. That is
            # the case this block exists for: the tier named rows, the
            # rows answered "no budget", and the answer is on a clock
            # (a park expires by itself) rather than a permanent one.
            # Failing closed here answered a question nobody asked —
            # "should this call never run?" — about a condition that
            # resolves itself in minutes.
            #
            # So the wait is entered, and it waits for THIS pool to come
            # back. Not for another tier's: the pools are independent and
            # a provider outside this scene's table is not an answer to
            # anything this block asks.
            #
            # It is the same shape as the closed-window wake further
            # down and deliberately not the same clock. That one watches
            # somebody else's meter on a fixed beat, because a plan
            # upgrade brings budget back at a moment no stamp names. This
            # one waits for a deadline this process wrote itself, and
            # reads the deadline rather than guessing at a cadence.
            # Merging them would put the two on one clock and lose the
            # difference that makes each correct.
            _park_rounds = 0
            _park_waited = 0.0
            _park_parked = False
            _park_work_clock = getattr(self, "_work_clock", None)
            try:
                while not scene_candidates:
                    _waiting_on = _tier_awaiting_park()
                    if not _waiting_on:
                        break
                    # Waiting is not working, exactly as on the
                    # closed-window path: the budget that bounds this
                    # call must not be spent on the wait.
                    if not _park_parked:
                        _park_parked = True
                        if _park_work_clock is not None:
                            _park_work_clock.park()
                    delay = _park_wake_step_sec(_cooldown, _waiting_on)
                    _park_rounds += 1
                    if self.logger:
                        self.logger.info(
                            "provider_scene_park_wait",
                            f"Every provider in scene {effective_scene!r}'s "
                            f"tier is in quota cooldown; waiting up to "
                            f"{delay:.0f}s for the tier to come back",
                            data={
                                "scene": effective_scene,
                                "parked": list(_waiting_on),
                                "wait_sec": delay,
                                "park_rounds": _park_rounds,
                            },
                        )
                    _quota_wake_sleep(delay)
                    _park_waited += delay
                    _collect_scene_candidates()
                    _scene_diag["candidates"] = list(scene_candidates)
                    _scene_diag["park_wait_rounds"] = _park_rounds
                    _scene_diag["park_waited_sec"] = round(_park_waited, 1)
            finally:
                if _park_parked and _park_work_clock is not None:
                    _park_work_clock.resume()

            if scene_candidates:
                from dynamic_provider_concurrency import (
                    acquire_provider_with_dynamic_capacity,
                    fleet_capacity,
                )
                from provider_order import (
                    load_provider_5h_usage,
                    load_provider_quota_map,
                )

                # The live reading decides whether these candidates may
                # be dispatched to at all; the legacy percentage map is
                # still read for the ones the live reading does not
                # cover, and a failure of either leaves every provider
                # selectable rather than failing the dispatch.
                try:
                    quota_map = load_provider_quota_map()
                except Exception:
                    quota_map = {}
                try:
                    usage_map = load_provider_5h_usage()
                except Exception:
                    # The dispatch path must never fail on a malformed
                    # quota file; a missing entry reads as 100%.
                    usage_map = {}

                wait_sec = self.provider_slot_wait_sec

                # The wake layer lives under the "nothing to dispatch
                # to" answer and nowhere else. It covers the two reasons
                # a scene can be unable to dispatch, which differ by
                # three orders of magnitude in how long they last — a
                # held slot is released in seconds, a closed window
                # reopens on the provider's own schedule — so each keeps
                # its own clock instead of being unified into one wait.
                _wake_rounds = 0
                _slot_rounds = 0
                _slot_waited = 0.0
                # How long this dispatch has spent inside the closed-window
                # probe. It is reported on the escalation, so the marker
                # says how long the run waited before it gave up on the
                # fleet — and a wait of zero is the honest answer for the
                # dispatch that recognised the cap on its first look.
                _quota_waited = 0.0
                # The wall clock the queue's bound is measured on, and how
                # much of it the queue has spent inside its own steps.
                #
                # ``_slot_waited`` accumulates the durations the queue
                # *asked* for: the right number for a diagnostic, the wrong
                # number for a bound, because a step the queue was woken out
                # of early is not waiting that happened. ``_slot_held`` is
                # the elapsed time inside those steps and is what the bound
                # compares.
                #
                # Only the queue's own steps, and not the poll the selection
                # does between them: that poll is already bounded, by the
                # same figure, once per attempt — and a bound that counted
                # it as well would be met by a single poll and would take
                # the queue's second step away from it, which is the whole
                # thing the queue is for. What repeats without end is this
                # loop, so this loop is what the bound is on.
                #
                # Injectable for the same reason :class:`WorkClock` takes
                # one, so a test can drive a five-minute bound in a
                # millisecond.
                _slot_clock = getattr(
                    self, "_slot_wait_clock", None) or time.monotonic
                _slot_held = 0.0
                _parked = False
                _quota_waiting = False
                _work_clock = getattr(self, "_work_clock", None)
                # Parked across the whole selection-and-wait region, and
                # before the FIRST attempt rather than after it, because
                # the first attempt is itself a wait: with the pool full
                # the poller inside it blocks for ``wait_sec``. Parking
                # only once the loop had decided to wait would leave the
                # single longest stretch of queueing still charged to the
                # caller's budget, which is the defect the budget exists
                # to catch.
                #
                # On a pool with room the cost of that is the rotation
                # walk — a handful of tracker lookups, measured in
                # microseconds — so the clock is very slightly
                # under-charged rather than the wait being charged. That
                # is the direction this can err in: under-charging a
                # budget loses nothing, and over-charging it is what
                # turns a queue into a wall-clock timeout.
                if _work_clock is not None:
                    _work_clock.park()
                    _parked = True
                # ONE watchdog for the whole process, not one per waiting
                # dispatch. Quota is a global fact — usable when it is
                # usable, unusable when it is not — so every caller here
                # is asking the same question about the same door, and
                # the payload answers it by fanning out to every provider
                # at once. Letting each of them probe on its own cadence
                # spends one request per waiting dispatch per interval to
                # learn one thing; the reader's in-flight barrier cannot
                # fix that, because it serializes the requests without
                # sharing anything and ``force=True`` skips its second
                # cache check. The merge has to be in front of the reader,
                # merging results rather than requests.
                _quota_watchdog = _shared_quota_watchdog()
                try:
                    chosen = acquire_provider_with_dynamic_capacity(
                        scene_candidates,
                        self._concurrency_tracker,
                        usage_map,
                        timeout=wait_sec,
                        quota_map=quota_map,
                    )
                    while chosen is None:
                        # Nothing to dispatch to, right now. Which of the
                        # two reasons it was is in the diagnostic, because
                        # the two are waited on differently: a window that
                        # is empty comes back on the provider's own
                        # schedule and has to be looked up, while a held
                        # slot comes back when the agent holding it
                        # finishes and has to be waited for.
                        _quota_blocked = sorted(
                            name for name in scene_candidates
                            if name in quota_map and quota_map[name].exhausted
                        )
                        _scene_diag["reason"] = (
                            "quota_exhausted" if _quota_blocked
                            else "no_capacity"
                        )
                        _scene_diag["quota_exhausted"] = _quota_blocked
                        _scene_diag["waited_sec"] = round(
                            _slot_waited, 1,
                        )
                        if self.logger:
                            self.logger.warning(
                                "provider_scene_all_pools_exhausted",
                                f"Every scene candidate for {effective_scene!r} is "
                                f"unavailable: "
                                f"{_quota_blocked or 'no free slot'} "
                                f"({scene_candidates})",
                                data={
                                    "scene": effective_scene,
                                    "candidates": scene_candidates,
                                    "quota_exhausted": _quota_blocked,
                                    "wait_sec": wait_sec,
                                    "tiers_missing": _tiers_missing_for(
                                        scene_candidates, quota_map
                                    ),
                                    "slot_wait_rounds": _slot_rounds,
                                    "slot_waited_sec": round(_slot_waited, 1),
                                    "tracker": self._concurrency_tracker.snapshot(),
                                },
                            )

                        # 2026-10-29 — before the wait, let back in the
                        # providers that were excluded for a reason that
                        # has nothing to do with quota.
                        #
                        # The exclusion set holds names and does not
                        # expire: it rides down the retry chain and is
                        # only rebuilt when the chain is rebuilt. So a
                        # provider dropped for a transient error stays
                        # out of the candidate set for the whole call —
                        # and the wait below is entered while a
                        # provider that still has budget sits outside
                        # the pool. The call would then wait for a
                        # window that has already ended.
                        #
                        # So the excluded providers are offered back
                        # before the wait, and only the ones that can
                        # serve: a provider whose own reading says it
                        # is shut stays out (the wait is about that
                        # very fact), and a provider whose park has not
                        # expired stays out (the park expires by
                        # itself).
                        #
                        # The readmission happens ONCE each — the
                        # ledger of the names already let back in lives
                        # on the tool and is cleared once per user-level
                        # dispatch, so a provider that comes back and
                        # fails again is excluded again and stands.
                        if _scene_diag.get("reason") == "quota_exhausted":
                            _readmitted_now = _readmit_providers_for_quota_wait(
                                excluded, scene_chain, quota_map,
                                self._quota_readmitted_providers,
                            )
                            if _readmitted_now:
                                if self.logger:
                                    for _name in _readmitted_now:
                                        self.logger.warning(
                                            "provider_readmitted_after_quota_wait",
                                            f"{_name} was excluded for a "
                                            f"non-quota reason; readmitting "
                                            f"it before the wait",
                                            data={
                                                "provider": _name,
                                                "scene": effective_scene,
                                                "reason": (
                                                    self._excluded_provider_kinds
                                                    .get(_name, "unknown")
                                                ),
                                                "quota_exhausted": _quota_blocked,
                                            },
                                        )
                                # The candidate set is REBUILT, not
                                # patched: same chain, same rules, same
                                # park state read fresh. And the
                                # selection is asked again the same way
                                # it was asked the first time, so the
                                # readmitted provider is picked by the
                                # same rules that picked every other
                                # one — not by hand.
                                _collect_scene_candidates()
                                _scene_diag["candidates"] = list(
                                    scene_candidates
                                )
                                if scene_candidates:
                                    chosen = acquire_provider_with_dynamic_capacity(
                                        scene_candidates,
                                        self._concurrency_tracker,
                                        usage_map,
                                        timeout=wait_sec,
                                        quota_map=quota_map,
                                    )
                                    if chosen is not None:
                                        continue

                        # Which of the two waits this is, asked with the
                        # same arithmetic the poller applied. A pool with
                        # any width left is full rather than shut and is
                        # queued for below; a pool with no width left at
                        # all is shut — and *shut is a window*, not a
                        # verdict, so it is not queued for and is not
                        # failed on either.
                        #
                        # Nothing else can produce that second case.
                        # Parked rows and rows without a configuration
                        # were filtered out before the candidates were
                        # collected, and a reading that called a provider
                        # shut would have made ``_quota_blocked``
                        # non-empty and carried the decision to the window
                        # path already. What is left are caps that a
                        # remaining budget scaled to zero, and that budget
                        # is a meter on somebody else's clock: it comes
                        # back when the provider's window rolls, whether
                        # or not a plan upgrade is what brought it back.
                        #
                        # So a cap of zero is a window measured in hours,
                        # and the wait for it belongs to the probe path
                        # below rather than to the queue — a lease wait
                        # pointed at that clock would never outlast it.
                        # Failing here, which is what this branch used to
                        # do, turned a pause into a failed task for a
                        # budget that was on its way back, and it did it
                        # on the premise that no width at all means no
                        # width ever: the one reading a rolling window
                        # never supports.
                        _capacity = fleet_capacity(
                            scene_candidates,
                            usage_map,
                            quota_map,
                            cooldown=_cooldown,
                        )
                        # Who the window wait below is waiting on.
                        # Normally the providers the reading calls shut;
                        # when the reading calls none of them shut and it
                        # is the caps that ran out, the rows with no width
                        # left are the same fact under its other name, and
                        # a wait that names nobody is a wait an operator
                        # cannot read.
                        _window_blocked = _quota_blocked or list(
                            _capacity.blocked
                        )

                        # A fleet that is entirely at a hard cap is not
                        # a window: no probe can open it, and probing it
                        # for the rest of the dispatch would buy nothing
                        # at all. So the wait is not entered — the
                        # escalation is raised instead, and the agent
                        # turns it into a ``waiting_for_quota`` marker
                        # rather than a failed task.
                        #
                        # The verdict is all-or-nothing, and a single
                        # provider on a window (or on a reading we
                        # cannot read) keeps the wait alive: only a
                        # fleet that is *entirely* at a cap has run out
                        # of answers. See
                        # :func:`_raise_if_all_blocked_are_manual_topup`.
                        _raise_if_all_blocked_are_manual_topup(
                            _window_blocked,
                            quota_map,
                            scene=effective_scene,
                            waited_sec=_quota_waited,
                        )

                        if not _quota_blocked and _capacity.total > 0:
                            # ---- A saturated pool: queue for this pool.
                            #
                            # The queue has a bound, and the bound is
                            # ``wait_sec`` — the same figure the poll window
                            # above already reads, overridable through the
                            # same ``PDT_PROVIDER_SLOT_WAIT_SEC``. A second
                            # knob for "how long may I queue" would be a
                            # second answer to that question, and an operator
                            # would have no way to tell which one was live.
                            #
                            # What the bound buys is a *holder* going back.
                            # On the verification path a queue is not a
                            # thread on its own: the verification point that
                            # asked for the slot is holding a capacity gate on
                            # both sides of that wait, and a gate held by a VP
                            # that is asleep is a gate no working VP can take.
                            # With every VP of a round queued at once the
                            # whole fleet reads as busy and nothing is
                            # running — the round produces nothing for as
                            # long as the saturation lasts, which is a window
                            # with no far end in it. So the wait ends, and
                            # what it ends with is a slot wait *handed back*
                            # rather than a call marked failed.
                            #
                            # It is deliberately measured on the queue alone.
                            # Everything below this line is either waiting or
                            # about to dispatch; the dispatch itself runs
                            # outside the loop, so a call that waited and was
                            # then admitted is never near this branch again.
                            # That is what keeps the bound off a working call:
                            # a long Claude run is not a queue.
                            #
                            # And it is measured on elapsed time, not on the
                            # sum of the steps the queue asked for, and only
                            # on the queue's own steps. The sum overstates: a
                            # step the queue was woken out of early is not
                            # waiting that happened. Elapsed is also the
                            # figure the rest of this change is about — how
                            # long a gate has been held by something asleep
                            # in it — and the per-attempt poll between the
                            # steps has its own window already, so counting
                            # it here would spend the bound before the queue
                            # had taken a second step.
                            #
                            # ``wait_sec`` of zero (or below) means the queue
                            # is unbounded — the same figure that turns the
                            # per-attempt poll window off turns this off, so
                            # the two can never disagree about being set.
                            if wait_sec > 0.0 and _slot_held >= wait_sec:
                                raise _slot_wait_expired(
                                    effective_scene,
                                    _slot_held,
                                    _slot_rounds,
                                    wait_sec,
                                    candidates=scene_candidates,
                                    event_logger=self.logger,
                                    requested_sec=_slot_waited,
                                )
                            #
                            # Every candidate is reachable, inside its
                            # window, and merely out of local slots. This
                            # used to break straight out to the fail-closed
                            # answer on the argument that a slot comes back
                            # in seconds and the poller had already spent
                            # the whole of ``wait_sec`` on it.
                            #
                            # That argument was wrong about what a slot is.
                            # A quota window is somebody else's meter on
                            # their clock and a park is a deadline this
                            # process wrote itself; a slot is neither. It
                            # is a counter in this process, held by an
                            # agent that is running right now and released
                            # when that agent finishes. So it has its own
                            # timeline, one measured in the length of a
                            # task, and waiting on it is waiting for
                            # something that is genuinely on its way —
                            # unlike a window with no reopening time, which
                            # is exactly the case worth failing on.
                            #
                            # So the queue is entered, and it waits for THIS
                            # pool. Not for another tier's, for the same
                            # reason the park wait above does not shop
                            # around: the pools are independent and a
                            # provider outside this scene's table is not an
                            # answer to anything this block asks. And the
                            # step is bounded and growing, because the slot
                            # this dispatch wants is very likely the one
                            # another VP is about to hand back.
                            #
                            # The quota reading is deliberately not
                            # re-read here. A slot wait is seconds long
                            # and a window is hours long, so the stale
                            # verdict cannot be the thing that is wrong
                            # during it — and the closed-window wake
                            # re-reads on its own account, on the only
                            # clock that can see a reopen.
                            #
                            # There is no round budget, for the same reason
                            # the window wake has none: the limit on a busy
                            # pool belongs to the agents in it and not to
                            # the dispatcher, and a caller that gives up on
                            # its own schedule does not get a slot back — it
                            # reports a failure for a queue it declared
                            # over on a figure it made up. The budget is
                            # parked alongside the wait rather than spent
                            # on it.
                            delay = _slot_wake_step_sec(_slot_rounds)
                            _slot_rounds += 1
                            _held_from = _slot_clock()
                            if self.logger:
                                self.logger.info(
                                    "provider_scene_slot_wait",
                                    f"Every provider in scene "
                                    f"{effective_scene!r}'s tier is at its "
                                    f"local concurrency cap; queued for up "
                                    f"to {delay:.0f}s for one to be "
                                    f"released",
                                    data={
                                        "scene": effective_scene,
                                        "candidates": scene_candidates,
                                        "wait_sec": delay,
                                        "slot_rounds": _slot_rounds,
                                        "slot_waited_sec": round(
                                            _slot_waited, 1,
                                        ),
                                    },
                                )
                            _quota_wake_sleep(delay)
                            _slot_waited += delay
                            _slot_held += _slot_clock() - _held_from
                            _scene_diag["slot_wait_rounds"] = _slot_rounds
                            _scene_diag["slot_waited_sec"] = round(
                                _slot_waited, 1,
                            )
                            chosen = acquire_provider_with_dynamic_capacity(
                                scene_candidates,
                                self._concurrency_tracker,
                                usage_map,
                                timeout=wait_sec,
                                quota_map=quota_map,
                            )
                            continue

                        # ---- A closed window: probe until it may reopen, then
                        # decide again from a fresh reading.
                        #
                        # Two things arrive here, and they are the same
                        # wait: a reading that calls the window shut, and
                        # caps that a remaining budget scaled to zero.
                        # Neither comes back on a lease, so neither is
                        # queued for — both are watched, on this clock.
                        #
                        # The refresh that reopens a window happens inside
                        # CC Switch, and nothing on this side notices it: the
                        # quota payload is only re-read when something asks
                        # for it. So "stop dispatching" meant "stay stopped
                        # until an unrelated dispatch happened to arrive" —
                        # and for a scene with nothing to dispatch to, that
                        # is no arrival at all. The fleet sits idle for the
                        # rest of the window even though the budget behind it
                        # came back an hour into the wait.
                        #
                        # There is no round budget here, because the limit
                        # on a closed window belongs to the provider and not
                        # to the dispatcher: how long a tier stays shut is a
                        # fact about someone else's account, and a caller
                        # that gives up on its own schedule does not get the
                        # window back — it just reports a failure for a wait
                        # it declared over on a figure it made up. So this
                        # probes until the reading changes. What used to
                        # bound it (three rounds) only ever bought a failing
                        # answer, and bought it *late*: the seconds spent
                        # waiting were seconds the caller's own budget was
                        # being charged for, so a wait long enough to matter
                        # was already over the wall-clock cap by the time it
                        # ended. The budget is now parked alongside the wait
                        # rather than spent on it.
                        #
                        # The cost of an unbounded wait is a forced read of
                        # the quota payload every probe interval, for as long
                        # as the window stays shut, and that read goes to an
                        # endpoint which fans out to every provider at once.
                        # It is the price of being right about the case no
                        # timestamp can describe — a plan upgrade, which
                        # makes the budget come back at a moment no
                        # ``resets_at`` was ever going to name. What bounds
                        # that price is the single watchdog every waiting
                        # dispatch goes through: one read per interval for
                        # the process, not one per waiter, however many
                        # verification points are asleep on the same window.
                        #
                        # Entering the wait is itself an event worth a
                        # record. Nothing about a parked dispatch is visible
                        # from outside — it is asleep, it writes nothing, and
                        # its budget is deliberately not running down — so a
                        # wait that emits no start line is
                        # indistinguishable from a fleet that went quiet for
                        # a reason nobody can name. The line carries the
                        # providers that are shut and the soonest moment any
                        # of their windows comes back, which is the two
                        # facts an operator needs to tell "quota" from
                        # "broken".
                        # The budget is already parked — it is parked for
                        # the whole selection-and-wait region, before the
                        # first attempt, so that the attempt itself
                        # cannot charge it either. There is deliberately no
                        # second park here to fall out of step with that
                        # one: two places that park the same clock is how
                        # an exception path ends up leaving it parked, or
                        # resumed twice, and the window wake is reached
                        # from a loop whose sibling branch already holds
                        # it.
                        if not _quota_waiting:
                            _quota_waiting = True
                            _quota_watchdog.wait_entered(
                                scene=effective_scene,
                                blocked=_window_blocked,
                                quota_map=quota_map,
                                logger=self.logger,
                            )

                        delay, _wait_reason = _quota_wake_delay(
                            _window_blocked, quota_map
                        )
                        _soonest = _quota_wake_soonest_reset(
                            _window_blocked, quota_map
                        )
                        _wake_rounds = _quota_watchdog.wait_round()
                        if self.logger:
                            self.logger.info(
                                "provider_quota_window_wait",
                                f"Probing {delay:.0f}s for a quota window to "
                                f"reopen before re-deciding {effective_scene!r}",
                                data={
                                    "scene": effective_scene,
                                    "quota_exhausted": _window_blocked,
                                    "wait_sec": delay,
                                    "wait_reason": _wait_reason,
                                    "soonest_reset_at": (
                                        _soonest[0].isoformat()
                                        if _soonest is not None
                                        else None
                                    ),
                                    "tiers_missing": _tiers_missing_for(
                                        _window_blocked, quota_map
                                    ),
                                    "wake_rounds": _wake_rounds,
                                    "waiting_dispatches": (
                                        _quota_watchdog.waiting_dispatches
                                    ),
                                },
                            )
                        _quota_wake_sleep(delay)
                        _quota_waited += delay

                        # Re-read, then re-decide from scratch — same
                        # candidates, same eligibility rules, same answer
                        # shape. It is deliberately not a shortcut that
                        # bypasses the selection: the reading this wakes on
                        # is the only thing that has changed, and trusting
                        # it is the whole point.
                        #
                        # The read is **forced**. A cache entry is stamped
                        # when it was fetched, so a wake that slept less
                        # than the quota TTL would otherwise be handed the
                        # verdict it already had — read before the sleep, and
                        # therefore incapable of reporting a window that
                        # reopened during it. For the common case of a window
                        # about to close that is not a staleness question but
                        # the whole feature failing: the wake would wake,
                        # see the same "full", and stop having learned
                        # nothing. The TTL exists to keep a dispatch from
                        # asking CC Switch once per dispatch, and a wake is
                        # not a dispatch — it asks precisely because what it
                        # needs to know is what happened while it was not
                        # looking.
                        #
                        # It is asked of the shared watchdog rather than of
                        # the reader directly, which is what turns N wakes on
                        # one tick into one request: a wake that arrives while
                        # the payload is being fetched waits for that fetch
                        # and takes its answer instead of starting another.
                        #
                        # Even a fresh read may hand back the same verdict: a
                        # provider's meters do not update in the same instant
                        # its window rolls. That is an ordinary outcome and
                        # not a terminal one — the round counts, the next
                        # stamp is read, and the next round tries again. It is
                        # also the case the cadence is sized for: a window
                        # that opens at some moment no probe can predict is
                        # still a window that the next probe finds open.
                        quota_map = _quota_watchdog.probe(
                            blocked=_window_blocked,
                            scene=effective_scene,
                            logger=self.logger,
                        )
                        # The candidate set is rebuilt, not reused.
                        #
                        # It was collected before the wait began, and a
                        # wait can easily outlast what it was built
                        # from: a provider parked by a refusal earlier
                        # in this run is in the chain the whole time
                        # and comes back when its cooldown expires.
                        # The reading is the only thing this loop
                        # watches, and the reading does not carry the
                        # park — so a set collected before the wait
                        # could not contain a provider that had come
                        # back, and the fleet sat on a provider it had
                        # already stopped believing in until some
                        # unrelated dispatch happened to arrive.
                        #
                        # The rebuild is the same collection, under the
                        # same rules: same chain, same exclusions,
                        # same park state read fresh. Nothing is
                        # patched into the list by hand, and no rule is
                        # bent for the sake of getting out of the wait.
                        _collect_scene_candidates()
                        _scene_diag["candidates"] = list(scene_candidates)
                        if not scene_candidates and not _tier_awaiting_park():
                            # Nothing left to wait with, and nothing on
                            # a clock to wait for: every member of the
                            # chain is gone for good (excluded,
                            # unreachable, or its park already
                            # expired). The wait has no round budget --
                            # the limit on a closed window belongs to
                            # the provider, not to the dispatcher -- so
                            # continuing would spin towards an answer
                            # that is already known, until the
                            # caller's own timeout ended it. This is
                            # the fail-closed answer instead.
                            #
                            # A tier that IS parked is the other case:
                            # a park expires by itself, and the next
                            # round's rebuild finds it. So the wait
                            # continues, on the probe's cadence.
                            _scene_diag["reason"] = "all_candidates_skipped"
                            break
                        _scene_diag["wake_rounds"] = _wake_rounds
                        chosen = acquire_provider_with_dynamic_capacity(
                            scene_candidates,
                            self._concurrency_tracker,
                            usage_map,
                            timeout=wait_sec,
                            quota_map=quota_map,
                        )

                finally:
                    # The wait's end is logged with its start, because a
                    # window that was shut when this dispatch gave up and
                    # open by the time the next one looks is a different
                    # story from one that was shut the whole way through,
                    # and only the pair says which happened.
                    if _quota_waiting:
                        _quota_watchdog.wait_left(
                            scene=effective_scene,
                            rounds=_wake_rounds,
                            logger=self.logger,
                        )
                    # The budget starts running again the moment the
                    # wait ends, whether it ended because a slot came
                    # back, because a window opened, or because the
                    # selection raised — in the last case the call is
                    # over, but leaving the budget parked would be a lie
                    # told to whoever is still reading it. That is why
                    # the resume lives here and not at the bottom of the
                    # loop: an exception on any of the three waits leaves
                    # the same debt, and a clock nobody resumes is a clock
                    # that stops being read while the thing it bounds is
                    # still running.
                    if _parked and _work_clock is not None:
                        _work_clock.resume()

                _scene_diag["wake_rounds"] = _wake_rounds
                _scene_diag["slot_wait_rounds"] = _slot_rounds
                _scene_diag["slot_waited_sec"] = round(_slot_waited, 1)

                if chosen is not None:
                    provider_config = scene_configs[chosen]
                    provider_selected = True
                    self.current_call_provider = chosen
                    # Record the slot so the teardown paths can return it.
                    slot_provider = chosen
                    env["ANTHROPIC_BASE_URL"] = provider_config["base_url"]
                    env["ANTHROPIC_API_KEY"] = provider_config["api_key"]
                    env["ANTHROPIC_AUTH_TOKEN"] = provider_config["api_key"]
                    # Model management is delegated to CC Switch: forward the
                    # row's own ANTHROPIC_* model vars verbatim when present.
                    provider_models = provider_config.get("models") or {}
                    env["ANTHROPIC_DEFAULT_SONNET_MODEL"] = provider_models.get("sonnet", "")
                    env["ANTHROPIC_DEFAULT_HAIKU_MODEL"] = provider_models.get("haiku", "")
                    env["ANTHROPIC_DEFAULT_OPUS_MODEL"] = provider_models.get("opus", "")
                    env["ANTHROPIC_MODEL"] = provider_models.get("default", "")

                    # ---- Scene → tier MODEL / EFFORT overrides.
                    #
                    # A tier entry may pin a ``model`` and an ``effort``
                    # for the providers it names. That pin is
                    # CONFIGURATION, read through
                    # ``provider_routing.resolve_provider_overrides`` —
                    # and it is asked HERE, and only here, because this
                    # is the one place where a scene, a tier and the
                    # provider that was actually selected meet.
                    #
                    # The lookup goes through the MODULE OBJECT on
                    # purpose. A ``from provider_routing import
                    # resolve_provider_overrides`` would take a
                    # by-value snapshot of the function, and anything
                    # that later swaps the attribute on the module
                    # would silently keep hitting the original — which
                    # is exactly the kind of seam that makes a test
                    # pass without testing anything.
                    #
                    # An EMPTY answer means "nothing is pinned", and
                    # then not one byte is written: the CC Switch row's
                    # own model values stay exactly as they were. A
                    # resolver that raises degrades the same way — an
                    # override picks the MODEL of a call, and is never
                    # a reason to fail one.
                    _scene_overrides: Dict[str, str] = {}
                    try:
                        import provider_routing
                        _scene_overrides = (
                            provider_routing.resolve_provider_overrides(
                                effective_scene, chosen
                            ) or {}
                        )
                    except Exception as exc:
                        if self.logger:
                            self.logger.warning(
                                "scene_tier_override_error",
                                f"scene tier override lookup failed for "
                                f"scene={effective_scene!r} "
                                f"provider={chosen!r}: {exc}",
                                data={
                                    "scene": effective_scene,
                                    "provider": chosen,
                                    "error": str(exc),
                                },
                            )
                        _scene_overrides = {}

                    # The pinned model replaces ALL FOUR model variables.
                    # Leaving any of the three per-role ones on the CC
                    # Switch row's value would hand the CLI two
                    # different answers about which model this call
                    # runs on.
                    _override_model = _scene_overrides.get("model")
                    if _override_model:
                        env["ANTHROPIC_MODEL"] = _override_model
                        env["ANTHROPIC_DEFAULT_SONNET_MODEL"] = _override_model
                        env["ANTHROPIC_DEFAULT_HAIKU_MODEL"] = _override_model
                        env["ANTHROPIC_DEFAULT_OPUS_MODEL"] = _override_model

                    # The pinned effort rides in the child env. Its
                    # second landing place — the ``--settings``
                    # payload — is written further down, once that
                    # payload is assembled.
                    _override_effort = _scene_overrides.get("effort")
                    if _override_effort:
                        env["CLAUDE_CODE_EFFORT_LEVEL"] = _override_effort
                        _scene_effort = _override_effort

                    if self.logger:
                        self.logger.info(
                            "provider_selected",
                            f"Using {chosen} provider via scene routing",
                            data={"provider": chosen, "scene": effective_scene,
                                  "mode": "interactive",
                                  "in_flight": self._concurrency_tracker.current(chosen),
                                  "fleet_in_flight": self._concurrency_tracker.total()},
                        )

        # ---- Fail closed: a scene that approved nothing serves nothing.
        #
        # ``provider_routing.yaml`` is an ALLOWLIST — a tier declares which
        # CC Switch provider names the scene may use, and a name no tier
        # names is not approved for that scene. So while a scene is in
        # effect its chain is the whole candidate set, and "the chain
        # produced nothing" is a fact about configuration, not an
        # invitation to serve the call from elsewhere.
        #
        # Everything reachable from here on is outside the table: the
        # ``provider_priority`` walk is the optimizer chain (built by
        # ``load_fallback_order`` over the whole CC Switch list, with no
        # tier filtering), the constructor's ``base_url`` / ``auth_token``
        # are the run-level provider resolved once for the whole run, and
        # the parent process env is whatever the shell exported. Any of
        # them can answer, so a tier table that does not cover a provider
        # degrades into "that provider serves every scene anyway" — and
        # invisibly, because the ledger column that would have said so
        # (``current_call_provider``) was stamped ``"parent"`` two blocks
        # below, naming a source rather than the endpoint actually used.
        #
        # Raised HERE, before the CC Switch shortcut and the priority walk
        # below, because their own contract already says the scene chain is
        # exclusive: "Scene routing active: the chain is the exclusive
        # candidate set (no cross-tier fallback into the priority walk)".
        # The empty chain was the one case that broke it.
        #
        # The gate is deliberately narrow: it needs a scene AND an
        # unselected provider. A call with no scene has no tier table to
        # violate, so the CC Switch shortcut, the priority walk and the
        # parent fallback below all keep their current behaviour —
        # including when they leave nothing in ``env`` and Claude Code
        # resolves its own configuration. Inherit mode never reaches
        # here: it marks ``provider_selected`` at the top of this function,
        # which is the correct answer to the walk.
        #
        # ``current_call_provider`` is left unset (reset at the top of
        # this call) rather than labelled. The usage registry reads that
        # attribute when it records the attempt, so the ledger row for a
        # failed call says "no provider was selected" instead of claiming
        # the parent environment served it.
        if effective_scene and not provider_selected:
            raise _scene_chain_unavailable(
                effective_scene, _scene_diag, self.logger
            )

        # CC Switch's ACTUAL current provider — asked first (2026-09-21).
        #
        # The walk below historically *guessed*: it iterated the priority
        # list, and a name that did not resolve in the DB silently fell
        # back to the shell env, producing a hybrid — provider name said
        # one thing, the endpoint was CC Switch's proxy, and the model was
        # a hard-coded registry default. Neither the name nor the model
        # described what actually served the request (measured: registry
        # said ``vendor-a-pro`` / ``m2.7`` while CC Switch billed
        # vendor-d-lite for it).
        #
        # CC Switch owns the routing decision, so ask it which provider is
        # current and use that row's own env block (real name, real
        # endpoint, real model ids). Explicit caller intent still wins: an
        # ``PDT_PROVIDER_PRIORITY`` override, an exclusion set (provider
        # fallback), or a ``base_url``/``auth_token`` stamped by the caller
        # caller (``SubagentConfig`` — deliberately excludes the proxy
        # endpoint) all mean somebody already answered this question.
        if (
            not provider_selected
            and not scene_chain
            and not excluded
            and not self.base_url
            and not os.environ.get("PDT_PROVIDER_PRIORITY")
        ):
            cc_provider = ClaudeCodingTool._load_cc_switch_current_provider()
            if cc_provider:
                provider_selected = True
                self.current_call_provider = cc_provider.name
                env["ANTHROPIC_BASE_URL"] = cc_provider.base_url
                env["ANTHROPIC_API_KEY"] = cc_provider.api_key
                env["ANTHROPIC_AUTH_TOKEN"] = cc_provider.api_key
                cc_models = cc_provider.models or {}
                for _var, _key in (
                    ("ANTHROPIC_DEFAULT_SONNET_MODEL", "sonnet"),
                    ("ANTHROPIC_DEFAULT_HAIKU_MODEL", "haiku"),
                    ("ANTHROPIC_DEFAULT_OPUS_MODEL", "opus"),
                    ("ANTHROPIC_MODEL", "default"),
                ):
                    # Only stamp keys the provider actually declares — an
                    # empty write would clobber the parent's mapping.
                    if cc_models.get(_key):
                        env[_var] = cc_models[_key]
                if self.logger:
                    self.logger.info(
                        "provider_selected",
                        f"Using CC Switch's current provider '{cc_provider.name}'"
                        " (legacy walk shortcut)",
                        data={
                            "provider": cc_provider.name,
                            "model": env.get("ANTHROPIC_MODEL"),
                            "mode": "interactive",
                            "source": "cc_switch_current_provider",
                        },
                    )

        for prov_name in self.provider_priority:
            if provider_selected or scene_chain:
                # Scene routing active: the chain is the exclusive
                # candidate set (no cross-tier fallback into the priority
                # walk). If it selected nothing the call has already
                # failed above — a scene-active call never reaches the
                # parent fallback below, because neither this walk nor
                # the parent environment is on the scene's allowlist.
                # So this break only ends the loop for a healthy scene
                # call that already has its provider.
                break
            if prov_name in excluded:
                continue
            # A parked provider is out of the pool, and the cooldown is
            # where that is recorded. The park and the exclusion set are
            # the same fact written down twice — "this provider is not
            # to be used right now" — and only one of the two can let
            # the provider come back: a park expires on its own, while
            # the exclusion set does not. So the walk reads the park as
            # well, exactly as the scene-candidate walk does, and a
            # provider that is only parked is skipped here rather than
            # picked and refused again.
            if _provider_is_parked(prov_name):
                continue
            available, provider_config = (
                ClaudeCodingTool._check_provider_availability(prov_name)
            )
            if not (available and provider_config):
                continue
            provider_selected = True
            self.current_call_provider = prov_name
            env["ANTHROPIC_BASE_URL"] = provider_config["base_url"]
            env["ANTHROPIC_API_KEY"] = provider_config["api_key"]
            env["ANTHROPIC_AUTH_TOKEN"] = provider_config["api_key"]
            # Model management is delegated to CC Switch: forward the
            # row's own ANTHROPIC_* model vars verbatim, exactly as the
            # scene path does. An empty value is written as-is rather
            # than substituted — the old code fell back to a hard-coded
            # "m2.7" here, which is how a call could run on one
            # provider's endpoint while ANTHROPIC_MODEL named another
            # provider's model.
            provider_models = provider_config.get("models") or {}
            env["ANTHROPIC_DEFAULT_SONNET_MODEL"] = provider_models.get("sonnet", "")
            env["ANTHROPIC_DEFAULT_HAIKU_MODEL"] = provider_models.get("haiku", "")
            env["ANTHROPIC_DEFAULT_OPUS_MODEL"] = provider_models.get("opus", "")
            env["ANTHROPIC_MODEL"] = provider_models.get("default", "")
            if self.logger:
                self.logger.info(
                    "provider_selected",
                    f"Using {prov_name} provider (model_type={self.model_type})",
                    data={"provider": prov_name, "model_type": self.model_type,
                          "model": env["ANTHROPIC_MODEL"], "mode": "interactive"},
                )
            break

        if not provider_selected:
            # Reachable only when NO scene is in effect: a scene-active
            # call that selected nothing has already raised. So this is
            # the answer to "no tier table applies to this call", not a
            # degradation of one.
            #
            # 2026-11-30 — FAIL CLOSED, unconditionally.
            #
            # The operator's contract is: no provider, no dispatch. The
            # parent process configuration is NOT an answer here. It
            # carries a MODEL (``ANTHROPIC_MODEL``) but no
            # ``ANTHROPIC_BASE_URL``, so the child resolves the ENDPOINT
            # from its own ``~/.claude/settings.json`` — which on this
            # fleet points at the CC Switch proxy. The child would then
            # run a model that belongs to one provider against the
            # endpoint of another. There is no degraded form of that.
            #
            # The gate is UNCONDITIONAL, not "a model without an
            # endpoint": a call that names no model would still leave the
            # endpoint to the child's own settings file, which is the
            # same silent bypass one level up (the routed provider would
            # simply be skipped). A call either has an endpoint of its
            # own, or it does not run.
            #
            # The caller can always answer this call: an explicit
            # ``base_url`` (SubagentConfig) IS an endpoint, and it is
            # allowed through — see the ``self.base_url`` branch below.
            #
            # NOTE: an exhausted chain is not a distinct exception
            # either. There used to be a ``raise NoProviderAvailable
            # ("vendor-b-pro is currently degraded due to peak-hour load
            # …")`` branch here; it was unreachable (its predicate was
            # gated on a ``.vendor-b_reset_tracker`` file nothing ever
            # wrote) and the class was deleted 2026-09-24. An exhausted
            # chain now lands in exactly this gate: no provider was
            # selected, so the call is refused. The peak-hour policy
            # itself lives in the optimizer's rule engine, and a
            # rule-avoided provider is simply skipped during the walk
            # above.
            #
            # What this branch must never do is answer for a scene. The
            # scene-active equivalent is the fail-closed raise above,
            # because here the ledger column recording which endpoint
            # served the call would say "parent" — a description of where
            # the configuration came from, not of who answered — while the
            # process env behind it is whatever the shell exported.
            #
            # 2026-11-30 — the fail-closed gate for the scene-less
            # shape. No provider and no endpoint of its own is the leak
            # this whole change is about. Refuse the call instead.
            if not self.base_url:
                raise _no_provider_unavailable(
                    {
                        **_scene_diag,
                        "scene": effective_scene,
                        "provider_priority": list(self.provider_priority),
                        "excluded": sorted(excluded),
                    },
                    self.logger,
                )
            self.current_call_provider = "parent"
            if self.logger:
                # 2026-09-13: include the intended provider and the full
                # priority chain in the structured payload — the B1
                # retrospective fix requires operators to SEE which
                # provider sub-agents were supposed to use when they
                # silently consume parent quota.
                #
                # ``provider_priority[0]`` is the *first preference*,
                # not a fallback: the walk above starts there and only
                # reaches "parent" when every entry in the chain was
                # skipped (excluded / unregistered / unavailable). So
                # the head of the list is exactly "who should have
                # served this call".
                _intended = (
                    self.provider_priority[0] if self.provider_priority else None
                )
                self.logger.warning(
                    "provider_parent_fallback",
                    "No provider in priority list available; using parent process env "
                    f"(intended provider: {_intended})",
                    data={
                        "provider": "parent",
                        "intended_provider": _intended,
                        "provider_priority": list(self.provider_priority),
                    },
                )

        # The provider mapping resolved above (scene → tier → chain) is
        # the SINGLE source of truth for endpoint + credentials. The
        # constructor's model / base_url / auth_token / api_key are a
        # last-resort fallback for calls that resolved no provider at
        # all — hence the ``not provider_selected`` gate.
        #
        # Applying them unconditionally is a second, competing source:
        # ``self.base_url`` / ``self.auth_token`` are stamped at
        # construction from the *run-level* provider, so they silently
        # overwrote the provider chosen here — while ``self.api_key``
        # (not passed by the caller) was empty, leaving the freshly
        # written ``ANTHROPIC_API_KEY`` untouched. The subprocess then
        # got a cross-provider triple (Vendor C endpoint + Vendor C bearer +
        # Vendor A key) and failed with ``API Error: 401`` — blamed on
        # the wrong provider by the ``provider_fallback`` log, because
        # that reports ``current_call_provider``, not the endpoint
        # actually used. (2026-09-14, the 2026-09-04 plan.)
        #
        # Which calls reach here: only the ones with no scene. A
        # scene-active call that resolved no provider has already raised,
        # so the run-level provider — which is resolved once per run from
        # the unfiltered optimizer chain and is therefore on no scene's
        # allowlist — can no longer answer a scene-routed call. For a
        # call with no scene this block is the documented behaviour: the
        # run-level provider is exactly the answer the caller configured.
        if not provider_selected:
            if self.model:
                # 2026-11-30 — NO MODEL WITHOUT AN ENDPOINT.
                #
                # This is the branch the leak came from: the model was
                # written into the child's environment while no
                # ``ANTHROPIC_BASE_URL`` was written next to it, so the
                # child resolved the endpoint from its own
                # ``~/.claude/settings.json`` — the CC Switch proxy on
                # this fleet — and ran a model that belonged to a
                # different provider against it.
                #
                # The gate above already refuses this call; this is the
                # second line of the same gate, on the line that
                # actually writes the model. It is unreachable while
                # that gate stands, and it is kept because the two
                # answers must not drift apart: if the gate above is
                # ever relaxed, THIS line must still refuse to write a
                # model without an endpoint.
                if not self.base_url:
                    raise _no_provider_unavailable(
                        {
                            **_scene_diag,
                            "scene": effective_scene,
                            "provider_priority": list(self.provider_priority),
                            "excluded": sorted(excluded),
                        },
                        self.logger,
                    )
                cmd += ["--model", self.model]
                env["ANTHROPIC_MODEL"] = self.model
            if self.base_url:
                env["ANTHROPIC_BASE_URL"] = self.base_url
            if self.auth_token:
                env["ANTHROPIC_AUTH_TOKEN"] = self.auth_token
            if self.api_key:
                env["ANTHROPIC_API_KEY"] = self.api_key
            elif self.base_url or self.auth_token:
                # ``self.*`` is deliberately re-pointing the endpoint at
                # one specific provider; a key inherited from the parent
                # env (or an earlier provider) would contradict it. Drop
                # it rather than ship a cross-provider triple.
                env.pop("ANTHROPIC_API_KEY", None)

        # Settings-file write. MUST be the last thing that touches
        # ``env`` — ``claude --settings`` env outranks the process env
        # (verified: a request served entirely from the settings file
        # succeeds even when the process env points at an unreachable
        # host). Writing the file before provider selection pins the
        # pre-routing ``ANTHROPIC_BASE_URL`` — in this fleet that is the
        # CC Switch proxy inherited from the parent process env — so
        # every subagent call silently bypasses the scene-routed
        # provider and is served by whatever CC Switch currently has
        # selected. Symptom: server logs report a Vendor A dispatch while CC
        # Switch's usage table shows zero Vendor A requests (2026-09-13
        # investigation).
        # 2026-09-17 — everything from the settings write through the run sits
        # inside a try that returns the pool slot on ANY exit. The runner's own
        # read step has its own finally (which also releases); this arm covers the
        # narrow window before it — a failed settings write or a spawn that
        # refuses would otherwise leak the slot permanently, and a leaked slot
        # never comes back: the provider would report itself full for the life of
        # the process.
        #
        # The same arm is also where the credential has to be dropped: the
        # settings file is written below, so an exception anywhere between
        # that write and the run's own end leaves a live key on disk that
        # nothing else will ever revisit.
        #
        # 2026-10-23 — the child is the runner's now. This module hands it an
        # invocation; the runner owns the process from the spawn to the reap,
        # and the watchdog handle is registered and released down there,
        # because it can only exist once the child does.
        try:
            # 2026-10-23 — the ``--settings`` file is the claude CLI's
            # own convention: a JSON file of environment overrides that
            # the CLI reads at start-up, and the only channel that can
            # outrank the process environment (which is where the
            # routed provider's credentials would otherwise live).
            #
            # It is written when the dispatch was given a settings
            # TEMPLATE to write, and a template is a claude-path
            # input: the other backend is configured through its own
            # profile, which its adapter contributes as the run's
            # environment. A dispatch that drives the other backend
            # therefore never has a template, never enters this branch,
            # and never puts a flag that CLI refuses on its command
            # line.
            #
            # 2026-11-30 — the synthesized payload is written ONLY when
            # the call has an endpoint of its own to pin: a selected
            # provider, or the ``base_url`` the caller passed in. A call
            # that selected no provider and pinned no endpoint keeps the
            # historical shape: no ``--settings`` file at all, so the CLI
            # resolves its own configuration. That is the shape inherit
            # mode relies on, and it is the only shape in which "no
            # provider" is an answer rather than a hole. A payload that
            # came from a template is written exactly as before — and a
            # template is never "synthesized", so the two rules above do
            # not fight over the same payload.
            if (
                settings_data is not None
                and _takes_settings_file(harness)
                and not (
                    settings_synthesized
                    and not (provider_selected or self.base_url)
                )
            ):
                # Copy every ANTHROPIC_* key the routing layer / ``self.*``
                # overrides put into ``env``. The list is deliberately an
                # explicit allowlist rather than an ``ANTHROPIC_*`` prefix
                # sweep: the parent process env carries unrelated vendor
                # keys (``ANTHROPIC_BASE_URL_VENDOR_B`` …) that must not be
                # duplicated into a per-subagent tmpfile. ``ANTHROPIC_MODEL``
                # is included because the scene router writes it
                # (``env["ANTHROPIC_MODEL"] = provider_models.get("default")``)
                # and ``--settings`` outranks the process env.
                # Inherit mode: copy nothing.
                #
                # The subtle part is that *copying* is itself an
                # override. ``env`` is ``os.environ.copy()``, so on a
                # machine where cc-switch has exported
                # ``ANTHROPIC_BASE_URL`` (pointing at its own proxy)
                # into the shell, this loop would promote that value into
                # ``--settings`` — and ``--settings`` outranks
                # ``~/.claude/settings.json``. The user's own file would
                # lose to an environment variable they set for a
                # different tool, and nothing in the dispatch would look
                # wrong.
                if not self.inherit_providers:
                    for _key in (
                        "ANTHROPIC_BASE_URL",
                        "ANTHROPIC_API_KEY",
                        "ANTHROPIC_AUTH_TOKEN",
                        "ANTHROPIC_MODEL",
                        "ANTHROPIC_DEFAULT_SONNET_MODEL",
                        "ANTHROPIC_DEFAULT_HAIKU_MODEL",
                        "ANTHROPIC_DEFAULT_OPUS_MODEL",
                        "ANTHROPIC_DEFAULT_SUMMARIZE_MODEL",
                    ):
                        if _key in env:
                            settings_data["env"][_key] = env[_key]
                # Private 0700 directory + 0600 file: ``settings_data``
                # carries the routed provider's ANTHROPIC_API_KEY /
                # ANTHROPIC_AUTH_TOKEN, and the previous flat
                # ``/tmp/subagent_settings_<uuid>.json`` was written with
                # the default mode (world-readable). See
                # ``utils.secret_files``.
                #
                # The pinned effort is stamped here, as the TOP-LEVEL
                # ``effortLevel`` key: the CLI reads the reasoning effort
                # from the settings FILE as well as from the process
                # env, and the file outranks the machine's own
                # settings. It is deliberately NOT written into
                # ``settings_data["env"]`` — that block is the
                # ANTHROPIC_* endpoint/credential channel, and the
                # effort has a key of its own.
                if _scene_effort:
                    settings_data["effortLevel"] = _scene_effort
                effective_settings_path = (
                    private_dir() / f"subagent_settings_{subagent_uuid}.json"
                )
                write_private_json(effective_settings_path, settings_data)

            # The flag goes on the command line only for the backend whose
            # CLI reads the file.  The other CLI has no such flag and
            # refuses a command line that carries one -- and the file it
            # would have named is a file it cannot read.  The path is
            # only ever set by the write block above, so this guard is
            # the second of two; it is here so that the invariant
            # "a --settings on the command line means a file was
            # written" is local to the line that adds the flag.
            if effective_settings_path is not None and _takes_settings_file(harness):
                cmd += ["--settings", str(effective_settings_path)]
            # No ``elif self.settings is not None`` fallback, deliberately.
            # It used to forward the raw template path to the CLI, which
            # handed a path that may no longer exist: the CLI validates
            # ``--settings`` before any model call, so the subprocess died
            # in ~0.2s and the read loop could only report "exited without
            # assistant text" — a provider-shaped message for a swept local
            # file. That arm is now unreachable: ``settings_data`` is
            # non-None whenever ``self.settings`` is set (enforced at the
            # template read, and a template that yields no object at all is
            # rejected there too), and ``effective_settings_path`` is
            # assigned inside the write block above — so reaching the
            # ``elif`` would require ``self.settings is None``, a
            # contradiction.
            #
            # 2026-11-30 — the write block above is now CONDITIONAL for
            # one case: a payload this module synthesized (no template)
            # is written only when a provider was selected. Everything
            # else about the arm is unchanged: a payload that came from
            # a template is still written unconditionally.
            #
            # The invariant is asserted at the read site rather than here
            # because a raise from inside the ``try`` above would be masked:
            # its ``finally`` would reach for a child that was never
            # started, and the resulting ``AttributeError`` would replace
            # the real message with a shutdown failure.
            #
            # 2026-10-23 — the ``--settings`` flag is appended HERE, after
            # the adapter's own flags and after the fallback ``--model``,
            # because the file it names is written just above and its path
            # only exists from that moment on. The order is the order the
            # command line had before the move: the adapter's flags, then
            # the fallback model, then the settings file.
            #
            # 2026-10-06 — the sandbox is the runner's decision now (it
            # wraps the command line before it spawns anything, and
            # raises for a profile it cannot apply), so this module does
            # not wrap it a second time. What the run was confined to is
            # reported from the run's own result, below.

            # The run itself (2026-10-23). The runner owns the spawn:
            # it decides the sandbox, merges the environment, starts
            # the child and reads its stream. What this module hands it
            # is an invocation -- the command line, the environment
            # this dispatch adds to the inherited one, and the directory
            # the child runs in -- and the prompt, which the runner
            # writes to the child's standard input.
            #
            # The environment travels as a DELTA: the values this
            # dispatch adds to (or changes in) the inherited
            # environment, and nothing else. The runner merges it on
            # top of its own copy of the inherited environment, and
            # the order the child used to get -- inherited first, this
            # dispatch's values last -- is the order it gets now.
            #
            # The adapter's own delta rides along: a harness that
            # contributes environment of its own (the mcode profile's
            # credentials, for instance) put it there, and dropping it
            # here would run the child without it.
            self.current_call_model = env.get("ANTHROPIC_MODEL")
            idle_sec = (
                idle_timeout
                if idle_timeout is not None
                else self.DEFAULT_IDLE_TIMEOUT
            )
            total_sec = (
                total_timeout
                if total_timeout is not None
                else self.DEFAULT_TOTAL_TIMEOUT
            )
            # The environment the run is given, and the question of
            # whether the Anthropic block belongs in it at all.
            #
            # The block is the routed provider's endpoint, credentials
            # and model names.  The claude CLI reads them; the other
            # CLI reads its own configuration and does not recognise
            # them, so one of them left in that run's environment points
            # the run back at the provider this backend is meant to have
            # left (the rule the mcode adapter states about its own
            # contribution).  The block is therefore delivered to the
            # path that reads it and to no other.
            #
            # Only the delivery changes.  The provider resolution above
            # still decides which provider this call is served by and
            # the claude path still gets the block in full, byte for
            # byte as it was before.
            run_env_delta = {
                **invocation.env_delta,
                **_environment_delta(env),
            }
            if not _takes_provider_env(harness):
                run_env_delta = {
                    _key: _value
                    for _key, _value in run_env_delta.items()
                    if not _key.startswith(_ANTHROPIC_ENV_PREFIX)
                }
            run_invocation = HarnessInvocation(
                argv=tuple(cmd),
                env_delta=run_env_delta,
                cwd=invocation.cwd,
                prepare=invocation.prepare,
                # The adapter said whether this run has to produce a
                # stream; rebuilding the invocation here must not drop
                # that, or the runner would never see the promise.
                multi_turn=invocation.multi_turn,
            )
            runner = _DispatchRunner(
                tool=self,
                harness=harness,
                idle_sec=idle_sec,
                total_sec=total_sec,
                plan_id=dispatch_plan_id,
                scene=scene,
                # The hook activity log the child's own hooks write to.
                # A run whose agent has no hooks has no such file, and
                # then the child's stream is the heartbeat instead.
                activity_log_path=run_env_delta.get(ACTIVITY_LOG_ENV_KEY),
            )
            # 2026-12-15 — this dispatch's heartbeat, until the run
            # produces one.  A dispatch that never starts must not be
            # credited with the previous dispatch's heartbeat.
            self.last_heartbeat_report = None
            # 2026-12-15 — when the run started and ended. The
            # sub-agent ledger wants the lifetime of the run, and the
            # run is the child's: the runner spawns it, reads it and
            # reaps it, so the clock that brackets it belongs here.
            run_started_at = _utc_timestamp()
            result = runner.run(harness, run_invocation, stdin_text=prompt)
            run_ended_at = _utc_timestamp()

            # 2026-12-15 — the run's heartbeat, in the execution log.
            #
            # The report says which source the run's liveness was
            # measured against -- the hook activity log, the child's
            # stream, or nothing at all -- and whether the watchdog
            # judged it stuck.  It is written here, right after the
            # run, so that a run which ended in a hard timeout is
            # legible: the timeout says the child went quiet, and this
            # says what the watchdog had to work with.
            heartbeat_report = runner.heartbeat.report()
            self.last_heartbeat_report = heartbeat_report
            log_heartbeat_source(self.logger, heartbeat_report)

            # What the run was confined to, as the runner decided it.
            # 2026-10-06: `bypassPermissions` removes the confirmation
            # prompts, so without a gate the agent has unrestricted
            # filesystem access. The runner is the one that applies the
            # gate (and the one that raises for a profile it cannot
            # apply), so the answer comes from its result.
            if self.logger:
                if result.sandbox_state == SANDBOX_APPLIED:
                    profile = None
                    try:
                        profile = claude_sandbox.resolve_sandbox_profile_file()
                    except Exception:
                        profile = None
                    self.logger.info(
                        "subagent_sandboxed",
                        f"Sub-agent running under {profile}",
                        data={"profile": str(profile) if profile else None},
                    )
                else:
                    self.logger.info(
                        "subagent_sandbox_absent",
                        "No sandbox configured; sub-agent runs unsandboxed",
                        data={"profile": None},
                    )

            # 2026-10-23 — the child is the runner's, and so is its
            # output. The run is over when the runner returns; what
            # follows reads the answer out of the events it produced.
            #
            # The credential is dropped on every path out of the run:
            # the settings file was written before the child started,
            # and the guard hook reads it on every tool call, so it may
            # only be replaced once the child is gone -- which the
            # runner guarantees, because it reaps the child before it
            # returns.
            #
            # ONLY ``effective_settings_path`` -- the file written above
            # for this one child. ``self.settings`` is deliberately
            # excluded: it is a caller-owned *input* that a later
            # ``query()`` re-reads (``agent.py`` reassigns it once per
            # task, but a task can make more than one call). Redacting
            # it would hand the next dispatch ``<redacted>`` as its API
            # key and silently break routing -- caught by
            # ``test_coding_tool_settings_write_order``.
            #
            # 2026-12-01（合并 base）：base 那边这一段是**手写子进程**的老路
            # （``process.stdin.write`` + 自己读 stdout + 自己起看门狗）。
            # 本分支已经把子进程交给 harness 的 runner（上面的
            # ``runner.run(harness, run_invocation, stdin_text=prompt)``），
            # 把那段老路放回来等于让一次派发跑两遍 —— 所以这里取本分支的形状。
            #
            # base 在那一段里钉的那条**顺序**（2026-11-09）在本分支仍然成立，
            # 而且正是 runner 的顺序：CLI 只等 3 秒第一字节，而登记（探测子
            # 进程身份、写进程账本）会走全局锁与文件系统 —— 登记慢了就等于
            # 孩子已经死了（BrokenPipeError 被吞掉，读循环什么都读不到，一次
            # 「什么都没验」的代码评审与「评审没找到问题」读起来一模一样）。
            # runner 里的顺序就是「spawn → ``_write_stdin`` →
            # ``_collect_events``」：喂在登记之前，登记在读流之前。登记的
            # fail-closed 口径（base 2026-11-20：登记不上就不许跑）落在
            # :func:`_register_dispatch` 里，与这里的形状无关。
        except BaseException:
            # The slot this dispatch took from the provider pool has to
            # go back, whichever way the dispatch ends. The runner
            # releases it as well, but the runner only exists once the
            # run started -- a failed settings write leaks the slot
            # otherwise, and a leaked slot never comes back.
            _release_scene_slot()
            raise
        finally:
            # The credential on disk is dropped here, on every path out
            # of the run. The settings file was written before the child
            # started, and the guard hook reads it on every tool call,
            # so it may only be replaced once the child is gone -- which
            # the runner guarantees, because it reaps the child before
            # it returns.
            #
            # ONLY ``effective_settings_path`` -- the file written above
            # for this one child. ``self.settings`` is deliberately
            # excluded: it is a caller-owned *input* that a later
            # ``query()`` re-reads (``agent.py`` reassigns it once per
            # task, but a task can make more than one call). Redacting
            # it would hand the next dispatch ``<redacted>`` as its API
            # key and silently break routing -- caught by
            # ``test_coding_tool_settings_write_order``.
            #
            # ``redact_all`` never raises, so it cannot displace an
            # exception that is on its way out.
            _release_scene_slot()
            redact_all(
                [effective_settings_path],
                logger=logger,
            )

        # The answer, read out of the run's events.
        #
        # The events are the adapter's own: the assistant's text, the
        # session the run opened, and the result event that ends the
        # turn. The text is the ASSISTANT's text, not the result
        # event's summary -- the old read loop accumulated the
        # assistant's text blocks and only fell back to the result
        # field when there was none, and a dispatch that answered with
        # the summary instead would be answering with something the old
        # one never did.
        result_text = ""
        # Usage metadata captured from the stream-json ``result`` event
        # (usage / total_cost_usd / num_turns / durations). Surfaced to
        # the caller as the third return tuple element and recorded in
        # the per-plan usage registry (2026-09-21).
        result_meta: Dict[str, Any] = {}
        resolved_session_id: Optional[str] = session_id
        api_error: Optional[ApiError] = None
        # 2026-12-14 — a MiniMax account whose budget is gone. It is
        # kept apart from ``api_error`` because the two are answered
        # differently: the claude error is waited on, and this one is
        # rotated onto the next account.
        mcode_failure = None
        turn_ended = False
        for event in result.events:
            payload = event.raw if isinstance(event.raw, dict) else {}
            if event.type == "system":
                # 2026-10-25 — any system event may name the
                # conversation: claude's ``init`` does, mcode's
                # ``session.started`` does. The rule is the same for
                # both — an event that names a session names the
                # session this run is in — so the reader does not ask
                # which backend produced it.
                #
                # It used to read the id out of the ``init`` event
                # alone, which meant an mcode run handed the caller
                # back the very id it had asked with: a pinned key
                # that names no conversation the CLI could re-open.
                if event.session_id:
                    resolved_session_id = event.session_id
                continue
            if event.type == "assistant":
                if not turn_ended:
                    result_text += event.text
                continue
            if event.type == "result":
                if turn_ended:
                    # The old read loop stopped at the result event, so
                    # a second one was never part of the answer.
                    continue
                turn_ended = True
                # The usage metadata is captured BEFORE the error branch
                # -- an error result can still carry the usage/cost
                # fields, and the registry records both outcomes for the
                # cross-check against CC Switch's own ledger.
                result_meta = {
                    # 2026-12-15 — the count as the ledger records it,
                    # not as the CLI reported it. A backend whose CLI
                    # cannot report one of the four counts says so in
                    # its own view of the run; what the run *cost* is
                    # a different question, and the accounting view is
                    # where the two are told apart. A backend with
                    # nothing to correct gets its usage unchanged.
                    "usage": accounting_usage(harness, payload.get("usage")),
                    "total_cost_usd": payload.get("total_cost_usd"),
                    "num_turns": payload.get("num_turns"),
                    "duration_ms": payload.get("duration_ms"),
                    "duration_api_ms": payload.get("duration_api_ms"),
                    "is_error": bool(payload.get("is_error")),
                }
                if payload.get("is_error"):
                    api_status = payload.get("api_error_status", "unknown")
                    error_text = payload.get("result", "")
                    # 2026-12-14 — a MiniMax run that refused because
                    # its account ran out is not a claude API error.
                    # It is asked first, and the claude error is only
                    # built when it is not one: the provider-fallback
                    # path waits for a claude error, and this refusal
                    # is answered by another account.
                    quota_failure = _mcode_quota_failure(
                        harness, payload, api_status
                    )
                    if quota_failure is not None:
                        mcode_failure = quota_failure
                    else:
                        api_error = ApiError(
                            message=(
                                error_text
                                or f"Claude API returned error status: {api_status}"
                            ),
                            status=api_status,
                            retry_after=None,
                        )
                # The result field is the final fallback if there is no
                # assistant text (rare -- the model answered with a
                # tool call only).
                if not result_text:
                    result_text = event.text
                continue

        # 2026-12-15 — the sub-agent ledger row.
        #
        # The claude CLI writes that row itself, from the PostToolUse
        # hook its own settings file installs. A backend whose CLI runs
        # no such hook leaves no row behind, so the dispatch writes it
        # here — but only for a run that was a sub-agent dispatch
        # (``hook_stdin`` is what says so) and only for a backend that
        # does not write the row itself.
        #
        # The write happens BEFORE the run's own failures are raised:
        # a run that failed and still reported what it spent is a run
        # whose cost is worth recording, and the child is already
        # reaped either way. A run that reported NO usage is not
        # written at all — a row of zeros says the run was free, which
        # is a different claim — so the failure is kept and raised
        # below, after the run's own error has had its say.
        #
        # 2026-12-17 — and the refusal says WHAT is missing. A run
        # whose cost has nowhere to go is not a run that may finish
        # quietly: the error names the reason and the capability, so
        # the ledger cannot be short by one row without anybody
        # noticing. The row itself is written on the channel the
        # backend declares, and only from the usage the run's canonical
        # result event carries.
        ledger_error: Optional[SubagentUsageError] = None
        if self.hook_stdin:
            channel = _post_tool_use_channel(harness)
            if channel == HOOK_CHANNEL_STREAM_EQUIVALENT:
                try:
                    written = record_subagent_usage(
                        harness,
                        usage=result_meta.get("usage"),
                        task_type=str(
                            self.hook_stdin.get("task_type") or "general"
                        ),
                        task_summary=str(
                            self.hook_stdin.get("task_summary") or ""
                        ),
                        started_at=run_started_at,
                        ended_at=run_ended_at,
                    )
                except SubagentUsageError as exc:
                    ledger_error = _subagent_usage_refusal(str(exc))
                else:
                    if not written:
                        ledger_error = _subagent_usage_refusal(
                            f"the backend declares the "
                            f"{HOOK_CHANNEL_STREAM_EQUIVALENT!r} channel, "
                            f"but nothing writes the ledger row for it"
                        )
            elif channel not in HOOK_CHANNELS_WITH_A_ROW:
                # A channel that carries no row at all.  The pre-flight
                # refuses such a dispatch before it starts, so this is
                # the belt to that braces: the ledger must not be short
                # by one row without anybody noticing.  The channel is
                # named as the backend declared it, and the channels
                # that do carry one are listed beside it, so the
                # refusal says what to declare instead.
                legal = ", ".join(
                    repr(name) for name in sorted(HOOK_CHANNELS)
                )
                ledger_error = _subagent_usage_refusal(
                    f"the backend declares the {channel!r} channel, which "
                    f"carries no row to the ledger (the channels that "
                    f"carry one are {legal})"
                )
            # The native and plugin channels: the backend's own hook
            # wrote the row, and a second writer would write a second
            # row for the same run -- a ledger with two rows for one
            # task cannot be reconciled against anything.

        # The run reported a failure of its own: the model answered
        # with an error. The old read loop raised it the moment the
        # result event arrived; here the whole run has been read first,
        # which is the same answer with the child already reaped.
        #
        # 2026-12-14 — the MiniMax refusal comes first. It is not the
        # claude error and it must not become one: the claude error is
        # answered by waiting, and this one is answered by rotating
        # onto the next account.
        #
        # 2026-12-15 — and the ledger's own failure comes last: the
        # run's own error is the more urgent answer, and it is the one
        # the caller has to act on.
        if mcode_failure is not None:
            raise mcode_failure
        if api_error is not None:
            raise api_error
        if ledger_error is not None:
            raise ledger_error

        # 2026-10-25 — the runner resolved the conversation the run
        # happened in, from the events themselves, and it is the same
        # answer every other reader of this run already has. Its word
        # is the last one: this layer and the runner must never
        # disagree about which conversation a dispatch ran in.
        if result.session_id:
            resolved_session_id = result.session_id

        # Layer 3: stderr capture — do this BEFORE the total-timeout check
        # so we can include stderr context in the timeout error message.
        #
        # The runner drained the child's stderr while it read the stdout
        # and reported what it drained as events of its own, so that is
        # where this run's stderr is. Reading the pipe here would block
        # (the child is gone and the pipe was closed by the runner) and
        # would lose whatever the drain already took.
        stderr_data = "\n".join(
            event.text
            for event in result.events
            if event.type == STDERR_EVENT
        )

        # 2026-10-22 — the operator stopped this plan while the dispatch
        # was in flight. The subprocess is gone (that is exactly how the
        # stop kills it) and there is no answer to read, so THIS is the
        # moment to say "cancelled" rather than "failed": the caller
        # must not retry it, must not record a failure for it, and must
        # not turn it into a repair task.
        #
        # Only on the abnormal exit. A dispatch that DID produce an
        # answer is a completed dispatch whatever the flag says, and
        # raising here would throw away a result the operator is about
        # to ask for again.
        #
        # The ``ApiError`` raised from inside the read loop never
        # reaches this line — it leaves the function through the read
        # loop's ``finally`` — so the cancellation is detected a second
        # time, one layer up, in ``_run_interactive_resilient``.
        if not (result_text or "").strip():
            _raise_if_cancelled(
                dispatch_plan_id, "the dispatch was in flight",
            )

        # 2026-09-06 — If the read loop exited because the total-timeout
        # watcher SIGTERM'd the subprocess (rather than a clean ``result``
        # event), surface a distinct error so the caller can distinguish
        # "LLM is slow" from "wedged provider hung the verification loop".
        #
        # 2026-09-08 plan — emit ``HardTimeoutError`` (subclass of
        # ``TimeoutError``) so the verification / task-execution layers
        # can route this through auto-split / auto-refine. Generic
        # ``asyncio.TimeoutError`` from the outer 1-hour cap still
        # surfaces as a normal ``TimeoutError``.
        if runner.total_triggered and not result_text:
            elapsed = time.monotonic() - runner.total_started_at[0]
            # Last line the subprocess emitted before silence (for diagnostics).
            try:
                last_line = (result_text.rsplit("\n", 2)[-2]
                             if "\n" in result_text else result_text[-200:])
            except Exception:
                last_line = ""
            if elapsed < total_sec:
                # 2026-09-14 — unreachable by construction once the
                # watcher clamps its baseline to ``total_started_at``
                # (see ``_total_timer``), kept as a hard guard so a
                # future regression cannot resurrect the bogus
                # ``HardTimeoutError``: a subprocess aborted by our own
                # watcher while less than ``total_sec`` has elapsed
                # since the watcher started has NOT been idle for the
                # cap, so routing it through the auto-split path would
                # be a lie. Surface a plain ``TimeoutError`` instead.
                logger.error(
                    "[HARD TIMEOUT GUARD] total_sec=%d elapsed=%.1fs — "
                    "watcher fired before the cap had elapsed; refusing to "
                    "raise HardTimeoutError. last_line=%r",
                    total_sec, elapsed, last_line[:200],
                )
                raise TimeoutError(
                    f"Claude sub-process killed by the total-timeout watcher "
                    f"after only {elapsed:.1f}s (cap {total_sec}s); the "
                    f"silence window was not real — see [HARD TIMEOUT GUARD]"
                )
            logger.warning(
                "[HARD TIMEOUT total_sec=%d elapsed=%.1fs last_line=%r] "
                "subprocess silent — raising HardTimeoutError for auto-split routing",
                total_sec, elapsed, last_line[:200],
            )
            raise HardTimeoutError(
                total_sec=total_sec,
                elapsed=elapsed,
                last_line=last_line,
            )

        if runner.read_error is not None and not result_text:
            raise TimeoutError(
                f"Claude sub-process idle timeout ({idle_sec}s) in interactive mode: "
                f"no stdout activity for too long. Stderr: {stderr_data[:500]}"
            )

        # 2026-09-17 — a clean exit with no assistant text is a FAILURE,
        # not an empty success. Returning ``""`` here is what made every
        # downstream JSON caller report "no JSON object / array
        # boundaries found" (a parse error) for what was really "the CLI
        # produced nothing" — a misdiagnosis that cost a whole round of
        # an earlier plan. The stderr this function had already
        # collected was discarded on this path; it is now the payload.
        #
        # ``logger`` here is the MODULE logger, not ``self.logger``:
        # ``create_coding_tool(..., scene=...)`` does not pass a logger
        # on the verification path, so a ``self.logger``-only warning
        # would be a no-op exactly where it is needed most.
        if not (result_text or "").strip():
            try:
                returncode = result.exit_code
            except Exception:
                returncode = None
            stderr_excerpt = (stderr_data or "").strip()
            elapsed = time.monotonic() - runner.total_started_at[0]
            logger.warning(
                "[EMPTY RESPONSE] provider=%s returncode=%s elapsed=%.1fs "
                "stdout_len=%d scene=%s stderr=%r",
                self.current_call_provider, returncode, elapsed,
                len(result_text or ""), scene or self.scene,
                stderr_excerpt[:300],
            )
            if self.logger:
                self.logger.warning(
                    "coding_empty_response",
                    f"Claude sub-process exited without assistant text "
                    f"(provider={self.current_call_provider}, "
                    f"returncode={returncode}, elapsed={elapsed:.1f}s)",
                    data={
                        "provider": self.current_call_provider,
                        "returncode": returncode,
                        "elapsed_sec": round(elapsed, 1),
                        "stdout_len": len(result_text or ""),
                        "stderr": stderr_excerpt[:500],
                        "scene": scene or self.scene,
                    },
                )
            raise EmptyResponseError(
                f"Claude sub-process exited without assistant text "
                f"(provider={self.current_call_provider}, returncode={returncode}, "
                f"elapsed={elapsed:.1f}s). Stderr: {stderr_excerpt[:500] or '<empty>'}",
                provider=self.current_call_provider,
                returncode=returncode,
                stderr=stderr_excerpt,
                elapsed_sec=elapsed,
                stdout_len=len(result_text or ""),
            )

        # 2026-10-26 — the conversation this call asked for.
        #
        # The dispatch runs the CLI in interactive mode and reads the
        # answer out of the run's CONVERSATION: the assistant's own
        # turns, with the terminal envelope as the fallback (the read
        # loop above). A run that carried nothing but its envelope
        # never streamed that conversation, and the summary in it is
        # not the conversation — so the run is refused rather than
        # answered with the summary, because a caller that asked for
        # the turns must not be handed the other thing.
        #
        # The answer API is a different contract and says so: it asks
        # one question, wants one answer, and the terminal envelope is
        # that answer on every backend (see the ``conversation`` flag
        # on this method and its caller in
        # ``_run_interactive_resilient``). The refusal here is the
        # dispatch's own, and it is a different question from the
        # runner's criterion — which refuses a run that PROMISED a
        # stream and produced no assistant event, and stays where it
        # is.
        if conversation is None:
            conversation = self._reads_the_conversation()
        if conversation and not carried_the_conversation(result.events):
            types = [event.type for event in result.events]
            raise HarnessConfigError(
                f"this dispatch reads the answer out of the run's "
                f"conversation, and the run produced none: the run "
                f"carried the terminal envelope only "
                f"(stream_events 缺失 / 仅终态 envelope). "
                f"Event types: {types!r}"
            )

        return result_text, resolved_session_id, result_meta

    def _reads_the_conversation(self) -> bool:
        """Whether this tool's dispatches read the answer out of the run.

        Two contracts, and the difference is what the caller came for.

        * **A task call** — a dispatch of a tool that carries a settings
          file — is a run of a CONFIGURED agent: that file is where the
          run's hooks, its project and its provider live, and the work
          of such a run is the CONVERSATION it had — the agent's turns
          and the tool calls it made. The terminal envelope is only the
          receipt of that run, and a run that carried nothing but its
          receipt never streamed: the receipt is answered back as if it
          were the work, and it is not.
        * **A bare call** — a dispatch of a tool with no settings file,
          no project and no hooks of its own — asks the CLI one
          question. The receipt is the answer to that question, on
          every backend, and a run that carried only its receipt
          worked.

        The answer API states its own contract explicitly, whatever the
        tool is: it asks one question and wants one answer, and it
        passes ``conversation=False`` to say so (see
        :meth:`_run_interactive_resilient`). That is the production
        path — the task dispatch in ``agent.py`` asks its questions
        through ``query`` / ``query_json`` — so the configured task
        runs of this codebase are served by the receipt, and the
        refusal in :meth:`_run_claude_interactive` is the guard on the
        direct call that asks for the conversation itself.

        Returns:
            ``True`` when a run of this tool that carried only its
            terminal envelope is a failure rather than an answer.
        """
        return self.settings is not None

    # 2026-11-04 — ``_estimate_tokens`` 与 ``_log_query_context`` 上移到
    # ``CodingTool`` 基类（可见性是四个 provider 共用的观测点）。继承而来，
    # 既有调用语法不变。

    def _compact_prompt(self, prompt: str, system_instruction: Optional[str] = None) -> str:
        """Compress prompt to stay under MAX_PROMPT_TOKENS.

        Three-layer strategy (mirrors Claude Code context compression):
        1. Truncate individual file content blocks
        2. Drop oldest file content blocks
        3. Generate structured summary as last resort
        """
        import re

        sys_tokens = self._estimate_tokens(system_instruction)
        total_tokens = self._estimate_tokens(prompt) + sys_tokens
        if total_tokens <= self.MAX_PROMPT_TOKENS:
            return prompt

        if self.logger:
            self.logger.info(
                "coding_prompt_compact",
                f"Prompt compact triggered: {total_tokens} tokens > {self.MAX_PROMPT_TOKENS} limit",
                data={"before_tokens": total_tokens, "limit": self.MAX_PROMPT_TOKENS},
            )

        # --- Layer 1: Truncate individual file content blocks ---
        file_blocks = list(re.finditer(self.FILE_BLOCK_RE, prompt))
        compacted = prompt
        files_truncated = 0
        tokens_saved = 0

        for match in reversed(file_blocks):  # process largest files first
            content = match.group("content")
            content_tokens = self._estimate_tokens(content)
            if content_tokens <= self.MAX_TOKENS_PER_FILE:
                continue

            # Truncate to max tokens, keeping the head (setup/imports are usually at top)
            char_budget = self.MAX_TOKENS_PER_FILE * 3 - len(self.TRUNCATION_MARKER)
            truncated = content[:char_budget] + self.TRUNCATION_MARKER
            compacted = compacted[:match.start("content")] + truncated + compacted[match.end("content"):]
            tokens_saved += content_tokens - self._estimate_tokens(truncated)
            files_truncated += 1

        total_tokens = self._estimate_tokens(compacted) + sys_tokens
        if total_tokens <= self.MAX_PROMPT_TOKENS:
            if self.logger:
                self.logger.info(
                    "coding_prompt_compact_done",
                    f"Layer 1 truncation: {files_truncated} file(s) truncated, "
                    f"saved ~{tokens_saved} tokens, final={total_tokens}",
                    data={"files_truncated": files_truncated, "tokens_saved": tokens_saved, "after_tokens": total_tokens},
                )
            return compacted

        # --- Layer 2: Drop oldest file content blocks ---
        file_blocks = list(re.finditer(self.FILE_BLOCK_RE, compacted))
        files_dropped = 0
        tokens_saved_layer2 = 0

        # Drop from oldest (earliest in prompt) to newest
        for match in file_blocks:
            full_block = match.group(0)
            block_tokens = self._estimate_tokens(full_block)
            path = match.group("path").strip()
            placeholder = f"[File {path} omitted for context limit — use Read if needed]\n"
            compacted = compacted[:match.start()] + placeholder + compacted[match.end():]
            tokens_saved_layer2 += block_tokens - self._estimate_tokens(placeholder)
            files_dropped += 1

            total_tokens = self._estimate_tokens(compacted) + sys_tokens
            if total_tokens <= self.MAX_PROMPT_TOKENS - self.COMPACT_BUFFER_TOKENS:
                break

        if self.logger:
            self.logger.info(
                "coding_prompt_compact_done",
                f"Layer 2 drop: {files_dropped} file(s) dropped, "
                f"Layer 1 truncated {files_truncated}, final={total_tokens}",
                data={
                    "files_truncated": files_truncated,
                    "files_dropped": files_dropped,
                    "tokens_saved_l1": tokens_saved,
                    "tokens_saved_l2": tokens_saved_layer2,
                    "after_tokens": total_tokens,
                },
            )

        total_tokens = self._estimate_tokens(compacted) + sys_tokens
        if total_tokens <= self.MAX_PROMPT_TOKENS:
            return compacted

        # --- Layer 3: Last-resort hard truncation of the entire prompt ---
        # Keep head (instructions are usually at the top) and tail (most recent context)
        char_budget = self.MAX_PROMPT_TOKENS * 3
        head = compacted[:char_budget // 2]
        tail = compacted[-char_budget // 2:] if len(compacted) > char_budget else ""
        summary = (
            "[Prompt truncated for context limit. "
            "Key instructions preserved at top; recent context at bottom.]\n\n"
        )
        compacted = summary + head + "\n\n[... middle content omitted ...]\n\n" + tail

        total_tokens = self._estimate_tokens(compacted) + sys_tokens
        if self.logger:
            self.logger.warning(
                "coding_prompt_compact_hard",
                f"Layer 3 hard truncation applied, final={total_tokens}",
                data={"after_tokens": total_tokens, "files_truncated": files_truncated, "files_dropped": files_dropped},
            )
        return compacted

    def _note_output_line(self, line: str, when: float) -> None:
        """Record the line the child wrote, for the heartbeat.

        The sub-agent watchdog (``server.py::_handle_stuck_sub_agent``)
        tells an active sub-agent -- still streaming tool calls, still
        printing -- from a wedged one by how long ago something was
        printed. Without this mirror the watchdog only saw
        ``SubAgentHandle.last_progress_ts`` -- which the sub-agent only
        touches on stage transitions -- so a 12-minute pytest re-run
        inside one attempt looked "stale" and got killed.

        The line is kept as well as the moment: the heartbeat carries
        operator-visible progress, and a timestamp alone says that
        something happened without saying what.

        Args:
            line: The line, as the child wrote it.
            when: The moment it arrived.
        """
        self._last_output_ts = when
        self._last_output_line = line[:400]

    def _graceful_shutdown(self, process: Any) -> None:
        """Three-phase shutdown: stdin EOF → wait → SIGTERM group → SIGKILL group.

        Both escalation signals go through ``kill_process_group``, i.e.
        they reach the *whole* process group.  The earlier version
        escalated with ``process.kill()``, which signals only the lead
        process: its children survived the shutdown and the group was
        left running.  The lead process is in the group too (it is
        spawned with ``start_new_session=True``), so the group kill
        subsumes the direct kill.

        The child belongs to the runner, but the shutdown is still
        this module's: the credential on disk may only be replaced
        once the child is gone, so the reap has to happen before the
        dispatch moves on -- and the dispatch is the only place that
        knows when that is.
        """
        # Phase 1: close stdin to signal EOF
        try:
            process.stdin.close()
        except Exception:
            pass

        # Wait for graceful exit
        try:
            process.wait(timeout=self.GRACEFUL_STOP_TIMEOUT)
            return
        except subprocess.TimeoutExpired:
            # Still alive after the grace period → escalate below.
            pass
        except Exception:
            # Unknown wait failure. This is a best-effort cleanup called
            # from ``finally`` blocks, so the error is swallowed rather
            # than allowed to escape and replace the real one — but the
            # escalation still runs, because the process' fate is
            # exactly what is unknown here.
            pass

        # Phase 2: SIGTERM the entire process group. The helper waits
        # for the process and answers its exit code; ``None`` means it is
        # still alive, so we escalate. It also swallows
        # ``ProcessLookupError`` for a group that is already gone — which
        # is reported the same way, so a vanished group still gets the
        # SIGKILL attempt below.
        try:
            reaped = kill_process_group(process, sig=signal.SIGTERM) is not None
        except Exception:
            reaped = False
        if reaped:
            return

        # Phase 3: SIGKILL the entire process group (last resort).
        try:
            kill_process_group(process, sig=signal.SIGKILL)
        except Exception:
            pass

    def cleanup(self) -> None:
        """Kill any in-flight subprocess and clean up resources.

        Safe to call multiple times. Used by agent finally blocks and
        server shutdown handlers to prevent orphaned claude processes.
        """
        with self._process_lock:
            proc = self._current_process
            self._current_process = None
        # 2026-10-26 — the tool no longer owns a live dispatch: it has
        # just taken the child away from ``_current_process`` and is
        # about to kill it. Leaving it in the registry would make a
        # concurrent stop try to stop the same child a second time.
        unregister_live_dispatch(self)
        if proc is not None and proc.poll() is None:
            self._graceful_shutdown(proc)

    # ================================================================
    # M1 path for query(): identical retry / fallback semantics to
    # ``_query_json_internal`` (lines 2023-2108), but driven directly
    # from ``_run_claude_interactive`` instead of the legacy
    # (the legacy ``_run_claude`` --print path was deleted; the ``_run_claude_interactive``
    #
    # One-shot per call *unless the caller opts in*: ``session_id=None``
    # (no resume), so retries always start a fresh conversation and every
    # ``query()`` caller that does not bind a handle is unaffected. A
    # caller that wants multi-turn resume semantics asks for them with
    # ``query_in_session(tool, JsonSession(), ...)`` — the interview's
    # per-turn conversation is the first such caller — and the handle is
    # read at the top of this function rather than in the signature.
    # ================================================================
    def _record_llm_call(
        self,
        *,
        session_id: Optional[str],
        scene: Optional[str],
        ok: bool,
        meta: Optional[Dict[str, Any]] = None,
        error: Optional[str] = None,
    ) -> None:
        """Record one LLM call attempt in the per-plan usage registry.

        Never raises: the registry is a logging side channel and must
        not break a dispatch (see ``usage_registry.record_llm_call``).
        """
        meta = meta or {}
        try:
            _record_usage_entry(
                session_id=session_id,
                scene=scene or self.scene,
                provider=getattr(self, "current_call_provider", None),
                model=getattr(self, "current_call_model", None),
                ok=ok,
                usage=meta.get("usage"),
                cost_usd=meta.get("total_cost_usd"),
                num_turns=meta.get("num_turns"),
                duration_ms=meta.get("duration_ms"),
                error=error,
            )
        except Exception:
            pass

    # -- the wall cap (2026-11-01) ---------------------------------------

    def kill_in_flight_dispatch(self, reason: str = "wall_cap_expired") -> bool:
        """End the in-flight dispatch: kill the process group it owns.

        This is THE one action that ends a dispatch that is still
        running.  Two callers need it — the wall-cap reporter, whose
        timer fires when a query outstays its ceiling, and the
        verification layer's outer cap, which used to log and hand the
        VP to the summarizer while the CLI kept running (and then
        unregistered the only handle that could reach it).

        Returns True when a process group was killed, False when there
        was nothing to kill — no process, or a process that had already
        exited.  The difference matters: killing a corpse is not a
        kill, and the caller has to be able to tell "the dispatch was
        ended" from "there was nothing to end".

        ``reason`` names WHY the dispatch was ended; it rides along in
        the log so the operator can tell a wall-cap expiry from an
        outer-cap expiry without reading the code.  The default names
        the case this action was born for — the query wall cap — and
        every other caller says its own reason out loud.
        """
        with self._process_lock:
            proc = self._current_process
        if proc is None:
            self._log_dispatch_kill(reason, False, None)
            return False
        try:
            already_gone = proc.poll() is not None
        except Exception:
            already_gone = False
        if already_gone:
            with self._process_lock:
                if self._current_process is proc:
                    self._current_process = None
            self._log_dispatch_kill(reason, False, proc)
            return False
        try:
            # ``wait_timeout=0``: the reporter's thread runs this, and a
            # thread that waits five seconds for a corpse is a thread
            # that cannot report the timeout on time.
            kill_process_group(proc, wait_timeout=0)
        except Exception:
            pass
        with self._process_lock:
            if self._current_process is proc:
                self._current_process = None
        self._log_dispatch_kill(reason, True, proc)
        return True

    def _log_dispatch_kill(
        self, reason: str, killed: bool, proc: Any,
    ) -> None:
        """Say in the log that an in-flight dispatch was ended.

        A kill nobody can see is a kill nobody can audit: the process
        ledger records the signals the ROUND cleanup sent, and this
        line is what tells the operator which dispatch died and why.
        Never fatal — a logger that raises must not take the kill path
        down with it.
        """
        if self.logger is None:
            return
        try:
            pid = getattr(proc, "pid", None)
            self.logger.info(
                "coding_query_dispatch_killed",
                f"in-flight dispatch ended (killed={killed} reason={reason or 'unspecified'})",
                data={
                    "killed": killed,
                    "reason": reason or "unspecified",
                    "pid": pid,
                    "scene": self.scene,
                },
            )
        except Exception:
            pass

    def _query_wall_timeout_error(self) -> Optional["HardTimeoutError"]:
        """The failure for a wall-cap expiry, or ``None``.

        ``None`` when the dispatch is not under a cap, or when the cap
        has not expired.  A ``HardTimeoutError`` when it has: that is
        the class the verification layer routes into auto-split, and
        the one the provider-fallback path must NOT swallow (retrying
        on another provider does not make a query that outstayed its
        ceiling any shorter).
        """
        reporter = self._current_query_reporter
        if reporter is None or not reporter.wall_timeout_fired:
            return None
        cap = reporter.wall_cap_seconds or 0.0
        return HardTimeoutError.for_wall_cap(
            cap, reporter.wall_timeout_elapsed,
        )

    def _run_interactive_resilient(
        self,
        prompt: str,
        system_instruction: Optional[str],
        *,
        session_id: Optional[str],
        resume: bool,
        excluded_providers: Optional[list],
        total_timeout: Optional[int],
        allowed_tools: Optional[list],
        scene: Optional[str],
        fresh_session_on_retry: bool = True,
        fresh_prompt: Optional[str] = None,
        permission_mode: Optional[str] = None,
        required_tools: Optional[list] = None,
        required_skills: Optional[list] = None,
    ) -> tuple:
        """``_run_claude_interactive`` with a fresh-session retry on empty output.

        Only :class:`EmptyResponseError` is retried here, and the retry
        intentionally uses a **new** session id with ``resume=False``.
        That is the whole point of separating this error from the parse
        failures: an empty reply means the session never produced
        anything, so ``--resume``-ing it is guaranteed to fail (measured
        at ~0.4s, ``Invalid session ID``). The 2026-09-17 round-2
        repair-generation failure burned its one built-in retry exactly
        that way.

        Everything else (timeout, API error, hard timeout) propagates
        untouched so the existing provider-fallback handlers keep
        owning those cases.

        Callers that need a *format* retry (parse failed on non-empty
        prose) still do their own ``--resume`` follow-up; this helper is
        orthogonal to that and only guards the empty case.

        ``fresh_prompt`` is the task book for the fresh-session retry:
        the new session has no history, so a continuation cue
        (:data:`RESUME_CONTINUATION_PROMPT`) describes a conversation it
        cannot see and the sub-agent is left guessing the task. When it
        is supplied, the retry that opens the new session sends it
        instead of the caller's prompt. It applies to the fresh-session
        retry only — a resumed retry (``fresh_session_on_retry=False``)
        still sends the caller's prompt, because that session does hold
        the turn the cue refers to.

        **The two paths, and why they differ.** There are two kinds of
        retry here, and they are not the same thing:

        * **The claude path continues ONE conversation.** Its retry
          resumes the session that is already there, so the prompt that
          made sense in that conversation still makes sense: the
          continuation cue still describes a turn the model can see.
        * **The mcode path moves to ANOTHER ACCOUNT.** An account has
          its own store, so the conversation the refusal happened in is
          not the conversation the retry runs in. The rotation opens a
          new conversation, which has no history — so the continuation
          cue would describe a conversation that does not exist, and
          the model would be left guessing what the task was. The task
          book travels with the retry, exactly as it travels with the
          fresh-session retry of the empty-response path.

        The rotation has a budget of its own, written down
        (:data:`MAX_MCODE_QUOTA_RETRIES` and
        :data:`MCODE_QUOTA_RETRY_BACKOFF_SEC`), so the bound on its
        retries is a decision of this policy rather than an accident of
        how many accounts the machine happens to have.
        """
        sent_prompt = prompt
        # 2026-10-23: the backend this dispatch drives. Every dispatch
        # kind reaches the spawn through this helper — the plain text
        # query, the JSON query, the sub-agent query, the retry that
        # follows an unusable answer and the recovery that re-opens a
        # session — so this is where the harness is read: from the
        # process's single answer, and the same object every time.
        harness = current_harness()

        # 2026-12-14 — the MiniMax refusal type is named here, and the
        # import is deferred for the reason given in
        # ``_takes_settings_file``: the module keeps the adapters out
        # of its import graph. The module is cached after the first
        # import, so the cost after that is a lookup.
        from harness.mcode import McodeQuotaFailure

        attempt = 0
        quota_attempt = 0
        while True:
            try:
                result_text, resolved_session_id, result_meta = self._run_claude_interactive(
                    sent_prompt,
                    system_instruction,
                    session_id=session_id,
                    resume=resume,
                    excluded_providers=excluded_providers,
                    total_timeout=total_timeout,
                    allowed_tools=allowed_tools,
                    scene=scene,
                    harness=harness,
                    permission_mode=permission_mode,
                    required_tools=required_tools,
                    required_skills=required_skills,
                    # 2026-10-26 — this is the answer API: it asks one
                    # question and wants one answer, and the terminal
                    # envelope is that answer on every backend. The
                    # run's conversation is not what it came for, so a
                    # run that carried only its envelope is a run that
                    # worked — and the dispatch is told so instead of
                    # refusing it.
                    conversation=False,
                )
                self._record_llm_call(
                    session_id=resolved_session_id,
                    scene=scene,
                    ok=True,
                    meta=result_meta,
                )
                return result_text, resolved_session_id
            except VerificationCancelled:
                # 2026-10-22 — the operator stopped this plan. The
                # dispatch is over and must not be retried: a retry
                # would spend another provider's tokens on a round the
                # operator asked to stop, and would keep the process
                # alive that the stop just killed. Nothing is recorded
                # either — a cancelled dispatch is not a failed one, and
                # the usage registry is where "this round failed" is
                # written down.
                raise
            except McodeQuotaFailure as exc:
                # 2026-12-14 — a MiniMax account refused because its
                # budget is gone. This is not the claude capacity
                # failure: the account that ran out is not the
                # provider, and the answer is another account rather
                # than another minute. The rotation is therefore made
                # here, in the retry policy, and the run is retried on
                # the account it names.
                #
                # A cancelled dispatch is not retried here either: a
                # rotation would spend another account's budget on a
                # round the cancellation already ended.
                if _dispatch_cancelled(_dispatch_plan_id()):
                    _raise_if_cancelled(
                        _dispatch_plan_id(), "the dispatch was in flight",
                    )
                self._record_llm_call(
                    session_id=session_id,
                    scene=scene,
                    ok=False,
                    error="mcode_quota",
                )
                # 2026-12-18 — the budget of this path is written down
                # (MAX_MCODE_QUOTA_RETRIES), the way the empty-response
                # path's is. The bound used to be the account pool,
                # which is a fact about the machine rather than a
                # decision of this policy: the same refusal could be
                # retried twice on one machine and twenty times on the
                # next.
                if quota_attempt >= self.MAX_MCODE_QUOTA_RETRIES:
                    logger.warning(
                        "[MCODE QUOTA RETRY %d/%d] account=%s reason=%s "
                        "— the refusal is the answer",
                        quota_attempt,
                        self.MAX_MCODE_QUOTA_RETRIES,
                        exc.profile,
                        exc.kind,
                    )
                    raise
                quota_attempt += 1
                backoff = self.MCODE_QUOTA_RETRY_BACKOFF_SEC * quota_attempt
                # The rotation raises when there is no account left,
                # and that failure is the final answer: it is not
                # caught here, so it reaches the caller instead of
                # being retried forever.
                #
                # The rotation and its audit event live in ONE place
                # (see ``_rotate_mcode_account_and_record``), because
                # the resume path answers the same refusal the same
                # way: two copies of the event are two answers to
                # "which account ran this", and the second one is the
                # one that drifts.
                rotated = _rotate_mcode_account_and_record(
                    harness,
                    exc,
                    audit_logger=self.logger,
                    attempt=quota_attempt,
                    max_retries=self.MAX_MCODE_QUOTA_RETRIES,
                    backoff_sec=backoff,
                )
                # The conversation belongs to the account that refused:
                # the next account has its own store, so the retry
                # opens a new conversation rather than resuming one
                # that the new account cannot see.
                resume = False
                # 2026-12-18 — and a new conversation has no history, so
                # the prompt that made sense in the old one — the
                # continuation cue — describes a conversation the new
                # account cannot see. The model would be left guessing
                # what the task was, and a model guessing may answer a
                # different question than the one it was asked. The
                # task book travels with the retry, the same way it
                # travels with the fresh-session retry of the
                # empty-response path.
                #
                # This is the difference between the two retry paths,
                # written down where it is acted on: the claude path
                # continues ONE conversation and may keep its prompt;
                # the mcode path moves to ANOTHER ACCOUNT, and therefore
                # to another conversation, and has to be given the whole
                # task again.
                if fresh_prompt is not None:
                    sent_prompt = fresh_prompt
                time.sleep(backoff)
            except EmptyResponseError as exc:
                # 2026-10-22 — an empty reply on a cancelled plan is a
                # cancellation, not an empty reply. The empty-response
                # retry below would dispatch again, which is exactly
                # what a stop forbids.
                if _dispatch_cancelled(_dispatch_plan_id()):
                    _raise_if_cancelled(
                        _dispatch_plan_id(), "the dispatch was in flight",
                    )
                # 2026-11-01 — an empty reply from a dispatch the WALL
                # CAP killed is not an empty reply: it is the cap. The
                # retry below would dispatch again on a fresh session,
                # and that dispatch would outlive the ceiling too — the
                # cap is enforced by the reporter, which has already
                # stopped watching. So the cap's own failure is raised
                # here, and it is not retried.
                wall_exc = self._query_wall_timeout_error()
                if wall_exc is not None:
                    raise wall_exc from exc
                # Session never produced anything — CC Switch will have
                # no rows for it either; record it so the cross-check
                # can distinguish "dead session" from "scanner lag".
                self._record_llm_call(
                    session_id=session_id,
                    scene=scene,
                    ok=False,
                    error="empty_response",
                )
                if attempt >= self.MAX_EMPTY_RESPONSE_RETRIES:
                    raise
                attempt += 1
                backoff = self.EMPTY_RESPONSE_RETRY_BACKOFF_SEC * attempt
                logger.warning(
                    "[EMPTY RESPONSE RETRY %d/%d] provider=%s returncode=%s "
                    "elapsed=%.1fs — retrying on a %s session in %.0fs "
                    "(resume would target a session that never existed). stderr=%r",
                    attempt, self.MAX_EMPTY_RESPONSE_RETRIES,
                    exc.provider, exc.returncode, exc.elapsed_sec,
                    "FRESH" if fresh_session_on_retry else "resumed",
                    backoff, exc.stderr[:200],
                )
                if self.logger:
                    self.logger.warning(
                        "coding_empty_response_retry",
                        f"[{attempt}/{self.MAX_EMPTY_RESPONSE_RETRIES}] empty reply "
                        f"from {exc.provider} (returncode={exc.returncode}); "
                        f"retrying with a "
                        f"{'fresh' if fresh_session_on_retry else 'resumed'} "
                        f"session in {backoff:.0f}s",
                        data={
                            "attempt": attempt,
                            "max_retries": self.MAX_EMPTY_RESPONSE_RETRIES,
                            "provider": exc.provider,
                            "returncode": exc.returncode,
                            "backoff_sec": backoff,
                            "fresh_session": fresh_session_on_retry,
                        },
                    )
                time.sleep(backoff)
                if fresh_session_on_retry:
                    # The session we asked for never existed, so a new
                    # uuid (and never a resume) is the only retry that
                    # can succeed.
                    session_id = str(uuid.uuid4())
                    resume = False
                    if fresh_prompt is not None:
                        # The new session has no history: a continuation
                        # cue would point at a conversation it cannot
                        # see, so the task book travels with the retry
                        # instead of the cue.
                        sent_prompt = fresh_prompt
                # else: the session DOES exist (attempt 1 replied with
                # unparseable prose), so keep resuming it — a fresh
                # session would throw away the conversational context
                # the follow-up hint depends on.
            except Exception as exc:
                # 2026-10-22 — the dispatch was killed by the operator's
                # stop and the failure surfaced as an ordinary error
                # (the ``ApiError`` the read loop raises leaves the
                # function before the cancellation check below the read
                # loop can run). Say so here, where the retry policy
                # lives: a cancelled dispatch is re-raised as a
                # cancellation, is not recorded as a failure, and is not
                # retried.
                if _dispatch_cancelled(_dispatch_plan_id()):
                    _raise_if_cancelled(
                        _dispatch_plan_id(), "the dispatch was in flight",
                    )
                # Timeouts, ApiError, HardTimeoutError, … — record the
                # failed attempt (the session may still exist and CC
                # Switch may have partial rows for it) and re-raise so
                # the existing provider-fallback handlers keep owning
                # the retry policy.
                self._record_llm_call(
                    session_id=session_id,
                    scene=scene,
                    ok=False,
                    error=type(exc).__name__,
                )
                raise

    def _session_mapping(self):
        """The mapping for the plan this dispatch belongs to, if any.

        The mapping lives in the plan's own directory, next to the
        plan's other per-plan state, because that is the boundary a
        later process can find: the run that opens a conversation and
        the run that continues it are not the same process.

        Returns:
            The mapping, or ``None`` when this dispatch belongs to no
            plan, or the plan's directory is not there. A mapping file
            is never a reason to *create* a plan directory.
        """
        return plan_session_map(_dispatch_plan_id())

    def _register_session_mapping(
        self, pinned: Optional[str], observed: Optional[str]
    ) -> Optional[str]:
        """Record the conversation a create really opened.

        Two ids answer to the same question — "which conversation is
        this?" — and a backend that cannot be asked to create a
        conversation under a chosen id makes them two different things.
        The **pinned** key is the caller's own stable handle on the
        work (a uuid5 of the plan and the task, so the same task
        always looks up the same entry); the **observed** id is the
        conversation the CLI really created, and only the CLI knows it.
        The mapping between them is what makes a resume possible at
        all.

        The registration is on disk before this returns, so the caller
        may hand the observed id on as soon as the call is done. The
        order is the whole point: a crash *after* the registration can
        only leave a conversation nobody references, while handing the
        id out before it was recorded leaves an observed id that no
        later process can resolve back to a conversation.

        A backend that honoured the pinned id has no two ids to map,
        and nothing is written for it.

        Args:
            pinned: The key the caller pinned.
            observed: The id the conversation really has.

        Returns:
            The observed id, so the caller can hand it on.

        Raises:
            OSError: The mapping could not be written. It is raised
                rather than swallowed: a caller that cannot record the
                mapping must not go on to hand out an id that no later
                process could resolve back to a conversation.
        """
        if not pinned or not observed or pinned == observed:
            # The backend honoured the pinned id: it *is* the session,
            # and there is nothing to map.
            return observed
        session_map = self._session_mapping()
        if session_map is None:
            # No plan, or no plan directory: there is nowhere to keep
            # the mapping, and a mapping file is never a reason to
            # create a plan directory.
            return observed
        try:
            session_map.register(pinned, observed)
        except ValueError:
            # The id is not one this backend mints (a claude session id
            # is a uuid), so there is nothing a ``--session`` could be
            # given. The pinned id stays the name of the session.
            logger.warning(
                "[SESSION MAP] %r is not a mappable session id; the "
                "pinned id %r stays the name of the session",
                observed, pinned,
            )
            return observed
        if self.logger:
            self.logger.info(
                "coding_session_mapping_registered",
                f"recorded the session the CLI minted for {pinned}",
                data={
                    "pinned_session_id": pinned,
                    "observed_session_id": observed,
                },
            )
        return observed

    def _mapped_session(self, pinned: Optional[str]) -> Optional[str]:
        """The conversation the mapping names for ``pinned``, if any.

        ``None`` means "this mapping does not exist": the task has never
        opened a conversation, or the mapping was lost. The caller turns
        that into an explicit create; it must never resolve the miss to
        some *other* conversation, because a resume that silently
        continues the wrong session is worse than one that starts a new
        one.

        Args:
            pinned: The key the caller pinned.

        Returns:
            The id of the conversation the key stands for, or ``None``.
        """
        if not pinned:
            return None
        session_map = self._session_mapping()
        if session_map is None:
            return None
        return session_map.lookup(pinned)

    def _resume_or_fresh_session(
        self,
        *,
        prev_session_id: str,
        resume_prompt: str,
        fresh_prompt: str,
        system_instruction: Optional[str],
        excluded_providers: Optional[list],
        total_timeout: Optional[int],
        allowed_tools: Optional[list],
        scene: Optional[str],
        fallback_on_capacity_error: bool = True,
        permission_mode: Optional[str] = None,
        required_tools: Optional[list] = None,
        required_skills: Optional[list] = None,
    ) -> tuple:
        """Re-open ``prev_session_id`` where the previous attempt left off.

        This is the provider-switch path: the last attempt died on one
        provider and the retry runs on another. The conversation is
        worth keeping — the sub-agent may be minutes into reading
        files, running a test suite or editing files, and restarting
        the task from nothing pays for all of that work twice — so the
        retry resumes rather than re-sends.

        ``--resume`` is best-effort and has no guarantee: the session
        may never have been created (a provider that stalls before its
        first token writes no transcript at all), may have been pruned,
        or may be malformed. The CLI separates those cheaply — a
        session that produced output re-opens and the model picks the
        task back up, while a session that produced none fails at once
        — but neither outcome is allowed to take the dispatch down. A
        resume that cannot be honoured degrades to the fresh-session
        call it replaces, which is what would have happened anyway, and
        says so in the log so the degradation is visible rather than
        silent.

        ``fallback_on_capacity_error=False`` turns that degradation off
        for the errors that are the PROVIDER's doing: a capacity error
        is raised instead of being answered with a second dispatch.
        The rate-limit backoff needs that, because its question is
        "what did the provider say this time?" and a fallback would
        answer it with a fresh session and the whole prompt re-sent —
        to a provider that has just refused. That question has to be
        asked of ONE dispatch, or the backoff counts refusals it never
        received. An error that is NOT the provider's doing still
        degrades: a session that cannot be re-opened is exactly what
        the fallback is for.

        A MiniMax account failure is not one of those: it is an
        ACCOUNT's failure, and the ladder below gives it its own tier.
        An exhausted account pool is the final answer and is passed up
        untouched, the same way a hard quota cap is; a refusal is
        answered by moving the dispatch onto the next account — the
        same rotation the direct path makes — and the work travels
        with it, because the next account keeps its own conversations.

        Returns the same ``(text, session_id)`` pair as
        ``_run_interactive_resilient``. On the fallback path the id is
        the NEW session, so a caller that goes on to retry keeps
        pointing at a session that actually exists.
        """
        # 2026-10-25 — the conversation to re-open. The caller handed
        # over a key, and the key is not always the name of a
        # conversation: a backend that mints the id of every
        # conversation itself cannot re-open one under a key the caller
        # chose. The mapping is what says which conversation the key
        # stands for, so it is read BEFORE the resume is attempted.
        #
        # A miss is not a failure. It means this key has never opened a
        # conversation (or the mapping was lost), and the resume below
        # finds out what the backend makes of the key itself: a backend
        # that can honour it resumes it, and a backend that cannot
        # says so, which is the degradation this method audits.
        observed_session_id = self._mapped_session(prev_session_id)
        resume_session_id = observed_session_id or prev_session_id
        if observed_session_id and self.logger:
            self.logger.info(
                "coding_session_resumed",
                f"resuming the conversation the mapping names for "
                f"{prev_session_id}",
                data={
                    "pinned_session_id": prev_session_id,
                    "observed_session_id": observed_session_id,
                },
            )
        # 2026-12-20 — the MiniMax failures get their own tier in the
        # ladder below. The import is deferred for the reason given in
        # ``_takes_settings_file``: the module keeps the adapters out of
        # its import graph.
        from harness.mcode import McodeProfileExhausted, McodeQuotaFailure

        try:
            return self._run_interactive_resilient(
                resume_prompt,
                system_instruction,
                session_id=resume_session_id,
                resume=True,
                excluded_providers=excluded_providers,
                total_timeout=total_timeout,
                allowed_tools=allowed_tools,
                scene=scene,
                permission_mode=permission_mode,
                required_tools=required_tools,
                required_skills=required_skills,
                # 2026-11-08 — the resume can come back EMPTY, and the
                # empty-response retry then opens a NEW session. That
                # session has no history, so the continuation cue it
                # would otherwise be sent describes a conversation it
                # cannot see, and the sub-agent is left guessing the
                # task — which for a verification round means it may
                # answer a different verification point than the one it
                # was given. The task book travels with the retry.
                fresh_prompt=fresh_prompt,
            )
        except HardTimeoutError:
            # The resumed session is fine; the provider is slow. That is
            # the caller's existing timeout routing (auto-split, next
            # provider), not a resume failure — do not mask it as one.
            raise
        except VerificationCancelled:
            # 2026-10-22 — the operator stopped the plan. The fallback
            # below is a RETRY (the same work, in a fresh session), and
            # a cancelled dispatch must not be retried: the stop killed
            # the subprocess on purpose, and running the same work again
            # on another provider is exactly what a stop request forbids.
            raise
        except SessionIdNotResumable as exc:
            # 2026-10-25 — the backend cannot re-open the conversation
            # this id names. That is not a provider failure and not a
            # transport failure: it is the answer to "which
            # conversation is this?", and the answer is "not one I can
            # re-open". The fresh-session fallback below is for a
            # provider that could not serve the call; it must not
            # answer this question, because it would swap the task
            # into a *random* conversation and record nothing about
            # the swap.
            #
            # The key is kept. It is the caller's handle on the work,
            # and a later round that holds the key has to find the
            # conversation this task opened — so the new one is
            # recorded under the same key, and the degradation is
            # audited rather than silent.
            return self._degraded_create(
                pinned_session_id=prev_session_id,
                fresh_prompt=fresh_prompt,
                system_instruction=system_instruction,
                excluded_providers=excluded_providers,
                total_timeout=total_timeout,
                allowed_tools=allowed_tools,
                scene=scene,
                error=exc,
                permission_mode=permission_mode,
                required_tools=required_tools,
                required_skills=required_skills,
            )
        except HarnessConfigError:
            # 2026-10-25 — a configuration problem is not a provider
            # problem. The fallback below answers a provider that could
            # not serve the call; it must not answer a
            # misconfiguration (a model that names no provider, an MCP
            # configuration that is not JSON) with a second dispatch,
            # which would hide the misconfiguration behind a
            # successful-looking run.
            raise
        except QuotaWaitExhausted:
            # 2026-10-24 — the fleet is at a hard cap and the wait is
            # over. This is NOT a resume failure: it is the final
            # answer, and the fallback below would swallow it — it
            # would read the escalation as "the resume did not work"
            # and answer with a fresh session and the whole prompt
            # re-sent, to a provider that has already said it has no
            # budget. So the signal is passed up untouched, the same
            # way a hard timeout and a cancellation are.
            raise
        except McodeProfileExhausted:
            # 2026-12-20 — there is no MiniMax account left to run on.
            # This is the final answer, the same way a hard quota cap
            # is. The fallback below would read it as "the resume did
            # not work" and answer it with a second dispatch — and the
            # binding never moved, so that dispatch runs on the very
            # account that has just refused. The signal is passed up
            # untouched, naming the account that is missing.
            raise
        except McodeQuotaFailure as exc:
            # 2026-12-20 — a MiniMax account refused because its budget
            # is gone. This is NOT the claude capacity failure: the
            # account that ran out is not the provider, and the answer
            # is another account rather than another minute. The
            # fallback below would answer it with a second dispatch on
            # the account that just refused — the work sent again to an
            # account with no budget — so the dispatch moves onto the
            # next account instead, the same rotation the direct path
            # makes, and the rotation is recorded the same way.
            #
            # The work travels with it: the next account keeps its OWN
            # conversations, so the conversation the refusal happened in
            # is not the conversation the retry runs in. The retry
            # opens a new one and the task book goes with it.
            #
            # ``fallback_on_capacity_error`` does not apply here: that
            # knob is about the PROVIDER saying no, and about a caller
            # counting those refusals. An account refusal is answered
            # with another account, and it is never counted as a
            # provider refusal — the agent's capacity wait only ever
            # sees the claude ``ApiError``.
            #
            # The rotation is reported with the same bound the direct
            # path reports: this step is the first rotation of the
            # refusal chain, and the retry it hands the work to runs
            # the policy's own budget on the new account.
            backoff = self.MCODE_QUOTA_RETRY_BACKOFF_SEC
            _rotate_mcode_account_and_record(
                current_harness(),
                exc,
                audit_logger=self.logger,
                attempt=1,
                max_retries=self.MAX_MCODE_QUOTA_RETRIES,
                backoff_sec=backoff,
            )
            time.sleep(backoff)
            return self._run_interactive_resilient(
                fresh_prompt,
                system_instruction,
                session_id=str(uuid.uuid4()),
                resume=False,
                excluded_providers=excluded_providers,
                total_timeout=total_timeout,
                allowed_tools=allowed_tools,
                scene=scene,
                permission_mode=permission_mode,
                required_tools=required_tools,
                required_skills=required_skills,
                # The new account's conversation has no history, so a
                # continuation cue leaves the model guessing what the
                # task was. The task book travels with the retry.
                fresh_prompt=fresh_prompt,
            )
        except Exception as exc:
            if is_deterministic_local_error(exc):
                # 2026-10-23 — the LOCAL environment answered, not the
                # provider: the working directory is gone, is not a
                # directory, or cannot be entered. The fallback below is
                # a RETRY of the same prompt, and it would run in the
                # same broken directory and fail the same way — so the
                # dispatch is doubled and the real cause is buried under
                # a "retrying in a fresh session" log line. Raise it and
                # let the caller decide what to do about the machine.
                _log = getattr(self, "logger", None)
                if _log:
                    _log.warning(
                        "coding_deterministic_local_error",
                        f"deterministic local error while resuming session "
                        f"{prev_session_id} ({type(exc).__name__}); not "
                        f"retrying in a fresh session",
                        data={
                            "session_id": prev_session_id,
                            "resume": True,
                            "error": type(exc).__name__,
                            "error_detail": str(exc)[:500],
                            "provider": getattr(
                                self, "current_call_provider", None
                            ),
                            "excluded_providers": list(excluded_providers or []),
                            "scene": scene,
                            "fallback": "none",
                        },
                    )
                logger.warning(
                    "[DETERMINISTIC LOCAL ERROR] session=%s error=%s: %s — "
                    "not retrying in a fresh session",
                    prev_session_id, type(exc).__name__, str(exc)[:200],
                )
                raise
            if not fallback_on_capacity_error and is_capacity_error(exc):
                # The provider is the one saying no, and the caller is
                # counting the refusals. A fresh-session fallback would
                # answer with a second dispatch — the whole prompt
                # re-sent — so the count would be of refusals the
                # provider never gave. See the docstring.
                raise
            if self.logger:
                self.logger.warning(
                    "coding_resume_fallback",
                    f"could not resume session {prev_session_id} on "
                    f"{self.current_call_provider} ({type(exc).__name__}); "
                    f"retrying the same work in a fresh session",
                    data={
                        "session_id": prev_session_id,
                        "pinned_session_id": prev_session_id,
                        "observed_session_id": observed_session_id,
                        "resume": True,
                        "error": type(exc).__name__,
                        "error_detail": str(exc)[:500],
                        "provider": getattr(self, "current_call_provider", None),
                        "excluded_providers": list(excluded_providers or []),
                        "scene": scene,
                        "fallback": "fresh_session",
                    },
                )
            logger.warning(
                "[RESUME FALLBACK] session=%s provider=%s error=%s: %s — "
                "continuing in a fresh session",
                prev_session_id, getattr(self, "current_call_provider", None),
                type(exc).__name__, str(exc)[:200],
            )
            return self._run_interactive_resilient(
                fresh_prompt,
                system_instruction,
                session_id=str(uuid.uuid4()),
                resume=False,
                excluded_providers=excluded_providers,
                total_timeout=total_timeout,
                allowed_tools=allowed_tools,
                scene=scene,
            )

    def _degraded_create(
        self,
        *,
        pinned_session_id: str,
        fresh_prompt: str,
        system_instruction: Optional[str],
        excluded_providers: Optional[list],
        total_timeout: Optional[int],
        allowed_tools: Optional[list],
        scene: Optional[str],
        error: BaseException,
        permission_mode: Optional[str] = None,
        required_tools: Optional[list] = None,
        required_skills: Optional[list] = None,
    ) -> tuple:
        """Open a new conversation under the key the caller pinned.

        The key is kept, and the new conversation is recorded under it,
        so a later round that holds the key finds THIS conversation
        rather than starting from nothing again. The degradation is
        audited: a task that quietly continued in a new conversation is
        a task whose operator was told something the transcript does
        not say.

        Args:
            pinned_session_id: The key the caller pinned.
            fresh_prompt: The prompt the new conversation is opened with.
            system_instruction: The system prompt for the new dispatch.
            excluded_providers: Providers to skip on this call.
            total_timeout: The dispatch's own timeout.
            allowed_tools: The tools the dispatch may use.
            scene: The workflow scene of this dispatch.
            error: Why the resume could not be honoured.
            permission_mode: The permission the run is to act under.
            required_tools: The tools the task cannot be done without.
            required_skills: The skills the task cannot be done without.

        Returns:
            The same ``(text, session_id)`` pair as
            ``_run_interactive_resilient``.
        """
        text, used_sid = self._run_interactive_resilient(
            fresh_prompt,
            system_instruction,
            session_id=pinned_session_id,
            resume=False,
            excluded_providers=excluded_providers,
            total_timeout=total_timeout,
            allowed_tools=allowed_tools,
            scene=scene,
            permission_mode=permission_mode,
            required_tools=required_tools,
            required_skills=required_skills,
        )
        observed = self._register_session_mapping(pinned_session_id, used_sid)
        if self.logger:
            self.logger.warning(
                "coding_session_degraded_to_create",
                f"the session {pinned_session_id} names no conversation "
                f"this backend can re-open; the work continues in a new "
                f"conversation under the same key",
                data={
                    "pinned_session_id": pinned_session_id,
                    "observed_session_id": observed or used_sid,
                    "degraded_to_create": True,
                    "error": type(error).__name__,
                    "error_detail": str(error)[:500],
                    "provider": getattr(self, "current_call_provider", None),
                    "scene": scene,
                },
            )
        logger.warning(
            "[SESSION DEGRADED TO CREATE] pinned=%s observed=%s error=%s: %s",
            pinned_session_id, observed or used_sid,
            type(error).__name__, str(error)[:200],
        )
        return text, observed or used_sid or pinned_session_id

    def _query_internal_m1(self, prompt, system_instruction, timeout,
                           *, start_time, prompt_len,
                           retry_count=0, excluded_providers=None,
                           scene=None, resume_session=None,
                           required_skills=None):
        # Resolve a caller's reusable-session opt-in here, once, at the
        # entry, exactly as ``_query_json_internal`` does. An explicit
        # ``resume_session`` is the provider-fallback recursion below
        # and wins outright: that path is switching providers
        # mid-answer and must re-open the session that timed out, not
        # whatever session the caller's loop is holding. A handle bound
        # by ``query_in_session`` is the other case entirely — a loop's
        # next round, which is a *new* ask about the same subject — so
        # the two are kept apart here and dispatched differently below.
        session_handle = _JSON_SESSION.get()
        entry_resume = resume_session
        from_handle = entry_resume is None and session_handle is not None
        # A handle that carries a PINNED id but no live id yet is asking
        # for its session to be CREATED under that id, not re-opened: the
        # CLI's ``--session-id`` creates, its ``--resume`` re-opens, and
        # only the second one can fail on a session that does not exist
        # yet. Those are two different meanings of "the same session",
        # so ``JsonSession`` carries them in two fields — the pinned id
        # says which id a session should have, the live id says which
        # session to re-open.
        pinned_fresh: Optional[str] = None
        if entry_resume is None and session_handle is not None:
            entry_resume = session_handle.session_id
            if not entry_resume:
                pinned_fresh = getattr(
                    session_handle, "pinned_session_id", None,
                ) or None

        def _remember(sid: Optional[str]) -> None:
            """Hand the live session id back to the caller's loop.

            Written at every dispatch rather than once at the end, so a
            loop whose answer was unusable still has an id worth
            re-asking in — that session exists, and the loop exists
            precisely because the answer was no good.
            """
            if session_handle is not None and sid:
                session_handle.session_id = sid

        compacted_prompt = self._compact_prompt(prompt, system_instruction)
        if compacted_prompt != prompt and self.logger:
            self.logger.info(
                "coding_prompt_compacted",
                f"Prompt compacted from {prompt_len} to {len(compacted_prompt)} chars",
                data={"original_chars": prompt_len, "compacted_chars": len(compacted_prompt)},
            )

        if self.logger:
            self.logger.debug("coding_query_started",
                              f"Claude query started (prompt={prompt_len} chars, timeout={timeout}, mode=interactive)",
                              data={"tool": "claude", "prompt_len": prompt_len, "timeout": timeout,
                                    "model": self.model, "model_type": self.model_type, "mode": "interactive"})

        def _call(excluded=None, total_timeout=None, resume=False,
                   switch=False, fallback_on_capacity_error=True):
            """One dispatch of this prompt; returns the assistant text.

            ``resume=False`` opens a fresh session under a pinned id;
            ``resume=True`` re-opens the session the previous attempt
            was using. Either way ``pinned_session_id`` names the
            session this dispatch ran in, because the timeout handler
            below can only resume a session whose id it has.

            ``switch=True`` marks the dispatch as a *provider switch*
            rather than a *re-ask*. The two look alike from here — both
            re-open a session — but they differ in what the restored
            conversation already contains: a re-ask carries a prompt the
            transcript has never seen, while a switch carries the very
            prompt the failed attempt already sent. On the switch the
            prompt is therefore already in the conversation, and
            re-sending it would pay for the same tokens twice. The
            switch says "continue" and lets the transcript supply the
            ask; the re-ask says "here is the new request" and sends it.

            ``fallback_on_capacity_error=False`` says a resume refused
            by the PROVIDER must be reported as a failure rather than
            degraded into a fresh-session dispatch. The rate-limit
            backoff needs that: it is asking the provider a question,
            and the answer has to come from one dispatch.
            """
            nonlocal pinned_session_id
            if resume:
                if from_handle and not switch:
                    # Re-ask: the caller's loop ran here last round and
                    # the prompt has moved on since (the user's reply,
                    # the reason the last answer was rejected). Send the
                    # new ask alongside the restored conversation; the
                    # cut-off cue would both misdescribe the turn and
                    # drop what changed.
                    resume_prompt = RESUME_REASK_PROMPT + compacted_prompt
                else:
                    # Provider switch: the previous attempt died
                    # partway through this same ask, so resume its
                    # session rather than paying for the whole prompt
                    # again.
                    #
                    # 2026-11-08 (VP-028): the cue names no task, so the
                    # anchor — what this session is deciding — rides
                    # along with it. See ``_resume_anchor_suffix``.
                    resume_prompt = (
                        RESUME_CONTINUATION_PROMPT
                        + _resume_anchor_suffix(session_handle)
                    )
                text, used_sid = self._resume_or_fresh_session(
                    prev_session_id=pinned_session_id,
                    resume_prompt=resume_prompt,
                    fresh_prompt=compacted_prompt,
                    system_instruction=system_instruction,
                    excluded_providers=excluded,
                    total_timeout=total_timeout,
                    allowed_tools=None,
                    scene=scene,
                    fallback_on_capacity_error=fallback_on_capacity_error,
                    required_skills=required_skills,
                )
                if used_sid:
                    # A resume that fell back to a fresh session
                    # reports the new id — keep pointing at the
                    # session that exists rather than the dead one.
                    pinned_session_id = used_sid
                _remember(used_sid)
                return text
            # ``str(uuid4())``: ``--session-id`` rejects the 32-char
            # undashed ``uuid4().hex`` form with "Invalid session ID".
            # A pinned id wins over a random one: the caller chose it so
            # that the session this dispatch creates is the one a later
            # dispatch — in this process or the next — re-opens by name.
            pinned_key = pinned_fresh or str(uuid.uuid4())
            pinned_session_id = pinned_key
            text, _sid = self._run_interactive_resilient(
                compacted_prompt, system_instruction,
                session_id=pinned_session_id, resume=False,
                excluded_providers=excluded,
                total_timeout=total_timeout,
                allowed_tools=None,
                scene=scene,
                required_skills=required_skills,
            )
            # 2026-10-25 — a backend that mints the id of every
            # conversation it creates makes the pinned key and the
            # conversation two different ids, and only the CLI knows
            # which conversation it opened. The mapping is recorded
            # BEFORE the id is handed back, so a later dispatch that
            # holds the key can find this conversation instead of
            # starting a new one.
            #
            # A key that was invented here (the random uuid4) is not
            # recorded: no later process can look it up, so the entry
            # would be a line of litter in the mapping.
            observed = (
                self._register_session_mapping(pinned_key, _sid)
                if pinned_fresh
                else _sid
            )
            if observed:
                # The dispatch continues in the conversation that
                # really exists, so a provider switch resumes THAT one
                # rather than the key it asked with.
                pinned_session_id = observed
            _remember(observed or pinned_session_id)
            return text

        # The session this call will dispatch into. Pinning the id here
        # is what makes a provider switch resumable at all: without it
        # the CLI picks the id, the id is never returned on the failure
        # path, and the retry has nothing to resume.
        pinned_session_id = entry_resume or pinned_fresh or str(uuid.uuid4())

        try:
            if timeout is None:
                # 2026-10-22 — the execution phase arrives here with no
                # figure of its own: ``agent.py`` calls ``query`` without
                # a ``timeout``, so the task dispatch took THIS branch and
                # got neither layer of the cap. Layer 1 (the watcher
                # inside ``_run_claude_interactive``) measures SILENCE, so
                # a dispatch that keeps printing — thinking deltas, a live
                # pytest, a chatty tool — is never killed by it; and layer
                # 2 was installed only on the ``timeout is not None``
                # branch below, so the call ran inline and unbounded. A
                # wedged dispatch could hold its thread for ten hours.
                # ``HARD_WALL_CLOCK_TIMEOUT_SECONDS`` was written for
                # exactly this ceiling (2026-09-08) and nothing read it.
                # It is read now.
                #
                # The cap is spent on the clock's *work* time, so a quota
                # window this dispatch is parked on is not charged to it:
                # ``_run_claude_interactive`` parks the clock that
                # ``_dispatch_work_clock`` installs, and
                # ``_result_under_work_clock`` asks that clock how much is
                # left rather than counting wall time. A dispatch asleep
                # on somebody else's meter is not working.
                #
                # Usage-registry attribution (2026-09-21): the caller's
                # contextvars (plan/task binding) have to reach the worker
                # thread. ``executor.submit`` does NOT copy context by
                # default, and the copy is what keeps the attribution
                # readable inside the dispatch.
                _ctx = contextvars.copy_context()
                # 2026-11-02 (层六) — the executor is NOT used as a
                # context manager on this path.  ``ThreadPoolExecutor.
                # __exit__`` calls ``shutdown(wait=True)``, which blocks
                # until the worker thread finishes: the cap's own "this
                # call is over" moment was followed by an unbounded wait
                # for the worker to unwind.  Under load that wait is
                # what turned a 1s cap into an 18s call — the cap fired
                # on time and the call still took eighteen seconds to
                # come back.
                #
                # The worker is not waited for.  It is a thread running
                # the dispatch; the process group is killed on the
                # timeout path below, and how long the thread takes to
                # notice is not the caller's business — the caller's
                # budget has already been spent.
                executor = ThreadPoolExecutor(max_workers=1)
                try:
                    with _dispatch_work_clock(
                        self, self.HARD_WALL_CLOCK_TIMEOUT_SECONDS
                    ) as _budget:
                        future = executor.submit(
                            _ctx.run, _call, excluded_providers, None,
                            entry_resume is not None,
                        )
                        try:
                            # 2026-10-22 — same clock as the arm below: the
                            # wait spends work time, so a quota window this
                            # dispatch is parked on cannot eat the cap.
                            result = _result_under_work_clock(future, _budget)
                        except HardTimeoutError:
                            # Layer 1 fired (the subprocess went silent for
                            # ``DEFAULT_TOTAL_TIMEOUT``). It is already the
                            # error the auto-split routing wants, and it has
                            # to reach the caller untouched.
                            raise
                        except FuturesTimeoutError:
                            # Two different things arrive here and they do NOT
                            # get the same answer.
                            #
                            # The budget expired: the cap did its job, and the
                            # error is ``HardTimeoutError`` so the upper
                            # layers route it to auto-split. A plain
                            # ``TimeoutError`` here would be read as a
                            # provider outage and retried against the next
                            # provider instead.
                            #
                            # The dispatch raised a timeout of its OWN while
                            # the budget still had time in it — the idle
                            # watcher closing a silent pipe, say. That one is
                            # NOT a hard timeout and must keep travelling as
                            # the plain ``TimeoutError`` it was, because it
                            # is the provider-fallback signal and the outer
                            # arm below acts on it. The clock is what tells
                            # the two apart: a budget that ran out has no
                            # time left in it, and one that did not still
                            # has plenty.
                            if _budget.remaining() > 0.0:
                                raise
                            # The process group has to die before the
                            # call comes back — otherwise the CLI (and
                            # whatever it spawned) is still running and
                            # the "the call is over" is a lie.
                            with self._process_lock:
                                proc = self._current_process
                                self._current_process = None
                            pgid = _child_pgid(proc)
                            if proc is not None:
                                kill_process_group(proc)
                            # 2026-11-02: "killed" is a question, not
                            # an assumption.  The leader's exit says
                            # nothing about the group — the CLI's own
                            # children are in it — so the group is
                            # asked directly, and the answer goes into
                            # the verdict.
                            group_gone = _group_is_gone(pgid)
                            duration = int(time.monotonic() - start_time)
                            if self.logger:
                                self.logger.warning(
                                    "coding_query_hard_timeout",
                                    f"Claude query exceeded the "
                                    f"{self.HARD_WALL_CLOCK_TIMEOUT_SECONDS}s "
                                    f"hard cap",
                                    data={"timeout": self.HARD_WALL_CLOCK_TIMEOUT_SECONDS,
                                          "duration_sec": duration,
                                          "process_group_killed": group_gone})
                            error = HardTimeoutError.for_work_budget(
                                self.HARD_WALL_CLOCK_TIMEOUT_SECONDS,
                                float(duration),
                            )
                            # The verdict carries the kill outcome, so
                            # the layers above can tell "the cap fired
                            # and the process died" from "the cap fired
                            # and something is still running".
                            error.process_group_killed = group_gone
                            raise error
                finally:
                    # Never wait for the worker.  ``cancel_futures`` is
                    # about the ones that have not started; this one
                    # has, so it is left to unwind on its own while the
                    # process group kill ends what it was running.
                    executor.shutdown(wait=False, cancel_futures=True)
            else:
                # 2026-09-06 — BOTH layers of timeout cap are active:
                # 1. ``total_timeout=timeout`` → daemon watcher inside
                #    ``_run_claude_interactive`` closes the subprocess
                #    stdout / SIGTERM after `timeout` seconds, unblocking
                #    the sync ``for line in process.stdout:`` read loop.
                # 2. ``_result_under_work_clock`` → ThreadPoolExecutor
                #    surface the result (now that the inner function
                #    returned thanks to layer 1). 2026-10-14: this was
                #    ``future.result(timeout=timeout)`` — a wall-clock
                #    figure, which also charged the quota window this
                #    dispatch may be parked on.
                # Without layer 1, layer 2 raises FuturesTimeoutError but
                # the inner call keeps running forever holding the GIL.
                # Usage-registry attribution (2026-09-21): propagate the
                # caller's contextvars (plan/task binding) into the
                # worker thread — executor.submit does NOT copy context
                # by default, which would silently drop attribution for
                # every call made through this timeout wrapper.
                _ctx = contextvars.copy_context()
                with (
                    _dispatch_work_clock(self, timeout) as _budget,
                    ThreadPoolExecutor(max_workers=1) as executor,
                ):
                    future = executor.submit(
                        _ctx.run, _call, excluded_providers, timeout,
                        entry_resume is not None,
                    )
                    try:
                        # 2026-10-14 — same clock as ``_query_json_internal``:
                        # layer 2 spends work time, so a quota window this
                        # dispatch is parked on cannot eat the caller's own
                        # budget. See ``_result_under_work_clock``.
                        result = _result_under_work_clock(future, _budget)
                    except HardTimeoutError:
                        # 2026-09-08: HardTimeoutError (subclass of
                        # TimeoutError) must propagate for auto-split
                        # routing. ``except FuturesTimeoutError`` below
                        # would otherwise catch it (FuturesTimeoutError
                        # IS builtins.TimeoutError) and re-wrap it.
                        raise
                    except FuturesTimeoutError:
                        # The inner watcher should have already SIGTERM'd
                        # the subprocess; this is belt-and-braces in case
                        # the inner call missed the signal somehow.
                        with self._process_lock:
                            proc = self._current_process
                            self._current_process = None
                        if proc is not None:
                            kill_process_group(proc)
                        duration = int(time.monotonic() - start_time)
                        if self.logger:
                            self.logger.warning("coding_query_timeout",
                                                f"Claude query timed out after {timeout}s",
                                                data={"timeout": timeout, "duration_sec": duration})
                        raise TimeoutError(f"Query timed out after {timeout} seconds")

            duration = int(time.monotonic() - start_time)
            if self.logger:
                self.logger.debug("coding_query_completed",
                                  f"Claude query completed in {duration}s ({len(result)} chars, interactive)",
                                  data={"tool": "claude", "response_len": len(result),
                                        "duration_sec": duration, "mode": "interactive"})
            return result
        except HardTimeoutError:
            # 2026-09-08: HardTimeoutError must propagate to the
            # caller for auto-split routing. Intercept BEFORE the
            # except-TimeoutError handler matches (subclass relationship).
            raise
        except TimeoutError as exc:
            if retry_count < self.MAX_TIMEOUT_RETRIES and self.current_call_provider:
                next_retry = retry_count + 1
                new_excluded = list(excluded_providers or [])
                if self.current_call_provider and self.current_call_provider not in new_excluded:
                    new_excluded.append(self.current_call_provider)
                    # 2026-10-29 — why the provider was dropped, for the
                    # readmission event to report later. A timeout never
                    # went through the classifier, so the kind is named
                    # here.
                    self._excluded_provider_kinds[self.current_call_provider] = "timeout"
                with self._process_lock:
                    proc = self._current_process
                    self._current_process = None
                if proc is not None:
                    kill_process_group(proc)
                if self.logger:
                    # 2026-10-14 — this message used to hard-code
                    # ``idle={DEFAULT_IDLE_TIMEOUT}`` (1800s) in both the
                    # text and the payload. That is a guess, not the
                    # triggering timeout, and it names the wrong culprit:
                    # in the rebuild incident the layer-2 budget was what
                    # actually expired, and the log said "idle=1800"
                    # twice. This arm is a generic ``except TimeoutError``
                    # — it can be reached from the layer-2 budget, from
                    # the read loop's idle timeout, or from the
                    # total-timeout watcher's refusal path — so the text
                    # cannot name one of them. Report the exception that
                    # actually arrived instead, and carry the layer-2
                    # budget separately, labelled as a budget rather than
                    # as the cause. Mirrors ``provider_timeout_fallback_json``.
                    self.logger.warning(
                        "provider_timeout_fallback",
                        f"[{next_retry}/{self.MAX_TIMEOUT_RETRIES}] {self.current_call_provider} timed out, retrying with next provider",
                        data={"from_provider": self.current_call_provider, "retry": next_retry,
                              "max_retries": self.MAX_TIMEOUT_RETRIES,
                              "timeout_error": str(exc),
                              "layer2_budget_sec": timeout,
                              "resume_session": pinned_session_id},
                    )
                # Hand the retry the session that just timed out. It is
                # resumed on the next provider instead of restarted:
                # the work done so far stays done.
                return self._query_internal_m1(
                    prompt, system_instruction, timeout,
                    start_time=start_time, prompt_len=prompt_len,
                    retry_count=next_retry, excluded_providers=new_excluded,
                    scene=scene,
                    resume_session=pinned_session_id,
                    required_skills=required_skills,
                )
            providers_tried = list(excluded_providers or [])
            if self.current_call_provider and self.current_call_provider not in providers_tried:
                providers_tried.append(self.current_call_provider)
            raise TimeoutError(
                f"All providers failed after {retry_count} timeout retries (max={self.MAX_TIMEOUT_RETRIES}). "
                f"Providers attempted: {providers_tried or 'unknown'}. "
                # 2026-10-14 — the ``Idle timeout: 1800s`` clause that used
                # to sit here was a constant, not the cause: this arm is a
                # generic ``except TimeoutError`` and can be reached from the
                # layer-2 budget, the read loop's idle timeout, or the
                # total-timeout watcher. ``exc`` on the next line is the
                # timeout that actually arrived, so it is the only thing
                # this message should have named.
                f"Original error: {exc}"
            )
        except ApiError as exc:
            failed_provider = self.current_call_provider
            if failed_provider and failed_provider != "parent":
                with self._process_lock:
                    proc = self._current_process
                    self._current_process = None
                if proc is not None:
                    kill_process_group(proc)
                # 2026-10-22 — a 429 is not one failure but four, and
                # the old arm treated all of them as "this provider is
                # out of budget": park it for the quota window, exclude
                # it and re-dispatch somewhere else. That is right for
                # a spent plan and wrong for a rate limit — the vendor's
                # ``2062`` refusal clears itself in seconds, and
                # answering it by throwing the provider away for half an
                # hour is how a healthy provider disappears from the
                # pool.
                #
                # So the failure is classified first (one function, one
                # order — see :func:`_classify_provider_failure`), and
                # the class decides what happens:
                #
                #   * ``fatal`` — the request itself is wrong. No
                #     provider and no wait will fix it, so the error
                #     goes straight back to the caller.
                #   * ``rate_limited`` — slow down. The SAME provider is
                #     waited out (5s / 10s / 20s / 40s) and asked
                #     again; nothing is parked and nothing is excluded
                #     until the last wait is refused too.
                #   * ``exhausted`` — the budget is gone. Park for the
                #     quota window and move on.
                #   * ``other`` — unchanged from before: exclude the
                #     provider and move on.
                kind = _classify_provider_failure(exc, failed_provider)
                if kind == "fatal":
                    if self.logger:
                        self.logger.error(
                            "provider_failure_fatal",
                            f"{failed_provider} rejected the request "
                            f"({exc.status}); not retrying",
                            data={
                                "from_provider": failed_provider,
                                "error_status": exc.status,
                                "failure_kind": kind,
                            },
                        )
                    raise
                if kind == "rate_limited":
                    round_no = 0
                    while (
                        kind == "rate_limited"
                        and round_no < len(self.RATE_LIMIT_BACKOFF_SEC)
                    ):
                        # 2026-10-27 — a rate limit is waited out only
                        # while there is budget to wait with. The live
                        # reading is asked BEFORE the first wait,
                        # because a provider whose meter says nothing
                        # is left is not a provider that is slow:
                        # waiting it out four times (5s / 10s / 20s /
                        # 40s) buys nothing and delays the move to a
                        # provider that can serve the work. The reading
                        # may be absent — no reading is not evidence of
                        # an empty budget — so a provider CC Switch
                        # cannot meter keeps the old behaviour.
                        if _retry_blocked_by_quota(failed_provider):
                            if self.logger:
                                self.logger.warning(
                                    "provider_retry_blocked_by_quota",
                                    f"{failed_provider} has no budget "
                                    f"left; not waiting it out, moving to "
                                    f"the next provider",
                                    data={
                                        "from_provider": failed_provider,
                                        "error_status": exc.status,
                                        "failure_kind": kind,
                                        "round": round_no,
                                    },
                                )
                            break
                        delay = self.RATE_LIMIT_BACKOFF_SEC[round_no]
                        round_no += 1
                        # The wait is not work: the provider is being
                        # asked to slow down, and the budget that bounds
                        # the dispatch must not be spent on it.
                        clock = getattr(self, "_work_clock", None)
                        if clock is not None:
                            clock.park()
                        try:
                            _rate_limit_sleep(delay)
                        finally:
                            if clock is not None:
                                clock.resume()
                        if self.logger:
                            self.logger.warning(
                                "provider_rate_limit_backoff",
                                f"{failed_provider} rate limited "
                                f"(round {round_no}/"
                                f"{len(self.RATE_LIMIT_BACKOFF_SEC)}); "
                                f"waiting {delay:.0f}s and asking the same "
                                f"provider again",
                                data={
                                    "from_provider": failed_provider,
                                    "error_status": exc.status,
                                    "failure_kind": kind,
                                    "round": round_no,
                                    "delay_sec": delay,
                                },
                            )
                        try:
                            # The same provider, the same session: the
                            # failed attempt's conversation is worth
                            # keeping, and the provider is not excluded
                            # yet, so the retry may land on it again.
                            # ``fallback_on_capacity_error=False`` keeps
                            # this to ONE dispatch — a fresh-session
                            # fallback would re-send the whole prompt
                            # to a provider that has just refused, and
                            # the backoff would be counting a refusal
                            # it never received.
                            return _call(
                                excluded=excluded_providers,
                                resume=True,
                                switch=True,
                                fallback_on_capacity_error=False,
                            )
                        except ApiError as retry_exc:
                            exc = retry_exc
                            kind = _classify_provider_failure(
                                retry_exc, failed_provider,
                            )
                            if kind == "fatal":
                                raise
                # 2026-09-22 — remember that this provider has no budget
                # so the NEXT dispatch does not re-select it. Without
                # this, a quota-exhausted provider is re-picked on every
                # call: it is reachable, so every availability probe
                # says yes, and the run pays a failed round-trip each
                # time (observed 12 times in 0921).
                #
                # The park is taken FIRST, and the exclusion set is
                # decided from the cooldown's actual state afterwards.
                # The order is the whole point: the question "is this
                # provider parked?" is answered by the cooldown, so a
                # decision taken before the park exists would read a
                # ledger that does not have the entry yet and answer
                # "no" every time.
                #
                # And the two records are not both written down. The
                # park expires by itself, so a provider whose half-hour
                # window rolls comes back on its own. The exclusion set
                # does not expire — it rides down the retry chain and is
                # only rebuilt when the chain is rebuilt — so a provider
                # written into it stayed out of the candidate set long
                # after its cooldown had run out, and the scene-candidate
                # walk (which reads ``excluded`` first) never offered it
                # again. One fact, two books, and only one of them can
                # let a provider come back: so the park is the whole
                # record for a provider that was parked.
                #
                # A failure that parked NOTHING — not a capacity error,
                # or a cooldown module that is not there — is still
                # excluded, because that exclusion is the only thing
                # keeping it out of this retry.
                parked_sec = _park_provider_after_error(
                    failed_provider, exc,
                )
                new_excluded = list(excluded_providers or [])
                if (
                    not _provider_is_parked(failed_provider)
                    and failed_provider not in new_excluded
                ):
                    new_excluded.append(failed_provider)
                    # 2026-10-29 — why the provider was dropped, for the
                    # readmission event to report later. It is written
                    # HERE and only here: this is the one branch that
                    # puts a provider into the exclusion set, so this is
                    # the one place the kind can be recorded. A provider
                    # that was parked is not in the exclusion set, so it
                    # is not in the ledger either — one book, one fact.
                    self._excluded_provider_kinds[failed_provider] = kind
                if self.logger:
                    self.logger.warning(
                        "provider_fallback",
                        f"{failed_provider} failed ({exc.status}), retrying with next provider",
                        data={
                            "from_provider": failed_provider,
                            "error_status": exc.status,
                            "parked_sec": parked_sec,
                            # Which of the four failures this was — the
                            # backoff above has already been tried and
                            # run out, so the reason the provider is
                            # being dropped has to be in the log.
                            "failure_kind": kind,
                            # 2026-09-23: this used to compute
                            # ``remaining_after_exclusion`` from
                            # ``scene_chain`` — a local of
                            # ``_run_claude_interactive``, NOT of this
                            # function. The NameError fired *inside* the
                            # ApiError handler, so the fallback never ran:
                            # a recoverable provider error (observed:
                            # Vendor A 402 insufficient balance) became a
                            # hard task failure reading "name
                            # 'scene_chain' is not defined" — tasks 9 and
                            # 14-3 of the 0921 plan died this way.
                            #
                            # The scene chain is not visible in this
                            # scope; report what this scope does know —
                            # the exclusion set the retry carries.
                            "excluded_after_failure": new_excluded,
                        },
                    )
                # Same contract as the timeout arm above: the retry
                # resumes the session this attempt was using instead of
                # paying for the whole prompt again from the top. A
                # capacity error (429/402/503/529) is the case where
                # this matters most — the sub-agent may be tens of
                # turns into the task (observed: 52 rounds / 38 min),
                # and re-sending the prompt from nothing burns every
                # one of those tokens a second time.
                #
                # ``switch=True``: the prompt this dispatch carries is
                # the very prompt the failed attempt already sent, so
                # the restored conversation contains it and re-sending
                # it would pay for it twice. Without this the switch
                # inherited the caller's *re-ask* text, and a caller
                # holding a reusable session (the executor's
                # ``query_in_session``) had its whole task prompt
                # re-sent on every capacity error — the exact waste
                # this switch exists to avoid.
                return _call(excluded=new_excluded, resume=True, switch=True)
            raise
        except Exception as e:
            duration = int(time.monotonic() - start_time)
            if self.logger:
                self.logger.error("coding_query_failed",
                                  f"Claude query failed: {e}",
                                  data={"error": str(e)[:500], "duration_sec": duration})
            raise

    def query(self, prompt: str, system_instruction: Optional[str] = None,
              retries: int = 3, timeout: Optional[int] = None,
              model_type: Optional[str] = None,
              scene: Optional[str] = None,
              required_skills: Optional[list] = None) -> str:
        """Run a subtask through Claude Code CLI.

        Args:
            prompt: The prompt to send
            system_instruction: Optional system instruction
            retries: Retry attempts (not used, kept for interface compat)
            timeout: Total timeout in seconds for the entire query.
                     If None, only the idle timeout (default 600s) applies.
            model_type: Optional per-call override ("complex" | "medium").
                        If set, the model name is resolved from
                        ``self.model_map[model_type]``; if not set, the
                        instance's ``self.model`` is used as-is.
            scene: Optional per-call workflow scene override for provider
                   routing (e.g. ``"refiner"`` → high-tier chain).
            required_skills: The skills the task cannot be done without.
                A backend that cannot load one of them refuses the task
                by name instead of running it without.  ``None`` means
                the dispatch depends on nothing in particular -- which
                is what every caller that says nothing has always
                meant.
        """
        # 2026-11-04 — the deployment-level operator requirements go in
        # FIRST, before anything in this method can return.  The scripted
        # early-return below spends no provider call, but the block still
        # has to be there: a scripted run and a live run must see the same
        # requirements, or the requirement's reach depends on which mode
        # the deployment happens to be in.
        system_instruction = self._apply_pdt_requirements(system_instruction, scene)

        # 2026-10-24 — the scripted double answers from a fixture file.
        # Checked FIRST, before any part of the dispatch can spend a real
        # provider call: in scripted mode the CLI is never spawned.  An
        # unregistered prompt raises here rather than falling through to
        # the network.
        if scripted_mode_enabled():
            return _scripted_registry().response(prompt)

        # 2026-10-29 — the readmission ledger is per USER-level
        # dispatch, and this is the start of one. It is cleared here
        # rather than inside the dispatch because every retry builds a
        # fresh ``_run_claude_interactive``: a per-dispatch ledger would
        # let a provider that fails again be let back in on every
        # retry, so "excluded, readmitted, failed" would loop for as
        # long as the call lasts.
        self._quota_readmitted_providers.clear()

        start_time = time.monotonic()
        prompt_len = len(prompt) if prompt else 0
        # 2026-11-04 — 把**本轮**的 scene 原样交给日志：注入用的是这个 scene，
        # 日志里的哈希必须跟真正注入的那块一致，否则可见性就成了假象。
        self._log_query_context(prompt, system_instruction, phase="query", scene=scene)

        # 2026-09-13: per-call model_type no longer swaps the model —
        # model management is delegated to CC Switch. The scene kwarg
        # (forwarded below) is the per-call routing lever.
        return self._query_internal_m1(
            prompt, system_instruction, timeout,
            start_time=start_time, prompt_len=prompt_len,
            scene=scene,
            required_skills=_resolve_required_skills(required_skills),
        )

    def query_json(self, prompt: str, system_instruction: Optional[str] = None,
                   retries: int = 3, timeout: Optional[int] = None,
                   model_type: Optional[str] = None,
                   allowed_tools: Optional[list] = None,
                   scene: Optional[str] = None,
                   excluded_providers: Optional[Iterable[str]] = None,
                   permission_mode: Optional[str] = None,
                   required_tools: Optional[list] = None,
                   required_skills: Optional[list] = None) -> dict:
        """Run a subtask through Claude Code CLI and parse the JSON response.

        model_type: per-call override ("complex" | "medium"). If set AND
        model_map is configured, the model name is resolved from
        model_map[model_type]. If not set, the instance's self.model is
        used as-is.

        allowed_tools: per-call tool restriction (e.g. ``["Bash",
        "Read", "Grep", "Glob"]``). When set, the spawned ``claude``
        CLI is hard-limited to these tools via ``--allowedTools`` so a
        sub-agent cannot Edit/Write. ``None`` (default) leaves the tool
        set unrestricted — existing callers are unaffected.

        scene: per-call workflow scene override for provider routing.

        excluded_providers: providers this call must NOT use (any
        iterable of provider names). The internal dispatch already
        skips them when it picks a provider, so this is how a caller
        that just watched one provider fail says "not that one again"
        and lets the retry choose a different one. ``None`` (default)
        and an empty collection both mean "exclude nobody" — the
        behaviour every existing caller sees.

        permission_mode: per-call permission the run is to act under,
        in the vocabulary the contract speaks (``default``,
        ``acceptEdits``, ``plan``, ``bypassPermissions``). Each backend
        answers that vocabulary in its own terms; a backend that has no
        counterpart for the mode refuses the dispatch by name rather
        than running it under the nearest permission it has. ``None``
        (default) asks for nothing in particular, which is the
        unattended permission every dispatch has run under.

        required_tools: the tools the task cannot be done without. A
        backend that does not have one of them refuses the task by
        name.

        required_skills: the skills the task cannot be done without. A
        backend that cannot load one of them refuses the task by name.
        ``None`` means the dispatch depends on nothing in particular,
        unless the phase this call runs in has declared a dependency
        -- then that declaration is what the dispatch carries.
        """
        # 2026-11-04 — the deployment-level operator requirements go in
        # FIRST, before anything in this method can return — see the
        # note in ``query``.
        system_instruction = self._apply_pdt_requirements(system_instruction, scene)

        # 2026-10-24 — the scripted double answers from a fixture file.
        # Checked FIRST, before any part of the dispatch can spend a real
        # provider call: in scripted mode the CLI is never spawned.  The
        # fixture is parsed by the same helper the live path uses, so a
        # malformed one raises the same ``json.JSONDecodeError``.
        if scripted_mode_enabled():
            from utils.json_repair import parse_llm_json
            return parse_llm_json(_scripted_registry().response(prompt))

        # 2026-10-29 — the readmission ledger is per USER-level
        # dispatch, and this is the start of one. See ``query`` for why
        # it is cleared here and not inside the dispatch.
        self._quota_readmitted_providers.clear()

        # An empty exclusion set excludes nobody, so it is normalized
        # to ``None`` — the same value the internal call already treats
        # as "no exclusions".  A non-empty list / tuple / set is
        # forwarded as the caller wrote it; the internal call does its
        # own ``set()``-ing.
        excluded = excluded_providers or None

        # 2026-09-13: per-call model_type no longer swaps the model —
        # model management is delegated to CC Switch. The scene kwarg
        # (forwarded below) is the per-call routing lever.
        return self._query_json_internal(prompt, system_instruction, timeout, retry_count=0, excluded_providers=excluded, allowed_tools=allowed_tools, scene=scene, permission_mode=permission_mode, required_tools=required_tools, required_skills=_resolve_required_skills(required_skills))

    def _query_json_internal(self, prompt, system_instruction, timeout, retry_count=0, excluded_providers=None, allowed_tools=None, scene=None, resume_session=None, progress=None, permission_mode=None, required_tools=None, required_skills=None):
        # Resolve a caller's reusable-session opt-in here, once, at the
        # entry. An explicit ``resume_session`` is the provider-fallback
        # recursion below, and it wins outright: that path is switching
        # providers mid-answer and must re-open the session that timed
        # out, not whatever session the caller's loop is holding. The
        # handle stays bound on that path too, so the loop is handed the
        # session that actually produced the answer rather than the one
        # that died.
        session_handle = _JSON_SESSION.get()
        entry_resume = resume_session
        from_handle = entry_resume is None and session_handle is not None
        # 2026-10-22 — a handle that carries a PINNED id but no live id
        # yet is asking for its session to be CREATED under that id, not
        # re-opened: the CLI's ``--session-id`` creates, its ``--resume``
        # re-opens, and only the second one can fail on a session that
        # does not exist yet. The pinned id is what makes a session
        # deterministic — derived from the plan and the step, so a
        # ``/start`` after a ``/stop`` re-opens the same conversation
        # instead of starting a new one.
        pinned_fresh: Optional[str] = None
        if entry_resume is None and session_handle is not None:
            entry_resume = session_handle.session_id
            if not entry_resume:
                pinned_fresh = getattr(
                    session_handle, "pinned_session_id", None,
                ) or None

        def _remember(sid: Optional[str]) -> None:
            """Hand the live session id back to the caller's loop.

            Written at every dispatch rather than once at the end, so a
            loop whose answer failed to parse still has an id worth
            re-asking in — that session exists, and the loop exists
            precisely because the answer was no good.
            """
            if session_handle is not None and sid:
                session_handle.session_id = sid

        start_time = time.monotonic()
        # 2026-11-04 — 同 ``query``：本轮的 scene 原样传给日志。
        self._log_query_context(prompt, system_instruction, phase="query_json", scene=scene)

        # Compact prompt before sending to prevent context overflow
        compacted_prompt = self._compact_prompt(prompt, system_instruction)
        if compacted_prompt != prompt and self.logger:
            self.logger.info(
                "coding_prompt_compacted",
                f"Prompt compacted from {len(prompt)} to {len(compacted_prompt)} chars",
                data={"original_chars": len(prompt), "compacted_chars": len(compacted_prompt)},
            )

        if self.logger:
            self.logger.debug("coding_query_json_started",
                              f"Claude query_json started (prompt={len(compacted_prompt)} chars, interactive mode)",
                              data={"tool": "claude", "prompt_len": len(compacted_prompt), "mode": "interactive"})
        json_prompt = compacted_prompt + JSON_ONLY_SUFFIX

        # 2026-11-01 — the dispatch below writes NOTHING while it waits
        # on a provider, so a plan whose directory has not moved is
        # ambiguous: the round may be alive, or the worker may be
        # wedged. The reporter says which, once per interval, into the
        # same execution.log the rest of the run uses.
        #
        # The prompt size is recorded HERE, on the tool, because the
        # tool is what knows what it is dispatching; the reporter asks
        # the tool for it. A tool with no logger starts no thread at
        # all (see _QueryProgressReporter).
        #
        # The heartbeat belongs to the DISPATCH CHAIN, not to one call:
        # the provider-fallback arm below RE-ENTERS this method, and a
        # second reporter would restart ``elapsed_sec`` at zero — so
        # the log would show the elapsed time going BACKWARDS in the
        # middle of one dispatch. The outer call owns the reporter and
        # stops it; a re-entry borrows it and leaves it alone.
        owns_progress = progress is None
        if owns_progress:
            self.current_prompt_chars = len(compacted_prompt)
            _progress = _QueryProgressReporter(
                self.logger, tool=self, scene=scene or "",
                # 2026-11-01 — the ceiling for THIS dispatch.  The
                # reporter owns the timer: it is the one thread that is
                # awake while the dispatch waits, so it is the one
                # place the cap can be enforced from.  ``None`` (the
                # default) means "no ceiling" and changes nothing.
                wall_cap_seconds=self.query_wall_cap_seconds,
                on_wall_timeout=self.kill_in_flight_dispatch,
            )
            # The tool remembers the reporter watching this dispatch:
            # the cap is enforced by the reporter, but the FAILURE has
            # to surface where the dispatch can see it (see
            # ``_query_wall_timeout_error``).
            self._current_query_reporter = _progress
        else:
            _progress = progress

        # The session id of the dispatch currently in flight. The
        # timeout handler below lives outside the closure that owns the
        # id, so it reads it back from here to resume the same session
        # on the next provider.
        pinned: List[Optional[str]] = [None]

        def _query_json_internal(excluded=None, total_timeout=None,
                                 resume_session=None, switch=False,
                                 fallback_on_capacity_error=True):
            # Try the first call. If the reply is unparseable (LLM
            # returned empty / plain prose / truncated JSON), retry
            # once with a follow-up hint that surfaces the actual
            # error. This is the same pattern self_review uses
            # (commit 96247f3) — the first-pass generation should
            # be just as resilient as the audit step.
            #
            # ``switch=True`` marks the dispatch as a *provider switch*
            # rather than a *re-ask*. Both re-open a session, but the
            # switch's prompt is the very prompt the failed attempt
            # already sent, so the restored conversation already carries
            # it and re-sending it would pay for the same tokens twice.
            # The switch says "continue" and lets the transcript supply
            # the ask; the re-ask says "here is the new request" and
            # sends it. See ``_call`` for the same contract.
            #
            # ``fallback_on_capacity_error=False`` turns off the
            # degradation a refused resume normally gets (see
            # :meth:`_resume_or_fresh_session`): a capacity error is
            # raised instead of being answered with a second dispatch.
            # The rate-limit backoff needs that, because its question
            # is "what did the provider say this time?" and a fallback
            # would answer it with a fresh session and the whole prompt
            # re-sent — to a provider that has just refused. That
            # question has to be asked of ONE dispatch, or the backoff
            # counts refusals it never received.
            #
            # M1 migration (2026-08-11): both attempts now use
            # ``_run_claude_interactive`` so the LLM can Read the
            # upstream docs and resume the conversation. The two
            # calls share a session_id so the second attempt's
            # follow-up hint is in the LLM's conversational
            # context (instead of starting from scratch like the
            # old --print-mode retry path did).
            from utils.json_repair import parse_llm_json
            last_err: Optional[Exception] = None

            # First attempt: standard prompt, fresh session.
            # Note: --session-id requires a valid UUID format
            # (8-4-4-4-12 hex with dashes). ``uuid.uuid4().hex`` is
            # 32 hex chars WITHOUT dashes and is rejected with
            # ``Error: Invalid session ID``. str(uuid.uuid4()) is
            # the canonical dashed form.
            session_id = resume_session or pinned_fresh or str(uuid.uuid4())
            pinned[0] = session_id
            _remember(session_id)
            if resume_session:
                if from_handle and not switch:
                    # Re-ask: the previous round of a caller-owned loop
                    # ran here and the prompt has moved on since (the
                    # validator's objection, the reason the last answer
                    # was rejected). Send the new ask alongside the
                    # restored conversation; the cut-off cue would both
                    # misdescribe the turn and drop what changed.
                    resume_prompt = RESUME_REASK_PROMPT + json_prompt
                else:
                    # Provider switch: the previous attempt died partway
                    # through producing this JSON, so resume its session
                    # rather than paying for the whole prompt again. The
                    # continuation cue carries the JSON-only instruction
                    # with it because the restored context ends on the
                    # previous attempt's own turn, not on the original ask.
                    #
                    # 2026-11-08 (VP-028): the cue names no task, so the
                    # anchor — what this session is deciding — rides
                    # along with it, between the cue and the format
                    # instruction. The format instruction stays last:
                    # it is the contract, and a contract the model stops
                    # reading is not a contract.
                    resume_prompt = (
                        RESUME_CONTINUATION_PROMPT
                        + _resume_anchor_suffix(session_handle)
                        + JSON_ONLY_SUFFIX
                    )
                response_text, used_sid = self._resume_or_fresh_session(
                    prev_session_id=session_id,
                    resume_prompt=resume_prompt,
                    fresh_prompt=json_prompt,
                    system_instruction=system_instruction,
                    excluded_providers=excluded,
                    total_timeout=total_timeout,
                    allowed_tools=allowed_tools,
                    scene=scene,
                    fallback_on_capacity_error=fallback_on_capacity_error,
                    permission_mode=permission_mode,
                    required_tools=required_tools,
                    required_skills=required_skills,
                )
                if used_sid:
                    session_id = used_sid
                    pinned[0] = used_sid
                _remember(used_sid)
            else:
                response_text, resolved_sid = self._run_interactive_resilient(
                    json_prompt,
                    system_instruction,
                    session_id=session_id,
                    resume=False,
                    excluded_providers=excluded,
                    total_timeout=total_timeout,
                    allowed_tools=allowed_tools,
                    scene=scene,
                    permission_mode=permission_mode,
                    required_tools=required_tools,
                    required_skills=required_skills,
                )
                # 2026-10-25 — the CLI may report an id other than the
                # one pinned above, and the two paths below (the
                # provider switch, the format retry) both RE-OPEN the
                # session by name. Leaving them the pinned key would
                # have them ask a backend that mints its own ids to
                # re-open a conversation that does not exist.
                #
                # The mapping is recorded first, under the caller's own
                # key, so a later process that holds the key finds
                # this conversation. A key invented here (the random
                # uuid4) is not recorded: no later process can look it
                # up.
                observed = (
                    self._register_session_mapping(pinned_fresh, resolved_sid)
                    if pinned_fresh
                    else resolved_sid
                )
                if observed:
                    session_id = observed
                    pinned[0] = observed
                # The reusable-session handle is told as well: the
                # caller's loop has to be able to re-ask inside the
                # conversation that actually exists.
                _remember(observed or resolved_sid)
            try:
                return parse_llm_json(response_text)
            except json.JSONDecodeError as exc:
                last_err = exc

            # Second attempt: resume the SAME session and surface
            # the parse error. The LLM sees its previous reply +
            # the error + a follow-up hint, in conversational
            # context.
            err_msg = (
                last_err.__class__.__name__ + ": " + str(last_err)
                if last_err is not None
                else "previous reply was not parseable JSON"
            )
            follow_up = (
                "你上一轮的回复无法解析（" + err_msg + "）。"
                "请重新输出，**只**输出一个 JSON 对象，"
                "第一个字符必须是 `{`，最后一个必须是 `}`，"
                "中间不要夹带任何 prose、Markdown 围栏、"
                "或第二个 JSON 对象。"
            )
            hint_text, _ = self._run_interactive_resilient(
                follow_up,
                system_instruction,
                session_id=session_id,
                resume=True,
                excluded_providers=excluded,
                total_timeout=total_timeout,
                allowed_tools=allowed_tools,
                permission_mode=permission_mode,
                required_tools=required_tools,
                required_skills=required_skills,
                # 2026-12-20 (VP-071) — the retry may not stay in this
                # conversation, and the HINT only makes sense in THIS one:
                # it names the turn that could not be parsed, and the
                # conversation that produced it is the only one that
                # holds that turn.
                #
                # An mcode account whose budget is gone rotates the
                # dispatch onto another account, and that account keeps
                # its OWN conversations — the one the hint was written
                # for does not exist there. The hint would then describe
                # a turn the model cannot see, and the model would be
                # left guessing what the task was. A model guessing may
                # answer a different question than the one it was asked.
                #
                # So the ORIGINAL TASK BOOK travels with the retry, as
                # the shared retry layer's ``fresh_prompt``: it is what a
                # conversation without history is given, the same
                # contract the provider-switch branch above uses. The
                # hint stays the prompt of the retry that DOES stay in
                # this conversation — that one holds the turn, and
                # re-sending the whole book there would pay for it
                # twice.
                #
                # The claude path is untouched by this: it never rotates
                # onto another account, and its resumed retry keeps
                # sending the hint.
                fresh_prompt=json_prompt,
                # 2026-09-17 — this call previously omitted ``scene``, so
                # the format retry silently fell back to the capacity-blind
                # registry walk and could land on a completely different
                # provider than attempt 1 (whose session it was resuming).
                scene=scene,
                # The session exists (attempt 1 replied), so an empty
                # reply here is retried as a resume — a fresh session
                # would discard the context the hint depends on.
                fresh_session_on_retry=False,
            )
            try:
                return parse_llm_json(hint_text)
            except json.JSONDecodeError as exc:
                last_err = exc

            # Both attempts failed — surface the last error.
            raise last_err or json.JSONDecodeError(
                "no JSON object / array boundaries found", "", 0
            )

        # The heartbeat starts HERE, not earlier: the dispatch below is
        # the part that waits, so the elapsed time it reports is the time
        # spent waiting on the provider and not the time spent preparing
        # to wait.  It is started before the try so the finally below can
        # stop it on every path out of the dispatch — including the ones
        # that raise.
        _progress.start()
        try:
            if timeout is None:
                # 2026-10-22 — NOT the execution path, and deliberately
                # left without the hard cap the text twin above now
                # spends. Two reasons, both about who lands here:
                #
                # 1. The execution phase does not come through this
                #    branch. ``agent.py`` dispatches a task with
                #    ``query`` (the text entry), so the task
                #    execution's final caller is
                #    ``_query_internal_m1`` — the branch that was
                #    given the cap. This one is reached by the
                #    *planning* phase (``agent.py``'s task breakdown),
                #    the scope precheck (``interviewer.py``), the PRD
                #    and alignment reviews (``prd_review.py``,
                #    ``preflight_review.py``) and the verification
                #    orchestrator's own plan/report calls
                #    (``verification_agent.py``) — all of which pass
                #    no ``timeout`` and therefore arrive here
                #    unbounded, which is a real gap and a separate
                #    change.
                #
                # 2. The one caller of THIS branch that does own a
                #    hard cap is the verification sub-agent
                #    (``verification_subagent.py``), and it owns it by
                #    holding this very call inside
                #    ``_await_under_work_clock`` on a ``WorkClock``
                #    it installs on the tool first. A second expiry
                #    here, on that same clock, would RACE the outer
                #    one — and the two routings differ: the outer
                #    ``asyncio.TimeoutError`` goes to the stuck-agent
                #    summarizer, while a ``HardTimeoutError`` goes to
                #    auto-split. Which of the two arrives would become
                #    a race, and the verification phase's routing
                #    depends on it.
                result = _query_json_internal(excluded=excluded_providers,
                                              resume_session=entry_resume)
            else:
                # 2026-09-06 — same dual-timeout pattern as
                # ``_query_internal_m1``: layer 1 (total_timeout watcher
                # inside ``_run_claude_interactive``) closes the
                # subprocess so the read loop unblocks; layer 2
                # (``_result_under_work_clock``) is the public surface that
                # returns the now-completed inner call. 2026-10-14: layer 2
                # spends the clock's *work* time, so a closed quota window
                # this dispatch is parked on is not charged to the budget.
                # Usage-registry attribution: propagate contextvars into
                # the worker thread (see _query_internal_m1).
                _ctx = contextvars.copy_context()
                with (
                    _dispatch_work_clock(self, timeout) as _budget,
                    ThreadPoolExecutor(max_workers=1) as executor,
                ):
                    future = executor.submit(
                        _ctx.run, _query_json_internal, excluded_providers,
                        timeout, entry_resume,
                    )
                    try:
                        # 2026-10-14 — spent on the clock's work time, not
                        # on wall time. The wait this wraps can be parked on
                        # a closed quota window for hours, and the park is
                        # already honoured everywhere else; charging it here
                        # is what threw away the dispatch that the window
                        # eventually let through.
                        result = _result_under_work_clock(future, _budget)
                    except HardTimeoutError:
                        # 2026-09-08: HardTimeoutError must propagate
                        # for auto-split routing. Note that
                        # ``concurrent.futures.TimeoutError`` is the same
                        # class as ``builtins.TimeoutError``, so the
                        # generic ``except FuturesTimeoutError`` below
                        # would also catch HardTimeoutError (it's a
                        # TimeoutError subclass) and incorrectly wrap it
                        # into a plain TimeoutError. Re-raise before
                        # the generic arm.
                        raise
                    except FuturesTimeoutError:
                        # 2026-10-14 — deliberately NO ``future.cancel()``
                        # here (there was one; it was dead code). A
                        # ``Future`` only cancels while PENDING; once the
                        # worker is running it, ``cancel()`` returns False
                        # and does nothing. By this point the future is
                        # necessarily RUNNING — ``result(timeout)`` only
                        # raises once it has waited out the full budget.
                        # Calling it only suggested that a timeout could
                        # stop the worker, which it cannot. The two lines
                        # below are the real remedy: drop the handle and
                        # SIGKILL the process group. Note the ordering
                        # matters — the ``raise`` leaves this ``with
                        # ThreadPoolExecutor`` block, whose ``__exit__``
                        # runs ``shutdown(wait=True)``, so without the
                        # kill the exception would not surface until the
                        # LLM call finished on its own.
                        with self._process_lock:
                            proc = self._current_process
                            self._current_process = None
                        if proc is not None:
                            kill_process_group(proc)
                        raise TimeoutError(f"Query timed out after {timeout} seconds")

            duration = int(time.monotonic() - start_time)
            if self.logger:
                self.logger.debug("coding_query_json_completed",
                                  f"Claude query_json completed in {duration}s",
                                  data={"tool": "claude", "duration_sec": duration})
            return result
        except HardTimeoutError:
            # 2026-09-08: HardTimeoutError must propagate to the
            # caller for auto-split routing. The generic
            # ``except TimeoutError`` below would otherwise fall through
            # to provider fallback — which is wrong here: retrying with
            # a different provider doesn't make a too-big task smaller.
            # Re-raise BEFORE the except-TimeoutError handler can match
            # (HardTimeoutError IS a TimeoutError subclass, so we must
            # intercept it first).
            raise
        except TimeoutError as exc:
            # 2026-11-01 — the wall cap is not a provider problem. A
            # dispatch that outstayed its ceiling would outstay the
            # next provider's too, and the fallback below would keep
            # the ceiling from ever meaning anything. The cap's own
            # failure is raised instead — and it is raised BEFORE the
            # fallback, because the fallback is exactly what must not
            # happen here.
            wall_exc = self._query_wall_timeout_error()
            if wall_exc is not None:
                raise wall_exc from exc
            # Provider fallback on timeout: retry with next provider in priority list
            if retry_count < self.MAX_TIMEOUT_RETRIES and self.current_call_provider:
                next_retry = retry_count + 1
                # Exclude the timed-out provider so retry picks the next one
                new_excluded = list(excluded_providers or [])
                if self.current_call_provider and self.current_call_provider not in new_excluded:
                    new_excluded.append(self.current_call_provider)
                    # 2026-10-29 — the same ledger the text path writes:
                    # why the provider was dropped, for the readmission
                    # event to report later.
                    self._excluded_provider_kinds[self.current_call_provider] = "timeout"
                # Kill residual child process before retry to prevent hang
                with self._process_lock:
                    proc = self._current_process
                if proc is not None:
                    kill_process_group(proc)
                    with self._process_lock:
                        self._current_process = None
                if self.logger:
                    # 2026-10-14 — this message used to hard-code
                    # ``idle={DEFAULT_IDLE_TIMEOUT}`` (1800s). That is a
                    # guess, not the triggering timeout, and it named the
                    # wrong culprit during the incident that prompted the
                    # change: layer 2's 300s ``future.result`` budget was
                    # what actually expired (403s / 2120s late), yet the
                    # log twice said "idle=1800". This arm is a generic
                    # ``except TimeoutError`` — it can be reached from the
                    # layer-2 budget, from the read loop's idle timeout,
                    # or from the total-timeout watcher's refusal path —
                    # so the text cannot name one of them. Report the
                    # exception that actually arrived instead, and carry
                    # the layer-2 budget separately, labelled as a budget
                    # rather than as the cause.
                    self.logger.warning(
                        "provider_timeout_fallback_json",
                        f"[{next_retry}/{self.MAX_TIMEOUT_RETRIES}] {self.current_call_provider} timed out, retrying with next provider",
                        data={"from_provider": self.current_call_provider, "retry": next_retry,
                              "max_retries": self.MAX_TIMEOUT_RETRIES,
                              "timeout_error": str(exc),
                              "layer2_budget_sec": timeout,
                              "resume_session": pinned[0]},
                    )
                # Same contract as ``_query_internal_m1``: the retry
                # resumes the session that timed out instead of paying
                # for the whole prompt again from the top.
                #
                # The heartbeat is passed down with it: this retry is
                # the SAME dispatch as far as the operator is
                # concerned, so it must not start a second reporter
                # (see the ownership note above).
                return self._query_json_internal(
                    prompt, system_instruction, timeout, retry_count=next_retry,
                    excluded_providers=new_excluded,
                    scene=scene,
                    resume_session=pinned[0],
                    # 2026-11-02 — the retry is the SAME wait: it hands
                    # the heartbeat down so the elapsed time keeps
                    # growing instead of restarting at zero.  The
                    # retry therefore does NOT own the reporter and
                    # must not stop it — this call does, when the retry
                    # returns.
                    progress=_progress,
                )
            # Max retries exceeded — raise with detailed error
            providers_tried = list(excluded_providers or [])
            if self.current_call_provider and self.current_call_provider not in providers_tried:
                providers_tried.append(self.current_call_provider)
            raise TimeoutError(
                f"All providers failed after {retry_count} timeout retries (max={self.MAX_TIMEOUT_RETRIES}). "
                f"Providers attempted: {providers_tried or 'unknown'}. "
                # 2026-10-14 — the ``Idle timeout: 1800s`` clause that used
                # to sit here was the same constant quoted in
                # ``_query_internal_m1``, and the same lie: this arm is a
                # generic ``except TimeoutError``, so the clause could name
                # a timeout that never fired. ``exc`` below is the one that
                # did.
                f"Original error: {exc}"
            )
        except ApiError as exc:
            # Per-call fallback: exclude the provider that failed and retry
            # with the next one in the priority list.
            failed_provider = self.current_call_provider
            # Skip retry when no registered provider was selected
            # ("parent" fallback) — see _query_with_retry for rationale.
            if failed_provider and failed_provider != "parent":
                # Kill residual child process before retry to prevent hang
                with self._process_lock:
                    proc = self._current_process
                if proc is not None:
                    kill_process_group(proc)
                    with self._process_lock:
                        self._current_process = None
                # 2026-10-22 — a 429 is not one failure but four, and
                # this arm treated all of them as "this provider is out
                # of budget": park it for the quota window, exclude it
                # and re-dispatch somewhere else. That is right for a
                # spent plan and wrong for a rate limit — the vendor's
                # ``2062`` refusal clears itself in seconds, and
                # answering it by throwing the provider away for half an
                # hour is how a healthy provider disappears from the
                # pool.
                #
                # So the failure is classified first (one function, one
                # order — see :func:`_classify_provider_failure`), and
                # the class decides what happens — the same contract the
                # text path follows in ``_query_internal_m1``:
                #
                #   * ``fatal`` — the request itself is wrong. No
                #     provider and no wait will fix it, so the error
                #     goes straight back to the caller.
                #   * ``rate_limited`` — slow down. The SAME provider is
                #     waited out (5s / 10s / 20s / 40s) and asked
                #     again; nothing is parked and nothing is excluded
                #     until the last wait is refused too.
                #   * ``exhausted`` — the budget is gone. Park for the
                #     quota window and move on.
                #   * ``other`` — unchanged from before: exclude the
                #     provider and move on.
                kind = _classify_provider_failure(exc, failed_provider)
                if kind == "fatal":
                    if self.logger:
                        self.logger.error(
                            "provider_failure_fatal",
                            f"{failed_provider} rejected the request "
                            f"({exc.status}); not retrying",
                            data={
                                "from_provider": failed_provider,
                                "error_status": exc.status,
                                "failure_kind": kind,
                            },
                        )
                    raise
                if kind == "rate_limited":
                    round_no = 0
                    while (
                        kind == "rate_limited"
                        and round_no < len(self.RATE_LIMIT_BACKOFF_SEC)
                    ):
                        # 2026-10-27 — a rate limit is waited out only
                        # while there is budget to wait with. The live
                        # reading is asked BEFORE the first wait,
                        # because a provider whose meter says nothing
                        # is left is not a provider that is slow:
                        # waiting it out four times (5s / 10s / 20s /
                        # 40s) buys nothing and delays the move to a
                        # provider that can serve the work. The reading
                        # may be absent — no reading is not evidence of
                        # an empty budget — so a provider CC Switch
                        # cannot meter keeps the old behaviour.
                        if _retry_blocked_by_quota(failed_provider):
                            if self.logger:
                                self.logger.warning(
                                    "provider_retry_blocked_by_quota",
                                    f"{failed_provider} has no budget "
                                    f"left; not waiting it out, moving to "
                                    f"the next provider",
                                    data={
                                        "from_provider": failed_provider,
                                        "error_status": exc.status,
                                        "failure_kind": kind,
                                        "round": round_no,
                                    },
                                )
                            break
                        delay = self.RATE_LIMIT_BACKOFF_SEC[round_no]
                        round_no += 1
                        # The wait is not work: the provider is being
                        # asked to slow down, and the budget that bounds
                        # the dispatch must not be spent on it.
                        clock = getattr(self, "_work_clock", None)
                        if clock is not None:
                            clock.park()
                        try:
                            _rate_limit_sleep(delay)
                        finally:
                            if clock is not None:
                                clock.resume()
                        if self.logger:
                            self.logger.warning(
                                "provider_rate_limit_backoff",
                                f"{failed_provider} rate limited "
                                f"(round {round_no}/"
                                f"{len(self.RATE_LIMIT_BACKOFF_SEC)}); "
                                f"waiting {delay:.0f}s and asking the same "
                                f"provider again",
                                data={
                                    "from_provider": failed_provider,
                                    "error_status": exc.status,
                                    "failure_kind": kind,
                                    "round": round_no,
                                    "delay_sec": delay,
                                },
                            )
                        try:
                            # The same provider, the same session: the
                            # failed attempt's conversation is worth
                            # keeping, and the provider is not excluded
                            # yet, so the retry may land on it again.
                            # ``fallback_on_capacity_error=False`` keeps
                            # this to ONE dispatch — a fresh-session
                            # fallback would re-send the whole prompt to
                            # a provider that has just refused, and the
                            # backoff would be counting a refusal it
                            # never received.
                            return _query_json_internal(
                                excluded=excluded_providers,
                                resume_session=pinned[0],
                                switch=True,
                                fallback_on_capacity_error=False,
                            )
                        except ApiError as retry_exc:
                            exc = retry_exc
                            kind = _classify_provider_failure(
                                retry_exc, failed_provider,
                            )
                            if kind == "fatal":
                                raise
                # Same quota-cooldown contract as the interactive path —
                # see ``_park_provider_after_error`` for the 0921 story.
                #
                # And the same one-ledger rule: the park is taken first,
                # and the exclusion set is decided from the cooldown's
                # actual state afterwards. A provider that IS parked is
                # recorded by the cooldown alone — the exclusion set
                # does not expire, so a provider written into it would
                # stay out of the candidate set long after its park had
                # run out. A failure that parked nothing is still
                # excluded, because that exclusion is the only thing
                # keeping it out of this retry.
                parked_sec = _park_provider_after_error(
                    failed_provider, exc,
                )
                new_excluded = list(excluded_providers or [])
                if (
                    not _provider_is_parked(failed_provider)
                    and failed_provider not in new_excluded
                ):
                    new_excluded.append(failed_provider)
                    # 2026-10-29 — why the provider was dropped, for the
                    # readmission event to report later. It is written
                    # HERE and only here: this is the one branch that
                    # puts a provider into the exclusion set, so this is
                    # the one place the kind can be recorded. A provider
                    # that was parked is not in the exclusion set, so it
                    # is not in the ledger either — one book, one fact.
                    self._excluded_provider_kinds[failed_provider] = kind
                if self.logger:
                    self.logger.warning(
                        "provider_fallback",
                        f"{failed_provider} failed ({exc.status}), retrying with next provider",
                        data={
                            "from_provider": failed_provider,
                            "error_status": exc.status,
                            "parked_sec": parked_sec,
                            # Which of the four failures this was — the
                            # backoff above has already been tried and
                            # run out, so the reason the provider is
                            # being dropped has to be in the log.
                            "failure_kind": kind,
                        },
                    )
                # Same contract as ``_query_internal_m1`` and the
                # timeout arm above: the retry resumes the session this
                # attempt was using rather than opening a new one. The
                # session id is already pinned in ``pinned[0]``, and a
                # resume that cannot be honoured degrades to a fresh
                # session inside ``_resume_or_fresh_session`` — so this
                # is safe even when the failure happened before the
                # session ever produced output.
                #
                # ``switch=True``: the prompt this dispatch carries is
                # the very prompt the failed attempt already sent, so
                # the restored conversation contains it and re-sending
                # it would pay for it twice. Without this the switch
                # inherited the caller's *re-ask* text, and a caller
                # holding a reusable session had its whole prompt
                # re-sent on every capacity error.
                return _query_json_internal(excluded=new_excluded,
                                            resume_session=pinned[0],
                                            switch=True)
            raise
        except VerificationCancelled:
            # 2026-10-22 — the operator stopped this plan. Not a
            # failure, so it is not logged as one and not retried: the
            # generic arm below would say "query_json failed" about a
            # dispatch that a stop request targeted.
            raise
        except Exception as e:
            # 2026-11-01 — same rule as the timeout arm above: a
            # dispatch the wall cap killed fails as a HARD timeout, not
            # as whatever the kill happened to look like from the
            # inside (an empty reply, a broken pipe, a dead process).
            wall_exc = self._query_wall_timeout_error()
            if wall_exc is not None:
                raise wall_exc from e
            duration = int(time.monotonic() - start_time)
            if self.logger:
                self.logger.error("coding_query_json_failed",
                                  f"Claude query_json failed: {e}",
                                  data={"error": str(e)[:500], "duration_sec": duration})
            raise
        finally:
            # The heartbeat belongs to the dispatch, so it must not
            # outlive it, on ANY path out of it: the success path, the
            # fallback path, and every path that raises.  ``stop()``
            # sets the event and joins the thread, so the reporter is
            # gone before this call returns.
            #
            # Only the call that OWNS the reporter stops it: a re-entry
            # (the provider-fallback arm) borrows the one its caller
            # started and must leave it running.
            if owns_progress:
                _progress.stop()
                if self._current_query_reporter is _progress:
                    self._current_query_reporter = None


class VendorCCodingTool(CodingTool):
    """Vendor C Code CLI tool — runs `vendor-c -y -p <prompt>`."""  # kebab-case test_provider marker

    def __init__(self, model: Optional[str] = None, scene: Optional[str] = None):
        self.model = model
        # 2026-11-04 — the scene this instance belongs to.  Vendor C has
        # no per-call ``scene`` parameter (its entry signatures are not
        # allowed to change), so the instance value is the only place the
        # scene can come from — which is why ``create_coding_tool`` has to
        # forward it instead of dropping it.
        self.scene = scene

    def _run_vendor_c(self, prompt: str, system_instruction: Optional[str] = None) -> str:  # kebab-case test_provider marker
        import re
        full_prompt = prompt
        if system_instruction:
            full_prompt = f"{system_instruction}\n\nTask:\n{prompt}"

        cmd = ["vendor-c", "-y", "--no-thinking", "--print", "-p", full_prompt]  # kebab-case test_provider marker
        if self.model:
            cmd += ["-m", self.model]

        result = subprocess.run(cmd, capture_output=True, text=True)
        if result.returncode != 0:
            raise Exception(f"Vendor C CLI failed: {result.stderr or result.stdout}")

        # Extract text from TextPart entries in structured --print output
        text_parts = re.findall(r"TextPart\(type='text', text='(.*?)'\)", result.stdout, re.DOTALL)
        if text_parts:
            # Unescape newlines in captured text
            return '\n'.join(t.replace('\\n', '\n') for t in text_parts)
        # Fallback: return raw stdout if no TextPart found
        return result.stdout

    def query(self, prompt: str, system_instruction: Optional[str] = None,
              retries: int = 3, timeout: Optional[int] = None) -> str:
        # 2026-11-04 — the deployment-level operator requirements go in
        # FIRST, before anything in this method can return.  The closure
        # below captures ``system_instruction`` late-bound, so it picks up
        # the injected value.
        system_instruction = self._apply_pdt_requirements(system_instruction)

        def _query_internal():
            return self._run_vendor_c(prompt, system_instruction)  # kebab-case test_provider marker

        # 2026-09-15: callers omit ``timeout`` now, so
        # inherit the unified budget. Unlike the interactive Claude path
        # there is no internal silence/idle watcher in this plain
        # subprocess/HTTP implementation — an unbounded call would block
        # this thread forever — so fall back to DEFAULT_TOTAL_TIMEOUT.
        #
        # 2026-10-22 — the one-hour hard cap
        # (``HARD_WALL_CLOCK_TIMEOUT_SECONDS``) is NOT added here, and
        # the reason is not that this path was forgotten:
        #   * ``timeout is None`` here means "no figure of my own", and
        #     the fallback below IS a bound (900s) — tighter than the
        #     one-hour cap, not looser. On the Claude path the same
        #     ``None`` meant NOTHING bounded the call, which is why
        #     that one was changed.
        #   * ``HARD_WALL_CLOCK_TIMEOUT_SECONDS`` is declared on
        #     ``ClaudeCodingTool``; this class descends from the
        #     ``CodingTool`` base and has no such attribute.
        #   * There is no quota window to be parked on this path — the
        #     call is one plain ``subprocess.run`` — so the reason a
        #     work clock exists (keep the wait out of the budget) has
        #     nothing here to keep out.
        if timeout is None:
            timeout = self.DEFAULT_TOTAL_TIMEOUT

        with ThreadPoolExecutor(max_workers=1) as executor:
            future = executor.submit(_query_internal)
            try:
                return future.result(timeout=timeout)
            except HardTimeoutError:
                # 2026-09-08: see ClaudeCodingTool — re-raise before
                # the generic TimeoutError arm can wrap it.
                raise
            except FuturesTimeoutError:
                # 2026-10-14 — the ``future.cancel()`` that used to sit
                # here was dead code, and its return value is the wrong
                # thing to reason about: a ``Future`` only cancels while
                # PENDING, and there it returns True, so "cancel() is
                # always False" would be false and would be knocked over
                # by the first counter-example someone constructs. The
                # criterion is the state, not the return: by the time
                # ``result(timeout)`` raises, it has waited out the whole
                # budget, and the worker picked the work item up before
                # it started waiting — so the future is necessarily
                # RUNNING or FINISHED, and ``cancel()`` on either returns
                # False and does nothing.
                #
                # PENDING is reachable on this path only before the
                # submit, never after it. There is nothing to stop here:
                # no kill follows either, only the ``raise`` — and the
                # ``with`` block's ``__exit__`` runs
                # ``shutdown(wait=True)``, so the timeout surfaces as
                # soon as the worker returns regardless of what the
                # timeout did or did not do to it. The four sites in
                # this file (VendorCCodingTool ×2, OpenCodeCodingTool ×2)
                # are all this same shape; the Claude sites are the
                # argument spelled out at :4779.
                raise TimeoutError(f"Query timed out after {timeout} seconds")

    def query_json(self, prompt: str, system_instruction: Optional[str] = None,
                   retries: int = 3, timeout: Optional[int] = None) -> dict:
        # 2026-11-04 — the deployment-level operator requirements go in
        # FIRST, before anything in this method can return — see the note
        # in ``query``.
        system_instruction = self._apply_pdt_requirements(system_instruction)

        json_prompt = prompt + "\n\nIMPORTANT: Return ONLY the JSON object requested, no markdown fencing."

        def _query_json_internal():
            response_text = self._run_vendor_c(json_prompt, system_instruction)  # kebab-case test_provider marker
            from utils.json_repair import parse_llm_json
            return parse_llm_json(response_text)

        # 2026-09-15: callers omit ``timeout`` now, so
        # inherit the unified budget. Unlike the interactive Claude path
        # there is no internal silence/idle watcher in this plain
        # subprocess/HTTP implementation — an unbounded call would block
        # this thread forever — so fall back to DEFAULT_TOTAL_TIMEOUT.
        #
        # 2026-10-22 — the one-hour hard cap
        # (``HARD_WALL_CLOCK_TIMEOUT_SECONDS``) is NOT added here, and
        # the reason is not that this path was forgotten:
        #   * ``timeout is None`` here means "no figure of my own", and
        #     the fallback below IS a bound (900s) — tighter than the
        #     one-hour cap, not looser. On the Claude path the same
        #     ``None`` meant NOTHING bounded the call, which is why
        #     that one was changed.
        #   * ``HARD_WALL_CLOCK_TIMEOUT_SECONDS`` is declared on
        #     ``ClaudeCodingTool``; this class descends from the
        #     ``CodingTool`` base and has no such attribute.
        #   * There is no quota window to be parked on this path — the
        #     call is one plain ``subprocess.run`` — so the reason a
        #     work clock exists (keep the wait out of the budget) has
        #     nothing here to keep out.
        if timeout is None:
            timeout = self.DEFAULT_TOTAL_TIMEOUT

        with ThreadPoolExecutor(max_workers=1) as executor:
            future = executor.submit(_query_json_internal)
            try:
                return future.result(timeout=timeout)
            except HardTimeoutError:
                # 2026-09-08: re-raise before the generic arm.
                raise
            except FuturesTimeoutError:
                # 2026-10-14 — dead ``future.cancel()`` removed; the future
                # is necessarily RUNNING by this point. Criterion and the
                # PENDING boundary are argued at the ``query`` arm above.
                raise TimeoutError(f"Query timed out after {timeout} seconds")


class OpenCodeCodingTool(CodingTool):
    """OpenCode AI coding tool using opencode CLI."""

    def __init__(self, scene: Optional[str] = None):
        # 2026-11-04 — the scene this instance belongs to.  OpenCode's
        # entry signatures are not allowed to change (they have no per-call
        # ``scene`` parameter), so the instance value is the only place the
        # scene can come from — which is why ``create_coding_tool`` has to
        # forward it instead of dropping it.
        self.scene = scene

    def _run_opencode(self, prompt: str) -> str:
        """Run opencode CLI."""
        result = subprocess.run(
            ["opencode", "run"],
            input=prompt,
            capture_output=True,
            text=True
        )
        if result.returncode != 0:
            raise Exception(f"OpenCode failed: {result.stderr or result.stdout}")
        return result.stdout

    def query(self, prompt: str, system_instruction: Optional[str] = None,
              retries: int = 3, timeout: Optional[int] = None) -> str:
        """Query OpenCode AI."""
        # 2026-11-04 — the deployment-level operator requirements go in
        # FIRST, before anything in this method can return — see the note
        # in ``VendorCCodingTool.query``.  OpenCode has no per-call
        # ``scene`` parameter, so the instance value is what gets used.
        system_instruction = self._apply_pdt_requirements(system_instruction)

        def _query_internal():
            full_prompt = prompt
            if system_instruction:
                full_prompt = f"{system_instruction}\n\nTask:\n{prompt}"

            return self._run_opencode(full_prompt)

        # 2026-09-15: callers omit ``timeout`` now, so
        # inherit the unified budget. Unlike the interactive Claude path
        # there is no internal silence/idle watcher in this plain
        # subprocess/HTTP implementation — an unbounded call would block
        # this thread forever — so fall back to DEFAULT_TOTAL_TIMEOUT.
        #
        # 2026-10-22 — the one-hour hard cap
        # (``HARD_WALL_CLOCK_TIMEOUT_SECONDS``) is NOT added here, and
        # the reason is not that this path was forgotten:
        #   * ``timeout is None`` here means "no figure of my own", and
        #     the fallback below IS a bound (900s) — tighter than the
        #     one-hour cap, not looser. On the Claude path the same
        #     ``None`` meant NOTHING bounded the call, which is why
        #     that one was changed.
        #   * ``HARD_WALL_CLOCK_TIMEOUT_SECONDS`` is declared on
        #     ``ClaudeCodingTool``; this class descends from the
        #     ``CodingTool`` base and has no such attribute.
        #   * There is no quota window to be parked on this path — the
        #     call is one plain ``subprocess.run`` — so the reason a
        #     work clock exists (keep the wait out of the budget) has
        #     nothing here to keep out.
        if timeout is None:
            timeout = self.DEFAULT_TOTAL_TIMEOUT

        with ThreadPoolExecutor(max_workers=1) as executor:
            future = executor.submit(_query_internal)
            try:
                return future.result(timeout=timeout)
            except HardTimeoutError:
                # 2026-09-08: see ClaudeCodingTool.
                raise
            except FuturesTimeoutError:
                # 2026-10-14 — dead ``future.cancel()`` removed; the future
                # is necessarily RUNNING by this point. Criterion and the
                # PENDING boundary are argued at ``VendorCCodingTool.query``.
                raise TimeoutError(f"Query timed out after {timeout} seconds")

    def query_json(self, prompt: str, system_instruction: Optional[str] = None,
                 retries: int = 3, timeout: Optional[int] = None) -> dict:
        """Query OpenCode AI and expect JSON response."""
        # 2026-11-04 — the deployment-level operator requirements go in
        # FIRST, before anything in this method can return — see the note
        # in ``query``.
        system_instruction = self._apply_pdt_requirements(system_instruction)

        def _query_json_internal():
            full_prompt = prompt
            if system_instruction:
                full_prompt = f"{system_instruction}\n\nTask:\n{prompt}"

            full_prompt += "\n\nIMPORTANT: Return ONLY the JSON object requested."

            response_text = self._run_opencode(full_prompt)
            from utils.json_repair import parse_llm_json
            return parse_llm_json(response_text)

        # 2026-09-15: callers omit ``timeout`` now, so
        # inherit the unified budget. Unlike the interactive Claude path
        # there is no internal silence/idle watcher in this plain
        # subprocess/HTTP implementation — an unbounded call would block
        # this thread forever — so fall back to DEFAULT_TOTAL_TIMEOUT.
        #
        # 2026-10-22 — the one-hour hard cap
        # (``HARD_WALL_CLOCK_TIMEOUT_SECONDS``) is NOT added here, and
        # the reason is not that this path was forgotten:
        #   * ``timeout is None`` here means "no figure of my own", and
        #     the fallback below IS a bound (900s) — tighter than the
        #     one-hour cap, not looser. On the Claude path the same
        #     ``None`` meant NOTHING bounded the call, which is why
        #     that one was changed.
        #   * ``HARD_WALL_CLOCK_TIMEOUT_SECONDS`` is declared on
        #     ``ClaudeCodingTool``; this class descends from the
        #     ``CodingTool`` base and has no such attribute.
        #   * There is no quota window to be parked on this path — the
        #     call is one plain ``subprocess.run`` — so the reason a
        #     work clock exists (keep the wait out of the budget) has
        #     nothing here to keep out.
        if timeout is None:
            timeout = self.DEFAULT_TOTAL_TIMEOUT

        with ThreadPoolExecutor(max_workers=1) as executor:
            future = executor.submit(_query_json_internal)
            try:
                return future.result(timeout=timeout)
            except HardTimeoutError:
                # 2026-09-08: re-raise before the generic arm.
                raise
            except FuturesTimeoutError:
                # 2026-10-14 — dead ``future.cancel()`` removed; the future
                # is necessarily RUNNING by this point. Criterion and the
                # PENDING boundary are argued at ``VendorCCodingTool.query``.
                raise TimeoutError(f"Query timed out after {timeout} seconds")


# ---------------------------------------------------------------------------
# Scripted LLM mode — the strict double at the process boundary
# ---------------------------------------------------------------------------
#
# 2026-10-24 — an end-to-end run wants everything real: real git, the real
# filesystem, real SQLite, real FastAPI.  The one thing it cannot have is a
# real LLM, because the model is the only non-deterministic part of the
# pipeline, and a run that answers differently every time is a run nobody
# can verify.  So the LLM gets replaced — and only the LLM.
#
# The switch is OFF by default, and when it is off not one line of the
# existing path changes: the mode is read from the environment at the call
# site, so an unset variable leaves the old code running verbatim.
#
# Two rules make the double worth trusting:
#
#   1. It never falls back.  A prompt nobody registered raises.  It does
#      not answer with an empty string (which downstream code would read as
#      a legitimate empty answer), and it does not quietly spend a real
#      provider call to fill the hole.
#   2. It fails at startup.  A script directory that is not there is a
#      misconfiguration, and a misconfiguration that only shows up as a
#      wrong answer three phases later is worth nothing.
#
# The on-disk contract — what the E2E harness writes:
#
#   <script_dir>/registry.json   {"prompts": {"<key>": "<matcher>"}}
#   <script_dir>/<key>.txt       the canned answer for that key
#
# ``<matcher>`` is the text that identifies the prompt: the whole prompt, or
# any stable fragment of it.  Real prompts carry timestamps, plan ids and
# file contents, so an exact match is rarely available; the most specific
# fragment wins, so a narrow matcher beats the catch-all it is contained in.

#: The environment variable that switches the strict double on.
LLM_MODE_ENV = "PDT_LLM_MODE"

#: The environment variable naming the directory that holds the fixtures.
LLM_SCRIPT_DIR_ENV = "PDT_LLM_SCRIPT_DIR"

#: The mode value that activates the double.
LLM_MODE_SCRIPTED = "scripted"

#: The registry file inside the script directory.
SCRIPT_REGISTRY_FILENAME = "registry.json"


class ScriptedLLMError(RuntimeError):
    """The scripted double could not answer.

    A ``RuntimeError`` so that "the double refused" is one
    ``except RuntimeError`` away from every caller, and so it can never be
    mistaken for a successful — if empty — answer.
    """


def llm_mode() -> str:
    """The active LLM mode, lowercased; empty when the double is off."""
    return (os.environ.get(LLM_MODE_ENV) or "").strip().lower()


def scripted_mode_enabled() -> bool:
    """True when the strict double is switched on."""
    return llm_mode() == LLM_MODE_SCRIPTED


def _scripted_script_dir(script_dir: Optional[str] = None) -> str:
    """The directory holding the fixtures.

    The environment variable is the contract.  An explicit argument wins,
    so one tool can be pointed at another set of fixtures.
    """
    value = (script_dir or os.environ.get(LLM_SCRIPT_DIR_ENV) or "").strip()
    if not value:
        raise ScriptedLLMError(
            f"scripted LLM mode is on but {LLM_SCRIPT_DIR_ENV} is not set"
        )
    return value


class ScriptedLLMRegistry:
    """The scripted answers registered for one script directory.

    See the module comment above for the on-disk contract.
    """

    def __init__(self, script_dir: str):
        self.script_dir = Path(script_dir).expanduser()
        if not self.script_dir.exists():
            raise ScriptedLLMError(
                f"scripted LLM mode: script directory does not exist: {self.script_dir}"
            )
        if not self.script_dir.is_dir():
            raise ScriptedLLMError(
                f"scripted LLM mode: script path is not a directory: {self.script_dir}"
            )
        # Read the registry once here, so a broken fixture set is a
        # startup failure rather than a surprise mid-run.  Every lookup
        # reads it again, so a fixture edited between two calls counts.
        self._load_entries()

    @property
    def registry_path(self) -> Path:
        return self.script_dir / SCRIPT_REGISTRY_FILENAME

    def keys(self) -> List[str]:
        """The registered prompt keys, in registry order."""
        return [key for key, _, _ in self._load_entries()]

    def _load_entries(self) -> List[Tuple[str, str, str]]:
        """The ``(key, matcher, response file)`` rows, in registry order."""
        path = self.registry_path
        if not path.is_file():
            raise ScriptedLLMError(
                f"scripted LLM mode: registry file not found: {path}"
            )
        try:
            raw = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError) as exc:
            raise ScriptedLLMError(
                f"scripted LLM mode: cannot read registry {path}: {exc}"
            ) from exc
        if not isinstance(raw, dict):
            raise ScriptedLLMError(
                f"scripted LLM mode: registry {path} must be a JSON object"
            )
        # The canonical shape is ``{"prompts": {...}}``; the flat
        # ``{"<key>": "<matcher>"}`` is accepted as a shorthand.
        table = raw.get("prompts", raw)
        if not isinstance(table, dict):
            raise ScriptedLLMError(
                f"scripted LLM mode: registry {path} has no 'prompts' object"
            )
        entries: List[Tuple[str, str, str]] = []
        for key, spec in table.items():
            matcher, filename = self._parse_entry(key, spec)
            entries.append((str(key), matcher, filename))
        return entries

    @staticmethod
    def _parse_entry(key: str, spec) -> Tuple[str, str]:
        """The matcher and the response file name of one registry entry."""
        if isinstance(spec, str):
            matcher, filename = spec, f"{key}.txt"
        elif isinstance(spec, dict):
            matcher = spec.get("match", "")
            filename = spec.get("file") or f"{key}.txt"
        else:
            raise ScriptedLLMError(
                f"scripted LLM mode: prompt '{key}' must map to a matcher "
                f"string or an object, got {type(spec).__name__}"
            )
        if not isinstance(matcher, str) or not matcher.strip():
            raise ScriptedLLMError(
                f"scripted LLM mode: prompt '{key}' has no matcher to identify it by"
            )
        if not isinstance(filename, str) or not filename.strip():
            raise ScriptedLLMError(
                f"scripted LLM mode: prompt '{key}' has no response file name"
            )
        return matcher, filename

    def resolve(self, prompt: str) -> Tuple[str, str]:
        """The ``(key, response file)`` registered for ``prompt``.

        Raises ``ScriptedLLMError`` when no entry matches — that is the
        "no fallback" rule, and it is the whole point of the double.
        """
        text = prompt or ""
        entries = self._load_entries()
        # An exact match wins outright.
        for key, matcher, filename in entries:
            if text == matcher:
                return key, filename
        # Otherwise the most specific fragment wins: a narrow matcher
        # beats the catch-all it is contained in.
        best = None
        for key, matcher, filename in entries:
            if matcher in text:
                if best is None or len(matcher) > len(best[1]):
                    best = (key, matcher, filename)
        if best is not None:
            return best[0], best[2]
        registered = ", ".join(key for key, _, _ in entries) or "none"
        raise ScriptedLLMError(
            f"scripted LLM mode: no scripted response is registered for this "
            f"prompt: {text[:200]!r} (registered keys: {registered})"
        )

    def response(self, prompt: str) -> str:
        """The scripted answer for ``prompt``, verbatim."""
        key, filename = self.resolve(prompt)
        path = self.script_dir / filename
        if not path.is_file():
            raise ScriptedLLMError(
                f"scripted LLM mode: no response file for prompt '{key}': {path}"
            )
        try:
            return path.read_text(encoding="utf-8")
        except OSError as exc:
            raise ScriptedLLMError(
                f"scripted LLM mode: cannot read response file {path}: {exc}"
            ) from exc


class ScriptedCodingTool(CodingTool):
    """The strict double: every answer comes from a fixture file.

    It is a ``CodingTool`` like any other, so every caller keeps
    working; what changes is where the answer comes from.  Nothing here
    spawns a process, opens a socket or reads a credential.
    """

    def __init__(self, script_dir: Optional[str] = None, cwd: Optional[str] = None,
                 logger=None, scene: Optional[str] = None):
        self.script_dir = _scripted_script_dir(script_dir)
        self.registry = ScriptedLLMRegistry(self.script_dir)
        self.cwd = cwd
        self.logger = logger
        self.scene = scene
        # Duck-type the attributes callers reach for on a real tool, so a
        # scripted run fails on the ANSWER and never on an AttributeError
        # three layers up.
        self.model = None
        self.model_type = "medium"
        self.model_map = {}
        self.provider_priority = []
        self.base_url = None
        self.auth_token = None
        self.mcp_config = None
        self.settings = None
        self.hook_stdin = {}
        self.current_call_model = None
        # 2026-11-04 — the system instruction the double was **told**, i.e.
        # after the deployment requirements have been injected into it.
        # The double has no provider to observe, so this attribute is the
        # only window into what the model would have seen; it is the
        # assertion surface for the injection mechanism under scripted
        # mode.  ``None`` until the first call.
        self.last_system_instruction: Optional[str] = None

    def query(self, prompt: str, system_instruction: Optional[str] = None,
              retries: int = 3, timeout: Optional[int] = None,
              model_type: Optional[str] = None,
              scene: Optional[str] = None) -> str:
        """The scripted answer for ``prompt``.

        The keyword surface matches ``ClaudeCodingTool.query``, so a
        caller cannot tell the two apart by the call it makes.
        """
        # 2026-11-04 — the deployment-level operator requirements go in
        # FIRST, before the answer is read — see the note in
        # ``VendorCCodingTool.query``.  A scripted run must see the same
        # requirements a live run would, or the requirement's reach would
        # depend on which mode the deployment happens to be in.
        system_instruction = self._apply_pdt_requirements(system_instruction, scene)
        # 2026-11-04 — recorded **after** the injection: what is recorded
        # has to be what the model would have been told.
        self.last_system_instruction = system_instruction
        return self.registry.response(prompt)

    def query_json(self, prompt: str, system_instruction: Optional[str] = None,
                   retries: int = 3, timeout: Optional[int] = None,
                   model_type: Optional[str] = None,
                   allowed_tools: Optional[list] = None,
                   scene: Optional[str] = None,
                   excluded_providers: Optional[Iterable[str]] = None) -> dict:
        """The scripted answer for ``prompt``, parsed as JSON.

        Parsed with the same helper the live path uses, so a fixture
        written as a fenced JSON block behaves the way it would live.  A
        fixture that is not JSON raises ``json.JSONDecodeError`` — the
        same exception the live path raises, so the caller's recovery
        code is the same code.

        ``excluded_providers`` is accepted for the same reason the rest
        of the keyword surface is: the double has no provider to pick,
        so the argument is ignored — but accepting it keeps a caller
        that passes it from blowing up on the double instead of on the
        answer.
        """
        # 2026-11-04 — the injection happens first and the result is
        # recorded, so ``query_json`` observes the same thing ``query``
        # does — see the note in ``query``.
        system_instruction = self._apply_pdt_requirements(system_instruction, scene)
        self.last_system_instruction = system_instruction
        from utils.json_repair import parse_llm_json
        return parse_llm_json(self.registry.response(prompt))


def _scripted_registry() -> ScriptedLLMRegistry:
    """The registry for the configured script directory.

    Built per call: the fixtures are files, and a file that changed
    between two calls must be honoured.  A directory that is not there
    raises — the double never falls back to the network, not even on the
    first call.
    """
    return ScriptedLLMRegistry(_scripted_script_dir())


#: The tools the factory builds WITHOUT handing them the working root.
#:
#: ``create_coding_tool`` refuses a caller that names no root — that
#: check sits above every branch — but two of its branches build a tool
#: that does not *carry* the root onwards: the vendor-c and opencode
#: adapters spawn their CLI without ``cwd=``, so their child runs in the
#: backend server's working directory instead of the tree the call is
#: about.
#:
#: That gap is written down here rather than left to be discovered.  The
#: gate in ``backend/tests/unit/test_coding_tool_work_root.py``
#: (``test_every_factory_branch_either_carries_the_root_or_is_pinned``)
#: reads this list, so a *third* branch that drops the root fails the
#: gate instead of joining the list quietly — and a listed tool that
#: stops dropping the root fails it too, because a pin that outlives the
#: gap it names is a hole in the gate.
#:
#: Closing the gap means giving those two adapters a root, which in turn
#: means threading one into the executor path that builds them.  That is
#: a separate change; until it lands, the gap is pinned here rather than
#: left silent.
FACTORY_TOOLS_WITHOUT_A_WORKING_ROOT = ("VendorCCodingTool", "OpenCodeCodingTool")


def create_coding_tool(tool_type: Optional[str] = None, logger=None,
                       scene: Optional[str] = None,
                       *,
                       cwd: Union[str, Path]) -> CodingTool:
    """Factory function to create the appropriate coding tool.

    Args:
        tool_type: Tool type — 'claude', 'vendor-c', 'opencode', or None (auto from env).  # kebab-case test_provider marker
        cwd: Working directory for the tool — the tree the call is
            about.  Required, and checked before anything is built
            (2026-10-29): a tool with no named root runs its child in
            the backend server's working directory, which is a
            different checkout.
        logger: Optional logger for structured logging.
        scene: Workflow scene for provider routing (2026-09-13). Forwarded
            to ``ClaudeCodingTool`` and (2026-11-04) to
            ``VendorCCodingTool`` and ``OpenCodeCodingTool``.

        In scripted mode (``PDT_LLM_MODE=scripted``) the strict double
        replaces the tool entirely: the scripted mode answers every LLM
        call from a fixture file, so which CLI would have run is
        irrelevant — and letting it run would put a real provider call
        back on the table.

    Returns:
        CodingTool instance.
    """
    # 2026-10-29 — the working root is checked here, before any branch.
    #
    # The factory is where the routes build their tools, so it is the
    # last place where "no root" could still be translated into a tool
    # that runs somewhere else.  It refuses instead: the check sits
    # *above* the scripted branch on purpose, because a scripted run
    # is still a run that records which tree it belongs to.
    if cwd is None or not str(cwd).strip():
        err = ValueError("explicit cwd required")
        err.add_note(
            "create_coding_tool must be told which checkout the call is "
            "about — a tool with no named root runs its child in the "
            "backend server's working directory."
        )
        raise err

    if scripted_mode_enabled():
        return ScriptedCodingTool(cwd=cwd, logger=logger, scene=scene)

    if tool_type is None:
        tool_type = os.environ.get("PDT_DEFAULT_CODING_TOOL", "claude").lower()

    if tool_type == "vendor-c":  # kebab-case test_provider marker
        # 2026-11-04 — the scene used to be dropped here.  Vendor C has no
        # per-call ``scene`` parameter, so the instance value is the only
        # place it can live; dropping it made the vendor-c path the one
        # provider that never saw the deployment's requirements.
        # 2026-11-12 — this branch does NOT hand the working root to the
        # tool it builds: ``VendorCCodingTool`` spawns its CLI without
        # ``cwd=``, so the child runs in the backend server's working
        # directory.  The factory still refuses a caller that names no
        # root (the check above), and the gap is pinned in
        # ``FACTORY_TOOLS_WITHOUT_A_WORKING_ROOT`` — the gate reads that
        # list, so this branch is a written-down gap and not a silent one.
        return VendorCCodingTool(scene=scene)
    elif tool_type == "opencode":
        # 2026-11-04 — the scene used to be dropped here.  OpenCode has no
        # per-call ``scene`` parameter, so the instance value is the only
        # place it can live; dropping it made the opencode path the one
        # provider that never saw the deployment's requirements.
        # 2026-11-12 — same gap as the vendor-c branch above: the root is
        # checked above but not carried into the tool, and the pin in
        # ``FACTORY_TOOLS_WITHOUT_A_WORKING_ROOT`` is what keeps it
        # visible to the gate.
        return OpenCodeCodingTool(scene=scene)
    else:
        return ClaudeCodingTool(cwd=cwd, logger=logger, scene=scene)


class HardTimeoutError(TimeoutError):
    """Raised when the inner adaptive timer fires after ``total_sec``
    seconds of subprocess stdout silence (the "wall-clock cap" signal).

    Subclass of ``TimeoutError`` for backward compatibility with callers
    that already catch ``TimeoutError``, but distinct enough that the
    verification / task-execution layers can route it through the
    auto-split / auto-refine path instead of the generic failure path.

    A normal ``TimeoutError`` from ``asyncio.wait_for`` (e.g. the outer
    1-hour wall-clock cap in :class:`verification_subagent.VerificationSubAgent`)
    is NOT this exception — those still surface as ``TimeoutError`` to
    the caller, which is the existing behavior.

    Why a separate class:
      * Auto-split on hard timeout (per 2026-09-08 plan) requires
        distinguishing "subprocess silent for 15 min → split it" from
        "outer asyncio cap hit → keep moving". The latter can fire on
        a healthy long-running pytest that was just unlucky with the
        cap; the former genuinely means the task is too big.
      * Log marker ``[HARD TIMEOUT]`` is emitted at the same site
        (``_total_timer`` body) where this exception is raised, so
        operator-visible signal and exception type are 1:1.

    Note: ``TimeoutError`` inherits from ``OSError`` which has a
    restricted ``__init__`` (errno/strerror/filename only). We bypass
    that by setting attributes directly on ``self`` instead of via
    ``super().__init__``.
    """
    def __init__(self, total_sec: int, elapsed: float, last_line: str = ""):
        # Skip super().__init__ because TimeoutError(=OSError) only
        # accepts errno/strerror/filename. Set attributes directly.
        self.total_sec = total_sec
        self.elapsed = elapsed
        self.last_line = last_line
        # Build a useful message and store on args[0] so str(exc)
        # works as expected. Bypass OSError's special-cased __init__
        # by NOT calling super().__init__ — we set args ourselves.
        message = (
            f"Hard timeout after {total_sec}s of stdout silence "
            f"(elapsed={elapsed:.1f}s, last_line={last_line[:80]!r})"
        )
        # Exception.__init__ accepts a single message arg safely; this
        # avoids OSError's errno/strerror/filename constraint entirely.
        Exception.__init__(self, message)

    @classmethod
    def for_work_budget(cls, total_sec: int, elapsed: float) -> "HardTimeoutError":
        """The hard cap expired on *work* time rather than on silence.

        The plain constructor describes the case it was written for: the
        inner watcher fired after ``total_sec`` seconds of stdout
        silence. This one is the layer above it — a dispatch that keeps
        printing and never trips the silence watcher, but spends more
        than the budget in actual work.

        The routing is the same (the auto-split path keys on the class,
        not on the message) and the diagnostics are the same shape
        (``total_sec`` / ``elapsed`` are read by the layers above), but
        the description has to differ: "of stdout silence" would be a
        lie about a call that was never silent.
        """
        exc = cls(total_sec, elapsed, "")
        exc.args = (
            f"Hard timeout after {total_sec}s of work time "
            f"(elapsed={elapsed:.1f}s of wall clock)",
        )
        return exc

    @classmethod
    def for_wall_cap(cls, cap_sec: float, elapsed: float) -> "HardTimeoutError":
        """The hard cap expired on WALL-CLOCK time.

        Neither of the other two flavours describes this case, and
        claiming one of them would be a lie in the log: the dispatch
        was not silent (it may have been printing the whole time) and
        it was not spending "work time" on somebody's clock — it was
        simply outstaying the ceiling the caller set for it.

        The routing is the same (the auto-split path keys on the class,
        not on the message).
        """
        exc = cls(total_sec=int(cap_sec), elapsed=elapsed, last_line="")
        exc.args = (
            f"Hard timeout after {cap_sec:.0f}s of wall clock "
            f"(elapsed={elapsed:.1f}s) — the dispatch was killed by the "
            f"wall cap",
        )
        return exc

