"""Tests for the flash crash detector.

Covers:
- FlashCrashConfig defaults and custom values
- FlashCrashLevel enum semantics
- FlashCrashStatus frozen dataclass
- Individual signals: CUSUM, VPIN, spread blow-out
- Signal combinations and level transitions
- Cooldown behaviour
- Reset
- RiskManager integration
- Edge cases (no VPIN, no spread data, NaN VPIN)
"""

from __future__ import annotations

import time
from unittest.mock import MagicMock

import pytest

from sibyl.monitoring.flash_crash import (
    FlashCrashConfig,
    FlashCrashDetector,
    FlashCrashLevel,
    FlashCrashStatus,
)

# ---------------------------------------------------------------------------
# FlashCrashConfig
# ---------------------------------------------------------------------------


class TestFlashCrashConfig:
    """Tests for FlashCrashConfig defaults and overrides."""

    def test_defaults(self):
        cfg = FlashCrashConfig()
        assert cfg.cusum_threshold == 8.0
        assert cfg.cusum_drift == 0.5
        assert cfg.vpin_threshold == 0.6
        assert cfg.spread_multiplier == 3.0
        assert cfg.cooldown_seconds == 600
        assert cfg.spread_baseline_window == 50

    def test_custom_values(self):
        cfg = FlashCrashConfig(
            cusum_threshold=10.0,
            vpin_threshold=0.9,
            spread_multiplier=5.0,
            cooldown_seconds=300,
            spread_baseline_window=100,
        )
        assert cfg.cusum_threshold == 10.0
        assert cfg.vpin_threshold == 0.9
        assert cfg.spread_multiplier == 5.0
        assert cfg.cooldown_seconds == 300
        assert cfg.spread_baseline_window == 100


# ---------------------------------------------------------------------------
# FlashCrashLevel
# ---------------------------------------------------------------------------


class TestFlashCrashLevel:
    """Tests for FlashCrashLevel enum."""

    def test_values(self):
        assert FlashCrashLevel.OK == 0
        assert FlashCrashLevel.WARNING == 1
        assert FlashCrashLevel.CRITICAL == 2

    def test_ordering(self):
        assert FlashCrashLevel.OK < FlashCrashLevel.WARNING
        assert FlashCrashLevel.WARNING < FlashCrashLevel.CRITICAL

    def test_int_enum(self):
        """FlashCrashLevel is an IntEnum and can be used in comparisons."""
        assert FlashCrashLevel.CRITICAL >= 2
        assert int(FlashCrashLevel.WARNING) == 1


# ---------------------------------------------------------------------------
# FlashCrashStatus
# ---------------------------------------------------------------------------


class TestFlashCrashStatus:
    """Tests for FlashCrashStatus frozen dataclass."""

    def test_creation(self):
        status = FlashCrashStatus(
            level=FlashCrashLevel.OK,
            active_signals=0,
            cusum_triggered=False,
            vpin_elevated=False,
            spread_blowout=False,
        )
        assert status.level == FlashCrashLevel.OK
        assert status.active_signals == 0

    def test_frozen(self):
        status = FlashCrashStatus(
            level=FlashCrashLevel.OK,
            active_signals=0,
            cusum_triggered=False,
            vpin_elevated=False,
            spread_blowout=False,
        )
        with pytest.raises(AttributeError):
            status.level = FlashCrashLevel.CRITICAL  # type: ignore[misc]


# ---------------------------------------------------------------------------
# FlashCrashDetector — CUSUM signal
# ---------------------------------------------------------------------------


