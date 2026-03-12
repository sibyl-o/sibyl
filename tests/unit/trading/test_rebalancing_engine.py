"""Tests for RebalancingEngine."""

from __future__ import annotations

from unittest.mock import MagicMock

import numpy as np
import pytest

from sibyl.trading.rebalancing_engine import (
    RebalanceDecision,
    RebalancingConfig,
    RebalancingEngine,
    RollingMetrics,
)

# ---------------------------------------------------------------------------
# Config validation
# ---------------------------------------------------------------------------


class TestConfigValidation:
    def test_defaults(self):
        cfg = RebalancingConfig()
        assert cfg.enabled is False
        assert cfg.frequency_trades == 500
        assert cfg.sharpe_threshold == 0.20
        assert cfg.corr_threshold == 0.30
        assert cfg.phase_in_trades == 50
        assert cfg.max_weight == 0.60
        assert cfg.min_weight == 0.05

    def test_frequency_too_low(self):
        with pytest.raises(ValueError, match="frequency_trades"):
            RebalancingConfig(frequency_trades=0)

    def test_sharpe_threshold_zero(self):
        with pytest.raises(ValueError, match="sharpe_threshold"):
            RebalancingConfig(sharpe_threshold=0.0)

    def test_corr_threshold_too_high(self):
        with pytest.raises(ValueError, match="corr_threshold"):
            RebalancingConfig(corr_threshold=1.5)

    def test_phase_in_zero(self):
        with pytest.raises(ValueError, match="phase_in_trades"):
            RebalancingConfig(phase_in_trades=0)

    def test_max_weight_invalid(self):
        with pytest.raises(ValueError, match="max_weight"):
            RebalancingConfig(max_weight=0.0)

    def test_min_weight_exceeds_max(self):
        with pytest.raises(ValueError, match="min_weight"):
            RebalancingConfig(min_weight=0.7, max_weight=0.6)


# ---------------------------------------------------------------------------
# RollingMetrics
# ---------------------------------------------------------------------------


class TestRollingMetrics:
    def test_record_and_count(self):
        m = RollingMetrics(["a", "b"], window=10)
        m.record("a", 0.01)
        m.record("a", 0.02)
        assert m.n_observations("a") == 2
        assert m.n_observations("b") == 0

    def test_window_bounded(self):
        m = RollingMetrics(["a"], window=5)
        for i in range(10):
            m.record("a", float(i))
        assert m.n_observations("a") == 5

    def test_nan_ignored(self):
        m = RollingMetrics(["a"], window=10)
        m.record("a", float("nan"))
        assert m.n_observations("a") == 0

    def test_sharpe_insufficient_data(self):
        m = RollingMetrics(["a"], window=10)
        m.record("a", 0.01)
        assert m.sharpe("a") is None

    def test_sharpe_positive(self):
        m = RollingMetrics(["a"], window=100)
        rng = np.random.default_rng(42)
        for r in rng.normal(0.02, 0.01, 50):
            m.record("a", float(r))
        sharpe = m.sharpe("a")
        assert sharpe is not None
        assert sharpe > 0

    def test_sharpe_zero_vol(self):
        m = RollingMetrics(["a"], window=10)
        for _ in range(10):
            m.record("a", 0.01)
        assert m.sharpe("a") == 0.0

    def test_sharpe_dict(self):
        m = RollingMetrics(["a", "b"], window=10)
        for _ in range(10):
            m.record("a", 0.01)
        d = m.sharpe_dict()
        assert "a" in d
        assert "b" in d
        assert d["b"] == 0.0  # No data → default

    def test_correlation_matrix(self):
        m = RollingMetrics(["a", "b"], window=50)
        rng = np.random.default_rng(42)
        x = rng.normal(0, 1, 50)
        for xi in x:
            m.record("a", float(xi))
            m.record("b", float(xi * 0.5 + rng.normal() * 0.1))
        corr = m.correlation_matrix()
        assert corr is not None
        assert corr.shape == (2, 2)
        assert corr[0, 0] == pytest.approx(1.0, abs=1e-6)

    def test_correlation_insufficient_data(self):
        m = RollingMetrics(["a", "b"], window=50)
        m.record("a", 0.01)
        assert m.correlation_matrix() is None

    def test_mean_abs_correlation(self):
        m = RollingMetrics(["a", "b"], window=50)
        rng = np.random.default_rng(42)
        x = rng.normal(0, 1, 50)
        for xi in x:
            m.record("a", float(xi))
            m.record("b", float(xi))  # Perfectly correlated
        mac = m.mean_abs_correlation()
        assert mac is not None
        assert mac == pytest.approx(1.0, abs=0.01)

    def test_unknown_domain_recorded(self):
        m = RollingMetrics(["a"], window=10)
        m.record("new_domain", 0.01)
        assert m.n_observations("new_domain") == 1

    def test_domains_property(self):
        m = RollingMetrics(["x", "y", "z"])
        assert m.domains == ["x", "y", "z"]


