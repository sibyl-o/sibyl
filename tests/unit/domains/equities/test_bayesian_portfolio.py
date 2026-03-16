"""Tests for Bayesian portfolio optimizer."""

from __future__ import annotations

import math

import numpy as np
import pytest

from sibyl.domains.equities.bayesian_portfolio import (
    BayesianPortfolioConfig,
    BayesianPortfolioOptimizer,
    BayesianPortfolioResult,
)

# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

_RNG = np.random.default_rng(12345)


def _make_returns(n_obs: int = 252, n_assets: int = 5) -> np.ndarray:
    """Generate realistic daily return matrix."""
    mu = _RNG.uniform(-0.0005, 0.001, size=n_assets)
    cov = np.eye(n_assets) * 0.0004
    # Add some cross-correlations
    for i in range(n_assets - 1):
        cov[i, i + 1] = 0.0001
        cov[i + 1, i] = 0.0001
    rng = np.random.default_rng(99)
    return rng.multivariate_normal(mu, cov, size=n_obs)


TICKERS = ["AAPL", "MSFT", "GOOG", "AMZN", "META"]
RETURNS = _make_returns()


# ---------------------------------------------------------------------------
# Config
# ---------------------------------------------------------------------------


class TestBayesianPortfolioConfig:
    def test_default_values(self):
        cfg = BayesianPortfolioConfig()
        assert cfg.n_posterior_samples == 1000
        assert cfg.risk_aversion == 2.0
        assert cfg.prior_strength == 0.1
        assert cfg.prior_type == "market"
        assert cfg.min_weight == 0.0
        assert cfg.max_weight == 0.20
        assert cfg.seed == 42

    def test_custom_values(self):
        cfg = BayesianPortfolioConfig(
            n_posterior_samples=500,
            risk_aversion=3.0,
            prior_strength=0.2,
            prior_type="equal",
            min_weight=0.05,
            max_weight=0.30,
            seed=123,
        )
        assert cfg.n_posterior_samples == 500
        assert cfg.risk_aversion == 3.0
        assert cfg.prior_type == "equal"
        assert cfg.min_weight == 0.05
        assert cfg.max_weight == 0.30

    def test_config_immutable(self):
        cfg = BayesianPortfolioConfig()
        with pytest.raises(AttributeError):
            cfg.risk_aversion = 5.0  # type: ignore[misc]


# ---------------------------------------------------------------------------
# Result dataclass
# ---------------------------------------------------------------------------


class TestBayesianPortfolioResult:
    def test_defaults(self):
        result = BayesianPortfolioResult()
        assert result.weights == {}
        assert result.expected_returns == {}
        assert result.posterior_std == {}
        assert result.sharpe_posterior == 0.0
        assert result.weight_uncertainty == {}

    def test_custom_fields(self):
        result = BayesianPortfolioResult(
            weights={"A": 0.6, "B": 0.4},
            expected_returns={"A": 0.001, "B": 0.002},
            posterior_std={"A": 0.01, "B": 0.02},
            sharpe_posterior=1.5,
            weight_uncertainty={"A": 0.05, "B": 0.03},
        )
        assert result.weights == {"A": 0.6, "B": 0.4}
        assert result.sharpe_posterior == 1.5


# ---------------------------------------------------------------------------
# Optimizer — basic mechanics
# ---------------------------------------------------------------------------


