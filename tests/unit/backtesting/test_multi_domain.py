"""Tests for MultiDomainBacktester."""

from __future__ import annotations

import numpy as np
import pytest

from sibyl.backtesting.multi_domain import (
    DomainBacktestConfig,
    DomainResult,
    MultiDomainBacktester,
    MultiDomainResult,
    _correlation_matrix,
    _max_drawdown,
)


# =========================================================================
# Helper data generators
# =========================================================================


def _random_predictions(n: int, seed: int = 42) -> list[float]:
    rng = np.random.RandomState(seed)
    return rng.uniform(0.2, 0.8, n).tolist()


def _good_predictions(n: int) -> tuple[list[float], list[int]]:
    """Predictions that are well-correlated with labels (70% accuracy)."""
    rng = np.random.RandomState(42)
    labels = (rng.rand(n) > 0.5).astype(int).tolist()
    preds = []
    for y in labels:
        if rng.rand() < 0.7:
            preds.append(0.7 if y == 1 else 0.3)
        else:
            preds.append(0.3 if y == 1 else 0.7)
    return preds, labels


def _bad_predictions(n: int) -> tuple[list[float], list[int]]:
    """Random predictions with no signal."""
    rng = np.random.RandomState(99)
    labels = (rng.rand(n) > 0.5).astype(int).tolist()
    preds = rng.uniform(0.3, 0.7, n).tolist()
    return preds, labels


# =========================================================================
# _max_drawdown
# =========================================================================


class TestMaxDrawdown:
    def test_empty(self) -> None:
        assert _max_drawdown([]) == 0.0

    def test_no_drawdown(self) -> None:
        assert _max_drawdown([0.01, 0.02, 0.03]) == 0.0

    def test_simple_drawdown(self) -> None:
        # Go up, then down
        dd = _max_drawdown([0.10, 0.10, -0.20, -0.10])
        assert dd > 0.0
        assert dd < 100.0

    def test_total_loss(self) -> None:
        dd = _max_drawdown([-0.99])
        assert dd > 98.0

    def test_recovery(self) -> None:
        # Drop and recover
        dd = _max_drawdown([0.10, -0.05, 0.10, 0.10])
        assert dd > 0.0


# =========================================================================
# _correlation_matrix
# =========================================================================


class TestCorrelationMatrix:
    def test_single_domain(self) -> None:
        result = _correlation_matrix({"crypto": [0.1, 0.2, 0.3]}, ["crypto"])
        assert result["crypto"]["crypto"] == 1.0

    def test_two_domains_perfect_positive(self) -> None:
        data = {"a": [1.0, 2.0, 3.0, 4.0], "b": [1.0, 2.0, 3.0, 4.0]}
        result = _correlation_matrix(data, ["a", "b"])
        assert result["a"]["b"] == pytest.approx(1.0, abs=1e-6)

    def test_two_domains_perfect_negative(self) -> None:
        data = {"a": [1.0, 2.0, 3.0, 4.0], "b": [4.0, 3.0, 2.0, 1.0]}
        result = _correlation_matrix(data, ["a", "b"])
        assert result["a"]["b"] == pytest.approx(-1.0, abs=1e-6)

    def test_symmetric(self) -> None:
        data = {"a": [1.0, 3.0, 2.0, 5.0], "b": [2.0, 1.0, 4.0, 3.0]}
        result = _correlation_matrix(data, ["a", "b"])
        assert result["a"]["b"] == pytest.approx(result["b"]["a"], abs=1e-6)


# =========================================================================
# DomainResult
# =========================================================================


class TestDomainResult:
    def test_defaults(self) -> None:
        r = DomainResult()
        assert r.n_bets == 0
        assert r.accuracy == 0.0
        assert r.pnl_series == []


# =========================================================================
# MultiDomainResult
# =========================================================================


class TestMultiDomainResult:
    def test_defaults(self) -> None:
        r = MultiDomainResult()
        assert r.domains == []
        assert r.n_total_bets == 0

    def test_summary(self) -> None:
        r = MultiDomainResult(
            portfolio_sharpe=1.5,
            weights={"crypto": 0.5, "nfl": 0.5},
            domain_results={
                "crypto": DomainResult(domain="crypto", n_bets=100, accuracy=0.65),
                "nfl": DomainResult(domain="nfl", n_bets=50, accuracy=0.60),
            },
            n_total_bets=150,
        )
        s = r.summary()
        assert s["portfolio_sharpe"] == 1.5
        assert s["n_total_bets"] == 150
        assert "crypto" in s["per_domain"]
        assert s["per_domain"]["crypto"]["accuracy"] == 0.65


# =========================================================================
# MultiDomainBacktester
# =========================================================================


