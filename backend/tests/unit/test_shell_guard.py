"""The shared shell guard — one implementation, wired into every agent
surface that can run Bash.

What is pinned here
-------------------

1. **The refusal itself.**  ``pkill`` and ``killall`` select processes by
   pattern or by name, so they signal every process that matches.  The
   guard exits 2 (Claude Code's "block this tool call") when the command
   contains one of them, and exits 0 otherwise.  The four commands that
   used to be refused by the verification sub-agent's inline block are
   still refused; the commands that were allowed are still allowed.

2. **One implementation.**  The execution sub-agent, the verification
   sub-agent, the coding tool and the user-level ``~/.claude/settings.json``
   all point at the same script.  A second copy of the rule would be a
   second answer to "is this command safe", and the two would drift.

3. **The path is absolute, and it exists from anywhere.**  This is the
   part the 2027-01-02 accident turned on: the execution sub-agent runs
   with the task's private workspace as its working directory, so a
   relative hook path resolved against it names a file that is not there.
   The hook then died with exit 127, which Claude Code reports as a
   *non-blocking* error — so the guard was not merely ineffective, it
   was invisible.

The surfaces are reached through their production entry points — the
settings file the verification sub-agent actually writes, the settings
file the coding tool actually hands to the CLI — not through the
constants that feed them.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path
from typing import Any, Dict, List, Optional

import pytest

_BACKEND_DIR = Path(__file__).resolve().parent.parent.parent
if str(_BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(_BACKEND_DIR))

import shell_guard  # noqa: E402

#: The one implementation of the refusal.
GUARD_SCRIPT = _BACKEND_DIR / "coding_tool_hooks" / "shell_guard.py"


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _run_guard(command: str, cwd: Optional[Path] = None) -> subprocess.CompletedProcess:
    """Run the shared guard the way Claude Code runs a hook.

    The hook reads the tool payload from stdin as JSON and exits 2 to
    block or 0 to allow.  The command is the one the settings files
    carry, so this exercises the wiring and the script together.
    """
    payload = json.dumps({"tool_input": {"command": command}})
    return subprocess.run(
        shell_guard.guard_command(),
        shell=True,
        input=payload,
        capture_output=True,
        text=True,
        timeout=30,
        cwd=str(cwd) if cwd is not None else None,
    )


def _bash_guard_commands(hooks: Dict[str, Any]) -> List[str]:
    """The commands of every ``PreToolUse`` entry that matches Bash."""
    return [
        hook["command"]
        for entry in hooks.get("PreToolUse", [])
        if entry.get("matcher") == "Bash"
        for hook in entry.get("hooks", [])
        if hook.get("command")
    ]


# ---------------------------------------------------------------------------
# The refusal
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "command",
    [
        "pkill foo",
        'pkill -f "x"',
        # The shape of the 2027-01-02 accident: `pkill` takes several
        # patterns, so a trailing `-f` is a second PATTERN, and the
        # pattern "-f" matches every command line that contains "-f".
        'pkill -f "x" -f',
        "killall foo",
        "killall -9 python3",
    ],
)
def test_pkill_and_killall_are_blocked(command: str) -> None:
    """``pkill`` / ``killall`` select by pattern or name → exit 2."""
    assert _run_guard(command).returncode == 2, command


@pytest.mark.parametrize(
    "command",
    [
        "kill -TERM 1234",
        "kill 1234",
        "lsof -ti tcp:18093 | xargs -r kill",
        "echo hi",
        "pgrep -f run_round.sh",
    ],
)
def test_everything_else_is_allowed(command: str) -> None:
    """A precise PID kill, and ordinary commands → exit 0."""
    assert _run_guard(command).returncode == 0, command


def test_a_command_that_merely_mentions_pkill_is_still_blocked() -> None:
    """The rule is a word match, not a parser — and it always was.

    The verification sub-agent's inline block matched
    ``\\bpkill\\b|\\bkillall\\b`` against the whole command, so
    ``grep -r pkill .`` was refused there too.  The shared guard keeps
    that behaviour: it over-refuses a command that merely *mentions*
    ``pkill``, and it under-refuses nothing.  A future reader who wants
    the false positive gone has to change the rule in ONE place — the
    shared script — and not one surface at a time.
    """
    assert _run_guard("grep -r pkill .").returncode == 2


def test_the_refusal_says_why_and_what_to_do_instead() -> None:
    """The reason names the hazard and the sanctioned alternative."""
    result = _run_guard('pkill -f "x" -f')
    assert result.returncode == 2
    stderr = result.stderr
    assert stderr.strip(), "a refusal with no reason is a refusal nobody can act on"
    assert "pkill" in stderr and "killall" in stderr, stderr
    # The trailing-flag shape has to be named: it is the one that made
    # the command hit every process on the host.
    assert "-f" in stderr, stderr
    # The alternative has to be named too, or the agent only learns what
    # it may not do.
    assert "kill <pid>" in stderr, stderr


@pytest.mark.parametrize(
    "payload",
    [
        "",
        "not json at all",
        "[]",
        '{"tool_input": {}}',
        '{"tool_input": {"command": 42}}',
        '{"tool_input": "not an object"}',
    ],
)
def test_an_unreadable_payload_is_allowed(payload: str) -> None:
    """A payload the guard cannot read must not fail the tool call.

    A hook that raises is a hook Claude Code reports as a non-blocking
    error — the call goes through anyway, with a traceback on stderr.
    """
    result = subprocess.run(
        shell_guard.guard_command(),
        shell=True,
        input=payload,
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert result.returncode == 0, (payload, result.returncode, result.stderr)
    assert "Traceback" not in result.stderr, result.stderr


# ---------------------------------------------------------------------------
# One implementation
# ---------------------------------------------------------------------------


def test_the_guard_script_is_a_file_that_exists() -> None:
    """The command must name a script that is really there."""
    assert shell_guard.guard_script_path().is_absolute()
    assert shell_guard.guard_script_path() == GUARD_SCRIPT
    assert GUARD_SCRIPT.is_file(), GUARD_SCRIPT


def test_the_guard_command_carries_the_absolute_script_path() -> None:
    """The command names the script by absolute path."""
    command = shell_guard.guard_command()
    assert str(GUARD_SCRIPT) in command, command


def test_the_guard_uses_only_the_standard_library() -> None:
    """The script runs under whatever ``python3`` the host has.

    It is installed outside this repository (in the user's own
    ``~/.claude/hooks``) and invoked by a Claude Code session that knows
    nothing about this project's virtualenv, so a third-party import
    would make it fail exactly where it is needed most.
    """
    source = GUARD_SCRIPT.read_text(encoding="utf-8")
    imported = {
        line.split()[1].split(".")[0]
        for line in source.splitlines()
        if line.startswith("import ") and len(line.split()) > 1
    }
    imported |= {
        line.split()[1].split(".")[0]
        for line in source.splitlines()
        if line.startswith("from ") and len(line.split()) > 1
    }
    allowed = {"json", "re", "sys"}
    assert imported <= allowed, imported - allowed


def test_the_guard_still_works_from_a_stranger_directory(
    tmp_path: Path,
) -> None:
    """The guard blocks from a working directory that is not the repository.

    The execution sub-agent runs with the task's private workspace as
    its working directory.  A relative path would resolve there and
    name nothing; the command is absolute, so it does not matter.
    """
    stranger = tmp_path / "plans" / "some-plan" / ".pdt" / "task_ws" / "task-1"
    stranger.mkdir(parents=True)
    result = _run_guard('pkill -f "x" -f', cwd=stranger)
    assert result.returncode == 2, result.stderr
    assert result.stderr.strip(), "the refusal lost its reason away from the repo"


# ---------------------------------------------------------------------------
# The verification sub-agent — the settings file it actually writes
# ---------------------------------------------------------------------------


def _built_verification_settings() -> Dict[str, Any]:
    """Read back the settings.json the verification sub-agent writes."""
    from verification_subagent import SettingsJsonBuilder

    builder = SettingsJsonBuilder(vp_id="VP-001", plan_id="shell-guard")
    path = builder.build()
    try:
        return json.loads(Path(path).read_text(encoding="utf-8"))
    finally:
        builder.cleanup()


def test_the_verification_sub_agent_blocks_pkill_through_the_shared_guard() -> None:
    """The built settings.json carries the shared guard, and it blocks."""
    settings = _built_verification_settings()
    commands = _bash_guard_commands(settings["hooks"])
    assert commands, "the built settings.json carries no Bash hook at all"

    blockers = [
        command
        for command in commands
        if _run_hook_command(command, 'pkill -f "x"') == 2
    ]
    assert blockers, (
        "no Bash hook in the built settings.json refuses `pkill` — the "
        "process-safety guard is not wired in"
    )
    # And it is the SHARED guard, not a second copy of the rule.
    assert any(str(GUARD_SCRIPT) in command for command in blockers), blockers


def _run_hook_command(command: str, sample: str) -> int:
    """Run a hook command from a settings file the way Claude Code does."""
    payload = json.dumps({"tool_input": {"command": sample}})
    completed = subprocess.run(
        command,
        shell=True,
        input=payload,
        capture_output=True,
        text=True,
        timeout=30,
    )
    return completed.returncode


# ---------------------------------------------------------------------------
# The coding tool — the settings file it actually hands to the CLI
# ---------------------------------------------------------------------------


def _written_settings_file(mock_popen) -> Path:
    """The settings file the coding tool wrote for this call."""
    call_args, _ = mock_popen.call_args
    cmd = call_args[0]
    flag_idx = cmd.index("--settings")
    return Path(cmd[flag_idx + 1])


def _coding_tool_settings(tmp_path: Path) -> Dict[str, Any]:
    """Drive the coding tool once and read the settings file it wrote."""
    from unittest.mock import MagicMock, patch

    from coding_tool import ClaudeCodingTool
    from subagent_config import SubagentConfig

    cfg = SubagentConfig(
        provider_name="vendor-a-pro",
        base_url="https://api.vendor-a.example/anthropic",
        api_key="sk-cp-test-key-shell-guard",
        auth_token="sk-cp-test-token-shell-guard",
        hook_scripts=[
            Path("/abs/pre_tool_use_shell_guard.sh"),
            Path("/abs/post_tool_use_shell_guard.sh"),
        ],
    )
    settings_path = cfg.write_tmp_settings()
    try:
        mock_proc = MagicMock()
        mock_proc.stdin = MagicMock()
        mock_proc.stdout = iter(
            [
                json.dumps(
                    {
                        "type": "system",
                        "subtype": "init",
                        "session_id": "0" * 32,
                    }
                )
                + "\n",
                json.dumps({"type": "result", "result": "ok", "is_error": False})
                + "\n",
            ]
        )
        mock_proc.stderr.read.return_value = ""
        mock_proc.wait.return_value = 0
        mock_proc.poll.return_value = 0

        tool = ClaudeCodingTool(
            api_key=cfg.api_key,
            base_url=cfg.base_url,
            auth_token=cfg.auth_token,
            provider_priority=["__no_such_provider__"],
            settings=settings_path,
            cwd=str(tmp_path),
        )
        with patch("coding_tool.subprocess.Popen", return_value=mock_proc) as mock_popen:
            tool.query("test prompt")
            return json.loads(
                _written_settings_file(mock_popen).read_text(encoding="utf-8")
            )
    finally:
        if settings_path.exists():
            try:
                settings_path.unlink()
            except OSError:
                pass


def test_the_coding_tool_writes_a_bash_guard_into_its_settings(
    tmp_path: Path,
) -> None:
    """The coding tool's own settings file carries the Bash guard.

    The interactive sessions (planner, refiner, the generators) write
    their own payload, so they had no Bash guard of their own — only
    the Edit|Write one.
    """
    settings = _coding_tool_settings(tmp_path)
    commands = _bash_guard_commands(settings.get("hooks", {}))
    assert commands, (
        "the coding tool's settings file carries no Bash hook: "
        f"{settings.get('hooks')!r}"
    )
    assert any(str(GUARD_SCRIPT) in command for command in commands), commands

    blockers = [
        command for command in commands if _run_hook_command(command, "killall x") == 2
    ]
    assert blockers, "the coding tool's Bash hook does not refuse `killall`"


# ---------------------------------------------------------------------------
# The installed copy — machine state, not repository state
# ---------------------------------------------------------------------------


def _real_home() -> Optional[Path]:
    """The home directory this run was launched with.

    ``install_hermetic_env()`` points ``$HOME`` at a scratch directory,
    so ``Path.home()`` names that scratch directory and not the
    operator's.  The launch-time home is kept in ``PDT_TEST_REAL_HOME``.
    """
    value = os.environ.get("PDT_TEST_REAL_HOME")
    if not value:
        return None
    return Path(value)


def _installed_guard() -> Optional[Path]:
    """The guard copy installed for the sessions outside this repository."""
    home = _real_home()
    if home is None:
        return None
    candidate = home / ".claude" / "hooks" / "shell_guard.py"
    return candidate if candidate.is_file() else None


def test_the_installed_guard_is_the_same_file_as_the_repository_one() -> None:
    """The installed copy must not drift from the repository's script.

    The user-level ``~/.claude/settings.json`` points at an installed
    copy, because a session that runs outside this repository cannot
    depend on a worktree staying alive.  A copy is a second file, so it
    can drift: the repository's guard changes, the installed one does
    not, and the machine keeps running the old rule.

    Skipped when the copy is not installed — a fresh clone, a CI
    runner, a machine where the operator has not installed it.
    """
    installed = _installed_guard()
    if installed is None:
        pytest.skip("the guard is not installed outside this repository")
    assert installed.read_bytes() == GUARD_SCRIPT.read_bytes(), (
        "the installed guard copy differs from the repository's script — "
        "refresh it by copying backend/coding_tool_hooks/shell_guard.py "
        "over it"
    )


def test_the_user_settings_carry_the_guard() -> None:
    """The user-level settings.json has the Bash guard wired in.

    The sessions that run outside this repository — the ones a human
    drives, and the ones an operator's tooling drives — read
    ``~/.claude/settings.json``.  A guard that is only in the backend's
    own settings files does not reach them.
    """
    home = _real_home()
    if home is None:
        pytest.skip("the launch-time home directory is unknown")
    settings = home / ".claude" / "settings.json"
    if not settings.is_file():
        pytest.skip("no user-level Claude Code settings on this machine")
    payload = json.loads(settings.read_text(encoding="utf-8"))
    commands = _bash_guard_commands(payload.get("hooks", {}))
    assert any("shell_guard.py" in command for command in commands), commands
