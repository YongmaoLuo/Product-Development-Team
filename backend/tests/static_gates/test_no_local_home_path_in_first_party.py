"""No first-party source file may carry a local-machine home path.

Why this gate exists
--------------------
The project rule (see ``CLAUDE.md``, "Code must not carry information
unrelated to this project") forbids absolute home-directory paths that
identify a specific developer or machine. The rule was originally
meant to be enforced by review. It was not.

The first export from the private development repo carried ~340
references to unrelated private checkouts into ``backend/`` — in
comments, docstrings, test names, and one hard-coded list in
``backend/prd_generator.py`` that switched scan behaviour on three
private directory names. None of it was a credential, so no secret
scanner would have caught it; all of it was visible to anyone who
read the source.

A review-time check is too late by the time the commit lands, and
``grep -rE "/(Users|home)/[A-Za-z0-9._-]+"`` is the kind of one-liner
that drifts: someone "fixes" it with a narrower regex, an exclusion
list grows to silence it, and the gate stops catching anything.
This file pins both the shape and the exemption set so that the
check is identical on every machine that runs the suite.

The rule
--------
Every match of ``/Users/<segment>/...`` or ``/home/<segment>/...``
(plus the Windows drive-letter form ``/C:/Users/<segment>/...``)
whose ``<segment>`` is *not* in ``PLACEHOLDER_SEGMENTS`` is a
violation. Placeholders are documented rather than guessed: any
segment that *names* a person — yours, a teammate's, a project
maintainer's — is forbidden. ``me``, ``user``, ``example`` and friends
are placeholders because that is how every docstring and example in
this codebase already refers to such paths.

Why a *gate* and not just the rule
----------------------------------
A regex is cheap; what is not cheap is keeping the allowlist honest
and keeping the scan target honest. ``test_scan_is_non_empty`` is
the second half: a gate whose target has drifted away (the
excluded-dir set accidentally swallowed every scanned file, the
repository was reorganised so the scan root no longer exists)
silently passes. That is how the original defect shipped — the
paths were there, the check was not running, and the export passed.

Why this file must not import pytest
-------------------------------------
``scripts/scan_commit_range.sh`` runs
``commit_range_scan.py`` under a **bare** interpreter -- the venv if the
clone has one, the system ``python3`` if it does not, and a fresh clone
usually does not. That scanner imports :func:`find_home_paths` from
*this* module for the rule, so anything this module imports at module
scope becomes a startup dependency of a pre-push hook. ``pytest`` is
installed in neither place on a GitHub runner, and a scanner that dies
on ``ModuleNotFoundError`` reports a crash where the reader expects a
verdict -- which is how a broken gate gets read as a clean one.

The same rule is stated in ``test_no_operator_attribution_in_source.py``
and ``test_no_plan_ids_in_non_test_source.py``, which both dropped their
``import pytest`` for it. ``test_commit_range_scan.py::test_the_scanners_
start_without_pytest`` is what keeps the three of them honest.
"""

from __future__ import annotations

import os
import re
import shutil
import subprocess
from collections.abc import Iterable, Sequence
from pathlib import Path

# Locate the static_gates module shared with sibling gates; the
# first-party source scan it exposes is what the test uses to build
# the file list.
import source_scan

# ---------------------------------------------------------------------------
# Recognised home-path shapes
# ---------------------------------------------------------------------------

#: Unix, macOS, and Windows drive-letter home prefixes. The regex
#: anchors on the leading slash and the ``Users`` or ``home``
#: literal, so ``/home/<x>/users_home`` (already inside this repo's
#: source tree) does not match. The drive-letter form
#: ``/C:/Users/foo`` — how pip parses a Windows path on a Unix host,
#: and how users paste Windows file URIs back into terminal output
#: — contains the bare ``/Users/<seg>/`` substring as a suffix and
#: is therefore covered by the same pattern, no second regex needed.
_HOME_PATH_RE = re.compile(
    r"/(?:Users|home)/([A-Za-z0-9._-]+)/"
)

#: Home-path segments that do **not** identify a real machine. The
#: set is documented rather than generated because every entry has
#: a real example in the existing source tree, and an entry here is
#: a deliberate exemption: ``me`` is how a per-tenant command example
#: names its user's home, ``someone`` is the standard indefinite
#: pronoun in API docs, and ``you`` is how the sandbox profile template
#: addresses whoever is reading it (``/Users/you/.ssh``). Adding a name
#: here means "this string is a placeholder everywhere in the codebase".
#: ``...`` (three dots) is the standard ellipsis convention used in
#: docstrings to abbreviate an arbitrary path component — ``/Users/.../plans``
#: reads as "wherever the operator's plans directory happens to live"
#: rather than as a directory literally named ``...``.
PLACEHOLDER_SEGMENTS: frozenset[str] = frozenset({
    "a",
    "b",
    "x",
    "y",
    "u",
    "me",
    "user",
    "username",
    "you",
    "someone",
    "whoami",
    "name",
    "example",
    "your-name",
    "...",
})


