"""Backend-agnostic contract types for the harness layer.

Why this module exists
======================

Every way this codebase drives a coding agent ends the same way: build
an argv, spawn a process, read a stream of events out of it, and decide
what the exit code *meant*. Each harness did all four steps inline, in
its own slightly different shape, so a change to one of them had to be
written three times and the three copies drifted — a flag that one
harness spelled ``--allowed-tools`` and another spelled
``--allowedTools``, an event type one harness reported as ``result`` and
another reported as ``assistant_done``.

This module is the one place where those four steps are described as
*data* instead of as code. It holds no I/O, no process handling and no
provider knowledge. An adapter (any object satisfying :class:`Harness`)
turns a :class:`TaskInvocation` into a :class:`HarnessInvocation`,
parses the child's output into :class:`HarnessEvent` objects, and
classifies the exit into a :class:`HarnessOutcome`. The runner above it
never learns which harness it is driving.

Three layers of contract
------------------------

1. **Request** — :class:`TaskInvocation` says what the caller wants
   done, in terms no single harness owns.
2. **Process** — :class:`HarnessInvocation` says how to spawn it;
   :class:`HarnessEvent` and :class:`HarnessResult` say what came back.
3. **Verdict** — :class:`HarnessOutcome` says what the run *meant*, over
   a closed set of kinds, so the runner can branch on the verdict
   instead of pattern-matching free text.

Immutability
-------------

Every dataclass here is frozen except for one field:
:class:`HarnessEvent.raw`, the untouched payload an event was parsed
out of. Everything else raises ``FrozenInstanceError`` on assignment,
because a contract object that can be rewritten after the fact is a
contract nobody can rely on — the runner hands one to a handler, and a
handler able to rewrite it turns the contract into a suggestion.
"""

from __future__ import annotations

from contextlib import AbstractContextManager
from dataclasses import FrozenInstanceError, dataclass, field
from enum import Enum
from typing import (
    Any,
    Callable,
    Dict,
    FrozenSet,
    Iterable,
    List,
    Optional,
    Protocol,
    Sequence,
    Tuple,
    runtime_checkable,
)

__all__ = [
    "SessionMode",
    "SessionRef",
    "TaskInvocation",
    "HarnessInvocation",
    "HarnessEvent",
    "HarnessCapabilities",
    "HarnessOutcome",
    "HarnessResult",
    "ProfileBinding",
    "Harness",
    "HarnessConfigError",
    "SUBAGENTS_CAPABILITY",
    "capability_missing_error",
    "assert_subagents_supported",
    "HOOK_CHANNEL_NATIVE",
    "HOOK_CHANNEL_PLUGIN",
    "HOOK_CHANNEL_STREAM_EQUIVALENT",
    "HOOK_CHANNEL_UNAVAILABLE",
    "HOOK_CHANNELS",
    "HOOK_CHANNELS_WITH_A_ROW",
    "HOOK_CAPABILITIES",
    "PRE_TOOL_USE_CAPABILITY",
    "POST_TOOL_USE_CAPABILITY",
    "assert_hook_channels",
    "post_tool_use_channel",
    "assert_post_tool_use_channel",
    "accounting_usage",
    "record_subagent_usage",
    "PermissionMode",
    "EquivalenceLevel",
    "CLAUDE_CORE_TOOLS",
    "SKILL_SUPPORT_NATIVE",
    "SKILL_SUPPORT_NONE",
    "REPO_INSTRUCTIONS_LOADED",
    "REPO_INSTRUCTIONS_LOADED_TRUNCATED",
    "REPO_INSTRUCTIONS_NOT_LOADED",
    "REPO_INSTRUCTION_STATUSES",
    "CONTEXT_OVERFLOW_COMPACT",
    "CONTEXT_OVERFLOW_FAIL",
    "CONTEXT_OVERFLOW_KINDS",
    "SKILL_KIND_SKILL",
    "SKILL_KIND_SLASH_COMMAND",
    "RepoInstructionFile",
    "RepoInstructions",
    "ContextCeiling",
    "SkillEquivalent",
    "estimate_tokens",
    "check_context_ceiling",
    "resolve_permission_mode",
    "unknown_tools",
    "ADVISOR_OFF",
    "EFFORT_LEVELS",
    "validate_advisor",
    "validate_effort",
    "OUTCOME_OK",
    "OUTCOME_MODEL_ERROR",
    "OUTCOME_TIMEOUT",
    "OUTCOME_PERMISSION_DENIED",
    "OUTCOME_CONFIG_ERROR",
    "OUTCOME_SIGNALED",
    "OUTCOME_UNKNOWN",
    "OUTCOME_KINDS",
]


class HarnessConfigError(RuntimeError):
    """A harness is configured in a way it cannot run.

    Raised while an adapter is being built — a missing binary, a
    settings file that does not exist, a profile bound to a harness that
    does not implement it. It is deliberately its own type and not a
    ``ValueError``: the caller can catch it and report a configuration
    problem instead of a bad argument, and the runner maps it onto the
    ``config_error`` outcome rather than onto a generic failure.

    The refusal carries a payload as well as a message. A reader that
    only has the exception can check *why* the run was refused and
    *which* capability was missing without parsing the text; the text
    says the same two things in words, for the reader that only has the
    log.

    Attributes:
        reason: Why the run was refused, in the vocabulary the layer
            above reads — ``capability_missing`` for a capability the
            backend does not have. ``None`` when the refusal did not
            come from a missing capability.
        capability: The name of the capability that is missing, or
            ``None`` when the refusal named none.
    """

    def __init__(
        self,
        message: str,
        *,
        reason: Optional[str] = None,
        capability: Optional[str] = None,
    ) -> None:
        """Build the refusal, with the payload it carries.

        Args:
            message: What went wrong, in words.
            reason: Why the run was refused, if the refusal has a
                reason the layer above reads.
            capability: The capability that is missing, if the refusal
                names one.

        Returns:
            Nothing.
        """
        super().__init__(message)
        self.reason = reason
        self.capability = capability


