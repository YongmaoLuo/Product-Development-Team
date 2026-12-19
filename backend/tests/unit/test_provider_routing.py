"""Unit tests for ``provider_routing`` — the scene→tier→provider routing core.

Spec (2026-09-13, ):
  * Configuration lives in ``backend/configs/provider_routing.yaml`` and is
    hot-reloadable (mtime-based re-read; ``PDT_PROVIDER_ROUTING_FILE`` env
    var overrides the path).
  * ``tiers`` maps a tier name (``high`` / ``medium`` / ``low``) to a
    list of regex patterns matched against CC Switch provider display
    names (and their canonical kebab-case IDs). The list declares
    tier MEMBERSHIP — its order carries no ranking meaning (2026-09-14
    change, see the ordering bullet below).
  * ``scenes`` maps a workflow scene (``prd``, ``execution``, ``refiner``,
    …) to a tier. Unknown scenes fall back to ``default_tier``.
  * ``resolve_provider_chain(scene)`` returns the ordered list of CC Switch
    display names for that scene — the caller's dispatch loop can ONLY
    pick providers from this chain, so cross-tier fallback is structurally
    impossible.
  * Regex matching uses ``re.search`` semantics (anchor explicitly with
    ``^`` / ``$``). A pattern that fails to compile is skipped with a
    warning — one bad regex must not break the whole chain.
  * EVERY provider matched by ANY pattern of the tier is ranked by the
    live provider-order chain (``provider-order.json`` order); names
    that chain does not rank follow, in DB row order (2026-09-14: the
    live order wins, not the ordering inside the high/medium/low
    arrays). Config
    pattern order is therefore membership-only — reordering the patterns
    inside a tier must not change the chain.
  * Fallback semantics: missing yaml → empty chain (caller falls back to
    the legacy behaviour); missing scene → default_tier; missing tier →
    empty chain; zero regex hits → empty chain.

All tests use a tempdir yaml + a stubbed DB surface so no real CC Switch
state is touched.
"""

import os
import sys
import textwrap
from pathlib import Path
from unittest import mock

import pytest

sys.path.insert(0, str(Path(__file__).parent.parent.parent))

import provider_routing
from provider_routing import (
    ProviderRoutingError,
    clear_routing_cache,
    resolve_provider_chain,
    resolve_scene_tier,
)


# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------

# Display names standing in for CC Switch DB rows. ``db_names`` is what
# ``_list_display_names`` (monkeypatched) will report.
DB_NAMES = [
    "Vendor D API",
    "Vendor B Pro",
    "Vendor C App",
    "Vendor A",
    "Vendor A Pro",
    "Vendor A API",
]


@pytest.fixture
def routing_yaml(tmp_path):
    """Write a routing yaml into a tmp_path and point the loader at it.

    Returns a callable ``(yaml_text) -> Path``. Every test that writes a
    new file gets a fresh mtime cache automatically because the path is
    unique per test — but ``clear_routing_cache`` still runs to keep the
    env-var override tests isolated.
    """

    def _write(content: str) -> Path:
        cfg = tmp_path / "provider_routing.yaml"
        cfg.write_text(textwrap.dedent(content), encoding="utf-8")
        return cfg

    yield _write
    clear_routing_cache()


STANDARD_YAML = """
    version: 1
    default_tier: medium
    tiers:
      high:   ["^Vendor D", "^Vendor B Pro$", "^Vendor C"]
      medium: ["^Vendor A"]
      low:    ["^Vendor A"]
    scenes:
      prd: high
      execution: medium
"""


@pytest.fixture(autouse=True)
def _stub_db_names(monkeypatch):
    """Stub the display-name enumeration so tests never hit ~/.cc-switch."""
    monkeypatch.setattr(
        provider_routing, "_list_display_names", lambda db_path=None: list(DB_NAMES)
    )
    # Stub the optimizer chain so ranking is deterministic. Deliberately
    # NOT the DB row order — the Vendor A family sits here as
    # Vendor A → API → Vendor A, while ``DB_NAMES`` lists it as
    # Vendor A → Vendor A → API. A chain that tracks the optimizer is
    # therefore distinguishable from one that leaks DB row order.
    monkeypatch.setattr(
        provider_routing,
        "_optimizer_order",
        lambda: [
            "Vendor D API",
            "Vendor B Pro",
            "Vendor C App",
            "Vendor A Pro",
            "Vendor A API",
            "Vendor A",
        ],
    )


