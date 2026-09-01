"""Tests for NFL market scanner."""

from __future__ import annotations

from unittest.mock import AsyncMock, MagicMock

import pytest

from sibyl.domains.nfl.market_scanner import NFLMarketScanner


def _make_market(
    ticker: str = "KXSB-25-KC",
    event_ticker: str = "KXSB-25",
    title: str = "Will the Chiefs win Super Bowl LIX?",
    status: str = "active",
    market_type: str = "binary",
    yes_bid: int = 45,
    yes_ask: int = 48,
    last_price: int = 46,
    volume: int = 5000,
    open_interest: int = 1200,
    expiry: str | None = "2025-02-09T23:00:00Z",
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
    event_ticker: str = "KXSB-25",
    series_ticker: str = "KXSB",
    title: str = "Super Bowl LIX Winner",
    status: str = "open",
) -> dict:
    return {
        "event_ticker": event_ticker,
        "series_ticker": series_ticker,
        "title": title,
        "category": "sports",
        "market_count": 32,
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
def scanner(mock_client: MagicMock) -> NFLMarketScanner:
    return NFLMarketScanner(mock_client)


# ============================================================
# Classification
# ============================================================


class TestClassifyGroup:
    def test_sb_is_futures(self):
        group = NFLMarketScanner._classify_group("KXSB-25-KC", "KXSB", "")
        assert group == "futures"

    def test_afc_is_futures(self):
        group = NFLMarketScanner._classify_group("KXAFC-25-BUF", "KXAFC", "")
        assert group == "futures"

    def test_nfc_is_futures(self):
        group = NFLMarketScanner._classify_group("KXNFC-25-PHI", "KXNFC", "")
        assert group == "futures"

    def test_game_level(self):
        group = NFLMarketScanner._classify_group(
            "KXNFL-26-WIN-KC",
            "KXNFL",
            "",
        )
        assert group == "game"

    def test_prepack_is_parlay(self):
        group = NFLMarketScanner._classify_group(
            "KXNFLPREPACK-123",
            "KXNFLPREPACK",
            "",
        )
        assert group == "parlay"

    def test_multigame_is_parlay(self):
        group = NFLMarketScanner._classify_group(
            "KXMVESPORTSMULTIGAMEEXTENDED-abc",
            "KXMVE",
            "",
        )
        assert group == "parlay"

    def test_title_fallback_futures(self):
        group = NFLMarketScanner._classify_group(
            "UNKNOWN-TICKER",
            "UNKNOWN",
            "Win Super Bowl LXII",
        )
        assert group == "futures"

    def test_title_fallback_game(self):
        group = NFLMarketScanner._classify_group(
            "UNKNOWN-TICKER",
            "UNKNOWN",
            "KC -3.5 spread vs BUF",
        )
        assert group == "game"

    def test_unknown_fallback(self):
        group = NFLMarketScanner._classify_group(
            "UNKNOWN-TICKER",
            "UNKNOWN",
            "Something else",
        )
        assert group == "unknown"


# ============================================================
# is_nfl_market
# ============================================================


class TestIsNFLMarket:
    def test_nfl_keyword(self):
        assert NFLMarketScanner.is_nfl_market("NFL Week 1 Chiefs vs Ravens")

    def test_super_bowl(self):
        assert NFLMarketScanner.is_nfl_market("Super Bowl LIX Winner")

    def test_team_name(self):
        assert NFLMarketScanner.is_nfl_market("Will the Chiefs win?")

    def test_not_nfl(self):
        assert not NFLMarketScanner.is_nfl_market("Bitcoin above $100K?")

    def test_afc_keyword(self):
        assert NFLMarketScanner.is_nfl_market("AFC Championship game")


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
        """Scan searches all known series tickers."""
        sb_event = _make_event("KXSB-25", "KXSB")
        sb_market = _make_market("KXSB-25-KC", "KXSB-25")

        mock_client.get_events = AsyncMock(
            side_effect=lambda **kw: [sb_event] if kw.get("series_ticker") == "KXSB" else [],
        )
        mock_client.get_markets = AsyncMock(return_value=[sb_market])

        summary = await scanner.scan()
        assert summary.markets_found == 1
        assert summary.markets[0].ticker == "KXSB-25-KC"
        assert summary.markets[0].market_group == "futures"

    @pytest.mark.asyncio
    async def test_scan_deduplicates(self, mock_client, scanner):
        """Same market found via multiple series is only reported once."""
        event = _make_event("KXSB-25", "KXSB")
        market = _make_market("KXSB-25-KC")

        # Both series return the same event/market
        mock_client.get_events = AsyncMock(return_value=[event])
        mock_client.get_markets = AsyncMock(return_value=[market])

        summary = await scanner.scan()
        # Even though 7 series are searched and each returns the same event,
        # the market should appear only once
        assert summary.markets_found == 1

    @pytest.mark.asyncio
    async def test_scan_filters_inactive(self, mock_client, scanner):
        """Inactive markets are excluded by default."""
        event = _make_event()
        active = _make_market("KXSB-25-KC", status="active")
        closed = _make_market("KXSB-25-PHI", status="closed")

        mock_client.get_events = AsyncMock(return_value=[event])
        mock_client.get_markets = AsyncMock(return_value=[active, closed])

        summary = await scanner.scan()
        assert summary.markets_found == 1
        assert summary.markets[0].ticker == "KXSB-25-KC"

    @pytest.mark.asyncio
    async def test_scan_include_inactive(self, mock_client, scanner):
        """include_inactive=True returns all markets."""
        event = _make_event()
        active = _make_market("KXSB-25-KC", status="active")
        closed = _make_market("KXSB-25-PHI", status="closed")

        mock_client.get_events = AsyncMock(return_value=[event])
        mock_client.get_markets = AsyncMock(return_value=[active, closed])

        summary = await scanner.scan(include_inactive=True)
        assert summary.markets_found == 2

    @pytest.mark.asyncio
    async def test_scan_parses_known_tickers(self, mock_client, scanner):
        """Markets with known ticker format are parsed."""
        event = _make_event()
        market = _make_market("KXSB-25-KC")

        mock_client.get_events = AsyncMock(return_value=[event])
        mock_client.get_markets = AsyncMock(return_value=[market])

        summary = await scanner.scan()
        assert summary.markets_parsed == 1
        assert summary.markets[0].parsed is not None
        assert summary.markets[0].parsed.contract_type == "super_bowl"

    @pytest.mark.asyncio
    async def test_scan_handles_api_errors(self, mock_client, scanner):
        """API errors for one series don't stop scanning others."""
        mock_client.get_events = AsyncMock(
            side_effect=[
                Exception("API error"),  # First series fails
                [],  # Others return empty
                [],
                [],
                [],
                [],
                [],
                [],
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
                "event_ticker": "KXSB-25",
                "markets": [
                    _make_market("KXSB-25-KC"),
                    _make_market("KXSB-25-PHI"),
                ],
            },
        )

        results = await scanner.scan_event("KXSB-25")
        assert len(results) == 2
        tickers = {r.ticker for r in results}
        assert "KXSB-25-KC" in tickers
        assert "KXSB-25-PHI" in tickers


# ============================================================
# ScanResult and ScanSummary
# ============================================================


class TestScanSummary:
    @pytest.mark.asyncio
    async def test_by_group(self, mock_client, scanner):
        """by_group property groups markets correctly."""
        event = _make_event()
        markets = [
            _make_market("KXSB-25-KC", volume=100),
            _make_market("KXSB-25-PHI", volume=200),
        ]
        mock_client.get_events = AsyncMock(
            side_effect=lambda **kw: [event] if kw.get("series_ticker") == "KXSB" else [],
        )
        mock_client.get_markets = AsyncMock(return_value=markets)

        summary = await scanner.scan()
        groups = summary.by_group
        assert "futures" in groups
        assert len(groups["futures"]) == 2

    @pytest.mark.asyncio
    async def test_active_property(self, mock_client, scanner):
        """active property filters to active/open markets."""
        event = _make_event()
        markets = [
            _make_market("KXSB-25-KC", status="active"),
            _make_market("KXSB-25-PHI", status="open"),
        ]
        mock_client.get_events = AsyncMock(return_value=[event])
        mock_client.get_markets = AsyncMock(return_value=markets)

        summary = await scanner.scan()
        assert len(summary.active) == 2


# ============================================================
# Series discovery
# ============================================================


class TestSeriesDiscovery:
    """Live API 2026-08-29: get_events(series_ticker='KXNFL') returns ZERO open
    events; KXNFLGAME is its own series (34 events). The scanner must query it."""

    def test_kxnflgame_is_a_listed_series(self) -> None:
        from sibyl.domains.nfl.market_scanner import NFL_SERIES_TICKERS

        assert "KXNFLGAME" in NFL_SERIES_TICKERS

    @pytest.mark.asyncio
    async def test_scan_queries_kxnflgame_series(self, mock_client: MagicMock) -> None:
        async def _events(*, series_ticker: str, status: str | None = None, **_kw):
            if series_ticker == "KXNFLGAME":
                return [_make_event("KXNFLGAME-26SEP10SFLAR", series_ticker="KXNFLGAME")]
            return []

        mock_client.get_events = AsyncMock(side_effect=_events)
        mock_client.get_markets = AsyncMock(
            return_value=[
                _make_market("KXNFLGAME-26SEP10SFLAR-SF", event_ticker="KXNFLGAME-26SEP10SFLAR"),
                _make_market("KXNFLGAME-26SEP10SFLAR-LAR", event_ticker="KXNFLGAME-26SEP10SFLAR"),
            ]
        )
        scanner = NFLMarketScanner(mock_client)
        summary = await scanner.scan(status="open")
        queried = {c.kwargs["series_ticker"] for c in mock_client.get_events.call_args_list}
        assert "KXNFLGAME" in queried
        assert {m.ticker for m in summary.markets} == {
            "KXNFLGAME-26SEP10SFLAR-SF",
            "KXNFLGAME-26SEP10SFLAR-LAR",
        }
