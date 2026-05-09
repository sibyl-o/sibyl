"""Tests for crypto data fetcher (mocked HTTP)."""

from __future__ import annotations

from datetime import UTC, datetime
from unittest.mock import AsyncMock, MagicMock

import pytest

from sibyl.domains.crypto.data.fetcher import CryptoDataFetcher


@pytest.fixture
def fetcher():
    return CryptoDataFetcher()


class TestFetchKlines:
    @pytest.mark.asyncio
    async def test_invalid_asset(self, fetcher):
        with pytest.raises(ValueError, match="Unknown asset"):
            await fetcher.fetch_klines("DOGE")
        await fetcher.close()

    @pytest.mark.asyncio
    async def test_invalid_interval(self, fetcher):
        with pytest.raises(ValueError, match="Invalid interval"):
            await fetcher.fetch_klines("BTC", "2m")
        await fetcher.close()

    @pytest.mark.asyncio
    @pytest.mark.parametrize("asset", ["BTC", "ETH", "SOL", "AVAX"])
    async def test_supported_assets(self, fetcher, asset):
        # Should resolve symbol without raising — actual fetch is HTTP
        # so we short-circuit by patching get to return [].
        empty_resp = MagicMock(
            json=MagicMock(return_value=[]),
            raise_for_status=MagicMock(),
        )
        fetcher._client.get = AsyncMock(return_value=empty_resp)
        bars = await fetcher.fetch_klines(asset)
        assert bars == []
        await fetcher.close()

    @pytest.mark.asyncio
    @pytest.mark.parametrize("interval", ["5m", "15m", "30m", "1h", "4h", "1d", "1w"])
    async def test_supported_intervals(self, fetcher, interval):
        empty_resp = MagicMock(
            json=MagicMock(return_value=[]),
            raise_for_status=MagicMock(),
        )
        fetcher._client.get = AsyncMock(return_value=empty_resp)
        bars = await fetcher.fetch_klines("BTC", interval)
        assert bars == []
        await fetcher.close()

    @pytest.mark.asyncio
    async def test_parses_kline_data(self, fetcher):
        """Mock the HTTP call and verify parsing."""
        # Binance kline format: [open_time, open, high, low, close, volume, ...]
        mock_klines = [
            [
                1704067200000,
                "42000.0",
                "43000.0",
                "41000.0",
                "42500.0",
                "100.5",
                1704153599999,
                "4250000.0",
                500,
                "50.0",
                "2125000.0",
                "0",
            ],
            [
                1704153600000,
                "42500.0",
                "44000.0",
                "42000.0",
                "43000.0",
                "120.3",
                1704239999999,
                "5160000.0",
                600,
                "60.0",
                "2580000.0",
                "0",
            ],
        ]

        mock_response = MagicMock()
        mock_response.json.return_value = mock_klines
        mock_response.raise_for_status = MagicMock()

        # Patch the client's get method
        empty_resp = MagicMock(
            json=MagicMock(return_value=[]),
            raise_for_status=MagicMock(),
        )
        fetcher._client.get = AsyncMock(
            side_effect=[mock_response, empty_resp],
        )

        bars = await fetcher.fetch_klines(
            "BTC",
            "1d",
            start=datetime(2024, 1, 1, tzinfo=UTC),
            end=datetime(2024, 1, 3, tzinfo=UTC),
        )

        assert len(bars) == 2
        assert bars[0].open == 42000.0
        assert bars[0].high == 43000.0
        assert bars[0].low == 41000.0
        assert bars[0].close == 42500.0
        assert bars[0].volume == 100.5
        assert bars[1].close == 43000.0

        await fetcher.close()

    @pytest.mark.asyncio
    async def test_symbols_mapping(self, fetcher):
        """Verify asset names map to correct Binance symbols."""
        mock_response = MagicMock()
        mock_response.json.return_value = []
        mock_response.raise_for_status = MagicMock()
        fetcher._client.get = AsyncMock(return_value=mock_response)

        await fetcher.fetch_klines("ETH", "1d")

        # Verify the correct symbol was used
        call_args = fetcher._client.get.call_args
        assert call_args[1]["params"]["symbol"] == "ETHUSDT"

        await fetcher.close()
