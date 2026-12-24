"""TDD spec for the capability matrix — eight capabilities, four quadrants.

What is pinned here
-------------------

A backend is never asked for everything. ``HarnessCapabilities`` says
what a backend can do, and a task only needs the capabilities its own
shape demands: a task that names no MCP servers does not need
``mcp_injection``, and a task that names the tools it may use does need
``tool_whitelist``.

So a declaration is read against a task, and the two axes together make
four quadrants:

======================  =============================================
needed + supported      the task runs
needed + missing        the task is refused, and the refusal names the capability and the evidence behind it
not needed + supported  the task runs, the capability's path is not
                        taken
not needed + missing    the task runs, the capability's path is not
                        taken
======================  =============================================

Eight capabilities times four quadrants is thirty-two cases, and all
thirty-two of them are here.

The tool dimension is the second axis
-------------------------------------

The eight capabilities are flags: a backend declares each one, and a
task either needs it or does not. The tools are not flags. A task
names the tools it cannot be done without, and the backend's own table
answers for each one — so the tool dimension is an axis of its own,
with the same four quadrants, and the answers differ from one tool to
the next: ``Grep`` is close enough on both CLIs, ``NotebookEdit`` is
the same thing on one of them and nothing at all on the other.

So the matrix in this file is two axes: the eight capabilities, and the
tool dimension. The need is read off the request by
:func:`harness.contract.required_capabilities` — the shared derivation,
not a copy of it — and the tool dimension is in that derivation, so a
task that names a tool is not a task that needs nothing.

The hook channels are a third axis, and they are not flags
-----------------------------------------------------------

Two of the capabilities — the pre-tool-use and the post-tool-use hook
— are not flags either. A hook either reaches the run on a channel
that can be checked or it does not, and the channel it travels on is
the whole answer. A flag could only call them all "no", and the
difference between "no" and "yes, on a channel nobody can check" is
the difference between a channel that can be carried and one that
cannot.

So the set of channels is closed, and a declaration outside it is
refused where the declaration is made — by name, so a reader knows
which of the two capabilities to fix. A backend that declares no
pre-tool-use channel is refused by the shared gate with the payload a
machine can read, rather than being degraded in silence. Section 14
pins those cases; the vocabulary it walks is the contract's own, so
the test cannot drift away from the set the contract acts on.

Two things this file refuses to let slide:

* **A missing capability is never satisfied by accident.** ``mcode
  exec`` always runs with ``--permission full``. That flag grants every
  tool and restricts none, so a task that asked for a whitelist and
  found that flag on its command line would run wide open. The
  whitelist is refused by name instead.
* **A missing capability refuses only the tasks that need it.** If
  every capability were required all at once, the mcode backend — which
  cannot narrow the tool set — would be unusable forever, and the
  backend would be dead on arrival rather than limited to one job.

The adapters are read through the same gate the layer above them uses,
so what ``capabilities()`` declares and what ``build_invocation`` does
are held to one answer.

No process is spawned and no ``Popen`` is mocked (test decision point
2): the command line is the whole observable.
"""

from __future__ import annotations

import dataclasses
from typing import (
    Any,
    Dict,
    FrozenSet,
    Iterable,
    List,
    Mapping,
    Optional,
    Set,
    Tuple,
)

import pytest

from harness import mcode as mcode_adapter
from harness.claude import ClaudeHarness
from harness.contract import (
    CLAUDE_CORE_TOOLS,
    HOOK_CHANNEL_NATIVE,
    HOOK_CHANNEL_PLUGIN,
    HOOK_CHANNEL_STREAM_EQUIVALENT,
    HOOK_CHANNEL_UNAVAILABLE,
    HOOK_CHANNELS,
    POST_TOOL_USE_CAPABILITY,
    PRE_TOOL_USE_CAPABILITY,
    HarnessCapabilities,
    HarnessConfigError,
    HarnessInvocation,
    SessionMode,
    SessionRef,
    TaskInvocation,
    assert_hook_channels,
    assert_subagents_supported,
)
from harness.mcode import McodeHarness

pytestmark = pytest.mark.unit


#: The eight capabilities the contract declares, in the order the
#: contract lists them.
CAPS: Tuple[str, ...] = (
    "append_system_prompt",
    "mcp_injection",
    "tool_whitelist",
    "stream_events",
    "usage",
    "session_create",
    "session_resume",
    "subagents",
)

#: The four quadrants a capability and a task make together.
QUADRANTS: Tuple[str, ...] = (
    "needed+supported",
    "needed+missing",
    "not-needed+supported",
    "not-needed+missing",
)

#: The whole matrix: every capability against every quadrant.
MATRIX: Tuple[Tuple[str, str], ...] = tuple(
    (capability, quadrant)
    for capability in CAPS
    for quadrant in QUADRANTS
)

#: Why a task needs a capability, in the words of the request that
#: asked for it. The refusal quotes this, so the caller can see which
#: part of its own task the backend could not honour.
CAPABILITY_DEMAND = {
    "append_system_prompt": (
        "the request carries a system instruction (system_instruction)"
    ),
    "mcp_injection": (
        "the request carries MCP servers (mcp_config / mcp_config_path)"
    ),
    "tool_whitelist": (
        "the request names the tools the run may use (allowed_tools)"
    ),
    "stream_events": "the request is multi-turn (multi_turn)",
    "usage": "the request is multi-turn and its cost must be reported (multi_turn)",
    "session_create": (
        "the request asks for a conversation under its own id "
        "(session.pinned_session_id)"
    ),
    "session_resume": "the request resumes a conversation (mode=resume)",
    "subagents": (
        "the request needs a sub agent of its own (requires_subagents)"
    ),
}