class PermissionMode(str, Enum):
    """The permission modes a request may name.

    They are the claude CLI's own modes, and they are the whole
    vocabulary a request speaks: a mode outside this set is refused by
    name rather than guessed at, because a guess is how a request ends
    up running with a permission nobody asked for.

    Every backend answers this vocabulary in its own terms — the same
    four modes mean four different things on two different CLIs — and
    the answer is written down where the backend can be asked for it
    (see :data:`harness.mcode.PERMISSION_MODE_EQUIVALENTS`).

    Attributes:
        DEFAULT: The CLI's own default — the run asks before it acts.
        ACCEPT_EDITS: File edits are accepted; everything else asks.
        PLAN: The run reads and plans, and does not act.
        BYPASS_PERMISSIONS: Nothing asks. An unattended dispatch needs
            this one, and it is what a request starts from.
    """

    DEFAULT = "default"
    ACCEPT_EDITS = "acceptEdits"
    PLAN = "plan"
    BYPASS_PERMISSIONS = "bypassPermissions"


class EquivalenceLevel(str, Enum):
    """How close one backend's answer is to what was asked for.

    Attributes:
        EQUIVALENT: The same thing under another name. A request that
            asks for it can be honoured as asked.
        PARTIAL: The same job with a difference that is written down.
            The task runs, and the difference is in the backend's own
            table -- in words, per item -- rather than left for the
            caller to discover at run time.
        MISSING: There is no counterpart on this backend, so a request
            that needs it is refused — never answered with the closest
            thing, which would be a different request.
    """

    EQUIVALENT = "equivalent"
    PARTIAL = "partial"
    MISSING = "missing"


#: The tools a request may name, and the vocabulary every backend is
#: measured against.
#:
#: They are the tools of the claude CLI, because that is the vocabulary
#: a dispatch is written in. A backend that has all of them runs a task
#: that asks for any of them; a backend that lacks one refuses the
#: tasks that need it.
CLAUDE_CORE_TOOLS: Tuple[str, ...] = (
    "Bash",
    "Read",
    "Edit",
    "Write",
    "Grep",
    "Glob",
    "WebFetch",
    "WebSearch",
    "Task",
    "NotebookEdit",
    "TodoWrite",
)

#: The skill support a backend declares: it can load a skill by name.
SKILL_SUPPORT_NATIVE = "native"

#: The skill support a backend declares when it cannot load a skill by
#: name at all.
SKILL_SUPPORT_NONE = "none"


#: The channel a backend declares when the CLI runs the hook itself.
#:
#: The claude CLI installs its hooks in its own settings file and runs
#: them itself, so a hook of its own is a hook it runs.
HOOK_CHANNEL_NATIVE = "native"

#: The channel a backend declares when the hook runs as a *plugin* the
#: CLI loads, rather than as a hook of the CLI's own.
#:
#: The MiniMax Code CLI loads a plugin package and runs the hook inside
#: it, so a hook that reaches a run through that package is a plugin
#: hook -- and saying so is the difference between a channel that can
#: be checked and one that cannot.
HOOK_CHANNEL_PLUGIN = "plugin"

#: The channel a backend declares when the CLI runs no hook at all and
#: the same work arrives on the run's own stream instead.
HOOK_CHANNEL_STREAM_EQUIVALENT = "stream_equivalent"

#: The channel a backend declares when it has no such channel.
#:
#: This is a true answer, not a failure: a CLI that runs no hook of its
#: own says so, and the layer above decides what that means for the
#: run it is about to start.
HOOK_CHANNEL_UNAVAILABLE = "unavailable"

#: The channels a hook capability may be declared as.
#:
#: The set is closed because the declaration is acted on: a channel
#: nobody can check is not a channel, and a run whose channel is not
#: checked is a run that may be degraded in silence.
HOOK_CHANNELS: FrozenSet[str] = frozenset(
    {
        HOOK_CHANNEL_NATIVE,
        HOOK_CHANNEL_PLUGIN,
        HOOK_CHANNEL_STREAM_EQUIVALENT,
        HOOK_CHANNEL_UNAVAILABLE,
    }
)

#: The capability that says which channel a backend's pre-tool-use hook
#: travels on.
#:
#: This is the channel PDT's write guard reaches a run through, so it
#: is the channel a dispatch has to be able to check before it starts
#: anything.
PRE_TOOL_USE_CAPABILITY = "hooks_pre_tool_use"

#: The capability that says which channel a backend's post-tool-use
#: accounting travels on.
POST_TOOL_USE_CAPABILITY = "hooks_post_tool_use"

#: The hook capabilities a capability set carries.
HOOK_CAPABILITIES: Tuple[str, ...] = (
    PRE_TOOL_USE_CAPABILITY,
    POST_TOOL_USE_CAPABILITY,
)

#: The channels that carry a row to the sub-agent ledger.
#:
#: A sub-agent run's cost is written down by somebody: either by the
#: backend's own hook -- the CLI's own machinery (``native``), or the
#: hook inside a plugin package the CLI loads (``plugin``) -- or by the
#: dispatch itself, from the usage the run's canonical result event
#: carries (``stream_equivalent``).  The channel that is not in here
#: carries nothing, and a run whose cost travels on it cannot be
#: accounted for.
#:
#: The set lives here, next to :data:`HOOK_CHANNELS`, because it is a
#: fact about the same vocabulary: a second copy of it is a second
#: rule, and a second rule is one that can disagree with the first.
HOOK_CHANNELS_WITH_A_ROW: FrozenSet[str] = frozenset(
    {
        HOOK_CHANNEL_NATIVE,
        HOOK_CHANNEL_PLUGIN,
        HOOK_CHANNEL_STREAM_EQUIVALENT,
    }
)


#: The value a request names when it wants no advisor at all.
#:
#: It is a value rather than the absence of one: "consult nobody" is a
#: decision, and a decision that cannot be spelled out cannot be told
#: apart from a decision nobody made.
ADVISOR_OFF = "off"


#: The reasoning-effort levels a request may name.
#:
#: The vocabulary is the one the routing configuration uses -- the same
#: five words, in the same spelling -- so a tier that pins an effort
#: means the same thing whichever backend runs the task. The two tables
#: are pinned to be the same set by a test: a copy that drifts apart
#: would make a pin mean one thing on one backend and nothing at all on
#: the other.
EFFORT_LEVELS: FrozenSet[str] = frozenset(
    {"low", "medium", "high", "xhigh", "max"}
)


