"""Tests for unified contract registry."""

from __future__ import annotations

from sibyl.domains.base import ContractMetadata
from sibyl.domains.crypto.contract_matcher import CanonicalContract
from sibyl.domains.crypto.contract_registry import (
    ExchangeContractInfo,
    UnifiedContractEntry,
    UnifiedContractRegistry,
)
from sibyl.domains.crypto.market_scanner import CryptoScanResult, CryptoScanSummary
from sibyl.domains.crypto.polymarket_scanner import (
    PolymarketCryptoScanResult,
    PolymarketCryptoScanSummary,
)

# ---------------------------------------------------------------------------
# ExchangeContractInfo / UnifiedContractEntry
# ---------------------------------------------------------------------------


class TestUnifiedContractEntry:
    def test_price_diff_both_exchanges(self):
        entry = UnifiedContractEntry(
            canonical=CanonicalContract("BTC", 97000, "2026-02-25", "above"),
            exchanges={
                "kalshi": ExchangeContractInfo("kalshi", "K1", 68, 32, 100),
                "polymarket": ExchangeContractInfo("polymarket", "P1", 65, 35, 200),
            },
        )
        assert entry.price_diff_cents == 3
        assert entry.is_matched is True

    def test_price_diff_single_exchange(self):
        entry = UnifiedContractEntry(
            canonical=CanonicalContract("BTC", 97000, "2026-02-25", "above"),
            exchanges={
                "kalshi": ExchangeContractInfo("kalshi", "K1", 68, 32, 100),
            },
        )
        assert entry.price_diff_cents is None
        assert entry.is_matched is False


# ---------------------------------------------------------------------------
# UnifiedContractRegistry
# ---------------------------------------------------------------------------


def _make_kalshi_scan(*markets) -> CryptoScanSummary:
    """Build a CryptoScanSummary from market specs."""
    results = []
    for ticker, asset, strike, direction, yes_bid, yes_ask in markets:
        meta = ContractMetadata(
            domain="crypto",
            contract_type=f"price_{direction}",
            raw_id=ticker,
            extra={
                "asset": asset,
                "strike": strike,
                "direction": direction,
                "expiry_year": 2026,
                "expiry_month": 2,
                "expiry_day": 25,
            },
        )
        results.append(
            CryptoScanResult(
                ticker=ticker,
                title=f"{asset} {direction} {strike}",
                asset=asset,
                yes_bid=yes_bid,
                yes_ask=yes_ask,
                volume=100,
                parsed=meta,
            )
        )
    return CryptoScanSummary(
        events_searched=1,
        markets_found=len(results),
        markets_parsed=len(results),
        markets=results,
    )


def _make_poly_scan(*markets) -> PolymarketCryptoScanSummary:
    """Build a PolymarketCryptoScanSummary from market specs."""
    results = []
    for asset, strike, yes_price in markets:
        results.append(
            PolymarketCryptoScanResult(
                condition_id=f"0x{asset}_{strike}",
                token_id_yes=f"tok_{asset}_{strike}_yes",
                token_id_no=f"tok_{asset}_{strike}_no",
                question=f"{asset} above {strike}",
                slug=f"{asset.lower()}-above-{strike}",
                asset=asset,
                strike=float(strike),
                expiry_date="2026-02-25",
                direction="above",
                yes_price_cents=yes_price,
                no_price_cents=100 - yes_price,
                volume=500,
                active=True,
            )
        )
    return PolymarketCryptoScanSummary(
        events_searched=1,
        markets_found=len(results),
        markets=results,
    )