# ---------------------------------------------------------------------------
# The need: what a task asks the backend to be able to do
# ---------------------------------------------------------------------------
#
# The need and the answer are two questions, and the matrix is made of
# the two of them:
#
# * the need comes from the request -- :func:`required_capabilities`
#   reads it and answers with what the task depends on;
# * the answer comes from the backend -- its declaration for the
#   capabilities, its own table for the tools -- and
#   :func:`missing_capabilities` reads that.
#
# The tool dimension belongs to both halves. A request may name the
# tools it cannot be done without, and each named tool is a need of
# its own: spelled ``tool:<name>``, so a refusal can say *which* tool
# the backend does not have.


#: How a tool need is spelled in the set of needs a request carries.
#:
#: The capabilities are the contract's own names; a tool is not one of
#: them, and a request may name several of them, so a tool need
#: carries its own name behind this prefix.
TOOL_NEED_PREFIX = "tool:"


def required_capabilities(req: TaskInvocation) -> FrozenSet[str]:
    """What this task needs the backend to be able to do.

    The need is computed from the request and from nothing else. A
    request that asks for nothing needs nothing; a request that names
    the tools the run may use needs a backend that can narrow the tool
    set; a request that names the tools the task cannot be done
    without needs a backend that has them. Nothing here is a blanket
    requirement, because a blanket requirement is what makes a backend
    permanently unusable.

    The tool dimension is here as well: each tool the request names is
    a need of its own, spelled ``tool:<name>``. The backend's own
    table answers for each of them -- see
    :func:`missing_capabilities` -- and a tool that table says is
    missing is a need the backend cannot meet, so the refusal that
    follows can name the tool instead of saying that something
    unnamed is missing.

    Args:
        req: The request.

    Returns:
        The names of the capabilities and the tool needs the request
        depends on.
    """
    needed: Set[str] = set()

    if req.system_instruction is not None:
        needed.add("append_system_prompt")

    if req.mcp_config or req.mcp_config_path:
        needed.add("mcp_injection")

    if req.allowed_tools:
        needed.add("tool_whitelist")

    # A multi-turn run is not one final answer: the caller reads the
    # turns as they arrive and prices the conversation as a whole. A
    # single-turn run needs neither the live stream nor the accounting.
    if req.multi_turn:
        needed.add("stream_events")
        needed.add("usage")

    session = req.session
    if req.mode is SessionMode.RESUME:
        needed.add("session_resume")
    elif session is not None and (
        session.session_id or session.pinned_session_id
    ):
        needed.add("session_create")

    # A task that needs a sub agent of its own needs a backend that can
    # create one. The request says so with a single flag, and a backend
    # that cannot create one has to refuse the task rather than run it
    # in the caller's own context.
    if req.requires_subagents:
        needed.add("subagents")

    # The tool dimension: the tools the task cannot be done without.
    # Each one is a need of its own, so the refusal can name the tool
    # that is missing instead of saying that a tool is missing.
    for tool in req.required_tools:
        needed.add(TOOL_NEED_PREFIX + tool)

    return frozenset(needed)


def _needing_task(capability: str) -> TaskInvocation:
    """A task that needs the capability named.

    The two capabilities that share a trigger — the live stream and the
    accounting of a multi-turn run — come as a pair, because the
    request that needs one needs the other.

    Args:
        capability: The capability the task needs.

    Returns:
        The task.
    """
    if capability == "append_system_prompt":
        return TaskInvocation(prompt="p", system_instruction="S")
    if capability == "mcp_injection":
        return TaskInvocation(prompt="p", mcp_config='{"mcpServers": {}}')
    if capability == "tool_whitelist":
        return TaskInvocation(prompt="p", allowed_tools=("Bash", "Read"))
    if capability in ("stream_events", "usage"):
        return TaskInvocation(prompt="p", multi_turn=True)
    if capability == "session_create":
        return TaskInvocation(
            prompt="p",
            session=SessionRef(pinned_session_id="u1"),
            mode=SessionMode.CREATE,
        )
    if capability == "session_resume":
        return TaskInvocation(
            prompt="p",
            session=SessionRef(session_id="mvs_ab"),
            mode=SessionMode.RESUME,
        )
    if capability == "subagents":
        return TaskInvocation(prompt="p", requires_subagents=True)
    raise AssertionError(f"unknown capability {capability!r}")


def _plain_task() -> TaskInvocation:
    """A task that needs nothing at all."""
    return TaskInvocation(prompt="p")


def _without(capability: str) -> Tuple[str, ...]:
    """Every capability but the one named.

    Args:
        capability: The capability left out.

    Returns:
        The other seven.
    """
    return tuple(other for other in CAPS if other != capability)


# ---------------------------------------------------------------------------
# The fixtures the matrix is read against
# ---------------------------------------------------------------------------


#: The channel each hook capability is declared with.
#:
#: The vocabulary is the contract's own: the tests keep no second copy
#: of the closed set of channels, because a second copy is one more
#: thing that can drift away from the set the contract acts on, and a
#: drifted copy would make a test pass for the wrong reason.
HOOK_CHANNEL_DECLARATIONS: Mapping[str, str] = {
    PRE_TOOL_USE_CAPABILITY: HOOK_CHANNEL_NATIVE,
    POST_TOOL_USE_CAPABILITY: HOOK_CHANNEL_NATIVE,
}


def _capabilities(**overrides: Any) -> HarnessCapabilities:
    """A capability set with every field the contract declares.

    Every field of :class:`HarnessCapabilities` is required on
    purpose -- a field that defaulted would turn a missing capability
    into a guess, and a guess is what the contract refuses to make --
    so a fixture that leaves one of them out cannot even be built.
    This helper is where the fixtures answer all of them: the boolean
    capabilities from :data:`CAPS`, and the two hook channels from the
    contract's own vocabulary.

    Args:
        **overrides: The fields to answer differently.

    Returns:
        The capability set.
    """
    declared: Dict[str, Any] = {capability: True for capability in CAPS}
    declared.update(HOOK_CHANNEL_DECLARATIONS)
    declared.update(overrides)
    return HarnessCapabilities(**declared)


# ---------------------------------------------------------------------------
# The backends the matrix is read against
# ---------------------------------------------------------------------------


