"""Tests for WeatherMarketScanner."""

from __future__ import annotations

from unittest.mock import AsyncMock, MagicMock

import pytest

from sibyl.domains.weather.market_scanner import (
    WEATHER_SERIES,
    WeatherMarketScanner,
    WeatherScanResult,
    WeatherScanSummary,
)


def _make_market(
    ticker: str, title: str = "", yes_bid: int = 40, yes_ask: int = 45, volume: int = 100
) -> dict:
    return {
        "ticker": ticker,
        "title": title or ticker,
        "yes_bid": yes_bid,
        "yes_ask": yes_ask,
        "volume": volume,
        "open_interest": 50,
    }


@pytest.fixture
def mock_client():
    client = MagicMock()
    client.get_events = AsyncMock(return_value=[])
    client.get_markets = AsyncMock(return_value=[])
    return client


@pytest.fixture
def scanner(mock_client):
    return WeatherMarketScanner(mock_client)


class TestWeatherMarketScanner:
    @pytest.mark.asyncio
    async def test_empty_scan(self, scanner):
        summary = await scanner.scan()
        assert summary.events_searched == 0
        assert summary.markets_found == 0
        assert summary.markets_parsed == 0
        assert summary.markets == []

    @pytest.mark.asyncio
    async def test_scan_finds_high_contracts(self, scanner, mock_client):
        mock_client.get_events = AsyncMock(
            return_value=[
                {"event_ticker": "KXHIGH-26JAN15"},
            ]
        )
        mock_client.get_markets = AsyncMock(
            return_value=[
                _make_market("KXHIGH-26JAN15-CHI-T35"),
                _make_market("KXHIGH-26JAN15-NYC-T40"),
            ]
        )

        summary = await scanner.scan(series=["KXHIGH"])
        assert summary.events_searched == 1
        assert summary.markets_found == 2
        assert summary.markets_parsed == 2

    @pytest.mark.asyncio
    async def test_scan_finds_low_contracts(self, scanner, mock_client):
        mock_client.get_events = AsyncMock(
            return_value=[
                {"event_ticker": "KXLOW-26JAN15"},
            ]
        )
        mock_client.get_markets = AsyncMock(
            return_value=[
                _make_market("KXLOW-26JAN15-CHI-T20"),
            ]
        )

        summary = await scanner.scan(series=["KXLOW"])
        assert summary.markets_found == 1

    @pytest.mark.asyncio
    async def test_scan_skips_unparseable(self, scanner, mock_client):
        mock_client.get_events = AsyncMock(
            return_value=[
                {"event_ticker": "KXHIGH-26JAN15"},
            ]
        )
        mock_client.get_markets = AsyncMock(
            return_value=[
                _make_market("NOT-A-WEATHER-CONTRACT"),
                _make_market("KXHIGH-26JAN15-CHI-T35"),
            ]
        )

        summary = await scanner.scan(series=["KXHIGH"])
        assert summary.markets_found == 1
        assert summary.markets_parsed == 1

    @pytest.mark.asyncio
    async def test_scan_handles_event_error(self, scanner, mock_client):
        mock_client.get_events = AsyncMock(side_effect=Exception("API error"))

        summary = await scanner.scan(series=["KXHIGH"])
        assert summary.events_searched == 0

    @pytest.mark.asyncio
    async def test_scan_handles_market_error(self, scanner, mock_client):
        mock_client.get_events = AsyncMock(
            return_value=[
                {"event_ticker": "KXHIGH-26JAN15"},
            ]
        )
        mock_client.get_markets = AsyncMock(side_effect=Exception("API error"))

        summary = await scanner.scan(series=["KXHIGH"])
        assert summary.events_searched == 1
        assert summary.markets_found == 0

    @pytest.mark.asyncio
    async def test_scan_custom_series(self, scanner, mock_client):
        mock_client.get_events = AsyncMock(return_value=[])
        await scanner.scan(series=["KXHIGH"])
        # Should only call get_events once (one series)
        assert mock_client.get_events.call_count == 1

    def test_by_city_grouping(self):
        r1 = WeatherScanResult(ticker="KXHIGH-26JAN15-CHI-T35", title="", city="CHI")
        r2 = WeatherScanResult(ticker="KXHIGH-26JAN15-NYC-T40", title="", city="NYC")
        r3 = WeatherScanResult(ticker="KXLOW-26JAN15-CHI-T20", title="", city="CHI")
        summary = WeatherScanSummary(markets=[r1, r2, r3])
        groups = summary.by_city
        assert len(groups["CHI"]) == 2
        assert len(groups["NYC"]) == 1

    def test_by_type_grouping(self):
        r1 = WeatherScanResult(ticker="t1", title="", city="CHI", contract_type="daily_high")
        r2 = WeatherScanResult(ticker="t2", title="", city="NYC", contract_type="daily_low")
        r3 = WeatherScanResult(ticker="t3", title="", city="CHI", contract_type="daily_high")
        summary = WeatherScanSummary(markets=[r1, r2, r3])
        groups = summary.by_type
        assert len(groups["daily_high"]) == 2
        assert len(groups["daily_low"]) == 1

    @pytest.mark.asyncio
    async def test_parsed_fields_populated(self, scanner, mock_client):
        mock_client.get_events = AsyncMock(
            return_value=[
                {"event_ticker": "KXHIGH-26JAN15"},
            ]
        )
        mock_client.get_markets = AsyncMock(
            return_value=[
                _make_market("KXHIGH-26JAN15-CHI-T35"),
            ]
        )

        summary = await scanner.scan(series=["KXHIGH"])
        result = summary.markets[0]
        assert result.city == "CHI"
        assert result.target_date == "2026-01-15"
        assert result.threshold == 35
        assert result.contract_type == "daily_high"
        assert result.yes_bid == 40
        assert result.yes_ask == 45

    def test_weather_series_includes_snow_rain(self):
        """WEATHER_SERIES should include all 4 contract types."""
        assert "KXHIGH" in WEATHER_SERIES
        assert "KXLOW" in WEATHER_SERIES
        assert "KXSNOW" in WEATHER_SERIES
        assert "KXRAIN" in WEATHER_SERIES

    @pytest.mark.asyncio
    async def test_scan_finds_snow_contracts(self, scanner, mock_client):
        mock_client.get_events = AsyncMock(
            return_value=[
                {"event_ticker": "KXSNOW-26JAN15"},
            ]
        )
        mock_client.get_markets = AsyncMock(
            return_value=[
                _make_market("KXSNOW-26JAN15-CHI-S6"),
            ]
        )

        summary = await scanner.scan(series=["KXSNOW"])
        assert summary.markets_found == 1
        assert summary.markets[0].contract_type == "snowfall"
        assert summary.markets[0].threshold == 6.0

    @pytest.mark.asyncio
    async def test_scan_finds_rain_contracts(self, scanner, mock_client):
        mock_client.get_events = AsyncMock(
            return_value=[
                {"event_ticker": "KXRAIN-26JAN15"},
            ]
        )
        mock_client.get_markets = AsyncMock(
            return_value=[
                _make_market("KXRAIN-26JAN15-NYC-R0.5"),
            ]
        )

        summary = await scanner.scan(series=["KXRAIN"])
        assert summary.markets_found == 1
        assert summary.markets[0].contract_type == "precipitation"
        assert summary.markets[0].threshold == 0.5