class TestMultiDomainBacktester:
    def test_empty_inputs_returns_default(self) -> None:
        bt = MultiDomainBacktester()
        result = bt.run(domain_configs=[])
        assert result.n_total_bets == 0

    def test_single_domain(self) -> None:
        preds, labels = _good_predictions(100)
        bt = MultiDomainBacktester()
        result = bt.run(
            domain_configs=[DomainBacktestConfig(domain="crypto")],
            predictions_by_domain={"crypto": preds},
            labels_by_domain={"crypto": labels},
        )
        assert result.n_total_bets == 100
        assert "crypto" in result.domain_results
        assert result.domain_results["crypto"].n_bets == 100
        assert result.domain_results["crypto"].accuracy > 0.5

    def test_two_domains(self) -> None:
        preds_a, labels_a = _good_predictions(100)
        preds_b, labels_b = _bad_predictions(80)
        bt = MultiDomainBacktester()
        result = bt.run(
            domain_configs=[
                DomainBacktestConfig(domain="crypto"),
                DomainBacktestConfig(domain="nfl"),
            ],
            predictions_by_domain={"crypto": preds_a, "nfl": preds_b},
            labels_by_domain={"crypto": labels_a, "nfl": labels_b},
        )
        assert result.n_total_bets == 180
        assert len(result.domains) == 2
        assert "crypto" in result.correlation_matrix
        assert "nfl" in result.correlation_matrix["crypto"]

    def test_equal_weights(self) -> None:
        preds, labels = _good_predictions(50)
        bt = MultiDomainBacktester()
        result = bt.run(
            domain_configs=[
                DomainBacktestConfig(domain="a"),
                DomainBacktestConfig(domain="b"),
            ],
            predictions_by_domain={"a": preds, "b": preds},
            labels_by_domain={"a": labels, "b": labels},
        )
        assert result.weights["a"] == pytest.approx(0.5)
        assert result.weights["b"] == pytest.approx(0.5)

    def test_custom_weights(self) -> None:
        preds, labels = _good_predictions(50)
        bt = MultiDomainBacktester()
        result = bt.run(
            domain_configs=[
                DomainBacktestConfig(domain="a", weight=0.7),
                DomainBacktestConfig(domain="b", weight=0.3),
            ],
            predictions_by_domain={"a": preds, "b": preds},
            labels_by_domain={"a": labels, "b": labels},
        )
        assert result.weights["a"] == pytest.approx(0.7)
        assert result.weights["b"] == pytest.approx(0.3)

    def test_pre_computed_pnl(self) -> None:
        preds = [0.7, 0.3, 0.8]
        labels = [1, 0, 1]
        pnl = [0.05, 0.03, 0.08]
        bt = MultiDomainBacktester()
        result = bt.run(
            domain_configs=[DomainBacktestConfig(domain="test")],
            predictions_by_domain={"test": preds},
            labels_by_domain={"test": labels},
            pnl_by_domain={"test": pnl},
        )
        assert result.domain_results["test"].n_bets == 3
        assert result.domain_results["test"].kelly_roi > 0

    def test_portfolio_sharpe(self) -> None:
        preds, labels = _good_predictions(200)
        bt = MultiDomainBacktester()
        result = bt.run(
            domain_configs=[DomainBacktestConfig(domain="crypto")],
            predictions_by_domain={"crypto": preds},
            labels_by_domain={"crypto": labels},
        )
        # Sharpe should be a real number (can be positive, negative, or zero)
        assert not np.isnan(result.portfolio_sharpe)
        assert not np.isinf(result.portfolio_sharpe)

    def test_max_drawdown_bounded(self) -> None:
        preds, labels = _good_predictions(100)
        bt = MultiDomainBacktester()
        result = bt.run(
            domain_configs=[DomainBacktestConfig(domain="crypto")],
            predictions_by_domain={"crypto": preds},
            labels_by_domain={"crypto": labels},
        )
        assert 0.0 <= result.max_drawdown_pct <= 100.0

    def test_brier_score_computed(self) -> None:
        preds, labels = _good_predictions(100)
        bt = MultiDomainBacktester()
        result = bt.run(
            domain_configs=[DomainBacktestConfig(domain="crypto")],
            predictions_by_domain={"crypto": preds},
            labels_by_domain={"crypto": labels},
        )
        brier = result.domain_results["crypto"].brier
        assert 0.0 <= brier <= 1.0

    def test_diversification_ratio(self) -> None:
        # Two uncorrelated domains should have diversification ratio != 1
        rng = np.random.RandomState(42)
        preds_a = rng.uniform(0.3, 0.7, 100).tolist()
        labels_a = (rng.rand(100) > 0.5).astype(int).tolist()
        rng2 = np.random.RandomState(99)
        preds_b = rng2.uniform(0.3, 0.7, 100).tolist()
        labels_b = (rng2.rand(100) > 0.5).astype(int).tolist()

        bt = MultiDomainBacktester()
        result = bt.run(
            domain_configs=[
                DomainBacktestConfig(domain="a"),
                DomainBacktestConfig(domain="b"),
            ],
            predictions_by_domain={"a": preds_a, "b": preds_b},
            labels_by_domain={"a": labels_a, "b": labels_b},
        )
        # Diversification ratio is computed
        assert not np.isnan(result.diversification_ratio)

    def test_cost_model(self) -> None:
        preds, labels = _good_predictions(50)
        bt_cheap = MultiDomainBacktester(cost_per_round_trip_cents=0)
        bt_expensive = MultiDomainBacktester(cost_per_round_trip_cents=10)

        result_cheap = bt_cheap.run(
            domain_configs=[DomainBacktestConfig(domain="test")],
            predictions_by_domain={"test": preds},
            labels_by_domain={"test": labels},
        )
        result_expensive = bt_expensive.run(
            domain_configs=[DomainBacktestConfig(domain="test")],
            predictions_by_domain={"test": preds},
            labels_by_domain={"test": labels},
        )
        # Higher costs should reduce returns
        roi_cheap = result_cheap.domain_results["test"].kelly_roi
        roi_expensive = result_expensive.domain_results["test"].kelly_roi
        assert roi_cheap >= roi_expensive

    def test_simulate_kelly_pnl_skips_low_edge(self) -> None:
        bt = MultiDomainBacktester()
        # Predictions near 0.5 → edge < 0.02 → skip
        pnl = bt._simulate_kelly_pnl([0.50, 0.51, 0.49], [1, 0, 1], 0.10)
        assert all(p == 0.0 for p in pnl)