def find_home_paths(path: Path, text: str) -> list[tuple[Path, int, str]]:
    """Return ``(path, lineno, segment)`` for every non-placeholder
    home-path occurrence in ``text``.

    ``path`` is the file the snippet came from and is echoed back in
    every finding so a downstream gate can format
    ``rel:lineno: <snippet>`` without re-walking the tree. A
    placeholder segment is suppressed — see
    :data:`PLACEHOLDER_SEGMENTS`. Empty string and segments that are
    purely digits are not placeholders by default; the allowlist is
    deliberate.
    """
    hits: list[tuple[Path, int, str]] = []
    for lineno, line in enumerate(text.splitlines(), start=1):
        for match in _HOME_PATH_RE.finditer(line):
            segment = match.group(1)
            if segment in PLACEHOLDER_SEGMENTS:
                continue
            hits.append((path, lineno, segment))
    return hits


# ---------------------------------------------------------------------------
# What this gate reads: source, not runtime products
# ---------------------------------------------------------------------------

#: Repository root.  This file lives at ``backend/tests/static_gates/``,
#: so the root is three parents up -- the same derivation the sibling
#: gates in this directory use.
REPO_ROOT: Path = Path(__file__).resolve().parents[3]


def git_ignored_paths(paths: Sequence[Path]) -> set[Path]:
    """The subset of *paths* that git ignores.

    A path git ignores is a **runtime product**: the repository's own
    ignore rules say it is not source, so no commit will ever contain
    it.  The e2e cases write their screenshots and acceptance reports
    into ``backend/tests/e2e/artifacts/``, and those reports carry the
    paths of the machine that ran them -- so a gate that read them
    reports a developer's home directory for a file that was never
    going to be published, on the machine that ran the e2e and only on
    that machine.

    The answer comes from ``git check-ignore`` rather than from a list
    kept beside this module, so the two cannot drift apart: a directory
    the repository starts ignoring is out of scope from that moment on,
    and a directory it stops ignoring comes back into scope.  A tracked
    file is never reported as ignored -- git does not ignore what it
    tracks -- so the tracked tree is read in full, committed changes
    included.

    A git that cannot answer -- no checkout, no git on the PATH, a
    command that failed -- leaves the set empty, and the gate then
    reads every file it found.  That is the direction that keeps the
    gate's teeth: a gate that quietly stopped reading a file because
    it could not ask git would pass on the very files it exists to
    catch.
    """
    if not paths:
        return set()
    payload = b"".join(os.fsencode(str(path)) + b"\0" for path in paths)
    try:
        completed = subprocess.run(
            ["git", "-C", str(REPO_ROOT), "check-ignore", "-z", "--stdin"],
            input=payload,
            capture_output=True,
        )
    except (OSError, subprocess.SubprocessError):
        return set()
    # 0: at least one path is ignored.  1: none is.  Anything else is a
    # git that could not answer, and is handled like a failure above.
    if completed.returncode not in (0, 1):
        return set()
    return {
        Path(os.fsdecode(name))
        for name in completed.stdout.split(b"\0")
        if name
    }


def scanned_sources() -> list[Path]:
    """The first-party source files this gate reads.

    The walker's answer minus the runtime products.  The walker reads a
    source root off the filesystem, so a source file that has not been
    committed yet is still read -- an uncommitted change is exactly
    what a privacy gate has to catch -- but a file the repository
    ignores is not part of the tree a commit can carry, so it is not
    part of what this gate is about.
    """
    candidates = list(source_scan.iter_first_party_sources())
    ignored = git_ignored_paths(candidates)
    return [path for path in candidates if path not in ignored]


def home_path_offenders(files: Iterable[Path]) -> list[str]:
    """One report line for every non-placeholder home path in *files*."""
    offenders: list[str] = []
    for path in files:
        try:
            text = path.read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue
        for _, lineno, segment in find_home_paths(path, text):
            # ``repo_relative`` renders the offender the way a reader
            # thinks about it (``backend/server.py``) regardless of how the
            # walker reached it; the walker yields absolute paths, so
            # formatting ``path`` directly would print the runner's whole
            # checkout prefix into the failure message.
            rel = source_scan.repo_relative(path)
            # ``segment`` is the account name in the path -- a proper name
            # of a person or an employer, and the one thing here that is
            # genuinely private. ``/Users/<segment>/...`` identified one
            # developer's machine and now also identifies them in every log
            # this gate writes, so the segment is withheld and the shape
            # is kept: ``/Users/<redacted>/...`` still says what to go and
            # change.
            offenders.append(f"{rel}:{lineno}: /Users/{source_scan.REDACTED}/...")
    return offenders


