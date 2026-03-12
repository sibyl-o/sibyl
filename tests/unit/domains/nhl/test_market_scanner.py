"""Tests for NHL market scanner."""

from __future__ import annotations

from unittest.mock import AsyncMock, MagicMock

import pytest

from sibyl.domains.nhl.market_scanner import NHLMarketScanner, NHLScanSummary


def _make_market(
    ticker: str = "KXNHLGAME-26JAN15BOSTOR-BOS",
    event_ticker: str = "KXNHLGAME-26JAN15BOSTOR",
    title: str = "Will the Bruins win vs Maple Leafs?",
    status: str = "active",
    market_type: str = "binary",
    yes_bid: int = 55,
    yes_ask: int = 58,
    last_price: int = 56,
    volume: int = 3000,
    open_interest: int = 800,
    expiry: str | None = "2026-01-15T23:00:00Z",
) -> dict:
    return {
        "ticker": ticker,
        "event_ticker": event_ticker,
        "title": title,
        "status": status,
        "market_type": market_type,
        "yes_bid": yes_bid,
        "yes_ask": yes_ask,
        "last_price": last_price,
        "volume": volume,
        "open_interest": open_interest,
        "expiry": expiry,
    }


def _make_event(
    event_ticker: str = "KXNHLGAME-26JAN15BOSTOR",
    series_ticker: str = "KXNHLGAME",
    title: str = "Bruins vs Maple Leafs",
    status: str = "open",
) -> dict:
    return {
        "event_ticker": event_ticker,
        "series_ticker": series_ticker,
        "title": title,
        "category": "sports",
        "market_count": 6,
        "status": status,
    }


@pytest.fixture
def mock_client() -> MagicMock:
    client = MagicMock()
    client.get_events = AsyncMock(return_value=[])
    client.get_event = AsyncMock(return_value={})
    client.get_markets = AsyncMock(return_value=[])
    client.close = AsyncMock()
    return client


@pytest.fixture
def scanner(mock_client: MagicMock) -> NHLMarketScanner:
    return NHLMarketScanner(mock_client)


# ============================================================
# Classification
# ============================================================


class TestClassifyGroup:
    def test_kxnhlgame_series_is_game(self):
        group = NHLMarketScanner._classify_group(
            "KXNHLGAME-26JAN15BOSTOR-BOS",
            "KXNHLGAME",
            "",
        )
        assert group == "game"

    def test_kxnhl_series_is_futures(self):
        group = NHLMarketScanner._classify_group(
            "KXNHL-26-BOS",
            "KXNHL",
            "",
        )
        assert group == "futures"

    def test_puck_line_ticker_is_game(self):
        group = NHLMarketScanner._classify_group(
            "KXNHLGAME-26JAN15BOSTOR-PL-BOS-1.5",
            "UNKNOWN",
            "",
        )
        assert group == "game"

    def test_total_ticker_is_game(self):
        group = NHLMarketScanner._classify_group(
            "KXNHLGAME-26JAN15BOSTOR-TOTAL-O6.5",
            "UNKNOWN",
            "",
        )
        assert group == "game"

    def test_title_fallback_stanley_cup_is_futures(self):
        group = NHLMarketScanner._classify_group(
            "UNKNOWN-TICKER",
            "UNKNOWN",
            "Win the Stanley Cup",
        )
        assert group == "futures"

    def test_title_fallback_conference_is_futures(self):
        group = NHLMarketScanner._classify_group(
            "UNKNOWN-TICKER",
            "UNKNOWN",
            "Win the Eastern Conference",
        )
        assert group == "futures"

    def test_title_fallback_moneyline_is_game(self):
        group = NHLMarketScanner._classify_group(
            "UNKNOWN-TICKER",
            "UNKNOWN",
            "Bruins moneyline vs Leafs",
        )
        assert group == "game"

    def test_title_fallback_over_is_game(self):
        group = NHLMarketScanner._classify_group(
            "UNKNOWN-TICKER",
            "UNKNOWN",
            "Over 6.5 goals",
        )
        assert group == "game"

    def test_unknown_fallback(self):
        group = NHLMarketScanner._classify_group(
            "UNKNOWN-TICKER",
            "UNKNOWN",
            "Something else",
        )
        assert group == "unknown"


