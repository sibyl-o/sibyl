"""Phase-C live spot + annualized realized vol per asset, reusing CryptoPriceService.

Mirrors CryptoPredictionModel._realized_vol_from_context's exact formula (30d
annualized realized vol, interval-detected annualization factor) as a
self-contained, independently-tested function — that method is private to
model.py and shouldn't be imported cross-module, so this is a deliberate
reimplementation, not a duplicate-by-accident.
"""

from __future__ import annotations

import math
from dataclasses import dataclass
from typing import Any

import numpy as np
import pandas as pd


@dataclass(frozen=True)
class AssetContext:
    spot: float
    vol: float  # annualized
    log_return: float  # most recent bar's log return, for AsStateTracker


def realized_vol_annualized(prices: pd.DataFrame, *, lookback: int = 31) -> float | None:
    """Annualized realized vol from an OHLCV frame with a 'close' column and
    either a 'timestamp' column or a DatetimeIndex. None if insufficient data
    or non-positive vol."""
    if len(prices) < lookback:
        return None
    close = prices["close"].to_numpy(float)[-lookback:]
    # Reject a bad tick (zero/negative/non-finite close) BEFORE the log — a
    # non-positive close makes np.log emit -inf and np.std then raise a numpy
    # RuntimeWarning while (correctly) yielding NaN. Guarding here keeps the
    # same return-None behavior with pristine output.
    if not np.all(np.isfinite(close)) or np.any(close <= 0):
        return None
    log_returns = np.diff(np.log(close))
    daily_vol = float(np.std(log_returns))
    if not np.isfinite(daily_vol) or daily_vol <= 0:
        return None

    annualization_factor = 365
    ts = None
    if "timestamp" in prices.columns:
        ts = pd.to_datetime(prices["timestamp"])
    elif isinstance(prices.index, pd.DatetimeIndex):
        ts = prices.index
    if ts is not None and len(ts) >= 2:
        median_delta = pd.Series(ts[-lookback:]).diff().dropna().median()
        if median_delta is not None and hasattr(median_delta, "total_seconds"):
            interval_hours = median_delta.total_seconds() / 3600
            if interval_hours < 2:
                annualization_factor = 365 * 24
            elif interval_hours < 12:
                annualization_factor = 365 * 6
    return daily_vol * math.sqrt(annualization_factor)


async def refresh_asset_context(
    service: Any, asset: str, *, lookback_bars: int = 60
) -> AssetContext | None:
    """Fetch fresh bars via CryptoPriceService, compute spot (last close) +
    annualized realized vol. None if there's not yet enough data for this
    asset (e.g. first-ever call before any bars are cached)."""
    await service.refresh(asset)
    prices = service.get_prices(asset, lookback_bars=lookback_bars)
    if prices is None or prices.empty or len(prices) < 2:
        return None
    vol = realized_vol_annualized(prices)
    if vol is None:
        return None
    closes = prices["close"].to_numpy(float)
    spot = float(closes[-1])
    log_return = float(np.log(closes[-1] / closes[-2])) if closes[-2] > 0 else 0.0
    return AssetContext(spot=spot, vol=vol, log_return=log_return)
