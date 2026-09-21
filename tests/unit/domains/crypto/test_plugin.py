"""Tests for crypto domain plugin."""

from __future__ import annotations

from unittest.mock import MagicMock

import pandas as pd

from sibyl.domains.base import ContractMetadata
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


class TestCryptoPredictionContext:
    def test_empty_without_price_service(self):
        plugin = CryptoDomainPlugin()
        metadata = ContractMetadata(
            domain="crypto",
            contract_type="price_above",
            raw_id="KXBTC-260215-T95000",
            extra={"asset": "BTC", "strike": 95000},
        )
        assert plugin.get_prediction_context(metadata) == {}

    def test_returns_prices_from_service(self):
        price_service = MagicMock()
        price_service.feature_lookback_bars.return_value = 2400
        price_service.get_prices.return_value = pd.DataFrame(
            {
                "timestamp": pd.to_datetime(["2026-02-14"]),
                "open": [95000.0],
                "high": [96000.0],
                "low": [94000.0],
                "close": [95500.0],
                "volume": [1000.0],
            }
        )
        plugin = CryptoDomainPlugin(price_service=price_service)
        metadata = ContractMetadata(
            domain="crypto",
            contract_type="price_above",
            raw_id="KXBTC-260215-T95000",
            extra={"asset": "BTC", "strike": 95000},
        )
        ctx = plugin.get_prediction_context(metadata)
        assert "prices" in ctx
        assert "as_of" in ctx
        assert len(ctx["prices"]) == 1
        # Called twice: BTC (primary) + ETH (cross-asset), both at the deep
        # feature lookback so long-horizon features aren't NaN-starved.
        assert price_service.get_prices.call_count == 2
        price_service.get_prices.assert_any_call("BTC", lookback_bars=2400)
        price_service.get_prices.assert_any_call("ETH", lookback_bars=2400)

    def test_cross_asset_prices_in_context(self):
        price_service = MagicMock()
        price_service.get_prices.return_value = pd.DataFrame(
            {
                "timestamp": pd.to_datetime(["2026-02-14"]),
                "open": [95000.0],
                "high": [96000.0],
                "low": [94000.0],
                "close": [95500.0],
                "volume": [1000.0],
            }
        )
        plugin = CryptoDomainPlugin(price_service=price_service)
        metadata = ContractMetadata(
            domain="crypto",
            contract_type="price_above",
            raw_id="KXBTC-260215-T95000",
            extra={"asset": "BTC", "strike": 95000},
        )
        ctx = plugin.get_prediction_context(metadata)
        assert "cross_asset_prices" in ctx

    def test_empty_when_service_returns_empty(self):
        price_service = MagicMock()
        price_service.get_prices.return_value = pd.DataFrame(
            columns=["timestamp", "open", "high", "low", "close", "volume"]
        )
        plugin = CryptoDomainPlugin(price_service=price_service)
        metadata = ContractMetadata(
            domain="crypto",
            contract_type="price_above",
            raw_id="KXBTC-260215-T95000",
            extra={"asset": "BTC", "strike": 95000},
        )
        assert plugin.get_prediction_context(metadata) == {}

    def test_returns_spot_price_in_context(self):
        price_service = MagicMock()
        price_service.get_prices.return_value = pd.DataFrame(
            {
                "timestamp": pd.to_datetime(["2026-02-14"]),
                "open": [95000.0],
                "high": [96000.0],
                "low": [94000.0],
                "close": [95500.0],
                "volume": [1000.0],
            }
        )
        plugin = CryptoDomainPlugin(price_service=price_service)
        metadata = ContractMetadata(
            domain="crypto",
            contract_type="price_above",
            raw_id="KXBTC-260215-T95000",
            extra={"asset": "BTC", "strike": 95000},
        )
        ctx = plugin.get_prediction_context(metadata)
        assert ctx["spot_price"] == 95500.0

    def test_uses_asset_from_metadata(self):
        price_service = MagicMock()
        price_service.feature_lookback_bars.return_value = 2400
        price_service.get_prices.return_value = pd.DataFrame(
            {
                "timestamp": pd.to_datetime(["2026-02-14"]),
                "close": [2700.0],
                "open": [2700.0],
                "high": [2750.0],
                "low": [2650.0],
                "volume": [500.0],
            }
        )
        plugin = CryptoDomainPlugin(price_service=price_service)
        metadata = ContractMetadata(
            domain="crypto",
            contract_type="price_above",
            raw_id="KXETH-260215-T3000",
            extra={"asset": "ETH", "strike": 3000},
        )
        plugin.get_prediction_context(metadata)
        # Called twice: once for ETH (primary), once for BTC (cross-asset)
        assert price_service.get_prices.call_count == 2
        price_service.get_prices.assert_any_call("ETH", lookback_bars=2400)
        price_service.get_prices.assert_any_call("BTC", lookback_bars=2400)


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
        """A SCANNED contract routes and parses with the venue's geometry."""
        from sibyl.domains.crypto.bracket_scan import (
            clear_scanned_markets,
            register_scanned_markets,
        )

        register_scanned_markets(
            [
                {
                    "ticker": "KXBTC-260215-T95000",
                    "strike_type": "greater",
                    "floor_strike": 95000,
                    "cap_strike": None,
                }
            ]
        )
        try:
            registry = DomainRegistry()
            registry.register(CryptoDomainPlugin())
            meta = registry.parse_contract("KXBTC-260215-T95000")
            assert meta is not None
            assert meta.domain == "crypto"
            assert meta.contract_type == "price_above"
            assert meta.extra["asset"] == "BTC"
        finally:
            clear_scanned_markets()

    def test_unscanned_contract_does_not_parse_through_registry(self):
        """#2283: no venue strike_type -> no metadata -> no signal downstream."""
        registry = DomainRegistry()
        registry.register(CryptoDomainPlugin())
        assert registry.parse_contract("KXBTC-260215-T95000") is None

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
