"""Market efficiency tests for prediction market price series.

Implements the Lo-MacKinlay (1988) variance ratio test, which detects
departures from the random walk hypothesis:

    VR(k) = Var(r_k) / [k * Var(r_1)]

where r_k is the k-period return and r_1 is the 1-period return.

**Interpretation:**
- VR(k) ≈ 1.0 → Random walk (efficient market).
- VR(k) > 1.0 → Positive autocorrelation → trending (momentum alpha).
- VR(k) < 1.0 → Negative autocorrelation → mean-reverting (reversion alpha).

The test provides both homoskedastic (z) and heteroskedasticity-robust
(z*) test statistics.  For crypto markets with volatility clustering,
always use z*.

Multiple holding periods (k=2, 5, 10, 20) provide a multi-scale view
of market efficiency that maps directly to strategy selection:
- k=2 (short-term): Microstructure effects, bid-ask bounce.
- k=5 (medium): Weekly mean-reversion/momentum patterns.
- k=10-20 (long): Regime persistence, trend-following viability.

Usage::

    vr = VarianceRatioTest(VarianceRatioConfig(periods=[2, 5, 10, 20]))
    result = vr.test(log_prices)
    for k, vr_stat in result.ratios.items():
        print(f"VR({k}) = {vr_stat.ratio:.3f}, z* = {vr_stat.z_robust:.2f}")

References:
    Lo, A.W. & MacKinlay, A.C. (1988). "Stock market prices do not
    follow random walks: Evidence from a simple specification test."
    Review of Financial Studies, 1(1), 41-66.

    Ante, L. (2021). "How Elon Musk's Twitter Activity Moves
    Cryptocurrency Markets." BRL Working Paper.
"""

from __future__ import annotations

import logging
import math
from dataclasses import dataclass, field

import numpy as np

logger = logging.getLogger(__name__)


@dataclass
class VarianceRatioConfig:
    """Configuration for the variance ratio test.

    Attributes:
        periods: Holding periods (k) to test.  Each produces a
            separate VR(k) statistic.
        min_observations: Minimum number of price observations
            required to run the test.
    """

    periods: list[int] = field(default_factory=lambda: [2, 5, 10, 20])
    min_observations: int = 50

    def __post_init__(self) -> None:
        if not self.periods:
            raise ValueError("periods must be non-empty")
        for k in self.periods:
            if k < 2:
                raise ValueError(f"All periods must be >= 2, got {k}")
        if self.min_observations < 10:
            raise ValueError(
                f"min_observations must be >= 10, got {self.min_observations}",
            )


@dataclass(frozen=True, slots=True)
class VRStatistic:
    """Variance ratio statistic for a single holding period.

    Attributes:
        k: Holding period.
        ratio: Variance ratio VR(k).  1.0 = random walk.
        z_homo: Homoskedastic z-statistic (assumes constant variance).
        z_robust: Heteroskedasticity-robust z-statistic (use this one).
        p_value_robust: Two-sided p-value from the robust z-statistic.
    """

    k: int
    ratio: float
    z_homo: float
    z_robust: float
    p_value_robust: float


@dataclass(frozen=True, slots=True)
class VarianceRatioResult:
    """Results of variance ratio test across multiple holding periods.

    Attributes:
        ratios: Dict of k → VRStatistic.
        n_observations: Number of price observations used.
        is_trending: Whether the majority of periods show VR > 1
            with significant z* (trending/momentum market).
        is_mean_reverting: Whether the majority of periods show VR < 1
            with significant z* (mean-reverting market).
    """

    ratios: dict[int, VRStatistic]
    n_observations: int
    is_trending: bool
    is_mean_reverting: bool


