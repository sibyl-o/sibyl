"""Tests for regularized long-short portfolio optimizer."""

from __future__ import annotations

import numpy as np
import pytest

from sibyl.domains.equities.regularized_portfolio import (
    PortfolioResult,
    RegularizedPortfolioBuilder,
    RegularizedPortfolioConfig,
)

# ---------------------------------------------------------------------------
# Config defaults
# ---------------------------------------------------------------------------


class TestConfigDefaults:
    def test_default_values(self):
        cfg = RegularizedPortfolioConfig()
        assert cfg.n_quintiles == 5
        assert cfg.long_quintile == 4
        assert cfg.short_quintile == 0
        assert cfg.lambda_turnover == 0.01
        assert cfg.lambda_ridge == 0.001
        assert cfg.max_weight == 0.10
        assert cfg.min_weight == 0.005
        assert cfg.cost_bps == 10.0

    def test_config_immutable(self):
        cfg = RegularizedPortfolioConfig()
        with pytest.raises(AttributeError):
            cfg.n_quintiles = 10  # type: ignore[misc]


# ---------------------------------------------------------------------------
# Side assignment
# ---------------------------------------------------------------------------


class TestSideAssignment:
    def test_quintile_assignment_10_tickers(self):
        """10 tickers / 5 quintiles = 2 per quintile."""
        scores = {f"T{i}": float(i) for i in range(10)}
        builder = RegularizedPortfolioBuilder()
        long_t, short_t = builder._assign_sides(scores)
        # Bottom quintile (Q0) = T0, T1; top quintile (Q4) = T8, T9
        assert set(short_t) == {"T0", "T1"}
        assert set(long_t) == {"T8", "T9"}

    def test_quintile_assignment_20_tickers(self):
        """20 tickers / 5 quintiles = 4 per quintile."""
        scores = {f"T{i:02d}": float(i) for i in range(20)}
        builder = RegularizedPortfolioBuilder()
        long_t, short_t = builder._assign_sides(scores)
        assert len(short_t) == 4
        assert len(long_t) == 4

    def test_fewer_tickers_than_quintiles(self):
        """Fallback: fewer than n_quintiles tickers uses top/bottom halves."""
        scores = {"A": 1.0, "B": 2.0, "C": 3.0}
        builder = RegularizedPortfolioBuilder()
        long_t, short_t = builder._assign_sides(scores)
        # 3 < 5 quintiles, so mid=1 → short=["A"], long=["B","C"]
        assert short_t == ["A"]
        assert long_t == ["B", "C"]

    def test_single_ticker_goes_long(self):
        """One ticker should go long side only."""
        scores = {"AAPL": 5.0}
        builder = RegularizedPortfolioBuilder()
        long_t, short_t = builder._assign_sides(scores)
        assert long_t == ["AAPL"]
        assert short_t == []


# ---------------------------------------------------------------------------
# Weight computation
# ---------------------------------------------------------------------------


class TestWeightComputation:
    def test_dollar_neutral_gross_one(self):
        """Gross exposure should be ~1.0, net exposure near 0."""
        scores = {f"T{i}": float(i) for i in range(10)}
        builder = RegularizedPortfolioBuilder()
        result = builder.compute_weights(scores)
        assert result.gross_exposure == pytest.approx(1.0, abs=0.01)
        assert abs(result.net_exposure) < 0.2  # approximately dollar-neutral

    def test_long_weights_positive_short_negative(self):
        scores = {f"T{i}": float(i) for i in range(10)}
        builder = RegularizedPortfolioBuilder()
        result = builder.compute_weights(scores)
        for t in result.long_tickers:
            assert result.weights[t] > 0, f"{t} should be positive"
        for t in result.short_tickers:
            assert result.weights[t] < 0, f"{t} should be negative"

    def test_weights_sum_to_expected(self):
        """Sum of |weights| should be 1.0 after normalization."""
        scores = {f"T{i}": float(i) for i in range(20)}
        builder = RegularizedPortfolioBuilder()
        result = builder.compute_weights(scores)
        total_abs = sum(abs(w) for w in result.weights.values())
        assert total_abs == pytest.approx(1.0, abs=0.01)


