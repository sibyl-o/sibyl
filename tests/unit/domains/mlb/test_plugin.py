"""Tests for MLB domain plugin."""

from __future__ import annotations

import pytest

from sibyl.domains.base import ContractMetadata
from sibyl.domains.mlb.plugin import MLBDomainPlugin


@pytest.fixture
def plugin() -> MLBDomainPlugin:
    return MLBDomainPlugin()


def _make_meta(contract_type: str = "win", team: str = "NYY") -> ContractMetadata:
    return ContractMetadata(
        domain="mlb",
        contract_type=contract_type,
        raw_id=f"KXMLB-26-{contract_type.upper()}-{team}",
        extra={"team": team, "season": 2026},
    )


class TestPluginBasics:
    def test_name(self, plugin: MLBDomainPlugin) -> None:
        assert plugin.name == "mlb"

    def test_get_parser_returns_parser(self, plugin: MLBDomainPlugin) -> None:
        parser = plugin.get_parser()
        assert parser is not None

    def test_parser_handles_mlb_contracts(self, plugin: MLBDomainPlugin) -> None:
        parser = plugin.get_parser()
        assert parser.can_handle("KXMLB-26-WIN-NYY")
        assert parser.can_handle("KXMLB-26-WS-LAD")

    def test_parser_rejects_non_mlb(self, plugin: MLBDomainPlugin) -> None:
        parser = plugin.get_parser()
        assert not parser.can_handle("KXNFL-26-WIN-KC")

    def test_get_model_returns_model(self, plugin: MLBDomainPlugin) -> None:
        model = plugin.get_model()
        assert model is not None

    def test_model_cached(self, plugin: MLBDomainPlugin) -> None:
        """get_model() should return the same instance on repeated calls."""
        m1 = plugin.get_model()
        m2 = plugin.get_model()
        assert m1 is m2

    def test_parser_cached(self, plugin: MLBDomainPlugin) -> None:
        """get_parser() should return the same instance."""
        p1 = plugin.get_parser()
        p2 = plugin.get_parser()
        assert p1 is p2


class TestPredictionContext:
    def test_context_empty_without_config(self, plugin: MLBDomainPlugin) -> None:
        meta = _make_meta()
        ctx = plugin.get_prediction_context(meta)
        assert ctx == {}

    def test_context_season_from_config(self) -> None:
        plugin = MLBDomainPlugin(config={"season": 2026})
        meta = _make_meta()
        ctx = plugin.get_prediction_context(meta)
        assert ctx["season"] == 2026

    def test_context_no_season_key_when_not_configured(self, plugin: MLBDomainPlugin) -> None:
        meta = _make_meta()
        ctx = plugin.get_prediction_context(meta)
        assert "season" not in ctx

    def test_context_with_futures_contract(self) -> None:
        plugin = MLBDomainPlugin(config={"season": 2026})
        meta = _make_meta(contract_type="world_series")
        ctx = plugin.get_prediction_context(meta)
        assert ctx["season"] == 2026


class TestConfigure:
    def test_configure_stores_config(self, plugin: MLBDomainPlugin) -> None:
        plugin.configure({"season": 2026})
        meta = _make_meta()
        ctx = plugin.get_prediction_context(meta)
        assert ctx["season"] == 2026

    def test_configure_resets_model(self, plugin: MLBDomainPlugin) -> None:
        """Calling configure() should cause a new model to be created."""
        m1 = plugin.get_model()
        plugin.configure({"model_dir": "/tmp/fake-mlb-model"})
        m2 = plugin.get_model()
        assert m1 is not m2

    def test_configure_updates_model_dir(self, plugin: MLBDomainPlugin) -> None:
        plugin.configure({"model_dir": "/tmp/mlb_v1"})
        assert plugin._model_dir == "/tmp/mlb_v1"

    def test_configure_without_model_dir_unchanged(self, plugin: MLBDomainPlugin) -> None:
        original_dir = plugin._model_dir
        plugin.configure({"season": 2026})
        assert plugin._model_dir == original_dir

    def test_configure_database_key_does_not_crash(self, plugin: MLBDomainPlugin) -> None:
        """database key in config should be silently accepted (DB wired later)."""
        plugin.configure({"database": {"host": "localhost", "port": 5544}})
        # Should not raise
        assert plugin.name == "mlb"


class TestInit:
    def test_default_init_no_model_dir(self) -> None:
        plugin = MLBDomainPlugin()
        assert plugin._model_dir == ""

    def test_model_dir_passed_to_constructor(self) -> None:
        plugin = MLBDomainPlugin(model_dir="/tmp/mlb_v1")
        assert plugin._model_dir == "/tmp/mlb_v1"

    def test_config_passed_to_constructor(self) -> None:
        plugin = MLBDomainPlugin(config={"season": 2025})
        meta = _make_meta()
        ctx = plugin.get_prediction_context(meta)
        assert ctx["season"] == 2025