def validate_advisor(value: str) -> str:
    """The advisor a request names, or a refusal naming the legal ones.

    An advisor is either the word ``off`` -- consult nobody -- or a
    ``provider/model`` pair, which is how the backend that has one
    spells the model it should consult.

    Args:
        value: The advisor, as the request spelled it.

    Returns:
        The advisor, normalised.

    Raises:
        HarnessConfigError: The value is neither ``off`` nor a
            ``provider/model`` pair. The message names both legal
            shapes, so the caller can correct the request.
    """
    advisor = value.strip() if isinstance(value, str) else ""
    if advisor == ADVISOR_OFF:
        return ADVISOR_OFF
    provider, separator, model = advisor.partition("/")
    if separator and provider.strip() and model.strip():
        return f"{provider.strip()}/{model.strip()}"
    raise HarnessConfigError(
        f"the advisor {value!r} is not one this harness knows; it must be "
        f"'provider/model', or {ADVISOR_OFF!r} to run without one"
    )


def validate_effort(value: str) -> str:
    """The effort a request names, or a refusal naming the legal ones.

    Args:
        value: The effort, as the request spelled it.

    Returns:
        The effort, normalised.

    Raises:
        HarnessConfigError: The effort is not one of the five levels.
            The message names what was asked for and what would have
            been accepted, so the caller can correct the request.
    """
    effort = value.strip() if isinstance(value, str) else ""
    if effort in EFFORT_LEVELS:
        return effort
    legal = ", ".join(repr(level) for level in sorted(EFFORT_LEVELS))
    raise HarnessConfigError(
        f"the effort {value!r} is not one this harness knows; the efforts "
        f"are {legal}"
    )


def resolve_permission_mode(value: Any) -> PermissionMode:
    """The mode a request names, or a refusal naming the legal ones.

    The request may spell the mode as the enum member or as the plain
    string the CLI documents; both are the same mode.

    Args:
        value: The mode, as the request spelled it.

    Returns:
        The mode.

    Raises:
        HarnessConfigError: The mode is not one of the four. The
            message names what was asked for and what would have been
            accepted, so the caller can correct the request.
    """
    try:
        return PermissionMode(value)
    except ValueError:
        legal = ", ".join(repr(mode.value) for mode in PermissionMode)
        raise HarnessConfigError(
            f"{value!r} is not a permission mode this harness knows; "
            f"the modes are {legal}"
        ) from None


def unknown_tools(required_tools: Sequence[str]) -> Tuple[str, ...]:
    """The required tools that are not in the vocabulary at all.

    A tool nobody has is a task that cannot be run, whatever the
    backend: the request names a tool that does not exist.

    Args:
        required_tools: The tools the request requires.

    Returns:
        The tools that are not part of :data:`CLAUDE_CORE_TOOLS`.
    """
    return tuple(tool for tool in required_tools if tool not in CLAUDE_CORE_TOOLS)


class SessionMode(str, Enum):
    """How a harness is expected to obtain the conversation.

    Attributes:
        CREATE: Start a brand-new conversation. A
            :class:`SessionRef` carried along with this mode names the id
            the new conversation must be created *under*, when the
            harness supports pinning one.
        RESUME: Re-open an existing conversation by id. A
            :class:`SessionRef` carried along with this mode names the
            conversation to continue.
    """

    CREATE = "create"
    RESUME = "resume"


@dataclass(frozen=True)
class SessionRef:
    """Which conversation a request belongs to.

    Attributes:
        session_id: The conversation itself. Under
            :attr:`SessionMode.CREATE` it is the id the new
            conversation must be created under; under
            :attr:`SessionMode.RESUME` it is the conversation to
            re-open. Empty means the harness picks.
        pinned_session_id: The id the caller insists on, even when the
            harness would be free to choose its own. Empty means the
            caller is not pinning anything.
    """

    session_id: Optional[str] = None
    pinned_session_id: Optional[str] = None


@dataclass(frozen=True)
class TaskInvocation:
    """What the caller wants a harness to do, in harness-neutral terms.

    Every field is something a harness may or may not be able to honour;
    :class:`HarnessCapabilities` says which of them a given harness
    supports, so the caller can ask rather than guess.

    Attributes:
        prompt: The task text handed to the model. The only required
            field — everything else is a refinement of how the harness
            should run it.
        system_instruction: Extra instructions appended to the harness's
            own system prompt. Requires the ``append_system_prompt``
            capability.
        mcp_config: An inline MCP server configuration.
        mcp_config_path: A path to an MCP server configuration file.
            Requires the ``mcp_injection`` capability.
        allowed_tools: The tools the harness may use. Requires the
            ``tool_whitelist`` capability.
        model: The model to run, in whatever spelling the harness
            accepts.
        settings_path: A settings file the harness should load.
        cwd: The working directory to run in.
        session: The conversation this request belongs to. Empty means
            the harness starts a fresh one.
        mode: Whether to create or resume that conversation.
        multi_turn: Whether the harness may keep the conversation open
            for more than one turn.
        permission_mode: The permission the run is to act under, in
            the vocabulary of :class:`PermissionMode`. Every backend
            answers that vocabulary in its own terms, and a backend
            that cannot answer it refuses the request rather than
            running it under a different permission.
        required_tools: The tools the task cannot be done without. A
            backend that does not have one of them refuses the task,
            by name.
        required_skills: The skills the task cannot be done without. A
            backend that cannot load a skill by name refuses the task,
            by name.
        advisor: The model a run may consult for a second opinion, in
            the ``provider/model`` spelling, or :data:`ADVISOR_OFF` for
            "consult nobody". A backend that has no advisor is asked
            for none: the field stays empty and no flag appears on a
            command line that could not honour it.
        effort: The reasoning effort the run should use, from
            :data:`EFFORT_LEVELS`. A backend that takes its effort
            somewhere else -- in an environment variable, say -- is
            asked for none, and the value is left to that backend's own
            path.
        requires_subagents: The task has to run in a conversation of
            its own, under a context separate from the caller's. A
            backend that cannot create one refuses the task by name
            rather than running it in the caller's own context, which
            would be a different task than the one that was asked for.
            Requires the ``subagents`` capability.
    """

    prompt: str
    system_instruction: Optional[str] = None
    mcp_config: Optional[str] = None
    mcp_config_path: Optional[str] = None
    allowed_tools: Tuple[str, ...] = ()
    model: Optional[str] = None
    settings_path: Optional[str] = None
    cwd: Optional[str] = None
    session: Optional[SessionRef] = None
    mode: SessionMode = SessionMode.CREATE
    multi_turn: bool = False
    permission_mode: PermissionMode = PermissionMode.BYPASS_PERMISSIONS
    required_tools: Tuple[str, ...] = ()
    required_skills: Tuple[str, ...] = ()
    advisor: Optional[str] = None
    effort: Optional[str] = None
    requires_subagents: bool = False


