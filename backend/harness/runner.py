"""The one place a harness process is spawned.

Why this module exists
======================

Spawning a coding agent is four steps that used to be written out
again at every call site: build the argv, wrap it in the sandbox,
merge the environment, spawn the process and read its stream. Each
copy was slightly different — one wrapped the command *after* it had
already decided the environment, another read the whole stream into
memory before looking at it — and the differences were invisible,
because the code that had them was a long function that also resolved
providers and wrote settings files.

This module is those four steps, once. A caller hands it a harness and
an invocation; it returns a :class:`harness.contract.HarnessResult`.
Nothing above this layer spawns a process, so there is exactly one
place where the order of the steps is decided, and exactly one place
where a change to it has to be made.

The order is fixed
==================

``sandbox decision -> environment merge -> spawn -> read line by line``

* **The sandbox decision comes first.** A profile that is configured
  but cannot be applied is a configuration error, and
  :func:`claude_sandbox.wrap_command` raises for it. The raise
  happens *before* the spawn, so a broken profile leaves no
  half-started child behind — there is nothing to clean up, because
  nothing was started.
* **The environment is merged after the decision** and before the
  spawn, so the child gets the inherited environment, the marker the
  sandbox wrapper wrote, and the adapter's own additions — in that
  order, with the adapter's additions last.
* **The stream is read line by line.** The result carries the
  *normalized event stream* (the contract's own shape); the raw text
  of the stream is never held as one blob, so a run that talks for an
  hour does not cost an hour's worth of memory.

What the runner does not know
==============================

It does not know which harness it is driving. The argv, the
environment and the working directory arrive in the invocation; the
meaning of the output and of the exit code belongs to the adapter.

An adapter that has not implemented :meth:`Harness.parse_stream` or
:meth:`Harness.classify_exit` yet is not an error — the claude
adapter's stream work arrives separately from its command-line work.
Such an adapter gets the raw lines as events of type ``"output"``, and
the exit code is classified by the rules below. An adapter that *has*
implemented them gets its own answers, and the runner does not second-
guess them.

The child is always reaped
==========================

A spawn that fails half-way must not leave a process behind. The
child is started in its own session, so it can be signalled as a group
rather than as a single process, and it is waited for on every path:
the normal one (the stream ended, the exit code is read) and the
exceptional one (something raised while the stream was being read, in
which case the group is terminated and reaped before the error
leaves).

The runner owns the signal
==========================

A run can be cut short from the outside: the framework stops a plan
by signalling the process group the run belongs to. The default
disposition of ``SIGTERM`` ends the process where it stands, and a
process that ends there gives nothing back — the file the adapter
wrote for the child stays in the workspace, and the next
``git add -A`` puts it into a commit.

So the runner owns the signal for the length of the run. A
``SIGTERM`` becomes an exception the run can unwind from, and the
unwind is the ordinary one: the child is ended, the prepared context
is closed, the workspace goes back to what it was found as. The
disposition that was in place before the run is the disposition that
is in place after it — the runner borrows the signal, it does not
take it.
"""

from __future__ import annotations

import logging
import os
import signal
import subprocess
import threading
import time
from collections import deque
from contextlib import contextmanager, nullcontext
from typing import (
    Any,
    Callable,
    Deque,
    Dict,
    Iterable,
    Iterator,
    List,
    Optional,
    Sequence,
    Tuple,
)

import claude_sandbox
from bounded_subprocess import terminate_process_tree

from .contract import (
    Harness,
    HarnessConfigError,
    HarnessEvent,
    HarnessInvocation,
    HarnessOutcome,
    HarnessResult,
    OUTCOME_OK,
    OUTCOME_SIGNALED,
    OUTCOME_UNKNOWN,
    assert_hook_channels,
)

__all__ = [
    "ACTIVITY_LOG_ENV_KEY",
    "ActivityHeartbeat",
    "HEARTBEAT_EVIDENCE_MISSING",
    "HEARTBEAT_LOG_EVENT",
    "HEARTBEAT_SOURCE_HOOK_ACTIVITY_LOG",
    "HEARTBEAT_SOURCE_STREAM_EVENTS",
    "HEARTBEAT_STATE_ALIVE",
    "HEARTBEAT_STATE_STUCK",
    "HEARTBEAT_STATE_UNKNOWN",
    "HarnessInterrupted",
    "Runner",
    "SANDBOX_APPLIED",
    "SANDBOX_INHERITED",
    "SANDBOX_UNSANDBOXED",
    "carried_the_conversation",
]

logger = logging.getLogger(__name__)

#: The sandbox wrapper applied the profile: the child is confined.
SANDBOX_APPLIED = "applied"

