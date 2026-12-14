"""Unit tests for the deterministic banned-region fallback.

Why this exists
---------------
The repair prompt asks the model to *judge* whether a proposed fix
crosses one of the plan's own constraints, and the answer comes back as
the structured ``intent_check`` block (see
``test_repair_intent_check_parse.py``). A judgement is only as good as
the model's reading of the constraint — and a model that answers
``violates=false`` for a fix that rewrites a whole Rust crate is not
distinguishable, downstream, from a model that read the constraint
correctly and found no conflict.

So the constraint is re-read *deterministically* as well: the plan's own
constraint sentences are mined for the regions they put off limits
(``src/``, ``api/``, ``web-frontend``, "Rust"), and any file the
repair wants to touch is checked against those regions — by path
segment for a directory, by the shape of the code for a language.
The judgement stays the primary signal; this is the floor under it.

The operator's alias table
---------------------------
"Rust" names a language; the directory that holds this project's Rust
code is the deployment's own business, and the generic matcher cannot
know it. So the table that maps one onto the other lives in a file the
operator owns (``<config dir>/language_region_aliases.yaml``), the same
way ``provider_routing.yaml`` does. With a table, "不碰 Rust" names the
*directory* and is matched by path segment; without one, it stays the
language tag and is matched by the shape of the code.

The table therefore names one deployment's directories, which is why
this file carries a **placeholder** (``demo_rs``) rather than a real
directory name, and why every test here points the lookup at a
temporary file: the committed tests must not depend on the machine
they run on.

What is pinned here
-------------------
* the worked example — one constraint sentence yields four regions;
* the alias table turns the language name into the operator's
  directory, case-insensitively, and the region is then matched by
  path segment rather than by the language-shape rule;
* without a table, the language tag is kept and the language-shape
  rule still applies;
* a bare (unquoted) ``xxx-yyy`` / ``xxx_yyy`` identifier is a region too;
* a path hits a region when the region's segments appear consecutively
  in the path, so a subdirectory hits its parent region;
* ``normalise_declared_files`` drops absolute paths and ``..``
  traversal and collapses duplicates — the same filter the repair task
  assembler has always applied, now a named function.

No network / database — pure in-process unit tests.
"""
from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest


_BACKEND_DIR = Path(__file__).resolve().parent.parent.parent
if str(_BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(_BACKEND_DIR))

import repair_generator as rg  # noqa: E402


#: The sentence the task brief uses as its worked example.
EXAMPLE_INTENT = [
    "只改 Python（`src/`、`api/`）与 `web-frontend`；不碰 Rust"
]

#: The placeholder the alias table maps the language onto. A placeholder,
#: not a real directory: the table names one deployment's folders, so a
#: committed test must not carry one.
PLACEHOLDER_CRATE_DIR = "demo_rs"

#: The environment variable the implementation reads the table path from.
#: Spelled out here so the fixtures can point the lookup away from the
#: operator's own table without depending on the implementation's
#: constant — and so the name itself is pinned by a test.
ALIASES_ENV = "PDT_LANGUAGE_REGION_ALIASES_FILE"


# ---------------------------------------------------------------------------
# Harness
# ---------------------------------------------------------------------------


def _clear_alias_cache() -> None:
    """Drop the cached table, if the implementation caches one."""
    clear = getattr(rg, "clear_language_region_aliases_cache", None)
    if callable(clear):
        clear()


@pytest.fixture(autouse=True)
def isolated_alias_table(tmp_path, monkeypatch):
    """Keep the operator's own alias table out of these tests.

    The table lives in the gitignored config directory, so on a
    developer machine it *is* there — and a test that asserted on the
    extracted regions would then depend on the machine it runs on.
    Every test here therefore points the lookup at a path that does not
    exist; the tests that want a table write their own.
    """
    monkeypatch.setenv(
        ALIASES_ENV,
        str(tmp_path / "absent-language-region-aliases.yaml"),
    )
    _clear_alias_cache()
    yield
    _clear_alias_cache()


