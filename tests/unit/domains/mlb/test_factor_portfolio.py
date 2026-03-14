"""Tests for MLBFactorPortfolio — uncorrelated sub-strategy diversification."""

from __future__ import annotations

import numpy as np
import pytest

from sibyl.domains.mlb.factor_portfolio import (
    MLBFactorPortfolio,
    MLBFactorPortfolioConfig,
    MLBFactorResult,
)


# ------------------------------------------------------------------
# Config
# ------------------------------------------------------------------


class TestConfig:
    def test_defaults(self):
        cfg = MLBFactorPortfolioConfig()
        assert cfg.factor_names == (
            "pitching_mismatch",
            "bullpen_fatigue",
            "weather_edge",
            "park_factor",
        )
        assert cfg.min_correlation == -0.3
        assert cfg.max_correlation == 0.5
        assert cfg.rebalance_window == 30
        assert cfg.min_sharpe == 0.0
        assert cfg.equal_weight_fallback is True

    def test_custom_values(self):
        cfg = MLBFactorPortfolioConfig(
            factor_names=("a", "b"),
            min_sharpe=0.5,
            equal_weight_fallback=False,
        )
        assert cfg.factor_names == ("a", "b")
        assert cfg.min_sharpe == 0.5
        assert cfg.equal_weight_fallback is False

    def test_frozen(self):
        cfg = MLBFactorPortfolioConfig()
        with pytest.raises(AttributeError):
            cfg.min_sharpe = 1.0  # type: ignore[misc]


# ------------------------------------------------------------------
# Result
# ------------------------------------------------------------------


class TestResult:
    def test_mutable_defaults(self):
        r = MLBFactorResult()
        assert r.factor_weights == {}
        assert r.pairwise_correlations == {}
        assert r.diversification_ratio == 1.0
        assert r.factor_sharpes == {}
        assert r.n_active_factors == 0

    def test_mutation(self):
        r = MLBFactorResult()
        r.n_active_factors = 3
        assert r.n_active_factors == 3


# ------------------------------------------------------------------
# Build (end-to-end)
# ------------------------------------------------------------------


def _make_uncorrelated(n: int = 500, seed: int = 42) -> dict[str, np.ndarray]:
    """4 uncorrelated random factor return series with positive means."""
    rng = np.random.default_rng(seed)
    return {
        "pitching_mismatch": rng.normal(0.003, 0.02, n),
        "bullpen_fatigue": rng.normal(0.003, 0.015, n),
        "weather_edge": rng.normal(0.003, 0.025, n),
        "park_factor": rng.normal(0.003, 0.018, n),
    }


class TestBuild:
    def test_four_uncorrelated_factors(self):
        fp = MLBFactorPortfolio()
        result = fp.build(_make_uncorrelated())
        assert result.n_active_factors == 4
        assert abs(sum(result.factor_weights.values()) - 1.0) < 1e-9
        assert result.diversification_ratio >= 1.0

    def test_two_correlated_factors(self):
        rng = np.random.default_rng(99)
        base = rng.normal(0.001, 0.02, 300)
        rets = {
            "a": base,
            "b": base + rng.normal(0, 0.001, 300),  # nearly identical
        }
        fp = MLBFactorPortfolio()
        result = fp.build(rets)
        # Both should still be active but div ratio near 1
        assert result.n_active_factors == 2
        assert abs(sum(result.factor_weights.values()) - 1.0) < 1e-9

    def test_single_factor(self):
        rets = {"only": np.random.default_rng(7).normal(0.001, 0.02, 200)}
        fp = MLBFactorPortfolio()
        result = fp.build(rets)
        assert result.n_active_factors == 1
        assert result.factor_weights["only"] == pytest.approx(1.0)
        assert result.diversification_ratio == pytest.approx(1.0)

    def test_all_below_min_sharpe(self):
        """All negative-Sharpe factors with min_sharpe > 0."""
        rng = np.random.default_rng(55)
        rets = {
            "a": rng.normal(-0.01, 0.02, 200),
            "b": rng.normal(-0.01, 0.02, 200),
        }
        cfg = MLBFactorPortfolioConfig(min_sharpe=1.0, equal_weight_fallback=True)
        fp = MLBFactorPortfolio(cfg)
        result = fp.build(rets)
        # Fallback equal weight
        assert result.factor_weights["a"] == pytest.approx(0.5)
        assert result.factor_weights["b"] == pytest.approx(0.5)

    def test_equal_weight_fallback_disabled(self):
        rng = np.random.default_rng(55)
        rets = {
            "a": rng.normal(-0.01, 0.02, 200),
            "b": rng.normal(-0.01, 0.02, 200),
        }
        cfg = MLBFactorPortfolioConfig(
            min_sharpe=1.0, equal_weight_fallback=False
        )
        fp = MLBFactorPortfolio(cfg)
        result = fp.build(rets)
        assert result.factor_weights["a"] == 0.0
        assert result.factor_weights["b"] == 0.0


# ------------------------------------------------------------------
# Correlations
# ------------------------------------------------------------------