class TestCUSUMSignal:
    """Test CUSUM structural break detection within flash crash detector."""

    def test_no_break_returns_ok(self):
        """Stable prices should not trigger CUSUM."""
        detector = FlashCrashDetector()
        for _ in range(20):
            status = detector.update_price(50)
        assert status.level == FlashCrashLevel.OK
        assert not status.cusum_triggered

    def test_large_price_jump_triggers_cusum(self):
        """A big sudden jump should trigger the CUSUM break."""
        detector = FlashCrashDetector(
            FlashCrashConfig(cusum_threshold=8.0),
        )
        # Build up baseline
        for _ in range(20):
            detector.update_price(50)
        # Huge jump
        status = detector.update_price(200)
        assert status.cusum_triggered

    def test_cusum_alone_is_warning(self):
        """CUSUM break alone (1 signal) should be WARNING, not CRITICAL."""
        detector = FlashCrashDetector(
            FlashCrashConfig(cusum_threshold=8.0),
        )
        for _ in range(20):
            detector.update_price(50)
        status = detector.update_price(200)
        # Only CUSUM fires (no VPIN, no spread data)
        assert status.level == FlashCrashLevel.WARNING
        assert status.active_signals == 1

    def test_cusum_break_clears_after_cooldown(self):
        """CUSUM break flag clears once cooldown expires."""
        detector = FlashCrashDetector(
            FlashCrashConfig(cusum_threshold=8.0, cooldown_seconds=1),
        )
        # Trigger CUSUM with the internal cusum's cooldown set to match flash config
        for _ in range(20):
            detector.update_price(50)
        status = detector.update_price(200)
        assert status.cusum_triggered

        # Wait for cooldown to expire
        time.sleep(1.1)
        status = detector.update_price(50)
        assert not status.cusum_triggered


# ---------------------------------------------------------------------------
# FlashCrashDetector — VPIN signal
# ---------------------------------------------------------------------------


class TestVPINSignal:
    """Test VPIN toxicity detection within flash crash detector."""

    def _make_vpin_mock(self, vpin_value: float) -> MagicMock:
        mock = MagicMock()
        mock.vpin = vpin_value
        return mock

    def test_no_vpin_estimator(self):
        """Without VPIN estimator, the signal never fires."""
        detector = FlashCrashDetector()
        status = detector.update_price(50)
        assert not status.vpin_elevated

    def test_vpin_below_threshold(self):
        """VPIN below threshold should not fire."""
        vpin = self._make_vpin_mock(0.5)
        detector = FlashCrashDetector(
            FlashCrashConfig(vpin_threshold=0.8),
            vpin_estimator=vpin,
        )
        status = detector.update_price(50)
        assert not status.vpin_elevated

    def test_vpin_above_threshold(self):
        """VPIN above threshold should fire."""
        vpin = self._make_vpin_mock(0.85)
        detector = FlashCrashDetector(
            FlashCrashConfig(vpin_threshold=0.8),
            vpin_estimator=vpin,
        )
        status = detector.update_price(50)
        assert status.vpin_elevated

    def test_vpin_exactly_at_threshold_not_elevated(self):
        """VPIN exactly at threshold should NOT fire (strictly greater than)."""
        vpin = self._make_vpin_mock(0.8)
        detector = FlashCrashDetector(
            FlashCrashConfig(vpin_threshold=0.8),
            vpin_estimator=vpin,
        )
        status = detector.update_price(50)
        assert not status.vpin_elevated

    def test_vpin_nan_not_elevated(self):
        """NaN VPIN (insufficient data) should not fire."""
        vpin = self._make_vpin_mock(float("nan"))
        detector = FlashCrashDetector(
            FlashCrashConfig(vpin_threshold=0.8),
            vpin_estimator=vpin,
        )
        status = detector.update_price(50)
        assert not status.vpin_elevated

    def test_vpin_alone_is_warning(self):
        """VPIN alone (1 signal) should be WARNING."""
        vpin = self._make_vpin_mock(0.9)
        detector = FlashCrashDetector(
            FlashCrashConfig(vpin_threshold=0.8),
            vpin_estimator=vpin,
        )
        status = detector.update_price(50)
        assert status.level == FlashCrashLevel.WARNING
        assert status.active_signals == 1


# ---------------------------------------------------------------------------
# FlashCrashDetector — Spread blow-out signal
# ---------------------------------------------------------------------------


