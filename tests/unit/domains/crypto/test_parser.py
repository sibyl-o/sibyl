"""Tests for crypto contract parser."""

from __future__ import annotations

import pytest

from sibyl.domains.crypto.parser import CryptoContractParser


@pytest.fixture(autouse=True)
def _clear_scanned_cache():
    """The scanned-market cache is process-global; isolate every test."""
    from sibyl.domains.crypto.bracket_scan import clear_scanned_markets

    clear_scanned_markets()
    yield
    clear_scanned_markets()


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


class TestParseFromMarket:
    """Authoritative bracket-aware parse using a scanned Kalshi market object."""

    def test_between_bracket_yields_price_between(self, parser):
        # Real Kalshi shape: B-ticker is a 'between' bracket, NOT 'below'.
        market = {
            "ticker": "KXETH-26JUN0213-B2080",
            "strike_type": "between",
            "floor_strike": 2070.0,
            "cap_strike": 2089.99,
        }
        meta = parser.parse_from_market(market)
        assert meta is not None
        assert meta.contract_type == "price_between"
        assert meta.extra["direction"] == "between"
        assert meta.extra["strike_type"] == "between"
        assert meta.extra["floor"] == 2070.0
        assert meta.extra["cap"] == 2089.99
        assert meta.extra["asset"] == "ETH"
        # expiry still recovered from the ticker string
        assert meta.extra["expiry_year"] == 2026
        assert meta.extra["expiry_month"] == 6
        assert meta.extra["expiry_day"] == 2

    def test_string_parse_alone_mislabels_between_as_below(self, parser):
        # Demonstrates WHY parse_from_market exists: string-only parse() cannot
        # know the bounds and (wrongly) calls a B-bracket 'price_below'.
        string_only = parser.parse("KXETH-26JUN0213-B2080")
        assert string_only.contract_type == "price_below"  # the mis-spec
        market = {
            "ticker": "KXETH-26JUN0213-B2080",
            "strike_type": "between",
            "floor_strike": 2070.0,
            "cap_strike": 2089.99,
        }
        authoritative = parser.parse_from_market(market)
        assert authoritative.contract_type == "price_between"  # corrected

    def test_greater_tail_is_price_above(self, parser):
        market = {
            "ticker": "KXBTC-26JUN0213-T81799.99",
            "strike_type": "greater",
            "floor_strike": 81799.99,
            "cap_strike": None,
        }
        meta = parser.parse_from_market(market)
        assert meta.contract_type == "price_above"
        assert meta.extra["direction"] == "above"
        assert meta.extra["strike"] == 81799.99
        assert meta.extra["floor"] == 81799.99
        assert meta.extra["cap"] is None

    def test_less_tail_is_price_below_not_above(self, parser):
        # T{low} tickers are 'less' (bottom tail) — string parse() maps T->above
        # (wrong); the market object corrects it to price_below.
        market = {
            "ticker": "KXETH-26JUN0213-T1230",
            "strike_type": "less",
            "floor_strike": None,
            "cap_strike": 1230,
        }
        meta = parser.parse_from_market(market)
        assert meta.contract_type == "price_below"
        assert meta.extra["direction"] == "below"
        assert meta.extra["strike"] == 1230
        assert meta.extra["cap"] == 1230

    def test_missing_strike_type_falls_back_to_string(self, parser):
        market = {"ticker": "KXBTC-260215-T95000"}  # no strike_type
        meta = parser.parse_from_market(market)
        # identical to the string heuristic
        assert meta.contract_type == "price_above"
        assert meta.extra["strike"] == 95000

    def test_unparseable_ticker_returns_none(self, parser):
        assert parser.parse_from_market({"ticker": "NOTACRYPTO"}) is None