# ============================================================
# Scan
# ============================================================


class TestScan:
    @pytest.mark.asyncio
    async def test_scan_aggregates_across_series(
        self,
        mock_client,
        scanner,
    ):
        """Scan searches both series tickers (KXNHLGAME + KXNHL)."""
        game_event = _make_event("KXNHLGAME-26JAN15BOSTOR", "KXNHLGAME")
        game_market = _make_market(
            "KXNHLGAME-26JAN15BOSTOR-BOS",
            "KXNHLGAME-26JAN15BOSTOR",
        )
        futures_event = _make_event("KXNHL-26", "KXNHL", "Stanley Cup Winner")
        futures_market = _make_market(
            "KXNHL-26-BOS",
            "KXNHL-26",
            title="Bruins to win Stanley Cup",
        )

        mock_client.get_events = AsyncMock(
            side_effect=lambda **kw: (
                [game_event]
                if kw.get("series_ticker") == "KXNHLGAME"
                else [futures_event]
                if kw.get("series_ticker") == "KXNHL"
                else []
            ),
        )
        mock_client.get_markets = AsyncMock(
            side_effect=lambda **kw: (
                [game_market]
                if kw.get("event_ticker") == "KXNHLGAME-26JAN15BOSTOR"
                else [futures_market]
                if kw.get("event_ticker") == "KXNHL-26"
                else []
            ),
        )

        summary = await scanner.scan()
        assert summary.markets_found == 2
        tickers = {m.ticker for m in summary.markets}
        assert "KXNHLGAME-26JAN15BOSTOR-BOS" in tickers
        assert "KXNHL-26-BOS" in tickers

        groups = summary.by_group
        assert "game" in groups
        assert "futures" in groups

    @pytest.mark.asyncio
    async def test_scan_deduplicates(self, mock_client, scanner):
        """Same market found via multiple series is only reported once."""
        event = _make_event("KXNHLGAME-26JAN15BOSTOR", "KXNHLGAME")
        market = _make_market("KXNHLGAME-26JAN15BOSTOR-BOS")

        # Both series return the same event/market
        mock_client.get_events = AsyncMock(return_value=[event])
        mock_client.get_markets = AsyncMock(return_value=[market])

        summary = await scanner.scan()
        # Even though 2 series are searched and each returns the same event,
        # the market should appear only once
        assert summary.markets_found == 1

    @pytest.mark.asyncio
    async def test_scan_filters_inactive(self, mock_client, scanner):
        """Inactive markets are excluded by default."""
        event = _make_event()
        active = _make_market("KXNHLGAME-26JAN15BOSTOR-BOS", status="active")
        closed = _make_market("KXNHLGAME-26JAN15BOSTOR-TOR", status="closed")

        mock_client.get_events = AsyncMock(return_value=[event])
        mock_client.get_markets = AsyncMock(return_value=[active, closed])

        summary = await scanner.scan()
        assert summary.markets_found == 1
        assert summary.markets[0].ticker == "KXNHLGAME-26JAN15BOSTOR-BOS"

    @pytest.mark.asyncio
    async def test_scan_include_inactive(self, mock_client, scanner):
        """include_inactive=True returns all markets."""
        event = _make_event()
        active = _make_market("KXNHLGAME-26JAN15BOSTOR-BOS", status="active")
        closed = _make_market("KXNHLGAME-26JAN15BOSTOR-TOR", status="closed")

        mock_client.get_events = AsyncMock(return_value=[event])
        mock_client.get_markets = AsyncMock(return_value=[active, closed])

        summary = await scanner.scan(include_inactive=True)
        assert summary.markets_found == 2

    @pytest.mark.asyncio
    async def test_scan_parses_known_tickers(self, mock_client, scanner):
        """Markets with known ticker format are parsed."""
        event = _make_event()
        market = _make_market("KXNHLGAME-26JAN15BOSTOR-BOS")

        mock_client.get_events = AsyncMock(
            side_effect=lambda **kw: [event] if kw.get("series_ticker") == "KXNHLGAME" else [],
        )
        mock_client.get_markets = AsyncMock(return_value=[market])

        summary = await scanner.scan()
        assert summary.markets_parsed == 1
        assert summary.markets[0].parsed is not None
        assert summary.markets[0].parsed.contract_type == "moneyline"

    @pytest.mark.asyncio
    async def test_scan_handles_api_errors(self, mock_client, scanner):
        """API errors for one series don't stop scanning others."""
        mock_client.get_events = AsyncMock(
            side_effect=[
                Exception("API error"),  # First series fails
                [],  # Second returns empty
            ],
        )

        summary = await scanner.scan()
        assert summary.markets_found == 0

    @pytest.mark.asyncio
    async def test_scan_empty_exchange(self, mock_client, scanner):
        """No events found returns empty summary."""
        summary = await scanner.scan()
        assert summary.markets_found == 0
        assert summary.markets_parsed == 0
        assert summary.markets == []