class TestSpreadBlowout:
    """Test bid-ask spread blow-out detection."""

    def test_no_spread_data(self):
        """Without spread data, the signal never fires."""
        detector = FlashCrashDetector()
        status = detector.update_price(50)
        assert not status.spread_blowout

    def test_normal_spread_not_blowout(self):
        """Spreads at or near baseline should not fire."""
        detector = FlashCrashDetector(
            FlashCrashConfig(spread_multiplier=3.0),
        )
        # Build baseline
        for _ in range(20):
            detector.update_spread(2.0)
        status = detector.update_price(50)
        assert not status.spread_blowout

    def test_spread_blowout_fires(self):
        """Spread exceeding N * baseline should fire."""
        detector = FlashCrashDetector(
            FlashCrashConfig(spread_multiplier=3.0, spread_baseline_window=10),
        )
        # Build baseline: spread = 2
        for _ in range(10):
            detector.update_spread(2.0)
        # Blow out: spread = 10 (> 3 * 2 = 6)
        detector.update_spread(10.0)
        status = detector.update_price(50)
        assert status.spread_blowout

    def test_spread_exactly_at_multiplier_not_blowout(self):
        """Spread exactly at N * baseline should NOT fire (strictly greater)."""
        detector = FlashCrashDetector(
            FlashCrashConfig(spread_multiplier=3.0, spread_baseline_window=5),
        )
        # Build baseline: all spreads = 2.0, so baseline = 2.0
        # Then add one spread = 6.0 exactly = 3 * 2.0
        for _ in range(5):
            detector.update_spread(2.0)
        # The baseline now includes all 5 values = 2.0, so baseline = 2.0
        # Add the 6.0 spread (window=5 means oldest 2.0 gets evicted)
        detector.update_spread(6.0)
        # Now baseline = (2.0*4 + 6.0) / 5 = 14/5 = 2.8
        # current (6.0) vs threshold (2.8 * 3.0 = 8.4) -> NOT blowout
        status = detector.update_price(50)
        assert not status.spread_blowout

    def test_spread_alone_is_warning(self):
        """Spread blow-out alone (1 signal) should be WARNING."""
        detector = FlashCrashDetector(
            FlashCrashConfig(spread_multiplier=3.0, spread_baseline_window=10),
        )
        for _ in range(10):
            detector.update_spread(2.0)
        detector.update_spread(20.0)
        status = detector.update_price(50)
        assert status.level == FlashCrashLevel.WARNING
        assert status.active_signals == 1

    def test_spread_baseline_zero_not_blowout(self):
        """Zero baseline should not cause division error or false positive."""
        detector = FlashCrashDetector()
        detector.update_spread(0.0)
        status = detector.update_price(50)
        assert not status.spread_blowout


# ---------------------------------------------------------------------------
# Signal combinations
# ---------------------------------------------------------------------------