@pytest.fixture
def alias_table(tmp_path, monkeypatch):
    """Write an alias table and point the lookup at it.

    Returns a callable. ``alias_table({"rust": "demo_rs"})`` writes a
    yaml table; ``alias_table(text="...")`` writes the text verbatim
    (for the malformed cases); ``alias_table(filename="...json")``
    writes json instead of yaml.
    """
    def _write(mapping=None, text=None, filename="language_region_aliases.yaml"):
        target = tmp_path / filename
        if text is None:
            text = "".join(
                f"{key}: {value}\n" for key, value in (mapping or {}).items()
            )
        target.write_text(text, encoding="utf-8")
        monkeypatch.setenv(ALIASES_ENV, str(target))
        _clear_alias_cache()
        return target

    return _write


# ---------------------------------------------------------------------------
# _extract_banned_regions
# ---------------------------------------------------------------------------


def test_language_alias_replaces_the_language_tag(alias_table):
    """The operator's table says which directory holds the code."""
    alias_table({"rust": PLACEHOLDER_CRATE_DIR})

    regions = rg._extract_banned_regions(["不碰 Rust"])

    assert regions == [PLACEHOLDER_CRATE_DIR]


def test_language_alias_is_matched_case_insensitively(alias_table):
    """The language name is capitalised freely in plan material."""
    alias_table({"rust": PLACEHOLDER_CRATE_DIR})

    for spelling in ("Rust", "rust", "RUST"):
        regions = rg._extract_banned_regions([f"不碰 {spelling} 代码"])

        assert regions == [PLACEHOLDER_CRATE_DIR], spelling


def test_language_alias_survives_the_full_stop(alias_table):
    """The full stop that closes the sentence is not part of the name."""
    alias_table({"rust": PLACEHOLDER_CRATE_DIR})

    regions = rg._extract_banned_regions(["不碰 Rust."])

    assert regions == [PLACEHOLDER_CRATE_DIR]


def test_language_without_an_alias_stays_a_language_region():
    """A deployment with no table keeps the language-shape fallback."""
    regions = rg._extract_banned_regions(["不碰 Rust"])

    assert regions == ["rust"]


def test_backticked_and_path_tokens_extracted(alias_table):
    """The worked example yields exactly four regions, in order."""
    alias_table({"rust": PLACEHOLDER_CRATE_DIR})

    assert rg._extract_banned_regions(EXAMPLE_INTENT) == [
        "src",
        "api",
        "web-frontend",
        PLACEHOLDER_CRATE_DIR,
    ]


def test_bare_identifier_extracted():
    """A hyphenated identifier is a region even without backticks."""
    regions = rg._extract_banned_regions(["不要动 web-frontend 的代码"])

    assert "web-frontend" in regions


def test_underscored_identifier_extracted():
    """An underscored identifier is a region even without backticks."""
    regions = rg._extract_banned_regions(["不要动 engine_rs 目录"])

    assert "engine_rs" in regions


def test_plain_word_is_not_a_region():
    """A bare word names no region — "Python" alone is not a path."""
    regions = rg._extract_banned_regions(["只改 Python"])

    assert regions == []


def test_path_token_extracted_without_backticks():
    """A token carrying a slash is a region on its own."""
    regions = rg._extract_banned_regions(["不要改 src/ 下的任何文件"])

    assert "src" in regions


def test_trailing_slash_stripped():
    """The trailing slash is dropped before the region is used."""
    regions = rg._extract_banned_regions(["不要改 `api/` 目录"])

    assert regions == ["api"]


def test_empty_text_yields_no_regions():
    """Nothing in, nothing out."""
    assert rg._extract_banned_regions([]) == []
    assert rg._extract_banned_regions([""]) == []
    assert rg._extract_banned_regions(["   "]) == []
    assert rg._extract_banned_regions(None) == []


def test_regions_deduplicated_preserving_order():
    """The same region twice is kept once, at its first place."""
    regions = rg._extract_banned_regions([
        "不碰 `src/`；不改 `api/`；再次别动 `src/`",
    ])

    assert regions == ["src", "api"]


def test_language_alias_and_the_directory_are_separate_regions(alias_table):
    """"Rust" and a directory named in the same breath are two regions.

    The language is not a directory: "不碰 Rust" puts every Rust file
    off limits, and naming a directory besides it puts that directory
    off limits too. Neither swallows the other.
    """
    alias_table({"rust": PLACEHOLDER_CRATE_DIR})

    regions = rg._extract_banned_regions([
        "不碰 Rust（`engine_rs/`）",
    ])

    assert regions == [PLACEHOLDER_CRATE_DIR, "engine_rs"]


