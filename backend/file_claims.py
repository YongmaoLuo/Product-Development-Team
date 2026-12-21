"""What one ``files_to_modify`` entry claims, and what that claim covers.

A task's ``files_to_modify`` entry is a CLAIM on the workspace: it says
"this task may write here".  Until 2026-12-21 every entry was read as
the name of ONE file and a directory entry was refused outright — so a
task that was going to build a greenfield tree (``backend/app/db/``)
had no way to say so, and the run failed it as an undeclared write
*after* it had done the work.

This module is the single place that says what a claim covers, so the
executor, the layer planner, the Edit/Write guard, the lock broker and
the VP-006 audit cannot drift apart about it.  Every backend call site
goes through these functions; there is no second spelling of the rule.

Two kinds of claim
------------------
``file``
    The entry names one file.  It covers exactly that file.

``dir``
    The entry names a directory.  It covers the whole subtree rooted at
    that directory — the directory itself and every path below it.

An entry is a directory claim when it ends in ``/`` (after a leading
``./`` is stripped) OR when it resolves to an existing directory under
the project dir.  The second rule is why ``backend/app/models`` — which
no plan bothers to spell with a trailing slash — is read as the subtree
it names.  The FIRST rule is what makes a greenfield claim expressible:
``backend/app/db/`` names a directory that does not exist yet, and a
claim about a directory that does not exist yet is precisely what a
greenfield task is.

The boundary is a path separator, never a bare prefix: ``backend/app/db``
covers ``backend/app/db/x.py`` and does NOT cover ``backend/app/db2/x.py``.
A bare-prefix rule would make ``backend/app/db`` authorise a sibling
tree the task never named.

Overlap
-------
Two claims overlap when one covers the other.  A file claim overlaps
another file claim only when they are the SAME file; a file claim and a
directory claim overlap when the file is under the directory; two
directory claims overlap when they are equal or one is an ancestor of the
other.  Two DIFFERENT files in the same directory do not overlap — that
parallelism is the whole point of splitting a layer into micro layers,
and a prefix rule would throw it away.

Degenerate directory claims
---------------------------
A directory claim that names nothing usable is refused with an explicit
error rather than let through: an empty string, ``.``, ``./``, ``/``, an
absolute path, a path with a ``..`` segment, and the project root.  Each
of those would otherwise widen the claim to the whole tree, and a claim
on the whole tree is a claim on nothing.

Purity
------
Everything here is a pure function of its arguments.  The one thing that
cannot be pure — "does this relative path name an existing directory?" —
is injected as a probe (:func:`dir_probe`), so the rule itself stays
testable without a filesystem and the callers stay in charge of where
the project dir is.
"""

from __future__ import annotations

import os
from typing import Callable, Iterable, Optional

__all__ = [
    "CLAIM_DIR",
    "CLAIM_FILE",
    "DEGENERATE_CLAIM_MESSAGE",
    "Claim",
    "DegenerateClaimError",
    "canonical_declaration",
    "classify_entry",
    "covers_claim",
    "covers_path",
    "degenerate_reason",
    "dir_probe",
    "normalize_entry",
    "normalize_path",
    "overlaps",
]

#: The two kinds of claim.
CLAIM_FILE = "file"
CLAIM_DIR = "dir"

#: A claim: ``(kind, path)``.  The path is the normalised comparison
#: form — repo-relative, POSIX separators, no trailing ``/`` for a
#: directory claim — and the kind is what tells a subtree claim from a
#: one-file claim.
Claim = tuple[str, str]

#: The sentence every degenerate-claim refusal carries.  It is one
#: string so that a caller can rely on it: the refusal has to say what
#: is wrong in the words the plan author will read, and "目录声明不能是
#: 项目根" is the half of that sentence that matters most — a claim on
#: the project root is a claim on the whole workspace.
DEGENERATE_CLAIM_MESSAGE = (
    "目录声明不能是项目根、空串、'.'、绝对路径或含 '..' 段的路径"
)