class TestCorrelations:
    def test_uncorrelated(self):
        fp = MLBFactorPortfolio()
        rets = _make_uncorrelated(n=2000)
        corrs = fp._compute_pairwise_correlations(rets)
        for pair, c in corrs.items():
            assert abs(c) < 0.15, f"Expected near-zero corr for {pair}, got {c}"

    def test_perfectly_correlated(self):
        base = np.linspace(0.0, 1.0, 100)
        rets = {"x": base, "y": base * 2.0 + 1.0}
        fp = MLBFactorPortfolio()
        corrs = fp._compute_pairwise_correlations(rets)
        assert corrs[("x", "y")] == pytest.approx(1.0, abs=1e-6)

    def test_negative_correlation(self):
        base = np.linspace(0.0, 1.0, 100)
        rets = {"x": base, "y": -base}
        fp = MLBFactorPortfolio()
        corrs = fp._compute_pairwise_correlations(rets)
        assert corrs[("x", "y")] == pytest.approx(-1.0, abs=1e-6)


# ------------------------------------------------------------------
# Sharpes
# ------------------------------------------------------------------


class TestSharpes:
    def test_positive_sharpe(self):
        rng = np.random.default_rng(10)
        rets = {"f": rng.normal(0.005, 0.02, 500)}
        fp = MLBFactorPortfolio()
        sharpes = fp._compute_sharpes(rets)
        assert sharpes["f"] > 0.0

    def test_negative_sharpe(self):
        rng = np.random.default_rng(10)
        rets = {"f": rng.normal(-0.005, 0.02, 500)}
        fp = MLBFactorPortfolio()
        sharpes = fp._compute_sharpes(rets)
        assert sharpes["f"] < 0.0

    def test_zero_returns(self):
        rets = {"f": np.zeros(100)}
        fp = MLBFactorPortfolio()
        sharpes = fp._compute_sharpes(rets)
        assert sharpes["f"] == 0.0


# ------------------------------------------------------------------
# Weights
# ------------------------------------------------------------------


class TestWeights:
    def test_inverse_vol_equal_corr(self):
        """With zero correlations, factors get equal penalty → equal weight."""
        fp = MLBFactorPortfolio()
        sharpes = {"a": 1.0, "b": 1.0}
        corrs: dict[tuple[str, str], float] = {("a", "b"): 0.0}
        weights = fp._compute_weights(sharpes, corrs)
        assert weights["a"] == pytest.approx(0.5)
        assert weights["b"] == pytest.approx(0.5)

    def test_correlation_penalty(self):
        """Higher correlation with other factors → lower weight."""
        fp = MLBFactorPortfolio()
        sharpes = {"a": 1.0, "b": 1.0, "c": 1.0}
        # b and c are correlated; a is uncorrelated with both
        corrs: dict[tuple[str, str], float] = {
            ("a", "b"): 0.0,
            ("a", "c"): 0.0,
            ("b", "c"): 0.9,
        }
        weights = fp._compute_weights(sharpes, corrs)
        # a should get higher weight (uncorrelated with others)
        assert weights["a"] > weights["b"]
        assert weights["a"] > weights["c"]

    def test_weights_sum_to_one(self):
        fp = MLBFactorPortfolio()
        rets = _make_uncorrelated()
        corrs = fp._compute_pairwise_correlations(rets)
        sharpes = fp._compute_sharpes(rets)
        weights = fp._compute_weights(sharpes, corrs)
        assert abs(sum(weights.values()) - 1.0) < 1e-9


# ------------------------------------------------------------------
# Diversification Ratio
# ------------------------------------------------------------------


class TestDiversificationRatio:
    def test_single_factor_ratio_is_one(self):
        rng = np.random.default_rng(1)
        rets = {"only": rng.normal(0.001, 0.02, 200)}
        fp = MLBFactorPortfolio()
        ratio = fp._compute_diversification_ratio({"only": 1.0}, rets)
        assert ratio == pytest.approx(1.0)

    def test_uncorrelated_ratio_above_one(self):
        fp = MLBFactorPortfolio()
        rets = _make_uncorrelated(n=2000)
        weights = {k: 0.25 for k in rets}
        ratio = fp._compute_diversification_ratio(weights, rets)
        assert ratio > 1.0


# ------------------------------------------------------------------
# Edge Cases
# ------------------------------------------------------------------


class TestEdgeCases:
    def test_empty_returns(self):
        fp = MLBFactorPortfolio()
        result = fp.build({})
        assert result.n_active_factors == 0
        assert result.factor_weights == {}

    def test_single_observation(self):
        rets = {"a": np.array([0.01]), "b": np.array([0.02])}
        fp = MLBFactorPortfolio()
        result = fp.build(rets)
        # Should not crash; Sharpe → 0 with < 2 obs
        assert result.n_active_factors >= 0

    def test_constant_returns(self):
        rets = {
            "a": np.full(100, 0.01),
            "b": np.full(100, 0.02),
        }
        fp = MLBFactorPortfolio()
        result = fp.build(rets)
        # Sharpe is 0 for constant series
        assert abs(sum(result.factor_weights.values()) - 1.0) < 1e-9