class TestSignalCombinations:
    """Test multi-signal scenarios and level transitions."""

    def test_zero_signals_ok(self):
        """No signals active -> OK."""
        detector = FlashCrashDetector()
        status = detector.update_price(50)
        assert status.level == FlashCrashLevel.OK
        assert status.active_signals == 0

    def test_cusum_plus_vpin_warning(self):
        """CUSUM + VPIN (2 signals) -> WARNING (need 3 for CRITICAL)."""
        vpin = MagicMock()
        vpin.vpin = 0.9
        detector = FlashCrashDetector(
            FlashCrashConfig(cusum_threshold=8.0, vpin_threshold=0.8),
            vpin_estimator=vpin,
        )
        for _ in range(20):
            detector.update_price(50)
        status = detector.update_price(200)
        assert status.level == FlashCrashLevel.WARNING
        assert status.active_signals == 2
        assert status.cusum_triggered
        assert status.vpin_elevated

    def test_cusum_plus_spread_warning(self):
        """CUSUM + spread blow-out (2 signals) -> WARNING (need 3 for CRITICAL)."""
        detector = FlashCrashDetector(
            FlashCrashConfig(
                cusum_threshold=8.0,
                spread_multiplier=3.0,
                spread_baseline_window=10,
            ),
        )
        for _ in range(10):
            detector.update_spread(2.0)
        detector.update_spread(20.0)  # blow-out
        for _ in range(20):
            detector.update_price(50)
        status = detector.update_price(200)
        assert status.level == FlashCrashLevel.WARNING
        assert status.cusum_triggered
        assert status.spread_blowout

    def test_vpin_plus_spread_warning(self):
        """VPIN + spread blow-out (2 signals) -> WARNING (need 3 for CRITICAL)."""
        vpin = MagicMock()
        vpin.vpin = 0.9
        detector = FlashCrashDetector(
            FlashCrashConfig(
                vpin_threshold=0.8,
                spread_multiplier=3.0,
                spread_baseline_window=10,
            ),
            vpin_estimator=vpin,
        )
        for _ in range(10):
            detector.update_spread(2.0)
        detector.update_spread(20.0)
        status = detector.update_price(50)
        assert status.level == FlashCrashLevel.WARNING
        assert status.active_signals == 2
        assert status.vpin_elevated
        assert status.spread_blowout

    def test_all_three_signals_critical(self):
        """All 3 signals -> CRITICAL with 3 active signals."""
        vpin = MagicMock()
        vpin.vpin = 0.9
        detector = FlashCrashDetector(
            FlashCrashConfig(
                cusum_threshold=8.0,
                vpin_threshold=0.8,
                spread_multiplier=3.0,
                spread_baseline_window=10,
            ),
            vpin_estimator=vpin,
        )
        for _ in range(10):
            detector.update_spread(2.0)
        detector.update_spread(20.0)
        for _ in range(20):
            detector.update_price(50)
        status = detector.update_price(200)
        assert status.level == FlashCrashLevel.CRITICAL
        assert status.active_signals == 3

    def test_transition_ok_to_warning_to_critical(self):
        """Level should transition as signals accumulate."""
        vpin = MagicMock()
        vpin.vpin = 0.5  # Below threshold initially

        detector = FlashCrashDetector(
            FlashCrashConfig(vpin_threshold=0.8),
            vpin_estimator=vpin,
        )

        # OK: no signals
        status = detector.update_price(50)
        assert status.level == FlashCrashLevel.OK

        # WARNING: VPIN goes high
        vpin.vpin = 0.9
        status = detector.update_price(50)
        assert status.level == FlashCrashLevel.WARNING

    def test_transition_critical_back_to_ok(self):
        """After signals clear, level should return to OK.

        Uses CUSUM + VPIN + spread (3 signals) to reach CRITICAL,
        then clears all three.
        """
        vpin = MagicMock()
        vpin.vpin = 0.9

        detector = FlashCrashDetector(
            FlashCrashConfig(
                cusum_threshold=8.0,
                vpin_threshold=0.8,
                spread_multiplier=3.0,
                spread_baseline_window=10,
                cooldown_seconds=1,
            ),
            vpin_estimator=vpin,
        )

        # Build spread baseline and trigger blow-out
        for _ in range(10):
            detector.update_spread(2.0)
        detector.update_spread(20.0)
        # Build CUSUM baseline then trigger with big jump => 3 signals CRITICAL
        for _ in range(20):
            detector.update_price(50)
        status = detector.update_price(200)
        assert status.level == FlashCrashLevel.CRITICAL

        # Clear all signals: lower VPIN, reset spread, wait for cooldown
        vpin.vpin = 0.3
        time.sleep(1.1)
        # Feed normal spreads to dilute the baseline
        for _ in range(10):
            detector.update_spread(2.0)
        status = detector.update_price(50)

        assert status.level == FlashCrashLevel.OK


# ---------------------------------------------------------------------------
# Cooldown
# ---------------------------------------------------------------------------


