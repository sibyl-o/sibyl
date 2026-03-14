"""Tests for GraphicalPortfolioOptimizer — GLASSO precision matrix portfolio."""

from __future__ import annotations

import numpy as np
import pandas as pd
import pytest

from sibyl.trading.graphical_portfolio import (
    GraphicalPortfolioConfig,
    GraphicalPortfolioOptimizer,
    GraphicalPortfolioResult,
)

# ── Fixtures ──────────────────────────────────────────────────────────


@pytest.fixture
def config():
    return GraphicalPortfolioConfig()


@pytest.fixture
def optimizer(config):
    return GraphicalPortfolioOptimizer(config=config)


@pytest.fixture
def five_asset_returns():
    """Synthetic 5-asset returns with block correlation structure."""
    rng = np.random.RandomState(42)
    n = 200
    # Two correlated blocks: (A, B) and (C, D), E independent
    common1 = rng.normal(0, 0.02, n)
    common2 = rng.normal(0, 0.02, n)
    returns = pd.DataFrame(
        {
            "A": common1 + rng.normal(0, 0.01, n),
            "B": common1 + rng.normal(0, 0.01, n),
            "C": common2 + rng.normal(0, 0.01, n),
            "D": common2 + rng.normal(0, 0.01, n),
            "E": rng.normal(0, 0.03, n),
        }
    )
    return returns


@pytest.fixture
def diagonal_returns():
    """Uncorrelated assets (diagonal covariance)."""
    rng = np.random.RandomState(123)
    n = 200
    return pd.DataFrame(
        {
            "X": rng.normal(0, 0.01, n),
            "Y": rng.normal(0, 0.02, n),
            "Z": rng.normal(0, 0.03, n),
        }
    )


# ── TestConfig ────────────────────────────────────────────────────────


class TestConfig:
    def test_defaults(self):
        cfg = GraphicalPortfolioConfig()
        assert cfg.alpha_lasso == 0.1
        assert cfg.max_iter == 500
        assert cfg.tol == 1e-4
        assert cfg.min_weight == 0.0
        assert cfg.max_weight == 0.15
        assert cfg.min_observations == 60

    def test_custom(self):
        cfg = GraphicalPortfolioConfig(alpha_lasso=0.5, max_iter=100, min_weight=0.05)
        assert cfg.alpha_lasso == 0.5
        assert cfg.max_iter == 100
        assert cfg.min_weight == 0.05

    def test_frozen(self):
        cfg = GraphicalPortfolioConfig()
        with pytest.raises(AttributeError):
            cfg.alpha_lasso = 0.9  # type: ignore[misc]


# ── TestResult ────────────────────────────────────────────────────────


class TestResult:
    def test_mutable(self):
        result = GraphicalPortfolioResult()
        result.sparsity_ratio = 0.5
        assert result.sparsity_ratio == 0.5

    def test_defaults(self):
        result = GraphicalPortfolioResult()
        assert result.weights == {}
        assert result.sparsity_ratio == 0.0
        assert result.condition_number == 0.0
        assert result.n_edges == 0


# ── TestOptimize ──────────────────────────────────────────────────────


