"""Tests for per-exchange rolling latency tracker."""

from __future__ import annotations

import json
import tempfile
from pathlib import Path

import pytest

from sibyl.execution.latency_tracker import LatencyConfig, LatencyTracker

# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------


@pytest.fixture()
def default_tracker() -> LatencyTracker:
    """Tracker with default config."""
    return LatencyTracker()


@pytest.fixture()
def small_window() -> LatencyTracker:
    """Tracker with a small window for ring-buffer tests."""
    return LatencyTracker(LatencyConfig(window=5))


# ---------------------------------------------------------------------------
# Config validation
# ---------------------------------------------------------------------------


class TestConfigValidation:
    """LatencyConfig rejects invalid parameters."""

    def test_zero_window_raises(self) -> None:
        with pytest.raises(ValueError, match="window must be >= 1"):
            LatencyConfig(window=0)

    def test_negative_window_raises(self) -> None:
        with pytest.raises(ValueError, match="window must be >= 1"):
            LatencyConfig(window=-5)

    def test_negative_cost_multiplier_raises(self) -> None:
        with pytest.raises(ValueError, match="cost_multiplier_bps must be >= 0"):
            LatencyConfig(cost_multiplier_bps=-0.1)

    def test_zero_threshold_raises(self) -> None:
        with pytest.raises(ValueError, match="high_latency_threshold_ms must be > 0"):
            LatencyConfig(high_latency_threshold_ms=0.0)

    def test_negative_threshold_raises(self) -> None:
        with pytest.raises(ValueError, match="high_latency_threshold_ms must be > 0"):
            LatencyConfig(high_latency_threshold_ms=-100.0)

    def test_valid_config_accepted(self) -> None:
        cfg = LatencyConfig(window=50, cost_multiplier_bps=1.0, high_latency_threshold_ms=200.0)
        assert cfg.window == 50
        assert cfg.cost_multiplier_bps == 1.0
        assert cfg.high_latency_threshold_ms == 200.0

    def test_zero_cost_multiplier_accepted(self) -> None:
        cfg = LatencyConfig(cost_multiplier_bps=0.0)
        assert cfg.cost_multiplier_bps == 0.0


# ---------------------------------------------------------------------------
# Record: single observation, multiple exchanges, window overflow
# ---------------------------------------------------------------------------


class TestRecord:
    """Recording latency observations."""

    def test_single_observation(self, default_tracker: LatencyTracker) -> None:
        """Single observation is stored but stats require >= 2."""
        default_tracker.record("kalshi", 50.0)
        assert default_tracker.get_stats("kalshi") is None

    def test_two_observations_yield_stats(self, default_tracker: LatencyTracker) -> None:
        """Two observations are enough for stats."""
        default_tracker.record("kalshi", 50.0)
        default_tracker.record("kalshi", 100.0)
        stats = default_tracker.get_stats("kalshi")
        assert stats is not None
        assert stats.count == 2

    def test_multiple_exchanges(self, default_tracker: LatencyTracker) -> None:
        """Observations are tracked per exchange independently."""
        default_tracker.record("kalshi", 50.0)
        default_tracker.record("kalshi", 100.0)
        default_tracker.record("polymarket", 200.0)
        default_tracker.record("polymarket", 300.0)

        kalshi_stats = default_tracker.get_stats("kalshi")
        poly_stats = default_tracker.get_stats("polymarket")
        assert kalshi_stats is not None
        assert poly_stats is not None
        assert kalshi_stats.exchange == "kalshi"
        assert poly_stats.exchange == "polymarket"
        assert kalshi_stats.mean_ms < poly_stats.mean_ms

    def test_window_overflow_drops_oldest(self, small_window: LatencyTracker) -> None:
        """Ring buffer evicts oldest entries when window exceeded."""
        # Fill window=5 with values 10, 20, 30, 40, 50
        for v in [10.0, 20.0, 30.0, 40.0, 50.0]:
            small_window.record("ex", v)
        stats_before = small_window.get_stats("ex")
        assert stats_before is not None
        assert stats_before.count == 5
        assert stats_before.mean_ms == pytest.approx(30.0)

        # Add 100.0, pushing out 10.0 -> buffer is [20, 30, 40, 50, 100]
        small_window.record("ex", 100.0)
        stats_after = small_window.get_stats("ex")
        assert stats_after is not None
        assert stats_after.count == 5
        assert stats_after.mean_ms == pytest.approx(48.0)

    def test_negative_latency_clamped_to_zero(self, default_tracker: LatencyTracker) -> None:
        """Negative latency values are clamped to 0.0."""
        default_tracker.record("ex", -50.0)
        default_tracker.record("ex", 100.0)
        stats = default_tracker.get_stats("ex")
        assert stats is not None
        assert stats.mean_ms == pytest.approx(50.0)  # (0 + 100) / 2


