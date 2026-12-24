"""The claude dispatch must go through the harness layer — and change nothing.

What is pinned here
-------------------
Three contracts, in the order they matter:

1. **The dispatch asks the runner to run.** ``_run_claude_interactive``
   used to assemble the command line, wrap it in a sandbox and spawn it
   itself. It now hands a :class:`~harness.contract.HarnessInvocation`
   to :class:`~harness.runner.Runner` and reads the answer out of the
   result the runner answers with. This file is the gate that says so:
   the runner is stubbed, and the stub records what it was handed.

2. **The command line is the one that was there before.** The argv the
   dispatch builds is compared against the baseline captured from the
   pre-refactor construction
   (``backend/tests/fixtures/harness/claude_argv_golden.json``) — first
   the six elements every claude command line starts with, then one
   whole baseline case, byte for byte.

3. **The spawn is not in this module any more.** ``subprocess.Popen`` is
   the thing that used to be inlined here, so the source of
   ``coding_tool.py`` must not *call* it: a second spawn path cannot
   grow back in here unnoticed. The check is made on the tree rather
   than on the text, so a module that talks about the spawn in a
   comment is not mistaken for a module that performs one.

Why the runner is stubbed rather than driven
--------------------------------------------
The question this file asks is "which object does the dispatch hand the
command line to, and what does it read the answer out of". A real child
process would answer a different question — "does a claude CLI still
work" — and it would answer it by accident: the assertions below would
hold whether the dispatch went through the runner or spawned the child
itself. The stub makes the seam visible. If the dispatch stops using the
runner, the stub is never called and the first test fails.

Why the answer comes out of the events
--------------------------------------
The stub answers with the events of one finished conversation, in the
shape the claude adapter produces them, and the dispatch is expected to
read the text and the session id out of them. That is the contract the
harness layer offers: the layer above the adapter consumes the
*normalized* stream, not a private re-parse of the raw lines.

The stream the stub answers with is deliberately not self-consistent:
the assistant says ``hello`` and the result event says something else.
A dispatch that took its answer from the result event instead of the
assistant's text would answer ``"the summary"`` — and the old code did
not do that, so neither may this one.
"""

from __future__ import annotations

import ast
import json
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Dict, List, Tuple

import pytest

import coding_tool
from coding_tool import ClaudeCodingTool
from harness.claude import ClaudeHarness, parse_stream
from harness.contract import (
    HarnessConfigError,
    HarnessInvocation,
    HarnessOutcome,
    HarnessResult,
    OUTCOME_OK,
)
from harness.mcode import McodeHarness
from harness.runner import Runner
from mcode_profiles import ProfileBinding

pytestmark = pytest.mark.unit


# ---------------------------------------------------------------------------
# The baseline
# ---------------------------------------------------------------------------

#: ``backend/tests/unit/harness/`` -> the harness fixtures live two
#: levels up, next to the other fixture trees.
_GOLDEN_PATH = (
    Path(__file__).resolve().parents[2] / "fixtures" / "harness" / "claude_argv_golden.json"
)

#: The conversation the recorded stream belongs to. A fixed, obviously
#: synthetic id: the value is part of the expectation, so it has to be
#: the same on every machine.
_SESSION_ID = "11111111-1111-1111-1111-111111111111"

#: The working directory the baseline case was captured in. It travels in
#: the comparison — a command line that is right but runs in the wrong
#: directory is still a change — and it is only ever carried as a
#: string, because the runner is stubbed and nothing is spawned.
_CAPTURED_CWD = "/tmp/pdt-claude-baseline/workdir"

#: The stream a claude CLI writes for one turn: the init event, the
#: assistant's text, and the result that ends the conversation.
#:
#: The result event carries a *different* text than the assistant did,
#: on purpose — see the module docstring.
_STREAM_LINES: Tuple[str, ...] = (
    json.dumps({"type": "system", "subtype": "init", "session_id": _SESSION_ID}),
    json.dumps({
        "type": "assistant",
        "message": {"content": [{"type": "text", "text": "hello"}]},
    }),
    json.dumps({"type": "result", "result": "the summary", "is_error": False}),
)

#: What the assistant said — the answer the dispatch owes.
_ANSWER = "hello"


