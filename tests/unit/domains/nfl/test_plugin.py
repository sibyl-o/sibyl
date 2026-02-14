"""Tests for NFL domain plugin."""

from __future__ import annotations

from sibyl.domains.nfl.plugin import NFL_FEATURE_GROUPS, NFLDomainPlugin
from sibyl.domains.base import ContractParser, PredictionModel


class TestNFLPlugin:
    def test_name(self):
        plugin = NFLDomainPlugin()
        assert plugin.name == "nfl"

    def test_get_parser_returns_parser(self):
        plugin = NFLDomainPlugin()
        parser = plugin.get_parser()
        assert isinstance(parser, ContractParser)

    def test_get_model_returns_model(self):
        plugin = NFLDomainPlugin()
        model = plugin.get_model()
        assert isinstance(model, PredictionModel)

    def test_parser_handles_nfl(self):
        plugin = NFLDomainPlugin()
        parser = plugin.get_parser()
        assert parser.can_handle("KXNFL-26-WIN-KC")
        assert not parser.can_handle("KXNBA-26-FINALS")

    def test_configure_model_dir(self):
        plugin = NFLDomainPlugin()
        plugin.configure({"model_dir": "/tmp/nfl-models"})
        assert plugin._model_dir == "/tmp/nfl-models"

    def test_configure_resets_model(self):
        plugin = NFLDomainPlugin()
        _ = plugin.get_model()  # Cache a model
        assert plugin._model is not None
        plugin.configure({"model_dir": "/new/path"})
        assert plugin._model is None  # Cleared

    def test_feature_groups_property(self):
        plugin = NFLDomainPlugin()
        assert plugin.feature_groups is NFL_FEATURE_GROUPS


class TestNFLFeatureGroups:
    def test_critical_groups_exist(self):
        critical = [k for k, v in NFL_FEATURE_GROUPS.items() if v["critical"]]
        assert "base_offensive" in critical
        assert "base_defensive" in critical
        assert "nextgen" in critical
        assert "qbr" in critical
        assert "injury" in critical

    def test_all_groups_have_prefixes(self):
        for name, gdef in NFL_FEATURE_GROUPS.items():
            assert "prefixes" in gdef, f"{name} missing prefixes"
            assert len(gdef["prefixes"]) > 0, f"{name} has empty prefixes"

    def test_all_groups_have_min_count(self):
        for name, gdef in NFL_FEATURE_GROUPS.items():
            assert "min_count" in gdef, f"{name} missing min_count"
            assert gdef["min_count"] > 0, f"{name} has zero min_count"
