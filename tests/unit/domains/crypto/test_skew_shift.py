"""Tests for SkewShiftTracker."""

from __future__ import annotations

import numpy as np
import pytest

from sibyl.domains.crypto.skew_shift import (
    SkewShiftConfig,
    SkewShiftSignal,
    SkewShiftTracker,
)


# ------------------------------------------------------------------ #
# Config
# ------------------------------------------------------------------ #


class TestConfig:
    """Tests for SkewShiftConfig defaults and immutability."""

    def test_defaults(self) -> None:
        cfg = SkewShiftConfig()
        assert cfg.lookback_periods == 20
        assert cfg.zscore_window == 60
        assert cfg.otm_delta == 0.25
        assert cfg.skew_ema_halflife == 5
        assert cfg.hedging_threshold == 1.5

    def test_custom_values(self) -> None:
        cfg = SkewShiftConfig(lookback_periods=30, hedging_threshold=2.0)
        assert cfg.lookback_periods == 30
        assert cfg.hedging_threshold == 2.0

    def test_frozen(self) -> None:
        cfg = SkewShiftConfig()
        with pytest.raises(AttributeError):
            cfg.lookback_periods = 99  # type: ignore[misc]


# ------------------------------------------------------------------ #
# Signal dataclass
# ------------------------------------------------------------------ #


class TestSignal:
    """Tests for SkewShiftSignal defaults and mutability."""

    def test_defaults(self) -> None:
        sig = SkewShiftSignal()
        assert sig.skew_level == 0.0
        assert sig.skew_change == 0.0
        assert sig.skew_zscore == 0.0
        assert sig.hedging_demand_proxy == 0.5
        assert sig.is_elevated is False
        assert sig.direction == "normal"

    def test_mutable(self) -> None:
        sig = SkewShiftSignal()
        sig.skew_level = 0.1
        assert sig.skew_level == 0.1


# ------------------------------------------------------------------ #
# compute()
# ------------------------------------------------------------------ #


class TestCompute:
    """Tests for the main compute method."""

    def test_normal_positive_skew(self) -> None:
        tracker = SkewShiftTracker()
        put_ivs = np.array([0.35, 0.38, 0.40])
        call_ivs = np.array([0.28, 0.27, 0.26])
        signal = tracker.compute(put_ivs, call_ivs)
        assert signal.skew_level > 0
        assert signal.direction == "normal"

    def test_elevated_skew_with_history(self) -> None:
        tracker = SkewShiftTracker(SkewShiftConfig(hedging_threshold=1.0))
        put_ivs = np.array([0.50, 0.55])
        call_ivs = np.array([0.20, 0.22])
        # History with much lower skew values
        history = np.array([0.02, 0.03, 0.02, 0.03, 0.02, 0.03] * 10)
        signal = tracker.compute(put_ivs, call_ivs, history)
        assert signal.is_elevated is True
        assert signal.direction == "hedging_up"

    def test_negative_skew(self) -> None:
        tracker = SkewShiftTracker()
        put_ivs = np.array([0.20, 0.22])
        call_ivs = np.array([0.35, 0.38])
        signal = tracker.compute(put_ivs, call_ivs)
        assert signal.skew_level < 0

    def test_with_history_provides_zscore(self) -> None:
        tracker = SkewShiftTracker()
        put_ivs = np.array([0.35, 0.38])
        call_ivs = np.array([0.28, 0.27])
        history = np.array([0.05, 0.06, 0.07, 0.08, 0.09])
        signal = tracker.compute(put_ivs, call_ivs, history)
        assert signal.skew_zscore != 0.0

    def test_without_history_zscore_is_zero(self) -> None:
        tracker = SkewShiftTracker()
        put_ivs = np.array([0.35, 0.38])
        call_ivs = np.array([0.28, 0.27])
        signal = tracker.compute(put_ivs, call_ivs)
        assert signal.skew_zscore == 0.0
        assert signal.hedging_demand_proxy == 0.5

    def test_hedging_down_direction(self) -> None:
        tracker = SkewShiftTracker(SkewShiftConfig(hedging_threshold=1.0))
        # Current skew is very low (negative)
        put_ivs = np.array([0.10, 0.12])
        call_ivs = np.array([0.35, 0.38])
        # History has much higher skew values
        history = np.array([0.20, 0.22, 0.21, 0.19, 0.20] * 12)
        signal = tracker.compute(put_ivs, call_ivs, history)
        assert signal.is_elevated is True
        assert signal.direction == "hedging_down"


# ------------------------------------------------------------------ #
# extract_features()
# ------------------------------------------------------------------ #


class TestExtractFeatures:
    """Tests for the extract_features convenience method."""

    def test_correct_keys(self) -> None:
        tracker = SkewShiftTracker()
        put_ivs = np.array([0.35, 0.38])
        call_ivs = np.array([0.28, 0.27])
        features = tracker.extract_features(put_ivs, call_ivs)
        expected_keys = {
            "skew_level",
            "skew_change",
            "skew_zscore",
            "skew_hedging_demand",
            "skew_is_elevated",
            "skew_direction_up",
            "skew_direction_down",
        }
        assert set(features.keys()) == expected_keys

    def test_values_are_floats(self) -> None:
        tracker = SkewShiftTracker()
        put_ivs = np.array([0.35, 0.38])
        call_ivs = np.array([0.28, 0.27])
        features = tracker.extract_features(put_ivs, call_ivs)
        for v in features.values():
            assert isinstance(v, float)