@dataclass(frozen=True)
class HarnessInvocation:
    """How to spawn a harness process.

    Attributes:
        argv: The command line, argv[0] included. The adapter owns the
            spelling of every flag; nothing above this layer knows it.
        env_delta: Environment variables to set *on top of* the inherited
            environment. The adapter's own additions (credentials, a
            per-run temp dir) belong here, so the runner can show what
            a run was given.
        cwd: The working directory to run in. Empty means "inherit the
            runner's".
        prepare: An optional context manager entered just before the
            process is spawned and exited just after it is reaped. It is
            how a harness reserves a resource the child needs (a
            settings file written to a temp dir, a lock held) without
            the runner knowing what that resource is.
        multi_turn: Whether the run has to produce a *stream* — the
            assistant events of a conversation — rather than only its
            terminal envelope. The adapter owns this fact: it is the
            one that wrote the command line, so it is the one that
            copies it here. The runner only reads it, and refuses a
            multi-turn run that produced no stream.
    """

    argv: Tuple[str, ...]
    env_delta: Dict[str, str] = field(default_factory=dict)
    cwd: Optional[str] = None
    prepare: Optional[Callable[[], AbstractContextManager[None]]] = None
    multi_turn: bool = False


@dataclass(init=False)
class HarnessEvent:
    """One event from a harness's output stream, normalized.

    The same shape whatever the harness spoke: the adapter maps its own
    event vocabulary onto :attr:`type`, and anything it could not map is
    still delivered as an event of some type rather than dropped.

    Every field is frozen except :attr:`raw`. ``raw`` holds the payload
    the event was parsed out of, and it stays mutable on purpose: it is
    the escape hatch for information this contract has no field for, and
    an adapter (or a handler reading the stream) can attach to it
    without the contract having to grow a field per harness.

    Attributes:
        type: The normalized event type — ``"system"``, ``"assistant"``,
            ``"result"``, ``"error"`` and anything else the adapter
            defines.
        raw: The payload as the harness produced it.
        text: Text carried by the event, with the harness's own
            formatting already stripped.
        session_id: The conversation the event belongs to, when the
            harness reports one.
        usage: Token / cost accounting carried by the event, when the
            harness reports it.
        usage_partial: Whether :attr:`usage` is a partial count — the
            adapter that wrote the event knew that a field of it was
            never reported, and said so on the event itself. The flag
            travels with the usage it describes, so a reader never has
            to re-derive it.
        is_error: Whether the event reports a failure.
    """

    type: str
    raw: Dict[str, Any]
    text: str
    session_id: Optional[str]
    usage: Optional[Dict[str, Any]]
    usage_partial: bool
    is_error: bool

    def __init__(
        self,
        type: str,
        raw: Optional[Dict[str, Any]] = None,
        text: str = "",
        session_id: Optional[str] = None,
        usage: Optional[Dict[str, Any]] = None,
        usage_partial: bool = False,
        is_error: bool = False,
    ) -> None:
        # ``init=False`` because the generated ``__init__`` assigns through
        # ``__setattr__``, and the ``__setattr__`` below refuses every
        # field but ``raw``. Construction therefore goes through
        # ``object.__setattr__``, which bypasses the guard.
        object.__setattr__(self, "type", type)
        object.__setattr__(self, "raw", {} if raw is None else raw)
        object.__setattr__(self, "text", text)
        object.__setattr__(self, "session_id", session_id)
        object.__setattr__(self, "usage", usage)
        object.__setattr__(self, "usage_partial", usage_partial)
        object.__setattr__(self, "is_error", is_error)

    def __setattr__(self, name: str, value: Any) -> None:
        """Allow ``raw`` to be replaced; refuse every other field."""
        if name == "raw":
            object.__setattr__(self, name, value)
            return
        raise FrozenInstanceError(
            f"cannot assign to field {name!r} of a frozen HarnessEvent "
            f"(only 'raw' is mutable)"
        )


@dataclass(frozen=True)
class HarnessCapabilities:
    """What a harness is able to do.

    Every field is required on purpose. A flag that defaulted to
    ``False`` would let a caller ask for something the harness cannot do
    and find out at spawn time; a flag that defaulted to ``True`` would
    have the adapter advertise a feature it never wired up. Either
    default turns a capability declaration into a guess.

    Attributes:
        append_system_prompt: The harness can append
            :attr:`TaskInvocation.system_instruction` to its system
            prompt.
        mcp_injection: The harness can be given MCP server
            configuration.
        tool_whitelist: The harness can be restricted to a given tool
            list.
        stream_events: The harness reports a stream of events while it
            runs, rather than only its final answer.
        usage: The harness reports token / cost accounting.
        session_create: The harness can start a conversation under a
            caller-chosen id.
        session_resume: The harness can re-open an existing
            conversation.
        subagents: The harness can create a sub agent of its own — a
            conversation with a context separate from the caller's, run
            under the caller's prompt. A backend that cannot create one
            refuses a task that needs one by name; it does not run that
            task in the caller's own context instead, which would be a
            different task than the one that was asked for.
        hooks_pre_tool_use: Which channel this backend's pre-tool-use
            hook travels on — one of :data:`HOOK_CHANNELS`. It is the
            channel PDT's write guard reaches a run through, so it is
            the channel a dispatch has to be able to check before it
            starts anything.
        hooks_post_tool_use: Which channel this backend's post-tool-use
            accounting travels on — one of :data:`HOOK_CHANNELS`.

    Both hook channels are strings rather than flags, because a flag
    cannot say *how* a hook reaches the run: the claude CLI runs its
    own hooks, the MiniMax Code CLI runs a hook inside a plugin it
    loads, and a CLI that runs neither carries the same work on the
    run's own stream. A flag would call the last two "no", and the
    difference between them is the difference between a channel that
    can be checked and one that cannot.
    """

    append_system_prompt: bool
    mcp_injection: bool
    tool_whitelist: bool
    stream_events: bool
    usage: bool
    session_create: bool
    session_resume: bool
    subagents: bool
    hooks_pre_tool_use: str
    hooks_post_tool_use: str

    def __post_init__(self) -> None:
        """Refuse a hook channel that is not one of the four.

        The declaration is acted on — the layer above reads it and
        decides what a run may do — so a channel outside the closed set
        is refused by name here, where the declaration is made, rather
        than being noticed later by whichever caller happened to look.

        Args:
            None.

        Returns:
            Nothing.

        Raises:
            ValueError: One of the two hook capabilities names a
                channel that is not in :data:`HOOK_CHANNELS`.
        """
        for capability in HOOK_CAPABILITIES:
            channel = getattr(self, capability)
            if isinstance(channel, str) and channel in HOOK_CHANNELS:
                continue
            legal = ", ".join(
                repr(name) for name in sorted(HOOK_CHANNELS)
            )
            raise ValueError(
                f"the {capability} capability {channel!r} is not one of "
                f"the hook channels this contract knows; the channels "
                f"are {legal}"
            )


