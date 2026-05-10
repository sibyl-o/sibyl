"""Tests for MLB market scanner."""

from __future__ import annotations

from unittest.mock import AsyncMock, MagicMock

import pytest

from sibyl.domains.mlb.market_scanner import MLB_SERIES_TICKERS, MLBMarketScanner


class TestSeriesTickerCoverage:
    """Regression: the scanner must enumerate KXMLBGAME (daily games), not just
    the season-long KXMLB futures series. Verified against live Kalshi
    2026-05-10 — KXMLBGAME had 36 open events while KXMLB had only the
    World Series. Before this fix the paper-MLB trader cycled with
    ``0 contracts polled`` even mid-season.
    """

    def test_kxmlbgame_in_series_list(self):
        assert "KXMLBGAME" in MLB_SERIES_TICKERS

    def test_kxmlb_still_in_series_list(self):
        # Keep the season-long futures series too — World Series, pennants.
        assert "KXMLB" in MLB_SERIES_TICKERS

    def test_kxmlbhr_in_series_list(self):
        # Per-player home-run threshold contracts.
        assert "KXMLBHR" in MLB_SERIES_TICKERS


def _make_market(
    ticker: str = "KXMLB-26-WIN-NYY",
    event_ticker: str = "KXMLB-26",
    title: str = "Will the Yankees win?",
    status: str = "active",
    market_type: str = "binary",
    yes_bid: int = 52,
    yes_ask: int = 55,
    last_price: int = 53,
    volume: int = 3200,
    open_interest: int = 800,
    expiry: str | None = "2026-10-30T23:00:00Z",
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
    event_ticker: str = "KXMLB-26",
    series_ticker: str = "KXMLB",
    title: str = "MLB 2026 Season",
    status: str = "open",
) -> dict:
    return {
        "event_ticker": event_ticker,
        "series_ticker": series_ticker,
        "title": title,
        "category": "sports",
        "market_count": 30,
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
def scanner(mock_client: MagicMock) -> MLBMarketScanner:
    return MLBMarketScanner(mock_client)


# ============================================================
# Classification
# ============================================================


class TestClassifyGroup:
    def test_win_ticker_is_game(self):
        group = MLBMarketScanner._classify_group("KXMLB-26-WIN-NYY", "")
        assert group == "game"

    def test_spread_ticker_is_game(self):
        group = MLBMarketScanner._classify_group("KXMLB-26-SPREAD-LAD-1.5", "")
        assert group == "game"

    def test_total_ticker_is_game(self):
        group = MLBMarketScanner._classify_group("KXMLB-26-TOTAL-O8.5", "")
        assert group == "game"

    def test_ws_ticker_is_futures(self):
        group = MLBMarketScanner._classify_group("KXMLB-26-WS-NYY", "")
        assert group == "futures"

    def test_pennant_ticker_is_futures(self):
        group = MLBMarketScanner._classify_group("KXMLB-26-PENNANT-AL-NYY", "")
        assert group == "futures"

    def test_div_ticker_is_futures(self):
        group = MLBMarketScanner._classify_group("KXMLB-26-DIV-ALE-NYY", "")
        assert group == "futures"

    def test_title_fallback_futures(self):
        group = MLBMarketScanner._classify_group(
            "UNKNOWN-TICKER",
            "World Series winner 2026",
        )
        assert group == "futures"

    def test_title_fallback_game(self):
        group = MLBMarketScanner._classify_group(
            "UNKNOWN-TICKER",
            "NYY -1.5 spread vs BOS",
        )
        assert group == "game"

    def test_unknown_fallback(self):
        group = MLBMarketScanner._classify_group(
            "UNKNOWN-TICKER",
            "Something else entirely",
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
        """Scan searches the KXMLB series ticker."""
        event = _make_event("KXMLB-26", "KXMLB")
        market = _make_market("KXMLB-26-WIN-NYY", "KXMLB-26")

        mock_client.get_events = AsyncMock(
            side_effect=lambda **kw: [event] if kw.get("series_ticker") == "KXMLB" else [],
        )
        mock_client.get_markets = AsyncMock(return_value=[market])

        summary = await scanner.scan()
        assert summary.markets_found == 1
        assert summary.markets[0].ticker == "KXMLB-26-WIN-NYY"
        assert summary.markets[0].market_group == "game"

    @pytest.mark.asyncio
    async def test_scan_unions_kxmlb_and_kxmlbgame(self, mock_client, scanner):
        """Daily games (KXMLBGAME) and season futures (KXMLB) both surface
        in a single scan. Regression test for the 2026-05-10 bug where
        the scanner only searched KXMLB and missed 30+ daily game events.
        """
        futures_event = _make_event("KXMLB-26", "KXMLB")
        game_event = _make_event("KXMLBGAME-26MAY10-NYYBOS", "KXMLBGAME", title="NYY vs BOS")
        futures_market = _make_market("KXMLB-26-WIN-NYY", "KXMLB-26")
        game_market = _make_market(
            "KXMLBGAME-26MAY10-NYYBOS-NYY",
            "KXMLBGAME-26MAY10-NYYBOS",
            title="NYY moneyline vs BOS",
        )

        def _events_by_series(**kw):
            series = kw.get("series_ticker")
            if series == "KXMLB":
                return [futures_event]
            if series == "KXMLBGAME":
                return [game_event]
            return []

        def _markets_by_event(**kw):
            event_ticker = kw.get("event_ticker")
            if event_ticker == "KXMLB-26":
                return [futures_market]
            if event_ticker == "KXMLBGAME-26MAY10-NYYBOS":
                return [game_market]
            return []

        mock_client.get_events = AsyncMock(side_effect=_events_by_series)
        mock_client.get_markets = AsyncMock(side_effect=_markets_by_event)

        summary = await scanner.scan()
        tickers = {m.ticker for m in summary.markets}
        assert "KXMLB-26-WIN-NYY" in tickers
        assert "KXMLBGAME-26MAY10-NYYBOS-NYY" in tickers
        # The scanner reports the union of all series' events.
        assert summary.events_searched >= 2

    @pytest.mark.asyncio
    async def test_scan_deduplicates(self, mock_client, scanner):
        """Same market ticker is only reported once."""
        event = _make_event("KXMLB-26", "KXMLB")
        market = _make_market("KXMLB-26-WIN-NYY")

        # The single series returns the same event/market -- dedup should
        # prevent any duplicates if the ticker set is working.
        mock_client.get_events = AsyncMock(return_value=[event, event])
        mock_client.get_markets = AsyncMock(return_value=[market])

        summary = await scanner.scan()
        assert summary.markets_found == 1

    @pytest.mark.asyncio
    async def test_scan_filters_inactive(self, mock_client, scanner):
        """Inactive markets are excluded by default."""
        event = _make_event()
        active = _make_market("KXMLB-26-WIN-NYY", status="active")
        closed = _make_market("KXMLB-26-WIN-BOS", status="closed")

        mock_client.get_events = AsyncMock(return_value=[event])
        mock_client.get_markets = AsyncMock(return_value=[active, closed])

        summary = await scanner.scan()
        assert summary.markets_found == 1
        assert summary.markets[0].ticker == "KXMLB-26-WIN-NYY"

    @pytest.mark.asyncio
    async def test_scan_include_inactive(self, mock_client, scanner):
        """include_inactive=True returns all markets."""
        event = _make_event()
        active = _make_market("KXMLB-26-WIN-NYY", status="active")
        closed = _make_market("KXMLB-26-WIN-BOS", status="closed")

        mock_client.get_events = AsyncMock(return_value=[event])
        mock_client.get_markets = AsyncMock(return_value=[active, closed])

        summary = await scanner.scan(include_inactive=True)
        assert summary.markets_found == 2

    @pytest.mark.asyncio
    async def test_scan_parses_known_tickers(self, mock_client, scanner):
        """Markets with known ticker format are parsed."""
        event = _make_event()
        market = _make_market("KXMLB-26-WS-NYY")

        mock_client.get_events = AsyncMock(return_value=[event])
        mock_client.get_markets = AsyncMock(return_value=[market])

        summary = await scanner.scan()
        assert summary.markets_parsed == 1
        assert summary.markets[0].parsed is not None
        assert summary.markets[0].parsed.contract_type == "world_series"

    @pytest.mark.asyncio
    async def test_scan_handles_api_errors(self, mock_client, scanner):
        """API errors for one series don't stop scanning others."""
        mock_client.get_events = AsyncMock(
            side_effect=Exception("API error"),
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
                "event_ticker": "KXMLB-26",
                "markets": [
                    _make_market("KXMLB-26-WIN-NYY"),
                    _make_market("KXMLB-26-WIN-BOS"),
                ],
            },
        )

        results = await scanner.scan_event("KXMLB-26")
        assert len(results) == 2
        tickers = {r.ticker for r in results}
        assert "KXMLB-26-WIN-NYY" in tickers
        assert "KXMLB-26-WIN-BOS" in tickers


# ============================================================
# MLBScanSummary
# ============================================================


class TestScanSummary:
    @pytest.mark.asyncio
    async def test_by_group_and_by_type(self, mock_client, scanner):
        """by_group and by_type properties group markets correctly."""
        event = _make_event()
        markets = [
            _make_market("KXMLB-26-WIN-NYY", volume=100),
            _make_market("KXMLB-26-WS-LAD", volume=200),
        ]
        mock_client.get_events = AsyncMock(return_value=[event])
        mock_client.get_markets = AsyncMock(return_value=markets)

        summary = await scanner.scan()
        groups = summary.by_group
        assert "game" in groups
        assert len(groups["game"]) == 1
        assert "futures" in groups
        assert len(groups["futures"]) == 1

        # by_type groups by parsed contract_type
        types = summary.by_type
        assert "win" in types
        assert "world_series" in types

    @pytest.mark.asyncio
    async def test_active_property(self, mock_client, scanner):
        """active property filters to active/open markets."""
        event = _make_event()
        markets = [
            _make_market("KXMLB-26-WIN-NYY", status="active"),
            _make_market("KXMLB-26-WIN-BOS", status="open"),
        ]
        mock_client.get_events = AsyncMock(return_value=[event])
        mock_client.get_markets = AsyncMock(return_value=markets)

        summary = await scanner.scan()
        assert len(summary.active) == 2
