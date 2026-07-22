from __future__ import annotations

from unittest.mock import AsyncMock, MagicMock

import numpy as np
import pandas as pd
import pytest

from sibyl.trading.crypto_rv_overlay.market_context import (
    realized_vol_annualized,
    refresh_asset_context,
)


def _daily_frame(n=40, start=100.0, daily_vol=0.02, seed=0) -> pd.DataFrame:
    rng = np.random.default_rng(seed)
    rets = rng.normal(0, daily_vol, n)
    closes = start * np.exp(np.cumsum(rets))
    ts = pd.date_range("2026-01-01", periods=n, freq="D", tz="UTC")
    return pd.DataFrame({"timestamp": ts, "close": closes})


class TestRealizedVolAnnualized:
    def test_insufficient_data_returns_none(self):
        assert realized_vol_annualized(_daily_frame(n=10)) is None

    def test_daily_data_annualizes_by_sqrt_365(self):
        df = _daily_frame(n=40, daily_vol=0.02)
        vol = realized_vol_annualized(df)
        assert vol is not None
        # Should be in the right order of magnitude: daily_vol * sqrt(365) ~ 0.38
        assert 0.15 < vol < 0.80

    def test_hourly_data_uses_hourly_annualization(self):
        rng = np.random.default_rng(1)
        n = 40
        rets = rng.normal(0, 0.002, n)
        closes = 100.0 * np.exp(np.cumsum(rets))
        ts = pd.date_range("2026-01-01", periods=n, freq="h", tz="UTC")
        df = pd.DataFrame({"timestamp": ts, "close": closes})
        vol = realized_vol_annualized(df)
        assert vol is not None
        assert vol > 0

    def test_zero_vol_series_returns_none(self):
        df = _daily_frame(n=40)
        df["close"] = 100.0  # flat -> zero vol
        assert realized_vol_annualized(df) is None

    def test_zero_price_tick_returns_none(self):
        """Regression: zero price produces log(-inf), std=nan, should return None."""
        df = _daily_frame(n=40)
        # Insert a zero close in the middle of the lookback window
        df.loc[df.index[15], "close"] = 0.0
        result = realized_vol_annualized(df)
        assert result is None


class TestRefreshAssetContext:
    @pytest.mark.asyncio
    async def test_returns_context_with_spot_and_vol(self):
        service = MagicMock()
        service.refresh = AsyncMock(return_value=5)
        service.get_prices = MagicMock(return_value=_daily_frame(n=40))
        ctx = await refresh_asset_context(service, "BTC", lookback_bars=40)
        assert ctx is not None
        assert ctx.spot > 0
        assert ctx.vol > 0
        service.refresh.assert_awaited_once_with("BTC")

    @pytest.mark.asyncio
    async def test_empty_prices_returns_none(self):
        service = MagicMock()
        service.refresh = AsyncMock(return_value=0)
        service.get_prices = MagicMock(return_value=pd.DataFrame())
        ctx = await refresh_asset_context(service, "BTC")
        assert ctx is None

    @pytest.mark.asyncio
    async def test_log_return_is_last_bar_over_prior(self):
        df = _daily_frame(n=40)
        service = MagicMock()
        service.refresh = AsyncMock(return_value=1)
        service.get_prices = MagicMock(return_value=df)
        ctx = await refresh_asset_context(service, "BTC", lookback_bars=40)
        assert ctx is not None
        expected = float(np.log(df["close"].iloc[-1] / df["close"].iloc[-2]))
        assert ctx.log_return == pytest.approx(expected)
