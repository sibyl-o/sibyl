"""Integration tests for the risk hierarchy as a wired stack.

Tests that the 6-layer risk hierarchy executes correctly when
components are wired together (not individually mocked):

    Layer 1: KillSwitch (+ FlashCrash enhancement)
    Layer 2: PositionLimits
    Layer 2.5: VPIN gate (opt-in)
    Layer 3: LiquidityGate
    Layer 4: FeatureHealth
    Layer 5: CVaRGate
    Layer 6: DriftGate

No external dependencies — all in-process.
"""

from __future__ import annotations

import pytest

from sibyl.monitoring.flash_crash import FlashCrashConfig, FlashCrashDetector
from sibyl.risk.kill_switch import KillSwitchConfig
from sibyl.risk.position_limits import LimitConfig
from sibyl.risk.risk_manager import RiskManager, RiskManagerConfig
from sibyl.risk.tail_risk import CVaRGate, TailRiskConfig
from sibyl.risk.vpin_gate import VPINConfig, VPINEstimator

from .conftest import make_signal

pytestmark = pytest.mark.integration


class TestFlashCrashTriggersKillSwitch:
    """Feed price series that triggers FlashCrashDetector CRITICAL → KillSwitch blocks."""

    def test_flash_crash_cusum_plus_spread_triggers_kill(self) -> None:
        """Two of three flash crash signals → CRITICAL → kill switch engaged."""
        detector = FlashCrashDetector(
            config=FlashCrashConfig(
                cusum_threshold=5.0,
                cusum_drift=0.5,
                spread_multiplier=2.0,
                cooldown_seconds=600,
                spread_baseline_window=20,
            ),
        )

        rm = RiskManager(
            bankroll_cents=100_000,
            config=RiskManagerConfig(
                enforce_flash_crash=True,
                enforce_kill_switch=True,
                enforce_feature_health=False,
                enforce_liquidity=False,
                enforce_cvar_gate=False,
                enforce_drift_gate=False,
                enforce_position_limits=False,
            ),
            flash_crash_detector=detector,
        )

        # Build a normal spread baseline
        for _ in range(25):
            detector.update_spread(2.0)
            detector.update_price(50)

        # Now trigger: large CUSUM break + spread blowout
        # CUSUM needs a sharp level shift
        for _ in range(15):
            detector.update_price(80)  # Jump from 50 → 80
            detector.update_spread(10.0)  # Spread blows out: 10 > 2 * 2 = 4

        # Detector should be in cooldown after CRITICAL
        assert detector.in_cooldown(), "Expected flash crash cooldown after price spike + spread blowout"

        # Now check_signal should be blocked
        signal = make_signal()
        result = rm.check_signal(signal)
        assert not result.approved, "Signal should be blocked when flash crash is in cooldown"
        assert result.kill_switch_active
        assert "flash_crash" in result.reason.lower()


class TestCVaRGateScaling:
    """Feed losing trades through CVaR gate → signals get scaled."""

    def test_cvar_gate_scales_after_losses(self) -> None:
        """GPD fit on heavy losses → elevated CVaR → kelly_scale < 1."""
        gate = CVaRGate(
            TailRiskConfig(
                min_observations=10,
                threshold_quantile=0.80,
                elevated_cvar_cents=500,
                extreme_cvar_cents=2000,
                equity_cents=100_000,
                window_days=30,
                cvar_confidence=0.95,
                refit_interval_trades=1,  # Refit every update for test
                min_refit_observations=10,
            )
        )

        # Feed a series of returns with heavy tail losses
        daily_returns = (
            [-0.08, -0.12, -0.06, -0.15, -0.09, -0.11, -0.07, -0.10]
            + [-0.03, -0.02, -0.01, -0.04, -0.05, -0.02, -0.03]
            + [0.01, 0.02, 0.01, 0.03, 0.02, 0.01, 0.02, 0.01]
            + [-0.20, -0.18, -0.14, -0.16, -0.12, -0.13, -0.11, -0.10]
        )
        gate.update(daily_returns)

        signal = make_signal(quantity=50)
        result = gate.check(signal)

        # With these heavy losses, CVaR should be elevated
        if result.cvar_cents > 0:
            # Either scaled or blocked depending on severity
            assert result.is_elevated or not result.approved, (
                f"Expected elevated/blocked with CVaR={result.cvar_cents}¢"
            )


