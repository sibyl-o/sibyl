"""Tests for cross-exchange contract matching."""

from __future__ import annotations

import pytest

from sibyl.domains.base import ContractMetadata
from sibyl.domains.crypto.contract_matcher import (
    CanonicalContract,
    ContractMatcher,
    kalshi_to_canonical,
    polymarket_to_canonical,
)
from sibyl.domains.crypto.polymarket_scanner import PolymarketCryptoScanResult

# ---------------------------------------------------------------------------
# CanonicalContract
# ---------------------------------------------------------------------------


class TestCanonicalContract:
    def test_match_key(self):
        c = CanonicalContract(
            asset="BTC",
            strike=97000,
            expiry_date="2026-02-25",
            direction="above",
        )
        assert c.match_key == "BTC:97000:2026-02-25:above"

    def test_frozen(self):
        c = CanonicalContract(
            asset="BTC",
            strike=97000,
            expiry_date="2026-02-25",
            direction="above",
        )
        with pytest.raises(AttributeError):
            c.asset = "ETH"  # type: ignore[misc]

    def test_equality(self):
        a = CanonicalContract(asset="ETH", strike=3200, expiry_date="2026-03-01", direction="below")
        b = CanonicalContract(asset="ETH", strike=3200, expiry_date="2026-03-01", direction="below")
        assert a == b

    def test_hash(self):
        a = CanonicalContract(
            asset="BTC",
            strike=100000,
            expiry_date="2026-01-01",
            direction="above",
        )
        b = CanonicalContract(
            asset="BTC",
            strike=100000,
            expiry_date="2026-01-01",
            direction="above",
        )
        assert hash(a) == hash(b)
        assert len({a, b}) == 1


# ---------------------------------------------------------------------------
# kalshi_to_canonical
# ---------------------------------------------------------------------------


class TestKalshiToCanonical:
    def test_above_contract(self):
        meta = ContractMetadata(
            domain="crypto",
            contract_type="price_above",
            raw_id="KXBTC-260225-T97000",
            extra={
                "asset": "BTC",
                "strike": 97000,
                "direction": "above",
                "expiry_year": 2026,
                "expiry_month": 2,
                "expiry_day": 25,
            },
        )
        c = kalshi_to_canonical(meta)
        assert c is not None
        assert c.asset == "BTC"
        assert c.strike == 97000
        assert c.expiry_date == "2026-02-25"
        assert c.direction == "above"

    def test_below_contract(self):
        meta = ContractMetadata(
            domain="crypto",
            contract_type="price_below",
            raw_id="KXBTC-260225-B90000",
            extra={
                "asset": "BTC",
                "strike": 90000,
                "direction": "below",
                "expiry_year": 2026,
                "expiry_month": 2,
                "expiry_day": 25,
            },
        )
        c = kalshi_to_canonical(meta)
        assert c is not None
        assert c.direction == "below"

    def test_eth_contract(self):
        meta = ContractMetadata(
            domain="crypto",
            contract_type="price_above",
            raw_id="KXETH-260301-T3200",
            extra={
                "asset": "ETH",
                "strike": 3200,
                "direction": "above",
                "expiry_year": 2026,
                "expiry_month": 3,
                "expiry_day": 1,
            },
        )
        c = kalshi_to_canonical(meta)
        assert c is not None
        assert c.asset == "ETH"

    def test_missing_fields_returns_none(self):
        meta = ContractMetadata(
            domain="crypto",
            contract_type="generic",
            raw_id="KXBTC-foo",
            extra={"asset": "BTC"},
        )
        assert kalshi_to_canonical(meta) is None

    def test_float_strike_truncated(self):
        meta = ContractMetadata(
            domain="crypto",
            contract_type="price_above",
            raw_id="KXBTC-260225-T97500.5",
            extra={
                "asset": "BTC",
                "strike": 97500.5,
                "direction": "above",
                "expiry_year": 2026,
                "expiry_month": 2,
                "expiry_day": 25,
            },
        )
        c = kalshi_to_canonical(meta)
        assert c is not None
        assert c.strike == 97500  # Truncated to int

    def test_between_bracket_dropped(self):
        # 'between' brackets are not 2-sided and have no single canonical strike;
        # the 2-state matcher must drop them rather than emit a misleading single.
        meta = ContractMetadata(
            domain="crypto",
            contract_type="price_between",
            raw_id="KXETH-26JUN0213-B2080",
            extra={
                "asset": "ETH",
                "strike": 2080,
                "direction": "between",
                "strike_type": "between",
                "floor": 2070.0,
                "cap": 2089.99,
                "expiry_year": 2026,
                "expiry_month": 6,
                "expiry_day": 2,
            },
        )
        assert kalshi_to_canonical(meta) is None


# ---------------------------------------------------------------------------
# polymarket_to_canonical
# ---------------------------------------------------------------------------


