"""Tests for EventImpactTracker."""

from __future__ import annotations

import math
import time

import pytest

from sibyl.domains.shared.event_impact import (
    EventImpactConfig,
    EventImpactTracker,
)


class TestEventImpactConfig:
    """Validation tests for EventImpactConfig."""

    def test_defaults(self):
        cfg = EventImpactConfig()
        assert len(cfg.measurement_offsets_seconds) == 4
        assert len(cfg.measurement_labels) == 4
        assert cfg.max_events == 1000

    def test_mismatched_lengths(self):
        with pytest.raises(ValueError, match="same length"):
            EventImpactConfig(
                measurement_offsets_seconds=(0, 60),
                measurement_labels=("T+0",),
            )

    def test_max_events_zero(self):
        with pytest.raises(ValueError, match="max_events"):
            EventImpactConfig(max_events=0)


class TestEventImpactTracker:
    """Core tracker tests."""

    def test_record_event_returns_uuid(self):
        tracker = EventImpactTracker()
        eid = tracker.record_event(
            "BTC drops 5%",
            "cryptocompare",
            "crypto",
            50000.0,
        )
        assert isinstance(eid, str)
        assert len(eid) == 12

    def test_record_event_stores_event(self):
        tracker = EventImpactTracker()
        tracker.record_event("BTC drops 5%", "cryptocompare", "crypto", 50000.0)
        assert tracker.n_events == 1

    def test_t0_impact_is_zero(self):
        tracker = EventImpactTracker()
        tracker.record_event("BTC drops 5%", "cryptocompare", "crypto", 50000.0)
        events = tracker.get_events()
        assert events[0].impacts["T+0"] == 0.0

    def test_pending_horizons_are_nan(self):
        tracker = EventImpactTracker()
        tracker.record_event("Test headline", "polygon", "equities", 100.0)
        events = tracker.get_events()
        assert math.isnan(events[0].impacts["T+15m"])
        assert math.isnan(events[0].impacts["T+1h"])
        assert math.isnan(events[0].impacts["T+2h"])

    def test_n_pending(self):
        tracker = EventImpactTracker()
        tracker.record_event("Headline 1", "src", "crypto", 100.0)
        tracker.record_event("Headline 2", "src", "crypto", 100.0)
        assert tracker.n_pending == 2

    def test_update_pending_fills_elapsed(self):
        cfg = EventImpactConfig(
            measurement_offsets_seconds=(0, 1),
            measurement_labels=("T+0", "T+1s"),
        )
        tracker = EventImpactTracker(cfg)
        tracker.record_event("Test", "src", "crypto", 100.0)

        # Wait briefly for the 1-second horizon to elapse
        time.sleep(1.1)
        filled = tracker.update_pending_impacts(105.0)
        assert filled == 1

        events = tracker.get_events()
        # T+1s should be filled: (105 - 100) / 100 = 0.05
        assert abs(events[0].impacts["T+1s"] - 0.05) < 0.001
        assert tracker.n_pending == 0

    def test_update_pending_partial(self):
        """Only elapsed horizons get filled, others stay pending."""
        cfg = EventImpactConfig(
            measurement_offsets_seconds=(0, 1, 100),
            measurement_labels=("T+0", "T+1s", "T+100s"),
        )
        tracker = EventImpactTracker(cfg)
        tracker.record_event("Test", "src", "crypto", 100.0)

        time.sleep(1.1)
        filled = tracker.update_pending_impacts(110.0)
        assert filled == 1
        assert tracker.n_pending == 1  # T+100s still pending

    def test_update_pending_returns_zero_when_none_elapsed(self):
        cfg = EventImpactConfig(
            measurement_offsets_seconds=(0, 3600),
            measurement_labels=("T+0", "T+1h"),
        )
        tracker = EventImpactTracker(cfg)
        tracker.record_event("Test", "src", "crypto", 100.0)
        filled = tracker.update_pending_impacts(100.0)
        assert filled == 0

    def test_zero_price_at_t0_no_division_error(self):
        cfg = EventImpactConfig(
            measurement_offsets_seconds=(0, 1),
            measurement_labels=("T+0", "T+1s"),
        )
        tracker = EventImpactTracker(cfg)
        tracker.record_event("Free asset", "src", "crypto", 0.0)
        time.sleep(1.1)
        filled = tracker.update_pending_impacts(10.0)
        assert filled == 1
        events = tracker.get_events()
        assert events[0].impacts["T+1s"] == 0.0

    def test_max_events_bounds_deque(self):
        cfg = EventImpactConfig(max_events=3)
        tracker = EventImpactTracker(cfg)
        for i in range(5):
            tracker.record_event(f"Event {i}", "src", "crypto", 100.0)
        assert tracker.n_events == 3

    def test_get_events_filter_by_category(self):
        tracker = EventImpactTracker()
        tracker.record_event("BTC news", "src", "crypto", 100.0)
        tracker.record_event("AAPL news", "src", "equities", 200.0)
        tracker.record_event("Fed news", "src", "economics", 300.0)

        crypto_events = tracker.get_events(category="crypto")
        assert len(crypto_events) == 1
        assert crypto_events[0].category == "crypto"

    def test_get_events_filter_by_source(self):
        tracker = EventImpactTracker()
        tracker.record_event("News A", "polygon", "equities", 100.0)
        tracker.record_event("News B", "fred", "economics", 200.0)

        fred_events = tracker.get_events(source="fred")
        assert len(fred_events) == 1
        assert fred_events[0].source == "fred"

    def test_get_events_limit(self):
        tracker = EventImpactTracker()
        for i in range(10):
            tracker.record_event(f"Event {i}", "src", "crypto", 100.0)
        events = tracker.get_events(limit=3)
        assert len(events) == 3

    def test_get_events_returns_newest_first(self):
        tracker = EventImpactTracker()
        tracker.record_event("First", "src", "crypto", 100.0)
        tracker.record_event("Second", "src", "crypto", 200.0)
        events = tracker.get_events()
        assert events[0].text == "Second"
        assert events[1].text == "First"

    def test_wall_clock_override(self):
        tracker = EventImpactTracker()
        tracker.record_event(
            "Test",
            "src",
            "crypto",
            100.0,
            wall_clock=1700000000.0,
        )
        events = tracker.get_events()
        assert events[0].wall_clock_at == 1700000000.0

    def test_custom_tokens(self):
        tracker = EventImpactTracker()
        tokens = frozenset(["btc", "drops", "crash"])
        tracker.record_event("BTC drops", "src", "crypto", 100.0, tokens=tokens)
        events = tracker.get_events()
        assert events[0].tokens == tokens

    def test_event_record_frozen_impacts_dict_mutable(self):
        """EventRecord is frozen but impacts dict is mutable (by design)."""
        tracker = EventImpactTracker()
        tracker.record_event("Test", "src", "crypto", 100.0)
        events = tracker.get_events()
        # impacts dict is mutable for in-place updates
        events[0].impacts["custom"] = 42.0
        assert events[0].impacts["custom"] == 42.0