#: The sandbox was inherited from an enclosing one.
SANDBOX_INHERITED = "inherited"

#: No profile is configured, so the child is not confined.
#:
#: The contract lists ``"not_configured"`` among the tokens a sandbox
#: state may take. This runner says ``"unsandboxed"`` instead, and the
#: difference is deliberate: the token answers "what was the child
#: run under", not "what was configured". An operator reading a run's
#: result wants to know whether the child was confined — and a token
#: named after the *configuration* reads as a statement about the
#: machine rather than about the run.
SANDBOX_UNSANDBOXED = "unsandboxed"

#: What each sandbox decision's reason becomes in the result.
_SANDBOX_STATE = {
    "applied": SANDBOX_APPLIED,
    "inherited": SANDBOX_INHERITED,
    "not_configured": SANDBOX_UNSANDBOXED,
}

#: The event type a raw output line carries when the adapter has no
#: parser of its own.
OUTPUT_EVENT = "output"

#: The event type a line the child wrote to stderr carries.
STDERR_EVENT = "stderr"

#: How many stderr lines are kept. A chatty child must not be able to
#: fill the pipe and block, and its output must not be unbounded
#: either; the tail is what diagnoses a failure.
STDERR_KEEP_LINES = 200

#: How long the stderr drain is given to finish once stdout ended.
STDERR_JOIN_TIMEOUT = 5.0


# ---------------------------------------------------------------------------
# The signal guard
# ---------------------------------------------------------------------------


class HarnessInterrupted(BaseException):
    """A termination signal reached the run before the child was done.

    A run that is cut short still owns things it has to give back: the
    file the adapter wrote for the child's benefit, the settings file
    that carries a credential, the child itself. The platform's default
    disposition for ``SIGTERM`` gives none of that back — it ends the
    process where it stands, and a file the adapter wrote stays in the
    workspace, where the next ``git add -A`` puts it into a commit.

    So the signal is turned into this exception instead, and the run
    unwinds through the same path every other ending takes: the child
    is ended, the prepared context is closed, and only then does the
    exception leave the runner.

    It is a :class:`BaseException` and not an :class:`Exception` on
    purpose. An ``except Exception`` somewhere up the stack would
    swallow it, and the process would carry on as if the run had ended
    normally — which is the failure this class exists to prevent.

    Attributes:
        signum: The signal that ended the run.
    """

    def __init__(self, signum: int) -> None:
        super().__init__(f"the run was interrupted by signal {signum}")
        self.signum = signum


@contextmanager
def _interrupt_guard() -> Iterator[None]:
    """Turn a termination signal into an exception the run can unwind from.

    The guard owns the signal for the length of the run and gives it
    back afterwards: whatever disposition was in place when the run
    started is the disposition in place when it ends. A handler
    somebody else installed — the server's, say — is displaced for the
    length of the run and put back afterwards, so the process keeps the
    termination semantics it had.

    A thread that is not the main thread gets no guard: Python only
    lets the main thread own a signal handler. That is not a quiet
    fallback — it is written down, because a run that cannot be
    interrupted cleanly is a run whose prepared context may be left
    behind, and a thing that fails quietly is worse than a thing that
    says so.

    The prepared context is not left behind by that alone. What the
    run writes is registered on the harness's process-level pending
    list, and the process's own stop path runs that list before it
    leaves — so a run on a worker thread still gives the workspace
    back when the process is told to stop. See
    :func:`harness.mcode.restore_pending_mcp_files`. The list is what
    covers the case this guard cannot; the guard is still what makes
    the run unwind on the main thread, where the process has no stop
    path of its own.

    Yields:
        Nothing. The block is the length of the run.
    """
    if threading.current_thread() is not threading.main_thread():
        logger.warning(
            "[HARNESS RUN] no signal guard installed: the run is on a "
            "thread that is not the main thread, and only the main "
            "thread may own a signal handler. A SIGTERM to this process "
            "will end it the way the platform ends it; what the run "
            "prepared is still owed to the workspace, and the process's "
            "own stop path is what gives it back."
        )
        yield
        return

    previous = {
        signum: signal.getsignal(signum)
        for signum in (signal.SIGTERM, signal.SIGINT)
    }

    def _interrupt(signum: int, _frame: Any) -> None:
        raise HarnessInterrupted(signum)

    for signum in previous:
        signal.signal(signum, _interrupt)
    try:
        yield
    finally:
        for signum, handler in previous.items():
            try:
                signal.signal(
                    signum,
                    handler if handler is not None else signal.SIG_DFL,
                )
            except (OSError, TypeError, ValueError):  # pragma: no cover
                logger.warning(
                    "[HARNESS RUN] could not restore the %s handler",
                    signal.Signals(signum).name,
                )