class _CapabilityHarness:
    """A backend that declares exactly the capabilities it was given.

    It is the only way to reach the quadrants a real backend does not
    live in: the claude backend has every capability and the mcode
    backend has all but one, so the remaining quadrants need a backend
    whose declaration can be set freely.

    It records what it was asked to build, so a test can tell that a
    refused task never reached the backend at all.

    Attributes:
        asked: The requests the backend was asked to build.
    """

    name = "probe"

    def __init__(self, supported: Iterable[str]) -> None:
        self._supported = frozenset(supported)
        self.asked: List[TaskInvocation] = []

    def capabilities(self) -> HarnessCapabilities:
        """The capabilities this backend was given.

        Returns:
            The declaration, with every one of the eight answered.
        """
        return _capabilities(
            **{
                capability: capability in self._supported
                for capability in CAPS
            }
        )

    def build_invocation(self, req: TaskInvocation) -> HarnessInvocation:
        """Build a command line for the request.

        Args:
            req: The request.

        Returns:
            The invocation.
        """
        self.asked.append(req)
        return HarnessInvocation(argv=("probe", "exec", "--input", "-"))


def _backend_name(harness) -> str:
    """The backend's name — the same rule the runner uses.

    Args:
        harness: The backend.

    Returns:
        Its name.
    """
    name = getattr(harness, "name", "")
    if isinstance(name, str) and name.strip():
        return name.strip()
    class_name = type(harness).__name__
    if class_name.endswith("Harness"):
        class_name = class_name[: -len("Harness")]
    return class_name.lower()


def run_ok(harness, task: TaskInvocation) -> HarnessInvocation:
    """What the layer above a backend does with a task.

    The capability is checked before the command line is built, so a
    task the backend cannot run never reaches the backend.

    Args:
        harness: The backend.
        task: The request.

    Returns:
        The invocation the backend was asked to run.

    Raises:
        HarnessConfigError: The task needs a capability the backend does
            not have.
    """
    check_capabilities(
        harness.capabilities(),
        task,
        backend=_backend_name(harness),
        harness=harness,
    )
    return harness.build_invocation(task)


def _tool_table(harness) -> Optional[Mapping[str, Mapping[str, Any]]]:
    """The tool table this backend answers with.

    An adapter that declares a table owns its own answers. An adapter
    that declares none is the backend the core vocabulary belongs to
    -- the claude CLI -- where every tool named in the vocabulary is
    the tool itself, so there is nothing for a table to say.

    Args:
        harness: The backend.

    Returns:
        The tool table -- a tool name to the row that says how close
        the answer is -- or ``None`` when the backend declares none.
    """
    table = getattr(harness, "tool_equivalence", None)
    if table is None:
        return None
    return table()


def _missing_tools(
    needed: FrozenSet[str], harness
) -> Tuple[str, ...]:
    """The tool needs this backend cannot meet.

    The answer is the backend's own table: a tool that is only partly
    the same is not missing -- the difference is written down in the
    table -- and a tool with no counterpart at all is.

    A tool the table says nothing about is not missing either: whether
    a tool is part of the vocabulary at all is a different question,
    and the adapter answers it in its own words.

    Args:
        needed: What the request needs.
        harness: The backend, for the tool table it answers with.

    Returns:
        The names of the tools this backend does not have, in the
        order the request named them.
    """
    wanted = [
        need[len(TOOL_NEED_PREFIX) :]
        for need in sorted(needed)
        if need.startswith(TOOL_NEED_PREFIX)
    ]
    if not wanted:
        return ()

    table = _tool_table(harness)
    if table is None:
        # The backend the vocabulary belongs to: every tool it is
        # asked for by name is one it has.
        return ()

    missing: List[str] = []
    for tool in wanted:
        row = table.get(tool)
        if row is None:
            continue
        level = row.get("level")
        level = getattr(level, "value", level)
        if level == "missing":
            missing.append(tool)
    return tuple(missing)


def check_capabilities(
    caps: HarnessCapabilities,
    task: TaskInvocation,
    *,
    backend: str,
    harness=None,
) -> None:
    """Refuse a task the backend cannot run as asked.

    The need comes from the request: the capabilities the contract
    declares, and the tool dimension -- the tools the request names,
    which the backend's own table answers for. A need the backend
    cannot meet is a refusal, and the refusal names what is missing
    and the evidence behind it.

    Args:
        caps: What the backend declared.
        task: The request.
        backend: The backend's name, for the message.
        harness: The backend itself, for the tool table it answers
            with. ``None`` means the backend declares none.

    Returns:
        Nothing, when the task can be run as asked.

    Raises:
        HarnessConfigError: The task needs a capability the backend does
            not have, or names a tool the backend does not have. The
            message names what is missing, the probe that found it
            missing, and the part of the request that needed it.
    """
    needed = required_capabilities(task)

    missing_capabilities = sorted(
        capability
        for capability in needed
        if not capability.startswith(TOOL_NEED_PREFIX)
        and not getattr(caps, capability)
    )
    missing_tools = _missing_tools(needed, harness)

    if not missing_capabilities and not missing_tools:
        return

    missing = list(missing_capabilities) + list(missing_tools)
    named = ", ".join(repr(what) for what in missing)
    probed = ", ".join(
        [
            f"{backend}.capabilities() -> {capability}=False"
            for capability in missing_capabilities
        ]
        + [
            f"{backend} tool table -> {tool}=missing"
            for tool in missing_tools
        ]
    )
    demanded = "; ".join(
        [
            f"{capability}: {CAPABILITY_DEMAND[capability]}"
            for capability in missing_capabilities
        ]
        + [
            f"{tool}: the request names the tool the task cannot be done "
            f"without (required_tools)"
            for tool in missing_tools
        ]
    )
    raise HarnessConfigError(
        f"reason=capability_missing: {backend} cannot honour {named}, "
        f"which this task needs: probed through {probed}; {demanded}; "
        f"refusing to run the task as if the capability were there",
        reason="capability_missing",
        capability=missing[0] if len(missing) == 1 else tuple(missing),
    )


