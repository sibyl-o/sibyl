"""Tests for the IV fetcher (Deribit)."""

from __future__ import annotations

from unittest.mock import AsyncMock, MagicMock

import httpx
import pytest

from sibyl.domains.crypto.data.iv_fetcher import IVFetcher


@pytest.fixture
def fetcher():
    return IVFetcher(timeout=5.0)


class TestCurrentIV:
    async def test_fetch_current_iv(self, fetcher):
        """Deribit returns mark_iv in ticker response."""
        mock_resp = MagicMock()
        mock_resp.raise_for_status = MagicMock()
        mock_resp.json.return_value = {
            "result": {
                "mark_iv": 65.0,  # Deribit returns percentage
                "best_bid_price": 97000.0,
            },
        }

        fetcher._client = AsyncMock()
        fetcher._client.get = AsyncMock(return_value=mock_resp)

        iv = await fetcher.fetch_current_iv("BTC")
        assert iv == pytest.approx(0.65)

    async def test_fetch_current_iv_failure_returns_none(self, fetcher):
        """Network error returns None instead of raising."""
        fetcher._client = AsyncMock()
        fetcher._client.get = AsyncMock(
            side_effect=httpx.ConnectError("Deribit down"),
        )

        iv = await fetcher.fetch_current_iv("BTC")
        assert iv is None

    async def test_fetch_current_iv_unknown_asset(self, fetcher):
        """Unknown asset returns None."""
        iv = await fetcher.fetch_current_iv("DOGE")
        assert iv is None

    async def test_fetch_current_iv_no_mark_iv(self, fetcher):
        """Missing mark_iv field returns None."""
        mock_resp = MagicMock()
        mock_resp.raise_for_status = MagicMock()
        mock_resp.json.return_value = {"result": {}}

        fetcher._client = AsyncMock()
        fetcher._client.get = AsyncMock(return_value=mock_resp)

        iv = await fetcher.fetch_current_iv("BTC")
        assert iv is None


class TestHistoricalVol:
    async def test_fetch_historical_vol(self, fetcher):
        """Deribit returns array of [timestamp_ms, vol_as_percent].

        Same percent convention as mark_iv (see test_fetch_current_iv above,
        which feeds mark_iv=65.0 for 65%) — get_historical_volatility also
        returns percent, e.g. 59.43 for 59.43%. fetch_historical_vol must
        divide by 100 to store a fraction, matching fetch_current_iv.
        """
        mock_resp = MagicMock()
        mock_resp.raise_for_status = MagicMock()
        mock_resp.json.return_value = {
            "result": [
                [1700000000000, 65.0],
                [1700086400000, 62.0],
                [1700172800000, 59.43],
            ],
        }

        fetcher._client = AsyncMock()
        fetcher._client.get = AsyncMock(return_value=mock_resp)

        points = await fetcher.fetch_historical_vol("BTC")
        assert len(points) == 3
        assert points[0].vol == pytest.approx(0.65)
        assert points[2].vol == pytest.approx(0.5943)
        # Sorted ascending
        assert points[0].timestamp < points[2].timestamp

    async def test_fetch_historical_vol_failure(self, fetcher):
        """Network error returns empty list."""
        fetcher._client = AsyncMock()
        fetcher._client.get = AsyncMock(
            side_effect=httpx.TimeoutException("timeout"),
        )

        points = await fetcher.fetch_historical_vol("BTC")
        assert points == []