class TestCooldown:
    """Test post-CRITICAL cooldown behaviour."""

    def test_no_cooldown_initially(self):
        detector = FlashCrashDetector()
        assert not detector.in_cooldown()

    def test_cooldown_after_critical(self):
        """Cooldown should activate after a CRITICAL event."""
        vpin = MagicMock()
        vpin.vpin = 0.9

        detector = FlashCrashDetector(
            FlashCrashConfig(
                cusum_threshold=8.0,
                vpin_threshold=0.8,
                spread_multiplier=3.0,
                spread_baseline_window=10,
                cooldown_seconds=600,
            ),
            vpin_estimator=vpin,
        )
        # Add spread blow-out as 3rd signal
        for _ in range(10):
            detector.update_spread(2.0)
        detector.update_spread(20.0)
        for _ in range(20):
            detector.update_price(50)
        status = detector.update_price(200)
        assert status.level == FlashCrashLevel.CRITICAL
        assert detector.in_cooldown()

    def test_cooldown_expires(self):
        """Cooldown should expire after cooldown_seconds."""
        vpin = MagicMock()
        vpin.vpin = 0.9

        detector = FlashCrashDetector(
            FlashCrashConfig(
                cusum_threshold=8.0,
                vpin_threshold=0.8,
                spread_multiplier=3.0,
                spread_baseline_window=10,
                cooldown_seconds=1,
            ),
            vpin_estimator=vpin,
        )
        # Add spread blow-out as 3rd signal
        for _ in range(10):
            detector.update_spread(2.0)
        detector.update_spread(20.0)
        for _ in range(20):
            detector.update_price(50)
        detector.update_price(200)  # CRITICAL
        assert detector.in_cooldown()

        time.sleep(1.1)
        assert not detector.in_cooldown()

    def test_warning_does_not_start_cooldown(self):
        """WARNING level should not start cooldown."""
        vpin = MagicMock()
        vpin.vpin = 0.9

        detector = FlashCrashDetector(
            FlashCrashConfig(vpin_threshold=0.8, cooldown_seconds=600),
            vpin_estimator=vpin,
        )
        status = detector.update_price(50)
        assert status.level == FlashCrashLevel.WARNING
        assert not detector.in_cooldown()

    def test_cooldown_resets_on_new_critical(self):
        """A new CRITICAL during cooldown should reset the timer."""
        vpin = MagicMock()
        vpin.vpin = 0.9

        detector = FlashCrashDetector(
            FlashCrashConfig(
                cusum_threshold=8.0,
                vpin_threshold=0.8,
                spread_multiplier=3.0,
                spread_baseline_window=10,
                cooldown_seconds=2,
            ),
            vpin_estimator=vpin,
        )
        # Add spread blow-out as 3rd signal
        for _ in range(10):
            detector.update_spread(2.0)
        detector.update_spread(20.0)
        # First CRITICAL (CUSUM + VPIN + spread)
        for _ in range(20):
            detector.update_price(50)
        detector.update_price(200)
        assert detector.in_cooldown()

        time.sleep(1.0)
        # Still in cooldown, trigger another CRITICAL (spread still blown out)
        for _ in range(5):
            detector.update_price(50)
        detector.update_price(200)

        # Timer reset, should still be in cooldown for ~2 more seconds
        time.sleep(1.0)
        assert detector.in_cooldown()


# ---------------------------------------------------------------------------
# Reset
# ---------------------------------------------------------------------------


class TestReset:
    """Test detector reset."""

    def test_reset_clears_all_state(self):
        """Reset should clear CUSUM, spread history, cooldown."""
        vpin = MagicMock()
        vpin.vpin = 0.9
        detector = FlashCrashDetector(
            FlashCrashConfig(
                cusum_threshold=8.0,
                vpin_threshold=0.8,
                spread_multiplier=3.0,
                spread_baseline_window=10,
            ),
            vpin_estimator=vpin,
        )
        # Add spread blow-out as 3rd signal
        for _ in range(10):
            detector.update_spread(2.0)
        detector.update_spread(20.0)
        for _ in range(20):
            detector.update_price(50)
        detector.update_price(200)  # CRITICAL (CUSUM + VPIN + spread)
        assert detector.in_cooldown()

        detector.reset()
        assert not detector.in_cooldown()
        assert detector.spread_baseline == 0.0
        assert detector.cusum_detector.observation_count == 0


# ---------------------------------------------------------------------------
# Introspection properties
# ---------------------------------------------------------------------------


class TestIntrospection:
    """Test introspection properties."""

    def test_config_property(self):
        cfg = FlashCrashConfig(cusum_threshold=10.0)
        detector = FlashCrashDetector(cfg)
        assert detector.config is cfg

    def test_spread_baseline_updates(self):
        detector = FlashCrashDetector()
        detector.update_spread(4.0)
        # Single observation: baseline == that observation
        assert detector.spread_baseline == pytest.approx(4.0)
        detector.update_spread(6.0)
        # Baseline excludes latest to prevent self-referential inflation
        assert detector.spread_baseline == pytest.approx(4.0)
        detector.update_spread(8.0)
        # Baseline = mean(4.0, 6.0) = 5.0 (excludes latest 8.0)
        assert detector.spread_baseline == pytest.approx(5.0)

    def test_cusum_detector_property(self):
        detector = FlashCrashDetector(FlashCrashConfig(cusum_threshold=10.0))
        assert detector.cusum_detector is not None
        # Internal CUSUM should use the flash crash threshold
        assert detector.cusum_detector._config.threshold == 10.0


