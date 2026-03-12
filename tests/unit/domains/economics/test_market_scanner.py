"""Tests for economics market scanner."""

from __future__ import annotations

from unittest.mock import AsyncMock, MagicMock

import pytest

from sibyl.domains.economics.market_scanner import (
    ECONOMICS_SERIES_TICKERS,
    EconomicsMarketScanner,
    EconomicsScanResult,
    EconomicsScanSummary,
)


@pytest.fixture
def mock_client():
    client = AsyncMock()
    client.get_events = AsyncMock(return_value=[])
    client.get_markets = AsyncMock(return_value=[])
    client.get_event = AsyncMock(return_value={"markets": []})
    return client


@pytest.fixture
def scanner(mock_client):
    return EconomicsMarketScanner(mock_client)


class TestSeriesTickers:
    def test_contains_core_prefixes(self):
        assert "KXCPI" in ECONOMICS_SERIES_TICKERS
        assert "KXGDP" in ECONOMICS_SERIES_TICKERS
        assert "KXRATECUTCOUNT" in ECONOMICS_SERIES_TICKERS
        assert "KXPAYROLLS" in ECONOMICS_SERIES_TICKERS

    def test_contains_new_prefixes(self):
        assert "KXRETAIL" in ECONOMICS_SERIES_TICKERS
        assert "KXPCE" in ECONOMICS_SERIES_TICKERS
        assert "KXUNEMPLOYMENT" in ECONOMICS_SERIES_TICKERS


class TestScanResult:
    def test_dataclass_creation(self):
        result = EconomicsScanResult(
            ticker="KXCPI-26MAR",
            event_ticker="KXCPI-26MAR-EV",
            title="CPI March 2026",
            status="active",
            market_type="binary",
            yes_bid=55,
            yes_ask=60,
            last_price=57,
            volume=100,
            open_interest=50,
            expiry="2026-03-15",
            indicator_group="cpi",
        )
        assert result.ticker == "KXCPI-26MAR"
        assert result.indicator_group == "cpi"
        assert result.parsed is None


class TestScanSummary:
    def test_by_indicator(self):
        summary = EconomicsScanSummary(
            markets=[
                EconomicsScanResult(
                    ticker="KXCPI-26MAR",
                    event_ticker="",
                    title="",
                    status="active",
                    market_type="",
                    yes_bid=0,
                    yes_ask=0,
                    last_price=0,
                    volume=0,
                    open_interest=0,
                    expiry=None,
                    indicator_group="cpi",
                ),
                EconomicsScanResult(
                    ticker="KXGDP-26Q1",
                    event_ticker="",
                    title="",
                    status="active",
                    market_type="",
                    yes_bid=0,
                    yes_ask=0,
                    last_price=0,
                    volume=0,
                    open_interest=0,
                    expiry=None,
                    indicator_group="gdp",
                ),
                EconomicsScanResult(
                    ticker="KXCPI-26APR",
                    event_ticker="",
                    title="",
                    status="active",
                    market_type="",
                    yes_bid=0,
                    yes_ask=0,
                    last_price=0,
                    volume=0,
                    open_interest=0,
                    expiry=None,
                    indicator_group="cpi",
                ),
            ]
        )
        by_ind = summary.by_indicator
        assert len(by_ind["cpi"]) == 2
        assert len(by_ind["gdp"]) == 1

    def test_active_filter(self):
        summary = EconomicsScanSummary(
            markets=[
                EconomicsScanResult(
                    ticker="KXCPI-26MAR",
                    event_ticker="",
                    title="",
                    status="active",
                    market_type="",
                    yes_bid=0,
                    yes_ask=0,
                    last_price=0,
                    volume=0,
                    open_interest=0,
                    expiry=None,
                    indicator_group="cpi",
                ),
                EconomicsScanResult(
                    ticker="KXCPI-25DEC",
                    event_ticker="",
                    title="",
                    status="closed",
                    market_type="",
                    yes_bid=0,
                    yes_ask=0,
                    last_price=0,
                    volume=0,
                    open_interest=0,
                    expiry=None,
                    indicator_group="cpi",
                ),
            ]
        )
        assert len(summary.active) == 1

    def test_empty_summary(self):
        summary = EconomicsScanSummary()
        assert summary.markets == []
        assert summary.by_indicator == {}
        assert summary.active == []


