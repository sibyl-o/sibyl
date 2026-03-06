"""Deterministic volatility-percentile regime detection.

Classifies market regime based on rolling realized volatility
percentile-ranked against recent history. No stochastic fitting,
no label flipping, heavy-tail robust.

Serves as a deterministic fallback when HMM regime states are
poorly separated (stability_check fails).

Reference: vol-regime classification (standard practice).
"""

from __future__ import annotations

import logging

import numpy as np

logger = logging.getLogger(__name__)

# Percentile thresholds for 3-regime classification
_LOW_THRESHOLD = 33
_HIGH_THRESHOLD = 67


class VolPercentileRegime:
    """Deterministic 3-regime detector based on vol percentile rank.

    Algorithm:
        1. Compute rolling ``vol_window``-day realized vol
        2. Percentile-rank the current vol within last ``history_window`` days
        3. Classify: <P33 → low-vol, P33-P67 → medium-vol, P67+ → high-vol

    No fitting step — purely deterministic. Always produces the same result
    for the same price series.

    Usage::

        regime = VolPercentileRegime()
        result = regime.classify(prices)
        # result = {"vol_regime": 0, "vol_percentile": 0.25, "realized_vol": 0.45}
    """

    def __init__(
        self,
        vol_window: int = 30,
        history_window: int = 252,
    ) -> None:
        self._vol_window = vol_window
        self._history_window = history_window

    def classify(self, prices: np.ndarray) -> dict[str, float]:
        """Classify current vol regime from price history.

        Args:
            prices: 1D close price array. Needs at least
                ``vol_window + history_window`` observations for full ranking;
                shorter arrays get partial ranking.

        Returns:
            Dict with:
                vol_regime: 0 (low), 1 (medium), 2 (high), or NaN
                vol_percentile: rank in [0, 1], or NaN
                realized_vol: current annualized vol, or NaN
        """
        nan_result: dict[str, float] = {
            "vol_regime": float("nan"),
            "vol_percentile": float("nan"),
            "realized_vol": float("nan"),
        }

        if len(prices) < self._vol_window + 2:
            return nan_result

        # Rolling realized vol (annualized)
        log_returns = np.diff(np.log(prices))
        n_ret = len(log_returns)

        # Compute rolling vol for as many windows as available
        n_vols = n_ret - self._vol_window + 1
        if n_vols < 1:
            return nan_result

        rolling_vols = np.array([
            np.std(log_returns[i : i + self._vol_window]) * np.sqrt(365)
            for i in range(n_vols)
        ])

        current_vol = rolling_vols[-1]

        # Use at most history_window recent vols for percentile ranking
        history = rolling_vols[-self._history_window :]
        percentile = float(np.mean(history <= current_vol))

        # Classify
        if percentile < _LOW_THRESHOLD / 100:
            regime = 0  # low-vol
        elif percentile < _HIGH_THRESHOLD / 100:
            regime = 1  # medium-vol
        else:
            regime = 2  # high-vol

        return {
            "vol_regime": float(regime),
            "vol_percentile": percentile,
            "realized_vol": float(current_vol),
        }