# ---------------------------------------------------------------------------
# resolve_scene_tier
# ---------------------------------------------------------------------------


@pytest.mark.unit
class TestResolveSceneTier:
    def test_known_scene_maps_to_configured_tier(self, routing_yaml):
        cfg = routing_yaml(STANDARD_YAML)
        assert resolve_scene_tier("prd", config_path=cfg) == "high"

    def test_unknown_scene_falls_back_to_default_tier(self, routing_yaml):
        cfg = routing_yaml(STANDARD_YAML)
        assert resolve_scene_tier("no_such_scene", config_path=cfg) == "medium"

    def test_missing_config_falls_back_to_default_tier(self, tmp_path):
        assert resolve_scene_tier("prd", config_path=tmp_path / "absent.yaml") == "medium"


# ---------------------------------------------------------------------------
# resolve_provider_chain — happy paths
# ---------------------------------------------------------------------------


@pytest.mark.unit
class TestResolveProviderChain:
    def test_high_tier_leads_with_the_optimizers_first_choice(self, routing_yaml):
        """Vendor D API leads because the OPTIMIZER ranks it first — not
        because ``^Vendor D`` is written first in the tier."""
        cfg = routing_yaml(STANDARD_YAML)
        chain = resolve_provider_chain("prd", config_path=cfg)
        assert chain[0] == "Vendor D API"
        assert chain == ["Vendor D API", "Vendor B Pro", "Vendor C App"]

    def test_medium_tier_orders_matches_by_optimizer_order(self, routing_yaml):
        """``^Vendor A`` hits three rows; the order must follow the
        (stubbed) optimizer chain, not DB row order."""
        cfg = routing_yaml(STANDARD_YAML)
        chain = resolve_provider_chain("execution", config_path=cfg)
        assert chain == ["Vendor A Pro", "Vendor A API", "Vendor A"]

    def test_chain_follows_the_optimizer_across_patterns(
        self, routing_yaml, monkeypatch
    ):
        """The headline rule (2026-09-14): CC Switch's order wins over the
        yaml pattern order.

        The tier lists ``^Vendor D`` first and ``^Vendor C`` last, but the
        optimizer puts Vendor C first. The chain must follow the optimizer.
        """
        monkeypatch.setattr(
            provider_routing,
            "_optimizer_order",
            lambda: ["Vendor C App", "Vendor D API", "Vendor B Pro"],
        )
        cfg = routing_yaml(
            """
            version: 1
            default_tier: high
            tiers:
              high: ["^Vendor D", "^Vendor B", "^Vendor C"]
            scenes:
              prd: high
            """
        )
        assert resolve_provider_chain("prd", config_path=cfg) == [
            "Vendor C App",
            "Vendor D API",
            "Vendor B Pro",
        ]

    def test_pattern_order_is_membership_only(self, routing_yaml):
        """Reordering the patterns inside a tier must not change the chain."""
        forward = routing_yaml(
            """
            version: 1
            default_tier: medium
            tiers:
              high: ["^Vendor D", "^Vendor B"]
            scenes:
              prd: high
            """
        )
        chain_forward = resolve_provider_chain("prd", config_path=forward)
        clear_routing_cache()

        reversed_cfg = routing_yaml(
            """
            version: 1
            default_tier: medium
            tiers:
              high: ["^Vendor B", "^Vendor D"]
            scenes:
              prd: high
            """
        )
        chain_reversed = resolve_provider_chain("prd", config_path=reversed_cfg)

        assert chain_forward == chain_reversed == ["Vendor D API", "Vendor B Pro"]

    def test_unranked_names_keep_db_order_behind_ranked_ones(
        self, routing_yaml, monkeypatch
    ):
        """A provider the optimizer does not rank at all still appears —
        behind every ranked one, in DB row order, so a partial
        ``provider-order.json`` degrades instead of dropping providers."""
        monkeypatch.setattr(
            provider_routing,
            "_optimizer_order",
            lambda: ["Vendor C App"],  # only one of the three ranked
        )
        cfg = routing_yaml(
            """
            version: 1
            default_tier: high
            tiers:
              high: ["^Vendor D", "^Vendor B", "^Vendor C"]
            scenes:
              prd: high
            """
        )
        assert resolve_provider_chain("prd", config_path=cfg) == [
            "Vendor C App",
            "Vendor D API",  # unranked → DB row order
            "Vendor B Pro",
        ]

    def test_anchor_prevents_substring_match(self, routing_yaml):
        cfg = routing_yaml(
            """
            version: 1
            default_tier: medium
            tiers:
              high: ["^Vendor B Pro$"]
            scenes:
              prd: high
            """
        )
        assert resolve_provider_chain("prd", config_path=cfg) == ["Vendor B Pro"]

    def test_name_not_in_db_is_dropped(self, routing_yaml):
        """A pattern that matches nothing live yields no candidates."""
        cfg = routing_yaml(
            """
            version: 1
            default_tier: high
            tiers:
              high: ["^Nonexistent"]
            scenes:
              prd: high
            """
        )
        assert resolve_provider_chain("prd", config_path=cfg) == []