class Runner:
    """Spawns a harness and turns what it said into a result.

    The runner holds no state: one instance serves every run, and two
    runs never share anything but the process they each own.
    """

    def run(
        self,
        harness: Harness,
        invocation: HarnessInvocation,
        stdin_text: Optional[str] = None,
    ) -> HarnessResult:
        """Run one harness process and report what it produced.

        Args:
            harness: The adapter that owns the command line's meaning.
                Its ``parse_stream`` and ``classify_exit`` are used when
                it has them.
            invocation: How to spawn the process: the argv, the
                environment to add, the working directory, and an
                optional context manager to hold for the run.
            stdin_text: What to write to the child's standard input.
                The pipe is closed afterwards, so a child that reads to
                EOF sees the prompt and then the end of it.

        Returns:
            The result of the run: its exit code, its events, and what
            those mean.

        Raises:
            ValueError: The invocation carries no argv.
            HarnessConfigError: The run was asked for something the
                harness cannot do — a backend that declares no
                pre-tool-use hook channel to carry the write guard, a
                multi-turn task on a harness that reports no stream —
                or it produced no stream at all. No child is left behind
                in either case.
            claude_sandbox.SandboxUnavailableError: A profile is
                configured but cannot be applied. The child was never
                started.
            HarnessInterrupted: A termination signal reached the run.
                The child was ended and the prepared context was
                closed before the interruption left the runner.
        """
        argv = list(invocation.argv)
        if not argv:
            raise ValueError("Runner.run() needs a non-empty argv")

        # 1. The sandbox decision, before anything is spawned. A
        #    configured profile that cannot be applied raises here, and
        #    a child that was never started leaves nothing behind.
        env = os.environ.copy()
        decision = claude_sandbox.wrap_command(argv, env)

        # 2. The hook channels the run needs, before the child exists.
        #    PDT's write guard reaches a run through the backend's
        #    pre-tool-use channel; a backend that declares no such
        #    channel cannot carry the guard, and a run whose writes are
        #    unguarded is a run that may write outside the project
        #    directory in silence. The refusal names the capability and
        #    the backend, and it happens here, so no child is spawned.
        _assert_hook_channels(harness)

        # 3. The capability the run needs, before the child exists. A
        #    multi-turn task is a conversation, and a conversation needs
        #    a stream; a harness that says it cannot stream cannot
        #    produce one, so the run is refused here rather than
        #    answered with an envelope.
        _assert_can_stream(harness, invocation)

        # 4. The invocation's environment, merged on top of the
        #    inherited one and of the marker the wrapper just wrote.
        env.update(invocation.env_delta)

        # 5. The spawn, and everything that happens to the child.
        prepare = invocation.prepare
        context = prepare() if prepare is not None else nullcontext()
        # The guard is entered *before* the prepare context and left
        # *after* it. A signal that arrives while the context is being
        # unwound must still be ours to turn into an exception, and
        # the context must be unwound while the guard is in place: the
        # order is what makes a signalled run give the workspace back.
        with _interrupt_guard(), context:
            logger.debug(
                "[HARNESS RUN cmd=%r sandbox=%s]",
                decision.command[0],
                _SANDBOX_STATE.get(decision.reason, SANDBOX_UNSANDBOXED),
            )
            process: Optional["subprocess.Popen[str]"] = None
            try:
                process = subprocess.Popen(
                    decision.command,
                    stdin=subprocess.PIPE,
                    stdout=subprocess.PIPE,
                    stderr=subprocess.PIPE,
                    text=True,
                    bufsize=1,
                    cwd=invocation.cwd,
                    env=env,
                    start_new_session=True,
                )
                # The child exists.  Whoever has to publish it — so
                # that a stop can reach it — gets that chance here,
                # and gets it BEFORE the prompt is written: a child
                # that is still waiting for its prompt is a child that
                # can still be stopped.
                self._after_spawn(process)
                _write_stdin(process, stdin_text)
                events = self._collect_events(harness, process)
                exit_code = process.wait()
            except BaseException:
                # The child is ours until it is reaped. An error while
                # the stream was being read — or a signal that ended
                # the run — must not leave it running.
                #
                # A child that has already exited is not left running,
                # and it is not this runner's to finish: the dispatch's
                # own reap escalates through the child's *process
                # group*, and once the leader has been reaped the
                # group id cannot be read any more, so a second
                # terminate would degrade to a bare ``kill()`` of a
                # process that is already gone — plus a second wait on
                # a dead child, under a grace window that has nothing
                # to do with the one the dispatch already gave it.
                if process is not None and process.poll() is None:
                    terminate_process_tree(process)
                raise
            finally:
                # The child is gone; its pipes are not needed and must
                # not be left for the garbage collector to close.
                if process is not None:
                    # The counterpart of the spawn hook: whatever was
                    # published when the child appeared is withdrawn
                    # when the run ends — including when it ended in a
                    # failure between the spawn and the read, which is
                    # the window a caller that only cleans up at the
                    # end of the read would leave a stale entry behind.
                    self._after_run(process)
                    _close_pipes(process)

        # The child is gone and its context is closed. What it said is
        # now the only thing there is to judge: a multi-turn task that
        # produced no stream did not do what it was asked, and saying
        # so is the only honest report.
        _assert_streamed(invocation, events, _harness_name(harness))

        summary = _summarize(harness, events, exit_code)
        return HarnessResult(
            exit_code=exit_code,
            events=tuple(events),
            final_text=summary.final_text,
            usage=summary.usage,
            usage_partial=summary.usage_partial,
            is_error=summary.is_error,
            session_id=summary.session_id,
            sandbox_state=_SANDBOX_STATE.get(decision.reason, SANDBOX_UNSANDBOXED),
            harness=_harness_name(harness),
            outcome=summary.outcome,
        )

    def _after_spawn(self, process: "subprocess.Popen[str]") -> None:
        """Called the moment the child exists, before it is fed.

        The runner owns the spawn, and this is the one moment at which
        a caller can learn that the child exists.  A caller that has
        to publish the child — so that a stop can reach it — needs
        that moment, and it needs it BEFORE the prompt is written: a
        child that is still waiting for its prompt is a child whose
        work can still be taken back.

        The default does nothing: a runner with no caller to serve has
        nothing to publish.

        Args:
            process: The child that was just started.
        """
        return None

    def _after_run(self, process: "subprocess.Popen[str]") -> None:
        """Called when the run is over, whatever ended it.

        The counterpart of :meth:`_after_spawn`: whatever was
        published when the child appeared is withdrawn when the run
        ends.  It runs on the failure paths too — a run that died
        between the spawn and the read is still a run that ended, and
        a child that is gone is not a live dispatch any more.

        Args:
            process: The child the run ended with.
        """
        return None

    def _collect_events(
        self,
        harness: Harness,
        process: "subprocess.Popen[str]",
    ) -> List[HarnessEvent]:
        """Read the child's output and turn it into events.

        Standard output is read line by line and handed to the
        adapter's parser; standard error is drained at the same time,
        because a child that fills the stderr pipe while nobody is
        reading it blocks forever.
        """
        stderr_lines: Deque[str] = deque(maxlen=STDERR_KEEP_LINES)
        drain = threading.Thread(
            target=_drain_stderr,
            args=(process.stderr, stderr_lines),
            name="harness-stderr-drain",
            daemon=True,
        )
        drain.start()

        parser = getattr(harness, "parse_stream", None)
        if parser is None:
            # No parser yet: the raw lines are the events. They are
            # still read one at a time, so the stream is never held as
            # one blob.
            events = [_line_event(OUTPUT_EVENT, line) for line in _lines(process.stdout)]
        else:
            events = list(parser(_lines(process.stdout)))
            # A parser is free to stop early. The rest of the stream
            # still has to be drained, or the child blocks on a full
            # pipe and the run never ends.
            for _ in process.stdout:
                pass

        drain.join(timeout=STDERR_JOIN_TIMEOUT)
        events.extend(_line_event(STDERR_EVENT, line) for line in stderr_lines)
        return events


