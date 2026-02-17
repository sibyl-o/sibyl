"""Tests for CryptoPriceService — rolling OHLCV cache."""

from __future__ import annotations

from datetime import UTC, datetime
from unittest.mock import AsyncMock, MagicMock

import pandas as pd
import pytest

from sibyl.domains.crypto.data.price_service import CryptoPriceService
from sibyl.domains.crypto.data.schema import PriceBar

pytestmark = pytest.mark.anyio


def _make_store(data: pd.DataFrame | None = None) -> MagicMock:
    """Create a mock CryptoDataStore."""
    store = MagicMock()
    if data is not None:
        store.load.return_value = data
    else:
        store.load.return_value = pd.DataFrame(
            columns=["timestamp", "open", "high", "low", "close", "volume"]
        )
    store.save.return_value = 100
    return store


def _make_ohlcv(n: int = 50) -> pd.DataFrame:
    """Create sample OHLCV DataFrame with n rows."""
    dates = pd.date_range("2025-01-01", periods=n, freq="D", tz=UTC)
    return pd.DataFrame({
        "timestamp": dates,
        "open": [95000.0 + i * 100 for i in range(n)],
        "high": [96000.0 + i * 100 for i in range(n)],
        "low": [94000.0 + i * 100 for i in range(n)],
        "close": [95500.0 + i * 100 for i in range(n)],
        "volume": [1000.0] * n,
    })


class TestGetPrices:
    def test_loads_from_store_on_first_call(self):
        data = _make_ohlcv(50)
        store = _make_store(data)
        service = CryptoPriceService(store)

        result = service.get_prices("BTC")
        assert len(result) == 50
        store.load.assert_called_once_with("BTC", "1d")

    def test_returns_tail_of_lookback(self):
        data = _make_ohlcv(200)
        store = _make_store(data)
        service = CryptoPriceService(store)

        result = service.get_prices("BTC", lookback_bars=100)
        assert len(result) == 100
        # Should be the last 100 bars
        assert result["close"].iloc[-1] == data["close"].iloc[-1]

    def test_returns_all_when_fewer_than_lookback(self):
        data = _make_ohlcv(30)
        store = _make_store(data)
        service = CryptoPriceService(store)

        result = service.get_prices("BTC", lookback_bars=100)
        assert len(result) == 30

    def test_empty_when_no_data(self):
        store = _make_store()  # Empty DataFrame
        service = CryptoPriceService(store)

        result = service.get_prices("BTC")
        assert result.empty

    def test_caches_between_calls(self):
        data = _make_ohlcv(50)
        store = _make_store(data)
        service = CryptoPriceService(store)

        service.get_prices("BTC")
        service.get_prices("BTC")
        # Should only load once from store
        assert store.load.call_count == 1

    def test_case_insensitive_asset(self):
        data = _make_ohlcv(10)
        store = _make_store(data)
        service = CryptoPriceService(store)

        result = service.get_prices("btc")
        assert len(result) == 10
        store.load.assert_called_once_with("BTC", "1d")


class TestPreload:
    def test_loads_multiple_assets(self):
        data = _make_ohlcv(50)
        store = _make_store(data)
        service = CryptoPriceService(store)

        service.preload(["BTC", "ETH"])
        assert store.load.call_count == 2
        assert "BTC" in service.cached_assets
        assert "ETH" in service.cached_assets

    def test_subsequent_get_prices_uses_cache(self):
        data = _make_ohlcv(50)
        store = _make_store(data)
        service = CryptoPriceService(store)

        service.preload(["BTC"])
        service.get_prices("BTC")
        # Only one load total (from preload)
        assert store.load.call_count == 1