#: The name of the capability that says whether a backend can run a
#: task that needs a sub agent of its own.
SUBAGENTS_CAPABILITY = "subagents"


def capability_missing_error(capability: str, detail: str) -> HarnessConfigError:
    """The refusal a task that needs a missing capability gets.

    The refusal carries the payload the layer above reads — the reason
    the dispatch was refused, and the capability that is missing — and
    the message says both in words as well, so a reader that only has
    the log still sees them.

    Args:
        capability: The name of the capability that is missing.
        detail: What is missing, in words.

    Returns:
        The error to raise.
    """
    return HarnessConfigError(
        f"reason=capability_missing, capability={capability}: {detail}",
        reason="capability_missing",
        capability=capability,
    )


def assert_hook_channels(caps: HarnessCapabilities, *, backend: str) -> None:
    """Refuse a backend whose hook channels cannot carry the run.

    Two things are checked here, and both of them are checked here
    rather than in whichever layer happened to notice them:

    * **The declaration is one of the four channels.** A capability
      that names a channel nobody can check is not a declaration, and a
      run whose channel is not checked is a run that may be degraded in
      silence.
    * **The pre-tool-use channel is there.** PDT's write guard reaches
      the run through that channel. A backend that declares no such
      channel cannot enforce the guard, and a run whose writes are
      unguarded is a run that may write outside the project directory,
      outside the task's own declaration, or over a file another task
      holds the lock on.

    The post-tool-use channel is a different matter: ``unavailable`` is
    a true answer there — a CLI that runs no hook of its own — and
    whether a particular run needs one is the dispatch's own question,
    answered where the dispatch knows what the run is for.

    The refusal happens before a command line exists, so no child is
    spawned.

    Args:
        caps: What the backend declared.
        backend: The backend's name, for the message.

    Returns:
        Nothing, when the backend's channels can carry the run.

    Raises:
        HarnessConfigError: The backend declares a channel the contract
            does not know, or declares no pre-tool-use channel at all.
            The refusal names the capability and carries the reason.
    """
    for capability in HOOK_CAPABILITIES:
        channel = getattr(caps, capability, None)
        if isinstance(channel, str) and channel in HOOK_CHANNELS:
            continue
        legal = ", ".join(repr(name) for name in sorted(HOOK_CHANNELS))
        raise capability_missing_error(
            capability,
            f"the {backend!r} backend declares {capability}={channel!r}, "
            f"which is not one of the hook channels this contract knows "
            f"({legal}). A channel that cannot be named cannot be "
            f"checked, and a run whose channel is not checked may be "
            f"degraded in silence. The dispatch is refused before a "
            f"command line exists, so no child is spawned.",
        )

    channel = getattr(caps, PRE_TOOL_USE_CAPABILITY)
    if channel != HOOK_CHANNEL_UNAVAILABLE:
        return

    raise capability_missing_error(
        PRE_TOOL_USE_CAPABILITY,
        f"the {backend!r} backend declares no pre-tool-use hook channel "
        f"(it declares {channel!r}), so PDT's write guard cannot reach "
        f"the run: a run whose writes are unguarded is a run that may "
        f"write outside the project directory, outside the task's own "
        f"declaration, or over a file another task holds the lock on. "
        f"The dispatch is refused before a command line exists, so no "
        f"child is spawned.",
    )


def post_tool_use_channel(caps: Any) -> Optional[str]:
    """The channel the capability set declares for the post-tool-use accounting.

    The declaration is read as it was made.  A channel the contract does
    not know is still the channel the backend declared, and a refusal
    that names another channel instead is a misreport: the reader would
    then believe the backend said something it did not say, and the
    real declaration would be nowhere in the record.

    Args:
        caps: What the backend declared.

    Returns:
        The declared channel, or None when the set declares none.
    """
    declared = getattr(caps, POST_TOOL_USE_CAPABILITY, None)
    if isinstance(declared, str):
        return declared
    return None


def assert_post_tool_use_channel(
    caps: Any, *, backend: str, is_sub_agent: bool
) -> None:
    """Refuse a sub-agent run whose cost has no channel to be written down by.

    This is the one place the question is answered.  It sits next to
    :func:`assert_hook_channels` because it is the same question asked
    about the other hook channel: the channel a backend declares is one
    of :data:`HOOK_CHANNELS`, and the layer above has to be able to act
    on it.  A dispatch that kept an answer of its own would be a second
    rule, and the two rules could disagree about the same declaration --
    which is how a declaration the contract accepts ends up refused by
    the dispatch, with the refusal naming a channel the backend never
    declared.

    A dispatch that is not a sub-agent run has no row to write, so this
    asks nothing about it.  A sub-agent run does: its cost is real, and
    the row that says so is written either by the backend's own hook or
    by the dispatch.  A backend with neither is refused here -- before a
    command line exists, so no child is spawned -- because a run that
    costs money and leaves no row behind is a cost nobody can reconcile
    against anything.

    The refusal names the channel the backend actually declared.  It is
    never replaced by another one: a refusal that names a channel the
    backend did not declare is a misreport, and a misreport is a run
    that may be degraded in silence.

    Args:
        caps: What the backend declared.
        backend: The backend's name, for the message.
        is_sub_agent: Whether this dispatch is a sub-agent run.

    Returns:
        Nothing, when the run's cost has a channel to be written down by.

    Raises:
        HarnessConfigError: The backend declares no channel for the
            post-tool-use accounting, declares one the contract does
            not know, or declares one that carries no row.  The refusal
            names the reason and the capability, and quotes the
            declaration the backend actually made.
    """
    if not is_sub_agent:
        return

    channel = post_tool_use_channel(caps)
    if channel is not None and channel in HOOK_CHANNELS_WITH_A_ROW:
        return

    if channel is None:
        detail = (
            f"the {backend!r} backend declares no channel for the "
            f"post-tool-use accounting, so a sub-agent run's cost has "
            f"nowhere to go: a run whose cost leaves the ledger short by "
            f"one row is a cost nobody can reconcile against anything. "
            f"The dispatch is refused before a command line exists, so no "
            f"child is spawned."
        )
    elif channel in HOOK_CHANNELS:
        detail = (
            f"the {backend!r} backend declares the {channel!r} channel for "
            f"the post-tool-use accounting, and that channel carries no "
            f"row to the ledger: a sub-agent run whose cost has nowhere to "
            f"go leaves the ledger short by one row, and a row that is "
            f"missing cannot be reconciled against anything. The dispatch "
            f"is refused before a command line exists, so no child is "
            f"spawned."
        )
    else:
        legal = ", ".join(repr(name) for name in sorted(HOOK_CHANNELS))
        detail = (
            f"the {backend!r} backend declares {channel!r} for the "
            f"post-tool-use accounting, which is not one of the hook "
            f"channels this contract knows ({legal}). A channel that "
            f"cannot be named cannot be checked, and a run whose channel "
            f"is not checked may be degraded in silence. The dispatch is "
            f"refused before a command line exists, so no child is "
            f"spawned."
        )

    raise capability_missing_error(POST_TOOL_USE_CAPABILITY, detail)