class TestPolymarketToCanonical:
    def _make_result(self, **kwargs) -> PolymarketCryptoScanResult:
        defaults = {
            "condition_id": "0xabc",
            "token_id_yes": "tok_yes",
            "token_id_no": "tok_no",
            "question": "Will the price of Bitcoin be above $97,000 on February 25?",
            "slug": "bitcoin-above-97000-feb-25",
            "asset": "BTC",
            "strike": 97000.0,
            "expiry_date": "2026-02-25",
            "direction": "above",
            "yes_price_cents": 65,
            "no_price_cents": 35,
            "volume": 1000,
            "active": True,
        }
        defaults.update(kwargs)
        return PolymarketCryptoScanResult(**defaults)

    def test_basic(self):
        r = self._make_result()
        c = polymarket_to_canonical(r)
        assert c is not None
        assert c.asset == "BTC"
        assert c.strike == 97000
        assert c.expiry_date == "2026-02-25"
        assert c.direction == "above"

    def test_missing_asset_returns_none(self):
        r = self._make_result(asset="")
        assert polymarket_to_canonical(r) is None

    def test_missing_expiry_returns_none(self):
        r = self._make_result(expiry_date="")
        assert polymarket_to_canonical(r) is None


# ---------------------------------------------------------------------------
# ContractMatcher
# ---------------------------------------------------------------------------


class TestContractMatcher:
    def _kalshi_market(self, ticker, asset, strike, direction, price, year=2026, month=2, day=25):
        meta = ContractMetadata(
            domain="crypto",
            contract_type=f"price_{direction}",
            raw_id=ticker,
            extra={
                "asset": asset,
                "strike": strike,
                "direction": direction,
                "expiry_year": year,
                "expiry_month": month,
                "expiry_day": day,
            },
        )
        return (ticker, meta, price)

    def _poly_market(self, asset="BTC", strike=97000.0, yes_price=65, expiry="2026-02-25"):
        return PolymarketCryptoScanResult(
            condition_id="0xabc",
            token_id_yes=f"tok_{asset}_{int(strike)}_yes",
            token_id_no=f"tok_{asset}_{int(strike)}_no",
            question=f"Will {asset} be above ${strike}?",
            slug=f"{asset.lower()}-above-{int(strike)}",
            asset=asset,
            strike=strike,
            expiry_date=expiry,
            direction="above",
            yes_price_cents=yes_price,
            no_price_cents=100 - yes_price,
            volume=500,
            active=True,
        )

    def test_direct_above_match(self):
        kalshi = [self._kalshi_market("KXBTC-260225-T97000", "BTC", 97000, "above", 68)]
        poly = [self._poly_market(strike=97000.0, yes_price=65)]

        matcher = ContractMatcher()
        matched = matcher.match(kalshi, poly)
        assert len(matched) == 1
        m = matched[0]
        assert m.canonical.direction == "above"
        assert m.kalshi_yes_cents == 68
        assert m.polymarket_yes_cents == 65
        assert m.price_diff_cents == 3
        assert m.inverted is False

    def test_inverted_below_match(self):
        kalshi = [self._kalshi_market("KXBTC-260225-B97000", "BTC", 97000, "below", 32)]
        poly = [self._poly_market(strike=97000.0, yes_price=65)]

        matcher = ContractMatcher()
        matched = matcher.match(kalshi, poly)
        assert len(matched) == 1
        m = matched[0]
        assert m.canonical.direction == "below"
        assert m.kalshi_yes_cents == 32
        assert m.polymarket_yes_cents == 35  # 100 - 65
        assert m.price_diff_cents == -3  # 32 - 35
        assert m.inverted is True

    def test_no_match(self):
        kalshi = [self._kalshi_market("KXBTC-260225-T97000", "BTC", 97000, "above", 68)]
        poly = [self._poly_market(strike=95000.0, yes_price=80)]  # Different strike

        matcher = ContractMatcher()
        assert matcher.match(kalshi, poly) == []

    def test_multiple_matches(self):
        kalshi = [
            self._kalshi_market("KXBTC-260225-T97000", "BTC", 97000, "above", 68),
            self._kalshi_market("KXETH-260225-T3200", "ETH", 3200, "above", 55),
        ]
        poly = [
            self._poly_market("BTC", 97000.0, 65),
            self._poly_market("ETH", 3200.0, 52),
        ]

        matcher = ContractMatcher()
        matched = matcher.match(kalshi, poly)
        assert len(matched) == 2
        assets = {m.canonical.asset for m in matched}
        assert assets == {"BTC", "ETH"}

    def test_unparseable_kalshi_skipped(self):
        meta = ContractMetadata(
            domain="crypto",
            contract_type="generic",
            raw_id="KXBTC-foo",
            extra={"asset": "BTC"},
        )
        kalshi = [("KXBTC-foo", meta, 50)]
        poly = [self._poly_market()]

        matcher = ContractMatcher()
        assert matcher.match(kalshi, poly) == []

    def test_different_dates_no_match(self):
        kalshi = [self._kalshi_market("KXBTC-260225-T97000", "BTC", 97000, "above", 68)]
        poly = [self._poly_market(expiry="2026-02-26")]  # Different date

        matcher = ContractMatcher()
        assert matcher.match(kalshi, poly) == []
