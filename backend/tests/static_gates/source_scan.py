"""First-party source walker shared by the static gates.

Why this module exists
----------------------
Three static gates (this commit, plus the ones referenced as
"tasks 3, 4, 16") all need to iterate over the same set of
first-party source files, with the same exclusions, and produce the
same answer on every machine. Repeating that walk in each gate is
where the drift lives: one gate excludes ``.venv``, another does
not, a third one forgets ``__pycache__``, and a fourth forgets that
``backend/scripts/`` is itself part of the tree.

This module pins the single definition.

What "first party" means here
-----------------------------
* **Every top-level directory the repository tracks.** The list is meant
  to be *complete*, not curated:
  ``test_every_tracked_directory_is_scanned`` derives the expected set
  from ``git ls-tree`` and fails when a tracked directory is missing from
  :data:`SCAN_ROOTS`, so a directory added later cannot go unread.

  That gate exists because this list was curated once and then drifted.
  It was written when the repository had four source directories, and
  ``tools/``, ``tests/``, ``.claude/``, ``.github/`` and ``docs/`` each
  arrived afterwards without joining it. A directory that is not named
  here is a directory no gate reads — and nothing says so, because every
  gate's own "the scan is not empty" assertion keeps passing on the roots
  that *are* listed.
* ``.config/`` is **not** included — it is gitignored, holds
  per-deployment secrets, and is intentionally never scanned. Nor is any
  other untracked directory (``plans/``, ``site/``): they are not in the
  repository, so there is nothing to publish and nothing to check.
* ``tests/`` directories are *included*: unit tests, fixture
  samples, and the static gates themselves are all first-party code
  and the home-path rule applies to them. The exclusion of
  ``backend/tests/`` from "production" is a separate concern, owned
  by the gates that need it.

Exclusions
----------
``EXCLUDED_DIRS`` names directories that look like first-party
source but never should be scanned — vendor caches, build outputs,
the plans the application writes at runtime. Names, not paths: a
match anywhere in the relative path's parts removes the file.

Reporting — what a gate is allowed to print
-------------------------------------------
:data:`REDACTED` and :func:`redact_span` are the shared answer to a
question every gate in this repository has to answer the same way: **a
gate that exists to catch a private name must not print one.**

The failure this prevents is not hypothetical. A rule that reports
``path:lineno: <the matched text>`` prints the thing it was written to
remove, into whatever reads the log — a terminal, a CI annotation, a
commit somebody pastes into an issue. The ``path:lineno`` half is not
private and is not optional: it is what lets the reader go and fix the
file. The matched-text half is the leak, and it is the half every one
of these scanners used to print.

What survives redaction is the three things a reader needs in order to
act: where it is (``path:lineno``, or ``sha`` and ``lineno``), which
rule fired (the scan's own label), and how many. What goes is the span
itself. The character count is kept because it is a property of the
rule's output rather than of its content, and it is the one
not-derivable-from-the-location hint that helps a reader with more than
one candidate at the same line.

Nothing here weakens a check. Redaction happens at *render* time --
:class:`Violation` and the ``Finding`` dataclasses still carry the
matched text in memory, so de-duplication, hit counts and the exit code
are computed on exactly the same data as before. A reader who needs the
matched text to fix a line reads the line; a reader who needs it pasted
into someone else's terminal does not get it.
"""

from __future__ import annotations

import subprocess
from collections.abc import Iterator
from pathlib import Path

#: What stands in for a matched span in every report this repository
#: prints. A fixed token rather than a blank, so that "there was a hit
#: here" and "there was no hit here" are distinguishable by shape alone
#: and a reader knows the span was withheld on purpose rather than lost.
REDACTED = "<redacted>"


def redact_span(matched: str | None) -> str:
    """Return the report token standing in for a matched *span*.

    ``"<redacted> (18 chars)"`` -- never any substring of *matched*. The
    character count is the only extra datum, and it is a length rather
    than a fragment: it says how much text is on the line without saying
    what is in it.

    An empty or ``None`` span renders as the bare token, so a caller that
    has a hit but no text to describe never invents one.
    """
    if not matched:
        return REDACTED
    return f"{REDACTED} ({len(matched)} chars)"