# ---------------------------------------------------------------------------
# Construction
# ---------------------------------------------------------------------------


class TestConstruction:
    def test_default(self):
        e = RebalancingEngine(domains=["a", "b"])
        assert e.config.enabled is False
        assert len(e.current_weights) == 2
        assert e.current_weights["a"] == pytest.approx(0.5)

    def test_domains_from_allocator(self):
        allocator = MagicMock()
        allocator.domains = ["x", "y", "z"]
        e = RebalancingEngine(allocator=allocator)
        assert len(e.current_weights) == 3

    def test_domains_override_allocator(self):
        allocator = MagicMock()
        allocator.domains = ["x", "y"]
        e = RebalancingEngine(allocator=allocator, domains=["a", "b", "c"])
        assert len(e.current_weights) == 3

    def test_no_domains(self):
        e = RebalancingEngine()
        assert e.current_weights == {}


# ---------------------------------------------------------------------------
# should_rebalance
# ---------------------------------------------------------------------------


class TestShouldRebalance:
    def test_disabled_never_rebalances(self):
        cfg = RebalancingConfig(enabled=False)
        e = RebalancingEngine(cfg, domains=["a", "b"])
        for i in range(1000):
            e.record_domain_return("a", 0.01)
            e.record_domain_return("b", -0.01)
        assert e.should_rebalance() is False

    def test_single_domain_never_rebalances(self):
        cfg = RebalancingConfig(enabled=True, frequency_trades=5, min_observations=2)
        e = RebalancingEngine(cfg, domains=["a"])
        for _ in range(10):
            e.record_domain_return("a", 0.01)
        assert e.should_rebalance() is False

    def test_insufficient_observations(self):
        cfg = RebalancingConfig(enabled=True, frequency_trades=5, min_observations=20)
        e = RebalancingEngine(cfg, domains=["a", "b"])
        for _ in range(10):
            e.record_domain_return("a", 0.01)
            e.record_domain_return("b", 0.01)
        assert e.should_rebalance() is False

    def test_frequency_trigger(self):
        cfg = RebalancingConfig(
            enabled=True,
            frequency_trades=10,
            min_observations=5,
        )
        e = RebalancingEngine(cfg, domains=["a", "b"])
        for i in range(10):
            e.record_domain_return("a", 0.01)
            e.record_domain_return("b", 0.01)
        assert e.should_rebalance() is True

    def test_sharpe_shift_trigger(self):
        cfg = RebalancingConfig(
            enabled=True,
            frequency_trades=10000,
            sharpe_threshold=0.10,
            min_observations=5,
        )
        e = RebalancingEngine(cfg, domains=["a", "b"])

        # Phase 1: establish baseline
        rng = np.random.default_rng(42)
        for _ in range(20):
            e.record_domain_return("a", float(rng.normal(0.01, 0.01)))
            e.record_domain_return("b", float(rng.normal(0.01, 0.01)))

        # Snapshot baseline Sharpe
        e._last_sharpe = e._metrics.sharpe_dict()
        e._trades_since_rebalance = 0

        # Phase 2: crash domain A
        for _ in range(20):
            e.record_domain_return("a", float(rng.normal(-0.05, 0.01)))
            e.record_domain_return("b", float(rng.normal(0.01, 0.01)))

        assert e.should_rebalance() is True


# ---------------------------------------------------------------------------
# compute_new_weights
# ---------------------------------------------------------------------------