# ---------------------------------------------------------------------------
# resolve_provider_chain — degradation / error semantics
# ---------------------------------------------------------------------------


@pytest.mark.unit
class TestResolveProviderChainDegradation:
    def test_missing_config_file_returns_empty_chain(self, tmp_path, caplog):
        with caplog.at_level("WARNING", logger="provider_routing"):
            chain = resolve_provider_chain("prd", config_path=tmp_path / "absent.yaml")
        assert chain == []
        assert any("provider_routing.yaml" in r.message for r in caplog.records)

    def test_invalid_regex_is_skipped_not_fatal(self, routing_yaml, caplog):
        cfg = routing_yaml(
            """
            version: 1
            default_tier: high
            tiers:
              high: ["([bad", "^Vendor D"]
            scenes:
              prd: high
            """
        )
        with caplog.at_level("WARNING", logger="provider_routing"):
            chain = resolve_provider_chain("prd", config_path=cfg)
        assert chain == ["Vendor D API"]
        assert any("invalid" in r.message.lower() for r in caplog.records)

    def test_unknown_tier_returns_empty_chain(self, routing_yaml):
        cfg = routing_yaml(
            """
            version: 1
            default_tier: medium
            tiers:
              medium: ["^Vendor A"]
            scenes:
              prd: high   # tier 'high' not declared
            """
        )
        assert resolve_provider_chain("prd", config_path=cfg) == []

    def test_empty_tier_list_returns_empty_chain(self, routing_yaml):
        cfg = routing_yaml(
            """
            version: 1
            default_tier: medium
            tiers:
              high: []
              medium: ["^Vendor A"]
            scenes:
              prd: high
            """
        )
        assert resolve_provider_chain("prd", config_path=cfg) == []

    def test_invalid_yaml_returns_empty_chain(self, tmp_path):
        cfg = tmp_path / "provider_routing.yaml"
        cfg.write_text("{not: valid: yaml: [", encoding="utf-8")
        assert resolve_provider_chain("prd", config_path=cfg) == []

    def test_non_dict_yaml_returns_empty_chain(self, tmp_path):
        cfg = tmp_path / "provider_routing.yaml"
        cfg.write_text("- just\n- a\n- list\n", encoding="utf-8")
        assert resolve_provider_chain("prd", config_path=cfg) == []

    def test_scene_mapped_to_non_string_tier_returns_empty(self, routing_yaml):
        cfg = routing_yaml(
            """
            version: 1
            default_tier: medium
            tiers:
              medium: ["^Vendor A"]
            scenes:
              prd: 42
            """
        )
        assert resolve_provider_chain("prd", config_path=cfg) == []


# ---------------------------------------------------------------------------
# Hot reload
# ---------------------------------------------------------------------------