#: Top-level first-party source roots. Every directory here is
#: checked into the repository; ``.config/`` is intentionally absent
#: because it is gitignored and holds per-deployment secrets.
#:
#: **This is meant to be every tracked top-level directory, not a
#: selection of them.** It was a selection for as long as it took for
#: someone to notice: ``tools/``, ``tests/``, ``.claude/``, ``.github/``
#: and ``docs/`` were all tracked, all scan-able, and all outside every
#: privacy gate — silently, because each gate checks only the roots named
#: here and nothing checked that this list was complete.
#: ``test_every_tracked_directory_is_scanned`` now does. Adding a
#: directory to the repository without adding it here is a red run rather
#: than an unread directory.
SCAN_ROOTS: tuple[Path, ...] = (
    Path("backend"),
    Path("frontend"),
    # ``frontend-dom/`` is the npm project that carries the jsdom DOM
    # contract tests.  It is a tracked top-level directory, so the rule
    # the docstring above states — this list is meant to be *every*
    # tracked top-level directory — puts it here.  Its files are read
    # like any other source: ``node_modules/`` is excluded by the
    # ``node_modules`` entry in :data:`EXCLUDED_DIRS`, so what is read
    # is the manifest, the lockfile and the three contracts.
    Path("frontend-dom"),
    Path("scripts"),
    Path("example"),
    Path("tools"),
    Path("tests"),
    Path("docs"),
    Path(".claude"),
    Path(".github"),
    # ``tmp/`` is where the application writes while it runs: the
    # verification servers' logs, the state databases, and the per-run
    # plan directories a plan's ``services[].start_cmd`` creates. The
    # plan directories are excluded by the ``plans`` entry in
    # :data:`EXCLUDED_DIRS`, so what is read here is the rest of it.
    #
    # ``.playwright-mcp/`` is where the browser-automation tooling
    # writes the page snapshots it captures. The captures are not
    # tracked; the directory is, so that it is a directory the gates
    # read rather than one they never look at.
    #
    # Both of them are here for the reason the docstring above gives:
    # the list is meant to be every tracked top-level directory. A
    # tracked directory that no gate reads is a directory whose contents
    # can be published without being checked, and the only thing that
    # catches it is ``test_every_tracked_directory_is_scanned``.
    Path("tmp"),
    Path(".playwright-mcp"),
)


#: The roots that hold **runtime artifacts** rather than first-party
#: source.
#:
#: A directory can be *tracked* and still be a place the application
#: writes at run time.  ``tmp/`` is where the verification servers keep
#: their logs and their per-round plan directories; ``.playwright-mcp/``
#: is where the browser tooling keeps the page snapshots it captures.
#: Both directories hold a handful of tracked files -- a README, a
#: ``.gitignore``, a few sample fixtures -- and both are written to
#: while the suite runs.
#:
#: Why the distinction matters
#: --------------------------
#: A gate that exists to catch a private name must read the files the
#: repository **publishes**.  A page snapshot the browser tooling wrote
#: three minutes ago is not published: it is not tracked, it is in
#: ``.gitignore``, and no commit will ever contain it.  Reading it
#: anyway makes the gate fail for the ordinary reason of "a tool wrote
#: something on this machine" -- and it makes it fail on the machine
#: that ran the browser step, and only on that machine.
#:
#: That is not hypothetical.  On 2026-11-01 the privacy gate failed on
#: six home paths that were **all** inside untracked ``.playwright-mcp/``
#: snapshots; the tracked files of the whole repository contained zero
#: hits.  The gate was rejecting a batch of files that can never ship.
#:
#: So the two kinds of root are read two different ways:
#:
#: * a **source root** is walked on the filesystem, so a source file
#:   that has not been committed yet is still read -- an uncommitted
#:   change is exactly what a privacy gate has to catch;
#: * a **runtime root** contributes only the files git **tracks** in it,
#:   because those are the only ones that can end up in a commit.
#:
#: The tracked set is read from git itself (``git ls-files``) rather
#: than from a hand-written list, so the two can never drift apart.
RUNTIME_ROOTS: frozenset[Path] = frozenset({
    Path("tmp"),
    Path(".playwright-mcp"),
})

#: Directory names that look like first-party source but must never
#: be scanned. Matched anywhere in a file's relative path's parts.
EXCLUDED_DIRS: frozenset[str] = frozenset({
    ".venv",
    "node_modules",
    "__pycache__",
    "plans",
    "backups",
    ".git",
})

#: File extensions considered first-party source by the walker. The
#: set is deliberately narrow: a name like ``*.cfg`` would sweep up
#: pytest's own coverage cache the moment the directory structure
#: moves. The home-path gate only needs to read text; adding a new
#: extension here is the place to do that.
SOURCE_EXTENSIONS: frozenset[str] = frozenset({
    ".py",
    ".js",
    ".ts",
    ".tsx",
    ".jsx",
    ".mjs",
    ".cjs",
    ".html",
    ".css",
    ".yaml",
    ".yml",
    ".json",
    ".md",
    ".sh",
    # ``example/`` holds templates named ``<thing>.yaml.example`` and
    # ``<thing>.sb.example``, so their ``Path.suffix`` is ``.example`` —
    # neither ``.yaml`` nor ``.sb`` in this set reaches them. Without this
    # entry ``example/`` is a scan root that reads nothing, which is how
    # the home-path occurrences in ``sandbox_profile.sb.example`` went
    # unreported for as long as they did.
    ".example",
})