# ---------------------------------------------------------------------------
# Regularization
# ---------------------------------------------------------------------------


class TestRegularization:
    def test_no_prev_weights_pure_ridge(self):
        """Without previous weights, only ridge shrinkage applies."""
        builder = RegularizedPortfolioBuilder()
        raw = np.array([0.3, -0.2, 0.1])
        prev = np.zeros(3)
        result = builder._regularize(raw, prev)
        # w_opt = raw / (1 + lambda_ridge) since turnover skipped
        expected = raw / (1.0 + 0.001)
        np.testing.assert_allclose(result, expected, atol=1e-10)

    def test_with_prev_weights_turnover_penalty(self):
        """With previous weights, turnover penalty pulls toward prev."""
        builder = RegularizedPortfolioBuilder()
        raw = np.array([0.3, -0.2, 0.1])
        prev = np.array([0.25, -0.15, 0.05])
        result = builder._regularize(raw, prev)
        # w_opt = (raw + 0.01 * prev) / (1 + 0.001 + 0.01)
        expected = (raw + 0.01 * prev) / (1.0 + 0.001 + 0.01)
        np.testing.assert_allclose(result, expected, atol=1e-10)

    def test_high_turnover_penalty_pulls_to_prev(self):
        """Large lambda_turnover should make weights close to prev."""
        cfg = RegularizedPortfolioConfig(lambda_turnover=100.0, lambda_ridge=0.0)
        builder = RegularizedPortfolioBuilder(cfg)
        raw = np.array([0.5, -0.5])
        prev = np.array([0.1, -0.1])
        result = builder._regularize(raw, prev)
        # With very high turnover penalty, weights ≈ prev
        np.testing.assert_allclose(result, prev, atol=0.01)

    def test_high_ridge_shrinks_to_zero(self):
        """Large lambda_ridge should shrink weights toward zero."""
        cfg = RegularizedPortfolioConfig(lambda_ridge=1000.0, lambda_turnover=0.0)
        builder = RegularizedPortfolioBuilder(cfg)
        raw = np.array([0.5, -0.3])
        prev = np.zeros(2)
        result = builder._regularize(raw, prev)
        np.testing.assert_allclose(result, np.zeros(2), atol=0.01)


# ---------------------------------------------------------------------------
# Clipping
# ---------------------------------------------------------------------------


class TestClipping:
    def test_max_weight_respected(self):
        # 20 tickers / 5 quintiles = 4 per quintile → 8 positions
        # max_weight=0.15 is feasible (8 * 0.15 = 1.2 > 1.0)
        scores = {f"T{i}": float(i) for i in range(20)}
        cfg = RegularizedPortfolioConfig(max_weight=0.15)
        builder = RegularizedPortfolioBuilder(cfg)
        result = builder.compute_weights(scores)
        for w in result.weights.values():
            assert abs(w) <= 0.15 + 1e-9

    def test_min_weight_respected(self):
        scores = {f"T{i}": float(i) for i in range(10)}
        cfg = RegularizedPortfolioConfig(min_weight=0.02)
        builder = RegularizedPortfolioBuilder(cfg)
        result = builder.compute_weights(scores)
        for w in result.weights.values():
            assert abs(w) >= 0.02 - 1e-9


# ---------------------------------------------------------------------------
# Cost estimation
# ---------------------------------------------------------------------------