class TestOptimize:
    def test_basic_five_asset(self, optimizer, five_asset_returns):
        result = optimizer.optimize(five_asset_returns)
        assert isinstance(result, GraphicalPortfolioResult)
        assert len(result.weights) == 5
        assert set(result.weights.keys()) == {"A", "B", "C", "D", "E"}

    def test_weights_sum_to_one(self, optimizer, five_asset_returns):
        result = optimizer.optimize(five_asset_returns)
        assert sum(result.weights.values()) == pytest.approx(1.0, abs=1e-6)

    def test_weight_bounds_respected(self, five_asset_returns):
        cfg = GraphicalPortfolioConfig(min_weight=0.05, max_weight=0.40)
        opt = GraphicalPortfolioOptimizer(config=cfg)
        result = opt.optimize(five_asset_returns)
        for w in result.weights.values():
            assert w >= cfg.min_weight - 1e-9
            assert w <= cfg.max_weight + 1e-9

    def test_high_alpha_sparser(self, five_asset_returns):
        low = GraphicalPortfolioOptimizer(
            GraphicalPortfolioConfig(alpha_lasso=0.01)
        )
        high = GraphicalPortfolioOptimizer(
            GraphicalPortfolioConfig(alpha_lasso=1.0)
        )
        r_low = low.optimize(five_asset_returns)
        r_high = high.optimize(five_asset_returns)
        assert r_high.sparsity_ratio >= r_low.sparsity_ratio

    def test_dataframe_input(self, optimizer, five_asset_returns):
        result = optimizer.optimize(five_asset_returns)
        assert list(result.weights.keys()) == ["A", "B", "C", "D", "E"]

    def test_array_input_with_names(self, optimizer, five_asset_returns):
        arr = five_asset_returns.values
        names = ["a1", "a2", "a3", "a4", "a5"]
        result = optimizer.optimize(arr, asset_names=names)
        assert list(result.weights.keys()) == names
        assert sum(result.weights.values()) == pytest.approx(1.0, abs=1e-6)

    def test_array_input_no_names(self, optimizer, five_asset_returns):
        arr = five_asset_returns.values
        result = optimizer.optimize(arr)
        assert "asset_0" in result.weights

    def test_precision_matrix_shape(self, optimizer, five_asset_returns):
        result = optimizer.optimize(five_asset_returns)
        assert result.precision_matrix.shape == (5, 5)
        assert result.covariance_matrix.shape == (5, 5)

    def test_precision_matrix_symmetric(self, optimizer, five_asset_returns):
        result = optimizer.optimize(five_asset_returns)
        np.testing.assert_allclose(
            result.precision_matrix, result.precision_matrix.T, atol=1e-8
        )


# ── TestGraphicalLasso ────────────────────────────────────────────────


class TestGraphicalLasso:
    def test_diagonal_case(self, diagonal_returns):
        """Uncorrelated assets should yield near-diagonal precision."""
        opt = GraphicalPortfolioOptimizer(
            GraphicalPortfolioConfig(alpha_lasso=0.05)
        )
        result = opt.optimize(diagonal_returns)
        prec = result.precision_matrix
        # Off-diagonal should be small relative to diagonal
        off_diag = prec[~np.eye(3, dtype=bool)]
        diag = np.diag(prec)
        assert np.max(np.abs(off_diag)) < np.min(np.abs(diag))

    def test_known_structure(self):
        """Block-correlated assets should show graph edges within blocks."""
        # Use larger-scale returns so sample covariance entries dominate alpha
        rng = np.random.RandomState(42)
        n = 200
        common1 = rng.normal(0, 1.0, n)
        common2 = rng.normal(0, 1.0, n)
        returns = pd.DataFrame(
            {
                "A": common1 + rng.normal(0, 0.5, n),
                "B": common1 + rng.normal(0, 0.5, n),
                "C": common2 + rng.normal(0, 0.5, n),
                "D": common2 + rng.normal(0, 0.5, n),
                "E": rng.normal(0, 1.5, n),
            }
        )
        opt = GraphicalPortfolioOptimizer(
            GraphicalPortfolioConfig(alpha_lasso=0.01)
        )
        result = opt.optimize(returns)
        # A-B edge (same block) should be stronger than A-E edge
        prec = result.precision_matrix
        ab_edge = abs(prec[0, 1])
        ae_edge = abs(prec[0, 4])
        assert ab_edge > ae_edge

    def test_convergence(self, five_asset_returns):
        """Low tolerance should converge within max_iter."""
        opt = GraphicalPortfolioOptimizer(
            GraphicalPortfolioConfig(max_iter=1000, tol=1e-6, alpha_lasso=0.1)
        )
        result = opt.optimize(five_asset_returns)
        # Just check it runs and produces valid output
        assert result.sparsity_ratio >= 0.0
        assert result.sparsity_ratio <= 1.0


# ── TestPrecisionToWeights ────────────────────────────────────────────