#: Repository root, derived from this file's location rather than from the
#: process working directory. ``backend/tests/static_gates/source_scan.py``
#: is four parents deep from the root, the same way every gate in this
#: directory already computes it.
REPO_ROOT: Path = Path(__file__).resolve().parents[3]

#: Directory names of :data:`SCAN_ROOTS`. Callers that hold a
#: *repository-root-relative* path — a commit tree, a diff — need this
#: explicitly; the on-disk walker expresses it by resolving its roots.
SCAN_ROOT_NAMES: frozenset[str] = frozenset(p.name for p in SCAN_ROOTS)


def resolve_root(root: Path) -> Path:
    """Absolute form of a scan root.

    A relative root is resolved against :data:`REPO_ROOT`, **not** against
    the process working directory. That distinction is the whole point of
    this function: ``SCAN_ROOTS`` are relative names like ``backend``, and
    resolving them against cwd made the scan depend on how pytest was
    launched. CI runs the suite with ``working-directory: backend``, where
    no ``backend/`` root exists — the walker then fell back to whatever
    relative root happened to exist there (``backend/scripts/``) and
    returned a handful of unrelated files, which is enough for a
    non-empty assertion to pass while the tree the gates exist to scan is
    never read.

    Absolute roots are returned unchanged, so a caller that resolves its
    own root (``test_scripts_have_no_dangerous_defaults`` passes
    ``<project>/scripts``) keeps working.
    """
    return root if root.is_absolute() else REPO_ROOT / root


#: The runtime roots, in absolute form.  A caller may hold either the
#: relative name (``tmp``) or the resolved path, and the two have to be
#: told apart from the same answer.
_RUNTIME_ROOT_PATHS: frozenset[Path] = frozenset(
    resolve_root(root) for root in RUNTIME_ROOTS
)


def is_runtime_root(root: Path) -> bool:
    """True iff *root* holds runtime artifacts rather than source.

    Accepts the relative name and the resolved path alike, because the
    walker is handed both: :data:`SCAN_ROOTS` holds names, and the walk
    itself works from absolute paths.
    """
    return resolve_root(root) in _RUNTIME_ROOT_PATHS


def tracked_files_under(root: Path) -> list[Path]:
    """The files git tracks under *root*, as absolute paths.

    The answer comes from ``git ls-files`` -- the index -- rather than
    from a list kept beside this module, so it cannot drift away from
    what the repository actually tracks.

    Only files that are **on disk** are returned: the index can name a
    file that has been deleted from the working tree, and a file that
    is not there cannot be read, let alone scanned.

    An empty list is returned when git cannot answer -- git missing, the
    directory not being part of a checkout, the command failing.  The
    caller then falls back to reading the root the way a source root is
    read, which keeps the gate's teeth in an environment where the
    tracked set is unavailable.
    """
    resolved = resolve_root(root)
    try:
        rel = resolved.relative_to(REPO_ROOT)
    except ValueError:
        return []
    try:
        completed = subprocess.run(
            ["git", "-C", str(REPO_ROOT), "ls-files", "-z", "--", rel.as_posix()],
            check=True,
            capture_output=True,
            text=True,
        )
    except (OSError, subprocess.SubprocessError):
        return []
    tracked: list[Path] = []
    for name in completed.stdout.split("\0"):
        name = name.strip()
        if not name:
            continue
        path = REPO_ROOT / name
        if path.is_file():
            tracked.append(path)
    return sorted(tracked)


def repo_relative(path: Path) -> Path:
    """*path* relative to :data:`REPO_ROOT`, or *path* unchanged if outside.

    For display, and for comparing against paths that are already
    repository-root-relative (a ``git ls-tree`` listing).

    Symlinks are **not** resolved on the first attempt, and that ordering
    matters: several files under ``backend/tests/`` are symlinks into
    ``unit/``, and git records the *link* name. Resolving would turn
    ``backend/tests/test_grep_guard.py`` into
    ``backend/tests/unit/test_grep_guard.py`` — a path no commit contains,
    which then compares unequal to the tree listing for no useful reason.
    The resolved form is only tried as a fallback, for a path that reaches
    the repository through a different prefix.
    """
    try:
        return path.relative_to(REPO_ROOT)
    except ValueError:
        pass
    try:
        return path.resolve().relative_to(REPO_ROOT)
    except (ValueError, OSError):
        return path


