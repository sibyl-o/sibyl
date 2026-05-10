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
        # Called twice: once for BTC (primary), once for ETH (cross-asset).
        # lookback_bars=2500 covers the longest feature lookback (ret_90d).
        assert price_service.get_prices.call_count == 2
        price_service.get_prices.assert_any_call("BTC", lookback_bars=2500)
        price_service.get_prices.assert_any_call("ETH", lookback_bars=2500)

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
        price_service.get_prices.assert_any_call("ETH", lookback_bars=2500)
        price_service.get_prices.assert_any_call("BTC", lookback_bars=2500)

    def test_passes_supplementary_data_to_context(self):
        """Coin Metrics, exchange flow, DeFi, on-chain dicts must reach ctx.

        Regression: previously these keys were silently absent from
        get_prediction_context(), so the extractor's _network_health_features,
        _exchange_flow_features, _defi_features, _onchain_features methods
        all received None and emitted NaN defaults — wasting fresh parquet data.
        """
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
        coinmetrics = {"AdrActCnt": pd.DataFrame({"timestamp": [], "value": []})}
        exchange_flow = {"exchange_inflow": pd.DataFrame({"timestamp": [], "value": []})}
        defi = {"stablecoin_supply": pd.DataFrame({"timestamp": [], "value": []})}
        onchain = {"hash-rate": pd.DataFrame({"timestamp": [], "value": []})}
        price_service.get_coinmetrics.return_value = coinmetrics
        price_service.get_exchange_flow.return_value = exchange_flow
        price_service.get_defi_data.return_value = defi
        price_service.get_onchain.return_value = onchain

        plugin = CryptoDomainPlugin(price_service=price_service)
        metadata = ContractMetadata(
            domain="crypto",
            contract_type="price_above",
            raw_id="KXBTC-260215-T95000",
            extra={"asset": "BTC", "strike": 95000},
        )
        ctx = plugin.get_prediction_context(metadata)

        assert ctx["coinmetrics_data"] is coinmetrics
        assert ctx["exchange_flow_data"] is exchange_flow
        assert ctx["defi_data"] is defi
        assert ctx["onchain_data"] is onchain
        price_service.get_coinmetrics.assert_called_once_with("BTC")
        price_service.get_exchange_flow.assert_called_once_with("BTC")
        price_service.get_defi_data.assert_called_once()
        price_service.get_onchain.assert_called_once()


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
