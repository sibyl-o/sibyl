"""Tests for PriceHistoryTracker and PriceStats."""

from __future__ import annotations

import math
from datetime import UTC, datetime, timedelta

import pytest

from sibyl.execution.price_history import (
    PriceHistoryTracker,
    PriceObservation,
    PriceStats,
)

# ------------------------------------------------------------------
# PriceStats frozen dataclass
# ------------------------------------------------------------------


class TestPriceStats:
    """PriceStats is a frozen, slotted value object."""

    def test_frozen(self):
        stats = PriceStats(
            mean=50.0,
            std=5.0,
            z_score=1.0,
            velocity=2.0,
            acceleration=0.5,
            observation_count=10,
        )
        with pytest.raises(AttributeError):
            stats.mean = 99.0  # type: ignore[misc]

    def test_slots(self):
        assert hasattr(PriceStats, "__slots__")

    def test_fields(self):
        stats = PriceStats(
            mean=50.0,
            std=5.0,
            z_score=None,
            velocity=None,
            acceleration=None,
            observation_count=3,
        )
        assert stats.mean == 50.0
        assert stats.std == 5.0
        assert stats.z_score is None
        assert stats.velocity is None
        assert stats.acceleration is None
        assert stats.observation_count == 3


# ------------------------------------------------------------------
# PriceObservation named tuple
# ------------------------------------------------------------------


class TestPriceObservation:
    def test_fields(self):
        ts = datetime(2026, 1, 1, tzinfo=UTC)
        obs = PriceObservation(timestamp=ts, price_cents=50, volume=100)
        assert obs.timestamp == ts
        assert obs.price_cents == 50
        assert obs.volume == 100

    def test_tuple_unpacking(self):
        ts = datetime(2026, 1, 1, tzinfo=UTC)
        t, p, v = PriceObservation(ts, 42, 10)
        assert t == ts
        assert p == 42
        assert v == 10


# ------------------------------------------------------------------
# Constructor validation
# ------------------------------------------------------------------


class TestTrackerInit:
    def test_default_params(self):
        tracker = PriceHistoryTracker()
        assert tracker._lookback_window == 50
        assert tracker._velocity_lookback == 5
        assert tracker._min_observations == 2

    def test_custom_params(self):
        tracker = PriceHistoryTracker(
            lookback_window=100,
            velocity_lookback=10,
            min_observations=5,
        )
        assert tracker._lookback_window == 100
        assert tracker._velocity_lookback == 10
        assert tracker._min_observations == 5

    def test_lookback_window_zero_raises(self):
        with pytest.raises(ValueError, match="lookback_window"):
            PriceHistoryTracker(lookback_window=0)

    def test_velocity_lookback_zero_raises(self):
        with pytest.raises(ValueError, match="velocity_lookback"):
            PriceHistoryTracker(velocity_lookback=0)

    def test_min_observations_one_raises(self):
        with pytest.raises(ValueError, match="min_observations"):
            PriceHistoryTracker(min_observations=1)


# ------------------------------------------------------------------
# record + get_stats basics
# ------------------------------------------------------------------


class TestRecordAndStats:
    def test_record_creates_buffer(self):
        tracker = PriceHistoryTracker()
        tracker.record("C1", 50)
        assert "C1" in tracker.contract_ids

    def test_stats_none_when_unknown_contract(self):
        tracker = PriceHistoryTracker()
        assert tracker.get_stats("UNKNOWN") is None

    def test_stats_none_below_min_observations(self):
        tracker = PriceHistoryTracker(min_observations=3)
        tracker.record("C1", 50)
        tracker.record("C1", 55)
        assert tracker.get_stats("C1") is None

    def test_stats_available_at_min_observations(self):
        tracker = PriceHistoryTracker(min_observations=2)
        tracker.record("C1", 40)
        tracker.record("C1", 60)
        stats = tracker.get_stats("C1")
        assert stats is not None
        assert stats.observation_count == 2

    def test_mean_computation(self):
        tracker = PriceHistoryTracker()
        for p in [40, 50, 60]:
            tracker.record("C1", p)
        stats = tracker.get_stats("C1")
        assert stats is not None
        assert stats.mean == 50.0

    def test_population_std_dev(self):
        """Population std: sqrt(sum((x-mean)^2) / n), NOT / (n-1)."""
        tracker = PriceHistoryTracker()
        prices = [40, 50, 60]
        for p in prices:
            tracker.record("C1", p)
        stats = tracker.get_stats("C1")
        assert stats is not None
        # mean=50, deviations: -10, 0, +10 => variance=(100+0+100)/3 = 66.67
        expected_std = math.sqrt(200.0 / 3.0)
        assert abs(stats.std - expected_std) < 1e-9

    def test_observation_count(self):
        tracker = PriceHistoryTracker()
        for i in range(10):
            tracker.record("C1", 50 + i)
        stats = tracker.get_stats("C1")
        assert stats is not None
        assert stats.observation_count == 10