# ---------------------------------------------------------------------------
# The pieces the run is made of
# ---------------------------------------------------------------------------


def _assert_hook_channels(harness: Harness) -> None:
    """Refuse a backend whose hook channels cannot carry the run.

    This is the spawn point, so it is the last place a channel that is
    not there can still be refused without a child having run. A
    backend that declares no pre-tool-use channel cannot carry PDT's
    write guard, and a run whose writes are unguarded is a run that may
    write outside the project directory, outside the task's own
    declaration, or over a file another task holds the lock on — in
    silence, because nothing was there to say so.

    The channel is the adapter's to declare, so the runner only reads
    the declaration and puts the two together. The rule itself lives
    in the contract, because the adapter that builds the command line
    checks the same declaration before a command line exists, and two
    copies of one rule would be two rules.

    Args:
        harness: The adapter that owns the command line.

    Raises:
        HarnessConfigError: The backend declares no pre-tool-use hook
            channel, or declares a channel the contract does not know.
            Nothing was spawned.
    """
    assert_hook_channels(
        harness.capabilities(), backend=_harness_name(harness)
    )


def _assert_can_stream(harness: Harness, invocation: HarnessInvocation) -> None:
    """Refuse a multi-turn run on a harness that cannot stream.

    The fact that the run is multi-turn is the adapter's to state — it
    wrote the command line — and the capability that says whether the
    harness can stream is the adapter's to declare. The runner only
    puts the two together, and refuses the combination that cannot
    work: a multi-turn task on a harness that reports no stream would
    be answered with the one thing a multi-turn task must not be
    answered with, namely an envelope.

    A single-turn run is not affected. An envelope on its own is the
    whole answer of a single-turn task.

    Args:
        harness: The adapter that owns the command line.
        invocation: How the run was asked for.

    Raises:
        HarnessConfigError: The run is multi-turn and the harness
            declares no stream. Nothing was spawned.
    """
    if not invocation.multi_turn:
        return

    capabilities = harness.capabilities()
    if capabilities.stream_events:
        return

    raise HarnessConfigError(
        f"a multi-turn task needs a stream of events, and the harness "
        f"{_harness_name(harness)!r} declares no stream "
        f"(stream_events is False); refusing to run a multi-turn task "
        f"that could only produce its terminal envelope"
    )


