"""Tests for NFL contract generator."""

from __future__ import annotations

from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from sibyl.domains.nfl.contract_generator import (
    generate_nfl_contracts,
    generate_nfl_contracts_sync,
)


def _make_market(
    ticker: str,
    *,
    event_ticker: str = "KXNFL-26",
    status: str = "active",
    yes_bid: int = 50,
    yes_ask: int = 53,
) -> dict:
    return {
        "ticker": ticker,
        "event_ticker": event_ticker,
        "title": f"Market {ticker}",
        "status": status,
        "market_type": "binary",
        "yes_bid": yes_bid,
        "yes_ask": yes_ask,
        "last_price": 51,
        "volume": 5000,
        "open_interest": 1200,
        "expiry": "2026-09-15T23:00:00Z",
    }


def _make_event(event_ticker: str) -> dict:
    return {
        "event_ticker": event_ticker,
        "series_ticker": event_ticker.split("-")[0],
        "title": f"Event {event_ticker}",
        "category": "sports",
        "market_count": 4,
        "status": "open",
    }


@pytest.fixture
def mock_client() -> MagicMock:
    client = MagicMock()
    client.get_events = AsyncMock(return_value=[])
    client.get_markets = AsyncMock(return_value=[])
    return client


class TestGenerateNFLContracts:
    @pytest.mark.asyncio
    async def test_finds_win_contracts_across_separate_games(self, mock_client: MagicMock) -> None:
        """WIN contracts on different events both survive dedup."""

        async def _get_markets(event_ticker: str) -> list[dict]:
            if event_ticker == "KXNFL-26WK10KCBAL":
                return [_make_market("KXNFL-26-WIN-KC", event_ticker=event_ticker)]
            if event_ticker == "KXNFL-26WK10SFLAR":
                return [_make_market("KXNFL-26-WIN-SF", event_ticker=event_ticker)]
            return []

        mock_client.get_events = AsyncMock(
            side_effect=[
                [],  # KXNFLGAME
                [_make_event("KXNFL-26WK10KCBAL"), _make_event("KXNFL-26WK10SFLAR")],  # KXNFL
                [],  # KXSB
                [],  # KXAFC
                [],  # KXNFC
                [],  # KXNFLDIV
                [],  # KXNFLMVP
                [],  # KXNFLPREPACK
            ]
        )
        mock_client.get_markets = AsyncMock(side_effect=_get_markets)

        contracts = await generate_nfl_contracts(mock_client)

        assert len(contracts) == 2
        assert "KXNFL-26-WIN-KC" in contracts
        assert "KXNFL-26-WIN-SF" in contracts

    @pytest.mark.asyncio
    async def test_dedupes_both_sides_of_same_game(self, mock_client: MagicMock) -> None:
        """Both WIN contracts on the same event collapse to one canonical side.

        KC-WIN and BAL-WIN under the same event_ticker settle on the same
        outcome — trading both doubles exposure (the 2026-04-16 trap).
        """
        mock_client.get_events = AsyncMock(
            side_effect=[
                [],  # KXNFLGAME
                [_make_event("KXNFL-26WK10KCBAL")],  # KXNFL games
                [],  # KXSB
                [],  # KXAFC
                [],  # KXNFC
                [],  # KXNFLDIV
                [],  # KXNFLMVP
                [],  # KXNFLPREPACK
            ]
        )
        m_kc = _make_market("KXNFL-26-WIN-KC", event_ticker="KXNFL-26WK10KCBAL")
        m_bal = _make_market("KXNFL-26-WIN-BAL", event_ticker="KXNFL-26WK10KCBAL")
        mock_client.get_markets = AsyncMock(return_value=[m_kc, m_bal])

        contracts = await generate_nfl_contracts(mock_client)

        assert len(contracts) == 1
        # Alphabetically-first survives — BAL sorts before KC
        assert contracts[0] == "KXNFL-26-WIN-BAL"

    @pytest.mark.asyncio
    async def test_finds_spread_and_total(self, mock_client: MagicMock) -> None:
        mock_client.get_events = AsyncMock(
            side_effect=[
                [],  # KXNFLGAME
                [_make_event("KXNFL-26WK10KCBAL")],  # KXNFL
                [],  # KXSB
                [],  # KXAFC
                [],  # KXNFC
                [],  # KXNFLDIV
                [],  # KXNFLMVP
                [],  # KXNFLPREPACK
            ]
        )
        mock_client.get_markets = AsyncMock(
            return_value=[
                _make_market(
                    "KXNFL-26-SPREAD-KC-BAL-3.5",
                    event_ticker="KXNFL-26WK10KCBAL",
                ),
                _make_market(
                    "KXNFL-26-TOTAL-KC-BAL-47.5",
                    event_ticker="KXNFL-26WK10KCBAL",
                ),
            ]
        )

        contracts = await generate_nfl_contracts(mock_client)

        assert len(contracts) == 2

    @pytest.mark.asyncio
    async def test_excludes_futures_by_default(self, mock_client: MagicMock) -> None:
        mock_client.get_events = AsyncMock(
            side_effect=[
                [],  # KXNFLGAME
                [],  # KXNFL
                [_make_event("KXSB-26")],  # KXSB
                [],  # KXAFC
                [],  # KXNFC
                [],  # KXNFLDIV
                [],  # KXNFLMVP
                [],  # KXNFLPREPACK
            ]
        )
        mock_client.get_markets = AsyncMock(
            return_value=[
                _make_market("KXSB-26-KC", event_ticker="KXSB-26"),
                _make_market("KXSB-26-SF", event_ticker="KXSB-26"),
            ]
        )

        contracts = await generate_nfl_contracts(mock_client)

        assert contracts == []

    @pytest.mark.asyncio
    async def test_includes_futures_when_requested(self, mock_client: MagicMock) -> None:
        mock_client.get_events = AsyncMock(
            side_effect=[
                [],  # KXNFLGAME
                [],  # KXNFL
                [_make_event("KXSB-26")],  # KXSB
                [],  # KXAFC
                [],  # KXNFC
                [],  # KXNFLDIV
                [],  # KXNFLMVP
                [],  # KXNFLPREPACK
            ]
        )
        mock_client.get_markets = AsyncMock(
            return_value=[
                _make_market("KXSB-26-KC", event_ticker="KXSB-26"),
                _make_market("KXSB-26-SF", event_ticker="KXSB-26"),
            ]
        )

        contracts = await generate_nfl_contracts(mock_client, include_futures=True)

        # Independent strikes — not deduped, both teams survive
        assert len(contracts) == 2
        assert "KXSB-26-KC" in contracts
        assert "KXSB-26-SF" in contracts

    @pytest.mark.asyncio
    async def test_empty_on_scan_failure(self, mock_client: MagicMock) -> None:
        mock_client.get_events = AsyncMock(side_effect=Exception("API error"))

        contracts = await generate_nfl_contracts(mock_client)

        assert contracts == []

    @pytest.mark.asyncio
    async def test_skips_unparseable_tickers(self, mock_client: MagicMock) -> None:
        mock_client.get_events = AsyncMock(
            side_effect=[
                [_make_event("KXNFLGAME-26SEP08KCBAL")],  # KXNFLGAME
                [],  # KXNFL
                [],  # KXSB
                [],  # KXAFC
                [],  # KXNFC
                [],  # KXNFLDIV
                [],  # KXNFLMVP
                [],  # KXNFLPREPACK
            ]
        )
        mock_client.get_markets = AsyncMock(
            return_value=[
                _make_market("KXNFLGAME-26SEP08KCBAL-KC", event_ticker="KXNFLGAME-26SEP08KCBAL"),
                _make_market("KXNFL-INVALID-FORMAT", event_ticker="KXNFLGAME-26SEP08KCBAL"),
            ]
        )

        contracts = await generate_nfl_contracts(mock_client)

        assert len(contracts) == 1
        assert "KXNFLGAME-26SEP08KCBAL-KC" in contracts

    @pytest.mark.asyncio
    async def test_legacy_season_win_is_futures_not_a_game(self, mock_client: MagicMock) -> None:
        """The 6,265-row ledger contamination class (2026-07-12): legacy
        KXNFL-{YY}-WIN-{TEAM} parses as 'win' but is a SEASON market — no
        opponent, no game date. The game leg must NOT emit it; it rides
        behind the explicit include_futures opt-in."""
        events = [
            [],  # KXNFLGAME
            [_make_event("KXNFL-26")],  # KXNFL
            [],  # KXSB
            [],  # KXAFC
            [],  # KXNFC
            [],  # KXNFLDIV
            [],  # KXNFLMVP
            [],  # KXNFLPREPACK
        ]
        mock_client.get_events = AsyncMock(side_effect=events)
        mock_client.get_markets = AsyncMock(
            return_value=[_make_market("KXNFL-26-WIN-KC", event_ticker="KXNFL-26")]
        )
        assert await generate_nfl_contracts(mock_client) == []

        mock_client.get_events = AsyncMock(side_effect=events)
        contracts = await generate_nfl_contracts(mock_client, include_futures=True)
        assert contracts == ["KXNFL-26-WIN-KC"]

    @pytest.mark.asyncio
    async def test_no_events_returns_empty(self, mock_client: MagicMock) -> None:
        mock_client.get_events = AsyncMock(return_value=[])

        contracts = await generate_nfl_contracts(mock_client)

        assert contracts == []


class TestGenerateNFLContractsSync:
    def test_sync_wrapper_returns_list(self, mock_client: MagicMock) -> None:
        with patch(
            "sibyl.domains.nfl.contract_generator.generate_nfl_contracts",
            new_callable=AsyncMock,
            return_value=["KXNFL-26-WIN-KC"],
        ):
            contracts = generate_nfl_contracts_sync(mock_client)

        assert isinstance(contracts, list)

    def test_sync_wrapper_returns_empty_on_failure(self, mock_client: MagicMock) -> None:
        with patch(
            "sibyl.domains.nfl.contract_generator.generate_nfl_contracts",
            new_callable=AsyncMock,
            side_effect=Exception("sync fail"),
        ):
            contracts = generate_nfl_contracts_sync(mock_client)

        assert contracts == []