def _golden() -> Dict[str, Any]:
    """The baseline, read from disk.

    A missing baseline is a failure, not a skip: a skipped gate is
    indistinguishable from a passing one.
    """
    if not _GOLDEN_PATH.is_file():
        pytest.fail(
            f"the claude argv baseline is missing: {_GOLDEN_PATH}. A "
            "baseline that is not there cannot prove that moving the "
            "dispatch changed nothing."
        )
    return json.loads(_GOLDEN_PATH.read_text(encoding="utf-8"))


def _golden_case(name: str) -> Dict[str, Any]:
    """One baseline case, by name.

    Args:
        name: The case's name.

    Returns:
        The case — its argv and its working directory.
    """
    for case in _golden()["cases"]:
        if case["name"] == name:
            return case
    pytest.fail(
        f"the baseline has no case named {name!r}; it holds "
        f"{[case['name'] for case in _golden()['cases']]}"
    )


# ---------------------------------------------------------------------------
# The harness the dispatch runs against
# ---------------------------------------------------------------------------


def _tool(monkeypatch, cwd: Any, **kwargs: Any) -> ClaudeCodingTool:
    """A tool whose provider walk resolves nothing.

    The walk is not what this file is about, and letting it reach the
    network would make the file slow and flaky. It is cut at the root:
    the tool is put in inherit mode, so no provider is looked up at
    all, and the two hooks below are cut as well, so a dispatch that
    ignored the mode still cannot reach the network or a real provider
    row.

    Args:
        monkeypatch: The fixture that undoes the cuts afterwards.
        cwd: The working root the tool is built with. Every tool names
            one: a child that runs in a directory nobody named is the
            mistake the work-root contract exists to prevent.
        kwargs: The tool's own constructor arguments.

    Returns:
        The tool.
    """
    monkeypatch.setattr(
        ClaudeCodingTool,
        "_load_provider_from_db",
        staticmethod(lambda *a, **k: {}),
    )
    monkeypatch.setattr(
        ClaudeCodingTool,
        "_check_provider_availability",
        staticmethod(lambda *a, **k: (False, {})),
    )
    tool = ClaudeCodingTool(cwd=cwd, **kwargs)
    # Inherit mode is the mode an operator picks when the providers
    # come from somewhere else: no lookup, no failover, and nothing
    # written into the child's environment. Without it the dispatch
    # refuses to run at all — "no provider is available for this call
    # and no endpoint was pinned" — which is the right answer for a
    # call that really has no provider, and the wrong answer for a
    # test that is not about providers at all.
    tool.inherit_providers = True
    return tool


def _recorded_runner(monkeypatch) -> List[Dict[str, Any]]:
    """Replace the runner with a recorder that answers like the CLI.

    The stub plays the part the runner plays: it is handed the harness
    and the invocation, and it answers with the events of one finished
    conversation. What it records is what the dispatch handed over.

    Args:
        monkeypatch: The fixture that puts the real runner back.

    Returns:
        The list the recorded calls land in.
    """
    calls: List[Dict[str, Any]] = []

    def _run(self, harness, invocation, stdin_text=None, **kwargs):
        calls.append({
            "harness": harness,
            "invocation": invocation,
            "stdin": stdin_text,
        })
        return HarnessResult(
            exit_code=0,
            events=tuple(parse_stream(_STREAM_LINES)),
            final_text=_ANSWER,
            session_id=_SESSION_ID,
            sandbox_state="unsandboxed",
            harness="claude",
            outcome=HarnessOutcome(kind=OUTCOME_OK),
        )

    monkeypatch.setattr(Runner, "run", _run)
    return calls


# ---------------------------------------------------------------------------
# 1. The dispatch goes through the runner
# ---------------------------------------------------------------------------


def test_dispatch_goes_through_runner(monkeypatch, tmp_path):
    """The command line is handed to the runner, and the answer is read
    out of what the runner answered with."""
    calls = _recorded_runner(monkeypatch)
    tool = _tool(monkeypatch, cwd=tmp_path)

    text, session_id, _meta = tool._run_claude_interactive(
        "p", system_instruction="S", resume=False,
    )

    assert len(calls) == 1, (
        "the dispatch did not run through the runner exactly once — it ran "
        f"{len(calls)} times"
    )
    call = calls[0]

    assert isinstance(call["invocation"], HarnessInvocation), (
        "the dispatch handed the runner a "
        f"{type(call['invocation']).__name__}, not a HarnessInvocation"
    )
    assert call["harness"] is coding_tool.current_harness(), (
        "the dispatch ran against a different harness than the one this "
        "process drives"
    )

    # The answer is the assistant's text, not the result event's summary.
    assert text == _ANSWER, (
        f"the dispatch answered {text!r}; the answer comes out of the run's "
        "events, and the assistant's text is what the old path returned"
    )
    assert session_id == _SESSION_ID, (
        f"the dispatch answered with session {session_id!r}; the session id "
        "comes out of the run's init event"
    )


