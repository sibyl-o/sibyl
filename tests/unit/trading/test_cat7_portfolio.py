"""Tests for Category 7 portfolio & allocation additions.

Covers Items 7.1 (CEM allocator), 7.7 (strategy correlation monitor).
"""

from __future__ import annotations

import math

import numpy as np
import pytest

from sibyl.monitoring.strategy_correlation import (
    StrategyCorrelationConfig,
    StrategyCorrelationMonitor,
)
from sibyl.trading.cem_allocator import CEMAllocator, CEMAllocatorConfig


class TestCEMAllocator:
    """Item 7.1: Cross-Entropy Method portfolio allocation."""

    def test_weights_sum_to_one(self):
        rng = np.random.default_rng(42)
        returns = rng.normal(0.001, 0.02, (252, 5))
        allocator = CEMAllocator(
            CEMAllocatorConfig(
                population_size=50,
                n_iterations=20,
            )
        )
        weights = allocator.allocate(returns)
        assert abs(weights.sum() - 1.0) < 1e-6

    def test_weights_non_negative(self):
        rng = np.random.default_rng(42)
        returns = rng.normal(0.001, 0.02, (252, 5))
        allocator = CEMAllocator(
            CEMAllocatorConfig(
                population_size=50,
                n_iterations=20,
            )
        )
        weights = allocator.allocate(returns)
        assert (weights >= 0).all()

    def test_correct_number_of_weights(self):
        rng = np.random.default_rng(42)
        returns = rng.normal(0, 0.02, (252, 8))
        allocator = CEMAllocator()
        weights = allocator.allocate(returns)
        assert len(weights) == 8

    def test_prefers_high_sharpe_asset(self):
        """CEM should allocate more to a clearly superior asset."""
        rng = np.random.default_rng(42)
        n = 500
        returns = np.column_stack(
            [
                rng.normal(0.005, 0.01, n),  # High Sharpe
                rng.normal(0.0001, 0.03, n),  # Low Sharpe
                rng.normal(0.0001, 0.03, n),  # Low Sharpe
            ]
        )
        allocator = CEMAllocator(
            CEMAllocatorConfig(
                population_size=100,
                n_iterations=50,
            )
        )
        weights = allocator.allocate(returns)
        assert weights[0] > weights[1]
        assert weights[0] > weights[2]

    def test_overfit_diagnostic_no_val(self):
        """No crash when val_returns not provided."""
        rng = np.random.default_rng(42)
        returns = rng.normal(0, 0.02, (100, 3))
        allocator = CEMAllocator()
        weights = allocator.allocate(returns)
        assert weights.shape == (3,)

    def test_single_asset(self):
        """With a single asset, weight should be 1.0."""
        rng = np.random.default_rng(42)
        returns = rng.normal(0.001, 0.02, (252, 1))
        allocator = CEMAllocator(
            CEMAllocatorConfig(
                population_size=50,
                n_iterations=20,
            )
        )
        weights = allocator.allocate(returns)
        assert abs(weights[0] - 1.0) < 1e-6


class TestStrategyCorrelationMonitor:
    """Item 7.7: Multi-strategy correlation monitor."""

    def test_no_alerts_below_threshold(self):
        monitor = StrategyCorrelationMonitor()
        rng = np.random.default_rng(42)
        for i in range(100):
            monitor.record("strat_a", rng.normal())
            monitor.record("strat_b", rng.normal())
        alerts = monitor.check()
        assert len(alerts) == 0

    def test_alerts_correlated_strategies(self):
        monitor = StrategyCorrelationMonitor(
            StrategyCorrelationConfig(max_correlation=0.3),
        )
        rng = np.random.default_rng(42)
        for i in range(100):
            base = rng.normal()
            monitor.record("strat_a", base)
            monitor.record("strat_b", base + rng.normal(0, 0.1))
        alerts = monitor.check()
        assert len(alerts) >= 1
        assert alerts[0][2] > 0.3  # correlation above threshold

    def test_insufficient_data_no_alert(self):
        monitor = StrategyCorrelationMonitor()
        monitor.record("strat_a", 1.0)
        monitor.record("strat_b", 2.0)
        alerts = monitor.check()
        assert len(alerts) == 0

    def test_strategy_names_tracked(self):
        monitor = StrategyCorrelationMonitor()
        monitor.record("alpha", 1.0)
        monitor.record("beta", 2.0)
        assert "alpha" in monitor.strategy_names
        assert "beta" in monitor.strategy_names

    def test_ring_buffer_overflow(self):
        monitor = StrategyCorrelationMonitor(
            StrategyCorrelationConfig(lookback_trades=20),
        )
        for i in range(50):
            monitor.record("strat", float(i))
        assert len(monitor._buffers["strat"]) == 20

    def test_negative_correlation_detected(self):
        monitor = StrategyCorrelationMonitor(
            StrategyCorrelationConfig(max_correlation=0.3),
        )
        for i in range(100):
            val = float(i % 10)
            monitor.record("strat_a", val)
            monitor.record("strat_b", -val)
        alerts = monitor.check()
        assert len(alerts) >= 1
        assert alerts[0][2] < -0.3

    def test_pearson_perfect_correlation(self):
        result = StrategyCorrelationMonitor._pearson(
            [1, 2, 3, 4, 5],
            [1, 2, 3, 4, 5],
        )
        assert abs(result - 1.0) < 1e-6

    def test_pearson_no_correlation(self):
        result = StrategyCorrelationMonitor._pearson(
            [1, 2, 3, 4],
            [2, 4, 1, 3],
        )
        assert abs(result) < 0.5