# ---------------------------------------------------------------------------
# Stats: mean, median, p95, p99
# ---------------------------------------------------------------------------


class TestStats:
    """Correctness of computed statistics."""

    def test_correct_mean(self) -> None:
        tracker = LatencyTracker()
        for v in [10.0, 20.0, 30.0, 40.0, 50.0]:
            tracker.record("ex", v)
        stats = tracker.get_stats("ex")
        assert stats is not None
        assert stats.mean_ms == pytest.approx(30.0)

    def test_correct_median_odd(self) -> None:
        """Median of [10, 20, 30, 40, 50] = 30 (index 2 of 5)."""
        tracker = LatencyTracker()
        for v in [10.0, 20.0, 30.0, 40.0, 50.0]:
            tracker.record("ex", v)
        stats = tracker.get_stats("ex")
        assert stats is not None
        assert stats.median_ms == pytest.approx(30.0)

    def test_correct_median_even(self) -> None:
        """Median of [10, 20, 30, 40] = sorted[2] = 30 (index n//2 = 2)."""
        tracker = LatencyTracker()
        for v in [10.0, 20.0, 30.0, 40.0]:
            tracker.record("ex", v)
        stats = tracker.get_stats("ex")
        assert stats is not None
        assert stats.median_ms == pytest.approx(30.0)

    def test_correct_p95(self) -> None:
        """p95 of 100 values [1..100] = sorted[95] = 96."""
        tracker = LatencyTracker()
        for v in range(1, 101):
            tracker.record("ex", float(v))
        stats = tracker.get_stats("ex")
        assert stats is not None
        assert stats.p95_ms == pytest.approx(96.0)

    def test_correct_p99(self) -> None:
        """p99 of 100 values [1..100] = sorted[99] = 100."""
        tracker = LatencyTracker()
        for v in range(1, 101):
            tracker.record("ex", float(v))
        stats = tracker.get_stats("ex")
        assert stats is not None
        assert stats.p99_ms == pytest.approx(100.0)

    def test_none_when_empty(self, default_tracker: LatencyTracker) -> None:
        """No observations => None stats."""
        assert default_tracker.get_stats("kalshi") is None

    def test_none_with_one_observation(self, default_tracker: LatencyTracker) -> None:
        """Single observation => None (need >= 2 for meaningful percentiles)."""
        default_tracker.record("ex", 42.0)
        assert default_tracker.get_stats("ex") is None

    def test_all_same_value(self) -> None:
        """All identical values produce uniform stats."""
        tracker = LatencyTracker()
        for _ in range(10):
            tracker.record("ex", 50.0)
        stats = tracker.get_stats("ex")
        assert stats is not None
        assert stats.mean_ms == pytest.approx(50.0)
        assert stats.median_ms == pytest.approx(50.0)
        assert stats.p95_ms == pytest.approx(50.0)
        assert stats.p99_ms == pytest.approx(50.0)

    def test_stats_frozen(self) -> None:
        """LatencyStats is a frozen dataclass."""
        tracker = LatencyTracker()
        tracker.record("ex", 10.0)
        tracker.record("ex", 20.0)
        stats = tracker.get_stats("ex")
        assert stats is not None
        with pytest.raises(AttributeError):
            stats.mean_ms = 999.0  # type: ignore[misc]