def assert_subagents_supported(
    caps: HarnessCapabilities,
    req: TaskInvocation,
    *,
    backend: str,
    evidence: str = "",
) -> None:
    """Refuse a request that needs a sub agent this backend cannot create.

    A task that says it needs a sub agent of its own has to run in a
    conversation with a context of its own. A backend that cannot
    create one has to say so and refuse the task: running it in the
    caller's own context instead would be a different task than the one
    that was asked for, and the caller would have no way of knowing.

    The refusal happens here — before a command line exists — so no
    child is spawned.

    Args:
        caps: What the backend declared.
        req: The request.
        backend: The backend's name, for the message.
        evidence: What the backend knows about the capability, in
            words. It is the evidence behind the declaration, so the
            reader of the refusal can judge it.

    Returns:
        Nothing, when the request can be run as asked.

    Raises:
        HarnessConfigError: The request needs a sub agent and the
            backend declares none. The refusal names the capability and
            carries the reason.
    """
    if not getattr(req, "requires_subagents", False):
        return

    if getattr(caps, SUBAGENTS_CAPABILITY, False):
        return

    detail = (
        f"the {backend!r} backend declares no sub agent of its own "
        f"(its capabilities() report {SUBAGENTS_CAPABILITY}=False), so a "
        f"task that needs one (requires_subagents) cannot be run here. "
        f"Running the task in the caller's own context instead would be a "
        f"different task than the one that was asked for, so the dispatch "
        f"is refused before a command line exists and no child is spawned."
    )
    if evidence:
        detail = f"{detail} {evidence}"

    raise capability_missing_error(SUBAGENTS_CAPABILITY, detail)


# ---------------------------------------------------------------------------
# The three things a dispatch cannot see for itself
# ---------------------------------------------------------------------------
#
# A task says *what* it wants done. Three more things decide whether it
# can be done at all, and none of them is visible from the task:
#
# * the repository's own instruction files, which the backend may read
#   by itself, may truncate, or may not find at all;
# * the context window, which a long task outgrows;
# * the skills and slash commands the workflow names, which a backend
#   either reaches by name or does not reach at all.
#
# All three are written down here, in the vocabulary both backends
# speak, so that a backend answers them the same way and a caller can
# ask instead of guessing.


#: The state of a repository instruction file the backend read whole.
REPO_INSTRUCTIONS_LOADED = "loaded"

#: The state of a repository instruction file the backend read only
#: part of, because it was over the read ceiling.
REPO_INSTRUCTIONS_LOADED_TRUNCATED = "loaded_truncated"

#: The state of a repository instruction file the backend did not read:
#: it was absent, it was empty, or another file took its place.
REPO_INSTRUCTIONS_NOT_LOADED = "not_loaded"

#: The closed set of those states.
REPO_INSTRUCTION_STATUSES: FrozenSet[str] = frozenset(
    {
        REPO_INSTRUCTIONS_LOADED,
        REPO_INSTRUCTIONS_LOADED_TRUNCATED,
        REPO_INSTRUCTIONS_NOT_LOADED,
    }
)

#: What a backend does when the conversation outgrows its window: it
#: compacts it, and the conversation continues, shorter.
CONTEXT_OVERFLOW_COMPACT = "compact"

#: What a backend does when the conversation outgrows its window and
#: has no compaction to fall back on: the run stops and says so.
CONTEXT_OVERFLOW_FAIL = "fail"

#: The closed set of those two behaviours.
CONTEXT_OVERFLOW_KINDS: FrozenSet[str] = frozenset(
    {
        CONTEXT_OVERFLOW_COMPACT,
        CONTEXT_OVERFLOW_FAIL,
    }
)

#: The kind of thing a workflow names when it names a skill.
SKILL_KIND_SKILL = "skill"

#: The kind of thing a workflow names when it names the slash command
#: a skill is also spelled as.
SKILL_KIND_SLASH_COMMAND = "slash_command"


@dataclass(frozen=True)
class RepoInstructionFile:
    """One repository instruction file, and what became of it.

    Attributes:
        name: The file name, as the backend looks for it.
        status: One of :data:`REPO_INSTRUCTION_STATUSES`.
        bytes_read: How many bytes of it reached the model.
        bytes_total: How many bytes the file has.
        reason: Why it is not ``loaded`` -- absent, empty, outranked by
            another file in the same directory, or over the read
            ceiling. It is empty only for a file that was read whole.
    """

    name: str
    status: str
    bytes_read: int = 0
    bytes_total: int = 0
    reason: str = ""

    def __post_init__(self) -> None:
        if self.status not in REPO_INSTRUCTION_STATUSES:
            raise ValueError(
                f"unknown repo instruction status {self.status!r}; "
                f"expected one of {sorted(REPO_INSTRUCTION_STATUSES)}"
            )


