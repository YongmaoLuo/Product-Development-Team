#!/usr/bin/env python3
"""Shared shell guard — refuse ``pkill`` / ``killall``.

One implementation, wired into every agent surface that can run Bash:
the execution sub-agent, the verification sub-agent, the coding tool's
interactive sessions, and the user-level ``~/.claude/settings.json``.

Why the guard exists
--------------------
``pkill`` and ``killall`` select processes **by pattern or by name**. They
do not ask who started the process, and they do not ask whether the
process belongs to the caller. Every matching process on the host gets
the signal.

The shape that bites hardest is a trailing flag after the pattern.
``pkill`` takes several patterns, so

    pkill -f "run_round.sh" -f

reads the second ``-f`` as **a second pattern**, and the pattern ``-f``
matches every command line on the host that contains the two characters
``-f`` — browser helpers, media tools, CLI workers. The 2027-01-02 shape
of this accident is exactly that: a command that meant "stop this one
renderer" and signalled every process whose argv contained ``-f``.

The sanctioned way to stop a process is to name it:

    kill <pid>

with the PID discovered first (``pgrep -f``, ``lsof -ti tcp:<port>``),
because a PID names one process and a pattern names a class of them.

What this script does
---------------------
Reads the hook payload from stdin as JSON, takes ``tool_input.command``
(a missing field is the empty string), and:

* **exit 2** with a readable reason on stderr when the command contains
  ``pkill`` or ``killall`` — exit 2 is how a Claude Code ``PreToolUse``
  hook blocks a tool call;
* **exit 0** otherwise.

The match is the same one the verification sub-agent's inline block used
(``\\bpkill\\b|\\bkillall\\b``), so nothing that used to be refused is
allowed now.

Deliberate differences from that inline block, both in the safe
direction:

* A payload that cannot be parsed — not JSON, not an object, no
  ``tool_input``, a ``command`` that is not a string — is treated as an
  empty command and **allowed** (exit 0). The inline block raised on
  those inputs and exited 1, which a hook treats as a non-blocking
  error: the call went through anyway, with a traceback on stderr. A
  guard that cannot tell must not fail the call it observes.
* The payload is **not** echoed back on stdout. The inline block did not
  echo it either, and a ``PreToolUse`` hook that writes nothing leaves
  the tool call untouched.
"""

import json
import re
import sys

#: The pattern that decides. Deliberately the same expression the
#: verification sub-agent's inline block used, so no command that used to
#: be refused is allowed now — including a bare ``pkill``, ``pkill -f``,
#: and ``killall``.
BLOCK_PATTERN = re.compile(r"\bpkill\b|\bkillall\b")

#: The reason written to stderr when a command is refused. Claude Code
#: shows stderr of a blocking hook to the agent, so this is the message
#: the agent gets instead of running the command — it has to say what to
#: do instead, not only what was refused.
REFUSAL_MESSAGE = (
    "[pdt] refusing this Bash call: `pkill` and `killall` select "
    "processes by pattern or by name, so they signal EVERY process that "
    "matches, not only the one you meant. On this host a command of the "
    "shape `pkill -f \"<pattern>\" -f` reads the trailing `-f` as a "
    "second pattern, and the pattern `-f` matches every command line "
    "containing \"-f\" — that is the 2027-01-02 shape of the incident "
    "this guard exists for. To stop a process, name it: discover the PID "
    "first (`pgrep -f`, `lsof -ti tcp:<port>`) and then `kill <pid>`."
)


def command_of(payload: bytes) -> str:
    """Return the shell command carried by a hook payload.

    The payload is what Claude Code writes to the hook's stdin. Anything
    that cannot be read as a payload yields the empty string, which no
    pattern matches — the guard then allows the call instead of failing
    it.
    """
    try:
        data = json.loads(payload.decode("utf-8"))
    except (UnicodeDecodeError, ValueError):
        return ""
    if not isinstance(data, dict):
        return ""
    tool_input = data.get("tool_input")
    if not isinstance(tool_input, dict):
        return ""
    command = tool_input.get("command")
    if not isinstance(command, str):
        return ""
    return command


def main() -> int:
    """Run the guard once.

    Returns:
        ``0`` to allow the tool call, ``2`` to block it.
    """
    try:
        payload = sys.stdin.buffer.read()
    except (OSError, ValueError):
        payload = b""

    command = command_of(payload)
    if not BLOCK_PATTERN.search(command):
        return 0

    sys.stderr.write(REFUSAL_MESSAGE + "\n")
    return 2


if __name__ == "__main__":
    sys.exit(main())