class TestRefresh:
    async def test_fetches_and_saves(self):
        data = _make_ohlcv(50)
        store = _make_store(data)
        fetcher = AsyncMock()
        fetcher.fetch_klines.return_value = [
            PriceBar(
                timestamp=datetime(2026, 2, 15, tzinfo=UTC),
                open=100000.0, high=101000.0, low=99000.0,
                close=100500.0, volume=2000.0,
            ),
        ]

        service = CryptoPriceService(store, fetcher=fetcher)
        service.preload(["BTC"])

        count = await service.refresh("BTC")
        assert count == 1
        store.save.assert_called_once()
        fetcher.fetch_klines.assert_called_once()

    async def test_respects_cooldown(self):
        store = _make_store(_make_ohlcv(10))
        fetcher = AsyncMock()
        fetcher.fetch_klines.return_value = []

        service = CryptoPriceService(store, fetcher=fetcher)

        await service.refresh("BTC")
        await service.refresh("BTC")  # Should be skipped
        assert fetcher.fetch_klines.call_count == 1

    async def test_no_fetcher_returns_zero(self):
        store = _make_store()
        service = CryptoPriceService(store, fetcher=None)

        count = await service.refresh("BTC")
        assert count == 0


class TestIntervalCooldown:
    """Verify cooldown scales with bar interval."""

    def test_1h_interval_uses_60s_cooldown(self):
        from sibyl.domains.crypto.data.price_service import _COOLDOWN_BY_INTERVAL

        assert _COOLDOWN_BY_INTERVAL["1h"] == 60

    def test_1d_interval_uses_300s_cooldown(self):
        from sibyl.domains.crypto.data.price_service import _COOLDOWN_BY_INTERVAL

        assert _COOLDOWN_BY_INTERVAL["1d"] == 300

    async def test_1h_refresh_allowed_after_61s(self):
        """With 1h interval (60s cooldown), refresh should succeed after 61s."""
        from datetime import timedelta

        store = _make_store(_make_ohlcv(10))
        fetcher = AsyncMock()
        fetcher.fetch_klines.return_value = []

        service = CryptoPriceService(store, fetcher=fetcher, interval="1h")

        await service.refresh("BTC")  # First call — always succeeds
        assert fetcher.fetch_klines.call_count == 1

        # Simulate 61s elapsed (past 1h cooldown of 60s)
        service._last_refresh["BTC"] = datetime.now(UTC) - timedelta(seconds=61)
        await service.refresh("BTC")
        assert fetcher.fetch_klines.call_count == 2

    async def test_1d_refresh_blocked_after_61s(self):
        """With 1d interval (300s cooldown), refresh should be blocked after only 61s."""
        from datetime import timedelta

        store = _make_store(_make_ohlcv(10))
        fetcher = AsyncMock()
        fetcher.fetch_klines.return_value = []

        service = CryptoPriceService(store, fetcher=fetcher, interval="1d")

        await service.refresh("BTC")
        assert fetcher.fetch_klines.call_count == 1

        # Simulate 61s elapsed (under 1d cooldown of 300s)
        service._last_refresh["BTC"] = datetime.now(UTC) - timedelta(seconds=61)
        await service.refresh("BTC")
        assert fetcher.fetch_klines.call_count == 1  # Still blocked

    async def test_unknown_interval_defaults_to_300s(self):
        """Unknown intervals should fall back to 300s cooldown."""
        from datetime import timedelta

        store = _make_store(_make_ohlcv(10))
        fetcher = AsyncMock()
        fetcher.fetch_klines.return_value = []

        service = CryptoPriceService(store, fetcher=fetcher, interval="2h")

        await service.refresh("BTC")
        assert fetcher.fetch_klines.call_count == 1

        # 61s later — should still be blocked (300s default)
        service._last_refresh["BTC"] = datetime.now(UTC) - timedelta(seconds=61)
        await service.refresh("BTC")
        assert fetcher.fetch_klines.call_count == 1


class TestCachedAssets:
    def test_empty_initially(self):
        store = _make_store()
        service = CryptoPriceService(store)
        assert service.cached_assets == []

    def test_populated_after_preload(self):
        store = _make_store(_make_ohlcv(10))
        service = CryptoPriceService(store)
        service.preload(["BTC"])
        assert "BTC" in service.cached_assets
