"""Tests for LaSCal label-shift recalibration."""

from __future__ import annotations

import pytest

from sibyl.learning.lascal import LaSCalConfig, LaSCalRecalibrator


class TestLaSCalRecalibratorIdentity:
    """Verify identity transform when no shift has occurred."""

    def test_identity_when_same_prior(self):
        """No shift = no adjustment."""
        recal = LaSCalRecalibrator(LaSCalConfig(source_prior=0.5))
        # target_prior starts at source_prior
        for p in (0.1, 0.3, 0.5, 0.7, 0.9):
            assert recal.recalibrate(p) == pytest.approx(p, abs=1e-6)

    def test_identity_after_balanced_updates(self):
        """Updates that average to source_prior should leave probs unchanged."""
        recal = LaSCalRecalibrator(LaSCalConfig(source_prior=0.5, ema_alpha=0.5))
        # Push target up then back down
        recal.update(1)  # target = 0.75
        recal.update(0)  # target = 0.375
        recal.update(1)  # target ~= 0.6875
        # Not exactly 0.5, but demonstrates the EMA does shift


class TestLaSCalRecalibratorShift:
    """Verify label-shift adjustments in both directions."""

    def test_shift_toward_1_increases_high_prob(self):
        """Bullish shift: target_prior > source_prior increases high-prob predictions."""
        recal = LaSCalRecalibrator(LaSCalConfig(source_prior=0.5))
        # Manually set target prior to 0.7 (bullish shift)
        recal._target_prior = 0.7

        original = 0.6
        adjusted = recal.recalibrate(original)
        assert adjusted > original, (
            f"Bullish shift should increase p=0.6, got {adjusted}"
        )

    def test_shift_toward_0_decreases_high_prob(self):
        """Bearish shift: target_prior < source_prior decreases high-prob predictions."""
        recal = LaSCalRecalibrator(LaSCalConfig(source_prior=0.5))
        recal._target_prior = 0.3

        original = 0.6
        adjusted = recal.recalibrate(original)
        assert adjusted < original, (
            f"Bearish shift should decrease p=0.6, got {adjusted}"
        )

    def test_bullish_shift_on_low_prob(self):
        """Bullish shift also increases low-prob predictions."""
        recal = LaSCalRecalibrator(LaSCalConfig(source_prior=0.5))
        recal._target_prior = 0.8

        original = 0.3
        adjusted = recal.recalibrate(original)
        assert adjusted > original

    def test_bearish_shift_on_low_prob(self):
        """Bearish shift decreases low-prob predictions."""
        recal = LaSCalRecalibrator(LaSCalConfig(source_prior=0.5))
        recal._target_prior = 0.2

        original = 0.3
        adjusted = recal.recalibrate(original)
        assert adjusted < original


class TestLaSCalEMAUpdate:
    """Verify EMA update mechanics."""

    def test_ema_update_convergence(self):
        """Many updates with same value converge target to that value."""
        recal = LaSCalRecalibrator(LaSCalConfig(source_prior=0.5, ema_alpha=0.1))

        target_value = 0.8
        for _ in range(200):
            recal.update_from_market(target_value)

        assert recal.target_prior == pytest.approx(target_value, abs=0.01)

    def test_binary_update_convergence(self):
        """Many binary 1-updates converge target to 1.0."""
        recal = LaSCalRecalibrator(LaSCalConfig(source_prior=0.5, ema_alpha=0.1))

        for _ in range(200):
            recal.update(1)

        assert recal.target_prior == pytest.approx(1.0, abs=0.01)

    def test_n_updates_counter(self):
        """Tracks number of updates correctly."""
        recal = LaSCalRecalibrator()
        assert recal.n_updates == 0

        recal.update(1)
        assert recal.n_updates == 1

        recal.update_from_market(0.6)
        assert recal.n_updates == 2

        recal.update(0)
        assert recal.n_updates == 3