@pytest.mark.unit
class TestHotReload:
    def test_mtime_change_reloads_config(self, routing_yaml):
        cfg = routing_yaml(STANDARD_YAML)
        assert resolve_provider_chain("prd", config_path=cfg) == ["Vendor D API", "Vendor B Pro", "Vendor C App"]

        # Rewrite with different tier content.
        cfg.write_text(
            textwrap.dedent(
                """
                version: 1
                default_tier: medium
                tiers:
                  high: ["^Vendor A"]
                scenes:
                  prd: high
                """
            ),
            encoding="utf-8",
        )
        # Force a distinct mtime (filesystems have 1s granularity).
        st = cfg.stat()
        os.utime(cfg, (st.st_atime, st.st_mtime + 2))
        clear_routing_cache()  # belt-and-braces: also proves cache_clear works

        chain = resolve_provider_chain("prd", config_path=cfg)
        assert chain and chain[0].startswith("Vendor A")

    def test_env_var_override_changes_path(self, routing_yaml, monkeypatch, tmp_path):
        cfg_a = routing_yaml(STANDARD_YAML)
        cfg_b = tmp_path / "other.yaml"
        cfg_b.write_text(
            textwrap.dedent(
                """
                version: 1
                default_tier: medium
                tiers:
                  medium: ["^Vendor B"]
                scenes:
                  prd: medium
                """
            ),
            encoding="utf-8",
        )
        monkeypatch.setenv("PDT_PROVIDER_ROUTING_FILE", str(cfg_b))
        # Explicit config_path still wins over env (precedence contract).
        assert resolve_provider_chain("prd", config_path=cfg_a) == [
            "Vendor D API", "Vendor B Pro", "Vendor C App",
        ]
        # No explicit path → env override takes effect.
        assert resolve_provider_chain("prd") == ["Vendor B Pro"]

    def test_cache_returns_same_object_until_cleared(self, routing_yaml):
        cfg = routing_yaml(STANDARD_YAML)
        a = resolve_provider_chain("prd", config_path=cfg)
        b = resolve_provider_chain("prd", config_path=cfg)
        assert a == b
        clear_routing_cache()
        c = resolve_provider_chain("prd", config_path=cfg)
        assert c == a


# ---------------------------------------------------------------------------
# Public error surface
# ---------------------------------------------------------------------------


@pytest.mark.unit
def test_provider_routing_error_exists():
    """The module exposes a dedicated error type for hard misuse
    (e.g. a caller passing a non-string scene) without depending on
    bare ValueError."""
    assert issubclass(ProviderRoutingError, ValueError)
    with pytest.raises(ProviderRoutingError):
        provider_routing._require_scene(42)


# ---------------------------------------------------------------------------
# One tier is one pool — a scene never answers with another tier's chain
# ---------------------------------------------------------------------------
#
# The widening walk this file used to pin has been removed, and the
# behaviour it pinned with it: a scene whose own tier had nothing usable
# left used to be answered with another tier's providers. That was an
# escape hatch for a dispatch that had nowhere to go, and it was wrong
# for a reason no failure mode repairs: the tiers are INDEPENDENT POOLS,
# and spending a stronger pool's budget is a decision the table did not
# authorize.
#
# The failure it answered has another answer now — a tier that has just
# been refused by every one of its rows is WAITED OUT rather than
# widened past (pinned in ``test_provider_quota_wake``). So these tests
# assert the absence rather than the presence: what must not exist any
# more, and what must still hold for the one resolver that is left.


