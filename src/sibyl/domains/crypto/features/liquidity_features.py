"""Liquidity features: Amihud illiquidity and Roll spread estimators.

Implements two classic microstructure measures that capture different
aspects of market liquidity:

Amihud (2002)
    ``illiquidity = mean(|log_return_t| / volume_t) * 1e6``
    over a rolling window.  Higher values indicate less liquid markets
    (large price impact per unit of volume).  Zero-volume bars are skipped;
    if all bars in the window have zero volume, NaN is returned.

    Reference: Amihud, Y. (2002). Illiquidity and stock returns:
    cross-section and time-series effects. *Journal of Financial Markets*.

Roll (1984)
    ``spread = 2 * sqrt(-Cov(r_t, r_{t-1}))``
    when the serial autocovariance of returns is negative (bid-ask bounce),
    else 0.  Needs at least 3 prices (2 returns) to compute a covariance.

    Reference: Roll, R. (1984). A simple implicit measure of the effective
    bid-ask spread in an efficient market. *Journal of Finance*.

Both measures use interval-aware lookback windows via ``_bars(days)``
so that ``amihud_illiquidity_20d`` always represents 20 calendar days
regardless of bar frequency (1h/4h/1d).
"""

from __future__ import annotations

import math

import numpy as np

_BARS_PER_DAY = {"1h": 24, "4h": 6, "1d": 1}


class LiquidityFeatureExtractor:
    """Extract Amihud illiquidity and Roll spread features."""

    def __init__(self, *, interval: str = "1d") -> None:
        self._interval = interval
        self._bpd = _BARS_PER_DAY.get(interval, 1)

    def _bars(self, days: int) -> int:
        """Convert a day-count lookback to bar-count for the configured interval."""
        return max(1, days * self._bpd)

    def extract(self, close: np.ndarray, volume: np.ndarray) -> dict[str, float]:
        """Compute 4 liquidity features from close prices and volume.

        Args:
            close: 1-D array of close prices, oldest-first.
            volume: 1-D array of trading volumes, same length as close.

        Returns:
            Dict with keys: amihud_illiquidity_20d, amihud_illiquidity_60d,
            roll_spread_20d, roll_spread_60d.  Values are float or NaN.
        """
        features: dict[str, float] = {}

        for name, days in [("amihud_illiquidity_20d", 20), ("amihud_illiquidity_60d", 60)]:
            features[name] = self._amihud(close, volume, self._bars(days))

        for name, days in [("roll_spread_20d", 20), ("roll_spread_60d", 60)]:
            features[name] = self._roll(close, self._bars(days))

        return features

    def feature_names(self) -> list[str]:
        """Return ordered list of feature names produced by this extractor."""
        return [
            "amihud_illiquidity_20d",
            "amihud_illiquidity_60d",
            "roll_spread_20d",
            "roll_spread_60d",
        ]

    # ------------------------------------------------------------------
    # Private helpers
    # ------------------------------------------------------------------

    @staticmethod
    def _amihud(close: np.ndarray, volume: np.ndarray, window: int) -> float:
        """Amihud (2002) illiquidity ratio over the last ``window`` bars.

        illiquidity = mean(|log_return_t| / volume_t) * 1e6

        Zero-volume bars are skipped.  Returns NaN if fewer than 2 prices
        in the window or all volume values are zero.
        """
        n = len(close)
        if n < 2 or len(volume) < 2:
            return float("nan")

        # Slice to the window (need window+1 prices for window returns)
        start = max(0, n - window - 1)
        c = close[start:]
        v = volume[
            start + 1 :
        ]  # align volume with returns (return[i] uses close[i] and close[i+1])

        if len(c) < 2:
            return float("nan")

        with np.errstate(divide="ignore", invalid="ignore"):
            log_returns = np.abs(np.diff(np.log(c)))

        # Filter finite returns and non-zero volume
        valid = np.isfinite(log_returns) & (v[: len(log_returns)] > 0)
        if not np.any(valid):
            return float("nan")

        ratios = log_returns[valid] / v[: len(log_returns)][valid]
        return float(np.mean(ratios)) * 1e6

    @staticmethod
    def _roll(close: np.ndarray, window: int) -> float:
        """Roll (1984) effective spread estimator over the last ``window`` bars.

        spread = 2 * sqrt(-Cov(r_t, r_{t-1})) when autocov < 0, else 0.
        Needs at least 3 prices (2 returns) in the window.
        """
        n = len(close)
        if n < 3:
            return float("nan")

        # Slice to the window (need window+1 prices for window returns)
        start = max(0, n - window - 1)
        c = close[start:]

        if len(c) < 3:
            return float("nan")

        with np.errstate(divide="ignore", invalid="ignore"):
            log_returns = np.diff(np.log(c))

        if len(log_returns) < 2:
            return float("nan")

        if not np.all(np.isfinite(log_returns)):
            # Non-finite returns (from zero/negative prices) corrupt lag-1
            # autocovariance structure — return NaN rather than filtering
            return float("nan")

        # Autocovariance at lag 1: Cov(r_t, r_{t-1})
        r_t = log_returns[1:]
        r_t1 = log_returns[:-1]
        autocov = float(np.mean((r_t - np.mean(r_t)) * (r_t1 - np.mean(r_t1))))

        if autocov < 0:
            return 2.0 * math.sqrt(-autocov)
        return 0.0