# ---------------------------------------------------------------------------
# Cost estimation
# ---------------------------------------------------------------------------


class TestCostEstimation:
    """estimated_cost_bps reflects latency-driven slippage."""

    def test_cost_linear_scaling(self) -> None:
        """100ms p95 with cost_multiplier_bps=0.5 => 0.5 bps."""
        cfg = LatencyConfig(cost_multiplier_bps=0.5)
        tracker = LatencyTracker(cfg)
        for _ in range(10):
            tracker.record("ex", 100.0)
        cost = tracker.estimated_cost_bps("ex")
        # p95 = 100, cost = 0.5 * 100 / 100.0 = 0.5
        assert cost == pytest.approx(0.5)

    def test_cost_zero_latency(self) -> None:
        """Zero latency => zero cost."""
        tracker = LatencyTracker()
        for _ in range(10):
            tracker.record("ex", 0.0)
        cost = tracker.estimated_cost_bps("ex")
        assert cost == pytest.approx(0.0)

    def test_cost_high_latency(self) -> None:
        """500ms p95 with cost_multiplier_bps=0.5 => 2.5 bps."""
        cfg = LatencyConfig(cost_multiplier_bps=0.5)
        tracker = LatencyTracker(cfg)
        for _ in range(10):
            tracker.record("ex", 500.0)
        cost = tracker.estimated_cost_bps("ex")
        assert cost == pytest.approx(2.5)

    def test_cost_unknown_exchange(self, default_tracker: LatencyTracker) -> None:
        """Unknown exchange => 0.0 cost."""
        cost = default_tracker.estimated_cost_bps("nonexistent")
        assert cost == pytest.approx(0.0)

    def test_cost_in_stats(self) -> None:
        """estimated_cost_bps matches the stats field."""
        cfg = LatencyConfig(cost_multiplier_bps=1.0)
        tracker = LatencyTracker(cfg)
        for _ in range(10):
            tracker.record("ex", 200.0)
        stats = tracker.get_stats("ex")
        assert stats is not None
        assert stats.estimated_cost_bps == pytest.approx(tracker.estimated_cost_bps("ex"))


# ---------------------------------------------------------------------------
# is_high_latency
# ---------------------------------------------------------------------------


class TestHighLatency:
    """is_high_latency flags exchanges with p95 above threshold."""

    def test_below_threshold_false(self) -> None:
        cfg = LatencyConfig(high_latency_threshold_ms=500.0)
        tracker = LatencyTracker(cfg)
        for _ in range(10):
            tracker.record("ex", 100.0)
        assert tracker.is_high_latency("ex") is False

    def test_above_threshold_true(self) -> None:
        cfg = LatencyConfig(high_latency_threshold_ms=500.0)
        tracker = LatencyTracker(cfg)
        for _ in range(10):
            tracker.record("ex", 600.0)
        assert tracker.is_high_latency("ex") is True

    def test_at_threshold_false(self) -> None:
        """p95 == threshold is not above => False."""
        cfg = LatencyConfig(high_latency_threshold_ms=500.0)
        tracker = LatencyTracker(cfg)
        for _ in range(10):
            tracker.record("ex", 500.0)
        assert tracker.is_high_latency("ex") is False

    def test_empty_exchange_false(self, default_tracker: LatencyTracker) -> None:
        """No data => not high latency."""
        assert default_tracker.is_high_latency("nonexistent") is False

    def test_single_observation_false(self, default_tracker: LatencyTracker) -> None:
        """Single obs => no stats => not high latency."""
        default_tracker.record("ex", 99999.0)
        assert default_tracker.is_high_latency("ex") is False


# ---------------------------------------------------------------------------
# get_all_stats
# ---------------------------------------------------------------------------


