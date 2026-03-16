"""Tests for CLV (Closing Line Value) tracker."""

from __future__ import annotations

import numpy as np
import pytest

from sibyl.monitoring.clv_tracker import CLVConfig, CLVTracker


@pytest.fixture
def tracker() -> CLVTracker:
    return CLVTracker()


@pytest.fixture
def populated_tracker() -> CLVTracker:
    t = CLVTracker()
    rng = np.random.default_rng(42)
    for i in range(50):
        entry = rng.integers(30, 70)
        closing = entry + rng.integers(-5, 8)
        closing = max(1, min(99, closing))
        side = "yes" if rng.random() > 0.3 else "no"
        outcome = int(rng.random() > 0.4)
        t.record_bet(
            contract_id=f"CONTRACT-{i}",
            domain=rng.choice(["nfl", "mlb", "nhl"]),
            side=side,
            entry_price_cents=int(entry),
            closing_price_cents=int(closing),
            model_prob=float(entry) / 100.0 + rng.normal(0, 0.05),
            outcome=outcome,
        )
    return t


class TestCLVConfig:
    def test_defaults(self):
        cfg = CLVConfig()
        assert cfg.min_bets_for_significance == 30
        assert cfg.elite_clv_cents == 3.0

    def test_frozen(self):
        cfg = CLVConfig()
        with pytest.raises(AttributeError):
            cfg.min_bets_for_significance = 10  # type: ignore[misc]


class TestRecordBet:
    def test_yes_side_clv(self, tracker):
        record = tracker.record_bet(
            contract_id="C1",
            domain="nfl",
            side="yes",
            entry_price_cents=45,
            closing_price_cents=52,
            model_prob=0.55,
        )
        assert record.clv_cents == 7.0
        assert record.side == "yes"
        assert tracker.n_bets == 1

    def test_no_side_clv(self, tracker):
        record = tracker.record_bet(
            contract_id="C2",
            domain="mlb",
            side="no",
            entry_price_cents=60,
            closing_price_cents=55,
            model_prob=0.40,
        )
        assert record.clv_cents == 5.0

    def test_negative_clv(self, tracker):
        record = tracker.record_bet(
            contract_id="C3",
            domain="nfl",
            side="yes",
            entry_price_cents=50,
            closing_price_cents=45,
            model_prob=0.55,
        )
        assert record.clv_cents == -5.0

    def test_clv_pct(self, tracker):
        record = tracker.record_bet(
            contract_id="C4",
            domain="nfl",
            side="yes",
            entry_price_cents=40,
            closing_price_cents=48,
            model_prob=0.50,
        )
        assert record.clv_pct == pytest.approx(8.0 / 40.0)

    def test_zero_entry_price(self, tracker):
        record = tracker.record_bet(
            contract_id="C5",
            domain="nfl",
            side="yes",
            entry_price_cents=0,
            closing_price_cents=10,
            model_prob=0.10,
        )
        assert record.clv_pct == 0.0

    def test_case_insensitive_side(self, tracker):
        record = tracker.record_bet(
            contract_id="C6",
            domain="nfl",
            side="YES",
            entry_price_cents=50,
            closing_price_cents=55,
            model_prob=0.55,
        )
        assert record.side == "yes"
        assert record.clv_cents == 5.0

    def test_with_outcome(self, tracker):
        record = tracker.record_bet(
            contract_id="C7",
            domain="nfl",
            side="yes",
            entry_price_cents=50,
            closing_price_cents=55,
            model_prob=0.55,
            outcome=1,
        )
        assert record.outcome == 1

    def test_with_timestamp(self, tracker):
        record = tracker.record_bet(
            contract_id="C8",
            domain="nfl",
            side="yes",
            entry_price_cents=50,
            closing_price_cents=55,
            model_prob=0.55,
            timestamp="2026-03-12T10:00:00Z",
        )
        assert record.timestamp == "2026-03-12T10:00:00Z"


class TestSummarize:
    def test_empty_tracker(self, tracker):
        summary = tracker.summarize()
        assert summary.n_bets == 0
        assert summary.skill_tier == "negative"
        assert summary.is_significant is False

    def test_populated_summary(self, populated_tracker):
        summary = populated_tracker.summarize()
        assert summary.n_bets == 50
        assert isinstance(summary.mean_clv_cents, float)
        assert 0.0 <= summary.positive_clv_rate <= 1.0
        assert summary.skill_tier in ("elite", "good", "marginal", "negative")

    def test_domain_filter(self, populated_tracker):
        summary = populated_tracker.summarize(domain="nfl")
        assert summary.n_bets > 0
        assert summary.n_bets < 50

    def test_last_n_filter(self, populated_tracker):
        summary = populated_tracker.summarize(last_n=10)
        assert summary.n_bets == 10

    def test_per_domain_breakdown(self, populated_tracker):
        summary = populated_tracker.summarize()
        assert len(summary.per_domain) > 0
        for domain, stats in summary.per_domain.items():
            assert "n_bets" in stats
            assert "mean_clv_cents" in stats
            assert "positive_rate" in stats

    def test_significance(self, populated_tracker):
        summary = populated_tracker.summarize()
        assert isinstance(summary.is_significant, bool)
        assert isinstance(summary.t_statistic, float)
        assert 0.0 <= summary.p_value <= 1.0

    def test_roi_clv_correlation(self, populated_tracker):
        summary = populated_tracker.summarize()
        assert -1.0 <= summary.roi_vs_clv_correlation <= 1.0


class TestSkillTier:
    def test_elite_tier(self):
        tracker = CLVTracker()
        for i in range(40):
            tracker.record_bet(
                contract_id=f"C{i}",
                domain="nfl",
                side="yes",
                entry_price_cents=45,
                closing_price_cents=50,
                model_prob=0.55,
            )
        assert tracker.summarize().skill_tier == "elite"

    def test_negative_tier(self):
        tracker = CLVTracker()
        for i in range(40):
            tracker.record_bet(
                contract_id=f"C{i}",
                domain="nfl",
                side="yes",
                entry_price_cents=55,
                closing_price_cents=50,
                model_prob=0.55,
            )
        assert tracker.summarize().skill_tier == "negative"


class TestDegradationCheck:
    def test_no_degradation_insufficient_data(self, tracker):
        result = tracker.check_degradation()
        assert result["degraded"] is False

    def test_degradation_detected(self):
        cfg = CLVConfig(negative_clv_window=20, min_bets_for_significance=10)
        tracker = CLVTracker(cfg)
        for i in range(30):
            tracker.record_bet(
                contract_id=f"C{i}",
                domain="nfl",
                side="yes",
                entry_price_cents=55,
                closing_price_cents=50,
                model_prob=0.55,
            )
        result = tracker.check_degradation()
        assert result["degraded"] is True

    def test_no_degradation_positive_clv(self):
        cfg = CLVConfig(negative_clv_window=20, min_bets_for_significance=10)
        tracker = CLVTracker(cfg)
        for i in range(30):
            tracker.record_bet(
                contract_id=f"C{i}",
                domain="nfl",
                side="yes",
                entry_price_cents=45,
                closing_price_cents=50,
                model_prob=0.55,
            )
        result = tracker.check_degradation()
        assert result["degraded"] is False

    def test_alerts_disabled(self):
        cfg = CLVConfig(alert_on_negative_clv=False)
        tracker = CLVTracker(cfg)
        for i in range(40):
            tracker.record_bet(
                contract_id=f"C{i}",
                domain="nfl",
                side="yes",
                entry_price_cents=55,
                closing_price_cents=50,
                model_prob=0.55,
            )
        assert tracker.check_degradation()["degraded"] is False