@dataclass(frozen=True)
class RepoInstructions:
    """What the backend did with the repository's own instruction files.

    The files are the workspace's own rules. A backend that reads them
    loads them itself; a backend that does not leaves the model without
    them. Neither is knowable from the outside, so it is recorded here
    -- and recorded per file, because "the rules are in" and "half the
    rules are in" are different answers.

    Attributes:
        files: One row per file the backend looked for.
        max_bytes: The read ceiling for one file, in bytes.
        auto_loaded: Whether the backend reads these files itself.
        inject: Whether the adapter may *also* put them in the system
            prompt. A backend that loads them itself must not have them
            injected as well: the model would read the same rules twice,
            and from the outside that is indistinguishable from a
            backend that never loaded them at all.
    """

    files: Tuple[RepoInstructionFile, ...] = ()
    max_bytes: int = 0
    auto_loaded: bool = False
    inject: bool = False

    @property
    def status(self) -> str:
        """The state of the whole set.

        A truncated file outranks a loaded one -- something was lost --
        and a loaded file outranks an absent one, because something
        arrived.
        """
        statuses = {row.status for row in self.files}
        if REPO_INSTRUCTIONS_LOADED_TRUNCATED in statuses:
            return REPO_INSTRUCTIONS_LOADED_TRUNCATED
        if REPO_INSTRUCTIONS_LOADED in statuses:
            return REPO_INSTRUCTIONS_LOADED
        return REPO_INSTRUCTIONS_NOT_LOADED

    def to_dict(self) -> Dict[str, Any]:
        """The observation as plain data, for a log line or a report.

        Returns:
            A mapping with the aggregate state and one entry per file.
        """
        return {
            "status": self.status,
            "max_bytes": self.max_bytes,
            "auto_loaded": self.auto_loaded,
            "inject": self.inject,
            "files": [
                {
                    "name": row.name,
                    "status": row.status,
                    "bytes_read": row.bytes_read,
                    "bytes_total": row.bytes_total,
                    "reason": row.reason,
                }
                for row in self.files
            ],
        }


@dataclass(frozen=True)
class ContextCeiling:
    """The context window a backend has, and what it does at the edge.

    Attributes:
        max_tokens: The window, in tokens.
        on_overflow: One of :data:`CONTEXT_OVERFLOW_KINDS` -- what the
            backend does with a conversation that outgrows the window.
        compact_threshold_tokens: Where the backend starts compacting,
            or ``0`` when it picks that point itself and the number is
            not one this contract can quote.
        observable: Whether the overflow shows up in the event stream.
            A backend that compacts without saying so has a compaction
            nobody can rely on having happened.
        note: The difference from the other backend, in words.
    """

    max_tokens: int
    on_overflow: str
    compact_threshold_tokens: int = 0
    observable: bool = False
    note: str = ""

    def __post_init__(self) -> None:
        if self.on_overflow not in CONTEXT_OVERFLOW_KINDS:
            raise ValueError(
                f"unknown context overflow behaviour {self.on_overflow!r}; "
                f"expected one of {sorted(CONTEXT_OVERFLOW_KINDS)}"
            )


@dataclass(frozen=True)
class SkillEquivalent:
    """One skill or slash command, and how a backend reaches it.

    Attributes:
        name: The name the workflow uses.
        kind: :data:`SKILL_KIND_SKILL` or
            :data:`SKILL_KIND_SLASH_COMMAND`.
        level: How close the backend's answer is (see
            :class:`EquivalenceLevel`).
        entry_point: How the material reaches the model -- the flag
            that carries it, in the backend's own vocabulary.
        source: Where the material lives, relative to the workspace.
        note: The difference, in words.
    """

    name: str
    kind: str
    level: str
    entry_point: str
    source: str
    note: str