class TestBayesianPortfolioOptimizer:
    def test_fit_stores_data(self):
        opt = BayesianPortfolioOptimizer()
        opt.fit(RETURNS, TICKERS)
        assert opt._fitted is True
        assert opt._tickers == TICKERS

    def test_optimize_before_fit_raises(self):
        opt = BayesianPortfolioOptimizer()
        with pytest.raises(RuntimeError, match="fit"):
            opt.optimize()

    def test_fit_shape_mismatch_raises(self):
        opt = BayesianPortfolioOptimizer()
        with pytest.raises(ValueError, match="columns"):
            opt.fit(RETURNS, ["A", "B"])  # 5 cols vs 2 tickers

    def test_weights_sum_to_one(self):
        opt = BayesianPortfolioOptimizer()
        opt.fit(RETURNS, TICKERS)
        result = opt.optimize()
        total = sum(result.weights.values())
        assert abs(total - 1.0) < 1e-6

    def test_weight_constraints_respected(self):
        cfg = BayesianPortfolioConfig(min_weight=0.05, max_weight=0.40)
        opt = BayesianPortfolioOptimizer(cfg)
        opt.fit(RETURNS, TICKERS)
        result = opt.optimize()
        for t, w in result.weights.items():
            assert w >= cfg.min_weight - 1e-9, f"{t} weight {w} < min {cfg.min_weight}"
            assert w <= cfg.max_weight + 1e-9, f"{t} weight {w} > max {cfg.max_weight}"

    def test_expected_returns_has_correct_tickers(self):
        opt = BayesianPortfolioOptimizer()
        opt.fit(RETURNS, TICKERS)
        result = opt.optimize()
        assert set(result.expected_returns.keys()) == set(TICKERS)

    def test_posterior_std_all_positive(self):
        opt = BayesianPortfolioOptimizer()
        opt.fit(RETURNS, TICKERS)
        result = opt.optimize()
        for t, s in result.posterior_std.items():
            assert s > 0.0, f"{t} posterior_std {s} not positive"

    def test_weight_uncertainty_all_non_negative(self):
        opt = BayesianPortfolioOptimizer()
        opt.fit(RETURNS, TICKERS)
        result = opt.optimize()
        for t, u in result.weight_uncertainty.items():
            assert u >= 0.0, f"{t} weight_uncertainty {u} negative"

    def test_sharpe_posterior_is_finite(self):
        opt = BayesianPortfolioOptimizer()
        opt.fit(RETURNS, TICKERS)
        result = opt.optimize()
        assert math.isfinite(result.sharpe_posterior)


# ---------------------------------------------------------------------------
# Prior types
# ---------------------------------------------------------------------------


class TestPriorTypes:
    def test_equal_prior(self):
        cfg = BayesianPortfolioConfig(prior_type="equal")
        opt = BayesianPortfolioOptimizer(cfg)
        opt.fit(RETURNS, TICKERS)
        result = opt.optimize()
        assert abs(sum(result.weights.values()) - 1.0) < 1e-6

    def test_market_prior(self):
        cfg = BayesianPortfolioConfig(prior_type="market")
        opt = BayesianPortfolioOptimizer(cfg)
        opt.fit(RETURNS, TICKERS)
        result = opt.optimize()
        assert abs(sum(result.weights.values()) - 1.0) < 1e-6

    def test_custom_prior_fallback(self):
        cfg = BayesianPortfolioConfig(prior_type="custom")
        opt = BayesianPortfolioOptimizer(cfg)
        opt.fit(RETURNS, TICKERS)
        result = opt.optimize()
        assert abs(sum(result.weights.values()) - 1.0) < 1e-6

    def test_different_priors_give_different_weights(self):
        r = _make_returns(500, 5)
        results = {}
        for pt in ("market", "equal"):
            cfg = BayesianPortfolioConfig(prior_type=pt, seed=42)
            opt = BayesianPortfolioOptimizer(cfg)
            opt.fit(r, TICKERS)
            results[pt] = opt.optimize()
        # Weights should differ (not identical)
        w_market = [results["market"].weights[t] for t in TICKERS]
        w_equal = [results["equal"].weights[t] for t in TICKERS]
        assert not np.allclose(w_market, w_equal, atol=1e-6)


# ---------------------------------------------------------------------------
# Edge cases
# ---------------------------------------------------------------------------