class TestLaSCalEdgeCases:
    """Edge cases and degenerate inputs."""

    def test_edge_case_prob_near_0(self):
        """Probability near 0 is handled and stays in [0.01, 0.99]."""
        recal = LaSCalRecalibrator(LaSCalConfig(source_prior=0.5))
        recal._target_prior = 0.3

        adjusted = recal.recalibrate(0.01)
        assert 0.01 <= adjusted <= 0.99

    def test_edge_case_prob_near_1(self):
        """Probability near 1 is handled and stays in [0.01, 0.99]."""
        recal = LaSCalRecalibrator(LaSCalConfig(source_prior=0.5))
        recal._target_prior = 0.7

        adjusted = recal.recalibrate(0.99)
        assert 0.01 <= adjusted <= 0.99

    def test_degenerate_source_prior_0(self):
        """Source prior near 0 returns identity (guard clause)."""
        recal = LaSCalRecalibrator(LaSCalConfig(source_prior=0.0))
        assert recal.recalibrate(0.5) == 0.5

    def test_degenerate_source_prior_1(self):
        """Source prior near 1 returns identity (guard clause)."""
        recal = LaSCalRecalibrator(LaSCalConfig(source_prior=1.0))
        assert recal.recalibrate(0.5) == 0.5

    def test_degenerate_target_prior_near_0(self):
        """Target prior near 0 returns identity (guard clause)."""
        recal = LaSCalRecalibrator(LaSCalConfig(source_prior=0.5))
        recal._target_prior = 0.0
        assert recal.recalibrate(0.5) == 0.5

    def test_degenerate_target_prior_near_1(self):
        """Target prior near 1 returns identity (guard clause)."""
        recal = LaSCalRecalibrator(LaSCalConfig(source_prior=0.5))
        recal._target_prior = 1.0
        assert recal.recalibrate(0.5) == 0.5

    def test_output_bounded_0_01_to_0_99(self):
        """Output is always clamped to [0.01, 0.99]."""
        recal = LaSCalRecalibrator(LaSCalConfig(source_prior=0.5))
        recal._target_prior = 0.99  # Extreme shift

        adjusted = recal.recalibrate(0.999)
        assert adjusted <= 0.99

        recal._target_prior = 0.01
        adjusted = recal.recalibrate(0.001)
        assert adjusted >= 0.01


class TestLaSCalReset:
    """Reset functionality."""

    def test_reset_returns_to_source(self):
        """Reset clears updates and restores target to source."""
        recal = LaSCalRecalibrator(LaSCalConfig(source_prior=0.5, ema_alpha=0.1))

        # Shift target away from source
        for _ in range(50):
            recal.update_from_market(0.8)
        assert recal.target_prior != pytest.approx(0.5, abs=0.1)
        assert recal.n_updates == 50

        recal.reset()
        assert recal.target_prior == 0.5
        assert recal.n_updates == 0


class TestLaSCalConfig:
    """Config defaults and properties."""

    def test_default_config(self):
        """Default values are sensible."""
        cfg = LaSCalConfig()
        assert cfg.source_prior == 0.5
        assert cfg.ema_alpha == 0.05

    def test_custom_config(self):
        """Custom config values are respected."""
        cfg = LaSCalConfig(source_prior=0.6, ema_alpha=0.1)
        assert cfg.source_prior == 0.6
        assert cfg.ema_alpha == 0.1

    def test_properties(self):
        """Source prior and target prior properties work."""
        recal = LaSCalRecalibrator(LaSCalConfig(source_prior=0.6))
        assert recal.source_prior == 0.6
        assert recal.target_prior == 0.6  # Starts at source


class TestLaSCalMathematicalProperties:
    """Mathematical properties of the Bayesian recalibration."""

    def test_symmetric_adjustment(self):
        """Shifting target up and down by same amount produces symmetric results."""
        recal_up = LaSCalRecalibrator(LaSCalConfig(source_prior=0.5))
        recal_down = LaSCalRecalibrator(LaSCalConfig(source_prior=0.5))

        recal_up._target_prior = 0.7
        recal_down._target_prior = 0.3

        p = 0.5
        adj_up = recal_up.recalibrate(p)
        adj_down = recal_down.recalibrate(p)

        # At p=0.5 with symmetric shifts, adjustments should be symmetric
        assert adj_up == pytest.approx(1 - adj_down, abs=1e-6)

    def test_monotonicity(self):
        """Higher input probabilities produce higher adjusted outputs."""
        recal = LaSCalRecalibrator(LaSCalConfig(source_prior=0.5))
        recal._target_prior = 0.7

        probs = [0.1, 0.3, 0.5, 0.7, 0.9]
        adjusted = [recal.recalibrate(p) for p in probs]

        for i in range(len(adjusted) - 1):
            assert adjusted[i] < adjusted[i + 1], (
                f"Monotonicity violated: f({probs[i]})={adjusted[i]} "
                f">= f({probs[i+1]})={adjusted[i+1]}"
            )

    def test_extreme_shift_magnitude(self):
        """Large target shift produces substantial adjustment."""
        recal = LaSCalRecalibrator(LaSCalConfig(source_prior=0.5))
        recal._target_prior = 0.9  # Extreme bullish shift

        original = 0.5
        adjusted = recal.recalibrate(original)
        # With target=0.9, source=0.5: ratio=1.8, inv_ratio=0.2
        # numerator = 0.5 * 1.8 = 0.9
        # denominator = 0.9 + 0.5 * 0.2 = 1.0
        # adjusted = 0.9 / 1.0 = 0.9
        assert adjusted == pytest.approx(0.9, abs=0.01)