class TestParseConsultsScannedCache:
    """parse() (the generic LiveTrader path) becomes bracket-aware when a live
    scan has registered the contract's geometry."""

    def test_string_parse_when_cache_empty(self, parser):
        # No scan registered → string heuristic (B → price_below), unchanged.
        meta = parser.parse("KXETH-26JUN0213-B2080")
        assert meta.contract_type == "price_below"

    def test_cache_makes_parse_bracket_aware(self, parser):
        from sibyl.domains.crypto.bracket_scan import register_scanned_markets

        register_scanned_markets(
            [
                {
                    "ticker": "KXETH-26JUN0213-B2080",
                    "strike_type": "between",
                    "floor_strike": 2070.0,
                    "cap_strike": 2089.99,
                }
            ]
        )
        meta = parser.parse("KXETH-26JUN0213-B2080")
        assert meta.contract_type == "price_between"
        assert meta.extra["floor"] == 2070.0
        assert meta.extra["cap"] == 2089.99

    def test_unregistered_contract_still_string(self, parser):
        from sibyl.domains.crypto.bracket_scan import register_scanned_markets

        register_scanned_markets(
            [
                {
                    "ticker": "KXBTC-26JUN0213-B67950",
                    "strike_type": "between",
                    "floor_strike": 67900,
                    "cap_strike": 67999.99,
                }
            ]
        )
        # a DIFFERENT contract not in the cache → string heuristic
        meta = parser.parse("KXETH-26JUN0213-B2080")
        assert meta.contract_type == "price_below"


class TestEveningExpiryUtcRollover:
    """The ET→UTC expiry conversion must carry the DATE (2026-07-14 fix).

    The old `(hour_et - offset) % 24` wrapped the hour while keeping the ET date,
    so an ET-evening event (e.g. 20:00 ET = next-day 00:00 UTC) stamped an expiry
    24h EARLY — making it look expired all day (tte=0 → degenerate 0.5 partitions).
    Same bug class as the MLB parser ET fix.
    """

    def test_edt_evening_event_rolls_to_next_utc_day(self, parser):
        meta = parser.parse("KXETH-26JUL1420-B1820")  # Jul 14, 20:00 ET (EDT, UTC-4)
        e = meta.extra
        assert (e["expiry_year"], e["expiry_month"], e["expiry_day"]) == (2026, 7, 15)
        assert (e["expiry_hour_utc"], e["expiry_minute_utc"]) == (0, 0)

    def test_est_evening_event_rolls_to_next_utc_day(self, parser):
        meta = parser.parse("KXBTC-26JAN1420-T64000")  # Jan 14, 20:00 ET (EST, UTC-5)
        e = meta.extra
        assert (e["expiry_year"], e["expiry_month"], e["expiry_day"]) == (2026, 1, 15)
        assert e["expiry_hour_utc"] == 1

    def test_morning_event_does_not_roll(self, parser):
        meta = parser.parse("KXETH-26JUL1410-B1820")  # Jul 14, 10:00 ET = 14:00 UTC
        e = meta.extra
        assert (e["expiry_year"], e["expiry_month"], e["expiry_day"]) == (2026, 7, 14)
        assert e["expiry_hour_utc"] == 14

    def test_evening_event_tte_is_positive_before_settle(self, parser):
        # The consumer-level consequence: _time_to_expiry must be > 0 for a live
        # evening event (was 0.0 — "expired all day" — under the wrap bug).
        from datetime import UTC, datetime
        from unittest.mock import patch

        from sibyl.domains.crypto.model import CryptoPredictionModel

        meta = parser.parse("KXETH-26JUL1420-B1820")
        m = CryptoPredictionModel()
        fake_now = datetime(2026, 7, 14, 23, 40, tzinfo=UTC)  # 20 min before settle

        class _FrozenDT(datetime):
            @classmethod
            def now(cls, tz=None):
                return fake_now if tz else fake_now.replace(tzinfo=None)

        with patch("sibyl.domains.crypto.model.datetime", _FrozenDT):
            tte = m._time_to_expiry(meta)
        assert tte > 0  # ~20 minutes, NOT "expired"
        assert tte == pytest.approx(20 / 60 / 24 / 365.25, rel=0.05)
