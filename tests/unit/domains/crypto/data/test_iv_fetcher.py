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
        """DVOL index data: rows of [ts, open, high, low, close] in PERCENT —
        the fetcher must return the last close as a FRACTION.

        (The old implementation read mark_iv off the PERPETUAL ticker, which
        has no such field — it silently returned None on every call.)
        """
        mock_resp = MagicMock()
        mock_resp.raise_for_status = MagicMock()
        mock_resp.json.return_value = {
            "result": {
                "data": [
                    [1783450800000, 39.1, 39.2, 38.1, 38.17],
                    [1783454400000, 38.17, 38.17, 38.0, 38.0],
                ],
            },
        }

        fetcher._client = AsyncMock()
        fetcher._client.get = AsyncMock(return_value=mock_resp)

        iv = await fetcher.fetch_current_iv("BTC")
        assert iv == pytest.approx(0.38)  # last row's close, percent -> fraction

        # The DVOL endpoint (not the perp ticker) must be what's called.
        call = fetcher._client.get.await_args
        assert "get_volatility_index_data" in call.args[0]
        assert call.kwargs["params"]["currency"] == "BTC"

    async def test_fetch_current_iv_failure_returns_none(self, fetcher):
        """Network error returns None instead of raising."""
        fetcher._client = AsyncMock()
        fetcher._client.get = AsyncMock(
            side_effect=httpx.ConnectError("Deribit down"),
        )

        iv = await fetcher.fetch_current_iv("BTC")
        assert iv is None

    async def test_fetch_current_iv_unknown_asset(self, fetcher):
        """Asset without a DVOL index (Deribit publishes BTC/ETH only)
        returns None without any HTTP call."""
        fetcher._client = AsyncMock()
        iv = await fetcher.fetch_current_iv("DOGE")
        assert iv is None
        fetcher._client.get.assert_not_awaited()

    async def test_fetch_current_iv_empty_data(self, fetcher):
        """Empty DVOL data array returns None."""
        mock_resp = MagicMock()
        mock_resp.raise_for_status = MagicMock()
        mock_resp.json.return_value = {"result": {"data": []}}

        fetcher._client = AsyncMock()
        fetcher._client.get = AsyncMock(return_value=mock_resp)

        iv = await fetcher.fetch_current_iv("BTC")
        assert iv is None

    @pytest.mark.parametrize(
        "payload",
        [
            {"result": None, "error": {"code": 13004}},  # API error: result null
            {"result": {"data": [[1783454400000, 38.0]]}},  # short row (no close)
            {"result": {"data": [[1783454400000, 38.0, 38.0, 38.0, None]]}},  # null close
        ],
    )
    async def test_fetch_current_iv_malformed_payload_returns_none(self, fetcher, payload):
        """A malformed Deribit payload degrades to the documented None —
        never a propagated AttributeError/IndexError/TypeError."""
        mock_resp = MagicMock()
        mock_resp.raise_for_status = MagicMock()
        mock_resp.json.return_value = payload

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