class TestComputeNewWeights:
    def test_no_allocator_equal_weight(self):
        e = RebalancingEngine(domains=["a", "b", "c"])
        w = e.compute_new_weights()
        assert w == {
            "a": pytest.approx(1 / 3),
            "b": pytest.approx(1 / 3),
            "c": pytest.approx(1 / 3),
        }

    def test_allocator_called(self):
        allocator = MagicMock()
        allocator.domains = ["a", "b"]
        result = MagicMock()
        result.weights = {"a": 0.7, "b": 0.3}
        allocator.allocate.return_value = result

        e = RebalancingEngine(allocator=allocator, domains=["a", "b"])
        w = e.compute_new_weights()
        # Should be constrained but roughly proportional
        assert "a" in w and "b" in w
        assert sum(w.values()) == pytest.approx(1.0)

    def test_allocator_failure_fallback(self):
        allocator = MagicMock()
        allocator.domains = ["a", "b"]
        allocator.allocate.side_effect = RuntimeError("boom")

        e = RebalancingEngine(allocator=allocator, domains=["a", "b"])
        w = e.compute_new_weights()
        assert w["a"] == pytest.approx(0.5)
        assert w["b"] == pytest.approx(0.5)

    def test_resets_trade_counter(self):
        e = RebalancingEngine(domains=["a", "b"])
        e._trades_since_rebalance = 100
        e.compute_new_weights()
        assert e.trades_since_rebalance == 0


# ---------------------------------------------------------------------------
# rebalance (full flow)
# ---------------------------------------------------------------------------


class TestRebalance:
    def test_no_trigger_returns_false(self):
        cfg = RebalancingConfig(enabled=True, frequency_trades=1000, min_observations=5)
        e = RebalancingEngine(cfg, domains=["a", "b"])
        for _ in range(5):
            e.record_domain_return("a", 0.01)
            e.record_domain_return("b", 0.01)
        dec = e.rebalance()
        assert dec.should_rebalance is False
        assert dec.new_weights is None

    def test_frequency_triggers_rebalance(self):
        cfg = RebalancingConfig(
            enabled=True,
            frequency_trades=10,
            min_observations=5,
            phase_in_trades=5,
        )
        e = RebalancingEngine(cfg, domains=["a", "b"])
        for _ in range(10):
            e.record_domain_return("a", 0.01)
            e.record_domain_return("b", 0.01)

        dec = e.rebalance()
        assert dec.should_rebalance is True
        assert dec.reason == "frequency"
        assert dec.new_weights is not None

    def test_phase_schedule_created(self):
        cfg = RebalancingConfig(
            enabled=True,
            frequency_trades=5,
            min_observations=3,
            phase_in_trades=10,
        )
        e = RebalancingEngine(cfg, domains=["a", "b"])
        for _ in range(5):
            e.record_domain_return("a", 0.01)
            e.record_domain_return("b", 0.01)

        e.rebalance()
        assert e.phase_in_active is True


# ---------------------------------------------------------------------------
# Phase-in
# ---------------------------------------------------------------------------


class TestPhaseIn:
    def test_linear_interpolation(self):
        old = {"a": 0.6, "b": 0.4}
        new = {"a": 0.4, "b": 0.6}
        schedule = RebalancingEngine.phase_in_weights(old, new, n_steps=4)
        assert len(schedule) == 4

        # Step 1: 25% toward new
        assert schedule[0]["a"] == pytest.approx(0.55)
        assert schedule[0]["b"] == pytest.approx(0.45)

        # Step 4: 100% at new
        assert schedule[3]["a"] == pytest.approx(0.4)
        assert schedule[3]["b"] == pytest.approx(0.6)

    def test_single_step(self):
        old = {"a": 1.0}
        new = {"a": 0.5}
        schedule = RebalancingEngine.phase_in_weights(old, new, n_steps=1)
        assert len(schedule) == 1
        assert schedule[0]["a"] == pytest.approx(0.5)

    def test_new_domain_appears(self):
        old = {"a": 1.0}
        new = {"a": 0.5, "b": 0.5}
        schedule = RebalancingEngine.phase_in_weights(old, new, n_steps=2)
        # Step 1: b goes from 0 → 0.25
        assert schedule[0]["b"] == pytest.approx(0.25)
        # Step 2: b at 0.5
        assert schedule[1]["b"] == pytest.approx(0.5)

    def test_domain_removed(self):
        old = {"a": 0.5, "b": 0.5}
        new = {"a": 1.0}
        schedule = RebalancingEngine.phase_in_weights(old, new, n_steps=2)
        # b ramps down from 0.5 → 0
        assert schedule[1]["b"] == pytest.approx(0.0)

    def test_next_phase_weights(self):
        cfg = RebalancingConfig(
            enabled=True,
            frequency_trades=3,
            min_observations=2,
            phase_in_trades=3,
        )
        e = RebalancingEngine(cfg, domains=["a", "b"])
        for _ in range(3):
            e.record_domain_return("a", 0.01)
            e.record_domain_return("b", 0.01)

        e.rebalance()
        steps = []
        while True:
            w = e.next_phase_weights()
            if w is None:
                break
            steps.append(w)
        assert len(steps) == 3

    def test_phase_in_completes(self):
        cfg = RebalancingConfig(
            enabled=True,
            frequency_trades=3,
            min_observations=2,
            phase_in_trades=2,
        )
        e = RebalancingEngine(cfg, domains=["a", "b"])
        for _ in range(3):
            e.record_domain_return("a", 0.01)
            e.record_domain_return("b", 0.01)

        e.rebalance()
        e.next_phase_weights()
        e.next_phase_weights()
        result = e.next_phase_weights()  # Should be None (exhausted)
        assert result is None
        assert e.phase_in_active is False