class VarianceRatioTest:
    """Lo-MacKinlay (1988) variance ratio test for market efficiency.

    Stateless: pass price data per call.  Can be shared across
    multiple contracts/assets.
    """

    def __init__(
        self, config: VarianceRatioConfig | None = None,
    ) -> None:
        self._config = config or VarianceRatioConfig()

    @property
    def config(self) -> VarianceRatioConfig:
        return self._config

    def test(self, prices: np.ndarray) -> VarianceRatioResult | None:
        """Run the variance ratio test on a price series.

        Args:
            prices: Array of prices (NOT returns).  Should be in
                levels (e.g., mid-prices in cents).

        Returns:
            VarianceRatioResult, or None if insufficient data.
        """
        if len(prices) < self._config.min_observations:
            return None

        # Compute log prices
        log_prices = np.log(np.maximum(prices.astype(np.float64), 1e-10))
        n = len(log_prices)

        # 1-period log returns
        returns = np.diff(log_prices)
        nq = len(returns)

        if nq < 2:
            return None

        # Variance of 1-period returns (using sample mean)
        mu = float(np.mean(returns))
        sigma2_1 = float(np.sum((returns - mu) ** 2)) / nq

        if sigma2_1 <= 0:
            return None

        ratios: dict[int, VRStatistic] = {}

        for k in self._config.periods:
            if nq < k + 1:
                continue

            stat = self._compute_vr(returns, log_prices, k, nq, mu, sigma2_1)
            if stat is not None:
                ratios[k] = stat

        if not ratios:
            return None

        # Classify trending/mean-reverting (significance threshold: |z*| > 1.96)
        significant_trending = sum(
            1 for s in ratios.values()
            if s.ratio > 1.0 and abs(s.z_robust) > 1.96
        )
        significant_reverting = sum(
            1 for s in ratios.values()
            if s.ratio < 1.0 and abs(s.z_robust) > 1.96
        )
        total = len(ratios)

        return VarianceRatioResult(
            ratios=ratios,
            n_observations=n,
            is_trending=significant_trending > total / 2,
            is_mean_reverting=significant_reverting > total / 2,
        )

    def feature_names(self) -> list[str]:
        """Return feature names for ML consumption."""
        names = []
        for k in self._config.periods:
            names.append(f"vr_{k}")
            names.append(f"vr_{k}_zrobust")
        names.append("vr_is_trending")
        names.append("vr_is_mean_reverting")
        return names

    def features_as_dict(
        self, result: VarianceRatioResult | None,
    ) -> dict[str, float]:
        """Convert result to a flat dict for ML features."""
        features: dict[str, float] = {}
        for k in self._config.periods:
            if result is not None and k in result.ratios:
                features[f"vr_{k}"] = result.ratios[k].ratio
                features[f"vr_{k}_zrobust"] = result.ratios[k].z_robust
            else:
                features[f"vr_{k}"] = float("nan")
                features[f"vr_{k}_zrobust"] = float("nan")

        if result is not None:
            features["vr_is_trending"] = 1.0 if result.is_trending else 0.0
            features["vr_is_mean_reverting"] = (
                1.0 if result.is_mean_reverting else 0.0
            )
        else:
            features["vr_is_trending"] = float("nan")
            features["vr_is_mean_reverting"] = float("nan")

        return features

    @staticmethod
    def _compute_vr(
        returns: np.ndarray,
        log_prices: np.ndarray,
        k: int,
        nq: int,
        mu: float,
        sigma2_1: float,
    ) -> VRStatistic | None:
        """Compute variance ratio and z-statistics for holding period k.

        Uses the Lo-MacKinlay (1988) formulas for both homoskedastic
        and heteroskedasticity-robust test statistics.
        """
        # k-period overlapping returns
        k_returns = log_prices[k:] - log_prices[:-k]
        m = len(k_returns)

        if m < 2:
            return None

        # Variance of k-period returns
        sigma2_k = float(np.sum((k_returns - k * mu) ** 2)) / m

        # Variance ratio
        vr = sigma2_k / (k * sigma2_1) if sigma2_1 > 0 else 1.0

        # --- Homoskedastic z-statistic ---
        # Under H0 (random walk with constant variance):
        # z = (VR(k) - 1) / sqrt(2(2k-1)(k-1) / (3k*nq))
        asymp_var_homo = 2.0 * (2.0 * k - 1.0) * (k - 1.0) / (3.0 * k * nq)
        z_homo = (vr - 1.0) / math.sqrt(max(asymp_var_homo, 1e-15))

        # --- Heteroskedasticity-robust z-statistic (z*) ---
        # Uses the delta method with lag-j autocorrelation weighting
        theta_sum = 0.0
        for j in range(1, k):
            # Weight: (2(k-j)/k)^2
            weight = (2.0 * (k - j) / k) ** 2

            # Estimate delta_j (heteroskedasticity-robust autocovariance)
            if nq < j + 1:
                continue
            numer = 0.0
            denom = 0.0
            for t in range(j, nq):
                a = (returns[t] - mu) ** 2
                b = (returns[t - j] - mu) ** 2
                numer += a * b
                denom += (returns[t] - mu) ** 2

            if denom > 0:
                delta_j = (nq * numer) / (denom ** 2)
            else:
                delta_j = 0.0

            theta_sum += weight * delta_j

        asymp_var_robust = max(theta_sum, 1e-15)
        z_robust = (vr - 1.0) / math.sqrt(asymp_var_robust)

        # Two-sided p-value from standard normal
        p_value = math.erfc(abs(z_robust) / math.sqrt(2.0))

        return VRStatistic(
            k=k,
            ratio=vr,
            z_homo=z_homo,
            z_robust=z_robust,
            p_value_robust=p_value,
        )