# ------------------------------------------------------------------
# Z-score
# ------------------------------------------------------------------


class TestZScore:
    def test_z_score_basic(self):
        """z = (current - mean) / std."""
        tracker = PriceHistoryTracker()
        # 10 obs at 50, then one at 60
        for _ in range(10):
            tracker.record("C1", 50)
        tracker.record("C1", 60)
        stats = tracker.get_stats("C1")
        assert stats is not None
        # mean = (50*10 + 60)/11 = 50.909..., std = population std
        prices = [50] * 10 + [60]
        n = 11
        mean = sum(prices) / n
        var = sum((x - mean) ** 2 for x in prices) / n
        std = math.sqrt(var)
        expected_z = (60 - mean) / std
        assert abs(stats.z_score - expected_z) < 1e-9

    def test_z_score_none_when_zero_std(self):
        """All same prices => std < 1e-9 => z_score is None."""
        tracker = PriceHistoryTracker()
        for _ in range(5):
            tracker.record("C1", 50)
        stats = tracker.get_stats("C1")
        assert stats is not None
        assert stats.z_score is None

    def test_z_score_negative(self):
        """Current below mean => negative z."""
        tracker = PriceHistoryTracker()
        for _ in range(10):
            tracker.record("C1", 50)
        tracker.record("C1", 40)
        stats = tracker.get_stats("C1")
        assert stats is not None
        assert stats.z_score is not None
        assert stats.z_score < 0


# ------------------------------------------------------------------
# Velocity and acceleration
# ------------------------------------------------------------------


class TestVelocityAcceleration:
    def test_velocity_none_when_insufficient_data(self):
        """Need velocity_lookback + 1 prices for velocity."""
        tracker = PriceHistoryTracker(velocity_lookback=5)
        for i in range(5):  # only 5, need 6
            tracker.record("C1", 50 + i)
        stats = tracker.get_stats("C1")
        assert stats is not None
        assert stats.velocity is None

    def test_velocity_at_minimum_data(self):
        """Exactly velocity_lookback + 1 prices => velocity available."""
        tracker = PriceHistoryTracker(velocity_lookback=5)
        prices = [10, 20, 30, 40, 50, 60]  # 6 prices, lookback=5
        for p in prices:
            tracker.record("C1", p)
        stats = tracker.get_stats("C1")
        assert stats is not None
        # velocity = prices[-1] - prices[-1 - 5] = 60 - 10 = 50
        assert stats.velocity == 50.0

    def test_acceleration_none_when_insufficient_data(self):
        """Need velocity_lookback + 2 prices for acceleration."""
        tracker = PriceHistoryTracker(velocity_lookback=5)
        prices = [10, 20, 30, 40, 50, 60]  # 6 prices, need 7 for accel
        for p in prices:
            tracker.record("C1", p)
        stats = tracker.get_stats("C1")
        assert stats is not None
        assert stats.acceleration is None

    def test_acceleration_at_minimum_data(self):
        """Exactly velocity_lookback + 2 prices => acceleration available."""
        tracker = PriceHistoryTracker(velocity_lookback=5)
        prices = [10, 20, 30, 40, 50, 60, 70]  # 7 prices
        for p in prices:
            tracker.record("C1", p)
        stats = tracker.get_stats("C1")
        assert stats is not None
        # current_velocity = 70 - 20 = 50
        # prev_velocity = 60 - 10 = 50
        # acceleration = 50 - 50 = 0
        assert stats.acceleration == 0.0

    def test_acceleration_nonzero(self):
        """Acceleration detects change in velocity."""
        tracker = PriceHistoryTracker(velocity_lookback=2)
        # prices: [10, 20, 30, 50] (accelerating)
        prices = [10, 20, 30, 50]
        for p in prices:
            tracker.record("C1", p)
        stats = tracker.get_stats("C1")
        assert stats is not None
        # current_velocity = prices[-1] - prices[-3] = 50 - 20 = 30
        # prev_velocity = prices[-2] - prices[-4] = 30 - 10 = 20
        # acceleration = 30 - 20 = 10
        assert stats.velocity == 30.0
        assert stats.acceleration == 10.0

    def test_velocity_with_custom_lookback(self):
        tracker = PriceHistoryTracker(velocity_lookback=2)
        prices = [10, 20, 35]
        for p in prices:
            tracker.record("C1", p)
        stats = tracker.get_stats("C1")
        assert stats is not None
        # velocity = 35 - 10 = 25
        assert stats.velocity == 25.0


# ------------------------------------------------------------------
# Ring buffer overflow
# ------------------------------------------------------------------


class TestRingBuffer:
    def test_maxlen_enforced(self):
        tracker = PriceHistoryTracker(lookback_window=5)
        for i in range(10):
            tracker.record("C1", 50 + i)
        history = tracker.get_history("C1")
        assert len(history) == 5
        # Oldest kept should be price 55 (indices 5-9 survive)
        assert history[0].price_cents == 55
        assert history[-1].price_cents == 59

    def test_stats_reflect_window(self):
        tracker = PriceHistoryTracker(lookback_window=3)
        for p in [10, 20, 30, 40, 50]:
            tracker.record("C1", p)
        stats = tracker.get_stats("C1")
        assert stats is not None
        # Only last 3: [30, 40, 50]
        assert stats.mean == 40.0
        assert stats.observation_count == 3


