"""Tests for CUSUM structural break detector."""

from __future__ import annotations

from unittest.mock import patch

import pytest

from sibyl.monitoring.cusum_detector import CUSUMConfig, CUSUMDetector

# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _feed(detector: CUSUMDetector, values: list[float]) -> list[bool]:
    """Feed a sequence of values, returning per-observation break flags."""
    return [detector.update(v) for v in values]


# ---------------------------------------------------------------------------
# Tests
# ---------------------------------------------------------------------------


class TestCUSUMConfig:
    """CUSUMConfig defaults and construction."""

    def test_default_config(self):
        cfg = CUSUMConfig()
        assert cfg.threshold == 5.0
        assert cfg.drift == 0.5
        assert cfg.cooldown_seconds == 300

    def test_custom_config(self):
        cfg = CUSUMConfig(threshold=10.0, drift=1.0, cooldown_seconds=600)
        assert cfg.threshold == 10.0
        assert cfg.drift == 1.0
        assert cfg.cooldown_seconds == 600


class TestCUSUMDetectorBasic:
    """Core detection logic."""

    def test_constant_series_no_break(self):
        """A constant price series should never trigger a break."""
        det = CUSUMDetector(CUSUMConfig(threshold=5.0, drift=0.5))
        results = _feed(det, [50.0] * 100)
        assert not any(results)

    def test_mean_shift_detects_break(self):
        """An abrupt mean shift should trigger detection."""
        det = CUSUMDetector(CUSUMConfig(threshold=5.0, drift=0.5))
        # Establish baseline at 50
        _feed(det, [50.0] * 20)
        # Jump to 60 -- large shift should trigger
        results = _feed(det, [60.0] * 20)
        assert any(results), "Should detect break on upward mean shift"

    def test_negative_shift_detection(self):
        """Detects downward breaks too (negative CUSUM)."""
        det = CUSUMDetector(CUSUMConfig(threshold=5.0, drift=0.5))
        _feed(det, [50.0] * 20)
        # Drop to 40
        results = _feed(det, [40.0] * 20)
        assert any(results), "Should detect break on downward mean shift"

    def test_gradual_drift_eventually_detects(self):
        """A slow upward drift eventually accumulates past threshold."""
        det = CUSUMDetector(CUSUMConfig(threshold=5.0, drift=0.5))
        _feed(det, [50.0] * 20)
        # Gradual drift: +1 per observation (drift exceeds allowance)
        gradual = [50.0 + i * 1.0 for i in range(50)]
        results = _feed(det, gradual)
        assert any(results), "Gradual drift should eventually trigger"

    def test_small_noise_no_break(self):
        """Noise within drift allowance should not trigger."""
        det = CUSUMDetector(CUSUMConfig(threshold=5.0, drift=0.5))
        # Oscillate by less than drift around a stable mean
        noise = [50.0 + 0.1 * ((-1) ** i) for i in range(200)]
        results = _feed(det, noise)
        assert not any(results), "Small noise should not trigger"

    def test_reset_after_detection(self):
        """After detection, CUSUM statistics reset to zero."""
        det = CUSUMDetector(CUSUMConfig(threshold=5.0, drift=0.5))
        _feed(det, [50.0] * 20)
        # Trigger a break
        results = _feed(det, [60.0] * 20)
        assert any(results)
        # After break, statistics should have been reset
        assert det.pos_statistic == 0.0 or det.neg_statistic == 0.0
        # The one that triggered was reset; check explicitly
        # (After the break trigger, both are reset)
        # Feed the first value post-break and verify accumulation restarts
        det.update(60.0)
        # Pos should be small (new value close to updated mean)
        assert det.pos_statistic < det._config.threshold

    def test_configurable_threshold(self):
        """Higher threshold requires a larger shift to trigger."""
        low = CUSUMDetector(CUSUMConfig(threshold=3.0, drift=0.5))
        high = CUSUMDetector(CUSUMConfig(threshold=50.0, drift=0.5))

        # Moderate shift: 50 → 52, only 5 observations after shift
        # Accumulation per tick ~ (2 - 0.5) = 1.5, so ~7.5 total
        # Low threshold (3.0) should trigger, high (50.0) should not.
        series = [50.0] * 20 + [52.0] * 5
        low_results = _feed(low, series)
        high_results = _feed(high, series)

        # Low threshold should trigger on moderate shift
        assert any(low_results), "Low threshold should detect moderate shift"
        # High threshold should NOT trigger on same moderate shift
        assert not any(high_results), "High threshold should ignore moderate shift"


class TestCUSUMCooldown:
    """Cooldown timing after break detection."""

    def test_cooldown_active_after_break(self):
        """in_cooldown() returns True immediately after a break."""
        det = CUSUMDetector(CUSUMConfig(threshold=3.0, drift=0.5, cooldown_seconds=300))
        _feed(det, [50.0] * 10)
        # Force a break with large shift
        results = _feed(det, [70.0] * 20)
        assert any(results), "Should detect break"
        assert det.in_cooldown(), "Should be in cooldown after break"

    def test_cooldown_expires(self):
        """in_cooldown() returns False after cooldown_seconds elapse."""
        det = CUSUMDetector(CUSUMConfig(threshold=3.0, drift=0.5, cooldown_seconds=10))
        _feed(det, [50.0] * 10)
        _feed(det, [70.0] * 20)
        assert det.in_cooldown()

        # Monkeypatch time.monotonic to advance past cooldown
        original_time = det._last_break_time
        assert original_time is not None
        with patch("time.monotonic", return_value=original_time + 11.0):
            assert not det.in_cooldown(), "Cooldown should expire after configured seconds"

    def test_no_cooldown_without_break(self):
        """in_cooldown() returns False when no break has ever been detected."""
        det = CUSUMDetector()
        assert not det.in_cooldown()
        _feed(det, [50.0] * 50)
        assert not det.in_cooldown()

    def test_reset_clears_cooldown(self):
        """reset() clears cooldown state."""
        det = CUSUMDetector(CUSUMConfig(threshold=3.0, drift=0.5, cooldown_seconds=300))
        _feed(det, [50.0] * 10)
        _feed(det, [70.0] * 20)
        assert det.in_cooldown()

        det.reset()
        assert not det.in_cooldown()
        assert det.observation_count == 0
        assert det.running_mean is None
        assert det.pos_statistic == 0.0
        assert det.neg_statistic == 0.0


class TestCUSUMIntrospection:
    """Property accessors for monitoring/debugging."""

    def test_observation_count(self):
        det = CUSUMDetector()
        assert det.observation_count == 0
        _feed(det, [1.0, 2.0, 3.0])
        assert det.observation_count == 3

    def test_running_mean_converges(self):
        det = CUSUMDetector()
        assert det.running_mean is None
        _feed(det, [10.0] * 10)
        assert det.running_mean == pytest.approx(10.0)

    def test_first_observation_sets_mean(self):
        det = CUSUMDetector()
        result = det.update(42.0)
        assert not result  # No break on first observation
        assert det.running_mean == pytest.approx(42.0)
        assert det.observation_count == 1
