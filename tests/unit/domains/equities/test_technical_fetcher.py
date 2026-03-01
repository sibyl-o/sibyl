"""Tests for TechnicalFetcher (all API calls mocked)."""

from __future__ import annotations

from unittest.mock import AsyncMock, MagicMock

import pytest

from sibyl.domains.equities.data.technical_fetcher import TechnicalFetcher


@pytest.fixture
def fetcher() -> TechnicalFetcher:
    return TechnicalFetcher(api_key="test-fmp-key")


class TestFetchADX:
    @pytest.mark.asyncio
    async def test_returns_latest_value(self, fetcher: TechnicalFetcher) -> None:
        mock_resp = MagicMock()
        mock_resp.json.return_value = [
            {"date": "2025-01-10", "adx": 28.5},
            {"date": "2025-01-09", "adx": 27.0},
        ]
        mock_resp.raise_for_status = MagicMock()
        fetcher._client.get = AsyncMock(return_value=mock_resp)

        result = await fetcher.fetch_adx("AAPL")
        assert result == 28.5

    @pytest.mark.asyncio
    async def test_empty_response(self, fetcher: TechnicalFetcher) -> None:
        mock_resp = MagicMock()
        mock_resp.json.return_value = []
        mock_resp.raise_for_status = MagicMock()
        fetcher._client.get = AsyncMock(return_value=mock_resp)

        result = await fetcher.fetch_adx("AAPL")
        assert result is None

    @pytest.mark.asyncio
    async def test_no_api_key(self) -> None:
        fetcher = TechnicalFetcher(api_key="")
        result = await fetcher.fetch_adx("AAPL")
        assert result is None


class TestFetchCCI:
    @pytest.mark.asyncio
    async def test_returns_latest_value(self, fetcher: TechnicalFetcher) -> None:
        mock_resp = MagicMock()
        mock_resp.json.return_value = [
            {"date": "2025-01-10", "cci": -85.3},
        ]
        mock_resp.raise_for_status = MagicMock()
        fetcher._client.get = AsyncMock(return_value=mock_resp)

        result = await fetcher.fetch_cci("AAPL")
        assert result == -85.3

    @pytest.mark.asyncio
    async def test_api_error_returns_none(self, fetcher: TechnicalFetcher) -> None:
        import httpx

        fetcher._client.get = AsyncMock(
            side_effect=httpx.ConnectError("refused"),
        )
        result = await fetcher.fetch_cci("AAPL")
        assert result is None