class TestEventImpactSummary:
    """Tests for compute_summary()."""

    def test_empty_summary(self):
        tracker = EventImpactTracker()
        summary = tracker.compute_summary()
        assert summary.n_events == 0
        assert summary.n_complete == 0

    def test_summary_with_complete_events(self):
        cfg = EventImpactConfig(
            measurement_offsets_seconds=(0,),
            measurement_labels=("T+0",),
        )
        tracker = EventImpactTracker(cfg)
        tracker.record_event("A", "src", "crypto", 100.0)
        tracker.record_event("B", "src", "equities", 200.0)
        summary = tracker.compute_summary()
        assert summary.n_events == 2
        assert summary.n_complete == 2  # only T+0, always filled
        assert summary.mean_impact_by_label["T+0"] == 0.0
        assert summary.by_source["src"] == 2
        assert summary.by_category["crypto"] == 1
        assert summary.by_category["equities"] == 1

    def test_summary_incomplete_events(self):
        tracker = EventImpactTracker()
        tracker.record_event("A", "src", "crypto", 100.0)
        summary = tracker.compute_summary()
        assert summary.n_events == 1
        assert summary.n_complete == 0  # T+15m/1h/2h are NaN

    def test_summary_median_odd_count(self):
        cfg = EventImpactConfig(
            measurement_offsets_seconds=(0,),
            measurement_labels=("T+0",),
        )
        tracker = EventImpactTracker(cfg)
        for _ in range(3):
            tracker.record_event("X", "src", "crypto", 100.0)
        summary = tracker.compute_summary()
        assert summary.median_impact_by_label["T+0"] == 0.0