def _assert_streamed(
    invocation: HarnessInvocation,
    events: Sequence[HarnessEvent],
    harness_name: str,
) -> None:
    """Refuse a multi-turn run that produced no stream.

    A multi-turn task is a conversation, and a conversation is the
    assistant's own turns arriving while it happens. A run that
    produced only its terminal envelope answered a single-turn
    question; handing that to a caller who asked for a conversation
    would let one event be read as a whole conversation.

    So the run is refused, loudly, instead of being passed off as the
    thing it was asked for. A single-turn run is not affected: an
    envelope on its own is the whole answer of a single-turn task.

    Args:
        invocation: How the run was asked for.
        events: The events the run produced, in the order they arrived.
        harness_name: The adapter's name, for the message.

    Raises:
        HarnessConfigError: The run is multi-turn and the stream
            carried no turn of a conversation — an assistant event
            with text or with a tool call behind it.
    """
    if not invocation.multi_turn:
        return
    if _streamed_assistant(events):
        return

    types = [event.type for event in events]
    raise HarnessConfigError(
        f"a multi-turn task needs a stream of assistant events, and the "
        f"harness {harness_name!r} produced none: the run carried no turn "
        f"of a conversation — its terminal envelope is all it produced "
        f"(stream_events 缺失 / 仅终态 envelope). "
        f"Event types: {types!r}"
    )


def _streamed_assistant(events: Sequence[HarnessEvent]) -> bool:
    """Whether the stream carried the work of a conversation.

    A conversation is the assistant's own turns, and — in the claude
    stream — the tool calls those turns make. A run that produced
    neither produced no conversation at all.

    What an event carries decides, not what it is called. An
    assistant event counts when it has text behind it, or a tool call
    behind it; a type label on its own is not a turn. An event that
    was given the label without any content behind it is the receipt
    of a run wearing the name of a conversation, and a gate that
    accepted it would let a run that never streamed pass as one that
    did.

    Args:
        events: The events of one run, in the order they arrived.

    Returns:
        ``True`` when the stream carried an assistant event with text
        or with a ``tool_use`` content block.
    """
    for event in events:
        if event.type != "assistant":
            continue
        if event.text:
            return True
        if _carries_tool_use(event.raw):
            return True
    return False


def carried_the_conversation(events: Sequence[HarnessEvent]) -> bool:
    """Whether the stream carried a conversation, and not only its envelope.

    The terminal envelope is what every run ends with — including a run
    that never streamed: it is the summary of the run, not the run. A
    conversation is more than that. It is the assistant's own turns, the
    tool calls those turns make, or the session event that says a
    conversation was opened at all (claude's ``init``, mcode's
    ``session.started``).

    The turns are judged by what they carry, not by what they are
    called: the same judgement the runner's own criterion makes (see
    :func:`_streamed_assistant`). An event that was given the
    ``assistant`` label without any content behind it is not a turn of
    a conversation, and it does not count as one here either.

    This is the question the DISPATCH asks, and it is not the question
    the runner's criterion asks. The runner refuses a run that
    **promised** a stream and produced no assistant event (see
    :func:`_assert_streamed`) — the stricter question, and it stays
    where it is. This one asks the weaker thing: did the run say
    anything at all beyond its envelope.

    Args:
        events: The events of one run, in the order they arrived.

    Returns:
        ``True`` when the stream carried anything but the terminal
        envelope.
    """
    if _streamed_assistant(events):
        return True
    return any(event.type == "system" for event in events)


