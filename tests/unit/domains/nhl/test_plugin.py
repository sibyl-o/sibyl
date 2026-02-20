"""Tests for NHL domain plugin."""

from __future__ import annotations

import pytest

from sibyl.domains.base import ContractMetadata
from sibyl.domains.nhl.plugin import NHLDomainPlugin


@pytest.fixture
def plugin() -> NHLDomainPlugin:
    return NHLDomainPlugin()


def _make_meta(contract_type: str = "moneyline", team: str = "BOS") -> ContractMetadata:
    return ContractMetadata(
        domain="nhl",
        contract_type=contract_type,
        raw_id=f"KXNHL-26-{team}",
        extra={"team": team, "season": 2026},
    )


class TestPluginBasics:
    def test_name(self, plugin: NHLDomainPlugin) -> None:
        assert plugin.name == "nhl"

    def test_get_parser_returns_parser(self, plugin: NHLDomainPlugin) -> None:
        parser = plugin.get_parser()
        assert parser is not None

    def test_parser_handles_nhl_contracts(self, plugin: NHLDomainPlugin) -> None:
        parser = plugin.get_parser()
        assert parser.can_handle("KXNHLGAME-26JAN15BOSTOR-BOS")
        assert parser.can_handle("KXNHL-26-BOS")

    def test_parser_rejects_non_nhl(self, plugin: NHLDomainPlugin) -> None:
        parser = plugin.get_parser()
        assert not parser.can_handle("KXNFL-26-WIN-KC")

    def test_get_model_returns_model(self, plugin: NHLDomainPlugin) -> None:
        model = plugin.get_model()
        assert model is not None

    def test_model_cached(self, plugin: NHLDomainPlugin) -> None:
        m1 = plugin.get_model()
        m2 = plugin.get_model()
        assert m1 is m2

    def test_parser_cached(self, plugin: NHLDomainPlugin) -> None:
        p1 = plugin.get_parser()
        p2 = plugin.get_parser()
        assert p1 is p2


class TestPredictionContext:
    def test_context_empty_without_config(self, plugin: NHLDomainPlugin) -> None:
        meta = _make_meta()
        ctx = plugin.get_prediction_context(meta)
        assert ctx == {}

    def test_context_season_from_config(self) -> None:
        plugin = NHLDomainPlugin(config={"season": 2026})
        meta = _make_meta()
        ctx = plugin.get_prediction_context(meta)
        assert ctx["season"] == 2026

    def test_context_no_season_key_when_not_configured(self, plugin: NHLDomainPlugin) -> None:
        meta = _make_meta()
        ctx = plugin.get_prediction_context(meta)
        assert "season" not in ctx

    def test_context_with_futures_contract(self) -> None:
        plugin = NHLDomainPlugin(config={"season": 2026})
        meta = _make_meta(contract_type="stanley_cup")
        ctx = plugin.get_prediction_context(meta)
        assert ctx["season"] == 2026


class TestConfigure:
    def test_configure_stores_config(self, plugin: NHLDomainPlugin) -> None:
        plugin.configure({"season": 2026})
        meta = _make_meta()
        ctx = plugin.get_prediction_context(meta)
        assert ctx["season"] == 2026

    def test_configure_resets_model(self, plugin: NHLDomainPlugin) -> None:
        m1 = plugin.get_model()
        plugin.configure({"model_dir": "/tmp/fake-nhl-model"})
        m2 = plugin.get_model()
        assert m1 is not m2

    def test_configure_updates_model_dir(self, plugin: NHLDomainPlugin) -> None:
        plugin.configure({"model_dir": "/tmp/nhl_v1"})
        assert plugin._model_dir == "/tmp/nhl_v1"

    def test_configure_without_model_dir_unchanged(self, plugin: NHLDomainPlugin) -> None:
        original_dir = plugin._model_dir
        plugin.configure({"season": 2026})
        assert plugin._model_dir == original_dir


class TestInit:
    def test_default_init_no_model_dir(self) -> None:
        plugin = NHLDomainPlugin()
        assert plugin._model_dir == ""

    def test_model_dir_passed_to_constructor(self) -> None:
        plugin = NHLDomainPlugin(model_dir="/tmp/nhl_v1")
        assert plugin._model_dir == "/tmp/nhl_v1"

    def test_config_passed_to_constructor(self) -> None:
        plugin = NHLDomainPlugin(config={"season": 2025})
        meta = _make_meta()
        ctx = plugin.get_prediction_context(meta)
        assert ctx["season"] == 2025