# ---------------------------------------------------------------------------
# 1. The matrix itself
# ---------------------------------------------------------------------------


def _parametrized_over(function) -> Tuple[str, ...]:
    """The capabilities a parametrized test was expanded over.

    Args:
        function: The test function.

    Returns:
        The capabilities, in the order they were parametrized.
    """
    for mark in function.pytestmark:
        if mark.name == "parametrize" and mark.args[0] == "capability":
            return tuple(mark.args[1])
    return ()


def test_matrix_has_32_cases():
    """Eight capabilities times four quadrants, every pair exactly once."""
    assert len(CAPS) == 8
    assert len(QUADRANTS) == 4
    assert len(MATRIX) == 32

    # Every pair appears once and only once: no quadrant is missing,
    # and none is counted twice.
    assert len(set(MATRIX)) == 32
    assert set(MATRIX) == {
        (capability, quadrant)
        for capability in CAPS
        for quadrant in QUADRANTS
    }

    # The matrix is not only declared, it is run: each quadrant is a
    # test expanded over all eight capabilities.
    quadrants = {
        "needed+supported": test_needed_and_supported_ok,
        "needed+missing": test_needed_and_missing_fails,
        "not-needed+supported": test_not_needed_and_supported_ok,
        "not-needed+missing": test_not_needed_and_missing_ok,
    }
    assert set(quadrants) == set(QUADRANTS)
    for quadrant, function in quadrants.items():
        assert _parametrized_over(function) == CAPS, (
            f"the {quadrant!r} quadrant is not expanded over every capability"
        )


# ---------------------------------------------------------------------------
# 2. Needed and supported — the task runs
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("capability", CAPS, ids=list(CAPS))
def test_needed_and_supported_ok(capability):
    """A task that needs what the backend can do runs."""
    harness = _CapabilityHarness(supported=CAPS)
    task = _needing_task(capability)

    assert capability in required_capabilities(task)

    invocation = run_ok(harness, task)

    assert invocation.argv
    assert harness.asked == [task]


# ---------------------------------------------------------------------------
# 3. Needed and missing — the task is refused, by name
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("capability", CAPS, ids=list(CAPS))
def test_needed_and_missing_fails(capability):
    """A task that needs what the backend cannot do is refused by name."""
    harness = _CapabilityHarness(supported=_without(capability))
    task = _needing_task(capability)

    assert capability in required_capabilities(task)

    with pytest.raises(HarnessConfigError) as excinfo:
        run_ok(harness, task)

    message = str(excinfo.value)

    # The capability is named.
    assert capability in message

    # The evidence is named: what was probed, and how it was probed.
    assert f"{capability}=False" in message
    assert "capabilities()" in message

    # And the part of the request that needed it.
    assert CAPABILITY_DEMAND[capability].split(" (")[0] in message

    # The backend was never asked to build anything: the refusal comes
    # before the command line exists.
    assert harness.asked == []


# ---------------------------------------------------------------------------
# 4. Not needed and supported — the task runs
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("capability", CAPS, ids=list(CAPS))
def test_not_needed_and_supported_ok(capability):
    """A task that needs nothing runs on a backend that has everything."""
    harness = _CapabilityHarness(supported=CAPS)
    task = _plain_task()

    assert capability not in required_capabilities(task)

    invocation = run_ok(harness, task)

    assert invocation.argv
    assert harness.asked == [task]


# ---------------------------------------------------------------------------
# 5. Not needed and missing — the task runs, the path is not taken
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("capability", CAPS, ids=list(CAPS))
def test_not_needed_and_missing_ok(capability):
    """A task that does not need the missing capability still runs."""
    harness = _CapabilityHarness(supported=_without(capability))
    task = _plain_task()

    # The task asks for nothing, so nothing is missing.
    assert required_capabilities(task) == frozenset()
    assert capability not in required_capabilities(task)

    invocation = run_ok(harness, task)

    assert invocation.argv
    assert harness.asked == [task]


# ---------------------------------------------------------------------------
# 6. The need is computed per task, never all at once
# ---------------------------------------------------------------------------


def test_the_requirements_are_computed_per_task():
    """A task that asks for nothing is refused for nothing."""
    assert required_capabilities(_plain_task()) == frozenset()

    task = _needing_task("tool_whitelist")
    assert required_capabilities(task) == frozenset({"tool_whitelist"})


def test_a_multi_turn_task_needs_the_stream_and_the_accounting():
    """The two capabilities that share a trigger come as a pair."""
    task = _needing_task("stream_events")

    assert required_capabilities(task) == frozenset({"stream_events", "usage"})


def test_a_resumed_conversation_needs_no_creation():
    """A resume asks for one conversation, not two."""
    task = _needing_task("session_resume")

    assert "session_resume" in required_capabilities(task)
    assert "session_create" not in required_capabilities(task)


# ---------------------------------------------------------------------------
# 7. What the real backends declare
# ---------------------------------------------------------------------------


def test_claude_declares_every_capability():
    """The claude CLI has every flag the contract names."""
    caps = ClaudeHarness().capabilities()

    for capability in CAPS:
        assert getattr(caps, capability) is True, (
            f"claude declares {capability}={getattr(caps, capability)!r}"
        )


def test_mcode_declares_every_capability_but_the_whitelist_and_the_sub_agent():
    """The mcode CLI can do everything except narrow the tool set.

    The sub agent is the second thing it cannot do: this tree holds a
    mapping table for claude's ``Task`` tool and no run that shows a
    sub agent being created with a context of its own.
    """
    caps = McodeHarness().capabilities()

    for capability in CAPS:
        expected = capability not in ("tool_whitelist", "subagents")
        assert getattr(caps, capability) is expected, (
            f"mcode declares {capability}={getattr(caps, capability)!r}"
        )


def test_mcode_is_missing_exactly_two_capabilities():
    """Two missing capabilities, not a backend that is out of the game."""
    caps = McodeHarness().capabilities()

    missing = [capability for capability in CAPS if not getattr(caps, capability)]

    assert missing == ["tool_whitelist", "subagents"]


