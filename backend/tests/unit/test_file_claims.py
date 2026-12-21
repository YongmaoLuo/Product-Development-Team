"""What one ``files_to_modify`` entry claims (2026-12-21).

Why this file exists
--------------------
A task's declaration used to be read as a list of FILE names, and a
directory entry was refused outright.  That left a task that was going
to build a greenfield tree (``backend/app/db/``) with no legal way to
say so: the run failed it as an undeclared write *after* it had done
the work.

``backend/file_claims.py`` is the one place that says what a claim
covers, and this file pins that place — because every gate (the layer
planner, the runtime conflict check, the undeclared-write rule, the
Edit/Write guard, the lock broker and the VP-006 audit) reads it, and
a rule that is wrong in one place is wrong in all of them.

What the rows pin
-----------------
* a directory claim covers the files UNDER it;
* it does NOT cover a sibling that merely shares its prefix — the
  boundary is the path separator;
* a file claim covers exactly one file, and never grows;
* the kind comes from the spelling (a trailing ``/``) OR from the
  filesystem (an entry that resolves to an existing directory);
* a degenerate directory claim — the project root, an empty string, an
  absolute path, a ``..`` segment — is refused with a message that says
  so;
* the canonical form a directory claim travels in keeps its trailing
  ``/``, because that is how the kind survives the flattening a
  canonical path does.
"""

from __future__ import annotations

import sys
from pathlib import Path

import pytest

_BACKEND_DIR = Path(__file__).resolve().parents[2]
if str(_BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(_BACKEND_DIR))

import file_claims  # noqa: E402
from file_claims import (  # noqa: E402
    CLAIM_DIR,
    CLAIM_FILE,
    DegenerateClaimError,
    canonical_declaration,
    classify_entry,
    covers_claim,
    covers_path,
    degenerate_reason,
    dir_probe,
    normalize_entry,
    normalize_path,
    overlaps,
)


# ---------------------------------------------------------------------------
# normalisation
# ---------------------------------------------------------------------------
def test_a_leading_dot_slash_is_the_same_claim():
    assert normalize_entry("./backend/app/db/") == (CLAIM_DIR, "backend/app/db")
    assert normalize_entry("backend//app///db/") == (CLAIM_DIR, "backend/app/db")


def test_a_windows_separator_is_a_posix_separator():
    assert normalize_entry("backend\\app\\db\\x.py") == (
        CLAIM_FILE,
        "backend/app/db/x.py",
    )


def test_normalize_path_keeps_the_trailing_slash():
    """The trailing slash is the EVIDENCE of a directory claim.

    It has to survive normalisation, or the kind rule would have to
    guess from a path that has already lost the one thing that said
    "this is a directory".
    """
    assert normalize_path("backend/app/db/") == "backend/app/db/"


# ---------------------------------------------------------------------------
# coverage
# ---------------------------------------------------------------------------
def test_a_directory_claim_covers_the_files_under_it():
    claim = normalize_entry("backend/app/db/")
    assert covers_path(claim, "backend/app/db/schema.py")
    assert covers_path(claim, "backend/app/db/nested/deep.py")
    assert covers_path(claim, "backend/app/db")


def test_a_directory_claim_does_not_cover_a_sibling_prefix():
    """The boundary is the path separator, not the characters.

    ``backend/app/db2/x.py`` starts with the characters of
    ``backend/app/db`` and is a different directory. A bare-prefix rule
    would authorise a tree the plan never named.
    """
    claim = normalize_entry("backend/app/db/")
    assert not covers_path(claim, "backend/app/db2/x.py")
    assert not covers_path(claim, "backend/app/dbx")


def test_a_file_claim_covers_exactly_one_file():
    claim = normalize_entry("backend/app/db/schema.py")
    assert covers_path(claim, "backend/app/db/schema.py")
    assert not covers_path(claim, "backend/app/db/schema.py.bak")
    assert not covers_path(claim, "backend/app/db/other.py")


def test_a_file_claim_never_covers_a_directory():
    """One file must not grow into a subtree."""
    file_claim = normalize_entry("backend/app/db")
    dir_claim = normalize_entry("backend/app/db/")
    assert not covers_claim(file_claim, dir_claim)
    assert covers_claim(dir_claim, file_claim)