# ---------------------------------------------------------------------------
# The alias table itself
# ---------------------------------------------------------------------------


def test_alias_table_env_var_name_is_public():
    """The override is part of the module's surface."""
    assert getattr(rg, "LANGUAGE_REGION_ALIASES_ENV", None) == ALIASES_ENV


def test_alias_table_is_read_from_the_config_directory(tmp_path, monkeypatch):
    """The documented location: <config dir>/language_region_aliases.yaml."""
    monkeypatch.delenv(ALIASES_ENV, raising=False)
    monkeypatch.setenv("PDT_CONFIG_DIR", str(tmp_path))
    (tmp_path / "language_region_aliases.yaml").write_text(
        f"rust: {PLACEHOLDER_CRATE_DIR}\n", encoding="utf-8",
    )
    _clear_alias_cache()

    assert rg.load_language_region_aliases() == {
        "rust": PLACEHOLDER_CRATE_DIR,
    }


def test_alias_table_falls_back_to_json(tmp_path, monkeypatch):
    """A deployment whose config tooling writes json is served too."""
    monkeypatch.delenv(ALIASES_ENV, raising=False)
    monkeypatch.setenv("PDT_CONFIG_DIR", str(tmp_path))
    (tmp_path / "language_region_aliases.json").write_text(
        json.dumps({"rust": PLACEHOLDER_CRATE_DIR}), encoding="utf-8",
    )
    _clear_alias_cache()

    assert rg.load_language_region_aliases() == {
        "rust": PLACEHOLDER_CRATE_DIR,
    }


def test_missing_alias_table_is_an_empty_table():
    """No table configured means no table — never an exception."""
    assert rg.load_language_region_aliases() == {}


def test_broken_alias_table_is_an_empty_table(alias_table):
    """A malformed table never crashes the matcher."""
    alias_table(text="rust: [unclosed\n")

    assert rg.load_language_region_aliases() == {}


def test_alias_table_that_is_not_a_mapping_is_empty(alias_table):
    """A document that is not a mapping names no language."""
    alias_table(text="- one\n- two\n")

    assert rg.load_language_region_aliases() == {}


def test_alias_table_entry_without_a_value_is_skipped(alias_table):
    """An entry with no directory names no language."""
    alias_table(text="rust:\npython: somewhere\n")

    assert rg.load_language_region_aliases() == {"python": "somewhere"}


def test_alias_table_keys_are_lower_cased(alias_table):
    """The key is matched case-insensitively, so it is folded on load."""
    alias_table(text="Rust: demo_rs\n")

    assert rg.load_language_region_aliases() == {"rust": "demo_rs"}


# ---------------------------------------------------------------------------
# _path_hits_region
# ---------------------------------------------------------------------------


def test_path_hits_region_by_segment():
    """A file below the region hits it — the region is a path prefix."""
    assert rg._path_hits_region("engine_rs/src/signals.rs", "engine_rs") is True
    assert rg._path_hits_region("backend/src/main.py", "src") is True
    assert rg._path_hits_region("engine_rs/src/signals.rs", "src") is True


def test_path_misses_unrelated_region():
    """A path that does not carry the region does not hit it."""
    assert rg._path_hits_region("backend/main.py", "src") is False
    assert rg._path_hits_region("backend/main.py", "engine_rs") is False


def test_path_hits_region_needs_consecutive_segments():
    """The region's segments have to be adjacent in the path."""
    assert rg._path_hits_region("a/src/b/api.py", "src/api") is False
    assert rg._path_hits_region("a/src/api/b.py", "src/api") is True


def test_path_hits_region_on_an_empty_pair():
    """Nothing to compare means no hit."""
    assert rg._path_hits_region("", "src") is False
    assert rg._path_hits_region("src/app.py", "") is False


