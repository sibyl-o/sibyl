"""Statistical tests for market efficiency in prediction market price series.

Implements four classical tests:
- Wald-Wolfowitz runs test (randomness of return signs)
- Lo-MacKinlay (1988) variance ratio test (heteroskedasticity-consistent)
- Sample autocorrelation at multiple lags
- Rescaled range (R/S) Hurst exponent analysis

These tests help identify exploitable inefficiencies: trending behaviour
(H > 0.5, VR > 1), mean reversion (H < 0.5, VR < 1), or serial correlation
in prediction market price movements.

References:
    Lo, A.W. & MacKinlay, A.C. (1988). "Stock Market Prices Do Not Follow
        Random Walks: Evidence from a Simple Specification Test."
        Review of Financial Studies, 1(1), pp. 41-66.
    Hurst, H.E. (1951). "Long-term storage capacity of reservoirs."
        Transactions of the American Society of Civil Engineers, 116, pp. 770-808.
"""

from __future__ import annotations

import logging
import math
from dataclasses import dataclass, field

import numpy as np

logger = logging.getLogger(__name__)


def _normal_cdf(x: float) -> float:
    """Standard normal CDF using math.erfc (codebase convention)."""
    return 0.5 * math.erfc(-x / math.sqrt(2))


def _two_sided_p(z: float) -> float:
    """Two-sided p-value from a z-statistic."""
    return 2.0 * (1.0 - _normal_cdf(abs(z)))


@dataclass(frozen=True)
class EfficiencyConfig:
    """Configuration for market efficiency tests.

    Attributes:
        variance_ratio_lags: Holding periods q for VR(q) tests.
        significance_level: Alpha for rejecting H0 (market is efficient).
        min_observations: Minimum price observations required.
        hurst_method: Method for Hurst exponent ("rs" = rescaled range).
    """

    variance_ratio_lags: tuple[int, ...] = (2, 5, 10, 20)
    significance_level: float = 0.05
    min_observations: int = 50
    hurst_method: str = "rs"


@dataclass
class EfficiencyResult:
    """Comprehensive result from market efficiency tests.

    Attributes:
        series_name: Identifier for the tested price series.
        n_observations: Number of price observations.
        runs_test_p: P-value from Wald-Wolfowitz runs test.
        variance_ratios: VR(q) values keyed by lag q.
        vr_p_values: P-values for each VR(q) test.
        autocorrelations: Sample autocorrelation at each lag.
        hurst_exponent: Estimated Hurst exponent via R/S analysis.
        is_efficient: True if consensus across tests favours efficiency.
        efficiency_score: 0 = perfectly inefficient, 1 = perfectly efficient.
    """

    series_name: str
    n_observations: int
    runs_test_p: float
    variance_ratios: dict[int, float] = field(default_factory=dict)
    vr_p_values: dict[int, float] = field(default_factory=dict)
    autocorrelations: dict[int, float] = field(default_factory=dict)
    hurst_exponent: float = 0.5
    is_efficient: bool = True
    efficiency_score: float = 1.0