class TestScannerScan:
    @pytest.mark.asyncio
    async def test_scan_empty(self, scanner, mock_client):
        summary = await scanner.scan()
        assert summary.markets_found == 0

    @pytest.mark.asyncio
    async def test_scan_with_markets(self, scanner, mock_client):
        mock_client.get_events.return_value = [{"event_ticker": "KXCPI-26MAR"}]
        mock_client.get_markets.return_value = [
            {
                "ticker": "KXCPI-26MAR-T3.5",
                "title": "CPI above 3.5%",
                "status": "active",
                "market_type": "binary",
                "yes_bid": 40,
                "yes_ask": 45,
                "last_price": 42,
                "volume": 200,
                "open_interest": 100,
                "expiry": "2026-03-15",
            },
        ]
        summary = await scanner.scan()
        assert summary.markets_found >= 1
        assert summary.markets[0].indicator_group == "cpi"

    @pytest.mark.asyncio
    async def test_scan_deduplicates(self, scanner, mock_client):
        mock_client.get_events.return_value = [
            {"event_ticker": "KXCPI-26MAR"},
            {"event_ticker": "KXCPI-26MAR"},  # Duplicate event
        ]
        mock_client.get_markets.return_value = [
            {"ticker": "KXCPI-26MAR-T3.5", "title": "CPI", "status": "active"},
        ]
        summary = await scanner.scan()
        # Should only have 1 market despite 2 events returning same ticker
        assert summary.markets_found == 1

    @pytest.mark.asyncio
    async def test_scan_filters_inactive(self, scanner, mock_client):
        mock_client.get_events.return_value = [{"event_ticker": "KXCPI-26MAR"}]
        mock_client.get_markets.return_value = [
            {"ticker": "KXCPI-26MAR-T3.5", "title": "CPI", "status": "settled"},
        ]
        summary = await scanner.scan(include_inactive=False)
        assert summary.markets_found == 0


class TestClassifyIndicator:
    def test_from_parsed_metadata(self):
        parsed = MagicMock()
        parsed.extra = {"indicator": "CPI"}
        group = EconomicsMarketScanner._classify_indicator("", "", parsed)
        assert group == "cpi"

    def test_from_ticker_prefix(self):
        assert EconomicsMarketScanner._classify_indicator("KXCPI-26MAR", "", None) == "cpi"
        assert EconomicsMarketScanner._classify_indicator("KXGDP-26Q1", "", None) == "gdp"
        assert (
            EconomicsMarketScanner._classify_indicator("KXRATECUTCOUNT-26DEC31", "", None)
            == "rate_cuts"
        )
        assert (
            EconomicsMarketScanner._classify_indicator("KXPAYROLLS-26MAR", "", None) == "payrolls"
        )
        assert (
            EconomicsMarketScanner._classify_indicator("KXUNEMPLOYMENT-26MAR", "", None)
            == "unemployment"
        )
        assert EconomicsMarketScanner._classify_indicator("KXPCE-26MAR", "", None) == "pce"
        assert EconomicsMarketScanner._classify_indicator("KXRETAIL-26MAR", "", None) == "retail"

    def test_from_title_fallback(self):
        assert (
            EconomicsMarketScanner._classify_indicator("UNKNOWN-123", "CPI release", None) == "cpi"
        )
        assert (
            EconomicsMarketScanner._classify_indicator("UNKNOWN-123", "GDP growth", None) == "gdp"
        )

    def test_unknown(self):
        assert (
            EconomicsMarketScanner._classify_indicator("UNKNOWN-123", "something", None) == "other"
        )


class TestAutoDiscover:
    """auto_discover() returns parseable active tickers."""

    @pytest.mark.asyncio
    async def test_returns_parseable_tickers(self, scanner, mock_client):
        mock_client.get_events.return_value = [{"event_ticker": "KXCPI-26MAR"}]
        mock_client.get_markets.return_value = [
            {
                "ticker": "KXCPI-26MAR-T3.5",
                "title": "CPI above 3.5%",
                "status": "active",
                "market_type": "binary",
                "yes_bid": 40,
                "yes_ask": 45,
                "last_price": 42,
                "volume": 200,
                "open_interest": 100,
                "expiry": "2026-03-15",
            },
        ]
        tickers = await scanner.auto_discover()
        assert isinstance(tickers, list)
        # KXCPI-26MAR-T3.5 is parseable by EconomicsContractParser
        assert "KXCPI-26MAR-T3.5" in tickers

    @pytest.mark.asyncio
    async def test_empty_when_no_markets(self, scanner, mock_client):
        tickers = await scanner.auto_discover()
        assert tickers == []

    @pytest.mark.asyncio
    async def test_excludes_unparseable(self, scanner, mock_client):
        mock_client.get_events.return_value = [{"event_ticker": "KXCPI-26MAR"}]
        mock_client.get_markets.return_value = [
            {
                "ticker": "RANDOM-UNKNOWN-TICKER",
                "title": "Unknown",
                "status": "active",
            },
        ]
        tickers = await scanner.auto_discover()
        assert tickers == []