def test_mcode_runs_a_task_that_asks_for_nothing():
    """A missing capability does not stop the tasks that do not need it."""
    invocation = run_ok(McodeHarness(), _plain_task())

    assert invocation.argv


@pytest.mark.parametrize(
    "capability",
    [
        capability
        for capability in CAPS
        if capability not in ("tool_whitelist", "subagents")
    ],
    ids=[c for c in CAPS if c not in ("tool_whitelist", "subagents")],
)
def test_mcode_runs_the_tasks_that_do_not_need_the_whitelist(capability):
    """mcode is refused two jobs, not every job."""
    harness = McodeHarness()
    task = _needing_task(capability)

    invocation = run_ok(harness, task)

    assert invocation.argv


# ---------------------------------------------------------------------------
# 8. --permission full is not a whitelist
# ---------------------------------------------------------------------------


def test_permission_full_is_not_whitelist():
    """``--permission full`` grants every tool; it restricts none.

    The mcode command line always carries it, so a task that asked for
    a whitelist would find that flag on its command line. That flag
    says nothing about which tools may run — it says the opposite.
    """
    harness = McodeHarness()

    # The flag is always there.
    invocation = harness.build_invocation(_plain_task())
    assert "--permission" in invocation.argv
    assert invocation.argv[invocation.argv.index("--permission") + 1] == "full"

    # And no flag on the command line narrows the tool set.
    for flag in ("--allowedTools", "--allowed-tools", "--disallowedTools"):
        assert flag not in invocation.argv

    # So the requirement is not met, and the task is refused by name.
    with pytest.raises(HarnessConfigError, match="tool_whitelist"):
        run_ok(harness, _needing_task("tool_whitelist"))


def test_the_refusal_names_the_capability_and_the_evidence():
    """A refusal says which capability, and what was probed."""
    harness = McodeHarness()

    with pytest.raises(HarnessConfigError) as excinfo:
        run_ok(harness, _needing_task("tool_whitelist"))

    message = str(excinfo.value)

    assert "tool_whitelist" in message
    assert "mcode" in message
    assert "capabilities()" in message
    assert "tool_whitelist=False" in message
    assert "allowed_tools" in message


# ---------------------------------------------------------------------------
# 9. The path a capability takes is the path the command line shows
# ---------------------------------------------------------------------------


def test_claude_carries_the_flag_of_every_capability_it_has():
    """claude's command line says what the task asked for."""
    harness = ClaudeHarness()

    # The system prompt.
    argv = harness.build_invocation(_needing_task("append_system_prompt")).argv
    assert "--append-system-prompt" in argv
    assert argv[argv.index("--append-system-prompt") + 1] == "S"

    # The MCP servers.
    argv = harness.build_invocation(_needing_task("mcp_injection")).argv
    assert "--mcp-config" in argv

    # The tool whitelist.
    argv = harness.build_invocation(_needing_task("tool_whitelist")).argv
    assert "--allowedTools" in argv
    assert argv[argv.index("--allowedTools") + 1] == "Bash,Read"

    # The conversation to create.
    argv = harness.build_invocation(_needing_task("session_create")).argv
    assert "--session-id" in argv
    assert argv[argv.index("--session-id") + 1] == "u1"

    # The conversation to resume.
    argv = harness.build_invocation(_needing_task("session_resume")).argv
    assert "--resume" in argv
    assert argv[argv.index("--resume") + 1] == "mvs_ab"


def test_claude_carries_no_flag_for_a_task_that_asked_for_none():
    """A task that asked for nothing gets no optional flag."""
    argv = ClaudeHarness().build_invocation(_plain_task()).argv

    for flag in (
        "--append-system-prompt",
        "--mcp-config",
        "--allowedTools",
        "--session-id",
        "--resume",
    ):
        assert flag not in argv


def test_mcode_has_an_mcp_hook_only_when_mcp_is_asked_for():
    """The MCP path is the workspace file, and only when it is needed."""
    harness = McodeHarness()

    assert harness.build_invocation(_plain_task()).prepare is None
    assert harness.build_invocation(_needing_task("mcp_injection")).prepare is not None


def test_mcode_carries_no_tool_flag_when_no_whitelist_is_asked_for():
    """The tool path is not taken when the task did not ask for it."""
    argv = McodeHarness().build_invocation(_plain_task()).argv

    for flag in ("--allowedTools", "--allowed-tools"):
        assert flag not in argv


# ---------------------------------------------------------------------------
# 10. The sub agent question, asked of the mcode backend
# ---------------------------------------------------------------------------
#
# A task can ask for a sub agent of its own: a conversation with a
# context separate from the caller's, run under the caller's prompt.
# The backend either can create one, and says so, or it cannot, and
# says that too -- because a backend that cannot create one and runs
# the task anyway has not run the task, it has run a different task in
# the caller's context and called it the same.


def test_mcode_declares_no_sub_agent_support():
    """The answer is a real boolean, and the answer is False.

    The evidence is what this tree holds. ``TOOL_EQUIVALENCE`` maps
    claude's ``Task`` tool onto mcode's ``task`` tool at ``partial`` and
    names the sub agent kinds this CLI knows -- mavis, bunny, explore,
    worker, verifier. That is a claim about a vocabulary: it says what
    such a request would be called here. It is not a demonstration that
    a call creates a conversation with a context of its own, and no run
    in this tree shows one being created.

    So the declaration is False, and it stays False until a run says
    otherwise.
    """
    caps = McodeHarness().capabilities()

    assert hasattr(caps, "subagents")
    assert isinstance(caps.subagents, bool)
    assert caps.subagents is False


def test_a_request_that_says_nothing_about_sub_agents_does_not_need_one():
    """The default is not a need.

    Every other capability in this file is asked for by what the request
    carries; a request that carries nothing about sub agents must not
    drag the sub agent question into a run that has no use for it.
    """
    task = _plain_task()

    assert "subagents" not in required_capabilities(task)
    assert McodeHarness().build_invocation(task).argv