# ------------------------------------------------------------------ #
# _compute_skew()
# ------------------------------------------------------------------ #


class TestComputeSkew:
    """Tests for the _compute_skew helper."""

    def test_basic_positive_skew(self) -> None:
        tracker = SkewShiftTracker()
        skew = tracker._compute_skew(np.array([0.4]), np.array([0.3]))
        assert pytest.approx(skew, abs=1e-10) == 0.1

    def test_symmetric_ivs(self) -> None:
        tracker = SkewShiftTracker()
        skew = tracker._compute_skew(np.array([0.3, 0.3]), np.array([0.3, 0.3]))
        assert pytest.approx(skew, abs=1e-10) == 0.0

    def test_asymmetric_arrays(self) -> None:
        tracker = SkewShiftTracker()
        # Different lengths are valid — we take mean of each
        skew = tracker._compute_skew(
            np.array([0.40, 0.42, 0.44]),
            np.array([0.30]),
        )
        # mean put = 0.42, mean call = 0.30 => skew = 0.12
        assert pytest.approx(skew, abs=1e-10) == 0.12


# ------------------------------------------------------------------ #
# _compute_change()
# ------------------------------------------------------------------ #


class TestChange:
    """Tests for _compute_change."""

    def test_increase(self) -> None:
        tracker = SkewShiftTracker()
        change = tracker._compute_change(0.10, np.array([0.05, 0.06, 0.07]))
        assert pytest.approx(change) == 0.03  # 0.10 - 0.07

    def test_decrease(self) -> None:
        tracker = SkewShiftTracker()
        change = tracker._compute_change(0.02, np.array([0.05, 0.06, 0.07]))
        assert pytest.approx(change) == -0.05  # 0.02 - 0.07

    def test_no_history(self) -> None:
        tracker = SkewShiftTracker()
        change = tracker._compute_change(0.10, None)
        assert change == 0.0


# ------------------------------------------------------------------ #
# _compute_zscore()
# ------------------------------------------------------------------ #


class TestZScore:
    """Tests for _compute_zscore."""

    def test_elevated_zscore(self) -> None:
        tracker = SkewShiftTracker()
        history = np.array([0.05, 0.06, 0.05, 0.06, 0.05])
        # Current skew way above history mean (~0.054)
        z = tracker._compute_zscore(0.15, history)
        assert z > 1.5

    def test_normal_zscore(self) -> None:
        tracker = SkewShiftTracker()
        history = np.array([0.05, 0.06, 0.05, 0.06, 0.05])
        # Current skew right at the mean
        z = tracker._compute_zscore(0.054, history)
        assert abs(z) < 1.0

    def test_zero_std_returns_zero(self) -> None:
        tracker = SkewShiftTracker()
        history = np.array([0.05, 0.05, 0.05, 0.05])
        z = tracker._compute_zscore(0.10, history)
        assert z == 0.0


# ------------------------------------------------------------------ #
# _compute_hedging_demand()
# ------------------------------------------------------------------ #


class TestHedgingDemand:
    """Tests for the sigmoid hedging demand transform."""

    def test_zero_zscore_gives_half(self) -> None:
        tracker = SkewShiftTracker()
        assert pytest.approx(tracker._compute_hedging_demand(0.0)) == 0.5

    def test_large_positive_approaches_one(self) -> None:
        tracker = SkewShiftTracker()
        val = tracker._compute_hedging_demand(10.0)
        assert val > 0.99

    def test_large_negative_approaches_zero(self) -> None:
        tracker = SkewShiftTracker()
        val = tracker._compute_hedging_demand(-10.0)
        assert val < 0.01

    def test_bounded_zero_to_one(self) -> None:
        tracker = SkewShiftTracker()
        for z in np.linspace(-5, 5, 50):
            val = tracker._compute_hedging_demand(float(z))
            assert 0.0 <= val <= 1.0


# ------------------------------------------------------------------ #
# Edge cases
# ------------------------------------------------------------------ #


class TestEdgeCases:
    """Tests for edge cases and degenerate inputs."""

    def test_empty_put_ivs(self) -> None:
        tracker = SkewShiftTracker()
        signal = tracker.compute(np.array([]), np.array([0.3]))
        assert signal.skew_level == 0.0
        assert signal.direction == "normal"

    def test_empty_call_ivs(self) -> None:
        tracker = SkewShiftTracker()
        signal = tracker.compute(np.array([0.3]), np.array([]))
        assert signal.skew_level == 0.0
        assert signal.direction == "normal"

    def test_single_value_arrays(self) -> None:
        tracker = SkewShiftTracker()
        signal = tracker.compute(np.array([0.40]), np.array([0.30]))
        assert pytest.approx(signal.skew_level, abs=1e-10) == 0.10

    def test_constant_history(self) -> None:
        tracker = SkewShiftTracker()
        put_ivs = np.array([0.40])
        call_ivs = np.array([0.30])
        history = np.array([0.10, 0.10, 0.10])
        signal = tracker.compute(put_ivs, call_ivs, history)
        # Z-score should be 0 because std is 0
        assert signal.skew_zscore == 0.0

    def test_empty_history_array(self) -> None:
        tracker = SkewShiftTracker()
        put_ivs = np.array([0.40])
        call_ivs = np.array([0.30])
        signal = tracker.compute(put_ivs, call_ivs, history=np.array([]))
        assert signal.skew_zscore == 0.0
        assert signal.hedging_demand_proxy == 0.5