# ---------------------------------------------------------------------------
# Cost estimation
# ---------------------------------------------------------------------------


class TestCostEstimation:
    def test_no_change_zero_cost(self):
        old = {"a": 0.5, "b": 0.5}
        cost = RebalancingEngine.estimate_rebalance_cost(old, old)
        assert cost == 0.0

    def test_full_switch_cost(self):
        old = {"a": 1.0, "b": 0.0}
        new = {"a": 0.0, "b": 1.0}
        cost = RebalancingEngine.estimate_rebalance_cost(old, new, cost_per_unit=0.01)
        # Turnover = |0-1| + |1-0| = 2
        assert cost == pytest.approx(0.02)

    def test_partial_rebalance(self):
        old = {"a": 0.6, "b": 0.4}
        new = {"a": 0.5, "b": 0.5}
        cost = RebalancingEngine.estimate_rebalance_cost(old, new, cost_per_unit=0.001)
        # Turnover = 0.1 + 0.1 = 0.2
        assert cost == pytest.approx(0.0002)


# ---------------------------------------------------------------------------
# Weight constraints
# ---------------------------------------------------------------------------


class TestWeightConstraints:
    def test_clipping(self):
        cfg = RebalancingConfig(max_weight=0.6, min_weight=0.1)
        e = RebalancingEngine(cfg, domains=["a", "b", "c"])
        w = e._constrain_weights({"a": 0.9, "b": 0.05, "c": 0.05})
        assert w["a"] <= 0.6 + 1e-6
        assert w["b"] >= 0.1 - 1e-6
        assert sum(w.values()) == pytest.approx(1.0)

    def test_already_valid(self):
        cfg = RebalancingConfig(max_weight=0.6, min_weight=0.05)
        e = RebalancingEngine(cfg, domains=["a", "b"])
        w = e._constrain_weights({"a": 0.5, "b": 0.5})
        assert w["a"] == pytest.approx(0.5)
        assert w["b"] == pytest.approx(0.5)


# ---------------------------------------------------------------------------
# Reset
# ---------------------------------------------------------------------------


class TestReset:
    def test_reset_clears_all(self):
        cfg = RebalancingConfig(enabled=True, frequency_trades=5, min_observations=2)
        e = RebalancingEngine(cfg, domains=["a", "b"])
        for _ in range(10):
            e.record_domain_return("a", 0.01)
            e.record_domain_return("b", 0.01)

        e.reset()
        assert e.trades_since_rebalance == 0
        assert e.current_weights["a"] == pytest.approx(0.5)
        assert e.metrics.n_observations("a") == 0
        assert e.phase_in_active is False


# ---------------------------------------------------------------------------
# Edge cases
# ---------------------------------------------------------------------------


class TestEdgeCases:
    def test_many_domains(self):
        domains = [f"d{i}" for i in range(10)]
        e = RebalancingEngine(domains=domains)
        for d in domains:
            assert e.current_weights[d] == pytest.approx(0.1)

    def test_record_unknown_domain(self):
        """Recording returns for unknown domain should not crash."""
        e = RebalancingEngine(domains=["a", "b"])
        e.record_domain_return("unknown", 0.01)
        assert e.trades_since_rebalance == 1

    def test_rebalance_decision_frozen(self):
        dec = RebalanceDecision(
            should_rebalance=False,
            reason="test",
            old_weights={"a": 0.5},
        )
        with pytest.raises(AttributeError):
            dec.should_rebalance = True  # type: ignore[misc]