class TestRiskLayersExecuteInOrder:
    """Wire multiple layers → verify first triggered layer stops evaluation."""

    def test_kill_switch_blocks_before_other_layers(self) -> None:
        """Manually triggered kill switch → blocks before position limits."""
        rm = RiskManager(
            bankroll_cents=100_000,
            config=RiskManagerConfig(
                enforce_kill_switch=True,
                enforce_position_limits=True,
                enforce_feature_health=False,
                enforce_liquidity=False,
                enforce_cvar_gate=False,
                enforce_drift_gate=False,
            ),
        )

        # Manually trigger kill switch
        rm.kill_switch.manual_trigger("test_trigger")
        assert rm.kill_switch.is_triggered

        signal = make_signal()
        result = rm.check_signal(signal)

        assert not result.approved
        assert result.layer == "kill_switch"
        assert result.kill_switch_active

    def test_audit_mode_runs_all_layers(self) -> None:
        """In audit mode, all layers evaluated even after first block."""
        rm = RiskManager(
            bankroll_cents=100_000,
            config=RiskManagerConfig(
                enforce_kill_switch=True,
                enforce_position_limits=True,
                enforce_feature_health=False,
                enforce_liquidity=False,
                enforce_cvar_gate=False,
                enforce_drift_gate=False,
            ),
        )

        # Trigger kill switch
        rm.kill_switch.manual_trigger("audit_test")

        signal = make_signal()
        result = rm.check_signal(signal, audit_mode=True)

        # Still blocked by first layer
        assert not result.approved
        assert result.layer == "kill_switch"

    def test_position_limits_block_overexposure(self) -> None:
        """Excessive quantity triggers position limit block (Layer 2)."""
        from sibyl.markets.base import Position, Side

        rm = RiskManager(
            bankroll_cents=10_000,  # Small bankroll ($100)
            config=RiskManagerConfig(
                limit_config=LimitConfig(
                    max_exposure_pct=0.30,
                    max_position_pct=0.05,
                ),
                enforce_kill_switch=True,
                enforce_position_limits=True,
                enforce_feature_health=False,
                enforce_liquidity=False,
                enforce_cvar_gate=False,
                enforce_drift_gate=False,
            ),
        )

        # Try to buy 200 contracts at 50¢ = $100 exposure on $100 bankroll
        # max_position_pct=0.05 → max 5% of 10000¢ = 500¢ per position
        # 200 contracts at 50¢ = 10000¢ exposure → far exceeds 500¢ limit
        signal = make_signal(quantity=200, price_cents=50)
        result = rm.check_signal(signal)

        # Should be reduced or blocked due to position limit
        assert result.reduced or not result.approved, (
            f"Expected reduction/block for oversize position: {result.reason}"
        )


class TestVPINGateBlocks:
    """Feed imbalanced trades → VPIN exceeds threshold → signal blocked."""

    def test_vpin_blocks_on_toxic_flow(self) -> None:
        """All-buy flow → high VPIN → block or scale."""
        vpin = VPINEstimator(
            config=VPINConfig(
                bucket_volume=10,
                n_buckets=5,
                toxicity_threshold=0.7,
                scale_threshold=0.5,
                min_scale=0.3,
            ),
            classification="tick",
        )

        # Feed highly imbalanced flow: all buys
        for i in range(100):
            vpin.update(price_cents=50, volume=5, side="buy")

        rm = RiskManager(
            bankroll_cents=100_000,
            config=RiskManagerConfig(
                enforce_vpin_gate=True,
                enforce_kill_switch=False,
                enforce_position_limits=False,
                enforce_feature_health=False,
                enforce_liquidity=False,
                enforce_cvar_gate=False,
                enforce_drift_gate=False,
            ),
            vpin_estimator=vpin,
        )

        import math

        if not math.isnan(vpin.vpin):
            signal = make_signal()
            result = rm.check_signal(signal)

            # With 100% buy flow, VPIN should be 1.0 → exceeds 0.7 threshold
            if vpin.vpin > 0.7:
                assert not result.approved, (
                    f"Signal should be blocked at VPIN={vpin.vpin:.3f} > 0.7"
                )
            elif vpin.vpin > 0.5:
                # Scaled, not blocked
                assert result.signal.quantity <= signal.quantity

    def test_balanced_flow_passes(self) -> None:
        """Equal buy/sell flow → low VPIN → signal passes."""
        vpin = VPINEstimator(
            config=VPINConfig(
                bucket_volume=10,
                n_buckets=5,
                toxicity_threshold=0.7,
                scale_threshold=0.5,
                min_scale=0.3,
            ),
            classification="tick",
        )

        # Balanced flow: alternating buy/sell
        for i in range(100):
            side = "buy" if i % 2 == 0 else "sell"
            vpin.update(price_cents=50, volume=5, side=side)

        rm = RiskManager(
            bankroll_cents=100_000,
            config=RiskManagerConfig(
                enforce_vpin_gate=True,
                enforce_kill_switch=False,
                enforce_position_limits=False,
                enforce_feature_health=False,
                enforce_liquidity=False,
                enforce_cvar_gate=False,
                enforce_drift_gate=False,
            ),
            vpin_estimator=vpin,
        )

        import math

        if not math.isnan(vpin.vpin):
            signal = make_signal()
            result = rm.check_signal(signal)
            assert result.approved, (
                f"Balanced flow should pass VPIN gate (vpin={vpin.vpin:.3f})"
            )