# ---------------------------------------------------------------------------
# RiskManager integration
# ---------------------------------------------------------------------------


class TestRiskManagerIntegration:
    """Test that FlashCrashDetector integrates with RiskManager."""

    def test_risk_manager_accepts_flash_crash_detector(self):
        """RiskManager should accept flash_crash_detector parameter."""
        from sibyl.risk.risk_manager import RiskManager, RiskManagerConfig

        detector = FlashCrashDetector()
        rm = RiskManager(
            bankroll_cents=100_000,
            config=RiskManagerConfig(enforce_flash_crash=True),
            flash_crash_detector=detector,
        )
        assert rm._flash_crash_detector is detector

    def test_risk_manager_blocks_during_cooldown(self):
        """RiskManager should block signals during flash crash cooldown."""
        from sibyl.risk.risk_manager import RiskManager, RiskManagerConfig
        from sibyl.trading.signal import Signal

        vpin = MagicMock()
        vpin.vpin = 0.9

        detector = FlashCrashDetector(
            FlashCrashConfig(
                cusum_threshold=8.0,
                vpin_threshold=0.8,
                spread_multiplier=3.0,
                spread_baseline_window=10,
                cooldown_seconds=600,
            ),
            vpin_estimator=vpin,
        )
        # Trigger CRITICAL: need 3/4 signals (CUSUM + VPIN + spread blow-out)
        for _ in range(10):
            detector.update_spread(2.0)
        detector.update_spread(20.0)  # spread blow-out (3rd signal)
        for _ in range(20):
            detector.update_price(50)
        status = detector.update_price(200)
        assert status.level == FlashCrashLevel.CRITICAL
        assert detector.in_cooldown()

        rm = RiskManager(
            bankroll_cents=100_000,
            config=RiskManagerConfig(
                enforce_flash_crash=True,
                enforce_feature_health=False,
            ),
            flash_crash_detector=detector,
        )

        signal = Signal(
            contract_id="test-123",
            side="yes",
            price_cents=50,
            quantity=10,
            edge_cents=5,
            model_prob=0.55,
            confidence=0.7,
            strategy="test",
        )
        result = rm.check_signal(signal)
        assert not result.approved
        assert "flash_crash" in result.reason
        assert result.layer == "kill_switch"

    def test_risk_manager_passes_when_not_in_cooldown(self):
        """RiskManager should pass signals when no flash crash cooldown."""
        from sibyl.risk.risk_manager import RiskManager, RiskManagerConfig
        from sibyl.trading.signal import Signal

        detector = FlashCrashDetector()
        rm = RiskManager(
            bankroll_cents=100_000,
            config=RiskManagerConfig(
                enforce_flash_crash=True,
                enforce_feature_health=False,
            ),
            flash_crash_detector=detector,
        )

        signal = Signal(
            contract_id="test-123",
            side="yes",
            price_cents=50,
            quantity=10,
            edge_cents=5,
            model_prob=0.55,
            confidence=0.7,
            strategy="test",
        )
        result = rm.check_signal(signal)
        assert result.approved

    def test_risk_manager_ignores_when_disabled(self):
        """Flash crash should be ignored when enforce_flash_crash=False."""
        from sibyl.risk.risk_manager import RiskManager, RiskManagerConfig
        from sibyl.trading.signal import Signal

        vpin = MagicMock()
        vpin.vpin = 0.9
        detector = FlashCrashDetector(
            FlashCrashConfig(cusum_threshold=8.0, vpin_threshold=0.8),
            vpin_estimator=vpin,
        )
        for _ in range(20):
            detector.update_price(50)
        detector.update_price(200)  # CRITICAL

        rm = RiskManager(
            bankroll_cents=100_000,
            config=RiskManagerConfig(
                enforce_flash_crash=False,  # disabled
                enforce_feature_health=False,
            ),
            flash_crash_detector=detector,
        )

        signal = Signal(
            contract_id="test-123",
            side="yes",
            price_cents=50,
            quantity=10,
            edge_cents=5,
            model_prob=0.55,
            confidence=0.7,
            strategy="test",
        )
        result = rm.check_signal(signal)
        assert result.approved

    def test_risk_manager_no_detector_no_crash(self):
        """When no detector is provided, flash crash check is a no-op."""
        from sibyl.risk.risk_manager import RiskManager, RiskManagerConfig
        from sibyl.trading.signal import Signal

        rm = RiskManager(
            bankroll_cents=100_000,
            config=RiskManagerConfig(
                enforce_flash_crash=True,
                enforce_feature_health=False,
            ),
            # No flash_crash_detector
        )

        signal = Signal(
            contract_id="test-123",
            side="yes",
            price_cents=50,
            quantity=10,
            edge_cents=5,
            model_prob=0.55,
            confidence=0.7,
            strategy="test",
        )
        result = rm.check_signal(signal)
        assert result.approved


