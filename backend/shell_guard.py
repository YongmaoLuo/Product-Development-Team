"""Where the shared shell guard lives, and how a hook invokes it.

One guard, one implementation
-----------------------------
``backend/coding_tool_hooks/shell_guard.py`` holds the only copy of the
``pkill`` / ``killall`` refusal. This module holds the two things every
caller needs and nobody should re-derive: **where** that script is, and
**what command** runs it.

The path is absolute, and it is resolved from this file's own directory
rather than from the working directory. That is the whole point of the
module: the execution sub-agent runs with the task's private workspace
as its working directory, so a relative hook path resolved against the
working directory names a file that does not exist there — the hook dies
with exit 127 and the guard silently does nothing.

Why the command carries the interpreter
---------------------------------------
``sys.executable`` rather than a bare ``python3``: the hook must run
under the same interpreter as the process that wrote the settings file,
and both halves go through :func:`shlex.quote` — a checkout path with a
space in it would otherwise split into two arguments.

Callers
-------
* the **execution sub-agent** (``backend/agent.py``) — the surface that
  had no guard at all;
* the **verification sub-agent**
  (``backend/verification_subagent.py``) — which already had one, as an
  inline ``python3 -c`` expression;
* the **coding tool** (``backend/coding_tool.py``) — whose interactive
  sessions (planner, refiner, the generators) carry an ``Edit|Write``
  guard but no ``Bash`` guard;
* the **user-level** ``~/.claude/settings.json`` — the sessions that run
  outside this repository altogether. That one cannot use this module
  (it is not a Python caller), so it points at an installed copy of the
  same script; see the report for how the copy is kept identical.
"""

from __future__ import annotations

import shlex
import sys
from pathlib import Path
from typing import Any, Dict, Optional

#: The one implementation of the ``pkill`` / ``killall`` refusal.
#:
#: Resolved from THIS file's own directory, so the command keeps pointing
#: at the right script no matter which checkout (or worktree) the
#: backend runs from, and no matter what the child's working directory
#: is.
GUARD_SCRIPT = Path(__file__).resolve().parent / "coding_tool_hooks" / "shell_guard.py"


def guard_script_path() -> Path:
    """The absolute path of the shared guard script."""
    return GUARD_SCRIPT


def guard_command(script: Optional[Path] = None) -> str:
    """Return the command that runs the shared guard.

    Args:
        script: the guard script to run; defaults to :data:`GUARD_SCRIPT`.

    Returns:
        A shell command that reads the hook payload from stdin and exits
        2 (block) or 0 (allow).
    """
    path = Path(script) if script is not None else GUARD_SCRIPT
    interpreter = sys.executable or "python3"
    return f"{shlex.quote(interpreter)} {shlex.quote(str(path))}"


def guard_hook_entry(script: Optional[Path] = None) -> Dict[str, Any]:
    """Return the canonical ``PreToolUse`` hook entry for the guard.

    The entry matches **Bash** only. A ``PreToolUse`` hook that matched
    every tool would be handed ``tool_input`` payloads that carry no
    ``command`` at all (``Edit`` carries ``file_path``, ``WebFetch``
    carries ``url``), so it would have to decide about payloads it does
    not understand.
    """
    return {
        "matcher": "Bash",
        "hooks": [
            {
                "type": "command",
                "command": guard_command(script),
            }
        ],
    }


def install_into(settings_data: Dict[str, Any]) -> bool:
    """Make sure a settings payload carries the Bash guard.

    The payload is a Claude Code ``settings.json`` object. The guard is
    added to ``hooks.PreToolUse`` as an entry whose matcher is ``Bash``.

    A payload that already carries the guard is left alone: the
    execution sub-agent's settings file is written by
    :class:`~subagent_config.SubagentConfig` and then read back and
    completed by the coding tool, so the two would otherwise add the
    same command twice.

    Returns:
        ``True`` when the entry was added, ``False`` when it was already
        there.
    """
    hooks = settings_data.setdefault("hooks", {})
    pre_tool_use = hooks.setdefault("PreToolUse", [])
    command = guard_command()
    for entry in pre_tool_use:
        if entry.get("matcher") != "Bash":
            continue
        for hook in entry.get("hooks", []):
            if hook.get("command") == command:
                return False
    pre_tool_use.append(guard_hook_entry())
    return True
