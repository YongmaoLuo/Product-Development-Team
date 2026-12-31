"""The runtime kill-event log must not be tracked by the repository.

Why this gate exists
--------------------
``service_manager`` records one kill request per line into the plan's own
log directory (``<plan_dir>/logs/``).  An older layout put that directory
under ``tmp/``, and a test run wrote one into ``backend/tmp/`` — and the
file was tracked from then on.  Two things follow from that, and both are
defects:

* **it publishes runtime data.**  Process ids, ports and stack hints of a
  run that is long over are not source, and every ``git add -A`` would
  have shipped whatever the last run left in it.
* **it keeps the checkout dirty.**  A tracked file that a running service
  appends to is a modified tracked file, and a modified tracked file is
  exactly what makes ``git-cow`` refuse the checkout — so the
  copy-on-write verification worktree could never be taken, and every
  plan paid for a full checkout instead.

The file stays on disk; only the index entry goes.  The gate below is the
refusal that keeps it out, and the same shape as the one that keeps the
strict-lane measurement record out.
"""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path

# This file lives at ``backend/tests/static_gates/``, so the repository
# root is three parents up.
_REPO_ROOT = Path(__file__).resolve().parents[3]

#: The runtime log, as it was tracked.
_KILL_EVENT_LOG = "backend/tmp/service_kill_events.jsonl"


def _git_lines(*args: str) -> list[str]:
    """Return the lines ``git`` printed for ``args``."""
    result = subprocess.run(
        ["git", "-C", str(_REPO_ROOT), *args],
        check=True,
        capture_output=True,
        text=True,
    )
    return [line.strip() for line in result.stdout.splitlines() if line.strip()]


def test_the_kill_event_log_is_not_staged() -> None:
    """The log must not be in the index, which is the last free refusal."""
    staged = _git_lines("ls-files", "--", _KILL_EVENT_LOG)
    assert not staged, (
        f"{_KILL_EVENT_LOG} is staged for commit. It is runtime data — "
        "process ids, ports and stack hints of a run that is long over — and "
        "a tracked file that a running service appends to keeps the whole "
        "checkout dirty, which is what stops the copy-on-write verification "
        f"worktree from being taken. Unstage it (`git rm --cached "
        f"{_KILL_EVENT_LOG}`); it stays on disk, ignored."
    )


def test_the_kill_event_log_is_not_tracked() -> None:
    """The log must not be at HEAD, which is where publication happens.

    ``git ls-tree -r HEAD`` rather than a filesystem walk: the question is
    what the repository publishes, and a file that is on disk but untracked
    is not published.  That is also why the file's absence from the working
    tree is not required for this to pass — the log stays available to the
    service that writes it, which owns it.
    """
    tracked = set(_git_lines("ls-tree", "-r", "HEAD", "--name-only"))
    assert _KILL_EVENT_LOG not in tracked, (
        f"{_KILL_EVENT_LOG} is tracked at HEAD, so every fetch publishes a "
        "runtime log — and the checkout it sits in is permanently dirty. "
        "Take it out of the index and out of the commit: `git rm --cached "
        f"{_KILL_EVENT_LOG}` and commit that."
    )


def test_the_kill_event_log_is_ignored() -> None:
    """Ignoring it is what keeps it from coming back.

    Untracked is one ``git add -A`` away from tracked again.  The ignore
    rule is the part that holds: a file that is ignored stays out of the
    index whatever a developer stages.
    """
    result = subprocess.run(
        ["git", "-C", str(_REPO_ROOT), "check-ignore", "-q", _KILL_EVENT_LOG],
        capture_output=True,
    )
    assert result.returncode == 0, (
        f"{_KILL_EVENT_LOG} is not ignored, so the next `git add -A` puts a "
        "runtime log back into the index — and into the checkout that has "
        "to stay clean for the copy-on-write worktree to be taken."
    )