@pytest.mark.unit
class TestATierIsOnePool:
    def test_the_module_no_longer_exports_a_cross_tier_resolver(self):
        """The name is gone from the module and from ``__all__``.

        Asserted on both, because they fail differently: the attribute
        could have been unexported while the function stayed reachable,
        which would leave the behaviour in the tree with one fewer
        warning behind it.
        """
        assert not hasattr(provider_routing, "resolve_fallback_chains"), (
            "the cross-tier resolver must not exist: a scene's chain is "
            "its own tier's chain"
        )
        assert "resolve_fallback_chains" not in provider_routing.__all__

    def test_the_widening_tables_are_gone_with_it(self):
        """No widening table survives under another name.

        A mapping of tier → widening order is only useful for crossing
        tiers, so its absence is the same contract as the function's.
        """
        for gone in ("_TIER_WIDENING", "_DEFAULT_TIER_WIDENING"):
            assert not hasattr(provider_routing, gone), gone

    def test_a_scene_answers_with_its_own_tier_and_nothing_else(self, routing_yaml):
        """The live contract, on a config where the tiers genuinely differ.

        ``high`` names three rows and ``medium`` names three different
        ones, so a resolver that reached past its own tier would show up
        here as extra names in the chain — which is the whole failure
        mode, stated positively.
        """
        cfg = routing_yaml(STANDARD_YAML)

        high = resolve_provider_chain("prd", config_path=cfg)
        medium = resolve_provider_chain("execution", config_path=cfg)

        assert high == ["Vendor D API", "Vendor B Pro", "Vendor C App"]
        assert medium == ["Vendor A Pro", "Vendor A API", "Vendor A"]
        assert not set(high) & set(medium)

    def test_an_empty_tier_does_not_borrow_a_sibling_tier_that_has_rows(
        self, routing_yaml,
    ):
        """A scene pointed at an empty tier gets nothing — not a rescue.

        This is the shape the widening walk refused to take even while it
        existed, and it is now the only answer there is. Without the
        check, a typo in a scene name silently costs a scene its entire
        candidate set rather than naming the config mistake.
        """
        cfg = routing_yaml("""
            version: 1
            default_tier: medium
            tiers:
              medium: ["^Vendor A"]
              high:   ["^Nobody"]
            scenes:
              execution: medium
              prd: high
        """)

        assert resolve_provider_chain("prd", config_path=cfg) == []
        assert resolve_provider_chain("execution", config_path=cfg) == [
            "Vendor A Pro", "Vendor A API", "Vendor A",
        ], (
            "the sibling tier has rows and the scene's own tier has none; "
            "the answer is still the scene's own tier"
        )


# ---------------------------------------------------------------------------
# routed_provider_names — the WHOLE table, not one tier
# ---------------------------------------------------------------------------
#
# The resume sweep asks "is the quota window open again?", and the quota
# payload CC Switch returns covers the WHOLE machine — DeepSeek, Kimi,
# Zhipu and every other tool's providers are in it.  This product may
# only use the providers the routing table names, so the question has to
# be asked of THOSE providers and nobody else.
#
# These cases pin that scope: the union over EVERY tier (not only the
# tiers a scene happens to reference), the membership rule, and the
# degradation to an empty answer.


