"""Tests for EVT-CVaR tail risk gate — GPD-fitted CVaR for position scaling/blocking."""

from __future__ import annotations

import math

import numpy as np
import pytest

from sibyl.markets.base import Side
from sibyl.risk.tail_risk import (
    CVaRCheckResult,
    CVaRGate,
    TailFitInvariantError,
    TailRiskConfig,
    TailRiskEstimator,
)
from sibyl.trading.signal import Signal

# ============================================================
# Helpers
# ============================================================


def _signal(
    contract_id: str = "TEST-01",
    quantity: int = 10,
    price_cents: int = 50,
    edge_cents: int = 5,
) -> Signal:
    return Signal(
        contract_id=contract_id,
        side=Side.YES,
        quantity=quantity,
        price_cents=price_cents,
        edge_cents=edge_cents,
        model_prob=0.55,
        confidence=0.8,
        strategy="test",
    )


def make_fat_tailed_returns(n: int = 100, seed: int = 42) -> list[float]:
    """Generate daily returns with fat tails (Student-t, df=3)."""
    rng = np.random.default_rng(seed)
    # Student-t with 3 df has fat tails
    returns = rng.standard_t(df=3, size=n) * 0.02  # ~2% daily vol
    return returns.tolist()


def make_extreme_loss_returns(n: int = 200, seed: int = 42) -> list[float]:
    """Generate returns with extreme losses for elevated/extreme CVaR.

    Uses mostly negative returns so the estimator has enough losses to fit,
    with some extreme drawdowns mixed in.
    """
    rng = np.random.default_rng(seed)
    # Heavily negative-biased returns (mean=-0.02) so most are losses
    returns = rng.normal(loc=-0.02, scale=0.04, size=n)
    # Inject extreme losses throughout
    for i in range(0, n, n // 10):
        returns[i] = -0.15  # 15% daily losses
    return returns.tolist()


def make_mild_returns(n: int = 100, seed: int = 42) -> list[float]:
    """Generate mild returns (low vol, few losses)."""
    rng = np.random.default_rng(seed)
    returns = rng.normal(loc=0.001, scale=0.005, size=n)  # ~0.5% daily vol
    return returns.tolist()


# ============================================================
# TailRiskConfig
# ============================================================


class TestTailRiskConfig:
    """Default values and custom overrides."""

    def test_default_values(self):
        config = TailRiskConfig()
        assert config.cvar_confidence == 0.95
        assert config.threshold_quantile == 0.90
        assert config.min_observations == 30
        assert config.elevated_cvar_cents == 5000
        assert config.extreme_cvar_cents == 10000
        assert config.equity_cents == 100_000
        assert config.window_days == 60

    def test_custom_values(self):
        config = TailRiskConfig(
            cvar_confidence=0.99,
            threshold_quantile=0.85,
            min_observations=50,
            elevated_cvar_cents=3000,
            extreme_cvar_cents=8000,
            equity_cents=200_000,
            window_days=90,
        )
        assert config.cvar_confidence == 0.99
        assert config.threshold_quantile == 0.85
        assert config.min_observations == 50
        assert config.elevated_cvar_cents == 3000
        assert config.extreme_cvar_cents == 8000
        assert config.equity_cents == 200_000
        assert config.window_days == 90


# ============================================================
# TailRiskEstimator — basic state
# ============================================================


class TestEstimatorBasic:
    """Estimator fitting and state management."""

    def test_not_fitted_initially(self):
        est = TailRiskEstimator()
        assert est.fitted is False

    def test_fit_insufficient_data(self):
        """Fewer than min_observations -> stays unfitted."""
        est = TailRiskEstimator(TailRiskConfig(min_observations=30))
        est.fit([-0.01, -0.02, -0.03])  # Only 3 negative returns
        assert est.fitted is False

    def test_fit_no_negative_returns(self):
        """All positive returns -> no losses -> stays unfitted."""
        est = TailRiskEstimator()
        est.fit([0.01, 0.02, 0.03, 0.005, 0.001] * 20)  # 100 positive returns
        assert est.fitted is False

    def test_fit_normal_losses(self):
        """Fat-tailed returns should produce a valid GPD fit."""
        est = TailRiskEstimator()
        returns = make_fat_tailed_returns(n=200)
        est.fit(returns)
        assert est.fitted is True
        # Shape parameter should be finite
        summary = est.summary()
        assert summary["fitted"] is True
        assert isinstance(summary["shape"], float)
        assert isinstance(summary["scale"], float)
        assert summary["scale"] > 0
        assert summary["n_exceedances"] > 0
        assert summary["n_total"] > 0

    def test_fit_with_custom_config(self):
        """Custom threshold quantile should change the number of exceedances."""
        config = TailRiskConfig(threshold_quantile=0.80, min_observations=20)
        est = TailRiskEstimator(config)
        returns = make_fat_tailed_returns(n=200)
        est.fit(returns)
        assert est.fitted is True
        # With 80th percentile threshold, expect more exceedances than 90th
        summary = est.summary()
        assert summary["n_exceedances"] > 0


# ============================================================
# TailRiskEstimator — VaR and CVaR
# ============================================================


class TestVaRCVaR:
    """VaR and CVaR computation from fitted GPD."""

    @pytest.fixture()
    def fitted_estimator(self) -> TailRiskEstimator:
        est = TailRiskEstimator()
        est.fit(make_fat_tailed_returns(n=200))
        assert est.fitted
        return est

    def test_var_positive(self, fitted_estimator: TailRiskEstimator):
        """VaR should be positive (represents a loss magnitude)."""
        var = fitted_estimator.var(0.95)
        assert var > 0

    def test_cvar_greater_than_var(self, fitted_estimator: TailRiskEstimator):
        """CVaR >= VaR (by definition, expected shortfall exceeds VaR)."""
        var = fitted_estimator.var(0.95)
        cvar = fitted_estimator.cvar(0.95)
        assert cvar >= var

    def test_cvar_cents(self, fitted_estimator: TailRiskEstimator):
        """CVaR cents correctly scales with equity."""
        cvar_frac = fitted_estimator.cvar(0.95)
        equity = 100_000
        expected = max(0, round(cvar_frac * equity))
        assert fitted_estimator.cvar_cents(0.95, equity) == expected

    def test_cvar_cents_different_equity(self, fitted_estimator: TailRiskEstimator):
        """Larger equity -> proportionally larger CVaR in cents."""
        small = fitted_estimator.cvar_cents(0.95, 50_000)
        large = fitted_estimator.cvar_cents(0.95, 100_000)
        # Should be roughly 2x (integer rounding may cause slight difference)
        assert large >= small

    def test_cvar_99_greater_than_95(self, fitted_estimator: TailRiskEstimator):
        """CVaR at 99% confidence >= CVaR at 95% confidence."""
        cvar95 = fitted_estimator.cvar(0.95)
        cvar99 = fitted_estimator.cvar(0.99)
        assert cvar99 >= cvar95

    def test_var_raises_when_unfitted(self):
        """VaR raises RuntimeError when estimator is not fitted."""
        est = TailRiskEstimator()
        with pytest.raises(RuntimeError, match="not fitted"):
            est.var(0.95)

    def test_cvar_raises_when_unfitted(self):
        """CVaR raises RuntimeError when estimator is not fitted."""
        est = TailRiskEstimator()
        with pytest.raises(RuntimeError, match="not fitted"):
            est.cvar(0.95)


# ============================================================
# TailRiskEstimator — elevated/extreme detection
# ============================================================


class TestElevatedExtreme:
    """is_elevated and is_extreme detection."""

    def test_is_elevated_with_extreme_losses(self):
        """Extreme losses should trigger elevated status."""
        config = TailRiskConfig(
            elevated_cvar_cents=100,  # Low threshold for easy triggering
            equity_cents=100_000,
        )
        est = TailRiskEstimator(config)
        est.fit(make_extreme_loss_returns(n=200))
        assert est.fitted
        # With 15% losses and 100k equity, CVaR should exceed 100 cents
        assert est.is_elevated(threshold_cents=100)

    def test_is_extreme_with_extreme_losses(self):
        """Very extreme losses should trigger extreme status."""
        config = TailRiskConfig(
            elevated_cvar_cents=50,  # Must be < extreme
            extreme_cvar_cents=100,  # Low threshold
            equity_cents=100_000,
        )
        est = TailRiskEstimator(config)
        est.fit(make_extreme_loss_returns(n=200))
        assert est.fitted
        assert est.is_extreme(threshold_cents=100)

    def test_not_elevated_when_unfitted(self):
        """Unfitted estimator returns False for is_elevated."""
        est = TailRiskEstimator()
        assert est.is_elevated() is False

    def test_not_extreme_when_unfitted(self):
        """Unfitted estimator returns False for is_extreme."""
        est = TailRiskEstimator()
        assert est.is_extreme() is False


# ============================================================
# TailRiskEstimator — summary
# ============================================================


class TestSummary:
    """Summary output format."""

    def test_summary_when_unfitted(self):
        est = TailRiskEstimator()
        s = est.summary()
        assert s == {"fitted": False}

    def test_summary_when_fitted(self):
        est = TailRiskEstimator()
        est.fit(make_fat_tailed_returns(n=200))
        s = est.summary()
        assert s["fitted"] is True
        expected_keys = {
            "fitted",
            "shape",
            "scale",
            "threshold",
            "n_exceedances",
            "n_total",
            "var_95",
            "cvar_95",
            "cvar_99",
        }
        assert set(s.keys()) == expected_keys
        assert s["var_95"] > 0
        assert s["cvar_95"] > 0
        assert s["cvar_99"] > 0


# ============================================================
# Shape warning
# ============================================================


class TestShapeWarning:
    """Warning logged when GPD shape >= 1.0 at fit time."""

    def test_shape_ge_1_logs_warning(self, caplog):
        """Shape >= 1.0 should log a warning about infinite mean."""
        est = TailRiskEstimator(TailRiskConfig(min_observations=5, threshold_quantile=0.50))
        # Monkey-patch to force shape >= 1.0 after fit
        import logging

        with caplog.at_level(logging.WARNING, logger="sibyl.risk.tail_risk"):
            # Force a degenerate fit by patching genpareto.fit
            from unittest.mock import patch

            with patch("sibyl.risk.tail_risk.genpareto.fit", return_value=(1.5, 0.0, 0.01)):
                est.fit([-0.05 * i for i in range(1, 51)])
        assert est._fitted is True
        assert est._c >= 1.0
        assert any("shape parameter >= 1.0" in r.message for r in caplog.records)


# ============================================================
# CVaRGate — cold start
# ============================================================


class TestCVaRGateColdStart:
    """Unfitted estimator -> pass through."""

    def test_cold_start_approves(self):
        gate = CVaRGate()
        result = gate.check(_signal())
        assert result.approved is True
        assert result.scale == 1.0
        assert result.reason == "cold_start"
        assert result.cvar_cents == 0

    def test_cold_start_not_elevated(self):
        gate = CVaRGate()
        result = gate.check(_signal())
        assert result.is_elevated is False
        assert result.is_extreme is False


# ============================================================
# CVaRGate — normal regime
# ============================================================


class TestCVaRGateNormal:
    """Low CVaR -> approved, scale=1.0."""

    def test_normal_regime_passes(self):
        config = TailRiskConfig(
            elevated_cvar_cents=50_000,  # Very high thresholds
            extreme_cvar_cents=100_000,
            equity_cents=100_000,
        )
        gate = CVaRGate(config=config)
        gate.update(make_mild_returns(n=100))
        # Mild returns shouldn't exceed 50k cents CVaR
        result = gate.check(_signal())
        assert result.approved is True
        assert result.scale == 1.0
        assert result.is_elevated is False
        assert result.is_extreme is False
        assert result.cvar_cents >= 0


# ============================================================
# CVaRGate — elevated regime
# ============================================================


class TestCVaRGateElevated:
    """Elevated CVaR -> approved, scale=0.5."""

    def test_elevated_regime_scales(self):
        # Use extreme losses with a low elevated threshold
        config = TailRiskConfig(
            elevated_cvar_cents=100,  # Very low threshold
            extreme_cvar_cents=999_999,  # Very high extreme (won't trigger)
            equity_cents=100_000,
        )
        gate = CVaRGate(config=config)
        gate.update(make_extreme_loss_returns(n=200))
        result = gate.check(_signal())
        assert result.approved is True
        assert result.scale == 0.5
        assert result.is_elevated is True
        assert result.is_extreme is False
        assert result.cvar_cents > 0
        assert "elevated_tail_risk" in result.reason


# ============================================================
# CVaRGate — extreme regime
# ============================================================


class TestCVaRGateExtreme:
    """Extreme CVaR -> blocked."""

    def test_extreme_regime_blocks(self):
        config = TailRiskConfig(
            elevated_cvar_cents=50,  # Very low
            extreme_cvar_cents=100,  # Very low extreme threshold
            equity_cents=100_000,
        )
        gate = CVaRGate(config=config)
        gate.update(make_extreme_loss_returns(n=200))
        result = gate.check(_signal())
        assert result.approved is False
        assert result.scale == 0.0
        assert result.is_extreme is True
        assert result.cvar_cents > 0
        assert "extreme_tail_risk" in result.reason


# ============================================================
# CVaRGate — update
# ============================================================


class TestCVaRGateUpdate:
    """update() refits estimator."""

    def test_update_fits_estimator(self):
        gate = CVaRGate()
        assert gate.estimator.fitted is False
        gate.update(make_fat_tailed_returns(n=200))
        assert gate.estimator.fitted is True

    def test_update_trims_to_window(self):
        """update() respects window_days config."""
        config = TailRiskConfig(
            window_days=30,
            min_observations=10,
            threshold_quantile=0.70,
        )
        gate = CVaRGate(config=config)
        # Pass 200 returns but window is 30 -- only last 30 used
        returns = make_fat_tailed_returns(n=200)
        gate.update(returns)
        # With min_obs=10 and threshold_quantile=0.70, should have
        # enough losses and exceedances to fit
        assert gate.estimator.fitted is True

    def test_update_with_insufficient_data(self):
        """update() with too few returns keeps estimator unfitted."""
        gate = CVaRGate()
        gate.update([-0.01, -0.02])
        assert gate.estimator.fitted is False


# ============================================================
# CVaRCheckResult
# ============================================================


class TestCVaRCheckResult:
    """CVaRCheckResult dataclass."""

    def test_default_values(self):
        result = CVaRCheckResult(approved=True)
        assert result.approved is True
        assert result.scale == 1.0
        assert result.reason == ""
        assert result.cvar_cents == 0
        assert result.is_elevated is False
        assert result.is_extreme is False

    def test_custom_values(self):
        result = CVaRCheckResult(
            approved=False,
            scale=0.0,
            reason="extreme",
            cvar_cents=15000,
            is_extreme=True,
        )
        assert result.approved is False
        assert result.scale == 0.0
        assert result.is_extreme is True
        assert result.cvar_cents == 15000


# ============================================================
# RiskManager integration
# ============================================================


class TestRiskManagerIntegration:
    """Verify CVaR gate wired correctly in risk hierarchy."""

    def test_cvar_gate_blocks_when_extreme(self):
        """Extreme CVaR blocks the signal through risk manager."""
        from sibyl.risk.risk_manager import RiskManager, RiskManagerConfig

        config = RiskManagerConfig(
            enforce_feature_health=False,
            enforce_cvar_gate=True,
        )

        # Create a CVaRGate that will report extreme
        cvar_config = TailRiskConfig(
            elevated_cvar_cents=50,
            extreme_cvar_cents=100,
            equity_cents=100_000,
        )
        gate = CVaRGate(config=cvar_config)
        gate.update(make_extreme_loss_returns(n=200))

        rm = RiskManager(
            bankroll_cents=100_000,
            config=config,
            cvar_gate=gate,
        )

        result = rm.check_signal(_signal(quantity=10))
        assert not result.approved
        assert result.layer == "cvar_gate"
        assert "CVaR gate" in result.reason

    def test_cvar_gate_scales_when_elevated(self):
        """Elevated CVaR scales signal quantity through risk manager."""
        from sibyl.risk.risk_manager import RiskManager, RiskManagerConfig

        config = RiskManagerConfig(
            enforce_feature_health=False,
            enforce_cvar_gate=True,
        )

        cvar_config = TailRiskConfig(
            elevated_cvar_cents=100,  # Low threshold
            extreme_cvar_cents=999_999,  # Won't trigger extreme
            equity_cents=100_000,
        )
        gate = CVaRGate(config=cvar_config)
        gate.update(make_extreme_loss_returns(n=200))

        rm = RiskManager(
            bankroll_cents=100_000,
            config=config,
            cvar_gate=gate,
        )

        result = rm.check_signal(_signal(quantity=10))
        assert result.approved
        assert result.signal.quantity == 5  # 10 * 0.5

    def test_cvar_gate_passes_when_normal(self):
        """Normal CVaR passes signal through without scaling."""
        from sibyl.risk.risk_manager import RiskManager, RiskManagerConfig

        config = RiskManagerConfig(
            enforce_feature_health=False,
            enforce_cvar_gate=True,
        )

        cvar_config = TailRiskConfig(
            elevated_cvar_cents=50_000,
            extreme_cvar_cents=100_000,
            equity_cents=100_000,
        )
        gate = CVaRGate(config=cvar_config)
        gate.update(make_mild_returns(n=100))

        rm = RiskManager(
            bankroll_cents=100_000,
            config=config,
            cvar_gate=gate,
        )

        result = rm.check_signal(_signal(quantity=10))
        assert result.approved
        assert result.signal.quantity == 10  # No scaling

    def test_cvar_gate_bypassed_when_disabled(self):
        """enforce_cvar_gate=False bypasses the gate entirely."""
        from sibyl.risk.risk_manager import RiskManager, RiskManagerConfig

        config = RiskManagerConfig(
            enforce_feature_health=False,
            enforce_cvar_gate=False,
        )

        # Gate would block, but is disabled
        cvar_config = TailRiskConfig(
            elevated_cvar_cents=50,
            extreme_cvar_cents=100,
            equity_cents=100_000,
        )
        gate = CVaRGate(config=cvar_config)
        gate.update(make_extreme_loss_returns(n=200))

        rm = RiskManager(
            bankroll_cents=100_000,
            config=config,
            cvar_gate=gate,
        )

        result = rm.check_signal(_signal(quantity=10))
        assert result.approved
        assert result.signal.quantity == 10  # No scaling

    def test_no_cvar_gate_provided_is_fine(self):
        """Risk manager works without CVaR gate (backward-compatible)."""
        from sibyl.risk.risk_manager import RiskManager, RiskManagerConfig

        config = RiskManagerConfig(enforce_feature_health=False)
        rm = RiskManager(bankroll_cents=100_000, config=config)
        result = rm.check_signal(_signal())
        assert result.approved

    def test_cvar_gate_cold_start_passes(self):
        """Unfitted CVaR gate passes signals through."""
        from sibyl.risk.risk_manager import RiskManager, RiskManagerConfig

        config = RiskManagerConfig(
            enforce_feature_health=False,
            enforce_cvar_gate=True,
        )
        gate = CVaRGate()  # Not updated with any returns

        rm = RiskManager(
            bankroll_cents=100_000,
            config=config,
            cvar_gate=gate,
        )

        result = rm.check_signal(_signal(quantity=10))
        assert result.approved
        assert result.signal.quantity == 10

    def test_cvar_gate_block_recorded_in_stats(self):
        """CVaR gate blocks are tracked in risk manager stats."""
        from sibyl.risk.risk_manager import RiskManager, RiskManagerConfig

        config = RiskManagerConfig(
            enforce_feature_health=False,
            enforce_cvar_gate=True,
        )

        cvar_config = TailRiskConfig(
            elevated_cvar_cents=50,
            extreme_cvar_cents=100,
            equity_cents=100_000,
        )
        gate = CVaRGate(config=cvar_config)
        gate.update(make_extreme_loss_returns(n=200))

        rm = RiskManager(
            bankroll_cents=100_000,
            config=config,
            cvar_gate=gate,
        )

        rm.check_signal(_signal())
        rm.check_signal(_signal())
        status = rm.status()
        assert status["stats"]["blocked"] == 2
        assert status["stats"]["blocks_by_layer"].get("cvar_gate", 0) == 2

    def test_cvar_gate_minimum_quantity_one(self):
        """Scaled quantity never drops below 1."""
        from sibyl.risk.risk_manager import RiskManager, RiskManagerConfig

        config = RiskManagerConfig(
            enforce_feature_health=False,
            enforce_cvar_gate=True,
        )

        cvar_config = TailRiskConfig(
            elevated_cvar_cents=100,
            extreme_cvar_cents=999_999,
            equity_cents=100_000,
        )
        gate = CVaRGate(config=cvar_config)
        gate.update(make_extreme_loss_returns(n=200))

        rm = RiskManager(
            bankroll_cents=100_000,
            config=config,
            cvar_gate=gate,
        )

        # quantity=1, scale=0.5 -> max(1, int(0.5)) = max(1, 0) = 1
        result = rm.check_signal(_signal(quantity=1))
        assert result.approved
        assert result.signal.quantity >= 1


# ============================================================
# DrawdownMonitor daily_returns property
# ============================================================


class TestDrawdownMonitorDailyReturns:
    """Verify new daily_returns property on DrawdownMonitor."""

    def test_daily_returns_property_empty_initially(self):
        from sibyl.risk.drawdown_monitor import DrawdownMonitor

        monitor = DrawdownMonitor(initial_equity_cents=100_000)
        returns = monitor.daily_returns
        assert isinstance(returns, list)
        assert len(returns) == 0

    def test_daily_returns_property_after_recording(self):
        from datetime import UTC, datetime, timedelta

        from sibyl.risk.drawdown_monitor import DrawdownMonitor

        monitor = DrawdownMonitor(initial_equity_cents=100_000)
        # Record equity changes across multiple days.
        # Note: the constructor records _last_day as today, so the first
        # record_equity at a different date also triggers a daily return.
        base = datetime(2025, 1, 1, tzinfo=UTC)
        monitor.record_equity(100_000, timestamp=base)
        monitor.record_equity(99_000, timestamp=base + timedelta(days=1))
        monitor.record_equity(101_000, timestamp=base + timedelta(days=2))

        returns = monitor.daily_returns
        assert isinstance(returns, list)
        assert len(returns) >= 2  # At least 2 day transitions
        # Last two returns are the meaningful ones
        # day1->day2: (99000-100000)/100000 = -0.01
        assert abs(returns[-2] - (-0.01)) < 0.001
        # day2->day3: (101000-99000)/99000 ~ 0.0202
        assert returns[-1] > 0

    def test_daily_returns_is_a_copy(self):
        """Property returns a copy, not the internal deque."""
        from sibyl.risk.drawdown_monitor import DrawdownMonitor

        monitor = DrawdownMonitor(initial_equity_cents=100_000)
        returns1 = monitor.daily_returns
        returns2 = monitor.daily_returns
        assert returns1 is not returns2  # Different list objects


# ============================================================
# Dynamic POT-EVT: EWMA weights
# ============================================================


class TestComputeWeights:
    """TailRiskEstimator._compute_weights static method."""

    def test_uniform_when_halflife_zero(self):
        """halflife=0 -> all weights equal = 1/n."""
        w = TailRiskEstimator._compute_weights(5, halflife=0.0)
        np.testing.assert_allclose(w, np.ones(5) / 5)

    def test_uniform_when_halflife_negative(self):
        """halflife<0 -> all weights equal = 1/n."""
        w = TailRiskEstimator._compute_weights(4, halflife=-10.0)
        np.testing.assert_allclose(w, np.ones(4) / 4)

    def test_sum_to_one(self):
        """Weights always sum to 1.0 regardless of halflife."""
        for hl in [1.0, 10.0, 30.0, 100.0]:
            w = TailRiskEstimator._compute_weights(50, halflife=hl)
            assert abs(w.sum() - 1.0) < 1e-12

    def test_most_recent_largest(self):
        """Last element (most recent) has largest weight."""
        w = TailRiskEstimator._compute_weights(10, halflife=5.0)
        # Without timestamps, index 0 is oldest, index 9 is newest
        assert w[-1] > w[0]
        # Weights should be monotonically increasing
        for i in range(len(w) - 1):
            assert w[i] <= w[i + 1]

    def test_decay_rate(self):
        """With halflife=30, weight at 30 days ago = 0.5 * weight at day 0."""
        n = 60
        halflife = 30.0
        w = TailRiskEstimator._compute_weights(n, halflife=halflife)
        # Most recent is index n-1, 30 days ago is index n-1-30
        recent = w[n - 1]
        aged_30 = w[n - 1 - 30]
        # aged_30 / recent should be ~0.5 (half-life definition)
        assert abs(aged_30 / recent - 0.5) < 1e-10

    def test_with_timestamps(self):
        """Explicit timestamps (non-uniform spacing) produce correct age-based weights."""
        # 3 observations: 60 days ago, 30 days ago, now
        now = 1_700_000_000.0
        ts = [now - 60 * 86400, now - 30 * 86400, now]
        w = TailRiskEstimator._compute_weights(3, halflife=30.0, timestamps=ts)
        # Most recent (index 2) should have the largest weight
        assert w[2] > w[1] > w[0]
        # w[1]/w[2] = exp(-ln(2)*30/30) = 0.5
        assert abs(w[1] / w[2] - 0.5) < 1e-10
        # w[0]/w[2] = exp(-ln(2)*60/30) = 0.25
        assert abs(w[0] / w[2] - 0.25) < 1e-10

    def test_single_observation(self):
        """n=1 -> weight = [1.0]."""
        w = TailRiskEstimator._compute_weights(1, halflife=30.0)
        np.testing.assert_allclose(w, [1.0])

    def test_timestamps_non_monotonic(self):
        """Out-of-order timestamps -> weights still computed correctly."""
        now = 1_700_000_000.0
        # Out of order: [now, 30d ago, 60d ago]
        ts = [now, now - 30 * 86400, now - 60 * 86400]
        w = TailRiskEstimator._compute_weights(3, halflife=30.0, timestamps=ts)
        # Index 0 is most recent (age=0), should have largest weight
        assert w[0] > w[1] > w[2]
        assert abs(w.sum() - 1.0) < 1e-12


# ============================================================
# Dynamic POT-EVT: Weighted fitting
# ============================================================


class TestFitWeighted:
    """TailRiskEstimator.fit_weighted with EWMA weights."""

    def test_recent_bias(self):
        """Calm period then volatile period: fit_weighted CVaR > fit() CVaR."""
        rng = np.random.default_rng(42)
        # 80 very calm returns then 40 highly volatile returns (recent)
        calm = rng.normal(loc=-0.002, scale=0.002, size=80).tolist()
        volatile = rng.normal(loc=-0.04, scale=0.06, size=40).tolist()
        returns = calm + volatile

        config = TailRiskConfig(
            min_observations=10,
            threshold_quantile=0.70,
            ewma_halflife_days=10.0,  # Short halflife: strong recency bias
        )

        est_weighted = TailRiskEstimator(config)
        est_weighted.fit_weighted(returns)

        est_uniform = TailRiskEstimator(config)
        est_uniform.fit(returns)

        assert est_weighted.fitted and est_uniform.fitted
        # Weighted CVaR should be higher because it emphasizes recent volatile data
        assert est_weighted.cvar(0.95) > est_uniform.cvar(0.95)

    def test_old_bias(self):
        """Volatile then calm: fit_weighted CVaR < fit() CVaR."""
        rng = np.random.default_rng(42)
        # 40 volatile returns (old) then 60 calm returns (recent)
        volatile = rng.normal(loc=-0.02, scale=0.03, size=40).tolist()
        calm = rng.normal(loc=-0.005, scale=0.005, size=60).tolist()
        returns = volatile + calm

        config = TailRiskConfig(
            min_observations=10,
            threshold_quantile=0.80,
            ewma_halflife_days=15.0,
        )

        est_weighted = TailRiskEstimator(config)
        est_weighted.fit_weighted(returns)

        est_uniform = TailRiskEstimator(config)
        est_uniform.fit(returns)

        assert est_weighted.fitted and est_uniform.fitted
        # Weighted CVaR should be lower because it de-emphasizes old volatile data
        assert est_weighted.cvar(0.95) < est_uniform.cvar(0.95)

    def test_equals_fit_when_uniform(self):
        """halflife=0 -> fit_weighted produces same result as fit()."""
        returns = make_fat_tailed_returns(n=200)
        config = TailRiskConfig(
            min_observations=10,
            threshold_quantile=0.80,
            ewma_halflife_days=0.0,  # Uniform weights
        )

        est_weighted = TailRiskEstimator(config)
        est_weighted.fit_weighted(returns)

        est_uniform = TailRiskEstimator(config)
        est_uniform.fit(returns)

        if est_weighted.fitted and est_uniform.fitted:
            # With uniform weights, the weighted quantile and sorted quantile
            # should select the same threshold, giving same exceedances and GPD fit
            assert abs(est_weighted._u - est_uniform._u) < 1e-6
            assert abs(est_weighted.cvar(0.95) - est_uniform.cvar(0.95)) < 1e-6

    def test_insufficient_data(self):
        """< min_observations losses -> stays unfitted."""
        config = TailRiskConfig(
            min_observations=30,
            ewma_halflife_days=15.0,
        )
        est = TailRiskEstimator(config)
        est.fit_weighted([-0.01, -0.02, -0.03])
        assert est.fitted is False

    def test_with_timestamps(self):
        """fit_weighted accepts and uses explicit timestamps."""
        rng = np.random.default_rng(42)
        n = 100
        returns = rng.normal(loc=-0.01, scale=0.02, size=n).tolist()
        now = 1_700_000_000.0
        timestamps = [now - (n - 1 - i) * 86400 for i in range(n)]

        config = TailRiskConfig(
            min_observations=10,
            threshold_quantile=0.80,
            ewma_halflife_days=30.0,
        )
        est = TailRiskEstimator(config)
        est.fit_weighted(returns, timestamps=timestamps)
        assert est.fitted is True
        assert est.cvar(0.95) > 0


# ============================================================
# Dynamic POT-EVT: Refit interval
# ============================================================


class TestRefitInterval:
    """CVaRGate refit gating."""

    def test_refit_interval_skips_intermediate(self):
        """update() called 10 times with interval=10: refits only on call 10."""
        config = TailRiskConfig(
            refit_interval_trades=10,
            ewma_halflife_days=0.0,  # Uniform (use fit())
            min_refit_observations=10,
            min_observations=10,
            threshold_quantile=0.70,
        )
        gate = CVaRGate(config=config)
        returns = make_fat_tailed_returns(n=200)

        # First call: cold start, always attempts refit
        gate.update(returns)
        assert gate.estimator.fitted is True

        # Calls 2-9: estimator is fitted, skip refit
        for i in range(8):
            gate.update(returns)
        assert gate._trade_count == 9

        # Manually unfitting to verify call 10 refits
        gate._estimator._fitted = True
        gate._estimator._c = -999.0  # Sentinel value

        # Call 10: 10 % 10 == 0, should refit
        gate.update(returns)
        assert gate._trade_count == 10
        assert gate.estimator._c != -999.0  # Value changed by refit

    def test_refit_interval_one(self):
        """interval=1 -> refits every single call."""
        config = TailRiskConfig(
            refit_interval_trades=1,
            ewma_halflife_days=0.0,
            min_refit_observations=10,
            min_observations=10,
            threshold_quantile=0.70,
        )
        gate = CVaRGate(config=config)
        returns = make_fat_tailed_returns(n=200)

        for _ in range(5):
            gate.update(returns)
        assert gate._trade_count == 5
        assert gate.estimator.fitted is True

    def test_counter_increments(self):
        """_trade_count increases by 1 per update() call."""
        config = TailRiskConfig(
            refit_interval_trades=100,
            ewma_halflife_days=0.0,
        )
        gate = CVaRGate(config=config)
        assert gate._trade_count == 0
        gate.update([-0.01] * 5)  # Not enough to fit, but counter still increments
        assert gate._trade_count == 1
        gate.update([-0.01] * 5)
        assert gate._trade_count == 2
        gate.update([-0.01] * 5)
        assert gate._trade_count == 3

    def test_refit_skipped_below_min_observations(self):
        """Even at refit interval, skip if len(returns) < min_refit_observations."""
        config = TailRiskConfig(
            refit_interval_trades=1,
            ewma_halflife_days=0.0,
            min_refit_observations=50,
            min_observations=10,
        )
        gate = CVaRGate(config=config)
        # Only 5 returns -- below min_refit_observations (50)
        gate.update([-0.01, -0.02, -0.03, -0.04, -0.05])
        assert gate.estimator.fitted is False

    def test_cold_start_always_refits(self):
        """First update() call always attempts refit regardless of interval."""
        config = TailRiskConfig(
            refit_interval_trades=1000,  # Very high interval
            ewma_halflife_days=0.0,
            min_refit_observations=10,
            min_observations=10,
            threshold_quantile=0.70,
        )
        gate = CVaRGate(config=config)
        returns = make_fat_tailed_returns(n=200)
        gate.update(returns)
        # Despite interval=1000, first call refits because estimator was unfitted
        assert gate.estimator.fitted is True


# ============================================================
# Dynamic POT-EVT: Dynamic adaptation
# ============================================================


class TestDynamicAdaptation:
    """CVaR adapts to regime changes with EWMA weighting."""

    def test_adapts_to_volatile_regime(self):
        """Feed 60 calm returns, then 30 volatile returns: CVaR after 2nd refit > 1st."""
        rng = np.random.default_rng(42)
        calm = rng.normal(loc=-0.005, scale=0.005, size=60).tolist()
        volatile = rng.normal(loc=-0.02, scale=0.03, size=30).tolist()

        config = TailRiskConfig(
            refit_interval_trades=1,
            ewma_halflife_days=15.0,
            min_refit_observations=10,
            min_observations=10,
            threshold_quantile=0.80,
            window_days=100,
        )
        gate = CVaRGate(config=config)

        # First fit: calm period only
        gate.update(calm)
        assert gate.estimator.fitted is True
        cvar_calm = gate.estimator.cvar(0.95)

        # Second fit: calm + volatile (recent is volatile)
        gate.update(calm + volatile)
        assert gate.estimator.fitted is True
        cvar_vol = gate.estimator.cvar(0.95)

        assert cvar_vol > cvar_calm

    def test_adapts_to_calm_regime(self):
        """Feed 60 volatile returns, then 30 calm returns: CVaR decreases after refit."""
        rng = np.random.default_rng(42)
        volatile = rng.normal(loc=-0.02, scale=0.03, size=60).tolist()
        calm = rng.normal(loc=-0.005, scale=0.005, size=30).tolist()

        config = TailRiskConfig(
            refit_interval_trades=1,
            ewma_halflife_days=15.0,
            min_refit_observations=10,
            min_observations=10,
            threshold_quantile=0.80,
            window_days=100,
        )
        gate = CVaRGate(config=config)

        # First fit: volatile only
        gate.update(volatile)
        assert gate.estimator.fitted is True
        cvar_vol = gate.estimator.cvar(0.95)

        # Second fit: volatile + calm (recent is calm)
        gate.update(volatile + calm)
        assert gate.estimator.fitted is True
        cvar_calm = gate.estimator.cvar(0.95)

        assert cvar_calm < cvar_vol

    def test_gate_check_uses_latest_fit(self):
        """After dynamic refit with higher vol, gate scales signal more aggressively."""
        rng = np.random.default_rng(42)
        volatile = rng.normal(loc=-0.02, scale=0.04, size=100).tolist()
        # Inject extreme losses to trigger elevated/extreme thresholds
        for i in range(0, 100, 10):
            volatile[i] = -0.15

        config = TailRiskConfig(
            refit_interval_trades=1,
            ewma_halflife_days=15.0,
            min_refit_observations=10,
            min_observations=10,
            threshold_quantile=0.80,
            elevated_cvar_cents=100,
            extreme_cvar_cents=999_999,
            equity_cents=100_000,
            window_days=200,
        )
        gate = CVaRGate(config=config)
        gate.update(volatile)
        result = gate.check(_signal())
        # With extreme losses, CVaR should exceed 100 cents → elevated scaling
        assert result.is_elevated is True
        assert result.scale == 0.5


# ============================================================
# Dynamic POT-EVT: Edge cases
# ============================================================


class TestDynamicEdgeCases:
    """Edge cases for dynamic POT-EVT."""

    def test_all_zero_returns(self):
        """All returns = 0 -> no losses -> stays unfitted."""
        config = TailRiskConfig(
            refit_interval_trades=1,
            ewma_halflife_days=15.0,
            min_observations=5,
        )
        est = TailRiskEstimator(config)
        est.fit_weighted([0.0] * 50)
        assert est.fitted is False

    def test_single_extreme_loss(self):
        """One -50% return among 49 zeros -> CVaR reflects the extreme."""
        config = TailRiskConfig(
            min_observations=1,
            threshold_quantile=0.50,
            ewma_halflife_days=15.0,
        )
        est = TailRiskEstimator(config)
        returns = [0.0] * 49 + [-0.50]  # One extreme loss at end
        # With only 1 negative return, this won't have enough exceedances
        # Need more negative returns for GPD fit
        returns = [-0.01] * 30 + [-0.50]
        est.fit_weighted(returns)
        if est.fitted:
            cvar = est.cvar(0.95)
            assert cvar > 0  # Should reflect the extreme loss

    def test_config_new_defaults(self):
        """New config fields have correct defaults."""
        config = TailRiskConfig()
        assert config.refit_interval_trades == 50
        assert config.ewma_halflife_days == 30.0
        assert config.min_refit_observations == 30

    def test_config_validation_refit_interval(self):
        """refit_interval_trades must be >= 1."""
        with pytest.raises(ValueError, match="refit_interval_trades"):
            TailRiskConfig(refit_interval_trades=0)

    def test_config_validation_min_refit_obs(self):
        """min_refit_observations must be >= 1."""
        with pytest.raises(ValueError, match="min_refit_observations"):
            TailRiskConfig(min_refit_observations=0)

    def test_gate_update_stores_timestamps(self):
        """CVaRGate.update() stores timestamps for reuse."""
        config = TailRiskConfig(refit_interval_trades=1, ewma_halflife_days=15.0)
        gate = CVaRGate(config=config)
        ts = [1_700_000_000.0 + i * 86400 for i in range(5)]
        gate.update([-0.01] * 5, timestamps=ts)
        assert gate._timestamps == ts

    def test_gate_update_without_timestamps(self):
        """CVaRGate.update() works without timestamps (None -> no crash)."""
        config = TailRiskConfig(
            refit_interval_trades=1,
            ewma_halflife_days=15.0,
            min_refit_observations=10,
            min_observations=10,
            threshold_quantile=0.70,
        )
        gate = CVaRGate(config=config)
        gate.update(make_fat_tailed_returns(n=200))
        assert gate.estimator.fitted is True


class TestCVaRGateAdaptiveWindow:
    """Integration: CVaRGate + AdaptiveWindowSelector."""

    def test_selector_none_uses_fixed_window(self):
        """Without window_selector, gate uses config.window_days."""
        config = TailRiskConfig(
            window_days=200,
            refit_interval_trades=1,
            min_observations=10,
            min_refit_observations=10,
            threshold_quantile=0.70,
        )
        gate = CVaRGate(config=config, window_selector=None)
        returns = make_fat_tailed_returns(n=300)
        gate.update(returns)
        # Should work exactly as before
        assert gate.estimator.fitted is True

    def test_selector_bear_contracts_window(self):
        """Bear regime → smaller window via AdaptiveWindowSelector."""
        from sibyl.risk.adaptive_window import AdaptiveWindowConfig, AdaptiveWindowSelector

        aw_cfg = AdaptiveWindowConfig(base_window=60, transition_regime_mult=0.5)
        selector = AdaptiveWindowSelector(aw_cfg)
        config = TailRiskConfig(
            window_days=60,
            refit_interval_trades=1,
            min_observations=5,
            threshold_quantile=0.70,
        )
        gate = CVaRGate(config=config, window_selector=selector)
        returns = make_fat_tailed_returns(n=300)
        gate.update(returns, regime="bear")
        assert gate.estimator.fitted is True

    def test_selector_bull_expands_window(self):
        """Bull regime → larger window."""
        from sibyl.risk.adaptive_window import AdaptiveWindowSelector

        selector = AdaptiveWindowSelector()
        config = TailRiskConfig(
            window_days=60,
            refit_interval_trades=1,
            min_observations=5,
            threshold_quantile=0.70,
        )
        gate = CVaRGate(config=config, window_selector=selector)
        returns = make_fat_tailed_returns(n=300)
        gate.update(returns, regime="bull")
        assert gate.estimator.fitted is True

    def test_regime_and_vol_combined(self):
        """Both regime + vol_percentile passed through to selector."""
        from sibyl.risk.adaptive_window import AdaptiveWindowConfig, AdaptiveWindowSelector

        # Use wide config so even contracted window is big enough to fit
        aw_cfg = AdaptiveWindowConfig(
            base_window=100,
            min_window=30,
            max_window=200,
            transition_regime_mult=0.5,
            vol_high_mult=0.8,
        )
        selector = AdaptiveWindowSelector(aw_cfg)
        config = TailRiskConfig(
            window_days=100,
            refit_interval_trades=1,
            min_observations=10,
            min_refit_observations=10,
            threshold_quantile=0.70,
        )
        gate = CVaRGate(config=config, window_selector=selector)
        returns = make_fat_tailed_returns(n=300)
        gate.update(returns, regime="bear", vol_percentile=0.90)
        # bear(0.5) * high_vol(0.8) = 0.4 → 100*0.4=40 > min_refit_obs=10
        assert gate.estimator.fitted is True


# ============================================================
# CVaRGate.update_equity — D8
# ============================================================


class TestCVaRGateUpdateEquity:
    """update_equity() makes cents thresholds track the live bankroll."""

    def test_default_equity_seeded_from_config(self):
        """Without calling update_equity, _equity_cents == config.equity_cents."""
        gate = CVaRGate(TailRiskConfig(equity_cents=250_000))
        assert gate._equity_cents == 250_000

    def test_update_equity_rejects_zero(self, caplog):
        import logging

        gate = CVaRGate(TailRiskConfig(equity_cents=100_000))
        with caplog.at_level(logging.WARNING, logger="sibyl.risk.tail_risk"):
            gate.update_equity(0)
        assert gate._equity_cents == 100_000  # unchanged
        assert any("non-positive" in r.message for r in caplog.records)

    def test_update_equity_rejects_negative(self):
        gate = CVaRGate(TailRiskConfig(equity_cents=100_000))
        gate.update_equity(-500)
        assert gate._equity_cents == 100_000  # unchanged

    def test_update_equity_sets_value(self):
        gate = CVaRGate(TailRiskConfig(equity_cents=100_000))
        gate.update_equity(500_000)
        assert gate._equity_cents == 500_000

    def test_equity_increase_moves_cvar_cents_proportionally(self):
        """cvar_cents = round(cvar_fraction * equity), so doubling the live
        equity (via update_equity) doubles the reported cvar_cents at check()."""
        config = TailRiskConfig(
            elevated_cvar_cents=999_999,  # keep both thresholds out of the way
            extreme_cvar_cents=9_999_999,
            equity_cents=100_000,
        )
        gate = CVaRGate(config=config)
        gate.update(make_extreme_loss_returns(n=200))
        small = gate.check(_signal()).cvar_cents
        assert small is not None and small > 0
        gate.update_equity(1_000_000)  # 10x
        large = gate.check(_signal()).cvar_cents
        # Same fitted fraction, 10x equity → ~10x cents (allow rounding slack).
        assert large > small * 5

    def test_equity_increase_crosses_extreme_threshold(self):
        """The core D8 fix: a bankroll that grows past the point where the same
        tail fraction exceeds extreme_cvar_cents must flip the gate to blocked."""
        config = TailRiskConfig(
            elevated_cvar_cents=9_999_999,  # below extreme (config requires <)
            extreme_cvar_cents=10_000_000,  # block only when cvar_cents crosses this
            equity_cents=100_000,
        )
        gate = CVaRGate(config=config)
        gate.update(make_extreme_loss_returns(n=200))
        at_small = gate.check(_signal())
        assert at_small.approved is True  # small bankroll → below extreme threshold
        # Grow equity so the SAME tail fraction now exceeds extreme_cvar_cents.
        gate.update_equity(500_000_000)
        at_large = gate.check(_signal())
        assert at_large.approved is False
        assert at_large.is_extreme is True

    def test_risk_manager_propagates_equity_to_gate(self):
        """RiskManager.update_equity forwards the new equity to its CVaR gate."""
        from unittest.mock import MagicMock

        from sibyl.risk.risk_manager import RiskManager

        gate = CVaRGate(TailRiskConfig(equity_cents=100_000))
        rm = MagicMock(spec=RiskManager)
        # Exercise the real method against a real gate + mocked kill switch.
        rm._cvar_gate = gate
        rm._lock = __import__("threading").Lock()
        rm._kill_switch = MagicMock()
        rm._kill_switch.update_equity.return_value = None
        RiskManager.update_equity(rm, 750_000)
        assert gate._equity_cents == 750_000


# ============================================================
# POT quantile survival (issue #2302) — asserted against the DEFINITION
# ============================================================

# Second oracle for the survival tests. tail_risk.py itself hard-imports scipy,
# so a missing scipy already fails at the `sibyl.risk.tail_risk` import above;
# this declares the dependency at module level (skip, not error) rather than
# importing inside a test body.
genpareto = pytest.importorskip("scipy.stats").genpareto

# Count pairs with k/n > 0.05, so a 95% quantile sits inside the POT model. The
# first three divide evenly (n // k == n / k), so a floor-division mutation
# survives them; the last three do not divide and are what kills it.
_IN_MODEL_PAIRS = [(100, 10), (200, 25), (60, 3), (1000, 73), (101, 10), (333, 40)]


def _pot_estimator(
    shape: float,
    *,
    scale: float = 0.01,
    threshold: float = 0.02,
    n_total: int = 100,
    n_exceed: int = 10,
) -> TailRiskEstimator:
    """An estimator with fitted GPD parameters set directly (no data fit), so the
    quantile algebra is tested in isolation from threshold selection and MLE.
    This is also the only way to build the impossible states the refusal tests
    need — no fit path produces them."""
    est = TailRiskEstimator()
    est._fitted = True
    est._c = shape
    est._sigma = scale
    est._u = threshold
    est._n_total = n_total
    est._n_exceed = n_exceed
    return est


def _gpd_conditional_survival(x: float, *, shape: float, scale: float, threshold: float) -> float:
    """P(X > x | X > u) straight from the GPD definition, not from tail_risk.py."""
    z = x - threshold
    if abs(shape) < 1e-10:
        return math.exp(-z / scale)
    return (1.0 + shape * z / scale) ** (-1.0 / shape)


class TestPOTQuantileSurvival:
    """Port of the OCaml `POT quantile survival` invariant (#2209).

    Peaks-over-threshold gives the UNCONDITIONAL survival P(X > x) = (k/n) *
    P(X > x | X > u). A VaR at `confidence` is the x where that equals
    1 - confidence. The survival tests recompute that probability at the VaR
    the code returns and compare it to the definition, through two oracles (the
    GPD survival written from its definition, and scipy's). The closed-form
    test deliberately DOES restate the quantile formula, as a transcription of
    the R worker's. From 2026-04-09 (75693000e) to #2302 the code used k/n where
    n/k belongs; the survival, threshold-identity, reference-point and
    closed-form tests all reject that form. The refusal and below-threshold
    tests never reach the division — they pin what the fix ships alongside the
    algebra.
    """

    # 0.005 sits between the code's 1e-10 "shape ~ 0" cut and any looser one a
    # mutation might install: at 1e-2 it would take the exponential branch and
    # miss the survival target by ~6e-5, far outside the 1e-7 tolerance.
    SHAPES = (0.0, 0.005, 0.2, -0.2)

    @pytest.mark.parametrize("shape", SHAPES)
    @pytest.mark.parametrize(("n_total", "n_exceed"), _IN_MODEL_PAIRS)
    def test_unconditional_survival_at_var_equals_one_minus_confidence(
        self, shape: float, n_total: int, n_exceed: int
    ):
        est = _pot_estimator(shape, n_total=n_total, n_exceed=n_exceed)
        var = est.var(0.95)
        k_over_n = n_exceed / n_total
        cond = _gpd_conditional_survival(var, shape=shape, scale=0.01, threshold=0.02)
        assert k_over_n * cond == pytest.approx(0.05, abs=1e-7)
        # Second, independent oracle: scipy's GPD survival function.
        assert k_over_n * genpareto.sf(var - 0.02, c=shape, scale=0.01) == pytest.approx(
            0.05, abs=1e-7
        )

    @pytest.mark.parametrize("shape", SHAPES)
    @pytest.mark.parametrize(
        ("n_total", "n_exceed"), [(100, 10), (200, 25), (60, 3), (1000, 37), (101, 10)]
    )
    def test_var_at_observed_exceedance_frequency_is_the_threshold(
        self, shape: float, n_total: int, n_exceed: int
    ):
        """At confidence = 1 - k/n the quantile IS the threshold u. This identity
        needs no reference implementation and fails on the inverted form alone.
        (1000, 37) and (101, 10) do not divide evenly: with `//` the product
        (n // k) * (k / n) lands at 0.999 / 0.990 instead of 1 and the VaR
        moves 1e-5 / 1e-4 above u."""
        est = _pot_estimator(shape, n_total=n_total, n_exceed=n_exceed)
        assert est.var(1.0 - n_exceed / n_total) == pytest.approx(0.02, abs=1e-12)

    def test_issue_2302_reference_point(self):
        """n=100, k=10, conf=0.95, xi=0, sigma=0.01, u=0.02: the inverted form
        returned 0.072983174 (a 2.7x overstatement); the definition gives
        u + sigma*ln(2) = 0.026931472."""
        est = _pot_estimator(0.0)
        var = est.var(0.95)
        assert var == pytest.approx(0.02 + 0.01 * math.log(2.0), abs=1e-9)
        assert var == pytest.approx(0.026931472, abs=1e-9)
        assert abs(var - 0.072983174) > 1e-3

    @pytest.mark.parametrize(("n_total", "n_exceed"), [(600, 60), (1000, 73), (101, 10)])
    def test_matches_the_gpd_quantile_closed_form(self, n_total: int, n_exceed: int):
        """Hand transcription of the GPD quantile in both branches. It is the same
        closed form the R worker uses — `ratio <- (n / n_exc) * (1 - q)` at
        src/sibyl/domains/_shared/r_worker.R:80, inside handle_fit_evt (:59) —
        verified by READING that file against origin/main on 2026-09-21. This
        test does not execute R; the R<->Python round-trip is not asserted here.
        Python discards R's `var` and recomputes, so the two must not disagree."""
        for shape in self.SHAPES:
            est = _pot_estimator(shape, n_total=n_total, n_exceed=n_exceed)
            ratio = (n_total / n_exceed) * (1 - 0.95)
            if abs(shape) < 1e-6:
                r_var = 0.02 + 0.01 * (-math.log(ratio))
            else:
                r_var = 0.02 + (0.01 / shape) * (ratio ** (-shape) - 1.0)
            assert est.var(0.95) == pytest.approx(r_var, abs=1e-12)

    @pytest.mark.parametrize("shape", SHAPES)
    def test_below_threshold_confidence_returns_the_threshold(self, shape: float):
        """confidence < 1 - k/n asks for a quantile below u, which the POT model
        never saw. Unclamped, the corrected algebra extrapolated there anyway:
        at k/n = 0.10, xi = 0, u = 0.02, sigma = 0.01 it gave 0.015945 at 0.85,
        0.013069 at 0.80, and 0.0 at 0.01 through max(0.0, raw) — a fabricated
        sub-threshold VaR, and at the low end the same fail-open zero the count
        guard exists to refuse. The threshold is the bound the model can stand
        behind, and CVaR at it is the mean excess E[X | X > u]."""
        est = _pot_estimator(shape)  # k/n = 0.10 -> boundary at confidence 0.90
        u = 0.02
        # The boundary: at 1 - k/n the quantile IS u, and just above it the
        # formula takes over, monotone in confidence.
        assert est.var(0.90) == pytest.approx(u, abs=1e-12)
        assert est.var(0.9001) > u
        for conf in (0.8999, 0.85, 0.80, 0.50, 0.01):
            assert est.var(conf) == u
        assert est.cvar(0.85) == pytest.approx(u + 0.01 / (1.0 - shape), rel=1e-12)

    def test_fit_weighted_after_a_volatility_spike_lands_below_threshold(self):
        """Not a fixture curiosity. Under DEFAULT config (ewma_halflife_days=30,
        so CVaRGate.update() takes fit_weighted) a calm history followed by a
        volatile month puts the EWMA-weighted threshold high in the UNWEIGHTED
        counts, so k/n < 1 - confidence. Measured 2026-09-21 over 200 seeds of
        this construction: 200 hit the regime; seed 146 gave k=4, n=119,
        u=0.072286 and, unclamped, var(0.95)=0.023571 — a 95% VaR one third of
        the threshold, in exactly the regime the gate exists to tighten."""
        rng = np.random.default_rng(146)
        calm = rng.normal(loc=-0.002, scale=0.003, size=120).tolist()
        volatile = rng.normal(loc=-0.03, scale=0.05, size=20).tolist()
        est = TailRiskEstimator(TailRiskConfig())
        est.fit_weighted(calm + volatile)
        assert est.fitted
        assert est._n_exceed / est._n_total < 0.05  # the regime is real, not staged
        assert est.var(0.95) == est._u

    @pytest.mark.parametrize(
        "shape", [float("nan"), float("inf"), float("-inf")], ids=["nan", "inf", "-inf"]
    )
    def test_a_non_finite_shape_refuses_and_never_returns_zero(self, shape: float):
        """The shape needed a finiteness conjunct too, and NaN was the worst case.

        A NaN shape passes both existing shape branches — `abs(xi) < 1e-10` is
        False and the `xi >= 1.0` infinite-mean check is False — so it reached
        the inversion, where `max(0.0, nan)` returns **0.0** in CPython (the
        comparison is false, so max keeps its first argument). That is `var()`
        itself emitting the fail-open "no tail risk" this whole change exists to
        eliminate: 0.0 through cvar() -> cvar_cents() -> CVaRGate.check()
        approves everything. Measured 2026-09-21, after a reviewer pointed at
        the missing conjunct.

        The two infinities are less severe but equally unwanted: -inf reaches
        the inversion, and +inf is swallowed by the `xi >= 1.0` infinite-mean
        ValueError, which is the wrong label for corrupt state.
        """
        est = _pot_estimator(shape, scale=0.01, n_total=100, n_exceed=10)
        with pytest.raises(TailFitInvariantError, match="POT fit invariant violated") as exc:
            est.var(0.95)
        # The message must NAME the shape: here the shape is the only culprit,
        # so a message listing k, n and scale reads as a refusal with no reason.
        # `match=` above sees only the prefix and cannot check the tail, which
        # is why this is a separate assertion rather than a wider `match=`.
        assert f"shape={shape!r}" in str(exc.value)

    def test_a_nan_shape_would_otherwise_return_the_fail_open_zero(self):
        """The control that shows WHY the shape conjunct matters, not just that
        it fires: `max(0.0, nan)` is the fail-open value, and it is 0.0.

        Asserted on IEEE/CPython semantics directly rather than on the module,
        because once the guard is in place the module can no longer reach the
        expression. If this ever becomes nan, the guard is belt-and-braces; as
        long as it is 0.0, the guard is load-bearing.
        """
        assert max(0.0, float("nan")) == 0.0, "the fail-open path is no longer 0.0"
        assert math.isnan(max(float("nan"), 0.0)), "max is argument-order dependent on NaN"

    @pytest.mark.parametrize("shape", [0.2, -0.3, 0.0], ids=["xi>0", "xi<0", "xi~0"])
    def test_at_the_threshold_exactly_both_branches_agree(self, shape: float):
        """tail_prob == 1.0 EXACTLY: the early return and the inversion coincide.

        k=1, n=2, confidence=0.5 makes `n / k * (1 - confidence)` exactly 1.0 in
        IEEE (no rounding), which is the one input that can tell `tail_prob > 1.0`
        from `>= 1.0`. It cannot: at 1.0 the GPD inversion gives
        `u + (sigma/xi)*(1.0**(-xi) - 1) == u` and the exponential branch gives
        `u - sigma*ln(1.0) == u`, both bit-exactly, for every shape.

        So `> 1.0` -> `>= 1.0` is a SURVIVING mutation, and it is meant to: it is
        an equivalence, not a gap. Recorded here because a reviewer proposed
        `>=` as a boundary FIX, and the next reader deserves to know the two
        forms were measured equal rather than assumed so. What this test does
        pin is the VALUE at the boundary — if the inversion or the
        `max(0.0, raw)` clamp below it ever made the branches diverge (a
        negative threshold would), this goes red.
        """
        est = _pot_estimator(shape, scale=0.01, threshold=0.02, n_total=2, n_exceed=1)
        assert 2 / 1 * (1.0 - 0.5) == 1.0, "the boundary input is no longer exact"
        assert est.var(0.5) == est._u

    @pytest.mark.parametrize(
        ("n_total", "n_exceed", "scale"),
        [
            (100, 0, 0.01),
            (0, 10, 0.01),
            (0, 0, 0.01),
            (10, 100, 0.01),
            (100, 10, 0.0),
            (100, 10, -0.01),
            # NaN is the case a NEGATIVE-form guard cannot see: `nan <= 0.0` is
            # False, so `sigma <= 0.0` would admit a NaN scale and the guard whose
            # whole purpose is catching impossible state would pass it. The
            # positive form `not (sigma > 0.0)` refuses it. The counts are
            # NaN-safe for the same IEEE reason, by accident of the chained
            # comparison (`1 <= nan <= n` is False, so `not False` raises) —
            # pinned here so the accident becomes a contract.
            (100, 10, float("nan")),
            (100, float("nan"), 0.01),
            (float("nan"), 10, 0.01),
            # +inf is the case POSITIVITY alone cannot see, and it is strictly
            # worse than NaN: `inf > 0.0` is True, var() returns +inf, and
            # `round(inf)` raises OverflowError — which is neither a ValueError
            # nor a RuntimeError, so it matches NO clause in CVaRGate.check's
            # ladder and the gate raises instead of answering. Finiteness, not
            # positivity, is the requirement.
            (100, 10, float("inf")),
        ],
        ids=[
            "k=0",
            "n=0",
            "k=n=0",
            "k>n",
            "sigma=0",
            "sigma<0",
            "sigma=nan",
            "k=nan",
            "n=nan",
            "sigma=inf",
        ],
    )
    def test_impossible_fit_parameters_refuse(self, n_total: int, n_exceed: int, scale: float):
        """No fit path produces these, so a fitted estimator carrying them is
        corrupt, and a risk quantity must not be fabricated from corrupt state.
        An earlier revision of this fix returned 0.0 here, which cvar_cents()
        turned into "0 cents of tail risk" and the gate approved; the OCaml
        twin's `var_gpd` still does — `if n_exceed = 0 || n_total = 0 then 0.0`
        in ocaml/lib/risk/cvar_gate.ml, quoted from origin/main on 2026-09-21,
        i.e. AFTER #2209 merged (it fixed the inverted ratio there, not this
        fail-open). Cited by expression, not line: the line first cited here
        (:119) had moved to 146 by the time #2209 landed. The refusal is a
        ValueError — the gate BLOCKS on it — and deliberately not the
        RuntimeError the gate treats as a cold start and passes through."""
        est = _pot_estimator(0.2, scale=scale, n_total=n_total, n_exceed=n_exceed)
        with pytest.raises(TailFitInvariantError, match="POT fit invariant violated"):
            est.var(0.95)
        with pytest.raises(TailFitInvariantError):
            est.cvar(0.95)
        assert issubclass(TailFitInvariantError, ValueError)
        assert not issubclass(TailFitInvariantError, RuntimeError)
        # summary() maps fit errors to NaN rather than to a number — and, because
        # TailFitInvariantError IS a ValueError, its pre-existing broad
        # `except ValueError` was the one place in the repo that swallowed this
        # fail-closed signal entirely. It now names it, so three NaNs beside
        # "fitted": True cannot be mistaken for "metrics temporarily unavailable".
        summary = est.summary()
        # All THREE metrics, not just var_95: pinning one left
        # `var95 = nan; cvar95 = cvar99 = 0.0` alive in the except body, which
        # would leak a fabricated zero for the two quantities the gate actually
        # reads. Named by a reviewer as a surviving mutation.
        assert math.isnan(summary["var_95"])
        assert math.isnan(summary["cvar_95"])
        assert math.isnan(summary["cvar_99"])
        assert "POT fit invariant violated" in summary["fit_invariant_violated"]


class TestCVaRGateRefusesCorruptFit:
    """The gate's response to TailFitInvariantError is a BLOCK with its own
    label — distinct from the cold start (unfitted -> approve) and from the
    infinite-mean block, whose reason string is unchanged."""

    def test_corrupt_fitted_estimator_blocks_with_its_own_reason(self):
        gate = CVaRGate(TailRiskConfig(equity_cents=100_000))
        gate._estimator = _pot_estimator(0.2, n_total=100, n_exceed=0)
        result = gate.check(_signal())
        assert result.approved is False
        assert result.scale == 0.0
        assert result.is_extreme is True
        assert result.reason.startswith("tail_fit_invalid: POT fit invariant violated")
        assert "shape >= 1" not in result.reason

    def test_block_reaches_the_risk_manager_as_a_cvar_gate_block(self):
        from sibyl.risk.risk_manager import RiskManager, RiskManagerConfig

        gate = CVaRGate(TailRiskConfig(equity_cents=100_000))
        gate._estimator = _pot_estimator(0.2, n_total=100, n_exceed=0)
        rm = RiskManager(
            bankroll_cents=100_000,
            config=RiskManagerConfig(enforce_feature_health=False, enforce_cvar_gate=True),
            cvar_gate=gate,
        )
        result = rm.check_signal(_signal(quantity=10))
        assert not result.approved
        assert result.layer == "cvar_gate"
        assert "tail_fit_invalid" in result.reason

    def test_unfitted_estimator_is_still_a_cold_start(self):
        # The refusal is a ValueError precisely so that it does not land here.
        gate = CVaRGate()
        assert gate.check(_signal()).reason == "cold_start"

    def test_an_infinite_mean_fit_keeps_its_own_reason_not_the_corrupt_one(self):
        """The reject case for the corrupt-state clause, which the accept cases
        above cannot supply.

        Every other test in this class raises TailFitInvariantError, and that IS
        a ValueError — so widening `except TailFitInvariantError` to
        `except ValueError` in CVaRGate.check leaves all of them green (the
        clause still catches, still blocks, still formats the same reason). The
        mutation is only visible from the OTHER side: a shape >= 1 fit, which is
        a plain ValueError and must keep the infinite-mean label. Without this
        case a legitimate heavy-tail fit could be relabelled corrupted state and
        nothing would fail. Run both `except` clauses' inputs or neither is
        pinned.
        """
        gate = CVaRGate(TailRiskConfig(equity_cents=100_000))
        gate._estimator = _pot_estimator(1.2, n_total=100, n_exceed=10)

        result = gate.check(_signal())

        assert result.approved is False
        assert result.scale == 0.0
        assert result.is_extreme is True
        assert result.reason == "infinite_mean_tail_risk (GPD shape >= 1.0)"
        assert "tail_fit_invalid" not in result.reason

    def test_a_healthy_fit_carries_no_invariant_key_in_its_summary(self):
        """The control for the new summary key: it must be ABSENT on a good fit,
        or `fit_invariant_violated` degenerates into a field that is always
        there and says nothing."""
        est = _pot_estimator(0.2, n_total=100, n_exceed=10)
        summary = est.summary()
        assert "fit_invariant_violated" not in summary
        assert not math.isnan(summary["var_95"])

    def test_an_infinite_mean_fit_is_nan_in_summary_but_not_labelled_corrupt(self):
        """summary()'s reject case, the mirror of the gate's.

        summary() has the same two-clause shape as CVaRGate.check, and the same
        gap: every other test here raises TailFitInvariantError, which IS a
        ValueError, so widening summary()'s `except TailFitInvariantError` to
        `except ValueError` stayed green. A shape >= 1 fit is the input that
        separates them — it must still degrade to NaN (the pre-existing broad
        clause) WITHOUT being labelled corrupted state, because an infinite
        mean is a legitimate heavy tail, not an impossible parameter set.
        """
        est = _pot_estimator(1.2, n_total=100, n_exceed=10)

        summary = est.summary()

        assert summary["fitted"] is True
        # ALL THREE metrics, as the TailFitInvariantError sibling pins them.
        # Measured, this is the only test whose assertions are sensitive to what
        # the broad `except (RuntimeError, ValueError)` clause writes — mutating
        # that clause's body fails here and nowhere else in the file. (That is
        # weaker than "the only test that reaches the clause": one that checked
        # only key presence would execute it and survive. Sensitivity is what
        # matters here.) So a metric left unasserted is a metric that clause may
        # fabricate: pinning cvar_95 alone left `cvar99 = 0.0` alive, and
        # pinning both still left `var95 = 0.0` — a fabricated zero VaR beside
        # `"fitted": True`.
        #
        # `var_95` being NaN here is an ARTIFACT, not a contract worth wanting:
        # for shape >= 1 the mean is infinite but the 95% quantile is perfectly
        # computable, and `var(0.95)` does compute it — the `except` simply
        # wraps all three assignments, so the CVaR raise clobbers a result
        # already in hand. Pinned anyway, because NaN fails CLOSED and the
        # alternative available to this test is leaving the fabricated zero
        # alive. Computing var95 outside the try is the real fix and is a
        # change to summary()'s contract, not to its coverage.
        assert math.isnan(summary["var_95"]), "the broad clause NaNs all three"
        assert math.isnan(summary["cvar_95"]), "shape >= 1 has no finite mean"
        assert math.isnan(summary["cvar_99"]), "shape >= 1 has no finite mean"
        assert "fit_invariant_violated" not in summary, (
            "an infinite-mean fit is not corrupted state"
        )
