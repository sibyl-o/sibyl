"""Property tests for technical_indicators — extracted from extractor.py.

Covers invariants that must hold across the indicator functions regardless of
input data shape.
"""

from __future__ import annotations

import math

import numpy as np
import pytest
from hypothesis import assume, given, settings
from hypothesis import strategies as st

from sibyl.domains.equities import technical_indicators as ti


# Random close-price arrays with realistic scale
price_arrays = st.lists(
    st.floats(min_value=10.0, max_value=500.0, allow_nan=False, allow_infinity=False),
    min_size=50,
    max_size=200,
).map(np.array)

# Volume arrays
volume_arrays = st.lists(
    st.integers(min_value=1000, max_value=10_000_000),
    min_size=50,
    max_size=200,
).map(lambda v: np.array(v, dtype=float))


class TestSMA:
    def test_equal_to_numpy_mean_of_window(self):
        arr = np.arange(1.0, 11.0)  # [1, 2, ..., 10]
        assert ti.sma(arr, 3) == pytest.approx(9.0)  # mean of [8, 9, 10]

    def test_none_when_too_short(self):
        assert ti.sma(np.array([1.0, 2.0]), 5) is None

    @given(price_arrays)
    @settings(max_examples=30, deadline=None)
    def test_within_input_range(self, arr):
        result = ti.sma(arr, 10)
        if result is not None:
            assert min(arr) <= result <= max(arr) + 1e-9


class TestRSI:
    def test_rsi_100_when_only_gains(self):
        arr = np.arange(1.0, 20.0)  # strictly increasing
        assert ti.rsi(arr, 14) == 100.0

    def test_rsi_below_50_for_downtrend(self):
        arr = np.arange(20.0, 1.0, -1.0)  # strictly decreasing
        result = ti.rsi(arr, 14)
        assert result is not None and result < 50

    @given(price_arrays)
    @settings(max_examples=30, deadline=None)
    def test_rsi_bounded_0_100(self, arr):
        result = ti.rsi(arr, 14)
        if result is not None:
            assert 0.0 <= result <= 100.0


class TestBollinger:
    def test_middle_equals_sma(self):
        arr = np.arange(1.0, 21.0)
        result = ti.bollinger(arr, 10, 2.0)
        assert result is not None
        upper, middle, lower = result
        # Middle band is SMA of last 10 values = mean([11,...,20]) = 15.5
        assert middle == pytest.approx(15.5)

    def test_upper_above_middle_above_lower(self):
        arr = np.random.RandomState(42).normal(100, 10, 100)
        result = ti.bollinger(arr, 20, 2.0)
        assert result is not None
        upper, middle, lower = result
        assert upper > middle > lower


class TestATR:
    def test_atr_positive(self):
        n = 30
        rng = np.random.RandomState(0)
        close = 100 + rng.normal(0, 2, n).cumsum()
        high = close + rng.uniform(0, 3, n)
        low = close - rng.uniform(0, 3, n)
        result = ti.atr(high, low, close, 14)
        assert result is not None and result > 0


class TestConsecutiveDirection:
    def test_up_streak(self):
        arr = np.array([1.0, 2.0, 3.0, 4.0])
        assert ti.consecutive_direction(arr) == 3

    def test_down_streak(self):
        arr = np.array([10.0, 9.0, 8.0, 7.0])
        assert ti.consecutive_direction(arr) == -3

    def test_broken_streak(self):
        arr = np.array([1.0, 2.0, 3.0, 2.5])  # up, up, down
        assert ti.consecutive_direction(arr) == -1


class TestWilliamsR:
    def test_range_minus100_to_0(self):
        rng = np.random.RandomState(7)
        n = 30
        close = 100 + rng.normal(0, 2, n).cumsum()
        high = close + rng.uniform(0, 3, n)
        low = close - rng.uniform(0, 3, n)
        result = ti.williams_r(high, low, close, 14)
        if result is not None:
            assert -100.0 <= result <= 0.0

    def test_none_when_flat(self):
        """Flat series → no range → None"""
        close = np.full(20, 100.0)
        result = ti.williams_r(close, close, close, 14)
        assert result is None


class TestStochastic:
    def test_range_0_100(self):
        rng = np.random.RandomState(11)
        n = 40
        close = 100 + rng.normal(0, 2, n).cumsum()
        high = close + rng.uniform(0, 3, n)
        low = close - rng.uniform(0, 3, n)
        result = ti.stochastic(high, low, close, 14, 3)
        if result is not None:
            pct_k, pct_d = result
            assert 0.0 <= pct_k <= 100.0
            assert 0.0 <= pct_d <= 100.0


class TestMACD:
    def test_macd_positive_for_rising_trend(self):
        """In an uptrend, MACD line should be positive (fast EMA > slow EMA)."""
        arr = np.arange(1.0, 100.0) ** 1.1  # accelerating trend
        macd_line, signal = ti.macd(arr)
        assert macd_line is not None and signal is not None
        assert macd_line > 0  # momentum positive

    def test_none_when_too_short(self):
        arr = np.arange(1.0, 20.0)  # less than slow=26
        macd_line, signal = ti.macd(arr)
        assert macd_line is None and signal is None


class TestEMA:
    def test_first_period_values_are_nan(self):
        arr = np.arange(1.0, 21.0)
        result = ti.ema(arr, 5)
        assert result is not None
        assert math.isnan(result[0])
        assert math.isnan(result[3])  # period-2
        # ema[period-1] = SMA of first `period` values
        assert result[4] == pytest.approx(np.mean(arr[:5]))

    def test_converges_toward_constant(self):
        arr = np.concatenate([np.arange(10.0), np.full(50, 100.0)])
        result = ti.ema(arr, 5)
        assert result is not None
        # After many periods of constant 100, EMA should be very close to 100
        assert result[-1] == pytest.approx(100.0, rel=0.01)