def is_first_party_source(
    rel: Path,
    excluded: frozenset[str] = EXCLUDED_DIRS,
    extensions: frozenset[str] = SOURCE_EXTENSIONS,
) -> bool:
    """Return True iff *rel* passes the suffix and excluded-directory tests.

    **Root-agnostic by design.** *rel* may be relative to a scan root
    (``server.py``, as the on-disk walker sees it) or to the repository
    root (``backend/server.py``, as a commit tree sees it) — neither test
    below cares which, because both look only at the suffix and at the
    path's parts. Directory parts are matched anywhere in the path, so
    ``backups/`` excludes a file wherever it appears.

    This deliberately does **not** check that the path sits under a scan
    root. That check is meaningful only for repository-root-relative
    paths, and :func:`is_first_party_path` is the function that applies
    both. Folding it in here would silently mis-judge every caller that
    passes a root-relative path or an absolute one — which is exactly what
    happened: the root membership test was added here, and the
    ``scripts/`` gate (whose root is absolute) and the on-disk walker
    (whose paths are root-relative) both went to zero files while their
    "non-empty" assertions stayed green.
    """
    if rel.suffix not in extensions:
        return False
    return not (excluded & set(rel.parts))


def is_under_scan_root(repo_rel: Path) -> bool:
    """Return True iff a repository-root-relative path is under a scan root.

    ``backend/server.py`` is; ``SECURITY_AUDIT.md``, ``docs/index.md`` and
    ``mkdocs.yml`` are not — no gate has ever scanned those, and a scan
    that starts to would report violations the rest of the suite does not
    know about.
    """
    return bool(repo_rel.parts) and repo_rel.parts[0] in SCAN_ROOT_NAMES


def is_first_party_path(repo_rel: Path) -> bool:
    """``is_first_party_source`` for a repository-root-relative path.

    This is the predicate a caller holding paths from somewhere other than
    a filesystem walk wants — a commit tree (``git ls-tree``), a diff. It
    is the composition the on-disk walker expresses implicitly by starting
    its iteration at the scan roots.
    """
    return is_under_scan_root(repo_rel) and is_first_party_source(repo_rel)


def iter_first_party_sources(
    roots: tuple[Path, ...] = SCAN_ROOTS,
    excluded: frozenset[str] = EXCLUDED_DIRS,
    extensions: frozenset[str] = SOURCE_EXTENSIONS,
) -> Iterator[Path]:
    """Yield every first-party source file under ``roots``.

    Files are returned in sorted order so that gate output is
    deterministic and the same offence list comes out of every run
    on every machine. A file whose path contains any
    ``excluded`` directory name as a path part is skipped. Files
    whose suffix is not in ``extensions`` are skipped; this is the
    single point that decides which file types count as "source".

    Yields **absolute** paths, and each root is resolved against
    :data:`REPO_ROOT` rather than against cwd (see :func:`resolve_root`).
    Both halves matter for the same reason: the result must not depend on
    where the process was started. Absolute paths also keep the callers
    that merely ``read_text()`` working from any working directory, and
    the callers that classify a path by its parts
    (``"tests" not in path.parts``) are unaffected — they never depended
    on the path being relative. A caller that needs the
    repository-root-relative form passes it through
    :func:`repo_relative`.

    **What a root contributes depends on what the root is.**  A source
    root is walked on the filesystem, so a source file that has not been
    committed yet is still read -- an uncommitted change is exactly what
    a privacy gate has to catch.  A runtime root (:data:`RUNTIME_ROOTS`)
    contributes only the files git tracks in it, because the artifacts a
    tool wrote there are not published and can never reach a commit.
    """
    seen: set[Path] = set()
    for root in roots:
        resolved = resolve_root(root)
        if not resolved.exists():
            continue
        for path in _candidate_files(root, resolved):
            try:
                rel = path.relative_to(resolved)
            except ValueError:  # pragma: no cover - safety net only
                rel = path
            if not is_first_party_source(rel, excluded, extensions):
                continue
            if path in seen:
                continue
            seen.add(path)
            yield path


def _candidate_files(root: Path, resolved: Path) -> Iterator[Path]:
    """The files *root* contributes to the scan.

    A runtime root contributes only what git tracks in it.  A source
    root contributes everything on disk, so that an uncommitted source
    file is still read.

    When the tracked set cannot be read -- git missing, or the directory
    not being part of a checkout -- the runtime root falls back to the
    filesystem walk.  That is the direction that keeps the gate's teeth:
    a gate that silently stopped reading a directory because it could
    not ask git would pass on the very files it exists to catch.
    """
    if is_runtime_root(root):
        tracked = tracked_files_under(root)
        if tracked:
            yield from tracked
            return
    for path in sorted(resolved.rglob("*")):
        if path.is_file():
            yield path