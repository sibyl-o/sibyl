"""Tests for cross-exchange signal metadata enrichment."""

from __future__ import annotations

from sibyl.domains.crypto.contract_matcher import CanonicalContract
from sibyl.domains.crypto.contract_registry import (
    ExchangeContractInfo,
    UnifiedContractEntry,
    UnifiedContractRegistry,
)
from sibyl.trading.directional import CachedPrediction, DirectionalStrategy


def _make_prediction(cache_key: str = "test") -> CachedPrediction:
    return CachedPrediction(
        cache_key=cache_key,
        probability=0.65,
        confidence=0.8,
        full_output={
            "model_type": "crypto_ml",
            "spot": 97500.0,
            "strike": 97000,
            "vol": 0.45,
            "tte_years": 0.01,
            "top_features": {"ret_1d": 0.05},
        },
    )


def _make_registry(
    contract_id: str = "KXBTC-260225-T97000",
) -> UnifiedContractRegistry:
    """Create a registry with a matched BTC contract."""
    reg = UnifiedContractRegistry()
    canonical = CanonicalContract("BTC", 97000, "2026-02-25", "above")
    entry = UnifiedContractEntry(
        canonical=canonical,
        exchanges={
            "kalshi": ExchangeContractInfo("kalshi", contract_id, 68, 32, 100),
            "polymarket": ExchangeContractInfo("polymarket", "tok_yes", 65, 35, 200),
        },
    )
    reg._entries[canonical.match_key] = entry
    reg._exchange_id_map[contract_id] = canonical.match_key
    return reg


class TestCrossExchangeMetadata:
    def test_metadata_without_registry(self):
        strategy = DirectionalStrategy()
        pred = _make_prediction()
        meta = strategy._build_signal_metadata(pred, "KXBTC-260225-T97000")
        assert "model_type" in meta
        assert "cross_exchange" not in meta

    def test_metadata_with_registry_matched(self):
        reg = _make_registry("KXBTC-260225-T97000")
        strategy = DirectionalStrategy(contract_registry=reg)
        pred = _make_prediction()

        meta = strategy._build_signal_metadata(pred, "KXBTC-260225-T97000")
        assert "cross_exchange" in meta
        cx = meta["cross_exchange"]
        assert cx["matched"] is True
        assert cx["kalshi_yes_cents"] == 68
        assert cx["polymarket_yes_cents"] == 65
        assert cx["price_diff_cents"] == 3

    def test_metadata_with_registry_no_match(self):
        reg = _make_registry("KXBTC-260225-T97000")
        strategy = DirectionalStrategy(contract_registry=reg)
        pred = _make_prediction()

        # Different contract ID — not in registry
        meta = strategy._build_signal_metadata(pred, "KXBTC-260301-T100000")
        assert "cross_exchange" not in meta

    def test_metadata_no_contract_id(self):
        reg = _make_registry()
        strategy = DirectionalStrategy(contract_registry=reg)
        pred = _make_prediction()

        meta = strategy._build_signal_metadata(pred)
        assert "cross_exchange" not in meta

    def test_metadata_preserves_model_fields(self):
        reg = _make_registry("KXBTC-260225-T97000")
        strategy = DirectionalStrategy(contract_registry=reg)
        pred = _make_prediction()

        meta = strategy._build_signal_metadata(pred, "KXBTC-260225-T97000")
        assert meta["model_type"] == "crypto_ml"
        assert meta["spot"] == 97500.0
        assert meta["strike"] == 97000
        assert meta["vol"] == 0.45
        assert meta["tte_years"] == 0.01
        assert "ret_1d" in meta["top_features"]