# ---------------------------------------------------------------------------
# Tests
# ---------------------------------------------------------------------------


def test_scan_is_non_empty() -> None:
    """The scan target must produce at least one file.

    A gate whose scan target has disappeared — the excluded-dir set
    swallowed the tree, the repo was reorganised — passes vacuously.
    This test fails the moment that happens so the regression is
    visible.
    """
    files = list(source_scan.iter_first_party_sources())
    assert files, (
        "source_scan.iter_first_party_sources() returned no files — the "
        "gate would now pass on an empty result. Either the SCAN_ROOTS, "
        "EXCLUDED_DIRS, or the file extension filter has drifted away "
        "from the real first-party tree."
    )
    # The narrowed scan -- the walker's answer minus the runtime
    # products -- is what the gate actually reads, so it is the set
    # that must not be empty.  A filter that swallowed the tree would
    # leave the assertion above green and the gate blind.
    assert scanned_sources(), (
        "the narrowed scan returned no files — the gate would now pass on "
        "an empty result. The runtime-product filter has swallowed the "
        "tree it was supposed to narrow."
    )


def test_no_non_placeholder_home_path() -> None:
    """Full-tree scan: zero non-placeholder home-path occurrences."""
    offenders = home_path_offenders(scanned_sources())

    assert not offenders, (
        "First-party source contains a local-machine home path. "
        "Strip the path, replace it with a placeholder from "
        "PLACEHOLDER_SEGMENTS (e.g. /Users/me/...), or move the value "
        "into a runtime config / env var. The /Users/<segment>/... "
        "shape identifies one developer's machine and must not ship "
        "in the public repository.\n  " + "\n  ".join(offenders)
    )


def test_a_runtime_product_is_not_read_as_first_party_source() -> None:
    """A file the repository ignores is not first-party source.

    The e2e cases write their acceptance reports into
    ``backend/tests/e2e/artifacts/``.  Those reports carry the paths of
    the machine that ran them, and the repository ignores the whole
    directory -- so no commit will ever contain them.  Reading them
    anyway makes the gate fail for the ordinary reason of "a tool wrote
    something on this machine", on the machine that ran the e2e and
    only on that machine.  It has done so on four separate rounds.

    The rule itself is unchanged: the probe below really does carry a
    home path, and :func:`find_home_paths` really does find it.  What
    the scope decides is that a runtime product is not one of the files
    the rule is applied to.
    """
    probe_dir = REPO_ROOT / "backend" / "tests" / "e2e" / "artifacts" / (
        f"home-path-gate-probe-{os.getpid()}"
    )
    probe = probe_dir / "report.json"
    probe_dir.mkdir(parents=True, exist_ok=True)
    try:
        probe.write_text(
            '{"cwd": "/Use' + 'rs/probe-machine/work/repo"}\n',
            encoding="utf-8",
        )
        # The rule still sees it ...
        assert find_home_paths(probe, probe.read_text(encoding="utf-8")), (
            "the probe carries a home path and the rule did not find it — "
            "the rule itself drifted, and this test would then prove "
            "nothing about the scope."
        )
        # ... and the gate does not read it.
        assert probe not in scanned_sources(), (
            "a file the repository ignores is still being read as "
            "first-party source. The runtime products of a run are not "
            "part of the tree a commit can carry."
        )
        offenders = home_path_offenders(scanned_sources())
        assert not any(str(probe) in line for line in offenders), (
            "the gate reported a runtime product as first-party source: "
            + "\n  ".join(offenders)
        )
    finally:
        shutil.rmtree(probe_dir, ignore_errors=True)


def test_placeholder_home_path_is_allowed() -> None:
    """``/Users/me/proj`` is a placeholder and is **not** a violation."""
    text = 'p = "/Users/me/proj/.venv/bin/pytest"\n'
    assert find_home_paths(Path("dummy.py"), text) == []


def test_real_home_path_is_flagged() -> None:
    """A non-placeholder home-path segment is reported as a violation.

    The test fixture text is assembled from string fragments so this
    test file's own source does not contain the literal regex match
    the gate forbids. A self-referential scan would either suppress
    the rule for this file (the gate stops catching its own authors)
    or fail the suite on the gate's own definition; the third option
    is to build the fixture text without ever writing it whole.
    """
    text = 'cwd = "/Use' + 'rs/kai/work/repo"\n'
    assert find_home_paths(Path("dummy.py"), text) == [
        (Path("dummy.py"), 1, "kai")
    ]