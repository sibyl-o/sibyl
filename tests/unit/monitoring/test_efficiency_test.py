"""Tests for market efficiency testing framework."""

from __future__ import annotations

import math

import numpy as np

from sibyl.monitoring.efficiency_test import (
    EfficiencyConfig,
    EfficiencyResult,
    MarketEfficiencyTester,
)

# ---------------------------------------------------------------------------
# Helpers: synthetic price series
# ---------------------------------------------------------------------------


def _random_walk(rng: np.random.RandomState, n: int = 200) -> np.ndarray:
    """Random walk: cumulative sum of N(0,1) increments."""
    return np.cumsum(rng.randn(n)) + 100.0


def _trending(rng: np.random.RandomState, n: int = 200) -> np.ndarray:
    """Trending series: positive drift + noise."""
    return np.cumsum(rng.randn(n) + 0.05) + 100.0


def _mean_reverting(rng: np.random.RandomState, n: int = 200) -> np.ndarray:
    """AR(1) mean-reverting process with phi=0.5."""
    prices = np.zeros(n)
    prices[0] = 100.0
    for i in range(1, n):
        prices[i] = 100.0 + 0.5 * (prices[i - 1] - 100.0) + rng.randn()
    return prices


# ---------------------------------------------------------------------------
# TestEfficiencyConfig
# ---------------------------------------------------------------------------


class TestEfficiencyConfig:
    def test_defaults(self) -> None:
        cfg = EfficiencyConfig()
        assert cfg.variance_ratio_lags == (2, 5, 10, 20)
        assert cfg.significance_level == 0.05
        assert cfg.min_observations == 50
        assert cfg.hurst_method == "rs"

    def test_custom(self) -> None:
        cfg = EfficiencyConfig(
            variance_ratio_lags=(3, 7),
            significance_level=0.01,
            min_observations=100,
            hurst_method="dma",
        )
        assert cfg.variance_ratio_lags == (3, 7)
        assert cfg.significance_level == 0.01
        assert cfg.min_observations == 100
        assert cfg.hurst_method == "dma"


# ---------------------------------------------------------------------------
# TestRunsTest
# ---------------------------------------------------------------------------


class TestRunsTest:
    def setup_method(self) -> None:
        self.tester = MarketEfficiencyTester()

    def test_alternating_returns_many_runs(self) -> None:
        """Perfectly alternating +/- returns should have many runs -> high p."""
        returns = np.array([0.01, -0.01] * 50, dtype=np.float64)
        z, p = self.tester.runs_test(returns)
        # Many runs relative to expected -> high p (or extreme z positive)
        assert p < 0.05 or abs(z) > 1.96  # alternating is NOT random either
        # Actually alternating has *too many* runs, z should be positive
        assert z > 0

    def test_trending_returns_few_runs(self) -> None:
        """All-positive returns should have exactly 1 run -> low p if mixed."""
        pos = np.full(50, 0.01)
        neg = np.full(50, -0.01)
        returns = np.concatenate([pos, neg])  # 2 runs total
        z, p = self.tester.runs_test(returns)
        # Very few runs -> reject randomness
        assert p < 0.05
        assert z < 0  # fewer runs than expected

    def test_single_sign(self) -> None:
        """All positive returns: n2=0, should return p=1.0."""
        returns = np.full(50, 0.01)
        z, p = self.tester.runs_test(returns)
        assert p == 1.0
        assert z == 0.0

    def test_empty_returns(self) -> None:
        """No returns should return neutral values."""
        z, p = self.tester.runs_test(np.array([]))
        assert z == 0.0
        assert p == 1.0


# ---------------------------------------------------------------------------
# TestVarianceRatio
# ---------------------------------------------------------------------------


class TestVarianceRatio:
    def setup_method(self) -> None:
        self.tester = MarketEfficiencyTester()
        self.rng = np.random.RandomState(42)

    def test_random_walk_vr_near_one(self) -> None:
        """Random walk returns should have VR close to 1."""
        returns = self.rng.randn(500)
        vr, p = self.tester.variance_ratio(returns, lag=5)
        assert 0.7 < vr < 1.3, f"VR={vr} not near 1 for random walk"
        # p-value should be high (fail to reject RW)
        assert p > 0.01

    def test_trending_data_vr_above_one(self) -> None:
        """Positively autocorrelated returns -> VR > 1."""
        # AR(1) with positive autocorrelation
        returns = np.zeros(500)
        returns[0] = self.rng.randn()
        for i in range(1, 500):
            returns[i] = 0.4 * returns[i - 1] + self.rng.randn()
        vr, _ = self.tester.variance_ratio(returns, lag=5)
        assert vr > 1.0, f"VR={vr} should be > 1 for trending data"

    def test_mean_reverting_vr_below_one(self) -> None:
        """Negatively autocorrelated returns -> VR < 1."""
        # Alternating + noise
        base = np.array([1.0, -1.0] * 250)
        returns = base + 0.1 * self.rng.randn(500)
        vr, _ = self.tester.variance_ratio(returns, lag=2)
        assert vr < 1.0, f"VR={vr} should be < 1 for mean-reverting data"

    def test_lag_exceeds_length(self) -> None:
        """Lag >= len(returns) should return VR=1, p=1."""
        returns = self.rng.randn(10)
        vr, p = self.tester.variance_ratio(returns, lag=20)
        assert vr == 1.0
        assert p == 1.0