# ---------------------------------------------------------------------------
# 2. The command line is the one that was there before
# ---------------------------------------------------------------------------


def test_argv_unchanged_for_claude(monkeypatch, tmp_path):
    """The command line still starts with the six elements it always did."""
    calls = _recorded_runner(monkeypatch)
    tool = _tool(monkeypatch, cwd=tmp_path)

    tool._run_claude_interactive("p", system_instruction="S", resume=False)

    argv = list(calls[0]["invocation"].argv)
    base = list(_golden_case("create_plain")["argv"][:6])

    assert argv[:6] == base, (
        f"the command line starts {argv[:6]!r}; the baseline starts {base!r}"
    )


def test_the_whole_command_line_matches_the_baseline(monkeypatch):
    """One baseline case, replayed through the dispatch, byte for byte.

    The six-element check above says the command line has the right
    *shape*. This one says it is the *same* command line: every flag, in
    the same order, with the same value, run in the same directory.
    """
    calls = _recorded_runner(monkeypatch)
    tool = _tool(monkeypatch, cwd=_CAPTURED_CWD)

    tool._run_claude_interactive("p", session_id=_SESSION_ID, resume=False)

    case = _golden_case("create_plain")
    invocation = calls[0]["invocation"]

    assert list(invocation.argv) == list(case["argv"]), (
        f"the command line is {list(invocation.argv)!r}; the baseline's is "
        f"{list(case['argv'])!r}"
    )
    assert invocation.cwd == case["cwd"], (
        f"the command line runs in {invocation.cwd!r}; the baseline's runs "
        f"in {case['cwd']!r}"
    )


# ---------------------------------------------------------------------------
# 3. The spawn is not in this module any more
# ---------------------------------------------------------------------------


def _popen_calls(source: str) -> List[int]:
    """Every line in *source* that really calls the spawn point.

    The spawn is looked for in the tree, not in the text. A comment or
    a docstring that *mentions* ``subprocess.Popen`` says that the
    module talks about the spawn; it does not say that the module
    performs one — and a gate that cannot tell the two apart is either
    blind (it stops at the first mention) or useless (it stops
    meaning anything once the module is allowed to talk about its own
    history).

    Both spellings are found: the attribute form (``subprocess.Popen``,
    including an aliased ``import subprocess as x``) and the name form
    (``from subprocess import Popen``).

    Args:
        source: The text of the module to scan.

    Returns:
        The line numbers of the calls, in source order.
    """
    tree = ast.parse(source)

    # The names the module binds the spawn point to.
    module_aliases: set = set()
    direct_aliases: set = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                if alias.name == "subprocess":
                    module_aliases.add(alias.asname or "subprocess")
        elif isinstance(node, ast.ImportFrom):
            if node.module == "subprocess":
                for alias in node.names:
                    if alias.name == "Popen":
                        direct_aliases.add(alias.asname or "Popen")

    lines: List[int] = []
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call):
            continue
        func = node.func
        if (
            isinstance(func, ast.Attribute)
            and func.attr == "Popen"
            and isinstance(func.value, ast.Name)
            and func.value.id in module_aliases
        ):
            lines.append(node.lineno)
        elif isinstance(func, ast.Name) and func.id in direct_aliases:
            lines.append(node.lineno)
    return sorted(lines)


def test_no_popen_in_coding_tool():
    """``coding_tool`` does not spawn a process itself any more.

    The runner is the one place a harness process is started. A second
    spawn path in this module would be a second set of bugs — the kind
    that only shows up under a sandbox, or under a timeout, or on the
    one machine whose environment differs.
    """
    source = Path(coding_tool.__file__).read_text(encoding="utf-8")
    calls = _popen_calls(source)

    assert calls == [], (
        "coding_tool still spawns a process itself; the runner is the one "
        f"place a harness process is started (lines {calls})"
    )


# ---------------------------------------------------------------------------
# 4. The claude-only settings file stays on the claude path
# ---------------------------------------------------------------------------