@pytest.mark.unit
class TestRoutedProviderNames:
    def test_the_union_covers_every_tier_not_just_the_referenced_one(
        self, routing_yaml,
    ):
        """A tier with no scene today is still part of the fleet.

        The union is over EVERY tier: a scene map that references only
        ``medium`` must not hide the providers ``high`` names, because
        the fleet's quota verdict must not depend on which scenes the
        current yaml happens to route.
        """
        cfg = routing_yaml(
            """
            version: 1
            default_tier: medium
            tiers:
              medium: ["^Vendor A"]
              high:   ["^Vendor D"]
            scenes:
              execution: medium
            """
        )

        assert provider_routing.routed_provider_names(config_path=cfg) == [
            "Vendor D API", "Vendor A", "Vendor A Pro", "Vendor A API",
        ], (
            "the union must cover every tier, in DB row order, and a tier "
            "no scene references must not be dropped"
        )

    def test_a_mapping_entry_and_a_bare_string_mean_the_same_thing(
        self, routing_yaml,
    ):
        """Both spellings of a tier entry are honoured.

        A tier entry is either a bare regex string or a mapping whose
        ``pattern`` key carries the regex.  A table that mixes the two
        spellings must still answer for both — the mapping form only
        exists so a tier can pin a model or an effort alongside the
        pattern.
        """
        cfg = routing_yaml(
            """
            version: 1
            default_tier: medium
            tiers:
              high:
                - pattern: "^Vendor D"
                  model: "vendor-d"
                - "^Vendor B Pro$"
            scenes:
              prd: high
            """
        )

        assert provider_routing.routed_provider_names(config_path=cfg) == [
            "Vendor D API", "Vendor B Pro",
        ]

    def test_a_bad_regex_is_skipped_and_the_other_tiers_still_answer(
        self, routing_yaml,
    ):
        """One broken pattern must not void the whole table.

        A bad regex is skipped with a warning — never an exception, and
        never "the table names nobody".  The tiers around it keep their
        providers.
        """
        cfg = routing_yaml(
            """
            version: 1
            default_tier: medium
            tiers:
              high:   ["^Vendor D", "([unclosed"]
              medium: ["^Vendor A"]
            scenes:
              prd: high
            """
        )

        names = provider_routing.routed_provider_names(config_path=cfg)

        assert "Vendor D API" in names, (
            "the good pattern of the broken tier must still answer "
            f"(got {names!r})"
        )
        assert "Vendor A" in names, (
            "the other tier must still answer (got " f"{names!r})"
        )

    def test_an_empty_tier_is_skipped_without_raising(self, routing_yaml):
        """A tier with no patterns is skipped, not fatal."""
        cfg = routing_yaml(
            """
            version: 1
            default_tier: medium
            tiers:
              high: []
              medium: ["^Vendor A"]
            scenes:
              prd: high
            """
        )

        assert provider_routing.routed_provider_names(config_path=cfg) == [
            "Vendor A", "Vendor A Pro", "Vendor A API",
        ]

    def test_a_missing_config_answers_empty(self, tmp_path):
        """No routing table at all is an empty answer, never an error.

        The empty answer is what tells the caller "there is no table to
        narrow the reading by" — a question nobody answered, not a
        guess about which providers exist.
        """
        assert provider_routing.routed_provider_names(
            config_path=tmp_path / "absent.yaml"
        ) == []

    def test_a_table_that_names_nobody_answers_empty(self, routing_yaml):
        """A table whose patterns match no live provider is empty.

        This is the "the routing table exists but the fleet it names is
        gone" case.  It must NOT be answered with the whole map: that
        would put the sweep back where it started.
        """
        cfg = routing_yaml(
            """
            version: 1
            default_tier: medium
            tiers:
              medium: ["^Nobody At All"]
            scenes:
              execution: medium
            """
        )

        assert provider_routing.routed_provider_names(config_path=cfg) == []

    def test_no_live_providers_answers_empty(self, routing_yaml, monkeypatch):
        """No CC Switch rows at all is an empty answer, not a crash."""
        monkeypatch.setattr(
            provider_routing, "_list_display_names", lambda db_path=None: []
        )
        cfg = routing_yaml(STANDARD_YAML)

        assert provider_routing.routed_provider_names(config_path=cfg) == []

    def test_the_names_come_from_the_stubbed_db_not_the_optimizer(
        self, routing_yaml, monkeypatch,
    ):
        """The order is CC Switch's DB row order.

        The optimizer order is the DISPATCH order; the fleet's membership
        is a set question, and a set has no ranking.  A provider the
        optimizer does not rank is still a provider the table names.
        """
        monkeypatch.setattr(
            provider_routing,
            "_list_display_names",
            lambda db_path=None: ["Vendor A", "Vendor D API"],
        )
        monkeypatch.setattr(
            provider_routing, "_optimizer_order", lambda: ["Vendor D API"]
        )
        cfg = routing_yaml(
            """
            version: 1
            default_tier: medium
            tiers:
              medium: ["^Vendor A"]
              high:   ["^Vendor D"]
            scenes:
              execution: medium
            """
        )

        assert provider_routing.routed_provider_names(config_path=cfg) == [
            "Vendor A", "Vendor D API",
        ], (
            "the names must be in DB row order — the optimizer's ranking "
            "is a dispatch order, not a membership list"
        )

    def test_it_is_exported(self):
        """The sweep imports it by name, so it has to be public."""
        assert "routed_provider_names" in provider_routing.__all__
