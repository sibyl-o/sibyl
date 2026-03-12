"""Tests for RelativeValueSignal — composite cross-venue routing signal."""

from __future__ import annotations

import numpy as np
import pytest

from sibyl.execution.relative_value_signal import (
    RelativeValueSignal,
    RVSignalConfig,
)


# ---- Config ----


class TestRVSignalConfig:
    def test_defaults(self) -> None:
        c = RVSignalConfig()
        assert c.hasbrouck_weight == 0.4
        assert c.latency_arb_weight == 0.3
        assert c.mean_rev_weight == 0.3
        assert c.signal_threshold == 0.1

    def test_zero_weights_raises(self) -> None:
        with pytest.raises(ValueError, match="non-zero"):
            RVSignalConfig(hasbrouck_weight=0.0, latency_arb_weight=0.0, mean_rev_weight=0.0)

    def test_negative_threshold_raises(self) -> None:
        with pytest.raises(ValueError, match="signal_threshold"):
            RVSignalConfig(signal_threshold=-0.1)


# ---- Compute ----


class TestCompute:
    def test_neutral_inputs_near_zero(self) -> None:
        """All-neutral inputs → signal ≈ 0."""
        rv = RelativeValueSignal()
        sig = rv.compute(hasbrouck_is=0.5, latency_arb_bps=0.0, mean_rev_z=0.0)
        assert abs(sig) < 1e-10

    def test_venue_a_dominant(self) -> None:
        """All signals favor venue A → positive signal."""
        rv = RelativeValueSignal()
        sig = rv.compute(hasbrouck_is=0.9, latency_arb_bps=50.0, mean_rev_z=1.5)
        assert sig > 0

    def test_venue_b_dominant(self) -> None:
        """All signals favor venue B → negative signal."""
        rv = RelativeValueSignal()
        sig = rv.compute(hasbrouck_is=0.1, latency_arb_bps=-50.0, mean_rev_z=-1.5)
        assert sig < 0

    def test_extreme_inputs_clamped(self) -> None:
        """Extreme inputs should be clipped to [-1, 1]."""
        rv = RelativeValueSignal()
        sig = rv.compute(hasbrouck_is=1.0, latency_arb_bps=10000.0, mean_rev_z=100.0)
        assert -1.0 <= sig <= 1.0

    def test_extreme_negative_clamped(self) -> None:
        rv = RelativeValueSignal()
        sig = rv.compute(hasbrouck_is=0.0, latency_arb_bps=-10000.0, mean_rev_z=-100.0)
        assert -1.0 <= sig <= 1.0

    def test_custom_weights(self) -> None:
        """Custom weights change the signal magnitude."""
        # Only Hasbrouck matters
        config = RVSignalConfig(
            hasbrouck_weight=1.0, latency_arb_weight=0.0, mean_rev_weight=0.0
        )
        rv = RelativeValueSignal(config)
        sig = rv.compute(hasbrouck_is=0.8, latency_arb_bps=100.0, mean_rev_z=2.0)
        # Should only reflect Hasbrouck: 2 * (0.8 - 0.5) = 0.6
        expected = 1.0 * (2.0 * (0.8 - 0.5))
        assert abs(sig - expected) < 1e-10

    def test_hasbrouck_center(self) -> None:
        """IS=0.5 contributes zero to signal."""
        config = RVSignalConfig(
            hasbrouck_weight=1.0, latency_arb_weight=0.0, mean_rev_weight=0.0
        )
        rv = RelativeValueSignal(config)
        sig = rv.compute(hasbrouck_is=0.5)
        assert abs(sig) < 1e-10

    def test_tanh_normalization(self) -> None:
        """Latency arb component uses tanh(bps/100) for normalization."""
        config = RVSignalConfig(
            hasbrouck_weight=0.0, latency_arb_weight=1.0, mean_rev_weight=0.0
        )
        rv = RelativeValueSignal(config)
        sig = rv.compute(latency_arb_bps=100.0)
        expected = float(np.tanh(100.0 / 100.0))
        assert abs(sig - expected) < 1e-10


# ---- Venue Preference ----


class TestVenuePreference:
    def test_neutral_below_threshold(self) -> None:
        rv = RelativeValueSignal()
        assert rv.get_venue_preference(0.05) == "neutral"

    def test_venue_a_above_threshold(self) -> None:
        rv = RelativeValueSignal()
        assert rv.get_venue_preference(0.3) == "venue_a"

    def test_venue_b_above_threshold(self) -> None:
        rv = RelativeValueSignal()
        assert rv.get_venue_preference(-0.3) == "venue_b"

    def test_exactly_at_threshold_neutral(self) -> None:
        config = RVSignalConfig(signal_threshold=0.2)
        rv = RelativeValueSignal(config)
        # |0.1| < 0.2 → neutral
        assert rv.get_venue_preference(0.1) == "neutral"

    def test_zero_threshold_everything_acts(self) -> None:
        """With threshold=0.0, any non-zero signal has preference."""
        config = RVSignalConfig(signal_threshold=0.0)
        rv = RelativeValueSignal(config)
        assert rv.get_venue_preference(0.001) == "venue_a"
        assert rv.get_venue_preference(-0.001) == "venue_b"
        assert rv.get_venue_preference(0.0) == "neutral"

    def test_end_to_end(self) -> None:
        """Full pipeline: compute → get_venue_preference."""
        rv = RelativeValueSignal()
        sig = rv.compute(hasbrouck_is=0.8, latency_arb_bps=30.0, mean_rev_z=0.5)
        pref = rv.get_venue_preference(sig)
        assert pref == "venue_a"