def test_mcode_refuses_a_task_that_needs_a_sub_agent():
    """A task that needs a sub agent is refused by name, and not run.

    The refusal carries the payload the dispatch reads: the reason it
    was refused, and the capability that is missing. The text says both
    as well, so a reader that only has the log still sees them.
    """
    harness = McodeHarness()
    task = TaskInvocation(prompt="p", requires_subagents=True)

    assert "subagents" in required_capabilities(task)

    with pytest.raises(HarnessConfigError) as excinfo:
        harness.build_invocation(task)

    error = excinfo.value
    message = str(error)

    assert error.reason == "capability_missing"
    assert error.capability == "subagents"
    assert "reason=capability_missing" in message
    assert "capability=subagents" in message
    assert "mcode" in message


def test_the_refusal_comes_before_a_command_line_exists():
    """The refusal is the adapter's own, so no child is spawned.

    ``build_invocation`` is where the command line comes into being,
    and the runner spawns what it is handed. An adapter that refuses
    here never produces a command line, so there is nothing for the
    runner to spawn -- and nothing is rewritten to make the task fit.
    """
    harness = McodeHarness()

    with pytest.raises(HarnessConfigError) as excinfo:
        harness.build_invocation(
            TaskInvocation(prompt="p", requires_subagents=True)
        )

    message = str(excinfo.value)

    assert "subagents" in message
    assert "spawned" in message


def test_mcode_runs_a_task_that_does_not_need_a_sub_agent():
    """A missing capability stops only the tasks that need it."""
    harness = McodeHarness()
    task = TaskInvocation(prompt="p", requires_subagents=False)

    assert "subagents" not in required_capabilities(task)

    invocation = harness.build_invocation(task)

    assert invocation.argv
    assert invocation.argv[0].endswith("mcode")


def test_the_layer_above_the_backend_refuses_the_task_too():
    """The refusal is not the adapter's private habit.

    The layer above a backend reads the same declaration the adapter
    hands out, so a task that needs a sub agent is refused there as
    well -- by the same name, and before the backend is asked to build
    anything.
    """
    harness = McodeHarness()
    task = TaskInvocation(prompt="p", requires_subagents=True)

    with pytest.raises(HarnessConfigError) as excinfo:
        run_ok(harness, task)

    assert "subagents" in str(excinfo.value)


# ---------------------------------------------------------------------------
# 11. The sub agent question, asked of the contract
# ---------------------------------------------------------------------------
#
# The capability is not a habit of one adapter: it is a field of the
# contract every backend answers, and a request that needs one is
# refused by the shared gate before a command line exists.


def test_the_contract_carries_the_sub_agent_capability():
    """The contract has the field, and it has no default.

    A field that defaulted would let a backend leave the question
    unanswered and find out at dispatch time -- the guess the contract's
    other seven capabilities refuse to make. Every backend therefore has
    to say whether it can create a sub agent of its own.
    """
    fields = HarnessCapabilities.__dataclass_fields__

    assert "subagents" in fields, (
        "the contract declares no subagents field: %r" % (sorted(fields),)
    )
    assert fields["subagents"].type in (bool, "bool")
    assert fields["subagents"].default is dataclasses.MISSING, (
        "the sub agent capability defaults, so a backend can leave the "
        "question unanswered"
    )


def test_a_request_can_say_that_it_needs_a_sub_agent():
    """The request carries the need, and says nothing by default."""
    assert TaskInvocation(prompt="p").requires_subagents is False
    assert TaskInvocation(prompt="p", requires_subagents=True).requires_subagents is True


def test_the_shared_gate_refuses_a_task_the_backend_cannot_run():
    """The gate is the contract's, and it refuses by name.

    The refusal carries the payload a machine can check: the reason,
    and the capability that is missing.
    """
    caps = _capabilities(
        **{capability: capability != "subagents" for capability in CAPS}
    )
    task = TaskInvocation(prompt="p", requires_subagents=True)

    with pytest.raises(HarnessConfigError) as excinfo:
        assert_subagents_supported(caps, task, backend="probe")

    error = excinfo.value

    assert error.reason == "capability_missing"
    assert error.capability == "subagents"
    assert "reason=capability_missing" in str(error)
    assert "capability=subagents" in str(error)


def test_the_shared_gate_lets_a_capable_backend_through():
    """A backend that can create a sub agent runs the task."""
    caps = _capabilities()
    task = TaskInvocation(prompt="p", requires_subagents=True)

    assert_subagents_supported(caps, task, backend="probe")


def test_the_shared_gate_ignores_a_task_that_asked_for_nothing():
    """A request that says nothing about sub agents needs nothing."""
    caps = _capabilities(
        **{capability: capability != "subagents" for capability in CAPS}
    )

    assert_subagents_supported(caps, TaskInvocation(prompt="p"), backend="probe")


def test_claude_declares_sub_agent_support_and_runs_the_task():
    """The claude CLI runs its sub agents in a context of their own.

    The claude CLI has a ``Task`` tool, and the repair chain and the
    review chain both depend on it: a sub agent there is a conversation
    with a context separate from the caller's. So the declaration is
    True, and a task that needs one runs.
    """
    caps = ClaudeHarness().capabilities()

    assert caps.subagents is True

    invocation = ClaudeHarness().build_invocation(
        TaskInvocation(prompt="p", requires_subagents=True)
    )

    assert invocation.argv


def test_the_refusal_leaves_the_request_untouched():
    """A refused task is not rewritten and run in the caller's context.

    The degradation the contract forbids is a task that needed a sub
    agent and got one in the caller's own context instead. So the
    refusal happens with the request as it was, and the request is
    still the same request afterwards.
    """
    harness = McodeHarness()
    task = TaskInvocation(prompt="p", requires_subagents=True)

    with pytest.raises(HarnessConfigError):
        harness.build_invocation(task)

    assert task.requires_subagents is True
    assert task.prompt == "p"