# ============================================================
# Scan Event
# ============================================================


class TestScanEvent:
    @pytest.mark.asyncio
    async def test_scan_single_event(self, mock_client, scanner):
        """scan_event fetches a single event and its inline markets."""
        mock_client.get_event = AsyncMock(
            return_value={
                "event_ticker": "KXNHLGAME-26JAN15BOSTOR",
                "markets": [
                    _make_market("KXNHLGAME-26JAN15BOSTOR-BOS"),
                    _make_market("KXNHLGAME-26JAN15BOSTOR-TOR"),
                ],
            },
        )

        results = await scanner.scan_event("KXNHLGAME-26JAN15BOSTOR")
        assert len(results) == 2
        tickers = {r.ticker for r in results}
        assert "KXNHLGAME-26JAN15BOSTOR-BOS" in tickers
        assert "KXNHLGAME-26JAN15BOSTOR-TOR" in tickers


# ============================================================
# NHLScanSummary
# ============================================================


class TestScanSummary:
    @pytest.mark.asyncio
    async def test_by_group_and_by_type(self, mock_client, scanner):
        """by_group and by_type properties group markets correctly."""
        game_event = _make_event("KXNHLGAME-26JAN15BOSTOR", "KXNHLGAME")
        game_market = _make_market(
            "KXNHLGAME-26JAN15BOSTOR-BOS",
            "KXNHLGAME-26JAN15BOSTOR",
        )
        futures_event = _make_event("KXNHL-26", "KXNHL", "Stanley Cup Winner")
        futures_market = _make_market(
            "KXNHL-26-BOS",
            "KXNHL-26",
            title="Bruins to win Stanley Cup",
        )

        mock_client.get_events = AsyncMock(
            side_effect=lambda **kw: (
                [game_event]
                if kw.get("series_ticker") == "KXNHLGAME"
                else [futures_event]
                if kw.get("series_ticker") == "KXNHL"
                else []
            ),
        )
        mock_client.get_markets = AsyncMock(
            side_effect=lambda **kw: (
                [game_market]
                if kw.get("event_ticker") == "KXNHLGAME-26JAN15BOSTOR"
                else [futures_market]
                if kw.get("event_ticker") == "KXNHL-26"
                else []
            ),
        )

        summary = await scanner.scan()

        groups = summary.by_group
        assert "game" in groups
        assert "futures" in groups
        assert len(groups["game"]) == 1
        assert len(groups["futures"]) == 1

        types = summary.by_type
        assert "moneyline" in types
        assert "stanley_cup" in types

    @pytest.mark.asyncio
    async def test_active_property(self, mock_client, scanner):
        """active property filters to active/open markets."""
        event = _make_event()
        markets = [
            _make_market("KXNHLGAME-26JAN15BOSTOR-BOS", status="active"),
            _make_market("KXNHLGAME-26JAN15BOSTOR-TOR", status="open"),
        ]
        mock_client.get_events = AsyncMock(return_value=[event])
        mock_client.get_markets = AsyncMock(return_value=markets)

        summary = await scanner.scan()
        assert len(summary.active) == 2