def _carries_tool_use(raw: Any) -> bool:
    """Whether a payload carries a ``tool_use`` content block.

    Args:
        raw: The payload an event was parsed out of.

    Returns:
        ``True`` when the payload's message content carries a
        ``tool_use`` block.
    """
    if not isinstance(raw, dict):
        return False
    message = raw.get("message")
    if not isinstance(message, dict):
        return False
    content = message.get("content")
    if not isinstance(content, list):
        return False
    return any(
        isinstance(block, dict) and block.get("type") == "tool_use"
        for block in content
    )


def _lines(stream: Any) -> Iterable[str]:
    """The stream's lines, without their terminator.

    The adapter is handed the text of a line, not the line and the
    byte that ends it: parsing a line should not have to know how the
    child chose to end it.
    """
    if stream is None:
        return ()
    for raw in stream:
        yield raw.rstrip("\n").rstrip("\r")


def _line_event(event_type: str, line: str) -> HarnessEvent:
    """One line of output, as an event."""
    return HarnessEvent(type=event_type, raw={"line": line}, text=line)


def _close_pipes(process: "subprocess.Popen[str]") -> None:
    """Close the child's pipes.

    Called once the child has been reaped: nothing can be written to
    it any more, and a backend that runs a harness many times over
    must not leave a descriptor behind each time.
    """
    for stream in (process.stdin, process.stdout, process.stderr):
        if stream is None:
            continue
        try:
            stream.close()
        except (OSError, ValueError):  # pragma: no cover - already closed
            pass


def _drain_stderr(stream: Any, sink: Deque[str]) -> None:
    """Read standard error into ``sink`` until the stream ends."""
    if stream is None:
        return
    try:
        for raw in stream:
            sink.append(raw.rstrip("\n").rstrip("\r"))
    except (OSError, ValueError):  # pragma: no cover - closed pipe
        pass


def _write_stdin(process: "subprocess.Popen[str]", stdin_text: Optional[str]) -> None:
    """Write the prompt and close the pipe.

    The pipe is closed even when there is nothing to write: a child
    that reads its prompt from standard input waits for the end of the
    stream, and a pipe left open is a run that never finishes.
    """
    stream = process.stdin
    if stream is None:
        return
    try:
        if stdin_text:
            stream.write(stdin_text)
            if not stdin_text.endswith("\n"):
                stream.write("\n")
            stream.flush()
    except (BrokenPipeError, OSError):
        # The child closed its input before reading all of it. The run
        # is the child's to answer for, not an error of ours.
        pass
    finally:
        try:
            stream.close()
        except (OSError, ValueError):  # pragma: no cover - closed pipe
            pass


def _default_outcome(exit_code: int) -> HarnessOutcome:
    """The verdict for a run whose adapter does not classify exits."""
    if exit_code == 0:
        return HarnessOutcome(kind=OUTCOME_OK)
    if exit_code < 0:
        return HarnessOutcome(
            kind=OUTCOME_SIGNALED,
            message=f"the child was killed by signal {-exit_code}",
        )
    return HarnessOutcome(
        kind=OUTCOME_UNKNOWN,
        message=f"the child exited with code {exit_code}",
    )


def _harness_name(harness: Harness) -> str:
    """The adapter's name, for the result.

    An adapter that names itself is taken at its word. One that does
    not is named after its class — ``McodeHarness`` is ``mcode`` —
    because a result that cannot say which backend produced it is
    half an answer.
    """
    name = getattr(harness, "name", "")
    if isinstance(name, str) and name.strip():
        return name.strip()
    class_name = type(harness).__name__
    if class_name.endswith("Harness"):
        class_name = class_name[: -len("Harness")]
    return class_name.lower()


class _Summary:
    """What the events of a run add up to."""

    __slots__ = (
        "final_text",
        "usage",
        "usage_partial",
        "is_error",
        "session_id",
        "outcome",
    )

    def __init__(
        self,
        final_text: str,
        usage: Optional[Dict[str, Any]],
        usage_partial: bool,
        is_error: bool,
        session_id: Optional[str],
        outcome: HarnessOutcome,
    ) -> None:
        self.final_text = final_text
        self.usage = usage
        self.usage_partial = usage_partial
        self.is_error = is_error
        self.session_id = session_id
        self.outcome = outcome


