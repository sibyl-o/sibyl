"""Tests for crypto market scanner."""

from __future__ import annotations

from unittest.mock import AsyncMock

import pytest

from sibyl.domains.crypto.market_scanner import CryptoMarketScanner, CryptoScanResult


@pytest.fixture
def mock_client():
    client = AsyncMock()
    return client


@pytest.fixture
def scanner(mock_client):
    return CryptoMarketScanner(mock_client)


class TestScan:
    @pytest.mark.asyncio
    async def test_empty_scan(self, scanner, mock_client):
        mock_client.get_events.return_value = []
        summary = await scanner.scan()
        assert summary.markets_found == 0
        assert summary.markets_parsed == 0

    @pytest.mark.asyncio
    async def test_scan_parses_btc_markets(self, scanner, mock_client):
        mock_client.get_events.return_value = [
            {"event_ticker": "KXBTC-260215"},
        ]
        # Every Kalshi crypto market READ LIVE on 2026-09-16 carried a
        # strike_type; that is a sample, not a guarantee about the endpoint, and
        # the code treats absence as a refusal either way (see the test below).
        # What this fixture pins is that the scanner reads the venue's field
        # rather than the ticker letter (#2283).
        mock_client.get_markets.return_value = [
            {
                "ticker": "KXBTC-260215-T95000",
                "title": "BTC above $95,000",
                "strike_type": "greater",
                "floor_strike": 95000,
                "yes_bid": 55,
                "yes_ask": 58,
                "volume": 1200,
                "open_interest": 500,
            },
            {
                "ticker": "KXBTC-260215-B95000",
                "title": "BTC $95,000-$95,499.99",
                "strike_type": "between",
                "floor_strike": 95000,
                "cap_strike": 95499.99,
                "yes_bid": 42,
                "yes_ask": 45,
                "volume": 800,
                "open_interest": 300,
            },
        ]

        # Scan only KXBTC series to avoid double-counting from default series list
        summary = await scanner.scan(series=["KXBTC"])
        assert summary.markets_found == 2
        assert summary.markets_parsed == 2

        by_asset = summary.by_asset
        assert "BTC" in by_asset
        assert len(by_asset["BTC"]) == 2
        types = {r.parsed.contract_type for r in by_asset["BTC"]}
        assert types == {"price_above", "price_between"}

    @pytest.mark.asyncio
    async def test_market_without_strike_type_is_found_but_not_parsed(self, scanner, mock_client):
        # #2283: no venue geometry -> no directional metadata. The row is still
        # reported (and grouped by its asset label) so the absence is visible.
        mock_client.get_events.return_value = [{"event_ticker": "KXBTC-260215"}]
        mock_client.get_markets.return_value = [
            {"ticker": "KXBTC-260215-T95000", "title": "BTC", "volume": 1},
        ]

        summary = await scanner.scan(series=["KXBTC"])
        assert summary.markets_found == 1
        assert summary.markets_parsed == 0
        assert summary.markets[0].parsed is None
        assert summary.markets[0].asset == "BTC"

    @pytest.mark.asyncio
    async def test_scan_ignores_non_crypto(self, scanner, mock_client):
        mock_client.get_events.return_value = [
            {"event_ticker": "KXBTC-260215"},
        ]
        mock_client.get_markets.return_value = [
            {
                "ticker": "KXNFL-26-WIN-KC",
                "title": "Chiefs win SB",
                "volume": 5000,
            },
        ]

        summary = await scanner.scan()
        assert summary.markets_found == 0

    @pytest.mark.asyncio
    async def test_scan_handles_event_error(self, scanner, mock_client):
        mock_client.get_events.side_effect = Exception("API error")
        summary = await scanner.scan()
        assert summary.markets_found == 0


class TestScanResult:
    def test_scan_result_fields(self):
        result = CryptoScanResult(
            ticker="KXBTC-260215-T95000",
            title="BTC > $95K",
            asset="BTC",
            yes_bid=55,
            yes_ask=58,
            volume=1200,
        )
        assert result.asset == "BTC"
        assert result.yes_bid == 55