def test_the_other_backend_gets_no_claude_settings_file(monkeypatch, tmp_path):
    """A dispatch that drives the other backend never writes the file.

    The settings file is the claude CLI's own convention: a JSON file of
    environment overrides it reads at start-up. The other CLI has no such
    flag, and a command line that carries one is a command it refuses —
    so a dispatch that drives it must neither write the file nor put
    the flag on the command line.

    The file is not written either: it carries the routed provider's
    credentials and the guard hook's configuration, and a file no CLI
    will read is a secret written down for nothing.
    """
    calls = _recorded_runner(monkeypatch)
    tool = _tool(
        monkeypatch, cwd=tmp_path, settings=str(_settings_template(tmp_path))
    )

    written: List[Path] = []
    monkeypatch.setattr(
        coding_tool,
        "write_private_json",
        lambda path, payload: written.append(Path(path)),
    )

    tool._run_claude_interactive("p", harness=McodeHarness())

    argv = list(calls[0]["invocation"].argv)
    assert "--settings" not in argv, (
        f"the command line carries the claude-only settings flag: {argv!r}"
    )
    assert written == [], (
        f"the claude settings file was written for a dispatch that does "
        f"not read it: {[str(p) for p in written]}"
    )


def _settings_template(tmp_path: Path) -> Path:
    """A settings template on disk, the way the claude path is given one.

    Args:
        tmp_path: The directory the template is written into.

    Returns:
        The path of the template.
    """
    path = tmp_path / "subagent_settings.json"
    path.write_text(
        json.dumps({"env": {"ANTHROPIC_MODEL": "x"}, "hooks": {}}),
        encoding="utf-8",
    )
    return path



# ---------------------------------------------------------------------------
# 5. The Anthropic provider block stays on the claude path
# ---------------------------------------------------------------------------
#
# The routed provider's endpoint, credentials and model names travel to
# the child as environment variables named ``ANTHROPIC_*``.  The claude
# CLI reads them; the other CLI does not -- it reads its own
# configuration, and an ``ANTHROPIC_*`` variable left in its environment
# would point the run back at the provider this backend is meant to have
# left.
#
# So the block is delivered to the path that reads it and to no other.
# The three tests below pin both halves of that, and the second one
# also says what must survive the drop: the profile's own three
# variables.  The block goes; the profile environment stays.


#: The provider the dispatch is made to resolve.  A stand-in: the
#: answer these tests pin must not depend on which provider this
#: machine happens to have selected.
_PROBE_PROVIDER = SimpleNamespace(
    name="parity-probe-provider",
    base_url="http://parity-probe.invalid/anthropic",
    api_key="sk-parity-probe-not-a-real-key",
    models={
        "default": "parity-probe-model",
        "sonnet": "parity-probe-model",
        "haiku": "parity-probe-model",
        "opus": "parity-probe-model",
    },
)

#: The name of the probe profile.
_PROBE_PROFILE = "parity-probe"

#: The home the probe profile is given: a path under the system
#: temporary directory, the same string on every machine.
_PROBE_HOME = "/tmp/pdt-parity-probe-home"


def _routed_to_the_probe_provider(monkeypatch, tool):
    """Make the dispatch resolve the probe provider.

    CC Switch's current provider is the question the dispatch asks
    first, so answering it is what puts the Anthropic block into the
    environment the run is given.  The priority override is cleared:
    an operator who exports one means a different provider, and the
    answer these tests pin must not depend on the machine they run on.

    Args:
        monkeypatch: The fixture that puts the environment back.
        tool: The tool whose dispatch is being steered.

    Returns:
        The tool.
    """
    monkeypatch.delenv("PDT_PROVIDER_PRIORITY", raising=False)
    monkeypatch.setattr(
        ClaudeCodingTool,
        "_load_cc_switch_current_provider",
        staticmethod(lambda: _PROBE_PROVIDER),
    )
    # Inherit mode answers "the provider is whatever the environment
    # says" and stamps no block of its own.  The dispatch under test is
    # the one that resolves a provider.
    tool.inherit_providers = False
    return tool