# ------------------------------------------------------------------
# get_history
# ------------------------------------------------------------------


class TestGetHistory:
    def test_empty_for_unknown(self):
        tracker = PriceHistoryTracker()
        assert tracker.get_history("UNKNOWN") == []

    def test_returns_copy_not_deque(self):
        tracker = PriceHistoryTracker()
        tracker.record("C1", 50)
        history = tracker.get_history("C1")
        assert isinstance(history, list)
        # Mutating the returned list should not affect internal state
        history.clear()
        assert len(tracker.get_history("C1")) == 1

    def test_preserves_order(self):
        tracker = PriceHistoryTracker()
        tracker.record("C1", 10)
        tracker.record("C1", 20)
        tracker.record("C1", 30)
        history = tracker.get_history("C1")
        assert [obs.price_cents for obs in history] == [10, 20, 30]


# ------------------------------------------------------------------
# contract_ids property
# ------------------------------------------------------------------


class TestContractIds:
    def test_empty_initially(self):
        tracker = PriceHistoryTracker()
        assert tracker.contract_ids == set()

    def test_tracks_multiple(self):
        tracker = PriceHistoryTracker()
        tracker.record("C1", 50)
        tracker.record("C2", 60)
        assert tracker.contract_ids == {"C1", "C2"}

    def test_returns_set_copy(self):
        tracker = PriceHistoryTracker()
        tracker.record("C1", 50)
        ids = tracker.contract_ids
        ids.add("C99")
        assert "C99" not in tracker.contract_ids


# ------------------------------------------------------------------
# clear
# ------------------------------------------------------------------


class TestClear:
    def test_clear_removes_contract(self):
        tracker = PriceHistoryTracker()
        tracker.record("C1", 50)
        tracker.record("C1", 60)
        tracker.clear("C1")
        assert "C1" not in tracker.contract_ids
        assert tracker.get_stats("C1") is None
        assert tracker.get_history("C1") == []

    def test_clear_unknown_is_noop(self):
        tracker = PriceHistoryTracker()
        tracker.clear("NONEXISTENT")  # should not raise


# ------------------------------------------------------------------
# Timestamps
# ------------------------------------------------------------------


class TestTimestamps:
    def test_explicit_timestamp_preserved(self):
        tracker = PriceHistoryTracker()
        ts = datetime(2026, 6, 15, 12, 0, 0, tzinfo=UTC)
        tracker.record("C1", 50, timestamp=ts)
        history = tracker.get_history("C1")
        assert history[0].timestamp == ts

    def test_auto_timestamp_is_utc(self):
        tracker = PriceHistoryTracker()
        before = datetime.now(UTC)
        tracker.record("C1", 50)
        after = datetime.now(UTC)
        ts = tracker.get_history("C1")[0].timestamp
        assert ts.tzinfo is not None
        assert before <= ts <= after

    def test_timestamps_ordered(self):
        tracker = PriceHistoryTracker()
        t1 = datetime(2026, 1, 1, tzinfo=UTC)
        t2 = t1 + timedelta(hours=1)
        tracker.record("C1", 50, timestamp=t1)
        tracker.record("C1", 55, timestamp=t2)
        history = tracker.get_history("C1")
        assert history[0].timestamp < history[1].timestamp


# ------------------------------------------------------------------
# Volume
# ------------------------------------------------------------------


class TestVolume:
    def test_default_volume_zero(self):
        tracker = PriceHistoryTracker()
        tracker.record("C1", 50)
        assert tracker.get_history("C1")[0].volume == 0

    def test_volume_recorded(self):
        tracker = PriceHistoryTracker()
        tracker.record("C1", 50, volume=1000)
        assert tracker.get_history("C1")[0].volume == 1000


# ------------------------------------------------------------------
# Multi-contract isolation
# ------------------------------------------------------------------


class TestMultiContract:
    def test_independent_buffers(self):
        tracker = PriceHistoryTracker()
        tracker.record("C1", 40)
        tracker.record("C1", 60)
        tracker.record("C2", 70)
        tracker.record("C2", 80)
        s1 = tracker.get_stats("C1")
        s2 = tracker.get_stats("C2")
        assert s1 is not None and s2 is not None
        assert s1.mean == 50.0
        assert s2.mean == 75.0

    def test_clear_one_preserves_other(self):
        tracker = PriceHistoryTracker()
        tracker.record("C1", 50)
        tracker.record("C1", 60)
        tracker.record("C2", 70)
        tracker.record("C2", 80)
        tracker.clear("C1")
        assert tracker.get_stats("C1") is None
        assert tracker.get_stats("C2") is not None