# ---------------------------------------------------------------------------
# Schema config fields
# ---------------------------------------------------------------------------


class TestSchemaConfig:
    """Test that flash crash config fields exist on RiskConfig."""

    def test_risk_config_defaults(self):
        from sibyl.config.schema import RiskConfig

        cfg = RiskConfig()
        assert cfg.enforce_flash_crash is False
        assert cfg.flash_crash_cusum_threshold == 8.0
        assert cfg.flash_crash_vpin_threshold == 0.6
        assert cfg.flash_crash_spread_multiplier == 3.0
        assert cfg.flash_crash_cooldown_seconds == 600


# ---------------------------------------------------------------------------
# Edge cases
# ---------------------------------------------------------------------------


class TestEdgeCases:
    """Test edge cases and robustness."""

    def test_vpin_attribute_error(self):
        """If vpin_estimator lacks .vpin attribute, signal should not fire."""
        bad_vpin = object()
        detector = FlashCrashDetector(
            FlashCrashConfig(vpin_threshold=0.8),
            vpin_estimator=bad_vpin,
        )
        status = detector.update_price(50)
        assert not status.vpin_elevated

    def test_single_price_update(self):
        """Single price update should not crash and return OK."""
        detector = FlashCrashDetector()
        status = detector.update_price(50)
        assert status.level == FlashCrashLevel.OK

    def test_many_updates_stable(self):
        """Many stable price updates should stay OK."""
        detector = FlashCrashDetector()
        for i in range(1000):
            status = detector.update_price(50)
        assert status.level == FlashCrashLevel.OK

    def test_negative_spread_not_blowout(self):
        """Negative spread values should not cause false positives."""
        detector = FlashCrashDetector()
        detector.update_spread(-1.0)
        detector.update_spread(-2.0)
        status = detector.update_price(50)
        assert not status.spread_blowout

    def test_spread_decomp_stored(self):
        """spread_decomp reference is stored (for future use)."""
        mock_decomp = MagicMock()
        detector = FlashCrashDetector(spread_decomp=mock_decomp)
        assert detector._spread_decomp is mock_decomp

    def test_level_from_count_static_method(self):
        """Test the static method for level mapping."""
        assert FlashCrashDetector._level_from_count(0) == FlashCrashLevel.OK
        assert FlashCrashDetector._level_from_count(1) == FlashCrashLevel.WARNING
        assert FlashCrashDetector._level_from_count(2) == FlashCrashLevel.WARNING
        assert FlashCrashDetector._level_from_count(3) == FlashCrashLevel.CRITICAL
        assert FlashCrashDetector._level_from_count(4) == FlashCrashLevel.CRITICAL
        assert FlashCrashDetector._level_from_count(100) == FlashCrashLevel.CRITICAL


