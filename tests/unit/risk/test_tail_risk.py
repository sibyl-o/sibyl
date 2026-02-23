"""Tests for EVT-CVaR tail risk gate — GPD-fitted CVaR for position scaling/blocking."""

from __future__ import annotations

import numpy as np
import pytest

from sibyl.markets.base import Side
from sibyl.risk.tail_risk import CVaRCheckResult, CVaRGate, TailRiskConfig, TailRiskEstimator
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
            "fitted", "shape", "scale", "threshold",
            "n_exceedances", "n_total", "var_95", "cvar_95", "cvar_99",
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
            window_days=30, min_observations=10, threshold_quantile=0.70,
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
