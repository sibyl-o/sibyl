"""EWMA cross-asset correlation tracker (RiskMetrics methodology).

Tracks exponentially weighted moving covariance between two return series
(e.g. BTC and ETH). The decay factor λ=0.94 gives a half-life of ~11
observations (days), making the tracker responsive to regime changes.

    cov_t = λ · cov_{t-1} + (1-λ) · r1_t · r2_t
    var1_t = λ · var1_{t-1} + (1-λ) · r1_t²
    var2_t = λ · var2_{t-1} + (1-λ) · r2_t²
    corr = cov / sqrt(var1 · var2)

No external dependencies — pure Python.
"""

from __future__ import annotations

import math
from dataclasses import dataclass, field


@dataclass
class EWMACorrelationTracker:
    """RiskMetrics EWMA correlation tracker for two return series."""

    decay: float = 0.94
    _cov: float = field(default=0.0, repr=False)
    _var1: float = field(default=0.0, repr=False)
    _var2: float = field(default=0.0, repr=False)
    _n_updates: int = field(default=0, repr=False)
    _min_warmup: int = field(default=20, repr=False)

    def update(self, ret1: float, ret2: float) -> None:
        """Update EWMA covariance and variances with a new pair of returns.

        Args:
            ret1: Log return of asset 1 (e.g. BTC).
            ret2: Log return of asset 2 (e.g. ETH).
        """
        lam = self.decay
        self._cov = lam * self._cov + (1.0 - lam) * ret1 * ret2
        self._var1 = lam * self._var1 + (1.0 - lam) * ret1 * ret1
        self._var2 = lam * self._var2 + (1.0 - lam) * ret2 * ret2
        self._n_updates += 1

    @property
    def is_warmed_up(self) -> bool:
        """Whether enough observations have been seen for a reliable estimate."""
        return self._n_updates >= self._min_warmup

    @property
    def correlation(self) -> float | None:
        """Current EWMA correlation, or None if not warmed up.

        Returns:
            Pearson correlation in [-1, 1], or None if fewer than
            ``_min_warmup`` updates have been recorded.
        """
        if not self.is_warmed_up:
            return None
        denom = math.sqrt(self._var1 * self._var2)
        if denom < 1e-15:
            return None
        raw = self._cov / denom
        # Clamp to [-1, 1] for numerical safety
        return max(-1.0, min(1.0, raw))
