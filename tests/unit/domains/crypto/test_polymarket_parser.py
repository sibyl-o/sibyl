"""Tests for Polymarket crypto contract parser."""

from __future__ import annotations

from sibyl.domains.crypto.contract_matcher import CanonicalContract
from sibyl.domains.crypto.contract_registry import (
    ExchangeContractInfo,
    UnifiedContractEntry,
    UnifiedContractRegistry,
)
from sibyl.domains.crypto.polymarket_parser import PolymarketCryptoParser


def _make_registry_with_entry(
    token_id: str = "tok_abc",
    asset: str = "BTC",
    strike: int = 97000,
    expiry: str = "2026-02-25",
    direction: str = "above",
) -> UnifiedContractRegistry:
    """Create a registry with a single Polymarket entry."""
    reg = UnifiedContractRegistry()
    canonical = CanonicalContract(asset, strike, expiry, direction)
    entry = UnifiedContractEntry(
        canonical=canonical,
        exchanges={
            "polymarket": ExchangeContractInfo(
                exchange="polymarket",
                contract_id=token_id,
                price_yes_cents=65,
                price_no_cents=35,
            ),
        },
    )
    # Inject directly into registry internals
    reg._entries[canonical.match_key] = entry
    reg._exchange_id_map[token_id] = canonical.match_key
    return reg


class TestPolymarketCryptoParser:
    def test_can_handle_with_registry(self):
        reg = _make_registry_with_entry(token_id="tok_123")
        parser = PolymarketCryptoParser(registry=reg)
        assert parser.can_handle("tok_123") is True
        assert parser.can_handle("unknown_token") is False

    def test_can_handle_without_registry(self):
        parser = PolymarketCryptoParser()
        assert parser.can_handle("tok_123") is False

    def test_parse_returns_metadata(self):
        reg = _make_registry_with_entry(
            token_id="tok_btc_97k",
            asset="BTC",
            strike=97000,
            expiry="2026-02-25",
            direction="above",
        )
        parser = PolymarketCryptoParser(registry=reg)
        meta = parser.parse("tok_btc_97k")
        assert meta is not None
        assert meta.domain == "crypto"
        assert meta.contract_type == "price_above"
        assert meta.raw_id == "tok_btc_97k"
        assert meta.extra["asset"] == "BTC"
        assert meta.extra["strike"] == 97000
        assert meta.extra["expiry_year"] == 2026
        assert meta.extra["expiry_month"] == 2
        assert meta.extra["expiry_day"] == 25
        assert meta.extra["direction"] == "above"
        assert meta.extra["exchange"] == "polymarket"

    def test_parse_below_direction(self):
        reg = _make_registry_with_entry(
            token_id="tok_btc_97k_no",
            direction="below",
        )
        parser = PolymarketCryptoParser(registry=reg)
        meta = parser.parse("tok_btc_97k_no")
        assert meta is not None
        assert meta.contract_type == "price_below"
        assert meta.extra["direction"] == "below"

    def test_parse_caches_result(self):
        reg = _make_registry_with_entry(token_id="tok_cached")
        parser = PolymarketCryptoParser(registry=reg)

        # First call — goes to registry
        meta1 = parser.parse("tok_cached")
        assert meta1 is not None

        # Second call — uses cache (even if registry is removed)
        parser._registry = None
        meta2 = parser.parse("tok_cached")
        assert meta2 is not None
        assert meta2 is meta1

    def test_can_handle_uses_cache(self):
        reg = _make_registry_with_entry(token_id="tok_c")
        parser = PolymarketCryptoParser(registry=reg)

        # Parse populates cache
        parser.parse("tok_c")

        # Remove registry — cache still works
        parser._registry = None
        assert parser.can_handle("tok_c") is True

    def test_parse_unknown_returns_none(self):
        reg = _make_registry_with_entry(token_id="tok_known")
        parser = PolymarketCryptoParser(registry=reg)
        assert parser.parse("tok_unknown") is None

    def test_set_registry(self):
        parser = PolymarketCryptoParser()
        assert parser.can_handle("tok_x") is False

        reg = _make_registry_with_entry(token_id="tok_x")
        parser.set_registry(reg)
        assert parser.can_handle("tok_x") is True

    def test_eth_contract(self):
        reg = _make_registry_with_entry(
            token_id="tok_eth_3200",
            asset="ETH",
            strike=3200,
            expiry="2026-03-01",
        )
        parser = PolymarketCryptoParser(registry=reg)
        meta = parser.parse("tok_eth_3200")
        assert meta is not None
        assert meta.extra["asset"] == "ETH"
        assert meta.extra["strike"] == 3200