class TestLessonsConsultOnTransition:
    """Audit 2026-05-21 L1.2: lessons consult fires on transition to
    CRITICAL, not once per cycle while CRITICAL persists."""

    def _force_critical(self, detector: FlashCrashDetector) -> None:
        """Drive detector into CRITICAL by forcing 3+ signal checks true.

        Note: ``_cusum_break_active`` is rewritten by ``update_price`` from
        the live CUSUM, so we monkeypatch the three independent signal
        checks to True instead — yields active=3 → CRITICAL.
        """
        detector._check_vpin = lambda: True  # type: ignore[method-assign]
        detector._check_spread_blowout = lambda: True  # type: ignore[method-assign]
        detector._check_spread_collapse = lambda: True  # type: ignore[method-assign]

    def test_consult_called_on_critical_transition(self, caplog):
        import logging
        from unittest.mock import patch

        detector = FlashCrashDetector()
        self._force_critical(detector)

        with patch(
            "sibyl.learning.lessons.lookup_by_topic",
            return_value=[
                {
                    "id": 7,
                    "created_at": "2026-04-15T10:00:00Z",
                    "summary": "prior flash_crash event",
                }
            ],
        ) as mock_lookup:
            caplog.set_level(logging.WARNING, logger="sibyl.monitoring.flash_crash")
            status = detector.update_price(50)

        assert status.level == FlashCrashLevel.CRITICAL
        topics = [c.kwargs.get("topic") for c in mock_lookup.call_args_list]
        # Active signals at this point: vpin + spread_blow + spread_collapse
        assert "flash_crash:vpin+spread_blow+spread_collapse" in topics
        assert "flash_crash" in topics
        msgs = [r.getMessage() for r in caplog.records]
        assert any("FLASH_CRASH consult" in m for m in msgs)

    def test_consult_NOT_called_when_already_critical(self, caplog):
        """Once CRITICAL, subsequent cycles must not re-consult."""
        import logging
        from unittest.mock import patch

        detector = FlashCrashDetector()
        self._force_critical(detector)

        with patch(
            "sibyl.learning.lessons.lookup_by_topic",
            return_value=[{"id": 1, "summary": "x"}],
        ) as mock_lookup:
            detector.update_price(50)  # first cycle CRITICAL → consult fires
            mock_lookup.reset_mock()
            caplog.clear()
            caplog.set_level(logging.WARNING, logger="sibyl.monitoring.flash_crash")
            detector.update_price(50)  # second cycle still CRITICAL → no consult

        mock_lookup.assert_not_called()
        msgs = [r.getMessage() for r in caplog.records]
        assert not any("FLASH_CRASH consult" in m for m in msgs)

    def test_consult_silent_on_lookup_failure(self):
        """Lookup exception must not propagate."""
        from unittest.mock import patch

        detector = FlashCrashDetector()
        self._force_critical(detector)

        with patch(
            "sibyl.learning.lessons.lookup_by_topic",
            side_effect=RuntimeError("no db"),
        ):
            status = detector.update_price(50)  # must not raise

        assert status.level == FlashCrashLevel.CRITICAL

    def test_consult_no_log_when_no_matches(self, caplog):
        import logging
        from unittest.mock import patch

        detector = FlashCrashDetector()
        self._force_critical(detector)

        with patch(
            "sibyl.learning.lessons.lookup_by_topic",
            return_value=[],
        ):
            caplog.set_level(logging.WARNING, logger="sibyl.monitoring.flash_crash")
            detector.update_price(50)

        msgs = [r.getMessage() for r in caplog.records]
        assert not any("FLASH_CRASH consult" in m for m in msgs)

    def test_consult_queries_both_topics(self):
        """Specific signal mix + bare 'flash_crash' fallback both queried."""
        from unittest.mock import patch

        detector = FlashCrashDetector()
        self._force_critical(detector)

        with patch(
            "sibyl.learning.lessons.lookup_by_topic",
            return_value=[],
        ) as mock_lookup:
            detector.update_price(50)

        assert mock_lookup.call_count == 2

    def test_reset_clears_prev_level(self):
        """reset() returns to OK so a subsequent CRITICAL re-consults."""
        from unittest.mock import patch

        detector = FlashCrashDetector()
        self._force_critical(detector)

        with patch(
            "sibyl.learning.lessons.lookup_by_topic",
            return_value=[{"id": 1, "summary": "x"}],
        ) as mock_lookup:
            detector.update_price(50)  # CRITICAL, consult fires
            detector.reset()
            mock_lookup.reset_mock()
            self._force_critical(detector)  # rebind monkeypatches
            detector.update_price(50)  # CRITICAL again, consult should re-fire

        assert mock_lookup.call_count >= 1
