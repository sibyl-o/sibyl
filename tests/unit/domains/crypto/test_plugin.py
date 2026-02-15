"""Tests for crypto domain plugin."""

from __future__ import annotations

import pytest

from sibyl.domains.crypto.model import CryptoPredictionModel
from sibyl.domains.crypto.parser import CryptoContractParser
from sibyl.domains.crypto.plugin import CryptoDomainPlugin
from sibyl.domains.registry import DomainRegistry


class TestCryptoDomainPlugin:
    def test_name(self):
        plugin = CryptoDomainPlugin()
        assert plugin.name == "crypto"

    def test_get_parser(self):
        plugin = CryptoDomainPlugin()
        parser = plugin.get_parser()
        assert isinstance(parser, CryptoContractParser)

    def test_get_model(self):
        plugin = CryptoDomainPlugin()
        model = plugin.get_model()
        assert isinstance(model, CryptoPredictionModel)

    def test_configure_model_dir(self):
        plugin = CryptoDomainPlugin()
        plugin.configure({"model_dir": "/path/to/model"})
        assert plugin._model_dir == "/path/to/model"

    def test_configure_resets_model(self):
        plugin = CryptoDomainPlugin()
        _ = plugin.get_model()  # Cache model
        plugin.configure({"model_dir": "/new/path"})
        assert plugin._model is None  # Reset


class TestRegistryIntegration:
    def test_register_crypto(self):
        registry = DomainRegistry()
        plugin = CryptoDomainPlugin()
        registry.register(plugin)
        assert "crypto" in registry.registered_domains

    def test_route_btc_contract(self):
        registry = DomainRegistry()
        registry.register(CryptoDomainPlugin())
        plugin = registry.get_plugin("KXBTC-260215-T95000")
        assert plugin is not None
        assert plugin.name == "crypto"

    def test_route_eth_contract(self):
        registry = DomainRegistry()
        registry.register(CryptoDomainPlugin())
        plugin = registry.get_plugin("KXETH-260215-T3000")
        assert plugin is not None
        assert plugin.name == "crypto"

    def test_parse_through_registry(self):
        registry = DomainRegistry()
        registry.register(CryptoDomainPlugin())
        meta = registry.parse_contract("KXBTC-260215-T95000")
        assert meta is not None
        assert meta.domain == "crypto"
        assert meta.extra["asset"] == "BTC"

    def test_nfl_not_routed_to_crypto(self):
        registry = DomainRegistry()
        registry.register(CryptoDomainPlugin())
        plugin = registry.get_plugin("KXNFL-26-WIN-KC")
        assert plugin is None

    def test_multi_domain_routing(self):
        """Both NFL and crypto can be registered and route correctly."""
        from sibyl.domains.nfl.plugin import NFLDomainPlugin

        registry = DomainRegistry()
        registry.register(NFLDomainPlugin())
        registry.register(CryptoDomainPlugin())

        nfl_plugin = registry.get_plugin("KXNFL-26-WIN-KC")
        assert nfl_plugin is not None
        assert nfl_plugin.name == "nfl"

        crypto_plugin = registry.get_plugin("KXBTC-260215-T95000")
        assert crypto_plugin is not None
        assert crypto_plugin.name == "crypto"
