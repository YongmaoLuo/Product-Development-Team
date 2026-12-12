#!/usr/bin/env python3
"""The decision-change marker gate: a protected change carries its decision.

Why this file exists
--------------------
``backend/tests/golden/`` holds the snapshots of what the user actually
sees, and ``backend/plan_visibility.py`` is the one place that decides
which plans are visible at all.  A change to either of them changes what
the product *says*, so the material asks such a change to carry

    decision-change: <id>

where ``<id>`` names the decision the change answers.  The point of the
marker is that a reader of the history can tell which decision moved,
without reconstructing it from the diff.

Nothing enforced that, so the requirement was a sentence in a document
rather than a rule: an unmarked change to a golden could land and CI
would be green.  This script is the rule.

What this gate decides
----------------------
1. **Which paths are protected.**  Every file under
   ``backend/tests/golden/``, and ``backend/plan_visibility.py`` itself.
2. **Which of those paths actually changed.**  A file that did not exist
   in the base and exists in the head is a *pure addition* and needs no
   marker — without that exemption the commit that creates the first
   golden would lock itself out, and the rule would be unusable for the
   very case it was written for.  A file that existed and was modified or
   deleted needs the marker.
3. **Whether the marker is there.**  It is looked for in every commit
   message of ``base..head`` and, optionally, in a file carrying the pull
   request's body.  Either source satisfies it.

The exit code is ``0`` when the gate is satisfied and ``1`` when it is
not; every offending path is printed on stderr, one per line, so a CI log
says which path it refused without the reader opening the diff.

What this gate cannot decide
-----------------------------
Whether the id names a decision that exists, and whether the change
answers it.  The gate reads a marker and a diff; it cannot tell that the
marker is the *right* one.  That is a review job.

How it is run
-------------
::

    scripts/check_decision_change_marker.py --base <sha> --head <sha>

``--base`` is the ref the change is compared against and ``--head`` is
the ref it is measured at.  ``--body-file`` names a file carrying the
pull request's body, and ``--root`` names the repository to inspect; it
defaults to the working directory when that is inside a git repository,
and to the repository this script lives in otherwise.
"""

from __future__ import annotations

import argparse
import re
import subprocess
import sys
from pathlib import Path
from typing import Sequence

#: A directory whose every file is protected: the goldens are the
#: snapshots of the user-visible surface.
PROTECTED_DIRECTORIES = ("backend/tests/golden/",)

#: A file that is protected on its own: the single control point that
#: decides which plans are visible.
PROTECTED_FILES = ("backend/plan_visibility.py",)

#: The marker, as it is written: the keyword, a colon, and a non-empty
#: id.  The id has to be on the same line as the colon — a bare
#: ``decision-change:`` followed by prose is not a marker, and reading
#: the prose as the id would make the gate vacuous for the very shape it
#: exists to catch.
MARKER_RE = re.compile(r"(?<![-\w])decision-change:[ \t]*(\S+)")

#: What the refusal says, per path.
REFUSAL = "{path} changed without 'decision-change: <id>'"


class GateError(RuntimeError):
    """The gate could not read what it needed in order to decide."""


def _git(repo: Path, *args: str) -> str:
    """Run git inside ``repo`` and return stdout; raise on failure."""
    result = subprocess.run(
        ["git", *args],
        cwd=str(repo),
        check=False,
        capture_output=True,
        text=True,
    )
    if result.returncode != 0:
        detail = result.stderr.strip() or result.stdout.strip()
        raise GateError(f"git {' '.join(args)} failed: {detail}")
    return result.stdout


def is_protected(path: str) -> bool:
    """Whether ``path`` is one of the protected paths."""
    relative = path.replace("\\", "/")
    if relative.startswith("./"):
        relative = relative[2:]
    if relative in PROTECTED_FILES:
        return True
    return any(relative.startswith(prefix) for prefix in PROTECTED_DIRECTORIES)