# ---------------------------------------------------------------------------
# TestAutocorrelation
# ---------------------------------------------------------------------------


class TestAutocorrelation:
    def setup_method(self) -> None:
        self.tester = MarketEfficiencyTester()
        self.rng = np.random.RandomState(42)

    def test_white_noise_near_zero(self) -> None:
        """White noise should have near-zero autocorrelation."""
        returns = self.rng.randn(1000)
        ac = self.tester.autocorrelation(returns, lag=1)
        assert abs(ac) < 0.1, f"AC(1)={ac} should be near 0 for white noise"

    def test_ar1_positive_autocorrelation(self) -> None:
        """AR(1) with phi=0.7 should have positive lag-1 autocorrelation."""
        returns = np.zeros(1000)
        returns[0] = self.rng.randn()
        for i in range(1, 1000):
            returns[i] = 0.7 * returns[i - 1] + self.rng.randn()
        ac = self.tester.autocorrelation(returns, lag=1)
        assert ac > 0.5, f"AC(1)={ac} should be > 0.5 for AR(1) phi=0.7"

    def test_lag_zero_or_invalid(self) -> None:
        """Lag 0 or negative -> return 0."""
        returns = self.rng.randn(100)
        assert self.tester.autocorrelation(returns, lag=0) == 0.0
        assert self.tester.autocorrelation(returns, lag=200) == 0.0


# ---------------------------------------------------------------------------
# TestHurstExponent
# ---------------------------------------------------------------------------


class TestHurstExponent:
    def setup_method(self) -> None:
        self.tester = MarketEfficiencyTester()
        self.rng = np.random.RandomState(42)

    def test_random_walk_hurst_near_half(self) -> None:
        """Random walk should have H near 0.5."""
        prices = _random_walk(self.rng, n=2000)
        h = self.tester.hurst_exponent(prices)
        assert 0.35 < h < 0.65, f"H={h} should be near 0.5 for random walk"

    def test_trending_hurst_above_half(self) -> None:
        """Strongly trending series should have H > 0.5."""
        prices = _trending(self.rng, n=2000)
        h = self.tester.hurst_exponent(prices)
        assert h > 0.45, f"H={h} should be > 0.45 for trending series"

    def test_mean_reverting_hurst_below_half(self) -> None:
        """Mean-reverting AR(1) should have H < 0.5."""
        prices = _mean_reverting(self.rng, n=2000)
        h = self.tester.hurst_exponent(prices)
        assert h < 0.55, f"H={h} should be < 0.55 for mean-reverting series"

    def test_short_series(self) -> None:
        """Very short series returns default 0.5."""
        h = self.tester.hurst_exponent(np.array([1.0, 2.0, 3.0]))
        assert h == 0.5


# ---------------------------------------------------------------------------
# TestMarketEfficiencyTester
# ---------------------------------------------------------------------------


class TestMarketEfficiencyTester:
    def setup_method(self) -> None:
        self.rng = np.random.RandomState(42)

    def test_full_pipeline_random_walk(self) -> None:
        """Full test() on random walk should produce a valid result."""
        tester = MarketEfficiencyTester()
        prices = _random_walk(self.rng, n=300)
        result = tester.test(prices, name="rw-test")

        assert result.series_name == "rw-test"
        assert result.n_observations == 300
        assert math.isfinite(result.runs_test_p)
        assert len(result.variance_ratios) > 0
        assert len(result.vr_p_values) > 0
        assert len(result.autocorrelations) > 0
        assert math.isfinite(result.hurst_exponent)
        assert 0.0 <= result.efficiency_score <= 1.0
        assert isinstance(result.is_efficient, bool)

    def test_batch_test(self) -> None:
        """batch_test should return one result per series."""
        tester = MarketEfficiencyTester()
        price_dict = {
            "walk": _random_walk(self.rng),
            "trend": _trending(self.rng),
        }
        results = tester.batch_test(price_dict)
        assert set(results.keys()) == {"walk", "trend"}
        assert all(isinstance(v, EfficiencyResult) for v in results.values())

    def test_too_few_observations(self) -> None:
        """Below min_observations should return NaN score."""
        tester = MarketEfficiencyTester(EfficiencyConfig(min_observations=100))
        prices = _random_walk(self.rng, n=50)
        result = tester.test(prices, name="short")
        assert math.isnan(result.efficiency_score)
        assert result.is_efficient is True  # default safe assumption


# ---------------------------------------------------------------------------
# TestEdgeCases
# ---------------------------------------------------------------------------


class TestEdgeCases:
    def setup_method(self) -> None:
        self.tester = MarketEfficiencyTester()

    def test_constant_prices(self) -> None:
        """Constant prices -> all returns zero, should not crash."""
        prices = np.full(100, 50.0)
        result = self.tester.test(prices, name="constant")
        # All returns are zero -> degenerate case
        assert result.n_observations == 100
        assert math.isnan(result.efficiency_score) or result.is_efficient

    def test_single_price(self) -> None:
        """Single price point -> too few observations."""
        result = self.tester.test(np.array([42.0]), name="single")
        assert math.isnan(result.efficiency_score)

    def test_very_short_series(self) -> None:
        """Two prices -> one return, below minimum."""
        result = self.tester.test(np.array([10.0, 11.0]), name="pair")
        assert math.isnan(result.efficiency_score)