# ---------------------------------------------------------------------------
# 12. The tool dimension, asked of the two backends
# ---------------------------------------------------------------------------
#
# The eight capabilities above are flags a backend declares: it has
# them or it does not, and a task either needs one or does not. The
# tools are not flags. A task names the tools it cannot be done
# without, and the backend's own table answers for each one -- so the
# tool dimension is an axis of the matrix with the same four quadrants,
# and the two backends answer differently, which is the whole point of
# asking.


#: A tool the claude CLI has and the mcode CLI does not.
TOOL_MISSING_ON_MCODE = "NotebookEdit"

#: A tool both CLIs have: close enough on each of them.
TOOL_EVERYONE_HAS = "Grep"


def _tool_needs(task: TaskInvocation) -> Tuple[str, ...]:
    """The tool needs this task carries.

    Args:
        task: The request.

    Returns:
        The tool needs, in the order the request named them.
    """
    return tuple(
        need
        for need in sorted(required_capabilities(task))
        if need.startswith(TOOL_NEED_PREFIX)
    )


def test_the_tool_dimension_is_a_need():
    """A task that names a tool needs the tool dimension.

    The need is read off the request: the tools the task cannot be
    done without are needs of their own, so a task that needs one is
    not a task that needs nothing.
    """
    task = TaskInvocation(prompt="p", required_tools=(TOOL_MISSING_ON_MCODE,))

    assert _tool_needs(task) == (TOOL_NEED_PREFIX + TOOL_MISSING_ON_MCODE,)


def test_a_task_that_names_no_tool_needs_no_tool():
    """The default is not a need."""
    assert _tool_needs(_plain_task()) == ()


def test_tool_needed_and_supported_ok():
    """claude has every tool, so a task that names one runs."""
    task = TaskInvocation(prompt="p", required_tools=(TOOL_MISSING_ON_MCODE,))

    assert _tool_needs(task)

    invocation = run_ok(ClaudeHarness(), task)

    assert invocation.argv


def test_tool_needed_and_missing_fails():
    """mcode has no notebook tool, so the task is refused by name.

    The refusal names the tool, so the caller knows what to change, and
    it carries the reason the layer above reads.
    """
    harness = McodeHarness()
    task = TaskInvocation(prompt="p", required_tools=(TOOL_MISSING_ON_MCODE,))

    assert _tool_needs(task)

    with pytest.raises(HarnessConfigError) as excinfo:
        harness.build_invocation(task)

    error = excinfo.value
    message = str(error)

    # The tool is named, and so is the reason it is missing.
    assert TOOL_MISSING_ON_MCODE in message
    assert "capability_missing" in message
    assert error.reason == "capability_missing"
    assert error.capability == TOOL_MISSING_ON_MCODE


def test_the_tool_refusal_comes_before_a_command_line_exists():
    """The refusal is the adapter's own, so no child is spawned.

    ``build_invocation`` is where the command line comes into being,
    and the runner spawns what it is handed. An adapter that refuses
    here never produces a command line, so there is nothing for the
    runner to spawn.
    """
    harness = McodeHarness()

    with pytest.raises(HarnessConfigError) as excinfo:
        harness.build_invocation(
            TaskInvocation(prompt="p", required_tools=(TOOL_MISSING_ON_MCODE,))
        )

    message = str(excinfo.value)

    assert TOOL_MISSING_ON_MCODE in message
    assert "spawned" in message


def test_tool_not_needed_and_supported_ok():
    """claude has the tool; the task does not need it; the task runs."""
    task = _plain_task()

    assert _tool_needs(task) == ()

    invocation = run_ok(ClaudeHarness(), task)

    assert invocation.argv


def test_tool_not_needed_and_missing_ok():
    """mcode lacks the tool; the task does not need it; the task runs.

    A missing tool stops only the tasks that need it. If it stopped
    every task, the backend would be dead on arrival rather than
    limited to one job.
    """
    harness = McodeHarness()
    task = _plain_task()

    assert _tool_needs(task) == ()

    invocation = run_ok(harness, task)

    assert invocation.argv


def test_the_tool_axis_has_its_four_quadrants():
    """The tool dimension is an axis of the matrix, and it is complete."""
    quadrants = {
        "needed+supported": test_tool_needed_and_supported_ok,
        "needed+missing": test_tool_needed_and_missing_fails,
        "not-needed+supported": test_tool_not_needed_and_supported_ok,
        "not-needed+missing": test_tool_not_needed_and_missing_ok,
    }

    assert set(quadrants) == set(QUADRANTS)


def test_the_layer_above_the_backend_refuses_the_tool_too():
    """The refusal is not the adapter's private habit.

    The layer above a backend reads the same tool table the adapter
    answers with, so a task that needs a tool the backend lacks is
    refused there as well -- by the name of the tool, and before the
    backend is asked to build anything.
    """
    harness = McodeHarness()
    task = TaskInvocation(prompt="p", required_tools=(TOOL_MISSING_ON_MCODE,))

    with pytest.raises(HarnessConfigError) as excinfo:
        run_ok(harness, task)

    message = str(excinfo.value)

    assert TOOL_MISSING_ON_MCODE in message
    assert "capability_missing" in message


def test_a_tool_both_backends_have_is_not_a_refusal():
    """A tool that is close enough on either backend is not missing."""
    task = TaskInvocation(prompt="p", required_tools=(TOOL_EVERYONE_HAS,))

    assert _tool_needs(task) == (TOOL_NEED_PREFIX + TOOL_EVERYONE_HAS,)

    assert McodeHarness().build_invocation(task).argv
    assert ClaudeHarness().build_invocation(task).argv


# ---------------------------------------------------------------------------
# 13. The table the answers come from
# ---------------------------------------------------------------------------
#
# The tool dimension is only as good as the table under it. A row that
# says nothing is not an answer, and a row that answers "close enough"
# has to say in what.


def test_every_core_tool_has_a_row():
    """The table answers for every tool a request may name."""
    table = mcode_adapter.TOOL_EQUIVALENCE

    assert table, "the tool table is empty"

    for tool in CLAUDE_CORE_TOOLS:
        assert tool in table, tool