# ---------------------------------------------------------------------------
# overlap
# ---------------------------------------------------------------------------
def test_a_directory_claim_overlaps_a_file_under_it():
    assert overlaps(
        normalize_entry("backend/app/db/"),
        normalize_entry("backend/app/db/schema.py"),
    )


def test_two_different_files_do_not_overlap():
    """Two tasks that touch different files still run in parallel."""
    assert not overlaps(
        normalize_entry("backend/app/db/one.py"),
        normalize_entry("backend/app/db/two.py"),
    )


def test_two_directory_claims_overlap_when_one_is_the_ancestor():
    assert overlaps(
        normalize_entry("backend/app/"),
        normalize_entry("backend/app/db/"),
    )
    assert not overlaps(
        normalize_entry("backend/app/db/"),
        normalize_entry("backend/app/db2/"),
    )


# ---------------------------------------------------------------------------
# the kind rule
# ---------------------------------------------------------------------------
def test_a_trailing_slash_makes_a_directory_claim_without_a_disk():
    kind, _ = classify_entry("backend/app/db/")
    assert kind == CLAIM_DIR


def test_an_existing_directory_is_a_claim_even_without_the_slash(tmp_path):
    """``backend/app/models`` names a directory; that is a subtree claim.

    The trailing slash is not the only way to say "directory", and a
    plan author should not have to know that.
    """
    (tmp_path / "backend" / "app" / "models").mkdir(parents=True)
    probe = dir_probe(tmp_path)
    kind, path = classify_entry("backend/app/models", is_existing_dir=probe)
    assert kind == CLAIM_DIR
    assert path == "backend/app/models"


def test_a_path_that_is_not_a_directory_stays_a_file_claim(tmp_path):
    (tmp_path / "backend").mkdir(parents=True)
    (tmp_path / "backend" / "app.py").write_text("x", encoding="utf-8")
    probe = dir_probe(tmp_path)
    kind, _ = classify_entry("backend/app.py", is_existing_dir=probe)
    assert kind == CLAIM_FILE


def test_a_greenfield_directory_claim_needs_no_disk():
    """The directory does not exist yet, and the claim is still valid.

    This is the whole point of the trailing-slash rule: a task that is
    about to CREATE ``backend/app/db/`` cannot be asked whether it
    exists.
    """
    kind, path = classify_entry("backend/app/db/")
    assert kind == CLAIM_DIR
    assert path == "backend/app/db"


# ---------------------------------------------------------------------------
# degenerate claims
# ---------------------------------------------------------------------------
@pytest.mark.parametrize(
    "entry",
    ["", ".", "./", "/", "/etc/passwd/", "backend/../", "../outside/"],
)
def test_a_degenerate_directory_claim_is_refused(entry):
    """The project root is not a claim; it is everything, which is nothing.

    Each of these would widen one task's claim to the whole workspace.
    The refusal says what is wrong, in the words the plan author reads.
    """
    kind, path = normalize_entry(entry)
    reason = degenerate_reason(kind, path)
    assert reason is not None, f"{entry!r} was accepted as a claim"
    error = file_claims.degenerate_error(entry, reason)
    assert isinstance(error, DegenerateClaimError)
    assert "目录声明不能是项目根" in str(error)


def test_the_degenerate_message_names_the_project_root():
    error = file_claims.degenerate_error(".", "the entry names the project root")
    assert "目录声明不能是项目根" in str(error)
    assert "the entry names the project root" in str(error)


def test_an_ordinary_claim_is_not_degenerate():
    kind, path = normalize_entry("backend/app/db/")
    assert degenerate_reason(kind, path) is None


# ---------------------------------------------------------------------------
# the canonical form
# ---------------------------------------------------------------------------
def test_a_directory_claim_keeps_its_trailing_slash_in_canonical_form():
    """The kind has to survive the flattening.

    The broker keys a lock by the realpath, which eats the trailing
    slash — so the canonical declaration is where the kind travels.
    """
    assert canonical_declaration("backend/app/db/") == "backend/app/db/"
    assert canonical_declaration("backend/app/db/schema.py") == (
        "backend/app/db/schema.py"
    )


def test_the_canonical_form_of_a_dir_claim_is_still_a_dir_claim():
    canonical = canonical_declaration("backend/app/db/")
    kind, path = normalize_entry(canonical)
    assert kind == CLAIM_DIR
    assert path == "backend/app/db"