class MarketEfficiencyTester:
    """Run a battery of market efficiency tests on price series.

    Usage::

        tester = MarketEfficiencyTester()
        result = tester.test(prices, name="BTC-YES")
        if not result.is_efficient:
            print(f"Inefficiency detected: score={result.efficiency_score:.3f}")
    """

    def __init__(self, config: EfficiencyConfig | None = None) -> None:
        self._config = config or EfficiencyConfig()

    # -- Public API ----------------------------------------------------------

    def test(self, prices: np.ndarray, *, name: str = "") -> EfficiencyResult:
        """Run all efficiency tests on a price series.

        Args:
            prices: 1-D array of prices (at least ``min_observations`` long).
            name: Optional label for the series.

        Returns:
            Comprehensive ``EfficiencyResult``.
        """
        prices = np.asarray(prices, dtype=np.float64).ravel()

        if len(prices) < self._config.min_observations:
            logger.warning(
                "efficiency_test: too few observations (%d < %d) for %s",
                len(prices),
                self._config.min_observations,
                name,
            )
            return EfficiencyResult(
                series_name=name,
                n_observations=len(prices),
                runs_test_p=float("nan"),
                hurst_exponent=float("nan"),
                is_efficient=True,
                efficiency_score=float("nan"),
            )

        # Compute log returns
        with np.errstate(divide="ignore", invalid="ignore"):
            log_prices = np.log(prices)
        returns = np.diff(log_prices)

        # Filter out NaN/inf returns (from zero or negative prices)
        valid_mask = np.isfinite(returns)
        returns = returns[valid_mask]

        if len(returns) < 2 or np.all(returns == 0):
            return EfficiencyResult(
                series_name=name,
                n_observations=len(prices),
                runs_test_p=float("nan"),
                hurst_exponent=float("nan"),
                is_efficient=True,
                efficiency_score=float("nan"),
            )

        # Runs test
        runs_z, runs_p = self.runs_test(returns)

        # Variance ratio tests at configured lags
        vr_dict: dict[int, float] = {}
        vr_p_dict: dict[int, float] = {}
        for lag in self._config.variance_ratio_lags:
            if lag < len(returns):
                vr, vr_p = self.variance_ratio(returns, lag)
                vr_dict[lag] = vr
                vr_p_dict[lag] = vr_p

        # Autocorrelations at the same lags
        ac_dict: dict[int, float] = {}
        for lag in self._config.variance_ratio_lags:
            if lag < len(returns):
                ac_dict[lag] = self.autocorrelation(returns, lag)

        # Hurst exponent
        hurst = self.hurst_exponent(prices)

        # Efficiency score: average of pass/fail across all sub-tests
        alpha = self._config.significance_level
        scores: list[float] = []

        # Runs test contribution
        if math.isfinite(runs_p):
            scores.append(1.0 if runs_p > alpha else 0.0)

        # VR test contributions
        for p in vr_p_dict.values():
            if math.isfinite(p):
                scores.append(1.0 if p > alpha else 0.0)

        # Hurst distance from 0.5 (closer to 0.5 = more efficient)
        if math.isfinite(hurst):
            hurst_score = max(0.0, 1.0 - 2.0 * abs(hurst - 0.5))
            scores.append(hurst_score)

        if scores:
            efficiency_score = sum(scores) / len(scores)
        else:
            efficiency_score = float("nan")

        is_efficient = efficiency_score > 0.5 if math.isfinite(efficiency_score) else True

        result = EfficiencyResult(
            series_name=name,
            n_observations=len(prices),
            runs_test_p=runs_p,
            variance_ratios=vr_dict,
            vr_p_values=vr_p_dict,
            autocorrelations=ac_dict,
            hurst_exponent=hurst,
            is_efficient=is_efficient,
            efficiency_score=efficiency_score,
        )
        logger.info(
            "efficiency_test: name=%s n=%d score=%.3f efficient=%s hurst=%.3f",
            name,
            len(prices),
            efficiency_score if math.isfinite(efficiency_score) else -1.0,
            is_efficient,
            hurst if math.isfinite(hurst) else -1.0,
        )
        return result

    def runs_test(self, returns: np.ndarray) -> tuple[float, float]:
        """Wald-Wolfowitz runs test on return signs.

        A *run* is a consecutive sequence of same-sign returns.  Under H0
        (independence), the number of runs follows a known distribution.

        Returns:
            (z_statistic, p_value) tuple.
        """
        signs = np.sign(returns)
        # Remove zeros (neither positive nor negative)
        signs = signs[signs != 0]

        if len(signs) < 2:
            return 0.0, 1.0

        n1 = int(np.sum(signs > 0))  # positive returns
        n2 = int(np.sum(signs < 0))  # negative returns
        n = n1 + n2

        if n1 == 0 or n2 == 0:
            return 0.0, 1.0

        # Count runs
        runs = 1 + int(np.sum(signs[1:] != signs[:-1]))

        # Expected runs and variance under H0
        e_runs = (2.0 * n1 * n2) / n + 1.0
        denom = n * n * (n - 1.0)
        if denom == 0:
            return 0.0, 1.0
        var_runs = (2.0 * n1 * n2 * (2.0 * n1 * n2 - n)) / denom

        if var_runs <= 0:
            return 0.0, 1.0

        z = (runs - e_runs) / math.sqrt(var_runs)
        p = _two_sided_p(z)
        return z, p

    def variance_ratio(self, returns: np.ndarray, lag: int) -> tuple[float, float]:
        """Lo-MacKinlay (1988) variance ratio test with heteroskedasticity-
        consistent standard errors.

        VR(q) = Var(q-period returns) / (q * Var(1-period returns)).
        Under a random walk, VR(q) = 1.

        Returns:
            (variance_ratio, p_value) tuple.
        """
        n = len(returns)
        if lag < 1 or lag >= n:
            return 1.0, 1.0

        q = lag

        # 1-period variance (using mean-adjusted returns)
        mu = np.mean(returns)
        sigma2_1 = np.sum((returns - mu) ** 2) / (n - 1)

        if sigma2_1 == 0:
            return 1.0, 1.0

        # q-period returns
        q_returns = np.array(
            [np.sum(returns[i : i + q]) for i in range(n - q + 1)]
        )
        sigma2_q = np.sum((q_returns - q * mu) ** 2) / (n - q + 1)

        vr = sigma2_q / (q * sigma2_1)

        # Heteroskedasticity-consistent z-statistic (Lo-MacKinlay 1988)
        # theta(j) = n * sum((r_t - mu)^2 * (r_{t-j} - mu)^2) / (sum((r_t - mu)^2))^2
        sum_sq = np.sum((returns - mu) ** 2)
        if sum_sq == 0:
            return vr, 1.0

        phi = 0.0
        for j in range(1, q):
            delta_j = 0.0
            for t in range(j, n):
                delta_j += (returns[t] - mu) ** 2 * (returns[t - j] - mu) ** 2
            theta_j = n * delta_j / (sum_sq**2)
            weight = 2.0 * (q - j) / q
            phi += weight**2 * theta_j

        if phi <= 0:
            return vr, 1.0

        z = (vr - 1.0) / math.sqrt(phi)
        p = _two_sided_p(z)
        return vr, p

    def autocorrelation(self, returns: np.ndarray, lag: int) -> float:
        """Sample autocorrelation at a given lag.

        Args:
            returns: Array of returns.
            lag: Number of periods.

        Returns:
            Autocorrelation coefficient in [-1, 1].
        """
        n = len(returns)
        if lag < 1 or lag >= n:
            return 0.0

        mu = np.mean(returns)
        demeaned = returns - mu
        var = np.sum(demeaned**2)
        if var == 0:
            return 0.0

        cov = np.sum(demeaned[lag:] * demeaned[:-lag])
        return float(cov / var)

    def hurst_exponent(self, prices: np.ndarray) -> float:
        """Rescaled range (R/S) analysis for Hurst exponent estimation.

        Divides the series into sub-periods of varying lengths, computes
        R/S for each, then regresses log(R/S) on log(n) to estimate H.

        H < 0.5: mean-reverting, H = 0.5: random walk, H > 0.5: trending.

        Args:
            prices: 1-D array of prices.

        Returns:
            Estimated Hurst exponent.
        """
        prices = np.asarray(prices, dtype=np.float64).ravel()
        n = len(prices)

        if n < 20:
            return 0.5

        # Use sub-period sizes from 10 up to n//2
        min_size = 10
        max_size = n // 2
        if min_size > max_size:
            return 0.5

        sizes: list[int] = []
        s = min_size
        while s <= max_size:
            sizes.append(s)
            s = int(s * 1.5)
            if s == sizes[-1]:
                s += 1

        if len(sizes) < 2:
            return 0.5

        log_sizes: list[float] = []
        log_rs: list[float] = []

        for size in sizes:
            rs_values: list[float] = []
            num_blocks = n // size
            if num_blocks == 0:
                continue

            for i in range(num_blocks):
                block = prices[i * size : (i + 1) * size]
                returns = np.diff(block)

                if len(returns) == 0:
                    continue

                mu = np.mean(returns)
                demeaned = returns - mu
                cumulative = np.cumsum(demeaned)

                r = float(np.max(cumulative) - np.min(cumulative))
                s = float(np.std(returns, ddof=0))

                if s > 0:
                    rs_values.append(r / s)

            if rs_values:
                avg_rs = sum(rs_values) / len(rs_values)
                if avg_rs > 0:
                    log_sizes.append(math.log(size))
                    log_rs.append(math.log(avg_rs))

        if len(log_sizes) < 2:
            return 0.5

        # OLS regression: log(R/S) = H * log(n) + c
        x = np.array(log_sizes)
        y = np.array(log_rs)
        x_mean = np.mean(x)
        y_mean = np.mean(y)
        ss_xx = np.sum((x - x_mean) ** 2)

        if ss_xx == 0:
            return 0.5

        ss_xy = np.sum((x - x_mean) * (y - y_mean))
        hurst = float(ss_xy / ss_xx)

        # Clamp to [0, 1] for numerical safety
        return max(0.0, min(1.0, hurst))

    def batch_test(
        self, price_dict: dict[str, np.ndarray]
    ) -> dict[str, EfficiencyResult]:
        """Test multiple price series.

        Args:
            price_dict: Mapping of series name to price array.

        Returns:
            Dict of name to ``EfficiencyResult``.
        """
        results: dict[str, EfficiencyResult] = {}
        for name, prices in price_dict.items():
            results[name] = self.test(prices, name=name)
        return results