class TestUnifiedContractRegistry:
    def test_update_from_kalshi(self):
        reg = UnifiedContractRegistry()
        scan = _make_kalshi_scan(
            ("KXBTC-260225-T97000", "BTC", 97000, "above", 65, 70),
        )
        count = reg.update_from_kalshi(scan)
        assert count == 1
        assert reg.count == 1

    def test_update_from_polymarket(self):
        reg = UnifiedContractRegistry()
        scan = _make_poly_scan(("BTC", 97000, 65))
        count = reg.update_from_polymarket(scan)
        assert count == 1
        # Registers both "above" and "below" entries
        assert reg.count == 2

    def test_matched_after_both_exchanges(self):
        reg = UnifiedContractRegistry()
        reg.update_from_kalshi(
            _make_kalshi_scan(
                ("KXBTC-260225-T97000", "BTC", 97000, "above", 68, 72),
            )
        )
        reg.update_from_polymarket(_make_poly_scan(("BTC", 97000, 65)))

        matched = reg.get_matched()
        assert len(matched) >= 1
        # Find the "above" match
        above_matches = [m for m in matched if m.canonical.direction == "above"]
        assert len(above_matches) == 1
        assert above_matches[0].price_diff_cents == 3  # 68 - 65

    def test_kalshi_below_matches_poly_inverted(self):
        reg = UnifiedContractRegistry()
        reg.update_from_kalshi(
            _make_kalshi_scan(
                ("KXBTC-260225-B97000", "BTC", 97000, "below", 30, 35),
            )
        )
        reg.update_from_polymarket(_make_poly_scan(("BTC", 97000, 65)))

        matched = reg.get_matched()
        assert len(matched) >= 1
        below_match = [m for m in matched if m.canonical.direction == "below"]
        assert len(below_match) == 1
        # Kalshi below YES=30, Poly NO on above = 100-65 = 35
        assert below_match[0].price_diff_cents == -5  # 30 - 35

    def test_get_by_exchange_id_kalshi(self):
        reg = UnifiedContractRegistry()
        reg.update_from_kalshi(
            _make_kalshi_scan(
                ("KXBTC-260225-T97000", "BTC", 97000, "above", 65, 70),
            )
        )
        entry = reg.get_by_exchange_id("KXBTC-260225-T97000")
        assert entry is not None
        assert entry.canonical.asset == "BTC"

    def test_get_by_exchange_id_polymarket(self):
        reg = UnifiedContractRegistry()
        reg.update_from_polymarket(_make_poly_scan(("ETH", 3200, 55)))
        entry = reg.get_by_exchange_id("tok_ETH_3200_yes")
        assert entry is not None
        assert entry.canonical.asset == "ETH"

    def test_get_by_exchange_id_missing(self):
        reg = UnifiedContractRegistry()
        assert reg.get_by_exchange_id("NONEXISTENT") is None

    def test_matched_sorted_by_diff(self):
        reg = UnifiedContractRegistry()
        reg.update_from_kalshi(
            _make_kalshi_scan(
                ("KXBTC-260225-T97000", "BTC", 97000, "above", 68, 72),
                ("KXETH-260225-T3200", "ETH", 3200, "above", 60, 65),
            )
        )
        reg.update_from_polymarket(
            _make_poly_scan(
                ("BTC", 97000, 65),  # diff=3
                ("ETH", 3200, 52),  # diff=8
            )
        )

        matched = reg.get_matched()
        diffs = [abs(m.price_diff_cents or 0) for m in matched]
        assert diffs == sorted(diffs, reverse=True)

    def test_unparsed_kalshi_markets_skipped(self):
        reg = UnifiedContractRegistry()
        scan = CryptoScanSummary(
            events_searched=1,
            markets_found=1,
            markets_parsed=0,
            markets=[
                CryptoScanResult(
                    ticker="KXBTC-foo",
                    title="unknown",
                    asset="BTC",
                    parsed=None,
                )
            ],
        )
        assert reg.update_from_kalshi(scan) == 0

    def test_inactive_poly_markets_skipped(self):
        reg = UnifiedContractRegistry()
        scan = PolymarketCryptoScanSummary(
            events_searched=1,
            markets_found=1,
            markets=[
                PolymarketCryptoScanResult(
                    condition_id="0x1",
                    token_id_yes="t1",
                    token_id_no="t2",
                    question="BTC above 97000",
                    slug="btc-above",
                    asset="BTC",
                    strike=97000.0,
                    expiry_date="2026-02-25",
                    direction="above",
                    yes_price_cents=65,
                    no_price_cents=35,
                    volume=100,
                    active=False,
                )
            ],
        )
        assert reg.update_from_polymarket(scan) == 0

    def test_get_all(self):
        reg = UnifiedContractRegistry()
        reg.update_from_kalshi(
            _make_kalshi_scan(
                ("KXBTC-260225-T97000", "BTC", 97000, "above", 68, 72),
            )
        )
        assert len(reg.get_all()) == 1
