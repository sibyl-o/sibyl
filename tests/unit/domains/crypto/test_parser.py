"""Tests for crypto contract parser."""

from __future__ import annotations

import pytest

from sibyl.domains.crypto.parser import CryptoContractParser


@pytest.fixture
def parser() -> CryptoContractParser:
    return CryptoContractParser()


class TestCanHandle:
    def test_btc_contract(self, parser):
        assert parser.can_handle("KXBTC-260215-T95000")

    def test_eth_contract(self, parser):
        assert parser.can_handle("KXETH-260215-T3000")

    def test_case_insensitive(self, parser):
        assert parser.can_handle("kxbtc-260215-T95000")

    def test_nfl_not_handled(self, parser):
        assert not parser.can_handle("KXNFL-26-WIN-KC")

    def test_empty_not_handled(self, parser):
        assert not parser.can_handle("")

    def test_random_not_handled(self, parser):
        assert not parser.can_handle("RANDOM-CONTRACT")


class TestParseBTC:
    def test_price_above(self, parser):
        meta = parser.parse("KXBTC-260215-T95000")
        assert meta is not None
        assert meta.domain == "crypto"
        assert meta.contract_type == "price_above"
        assert meta.extra["asset"] == "BTC"
        assert meta.extra["strike"] == 95000
        assert meta.extra["expiry_year"] == 2026
        assert meta.extra["expiry_month"] == 2
        assert meta.extra["expiry_day"] == 15
        assert meta.extra["direction"] == "above"

    def test_price_below(self, parser):
        meta = parser.parse("KXBTC-260215-B95000")
        assert meta is not None
        assert meta.contract_type == "price_below"
        assert meta.extra["direction"] == "below"
        assert meta.extra["strike"] == 95000

    def test_different_date(self, parser):
        meta = parser.parse("KXBTC-260301-T100000")
        assert meta is not None
        assert meta.extra["expiry_month"] == 3
        assert meta.extra["expiry_day"] == 1
        assert meta.extra["strike"] == 100000


class TestParseETH:
    def test_eth_above(self, parser):
        meta = parser.parse("KXETH-260215-T3000")
        assert meta is not None
        assert meta.domain == "crypto"
        assert meta.extra["asset"] == "ETH"
        assert meta.extra["strike"] == 3000

    def test_eth_below(self, parser):
        meta = parser.parse("KXETH-260215-B2500")
        assert meta is not None
        assert meta.contract_type == "price_below"
        assert meta.extra["asset"] == "ETH"


class TestAlphaDateFormat:
    """Tests for real Kalshi ticker format: KXBTC-26FEB2017-B69000."""

    def test_btc_below(self, parser):
        meta = parser.parse("KXBTC-26FEB2017-B69000")
        assert meta is not None
        assert meta.domain == "crypto"
        assert meta.contract_type == "price_below"
        assert meta.extra["asset"] == "BTC"
        assert meta.extra["strike"] == 69000
        assert meta.extra["expiry_year"] == 2026
        assert meta.extra["expiry_month"] == 2
        assert meta.extra["expiry_day"] == 20

    def test_btc_above(self, parser):
        meta = parser.parse("KXBTC-26FEB2017-T54750")
        assert meta is not None
        assert meta.contract_type == "price_above"
        assert meta.extra["strike"] == 54750
        assert meta.extra["direction"] == "above"

    def test_eth_below(self, parser):
        meta = parser.parse("KXETH-26FEB2017-B1890")
        assert meta is not None
        assert meta.extra["asset"] == "ETH"
        assert meta.extra["strike"] == 1890
        assert meta.extra["expiry_month"] == 2
        assert meta.extra["expiry_day"] == 20

    def test_decimal_strike(self, parser):
        meta = parser.parse("KXBTC-26FEB1617-T79749.99")
        assert meta is not None
        assert meta.extra["strike"] == 79749.99

    def test_different_months(self, parser):
        for month, num in [("JAN", 1), ("MAR", 3), ("JUN", 6), ("DEC", 12)]:
            meta = parser.parse(f"KXBTC-26{month}0117-T50000")
            assert meta is not None
            assert meta.extra["expiry_month"] == num


class TestGenericFallback:
    def test_unknown_btc_format(self, parser):
        meta = parser.parse("KXBTC-WEEKLY-2026-05")
        assert meta is not None
        assert meta.contract_type == "generic"
        assert meta.extra["asset"] == "BTC"
        assert meta.extra["suffix"] == "WEEKLY-2026-05"


class TestCacheKey:
    def test_cache_key_unique(self, parser):
        meta1 = parser.parse("KXBTC-260215-T95000")
        meta2 = parser.parse("KXBTC-260215-T100000")
        assert meta1.extra["cache_key"] != meta2.extra["cache_key"]

    def test_cache_key_deterministic(self, parser):
        meta1 = parser.parse("KXBTC-260215-T95000")
        meta2 = parser.parse("KXBTC-260215-T95000")
        assert meta1.extra["cache_key"] == meta2.extra["cache_key"]

    def test_alpha_format_cache_key(self, parser):
        meta1 = parser.parse("KXBTC-26FEB2017-B69000")
        meta2 = parser.parse("KXBTC-26FEB2017-B70000")
        assert meta1.extra["cache_key"] != meta2.extra["cache_key"]