class TestGetAllStats:
    """get_all_stats returns dict of all exchanges with stats."""

    def test_empty_tracker(self, default_tracker: LatencyTracker) -> None:
        assert default_tracker.get_all_stats() == {}

    def test_multiple_exchanges(self) -> None:
        tracker = LatencyTracker()
        for _ in range(3):
            tracker.record("kalshi", 50.0)
            tracker.record("polymarket", 150.0)
        all_stats = tracker.get_all_stats()
        assert set(all_stats.keys()) == {"kalshi", "polymarket"}
        assert all_stats["kalshi"].exchange == "kalshi"
        assert all_stats["polymarket"].exchange == "polymarket"

    def test_excludes_single_observation_exchanges(self) -> None:
        """Exchanges with < 2 obs are excluded from get_all_stats."""
        tracker = LatencyTracker()
        tracker.record("kalshi", 50.0)  # only 1 obs
        tracker.record("polymarket", 100.0)
        tracker.record("polymarket", 200.0)  # 2 obs
        all_stats = tracker.get_all_stats()
        assert "kalshi" not in all_stats
        assert "polymarket" in all_stats


# ---------------------------------------------------------------------------
# Persistence: save/load roundtrip
# ---------------------------------------------------------------------------


class TestPersistence:
    """Save and load preserve full tracker state."""

    def test_roundtrip_with_data(self) -> None:
        tracker = LatencyTracker(LatencyConfig(window=10, cost_multiplier_bps=1.5))
        for v in [10.0, 20.0, 30.0, 40.0, 50.0]:
            tracker.record("kalshi", v)
        for v in [100.0, 200.0]:
            tracker.record("polymarket", v)

        with tempfile.TemporaryDirectory() as tmpdir:
            path = Path(tmpdir) / "latency.json"
            tracker.save(path)
            loaded = LatencyTracker.load(path)

        k_stats = loaded.get_stats("kalshi")
        p_stats = loaded.get_stats("polymarket")
        assert k_stats is not None
        assert p_stats is not None
        assert k_stats.count == 5
        assert p_stats.count == 2
        assert k_stats.mean_ms == pytest.approx(30.0)
        assert p_stats.mean_ms == pytest.approx(150.0)

    def test_roundtrip_empty(self) -> None:
        tracker = LatencyTracker(LatencyConfig(window=10))

        with tempfile.TemporaryDirectory() as tmpdir:
            path = Path(tmpdir) / "latency.json"
            tracker.save(path)
            loaded = LatencyTracker.load(path)

        assert loaded.get_all_stats() == {}

    def test_roundtrip_preserves_config(self) -> None:
        cfg = LatencyConfig(window=42, cost_multiplier_bps=2.0, high_latency_threshold_ms=250.0)
        tracker = LatencyTracker(cfg)

        with tempfile.TemporaryDirectory() as tmpdir:
            path = Path(tmpdir) / "latency.json"
            tracker.save(path)
            loaded = LatencyTracker.load(path)

        assert loaded._config.window == 42
        assert loaded._config.cost_multiplier_bps == pytest.approx(2.0)
        assert loaded._config.high_latency_threshold_ms == pytest.approx(250.0)

    def test_save_creates_parent_dirs(self) -> None:
        tracker = LatencyTracker()
        with tempfile.TemporaryDirectory() as tmpdir:
            path = Path(tmpdir) / "nested" / "dir" / "latency.json"
            tracker.save(path)
            assert path.exists()

    def test_saved_json_is_valid(self) -> None:
        tracker = LatencyTracker()
        for v in [10.0, 20.0, 30.0]:
            tracker.record("ex", v)

        with tempfile.TemporaryDirectory() as tmpdir:
            path = Path(tmpdir) / "latency.json"
            tracker.save(path)
            raw = json.loads(path.read_text())

        assert "config" in raw
        assert "buffers" in raw
        assert "ex" in raw["buffers"]
        assert len(raw["buffers"]["ex"]) == 3
