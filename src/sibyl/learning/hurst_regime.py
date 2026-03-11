"""Hurst exponent regime detection via R/S analysis.

Classifies market regime based on the Hurst exponent:
  - H < 0.45 → mean-reverting (state 0)
  - 0.45 <= H <= 0.55 → random walk (state 1)
  - H > 0.55 → momentum/trending (state 2)

Deterministic — no fitting step. Pattern follows VolPercentileRegime.

Reference:
    Mandelbrot & Wallis (1969) — Rescaled range analysis.
    Peters (1991) — "Chaos and Order in the Capital Markets".
"""

from __future__ import annotations

import logging
from dataclasses import dataclass

import numpy as np

logger = logging.getLogger(__name__)

REGIME_MEAN_REVERT = 0
REGIME_RANDOM_WALK = 1
REGIME_MOMENTUM = 2


@dataclass(frozen=True)
class HurstConfig:
    """Configuration for Hurst exponent regime detection."""

    min_window: int = 20
    max_window: int = 252
    mean_revert_threshold: float = 0.45
    momentum_threshold: float = 0.55


class HurstRegimeDetector:
    """Deterministic regime detector based on the Hurst exponent.

    Uses Rescaled Range (R/S) analysis with log-log regression to
    estimate H. No fit step required.

    Usage::

        detector = HurstRegimeDetector()
        result = detector.classify(prices)
        # result = {"hurst": 0.42, "hurst_regime": 0}
    """

    def __init__(self, config: HurstConfig | None = None) -> None:
        self._config = config or HurstConfig()

    @property
    def config(self) -> HurstConfig:
        return self._config

    @staticmethod
    def compute_hurst(prices: np.ndarray) -> float:
        """Estimate Hurst exponent via R/S analysis.

        Args:
            prices: 1D close price array (at least 20 observations).

        Returns:
            Hurst exponent estimate, or NaN if data is insufficient
            or degenerate.
        """
        prices = np.asarray(prices, dtype=np.float64)
        n = len(prices)
        if n < 20:
            return float("nan")

        # Log returns
        returns = np.diff(np.log(prices))
        returns = returns[np.isfinite(returns)]
        if len(returns) < 10:
            return float("nan")

        # Constant returns → undefined
        if np.std(returns) < 1e-15:
            return float("nan")

        n_ret = len(returns)
        # Window sizes: powers of 2 from 8 up to n_ret//2
        min_div = 8
        max_div = n_ret // 2
        if max_div < min_div:
            return float("nan")

        divs: list[int] = []
        rs_values: list[float] = []

        d = min_div
        while d <= max_div:
            divs.append(d)
            n_blocks = n_ret // d
            rs_block = []
            for i in range(n_blocks):
                block = returns[i * d : (i + 1) * d]
                mean_b = np.mean(block)
                deviate = np.cumsum(block - mean_b)
                r = float(np.max(deviate) - np.min(deviate))
                s = float(np.std(block, ddof=0))
                if s > 1e-15:
                    rs_block.append(r / s)
            if rs_block:
                rs_values.append(float(np.mean(rs_block)))
            else:
                divs.pop()
            d *= 2

        if len(divs) < 2:
            return float("nan")

        log_n = np.log(np.array(divs, dtype=np.float64))
        log_rs = np.log(np.array(rs_values, dtype=np.float64))

        # Linear regression: log(R/S) = H * log(n) + c
        if np.std(log_n) < 1e-15:
            return float("nan")

        slope = float(np.polyfit(log_n, log_rs, 1)[0])
        return slope

    def classify(self, prices: np.ndarray) -> dict[str, float]:
        """Classify regime based on Hurst exponent.

        Returns:
            Dict with:
                hurst: Hurst exponent estimate, or NaN
                hurst_regime: 0 (mean_revert), 1 (random_walk), 2 (momentum), or NaN
        """
        h = self.compute_hurst(prices)
        if np.isnan(h):
            return {"hurst": float("nan"), "hurst_regime": float("nan")}

        cfg = self._config
        if h < cfg.mean_revert_threshold:
            regime = REGIME_MEAN_REVERT
        elif h > cfg.momentum_threshold:
            regime = REGIME_MOMENTUM
        else:
            regime = REGIME_RANDOM_WALK

        return {"hurst": h, "hurst_regime": float(regime)}