def test_the_claude_path_still_carries_the_routed_provider(monkeypatch, tmp_path):
    """The claude path is handed the provider it was routed to.

    The block is delivered to the path that reads it, not to every
    path: dropping it everywhere would leave the claude CLI with no
    provider at all.
    """
    calls = _recorded_runner(monkeypatch)
    tool = _routed_to_the_probe_provider(
        monkeypatch, _tool(monkeypatch, cwd=tmp_path)
    )

    tool._run_claude_interactive("p", harness=ClaudeHarness())

    delta = dict(calls[0]["invocation"].env_delta)
    assert delta.get("ANTHROPIC_BASE_URL") == _PROBE_PROVIDER.base_url, (
        "the claude path is not carrying the routed provider's endpoint; "
        f"the delta carries {delta.get('ANTHROPIC_BASE_URL')!r}"
    )
    assert delta.get("ANTHROPIC_MODEL") == _PROBE_PROVIDER.models["default"], (
        "the claude path is not carrying the routed provider's model; the "
        f"delta carries {delta.get('ANTHROPIC_MODEL')!r}"
    )


def test_the_other_backend_is_given_no_anthropic_variable(monkeypatch, tmp_path):
    """The Anthropic block is not handed to a backend that cannot read it.

    The other backend's launcher reads three variables of its own and
    nothing else.  The profile's three variables have to survive the
    drop -- the block goes, the profile environment stays -- and the
    run's own identifiers have to be there too, so that this test says
    something even on a machine where the dispatch resolved no
    provider at all.
    """
    calls = _recorded_runner(monkeypatch)
    tool = _routed_to_the_probe_provider(
        monkeypatch, _tool(monkeypatch, cwd=tmp_path)
    )

    tool._run_claude_interactive(
        "p",
        harness=McodeHarness(
            ProfileBinding(name=_PROBE_PROFILE, home=_PROBE_HOME)
        ),
    )

    delta = dict(calls[0]["invocation"].env_delta)

    assert delta.get("PDT_SUBAGENT_UUID"), (
        "the run was given no identifier of its own, so this test would "
        "pass on a dispatch that built no environment at all"
    )

    leaked = sorted(key for key in delta if key.startswith("ANTHROPIC_"))
    assert not leaked, (
        f"the other backend is handed {leaked!r}; it reads its own "
        "configuration, and an Anthropic variable in its environment "
        "points the run back at the claude provider"
    )

    for key, want in (
        ("MCODE_PROFILE", _PROBE_PROFILE),
        ("HOME", _PROBE_HOME),
        ("MINIMAX_DATA_DIR", f"{_PROBE_HOME}/.minimax"),
    ):
        assert delta.get(key) == want, (
            f"the profile's {key} is {delta.get(key)!r}, expected {want!r}: "
            "the Anthropic block goes, the profile environment stays"
        )


def test_the_claude_settings_file_still_carries_the_provider(monkeypatch, tmp_path):
    """The settings file still carries the provider the run was routed to.

    The settings file is the channel that outranks the process
    environment, so it is where the provider's credentials have to be
    for the claude CLI to use them.
    """
    _recorded_runner(monkeypatch)
    tool = _routed_to_the_probe_provider(
        monkeypatch,
        _tool(
            monkeypatch,
            cwd=tmp_path,
            settings=str(_settings_template(tmp_path)),
        ),
    )

    written: List[Tuple[Path, Dict[str, Any]]] = []
    monkeypatch.setattr(
        coding_tool,
        "write_private_json",
        lambda path, payload: written.append((Path(path), payload)),
    )

    tool._run_claude_interactive("p", harness=ClaudeHarness())

    assert written, "no settings file was written for the claude path"
    _path, payload = written[0]
    assert payload["env"]["ANTHROPIC_BASE_URL"] == _PROBE_PROVIDER.base_url, (
        "the settings file does not carry the routed provider's endpoint; "
        f"it carries {payload['env'].get('ANTHROPIC_BASE_URL')!r}"
    )
    assert payload["env"]["ANTHROPIC_MODEL"] == _PROBE_PROVIDER.models["default"], (
        "the settings file does not carry the routed provider's model; it "
        f"carries {payload['env'].get('ANTHROPIC_MODEL')!r}"
    )


