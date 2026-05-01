"""Tests for MLB contract generator."""

from __future__ import annotations

from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from sibyl.domains.mlb.contract_generator import (
    generate_mlb_contracts,
    generate_mlb_contracts_sync,
)


def _make_market(
    ticker: str,
    status: str = "active",
    yes_bid: int = 55,
    yes_ask: int = 58,
) -> dict:
    return {
        "ticker": ticker,
        "event_ticker": "KXMLB-26",
        "title": f"Market {ticker}",
        "status": status,
        "market_type": "binary",
        "yes_bid": yes_bid,
        "yes_ask": yes_ask,
        "last_price": 56,
        "volume": 3000,
        "open_interest": 800,
        "expiry": "2026-10-15T23:00:00Z",
    }


def _make_event(event_ticker: str = "KXMLB-26") -> dict:
    return {
        "event_ticker": event_ticker,
        "series_ticker": "KXMLB",
        "title": f"Event {event_ticker}",
        "category": "sports",
        "market_count": 30,
        "status": "open",
    }


@pytest.fixture
def mock_client() -> MagicMock:
    client = MagicMock()
    client.get_events = AsyncMock(return_value=[])
    client.get_markets = AsyncMock(return_value=[])
    return client


class TestGenerateMLBContracts:
    @pytest.mark.asyncio
    async def test_finds_win_contracts_across_separate_games(self, mock_client: MagicMock) -> None:
        """WIN contracts on different events both survive dedup."""

        async def _get_markets(event_ticker: str) -> list[dict]:
            if event_ticker == "KXMLB-26APR15NYYBOS":
                m = _make_market("KXMLB-26-WIN-NYY")
                m["event_ticker"] = "KXMLB-26APR15NYYBOS"
                return [m]
            if event_ticker == "KXMLB-26APR15LADSF":
                m = _make_market("KXMLB-26-WIN-LAD")
                m["event_ticker"] = "KXMLB-26APR15LADSF"
                return [m]
            return []

        mock_client.get_events = AsyncMock(
            return_value=[
                _make_event("KXMLB-26APR15NYYBOS"),
                _make_event("KXMLB-26APR15LADSF"),
            ]
        )
        mock_client.get_markets = AsyncMock(side_effect=_get_markets)

        contracts = await generate_mlb_contracts(mock_client)

        assert len(contracts) == 2
        assert "KXMLB-26-WIN-NYY" in contracts
        assert "KXMLB-26-WIN-LAD" in contracts

    @pytest.mark.asyncio
    async def test_dedupes_both_sides_of_same_game(self, mock_client: MagicMock) -> None:
        """Both WIN contracts on the same game collapse to one canonical side.

        NYY-WIN and BOS-WIN under the same event_ticker settle on the same
        outcome — trading both doubles exposure.
        """
        mock_client.get_events = AsyncMock(return_value=[_make_event("KXMLB-26APR15NYYBOS")])
        m_nyy = _make_market("KXMLB-26-WIN-NYY")
        m_nyy["event_ticker"] = "KXMLB-26APR15NYYBOS"
        m_bos = _make_market("KXMLB-26-WIN-BOS")
        m_bos["event_ticker"] = "KXMLB-26APR15NYYBOS"
        mock_client.get_markets = AsyncMock(return_value=[m_nyy, m_bos])

        contracts = await generate_mlb_contracts(mock_client)

        assert len(contracts) == 1
        # Alphabetically first survives — BOS sorts before NYY
        assert contracts[0] == "KXMLB-26-WIN-BOS"

    @pytest.mark.asyncio
    async def test_finds_spread_and_total(self, mock_client: MagicMock) -> None:
        mock_client.get_events = AsyncMock(return_value=[_make_event()])
        mock_client.get_markets = AsyncMock(
            return_value=[
                _make_market("KXMLB-26-SPREAD-NYY-1.5"),
                _make_market("KXMLB-26-TOTAL-O8.5"),
            ]
        )

        contracts = await generate_mlb_contracts(mock_client)

        assert len(contracts) == 2

    @pytest.mark.asyncio
    async def test_excludes_futures_by_default(self, mock_client: MagicMock) -> None:
        mock_client.get_events = AsyncMock(return_value=[_make_event()])
        mock_client.get_markets = AsyncMock(
            return_value=[
                _make_market("KXMLB-26-NYY"),  # World Series short form
                _make_market("KXMLB-26-WS-BOS"),  # World Series long form
            ]
        )

        contracts = await generate_mlb_contracts(mock_client)

        assert len(contracts) == 0

    @pytest.mark.asyncio
    async def test_includes_futures_when_requested(self, mock_client: MagicMock) -> None:
        mock_client.get_events = AsyncMock(return_value=[_make_event()])
        mock_client.get_markets = AsyncMock(
            return_value=[
                _make_market("KXMLB-26-NYY"),  # Short form WS
                _make_market("KXMLB-26-WS-BOS"),  # Long form WS
            ]
        )

        contracts = await generate_mlb_contracts(mock_client, include_futures=True)

        assert len(contracts) == 2

    @pytest.mark.asyncio
    async def test_empty_on_scan_failure(self, mock_client: MagicMock) -> None:
        mock_client.get_events = AsyncMock(side_effect=Exception("API error"))

        contracts = await generate_mlb_contracts(mock_client)

        assert contracts == []

    @pytest.mark.asyncio
    async def test_skips_unparseable_tickers(self, mock_client: MagicMock) -> None:
        mock_client.get_events = AsyncMock(return_value=[_make_event()])
        mock_client.get_markets = AsyncMock(
            return_value=[
                _make_market("KXMLB-26-WIN-NYY"),
                _make_market("KXMLB-INVALID"),
            ]
        )

        contracts = await generate_mlb_contracts(mock_client)

        assert len(contracts) == 1
        assert "KXMLB-26-WIN-NYY" in contracts

    @pytest.mark.asyncio
    async def test_empty_when_offseason(self, mock_client: MagicMock) -> None:
        """Off-season: scanner returns futures but no game contracts."""
        mock_client.get_events = AsyncMock(return_value=[_make_event()])
        mock_client.get_markets = AsyncMock(
            return_value=[
                _make_market("KXMLB-26-NYY"),
                _make_market("KXMLB-26-LAD"),
                _make_market("KXMLB-26-HOU"),
            ]
        )

        contracts = await generate_mlb_contracts(mock_client)

        assert contracts == []

    @pytest.mark.asyncio
    async def test_mixed_games_and_futures(self, mock_client: MagicMock) -> None:
        mock_client.get_events = AsyncMock(return_value=[_make_event()])
        mock_client.get_markets = AsyncMock(
            return_value=[
                _make_market("KXMLB-26-WIN-NYY"),
                _make_market("KXMLB-26-NYY"),  # futures
            ]
        )

        # Game only
        contracts = await generate_mlb_contracts(mock_client, include_futures=False)
        assert len(contracts) == 1
        assert "KXMLB-26-WIN-NYY" in contracts

    @pytest.mark.asyncio
    async def test_no_events_returns_empty(self, mock_client: MagicMock) -> None:
        mock_client.get_events = AsyncMock(return_value=[])

        contracts = await generate_mlb_contracts(mock_client)

        assert contracts == []


class TestGenerateMLBContractsSync:
    def test_sync_wrapper_returns_list(self, mock_client: MagicMock) -> None:
        with patch(
            "sibyl.domains.mlb.contract_generator.generate_mlb_contracts",
            new_callable=AsyncMock,
            return_value=["KXMLB-26-WIN-NYY"],
        ):
            contracts = generate_mlb_contracts_sync(mock_client)

        assert isinstance(contracts, list)

    def test_sync_wrapper_returns_empty_on_failure(self, mock_client: MagicMock) -> None:
        with patch(
            "sibyl.domains.mlb.contract_generator.generate_mlb_contracts",
            new_callable=AsyncMock,
            side_effect=Exception("sync fail"),
        ):
            contracts = generate_mlb_contracts_sync(mock_client)

        assert contracts == []