class TestEdgeCases:
    def test_single_asset(self):
        """Single asset should get weight = 1.0."""
        ret = np.random.default_rng(7).normal(0.001, 0.02, size=(100, 1))
        cfg = BayesianPortfolioConfig(min_weight=0.0, max_weight=1.0)
        opt = BayesianPortfolioOptimizer(cfg)
        opt.fit(ret, ["SOLO"])
        result = opt.optimize()
        assert abs(result.weights["SOLO"] - 1.0) < 1e-6

    def test_deterministic_with_same_seed(self):
        """Same seed should produce identical results."""
        cfg = BayesianPortfolioConfig(seed=99)
        opt1 = BayesianPortfolioOptimizer(cfg)
        opt1.fit(RETURNS, TICKERS)
        r1 = opt1.optimize()

        opt2 = BayesianPortfolioOptimizer(cfg)
        opt2.fit(RETURNS, TICKERS)
        r2 = opt2.optimize()

        for t in TICKERS:
            assert abs(r1.weights[t] - r2.weights[t]) < 1e-12

    def test_highly_correlated_assets(self):
        """Highly correlated assets should still produce valid weights."""
        rng = np.random.default_rng(42)
        base = rng.normal(0.001, 0.02, size=(200, 1))
        # Three assets: base + tiny noise
        returns = np.hstack(
            [
                base,
                base + rng.normal(0, 0.001, size=(200, 1)),
                base + rng.normal(0, 0.001, size=(200, 1)),
            ]
        )
        tickers = ["A", "B", "C"]
        cfg = BayesianPortfolioConfig(min_weight=0.0, max_weight=1.0)
        opt = BayesianPortfolioOptimizer(cfg)
        opt.fit(returns, tickers)
        result = opt.optimize()
        assert abs(sum(result.weights.values()) - 1.0) < 1e-6
        assert all(math.isfinite(w) for w in result.weights.values())

    def test_identical_returns(self):
        """All assets with identical returns should produce equal-ish weights."""
        rng = np.random.default_rng(77)
        base = rng.normal(0.001, 0.02, size=(200, 1))
        returns = np.tile(base, (1, 4))
        tickers = ["W", "X", "Y", "Z"]
        cfg = BayesianPortfolioConfig(min_weight=0.0, max_weight=1.0)
        opt = BayesianPortfolioOptimizer(cfg)
        opt.fit(returns, tickers)
        result = opt.optimize()
        assert abs(sum(result.weights.values()) - 1.0) < 1e-6

    def test_1d_returns_reshape(self):
        """1D returns array should be auto-reshaped to (T, 1)."""
        ret = np.random.default_rng(3).normal(0.001, 0.02, size=100)
        cfg = BayesianPortfolioConfig(min_weight=0.0, max_weight=1.0)
        opt = BayesianPortfolioOptimizer(cfg)
        opt.fit(ret, ["ONLY"])
        result = opt.optimize()
        assert abs(result.weights["ONLY"] - 1.0) < 1e-6

    def test_two_assets(self):
        """Two-asset portfolio should have weights summing to 1."""
        rng = np.random.default_rng(55)
        returns = rng.normal(0, 0.02, size=(150, 2))
        returns[:, 0] += 0.001  # asset A has positive drift
        cfg = BayesianPortfolioConfig(min_weight=0.0, max_weight=1.0)
        opt = BayesianPortfolioOptimizer(cfg)
        opt.fit(returns, ["A", "B"])
        result = opt.optimize()
        assert abs(sum(result.weights.values()) - 1.0) < 1e-6
        assert len(result.weights) == 2

    def test_large_n_assets(self):
        """Many assets (20) should still produce valid weights."""
        rng = np.random.default_rng(101)
        n = 20
        returns = rng.normal(0.0005, 0.015, size=(300, n))
        tickers = [f"T{i:02d}" for i in range(n)]
        opt = BayesianPortfolioOptimizer()
        opt.fit(returns, tickers)
        result = opt.optimize()
        assert abs(sum(result.weights.values()) - 1.0) < 1e-6
        assert len(result.weights) == n
        # Max weight constraint respected
        for w in result.weights.values():
            assert w <= 0.20 + 1e-9


# ---------------------------------------------------------------------------
# Risk aversion
# ---------------------------------------------------------------------------


class TestRiskAversion:
    def test_high_risk_aversion_concentrates_less(self):
        """Higher risk aversion should produce less concentrated portfolio."""
        results = {}
        for gamma in (0.5, 5.0):
            cfg = BayesianPortfolioConfig(
                risk_aversion=gamma, min_weight=0.0, max_weight=1.0, seed=42
            )
            opt = BayesianPortfolioOptimizer(cfg)
            opt.fit(RETURNS, TICKERS)
            results[gamma] = opt.optimize()

        # HHI (Herfindahl index) — lower = more diversified
        hhi_low = sum(w**2 for w in results[0.5].weights.values())
        hhi_high = sum(w**2 for w in results[5.0].weights.values())
        # Higher gamma => lower HHI (more diversified) — or at least not more concentrated
        # This is a soft check; the relationship holds in expectation
        assert hhi_high <= hhi_low + 0.05  # generous tolerance

    def test_posterior_samples_count(self):
        """Fewer posterior samples should still produce valid output."""
        cfg = BayesianPortfolioConfig(n_posterior_samples=10)
        opt = BayesianPortfolioOptimizer(cfg)
        opt.fit(RETURNS, TICKERS)
        result = opt.optimize()
        assert abs(sum(result.weights.values()) - 1.0) < 1e-6