def _summarize(
    harness: Harness,
    events: Sequence[HarnessEvent],
    exit_code: int,
) -> _Summary:
    """Read the run's verdict out of its events.

    The event vocabulary is the contract's: ``"result"`` carries the
    final answer, ``"error"`` carries a failure, and an event that
    reports usage or a session id is the last one that knows about it.
    An adapter that classifies the exit itself has the final word.

    The ``usage_partial`` flag is read, not recomputed. The adapter
    that wrote the usage block is the one that knows which of its
    fields were never reported, and it says so on the event that
    carries the count. A runner that re-derived the flag from the exit
    code would throw that knowledge away: a run that ended cleanly but
    reported two of the four counts would be counted as complete, and
    the number would understate the cost without saying so.
    """
    final_text = ""
    usage: Optional[Dict[str, Any]] = None
    usage_partial: Optional[bool] = None
    session_id: Optional[str] = None
    reported_error = False

    for event in events:
        if event.type == "result" and event.text:
            final_text = event.text
        if event.usage:
            # The count and the flag that describes it travel together:
            # the last event that reports a usage is the one whose
            # marker counts.
            usage = event.usage
            usage_partial = event.usage_partial
        elif event.usage_partial:
            usage_partial = True
        if event.session_id:
            session_id = event.session_id
        if event.is_error or event.type == "error":
            reported_error = True

    classifier = getattr(harness, "classify_exit", None)
    if classifier is not None:
        outcome = classifier(exit_code, events)
    else:
        outcome = _default_outcome(exit_code)

    return _Summary(
        final_text=final_text,
        usage=usage,
        # The adapter's own verdict on the count, and — on top of it —
        # the one fact the adapter cannot know: a run that did not end
        # cleanly may have reported only part of what it spent.
        usage_partial=bool(usage_partial) or exit_code != 0,
        is_error=reported_error or outcome.kind != OUTCOME_OK,
        session_id=session_id,
        outcome=outcome,
    )


# ---------------------------------------------------------------------------
# The activity heartbeat
# ---------------------------------------------------------------------------
#
# The heartbeat is the *observable behaviour* that says a run is alive.
# It is deliberately not a particular file.
#
# One backend's agent writes a hook activity log: every tool call
# leaves a line in it, and the line's timestamp is the run's own
# account of what it was doing.  Another backend's agent has no hooks
# and writes nothing but its own event stream — and that stream is the
# *same* fact, said the same way.  A watchdog built around the first
# would have had nothing at all to watch on the second, and a run whose
# activity log simply did not exist would never have been judged stuck.
#
# So the tracker below counts the silence, and the source is whatever
# produced the last sign of life.  A run that produced nothing at all
# says so — ``evidence_missing`` — and is still judged stuck once the
# silence has grown past the threshold.  The absence of a source is a
# fact about the run; it is never a reason to stop watching it.


#: The source of a heartbeat that came from the run's own event stream.
HEARTBEAT_SOURCE_STREAM_EVENTS = "stream_events"

#: The source of a heartbeat that came from the agent's own hooks
#: writing to the activity log.
HEARTBEAT_SOURCE_HOOK_ACTIVITY_LOG = "hook_activity_log"

#: The source of a run that produced no evidence of activity at all.
HEARTBEAT_EVIDENCE_MISSING = "evidence_missing"

#: The state of a run that has said something recently enough.
HEARTBEAT_STATE_ALIVE = "alive"

#: The state of a run that has been silent for longer than the cap.
HEARTBEAT_STATE_STUCK = "stuck"

#: The state of a run nobody has a verdict about.
HEARTBEAT_STATE_UNKNOWN = "unknown"

#: The event the execution log carries a heartbeat under.
HEARTBEAT_LOG_EVENT = "coding_query_heartbeat"

#: The environment variable that carries the activity log's path into
#: the child, so that the run and the watcher agree on which file it is.
ACTIVITY_LOG_ENV_KEY = "PDT_SUBAGENT_LOG_FILE"

#: The order the sources are reported in.
#:
#: The hook activity log comes first because it is the log the agent's
#: own tooling writes: a run that has one is credited with it even
#: though its stream was talking too.  The stream events come second,
#: because they are the *equivalent* source for a run whose agent has
#: no hooks.  A run that has neither is reported as missing evidence.
_HEARTBEAT_SOURCE_ORDER = (
    HEARTBEAT_SOURCE_HOOK_ACTIVITY_LOG,
    HEARTBEAT_SOURCE_STREAM_EVENTS,
)