def test_aliased_region_matches_by_path_segment(alias_table):
    """An aliased language is a directory: the path segment decides."""
    alias_table({"rust": PLACEHOLDER_CRATE_DIR})

    assert rg._path_hits_region(
        f"{PLACEHOLDER_CRATE_DIR}/src/signals.rs", PLACEHOLDER_CRATE_DIR,
    ) is True
    assert rg._path_hits_region(
        "backend/routes/plans.py", PLACEHOLDER_CRATE_DIR,
    ) is False


def test_aliased_region_is_not_matched_by_language_shape(alias_table):
    """The language-shape rule does not apply to an aliased region.

    The alias names the directory that holds the code, so a Rust file
    somewhere else in the tree is not that directory.
    """
    alias_table({"rust": PLACEHOLDER_CRATE_DIR})

    regions = rg._extract_banned_regions(["不碰 Rust"])

    assert regions == [PLACEHOLDER_CRATE_DIR]
    assert rg._path_hits_region("crates/core/src/lib.rs", regions[0]) is False


# ---------------------------------------------------------------------------
# _path_hits_region — language regions
# ---------------------------------------------------------------------------


def test_language_region_matches_rs_file():
    """A ``.rs`` file is Rust code, whatever the project calls it."""
    assert rg._path_hits_region("crates/core/src/lib.rs", "rust") is True


def test_language_region_matches_cargo_manifest():
    """A Cargo manifest is Rust code too."""
    assert rg._path_hits_region("engine_rs/Cargo.toml", "rust") is True


def test_language_region_matches_crate_directory():
    """A crate directory (a segment ending in ``_rs``) is Rust code."""
    assert rg._path_hits_region("engine_rs/src/signals.rs", "rust") is True


def test_language_region_does_not_match_unrelated_file():
    """A file that is not Rust code does not hit the Rust region."""
    assert rg._path_hits_region("backend/routes/plans.py", "rust") is False


# ---------------------------------------------------------------------------
# normalise_declared_files
# ---------------------------------------------------------------------------


def test_normalise_declared_files_filters_absolute_and_parent():
    """Absolute paths and ``..`` traversal are dropped; duplicates collapse."""
    raw = [
        "src/app.py",
        "/etc/passwd",
        "../escape.py",
        "a/../../b.py",
        "src/app.py",
        "   ",
        "backend/api/x.py",
    ]

    assert rg.normalise_declared_files(raw) == [
        "src/app.py",
        "backend/api/x.py",
    ]


def test_normalise_declared_files_accepts_a_bare_string():
    """A single string is one entry, not a sequence of characters."""
    assert rg.normalise_declared_files("src/app.py") == ["src/app.py"]


def test_normalise_declared_files_of_a_non_list_is_empty():
    """A shape that is not a scope carries no scope."""
    assert rg.normalise_declared_files(None) == []
    assert rg.normalise_declared_files({"a": 1}) == []
    assert rg.normalise_declared_files([None, 7]) == []


def test_normalise_declared_files_keeps_the_first_occurrence_order():
    """Order follows the input, not the alphabet."""
    assert rg.normalise_declared_files(["b.py", "a.py", "b.py"]) == [
        "b.py",
        "a.py",
    ]


# ---------------------------------------------------------------------------
# _constraint_for_region
# ---------------------------------------------------------------------------


def test_constraint_for_region_finds_the_sentence(alias_table):
    """The sentence that names the region is the one reported."""
    alias_table({"rust": PLACEHOLDER_CRATE_DIR})

    constraint = rg._constraint_for_region(
        PLACEHOLDER_CRATE_DIR, EXAMPLE_INTENT,
    )

    assert constraint == EXAMPLE_INTENT[0]


def test_constraint_for_region_finds_a_plain_name():
    """A region named without backticks is still located."""
    constraint = rg._constraint_for_region("src", ["不要改 src 目录"])

    assert constraint == "不要改 src 目录"


def test_constraint_for_region_of_an_unknown_region_is_empty():
    """No sentence names it, so there is nothing to report."""
    assert rg._constraint_for_region("nowhere", EXAMPLE_INTENT) == ""
    assert rg._constraint_for_region("", EXAMPLE_INTENT) == ""


if __name__ == "__main__":  # pragma: no cover - manual run helper
    raise SystemExit(pytest.main([__file__, "-v"]))