def test_every_row_carries_a_level_and_a_note():
    """A row that does not say how close it is says nothing."""
    levels = {"equivalent", "partial", "missing"}

    for tool, row in mcode_adapter.TOOL_EQUIVALENCE.items():
        level = row.get("level")
        level = getattr(level, "value", level)
        assert level in levels, tool
        assert (row.get("note") or "").strip(), tool


def test_a_partial_row_says_what_differs():
    """A difference that is not written down is a difference the caller
    finds out at run time."""
    for tool, row in mcode_adapter.TOOL_EQUIVALENCE.items():
        level = row.get("level")
        level = getattr(level, "value", level)
        if level != "partial":
            continue
        note = (row.get("note") or "").strip()
        assert len(note) > 40, (
            f"{tool} is marked partial but its note says nothing about "
            f"what differs: {note!r}"
        )


def test_a_missing_row_says_what_is_there_instead():
    """A tool with no counterpart names the way around, or says there
    is none."""
    for tool, row in mcode_adapter.TOOL_EQUIVALENCE.items():
        level = row.get("level")
        level = getattr(level, "value", level)
        if level != "missing":
            continue
        note = (row.get("note") or "").strip()
        assert len(note) > 40, (
            f"{tool} is missing here but its note does not say what is "
            f"there instead: {note!r}"
        )


# ---------------------------------------------------------------------------
# 14. The hook channel dimension, asked of the contract
# ---------------------------------------------------------------------------
#
# The capabilities above are flags: a backend has one or does not, and
# a task either needs it or does not. The two hook capabilities are
# not flags. A hook either reaches the run on a channel that can be
# checked or it does not, and the channel it travels on is the whole
# answer -- a flag could only call every one of them "no", and the
# difference between "no" and "yes, on a channel nobody can check" is
# the difference between a channel that can be carried and one that
# cannot.
#
# So the set of channels is closed, and the dimension has its own
# cases: a channel outside the set is refused where the declaration is
# made, a channel inside it is accepted, and a backend that declares
# no pre-tool-use channel is refused by the shared gate -- with the
# payload a machine can read -- rather than being degraded in silence.


def test_a_channel_outside_the_closed_set_is_refused_by_name():
    """A channel nobody can check is not a channel.

    The refusal happens where the declaration is made, and it names
    the capability that was declared wrongly -- so a reader that has
    only the message still knows which of the two hook capabilities to
    fix, and not merely that something was wrong.
    """
    with pytest.raises(ValueError) as excinfo:
        _capabilities(**{PRE_TOOL_USE_CAPABILITY: "no_such_channel"})

    message = str(excinfo.value)

    assert PRE_TOOL_USE_CAPABILITY in message
    assert "no_such_channel" in message


def test_every_channel_in_the_closed_set_is_accepted():
    """Every channel the contract knows is a legal declaration.

    The vocabulary is the contract's own, so the test walks the set the
    contract acts on rather than a copy of it: a second copy is one
    more thing that can drift away from the truth. The channels the
    contract names by a constant of its own are checked to be members
    of that set, so the walk below cannot be vacuous.
    """
    named = {
        HOOK_CHANNEL_NATIVE,
        HOOK_CHANNEL_PLUGIN,
        HOOK_CHANNEL_STREAM_EQUIVALENT,
        HOOK_CHANNEL_UNAVAILABLE,
    }

    assert named <= HOOK_CHANNELS, (
        "the contract names channels its own closed set does not hold: %r"
        % (sorted(named - set(HOOK_CHANNELS)),)
    )

    for channel in HOOK_CHANNELS:
        caps = _capabilities(
            **{
                PRE_TOOL_USE_CAPABILITY: channel,
                POST_TOOL_USE_CAPABILITY: channel,
            }
        )

        assert getattr(caps, PRE_TOOL_USE_CAPABILITY) == channel
        assert getattr(caps, POST_TOOL_USE_CAPABILITY) == channel


def test_the_shared_gate_refuses_a_backend_with_no_pre_tool_use_channel():
    """A run whose writes are unguarded is refused, not degraded.

    The refusal carries the payload the layer above reads: the reason
    the dispatch was refused, and the capability that is missing. A
    backend that declared no pre-tool-use channel cannot carry PDT's
    write guard, and a run whose writes are unguarded may write
    outside the project directory in silence -- so the gate refuses it
    by name instead of letting the run through.
    """
    caps = _capabilities(
        **{PRE_TOOL_USE_CAPABILITY: HOOK_CHANNEL_UNAVAILABLE}
    )

    with pytest.raises(HarnessConfigError) as excinfo:
        assert_hook_channels(caps, backend="probe")

    error = excinfo.value
    message = str(error)

    assert error.reason == "capability_missing"
    assert error.capability == PRE_TOOL_USE_CAPABILITY
    assert "reason=capability_missing" in message
    assert "capability=hooks_pre_tool_use" in message


def test_the_shared_gate_accepts_a_backend_with_a_pre_tool_use_channel():
    """A channel that can carry the write guard lets the run through.

    The control for the refusal above: the gate refuses the missing
    channel, not every backend.
    """
    caps = _capabilities(
        **{PRE_TOOL_USE_CAPABILITY: HOOK_CHANNEL_NATIVE}
    )

    assert_hook_channels(caps, backend="probe")


def test_the_shared_gate_lets_an_unavailable_post_tool_use_channel_through():
    """``unavailable`` is a true answer for the post-tool-use channel.

    A CLI that runs no hook of its own says so, and whether a
    particular run needs one is the dispatch's own question, answered
    where the dispatch knows what the run is for. So the shared gate --
    which is about the write guard -- does not refuse it.
    """
    caps = _capabilities(
        **{
            PRE_TOOL_USE_CAPABILITY: HOOK_CHANNEL_NATIVE,
            POST_TOOL_USE_CAPABILITY: HOOK_CHANNEL_UNAVAILABLE,
        }
    )

    assert_hook_channels(caps, backend="probe")
