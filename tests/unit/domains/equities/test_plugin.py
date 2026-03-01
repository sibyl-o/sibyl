"""Tests for EquitiesDomainPlugin."""

from __future__ import annotations

from unittest.mock import patch

import pytest

from sibyl.domains.equities.parser import EquitiesContractParser
from sibyl.domains.equities.plugin import EquitiesDomainPlugin
from sibyl.domains.base import ContractMetadata


@pytest.fixture
def plugin() -> EquitiesDomainPlugin:
    return EquitiesDomainPlugin(model_dir="models/equities_v1")


# ------------------------------------------------------------------ #
#  Basic properties                                                   #
# ------------------------------------------------------------------ #


class TestPluginProperties:
    def test_name(self, plugin: EquitiesDomainPlugin) -> None:
        assert plugin.name == "equities"

    def test_get_parser_type(self, plugin: EquitiesDomainPlugin) -> None:
        p = plugin.get_parser()
        assert isinstance(p, EquitiesContractParser)

    def test_get_parser_returns_same_instance(self, plugin: EquitiesDomainPlugin) -> None:
        p1 = plugin.get_parser()
        p2 = plugin.get_parser()
        assert p1 is p2


# ------------------------------------------------------------------ #
#  Model access                                                       #
# ------------------------------------------------------------------ #


class TestPluginModel:
    def test_get_model_returns_prediction_model(self, plugin: EquitiesDomainPlugin) -> None:
        from sibyl.domains.equities.model import EquitiesPredictionModel

        model = plugin.get_model()
        assert isinstance(model, EquitiesPredictionModel)

    def test_get_model_is_lazy_loaded(self, plugin: EquitiesDomainPlugin) -> None:
        # Model should not be created until get_model() is called
        assert plugin._model is None
        plugin.get_model()
        assert plugin._model is not None

    def test_get_model_returns_same_instance(self, plugin: EquitiesDomainPlugin) -> None:
        m1 = plugin.get_model()
        m2 = plugin.get_model()
        assert m1 is m2


# ------------------------------------------------------------------ #
#  configure()                                                        #
# ------------------------------------------------------------------ #


class TestPluginConfigure:
    def test_configure_updates_model_dir(self, plugin: EquitiesDomainPlugin) -> None:
        plugin.configure({"model_dir": "models/equities_v2"})
        assert plugin._model_dir == "models/equities_v2"

    def test_configure_updates_data_dir(self, plugin: EquitiesDomainPlugin) -> None:
        plugin.configure({"data_dir": "data/my_equities"})
        assert plugin._config.get("data_dir") == "data/my_equities"

    def test_configure_resets_model(self, plugin: EquitiesDomainPlugin) -> None:
        # First, force model creation
        _ = plugin.get_model()
        assert plugin._model is not None
        # Configure should reset so next get_model creates a new one
        plugin.configure({"model_dir": "models/equities_v3"})
        assert plugin._model is None

    def test_configure_without_model_dir(self, plugin: EquitiesDomainPlugin) -> None:
        original_dir = plugin._model_dir
        plugin.configure({"data_dir": "data/somewhere"})
        # model_dir should remain unchanged
        assert plugin._model_dir == original_dir


# ------------------------------------------------------------------ #
#  get_feature_groups()                                               #
# ------------------------------------------------------------------ #


class TestPluginFeatureGroups:
    def test_returns_dict(self, plugin: EquitiesDomainPlugin) -> None:
        groups = plugin.get_feature_groups()
        assert isinstance(groups, dict)

    def test_has_expected_groups(self, plugin: EquitiesDomainPlugin) -> None:
        groups = plugin.get_feature_groups()
        assert "technical" in groups
        assert "fundamental" in groups
        assert "llm_signals" in groups
        assert "insider" in groups
        assert "macro" in groups

    def test_technical_is_critical(self, plugin: EquitiesDomainPlugin) -> None:
        groups = plugin.get_feature_groups()
        assert groups["technical"]["critical"] is True

    def test_llm_not_critical(self, plugin: EquitiesDomainPlugin) -> None:
        groups = plugin.get_feature_groups()
        assert groups["llm_signals"]["critical"] is False

    def test_each_group_has_prefixes(self, plugin: EquitiesDomainPlugin) -> None:
        groups = plugin.get_feature_groups()
        for name, group in groups.items():
            assert "prefixes" in group, f"Group {name} missing prefixes"
            assert len(group["prefixes"]) > 0, f"Group {name} has empty prefixes"


# ------------------------------------------------------------------ #
#  get_prediction_context()                                           #
# ------------------------------------------------------------------ #


class TestPluginPredictionContext:
    def test_empty_when_no_data(self, plugin: EquitiesDomainPlugin) -> None:
        meta = ContractMetadata(
            domain="equities",
            contract_type="outperformance",
            raw_id="AAPL",
            extra={"ticker": "AAPL"},
        )
        # Data store won't have files, so context will be empty
        # (the store is created with a non-existent data_dir by default)
        ctx = plugin.get_prediction_context(meta)
        assert isinstance(ctx, dict)

    def test_empty_when_no_ticker(self, plugin: EquitiesDomainPlugin) -> None:
        meta = ContractMetadata(
            domain="equities",
            contract_type="outperformance",
            raw_id="",
            extra={},
        )
        ctx = plugin.get_prediction_context(meta)
        assert ctx == {}


# ------------------------------------------------------------------ #
#  Factory wiring                                                     #
# ------------------------------------------------------------------ #


class TestFactoryWiring:
    def test_create_domain_plugin_equities(self) -> None:
        """create_domain_plugin('equities', ...) returns EquitiesDomainPlugin."""
        from sibyl.cli.factory import create_domain_plugin
        from sibyl.config.schema import SibylConfig

        config = SibylConfig()
        plugin = create_domain_plugin("equities", config)
        assert isinstance(plugin, EquitiesDomainPlugin)
        assert plugin.name == "equities"