class TestCostEstimation:
    def test_cost_from_turnover(self):
        builder = RegularizedPortfolioBuilder()
        weights = {"A": 0.5, "B": -0.5}
        prev = {"A": 0.3, "B": -0.3}
        cost = builder._apply_costs(weights, prev)
        turnover = abs(0.5 - 0.3) + abs(-0.5 - (-0.3))  # 0.4
        expected = turnover * 10.0 / 10_000.0
        assert cost == pytest.approx(expected)

    def test_zero_turnover_zero_cost(self):
        builder = RegularizedPortfolioBuilder()
        weights = {"A": 0.5, "B": -0.5}
        cost = builder._apply_costs(weights, weights)
        assert cost == pytest.approx(0.0)

    def test_new_positions_full_turnover(self):
        """Entering entirely new positions counts as full turnover."""
        builder = RegularizedPortfolioBuilder()
        weights = {"C": 0.5, "D": -0.5}
        prev = {"A": 0.5, "B": -0.5}
        cost = builder._apply_costs(weights, prev)
        # All 4 tickers change: 0.5+0.5+0.5+0.5 = 2.0 turnover
        expected = 2.0 * 10.0 / 10_000.0
        assert cost == pytest.approx(expected)


# ---------------------------------------------------------------------------
# Turnover calculation in full pipeline
# ---------------------------------------------------------------------------


class TestTurnover:
    def test_turnover_with_prev_weights(self):
        scores = {f"T{i}": float(i) for i in range(10)}
        builder = RegularizedPortfolioBuilder()
        result1 = builder.compute_weights(scores)
        # Shift scores and recompute
        scores2 = {t: s + 1.0 for t, s in scores.items()}
        result2 = builder.compute_weights(scores2, prev_weights=result1.weights)
        assert result2.turnover >= 0
        assert result2.estimated_cost >= 0

    def test_no_prev_weights_zero_turnover(self):
        scores = {f"T{i}": float(i) for i in range(10)}
        builder = RegularizedPortfolioBuilder()
        result = builder.compute_weights(scores)
        assert result.turnover == 0.0
        assert result.estimated_cost == 0.0


# ---------------------------------------------------------------------------
# Edge cases
# ---------------------------------------------------------------------------


class TestEdgeCases:
    def test_empty_scores(self):
        builder = RegularizedPortfolioBuilder()
        result = builder.compute_weights({})
        assert result.weights == {}
        assert result.long_tickers == []
        assert result.short_tickers == []
        assert result.gross_exposure == 0.0

    def test_all_same_score(self):
        """When all scores are identical, deviations are zero — use equal weights."""
        scores = {
            "A": 5.0,
            "B": 5.0,
            "C": 5.0,
            "D": 5.0,
            "E": 5.0,
            "F": 5.0,
            "G": 5.0,
            "H": 5.0,
            "I": 5.0,
            "J": 5.0,
        }
        builder = RegularizedPortfolioBuilder()
        result = builder.compute_weights(scores)
        # Should still produce valid weights without NaN
        for w in result.weights.values():
            assert np.isfinite(w)
        assert result.gross_exposure == pytest.approx(1.0, abs=0.01)

    def test_two_tickers_minimal(self):
        """Minimal portfolio: 1 long, 1 short."""
        scores = {"UP": 10.0, "DOWN": -10.0}
        builder = RegularizedPortfolioBuilder()
        result = builder.compute_weights(scores)
        assert len(result.weights) == 2
        assert result.gross_exposure == pytest.approx(1.0, abs=0.01)


# ---------------------------------------------------------------------------
# PortfolioResult fields
# ---------------------------------------------------------------------------


class TestPortfolioResult:
    def test_result_fields_present(self):
        result = PortfolioResult(
            weights={"A": 0.5, "B": -0.5},
            long_tickers=["A"],
            short_tickers=["B"],
            gross_exposure=1.0,
            net_exposure=0.0,
            turnover=0.2,
            estimated_cost=0.0002,
        )
        assert result.weights == {"A": 0.5, "B": -0.5}
        assert result.long_tickers == ["A"]
        assert result.short_tickers == ["B"]
        assert result.gross_exposure == 1.0
        assert result.net_exposure == 0.0
        assert result.turnover == 0.2
        assert result.estimated_cost == 0.0002

    def test_result_defaults(self):
        result = PortfolioResult(weights={})
        assert result.long_tickers == []
        assert result.short_tickers == []
        assert result.gross_exposure == 0.0
        assert result.net_exposure == 0.0
        assert result.turnover == 0.0
        assert result.estimated_cost == 0.0
