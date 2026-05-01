"""Tests for NHL contract generator."""

from __future__ import annotations

from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from sibyl.domains.nhl.contract_generator import (
    generate_nhl_contracts,
    generate_nhl_contracts_sync,
)


def _make_market(
    ticker: str,
    status: str = "active",
    yes_bid: int = 55,
    yes_ask: int = 58,
) -> dict:
    return {
        "ticker": ticker,
        "event_ticker": ticker.rsplit("-", 1)[0],
        "title": f"Market {ticker}",
        "status": status,
        "market_type": "binary",
        "yes_bid": yes_bid,
        "yes_ask": yes_ask,
        "last_price": 56,
        "volume": 3000,
        "open_interest": 800,
        "expiry": "2026-03-01T23:00:00Z",
    }


def _make_event(event_ticker: str) -> dict:
    return {
        "event_ticker": event_ticker,
        "series_ticker": event_ticker.split("-")[0],
        "title": f"Event {event_ticker}",
        "category": "sports",
        "market_count": 2,
        "status": "open",
    }


@pytest.fixture
def mock_client() -> MagicMock:
    client = MagicMock()
    client.get_events = AsyncMock(return_value=[])
    client.get_markets = AsyncMock(return_value=[])
    return client


class TestGenerateNHLContracts:
    @pytest.mark.asyncio
    async def test_dedupes_binary_pair_to_one_side(self, mock_client: MagicMock) -> None:
        """Both sides of a binary game collapse to one canonical contract.

        Both KXNHLGAME-...-VGK and -PIT settle on the same outcome; trading
        both doubles exposure. The generator keeps the alphabetically-first
        ticker so the dedup is deterministic. The strategy can still bet
        either direction via Side.YES or Side.NO on the kept contract.
        """
        mock_client.get_events = AsyncMock(
            side_effect=[
                [_make_event("KXNHLGAME-26MAR01VGKPIT")],  # game series
                [],  # futures series
            ]
        )
        mock_client.get_markets = AsyncMock(
            return_value=[
                _make_market("KXNHLGAME-26MAR01VGKPIT-VGK"),
                _make_market("KXNHLGAME-26MAR01VGKPIT-PIT"),
            ]
        )

        contracts = await generate_nhl_contracts(mock_client)

        assert len(contracts) == 1
        assert contracts[0] == "KXNHLGAME-26MAR01VGKPIT-PIT"

    @pytest.mark.asyncio
    async def test_excludes_futures_by_default(self, mock_client: MagicMock) -> None:
        mock_client.get_events = AsyncMock(
            side_effect=[
                [],  # game series
                [_make_event("KXNHL-26")],  # futures series
            ]
        )
        mock_client.get_markets = AsyncMock(
            return_value=[
                _make_market("KXNHL-26-COL"),
                _make_market("KXNHL-26-TB"),
            ]
        )

        contracts = await generate_nhl_contracts(mock_client)

        assert len(contracts) == 0

    @pytest.mark.asyncio
    async def test_includes_futures_when_requested(self, mock_client: MagicMock) -> None:
        mock_client.get_events = AsyncMock(
            side_effect=[
                [],  # game series
                [_make_event("KXNHL-26")],  # futures series
            ]
        )
        mock_client.get_markets = AsyncMock(
            return_value=[
                _make_market("KXNHL-26-COL"),
                _make_market("KXNHL-26-TB"),
            ]
        )

        contracts = await generate_nhl_contracts(mock_client, include_futures=True)

        assert len(contracts) == 2
        assert "KXNHL-26-COL" in contracts

    @pytest.mark.asyncio
    async def test_empty_on_scan_failure(self, mock_client: MagicMock) -> None:
        mock_client.get_events = AsyncMock(side_effect=Exception("API error"))

        contracts = await generate_nhl_contracts(mock_client)

        assert contracts == []

    @pytest.mark.asyncio
    async def test_skips_unparseable_tickers(self, mock_client: MagicMock) -> None:
        mock_client.get_events = AsyncMock(
            side_effect=[
                [_make_event("KXNHLGAME-26MAR01VGKPIT")],
                [],
            ]
        )
        mock_client.get_markets = AsyncMock(
            return_value=[
                _make_market("KXNHLGAME-26MAR01VGKPIT-VGK"),
                _make_market("KXNHLGAME-INVALID-FORMAT"),
            ]
        )

        contracts = await generate_nhl_contracts(mock_client)

        assert len(contracts) == 1
        assert "KXNHLGAME-26MAR01VGKPIT-VGK" in contracts

    @pytest.mark.asyncio
    async def test_mixed_games_and_futures(self, mock_client: MagicMock) -> None:
        mock_client.get_events = AsyncMock(
            side_effect=[
                [_make_event("KXNHLGAME-26MAR01VGKPIT")],
                [_make_event("KXNHL-26")],
            ]
        )

        async def _get_markets(event_ticker: str) -> list[dict]:
            if "GAME" in event_ticker:
                return [_make_market("KXNHLGAME-26MAR01VGKPIT-VGK")]
            return [_make_market("KXNHL-26-COL")]

        mock_client.get_markets = AsyncMock(side_effect=_get_markets)

        # Without futures
        contracts = await generate_nhl_contracts(mock_client, include_futures=False)
        assert len(contracts) == 1
        assert "KXNHLGAME-26MAR01VGKPIT-VGK" in contracts

    @pytest.mark.asyncio
    async def test_empty_when_no_games(self, mock_client: MagicMock) -> None:
        mock_client.get_events = AsyncMock(return_value=[])

        contracts = await generate_nhl_contracts(mock_client)

        assert contracts == []


class TestGenerateNHLContractsSync:
    def test_sync_wrapper_returns_list(self, mock_client: MagicMock) -> None:
        with patch(
            "sibyl.domains.nhl.contract_generator.generate_nhl_contracts",
            new_callable=AsyncMock,
            return_value=["KXNHLGAME-26MAR01VGKPIT-VGK"],
        ):
            contracts = generate_nhl_contracts_sync(mock_client)

        assert isinstance(contracts, list)

    def test_sync_wrapper_returns_empty_on_failure(self, mock_client: MagicMock) -> None:
        with patch(
            "sibyl.domains.nhl.contract_generator.generate_nhl_contracts",
            new_callable=AsyncMock,
            side_effect=Exception("sync fail"),
        ):
            contracts = generate_nhl_contracts_sync(mock_client)

        assert contracts == []