def estimate_tokens(text: Optional[str]) -> int:
    """The token estimate every backend is measured with.

    English runs about four characters to the token and Chinese about
    one and a half, so the figure this returns sits between the two. It
    is the figure the claude path has always used for its own
    diagnostics, moved here so that the ceiling check and the
    diagnostics cannot drift apart: one function, one number, two
    backends.

    Args:
        text: The text to measure. Empty text measures zero.

    Returns:
        The estimated number of tokens.
    """
    if not text:
        return 0
    return max(1, len(text) // 3)


def check_context_ceiling(
    ceiling: ContextCeiling, *texts: Optional[str]
) -> int:
    """Refuse a request that cannot fit the window it was measured against.

    The check runs *before* the spawn. A first turn that is already
    longer than the window has nothing to compact -- there is no
    earlier turn to summarize -- so the only honest answers are to run
    it truncated without saying so, or to refuse it. This refuses it,
    and says by how much it does not fit.

    Args:
        ceiling: The window to measure against.
        texts: The texts that will be in the context. They are measured
            together, because the window holds them together.

    Returns:
        The estimate, in tokens.

    Raises:
        HarnessConfigError: The request does not fit.
    """
    total = sum(estimate_tokens(text) for text in texts)
    if ceiling.max_tokens and total > ceiling.max_tokens:
        raise HarnessConfigError(
            f"this request needs about {total} tokens and the context "
            f"window of this backend is {ceiling.max_tokens} tokens: it "
            f"does not fit before the run even starts, and there is "
            f"nothing to compact yet, so it is refused rather than run "
            f"with part of it missing. {ceiling.note}"
        )
    return total


#: The run finished and produced its answer.
OUTCOME_OK = "ok"

#: The model answered, and the answer was a failure (a refusal, an
#: upstream error, a malformed response).
OUTCOME_MODEL_ERROR = "model_error"

#: The run exceeded its time budget.
OUTCOME_TIMEOUT = "timeout"

#: The run was refused — the harness would not perform the request.
OUTCOME_PERMISSION_DENIED = "permission_denied"

#: The harness could not be run as configured.
OUTCOME_CONFIG_ERROR = "config_error"

#: The process was killed by a signal.
OUTCOME_SIGNALED = "signaled"

#: The run ended in a way nothing else describes.
OUTCOME_UNKNOWN = "unknown"

#: The closed set of outcome kinds. A verdict outside this set is not a
#: verdict this contract can carry.
OUTCOME_KINDS: FrozenSet[str] = frozenset(
    {
        OUTCOME_OK,
        OUTCOME_MODEL_ERROR,
        OUTCOME_TIMEOUT,
        OUTCOME_PERMISSION_DENIED,
        OUTCOME_CONFIG_ERROR,
        OUTCOME_SIGNALED,
        OUTCOME_UNKNOWN,
    }
)


@dataclass(frozen=True)
class HarnessOutcome:
    """What a run meant.

    Attributes:
        kind: One of :data:`OUTCOME_KINDS`. Nothing else is accepted —
            the runner branches on this value, so an open vocabulary
            would mean every caller re-parsed free text.
        message: A short, operator-facing explanation. Free text, and
            never parsed.
    """

    kind: str
    message: str = ""

    def __post_init__(self) -> None:
        if self.kind not in OUTCOME_KINDS:
            raise ValueError(
                f"unknown outcome kind {self.kind!r}; "
                f"expected one of {sorted(OUTCOME_KINDS)}"
            )


@dataclass(frozen=True)
class HarnessResult:
    """Everything a finished run produced.

    Attributes:
        exit_code: The process's exit code.
        events: The normalized event stream, in the order it arrived.
        final_text: The harness's final answer.
        usage: Token / cost accounting, when the harness reported it.
        usage_partial: Whether :attr:`usage` is a partial count — the
            run was cut short, so the number understates the cost.
        is_error: Whether the harness itself considered the run failed.
        session_id: The conversation the run happened in, when known.
        sandbox_state: What the sandbox did with this run, as a stable
            token — ``"not_configured"``, ``"applied"``,
            ``"inherited"``.
        harness: The name of the harness that produced this result.
        outcome: The verdict on what the run meant.
    """

    exit_code: int
    events: Tuple[HarnessEvent, ...] = ()
    final_text: str = ""
    usage: Optional[Dict[str, Any]] = None
    usage_partial: bool = False
    is_error: bool = False
    session_id: Optional[str] = None
    sandbox_state: Optional[str] = None
    harness: str = ""
    outcome: HarnessOutcome = field(
        default_factory=lambda: HarnessOutcome(kind=OUTCOME_UNKNOWN)
    )


@dataclass(frozen=True)
class ProfileBinding:
    """An operator-facing profile bound to one harness.

    A profile is the operator's name for a bundle of launch parameters
    — which model, which settings file, which environment. The binding
    says which harness that bundle applies to, so one profile can be
    written down once and used by every adapter that speaks the same
    harness.

    Attributes:
        profile: The operator-facing name of the profile.
        harness: The harness this profile is bound to.
        model: The model the profile runs.
        settings_path: The settings file the profile loads.
        env: Environment variables the profile contributes.
        argv_prefix: Arguments to put in front of the harness's own
            command line — a launcher, a sandbox wrapper.
    """

    profile: str
    harness: str
    model: Optional[str] = None
    settings_path: Optional[str] = None
    env: Dict[str, str] = field(default_factory=dict)
    argv_prefix: Tuple[str, ...] = ()


@runtime_checkable
class Harness(Protocol):
    """What an adapter must be able to do.

    Four members, and the four steps every harness shares:

    * :meth:`capabilities` — what this harness can do, so a caller can
      ask for something it supports.
    * :meth:`build_invocation` — turn a request into a spawn
      description.
    * :meth:`parse_stream` — turn the child's output into normalized
      events.
    * :meth:`classify_exit` — turn the exit code and the events into a
      verdict.
    """

    def capabilities(self) -> HarnessCapabilities:
        """Describe what this harness supports."""
        ...

    def build_invocation(self, req: TaskInvocation) -> HarnessInvocation:
        """Turn a request into the command line that runs it."""
        ...

    def parse_stream(self, lines: Iterable[str]) -> List[HarnessEvent]:
        """Turn the child's output lines into normalized events."""
        ...

    def classify_exit(
        self, code: int, events: Sequence[HarnessEvent]
    ) -> HarnessOutcome:
        """Turn an exit code and the events it produced into a verdict."""
        ...


# ---------------------------------------------------------------------------
# The optional members
# ---------------------------------------------------------------------------


def accounting_usage(
    harness: Any, usage: Optional[Dict[str, Any]]
) -> Optional[Dict[str, Any]]:
    """The usage block as the ledger records it.

    A backend's own view of a count and the count that is *billed* are
    two different facts about two different things. The MiniMax CLI
    never reports how many tokens it created in the cache, so the
    adapter says so -- ``None`` and a partial marker -- and that stays
    true: the telemetry did not report it. What the run *cost* is a
    different question, and a count the CLI cannot produce is a count
    of zero.

    So the correction happens here, in the accounting layer, and not
    in the adapter: the adapter keeps reporting what the CLI said, and
    this returns what the run cost. A backend with nothing to correct
    gets its usage back unchanged.

    The optional member is reached through :func:`getattr` and never
    added to :class:`Harness`: the Protocol still has exactly four
    members, and a backend that does not offer an accounting view is
    a backend this function leaves alone.

    Args:
        harness: The adapter that produced the usage.
        usage: The usage block the adapter reported.

    Returns:
        The usage block as the ledger records it.
    """
    view = getattr(harness, "accounting_usage", None)
    if view is None:
        return usage
    return view(usage)


def record_subagent_usage(
    harness: Any,
    *,
    usage: Optional[Dict[str, Any]],
    task_type: str,
    task_summary: str,
    started_at: str,
    ended_at: str,
) -> bool:
    """Write the row the sub-agent ledger holds, if this backend owns it.

    The claude CLI writes that row itself, from the PostToolUse hook
    its own settings file installs. A backend whose CLI runs no such
    hook leaves no row behind -- and a missing row is a sub-agent run
    whose cost nobody can reconcile against the proxy's ledger.

    So the backend that needs it writes it, and the backend that
    already does is left alone. Which one is which is the adapter's
    answer to give, reached the same way :func:`accounting_usage`
    reaches its own: through :func:`getattr`, never by naming a
    backend here.

    A run that reported no usage raises rather than writing a row of
    zeros: a row with zeros in it says the run was free, which is a
    different claim, and a false one.

    Args:
        harness: The adapter that produced the usage.
        usage: The usage the run reported.
        task_type: The kind of task the run was.
        task_summary: What the run was asked to do.
        started_at: When the run started, in UTC.
        ended_at: When the run ended, in UTC.

    Returns:
        ``True`` when a row was written, ``False`` when this backend
        writes its own rows elsewhere.

    Raises:
        Exception: Whatever the backend's writer raises. The missing
            usage is the common case, and it is not swallowed here.
    """
    writer = getattr(harness, "record_subagent_usage", None)
    if writer is None:
        return False
    writer(
        usage=usage,
        task_type=task_type,
        task_summary=task_summary,
        started_at=started_at,
        ended_at=ended_at,
    )
    return True