class DegenerateClaimError(ValueError):
    """A declaration that cannot be honoured as written.

    Raised for a directory claim that names the project root, an empty
    string, ``.``, an absolute path, or a path with a ``..`` segment.
    Letting any of those through would widen one task's claim to the
    whole workspace, so the refusal is explicit and names the offending
    entry.
    """


# ---------------------------------------------------------------------------
# Normalisation
# ---------------------------------------------------------------------------


def _collapse_dot_segments(path: str) -> str:
    """``a/./b`` -> ``a/b`` — the POSIX ``/./`` segments go.

    Only the "." segments go.  A ".." segment is a TRAVERSAL, and the
    degenerate-claim check has to be able to SEE it — collapsing it
    (which is what :func:`os.path.normpath` does) would hide it and
    turn a refused declaration into an accepted one.

    A path that IS the "." — the project root — is left alone: that
    spelling is what the refusal message talks about.
    """
    parts = path.split("/")
    if "." not in parts:
        return path
    kept = [segment for segment in parts if segment != "."]
    if not kept:
        return path
    return "/".join(kept)


def normalize_path(path: str) -> str:
    """Repo-relative POSIX form of ``path``.

    ``./a.py`` and ``a.py`` are the same file; a path that came back
    from a shell on the other side of a Windows-style separator arrives
    with ``\\`` in it; and a path assembled by a generator can carry a
    doubled separator.  All three spellings have to land on one key, or
    the comparison against the declaration compares strings instead of
    files.

    The "." segments go too (2026-12-21, PR review pass-2 finding B):
    ``backend/./x.py`` and ``backend/x.py`` are the same file, and a
    rule that kept them apart let the Edit/Write guard authorise a
    write the shared module did not recognise as declared.

    A trailing ``/`` is KEPT here: whether an entry is a directory claim
    is decided by the original spelling (see :func:`normalize_entry`),
    not by a normalised form that has already thrown the evidence away.
    """
    if not isinstance(path, str):
        return ""
    norm = path.strip().replace("\\", "/")
    while "//" in norm:
        norm = norm.replace("//", "/")
    while norm.startswith("./"):
        norm = norm[2:]
    return _collapse_dot_segments(norm)


def normalize_entry(entry: str) -> tuple[str, str]:
    """``(kind, path)`` for a declaration entry, read from its spelling.

    Pure and filesystem-free: an entry that ends in ``/`` is a directory
    claim, everything else is a file claim.  This is the half of the
    kind rule that needs no disk — and the half that makes a greenfield
    claim expressible, because the directory a task is about to create
    does not exist yet.

    The comparison path of a directory claim has its trailing ``/``
    dropped; the kind is kept, so a directory claim never loses the
    subtree authority it was given and a file claim never gains any.
    """
    raw = entry if isinstance(entry, str) else ""
    text = raw.strip().replace("\\", "/")
    kind = CLAIM_DIR if text.endswith("/") else CLAIM_FILE
    path = normalize_path(text)
    if kind == CLAIM_DIR:
        path = path.rstrip("/")
    return kind, path


def classify_entry(
    entry: str,
    *,
    is_existing_dir: Optional[Callable[[str], bool]] = None,
) -> tuple[str, str]:
    """``(kind, path)`` for a declaration entry, filesystem-aware.

    A file claim whose path names an EXISTING directory under the project
    dir is a directory claim: ``backend/app/models`` is the subtree it
    names, whether or not the author wrote the trailing slash.  Without
    this rule the same plan would be read two ways depending on how
    carefully the author typed.

    ``is_existing_dir`` is the probe that answers "is this relative path
    an existing directory?"; ``None`` means "ask nobody", which leaves
    the spelling-only answer in place.
    """
    kind, path = normalize_entry(entry)
    if kind == CLAIM_FILE and is_existing_dir is not None and path:
        if is_existing_dir(path):
            return CLAIM_DIR, path
    return kind, path