class TestPrecisionToWeights:
    def test_identity_matrix(self, optimizer):
        """Identity precision → equal weights."""
        prec = np.eye(4)
        weights = optimizer._precision_to_weights(prec)
        np.testing.assert_allclose(weights, 0.25 * np.ones(4), atol=1e-8)

    def test_known_precision(self):
        """Precision with unequal row sums → proportional weights."""
        # Use wide max_weight so clipping doesn't equalize
        cfg = GraphicalPortfolioConfig(max_weight=1.0)
        opt = GraphicalPortfolioOptimizer(config=cfg)
        prec = np.array([[2.0, -0.5], [-0.5, 1.0]])
        weights = opt._precision_to_weights(prec)
        # Row sums: 1.5 and 0.5 → weights 0.75 and 0.25
        assert weights[0] > weights[1]
        assert sum(weights) == pytest.approx(1.0, abs=1e-8)


# ── TestSoftThreshold ─────────────────────────────────────────────────


class TestSoftThreshold:
    def test_positive(self):
        assert GraphicalPortfolioOptimizer._soft_threshold(5.0, 2.0) == 3.0

    def test_negative(self):
        assert GraphicalPortfolioOptimizer._soft_threshold(-5.0, 2.0) == -3.0

    def test_zero(self):
        assert GraphicalPortfolioOptimizer._soft_threshold(0.0, 1.0) == 0.0

    def test_below_threshold(self):
        assert GraphicalPortfolioOptimizer._soft_threshold(0.5, 1.0) == 0.0
        assert GraphicalPortfolioOptimizer._soft_threshold(-0.5, 1.0) == 0.0

    def test_exact_threshold(self):
        assert GraphicalPortfolioOptimizer._soft_threshold(1.0, 1.0) == 0.0
        assert GraphicalPortfolioOptimizer._soft_threshold(-1.0, 1.0) == 0.0


# ── TestSparsity ──────────────────────────────────────────────────────


class TestSparsity:
    def test_full_matrix(self):
        """No zeros → sparsity 0."""
        prec = np.array([[1.0, 0.5], [0.5, 1.0]])
        s = GraphicalPortfolioOptimizer._compute_sparsity(prec)
        assert s == 0.0

    def test_diagonal_matrix(self):
        """Diagonal matrix → sparsity 1."""
        prec = np.diag([1.0, 2.0, 3.0])
        s = GraphicalPortfolioOptimizer._compute_sparsity(prec)
        assert s == 1.0

    def test_single_asset(self):
        prec = np.array([[5.0]])
        s = GraphicalPortfolioOptimizer._compute_sparsity(prec)
        assert s == 0.0


# ── TestEdgeCases ─────────────────────────────────────────────────────


class TestEdgeCases:
    def test_too_few_observations(self, optimizer):
        rng = np.random.RandomState(0)
        short = pd.DataFrame({"A": rng.normal(0, 1, 10), "B": rng.normal(0, 1, 10)})
        with pytest.raises(ValueError, match="at least 60"):
            optimizer.optimize(short)

    def test_single_asset(self):
        rng = np.random.RandomState(0)
        data = pd.DataFrame({"only": rng.normal(0, 0.01, 100)})
        opt = GraphicalPortfolioOptimizer()
        result = opt.optimize(data)
        assert result.weights == {"only": 1.0}
        assert result.precision_matrix.shape == (1, 1)
        assert result.condition_number == 1.0

    def test_highly_correlated(self):
        """Near-collinear assets should still produce valid weights."""
        rng = np.random.RandomState(7)
        base = rng.normal(0, 0.01, 200)
        data = pd.DataFrame(
            {
                "X": base + rng.normal(0, 1e-4, 200),
                "Y": base + rng.normal(0, 1e-4, 200),
                "Z": rng.normal(0, 0.01, 200),
            }
        )
        opt = GraphicalPortfolioOptimizer(
            GraphicalPortfolioConfig(alpha_lasso=0.5)
        )
        result = opt.optimize(data)
        assert sum(result.weights.values()) == pytest.approx(1.0, abs=1e-6)
        for w in result.weights.values():
            assert w >= 0.0

    def test_mismatched_names_raises(self, optimizer):
        rng = np.random.RandomState(0)
        arr = rng.normal(0, 0.01, (100, 3))
        with pytest.raises(ValueError, match="asset_names length"):
            optimizer.optimize(arr, asset_names=["A", "B"])