class ActivityHeartbeat:
    """What a run has said, and when it last said something.

    The tracker is deliberately ignorant of what produced the signs of
    life: it is handed an observation with the source it came from, and
    it answers two questions — how long has the run been silent, and
    what was the sign it last gave.

    The silence is counted from the run's start when no sign has ever
    arrived.  That is the whole point of the class: a run whose
    activity log does not exist is a run that has said nothing, and a
    run that has said nothing for longer than the cap is stuck, exactly
    like a run whose log went quiet.

    Attributes:
        threshold_sec: How long the run may be silent before it is
            judged stuck.
        started_at: When the run started, on the tracker's clock.
    """

    def __init__(
        self,
        *,
        threshold_sec: float,
        started_at: Optional[float] = None,
        clock: Optional[Callable[[], float]] = None,
    ) -> None:
        """Prepare the tracker.

        Args:
            threshold_sec: How long the run may be silent before it is
                judged stuck.
            started_at: When the run started.  Defaults to now.
            clock: The clock the observations are on.  Defaults to
                :func:`time.monotonic`, and every observation is
                expected to be on the same one — a wall-clock stamp
                mixed into a monotonic clock would make the silence a
                number rather than a duration.
        """
        self._threshold_sec = float(threshold_sec)
        self._clock: Callable[[], float] = (
            clock if clock is not None else time.monotonic
        )
        self._started_at = (
            float(started_at) if started_at is not None else self._clock()
        )
        self._last_at: Optional[float] = None
        self._last_source: Optional[str] = None
        self._sources: List[str] = []

    # -- the observations --------------------------------------------------

    def observe(self, source: str, *, at: Optional[float] = None) -> None:
        """Record that the run said something.

        Args:
            source: Where the sign came from.  One of the
                ``HEARTBEAT_SOURCE_*`` names.
            at: When it was said, on the tracker's clock.  Defaults to
                now.
        """
        when = self._clock() if at is None else float(at)
        if self._last_at is None or when > self._last_at:
            self._last_at = when
            self._last_source = source
        if source not in self._sources:
            self._sources.append(source)

    def observe_stream(self, *, at: Optional[float] = None) -> None:
        """Record the run's own event stream as a sign of life.

        Args:
            at: When the event was seen, on the tracker's clock.
        """
        self.observe(HEARTBEAT_SOURCE_STREAM_EVENTS, at=at)

    # -- what is known -----------------------------------------------------

    @property
    def threshold_sec(self) -> float:
        """How long the run may be silent before it is judged stuck."""
        return self._threshold_sec

    @property
    def started_at(self) -> float:
        """When the run started, on the tracker's clock."""
        return self._started_at

    @property
    def last_heartbeat_at(self) -> Optional[float]:
        """When the run last said something, or ``None`` if it never did."""
        return self._last_at

    @property
    def last_source(self) -> Optional[str]:
        """The source of the last sign of life, or ``None``."""
        return self._last_source

    @property
    def sources(self) -> Tuple[str, ...]:
        """Every source that has produced a sign, in the order they did."""
        return tuple(self._sources)

    # -- the answers -------------------------------------------------------

    def silence_seconds(self, now: Optional[float] = None) -> float:
        """How long the run has been silent.

        The silence is counted from the last sign of life, and from the
        run's start when there has never been one.

        Args:
            now: The moment to measure at, on the tracker's clock.
                Defaults to now.

        Returns:
            The seconds of silence.
        """
        moment = self._clock() if now is None else float(now)
        baseline = self._last_at if self._last_at is not None else self._started_at
        return max(0.0, moment - baseline)

    def source(self) -> str:
        """The source the run is credited with.

        Returns:
            The hook activity log when the run produced one, else the
            stream events when it produced those, else
            ``evidence_missing``.
        """
        for candidate in _HEARTBEAT_SOURCE_ORDER:
            if candidate in self._sources:
                return candidate
        return HEARTBEAT_EVIDENCE_MISSING

    def state(self, now: Optional[float] = None) -> str:
        """Whether the run is alive or stuck.

        The verdict is the silence and nothing else.  A run with no
        source is judged exactly like a run with one that went quiet:
        the missing evidence never buys the run more time.

        Args:
            now: The moment to judge at, on the tracker's clock.
                Defaults to now.

        Returns:
            ``alive`` or ``stuck``.
        """
        if self.silence_seconds(now) > self._threshold_sec:
            return HEARTBEAT_STATE_STUCK
        return HEARTBEAT_STATE_ALIVE

    def report(self, now: Optional[float] = None) -> Dict[str, Any]:
        """The heartbeat, in the shape the execution log carries it.

        Args:
            now: The moment to report at, on the tracker's clock.
                Defaults to now.

        Returns:
            The source, the state, the silence and the threshold.
        """
        moment = self._clock() if now is None else float(now)
        return {
            "heartbeat_source": self.source(),
            "heartbeat_state": self.state(moment),
            "heartbeat_silent_sec": round(self.silence_seconds(moment), 3),
            "heartbeat_threshold_sec": self._threshold_sec,
            "heartbeat_sources_seen": list(self._sources),
            "heartbeat_last_source": self._last_source,
        }