# ---------------------------------------------------------------------------
# 6. The settings file is the claude path's own channel
# ---------------------------------------------------------------------------
#
# The ``--settings`` file is the claude CLI's own convention: a JSON file
# of environment overrides the CLI reads at start-up, and the flag that
# names it is the only way to hand them over.  The other CLI has no such
# flag and refuses a command line that carries one, so a dispatch that
# drives it must neither write the file nor put the flag on its command
# line.
#
# Dropping the file is only half of the contract.  The file carries the
# write guard, the provider and the effort, and a run that quietly loses
# one of them is a run with one of its guardrails off.  So the other
# backend has to deliver the same three by channels of its own -- the
# plugin hook and the dispatch context it reads, the profile it is bound
# to, the ``--effort`` flag -- and a backend that has neither the file
# nor a channel is refused before a child is spawned.
#
# The case that matters is the one the existing test above cannot see: a
# dispatch that RESOLVED a provider.  With no provider there is nothing
# to pin, so nothing is synthesized and no file is written -- the file
# only ever appears on a call that has a provider to pin, which is the
# production shape of a dispatch.


def test_the_mcode_dispatch_writes_no_settings_file(monkeypatch, tmp_path):
    """A backend that cannot read a settings file writes none.

    The file is written and the flag is put on the command line
    together, and neither happens for a backend whose CLI refuses the
    flag: a command line with ``--settings`` on it is a command line
    the other CLI exits on, before it reads a single word of the
    prompt.
    """
    calls = _recorded_runner(monkeypatch)
    tool = _routed_to_the_probe_provider(
        monkeypatch, _tool(monkeypatch, cwd=tmp_path)
    )

    written: List[Path] = []
    monkeypatch.setattr(
        coding_tool,
        "write_private_json",
        lambda path, payload: written.append(Path(path)),
    )

    tool._run_claude_interactive("p", harness=McodeHarness())

    argv = list(calls[0]["invocation"].argv)
    assert "--settings" not in argv, (
        f"the mcode command line carries the claude-only settings flag: "
        f"{argv!r}"
    )
    assert written == [], (
        f"a settings file was written for a dispatch that cannot read it: "
        f"{[str(p) for p in written]}"
    )


def test_the_mcode_dispatch_still_delivers_the_guard_environment(
    monkeypatch, tmp_path
):
    """The write guard reaches the mcode run by the mcode's own channel.

    The settings file is where the claude path hands the guard over.
    The other backend has no such file, so the guard's environment --
    the project directory, the lock broker, the task's own identity --
    has to arrive by the other backend's channel instead.  This is the
    half of the contract a "no ``--settings``" fix can silently break,
    so it is pinned here and not left to the adapter's own tests.
    """
    from usage_registry import plan_usage_context

    calls = _recorded_runner(monkeypatch)
    tool = _routed_to_the_probe_provider(
        monkeypatch, _tool(monkeypatch, cwd=tmp_path)
    )

    with plan_usage_context(task_id="t1"):
        tool._run_claude_interactive("p", harness=McodeHarness())

    delta = dict(calls[0]["invocation"].env_delta)
    for key in (
        "PDT_PROJECT_DIR",
        "PDT_LOCK_BROKER",
        "PDT_LOCK_CLI",
        "PDT_LOCK_TASK_ID",
    ):
        assert delta.get(key), (
            f"the mcode run was given no {key}: the write guard reaches "
            "this backend through the dispatch context, and a run "
            "without it writes wherever it likes"
        )


def test_a_backend_with_no_settings_file_and_no_channel_is_refused(
    monkeypatch, tmp_path
):
    """A backend that cannot carry what the file carries is refused.

    The refusal is explicit and it names the capabilities that have no
    channel here, because a run that quietly loses the write guard (or
    the provider, or the effort) is a run that looks like it worked.
    It happens before the command line exists, so no child is spawned
    under a boundary nobody could keep.
    """
    calls = _recorded_runner(monkeypatch)
    tool = _routed_to_the_probe_provider(
        monkeypatch, _tool(monkeypatch, cwd=tmp_path)
    )

    class _BackendWithoutChannels:
        """A backend with neither a settings file nor a channel of its own."""

        name = "channel-less"

    with pytest.raises(HarnessConfigError) as caught:
        tool._run_claude_interactive("p", harness=_BackendWithoutChannels())

    message = str(caught.value)
    assert "capability_missing" in message, (
        f"the refusal does not say why it is a refusal: {message!r}"
    )
    for capability in ("write_guard", "provider", "effort"):
        assert capability in message, (
            f"the refusal does not name the {capability!r} capability: "
            f"{message!r}"
        )
    assert not calls, (
        "the refusal came after the run had started: "
        f"{len(calls)} run(s) were recorded"
    )