def canonical_declaration(
    entry: str,
    *,
    is_existing_dir: Optional[Callable[[str], bool]] = None,
) -> str:
    """The canonical string form of a declaration entry.

    A directory claim keeps its trailing ``/``; a file claim is its
    normalised path.  The trailing slash is how the KIND travels to a
    consumer that only sees a string — the lock broker is handed one,
    and it has to be able to tell a subtree claim from a one-file claim
    after the realpath has flattened the path.
    """
    kind, path = classify_entry(entry, is_existing_dir=is_existing_dir)
    if kind == CLAIM_DIR:
        return path + "/"
    return path


def dir_probe(project_dir) -> Optional[Callable[[str], bool]]:
    """A probe that answers "is this relative path an existing directory?".

    Returns ``None`` when there is no project dir to look under — the
    caller then falls back to the spelling-only kind rule rather than
    guessing.  The probe never raises: a path it cannot stat is simply
    not a directory.
    """
    if not project_dir:
        return None
    root = str(project_dir)

    def probe(rel: str) -> bool:
        try:
            return os.path.isdir(os.path.join(root, rel))
        except (OSError, ValueError):
            return False

    return probe


# ---------------------------------------------------------------------------
# Coverage and overlap
# ---------------------------------------------------------------------------


def covers_path(claim: Claim, path: str) -> bool:
    """Does ``claim`` cover the concrete repo-relative path ``path``?

    A file claim covers one path.  A directory claim covers its own path
    and every path below it, and the prefix test is anchored on the
    separator — ``backend/app/db`` covers ``backend/app/db/x.py`` and not
    ``backend/app/db2/x.py``.
    """
    kind, claim_path = claim
    if not claim_path or not path:
        return False
    if kind == CLAIM_DIR:
        return path == claim_path or path.startswith(claim_path + "/")
    return path == claim_path


def covers_claim(a: Claim, b: Claim) -> bool:
    """Does claim ``a`` cover claim ``b``?

    A directory claim covers everything under it — a file claim or
    another directory claim.  A file claim covers only the same file:
    one file never gains the subtree authority of a directory, which is
    what keeps a one-file declaration from widening by accident.
    """
    a_kind, a_path = a
    b_kind, b_path = b
    if a_kind == CLAIM_DIR:
        return covers_path(a, b_path)
    return b_kind == CLAIM_FILE and a_path == b_path


def overlaps(a: Claim, b: Claim) -> bool:
    """Do claims ``a`` and ``b`` conflict?

    Overlap is symmetric coverage: one covers the other.  Two different
    files in the same directory do NOT overlap — that parallelism is what
    the layer planner exists to preserve.
    """
    return covers_claim(a, b) or covers_claim(b, a)


def any_covers(claims: Iterable[Claim], path: str) -> bool:
    """Does any of ``claims`` cover ``path``?"""
    for claim in claims:
        if covers_path(claim, path):
            return True
    return False


# ---------------------------------------------------------------------------
# Degenerate claims
# ---------------------------------------------------------------------------


def degenerate_reason(kind: str, path: str) -> Optional[str]:
    """Why this claim cannot be honoured, or ``None`` when it can.

    An empty entry and ``.`` are degenerate for EVERY kind: neither
    names a file, and ``.`` is the project root.

    Beyond that, only DIRECTORY claims are judged.  A file claim that
    names an absolute path or walks out of the project is not a claim on
    the whole tree — it names one file that the containment rules
    elsewhere already refuse — so it keeps its existing behaviour and is
    not refused here.

    A directory claim IS different: "the directory above this one" or
    "the project root" reads as a claim on everything below it, which is
    not what the author wrote and not what the plan can be trusted to
    mean.
    """
    if not path:
        return "the entry names no path"
    if path == ".":
        return "the entry names the project root"
    if kind != CLAIM_DIR:
        return None
    if path.startswith("/"):
        return "the entry is an absolute path"
    if ".." in path.split("/"):
        return "the entry has a '..' segment"
    return None


def degenerate_error(entry: str, reason: str) -> DegenerateClaimError:
    """The refusal for a degenerate directory claim."""
    return DegenerateClaimError(
        f"{DEGENERATE_CLAIM_MESSAGE}: {entry!r} ({reason})"
    )