def _exists_at(repo: Path, ref: str, path: str) -> bool:
    """Whether ``path`` existed in ``ref``."""
    result = subprocess.run(
        ["git", "cat-file", "-e", f"{ref}:{path}"],
        cwd=str(repo),
        check=False,
        capture_output=True,
        text=True,
    )
    return result.returncode == 0


def changed_paths(base: str, head: str, repo: Path) -> list[str]:
    """Every path that differs between ``base`` and ``head``.

    Renames are not detected: with ``--no-renames`` a rename shows up as
    the old path being removed and the new path being added, and both
    then answer the question this gate asks — did a path that existed
    stop existing, or did a path that did not exist start existing?
    """
    output = _git(repo, "diff", "--name-only", "--no-renames", base, head)
    return [line for line in output.splitlines() if line.strip()]


def protected_changes(base: str, head: str, repo: Path) -> list[str]:
    """The protected paths that existed in ``base`` and changed.

    A protected path that did *not* exist in ``base`` is a pure addition
    and is left out: it has no appearance to change, so it owes no
    marker.
    """
    return [
        path
        for path in changed_paths(base, head, repo)
        if is_protected(path) and _exists_at(repo, base, path)
    ]


def commit_messages(base: str, head: str, repo: Path) -> list[str]:
    """The message of every commit in ``base..head``.

    ``-z`` separates the commits with NULs, so a message that contains a
    blank line cannot swallow the next commit's message.
    """
    output = _git(repo, "log", "-z", "--format=%B", f"{base}..{head}")
    return [message.strip() for message in output.split("\x00") if message.strip()]


def has_marker(sources: Sequence[str]) -> bool:
    """Whether any of ``sources`` carries the marker."""
    return any(MARKER_RE.search(source) for source in sources)


def _read_text(path: Path) -> str:
    """The file's text."""
    try:
        return path.read_text(encoding="utf-8", errors="replace")
    except OSError as error:
        raise GateError(f"cannot read {path}: {error}") from error


def _default_root() -> Path:
    """The repository to inspect when ``--root`` is not given.

    The working directory wins when it is inside a git repository: this
    is a git tool, and a tool that silently inspects some other
    repository than the one the caller is standing in answers a question
    nobody asked.  Failing that, the repository this script lives in —
    the only one it can be sure about.
    """
    cwd = Path.cwd()
    if (cwd / ".git").exists():
        return cwd
    return Path(__file__).resolve().parents[1]


def main(argv: Sequence[str] | None = None) -> int:
    """Decide whether the protected change carries the marker.

    Returns ``0`` when the gate is satisfied and ``1`` when it is not.
    """
    parser = argparse.ArgumentParser(
        description=(
            "Fail when a change to a golden or to plan_visibility carries "
            "no 'decision-change: <id>' marker."
        ),
    )
    parser.add_argument(
        "--base",
        required=True,
        help="the ref the change is compared against",
    )
    parser.add_argument(
        "--head",
        default="HEAD",
        help="the ref the change is measured at",
    )
    parser.add_argument(
        "--body-file",
        default=None,
        help="a file carrying the pull request body, read for the marker",
    )
    parser.add_argument(
        "--root",
        default=None,
        help="the repository to inspect",
    )
    args = parser.parse_args(argv)
    repo = Path(args.root).resolve() if args.root else _default_root().resolve()

    try:
        protected = protected_changes(args.base, args.head, repo)
        if not protected:
            print("DECISION-CHANGE GATE: PASS — 未触及受保护路径")
            return 0

        sources = commit_messages(args.base, args.head, repo)
        if args.body_file:
            sources.append(_read_text(Path(args.body_file)))
        if not has_marker(sources):
            for path in protected:
                print(REFUSAL.format(path=path), file=sys.stderr)
            return 1
    except GateError as error:
        print(f"DECISION-CHANGE GATE: FAIL — {error}", file=sys.stderr)
        return 1

    print("DECISION-CHANGE GATE: PASS — 受保护改动已带 decision-change 标记")
    return 0


if __name__ == "__main__":
    sys.exit(main())
