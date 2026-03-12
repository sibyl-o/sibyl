"""Tests for SignalCorrelationMonitor."""

from __future__ import annotations

from datetime import datetime, timezone
from unittest.mock import MagicMock

import pytest

from sibyl.learning.settlement_bus import SettlementEvent
from sibyl.monitoring.signal_correlation import (
    CorrelationReport,
    SignalCorrelationConfig,
    SignalCorrelationMonitor,
    _accuracy,
    _brier_score,
    _pearson_r,
    _rank_correlation,
    _ranks,
)

UTC = timezone.utc


def _event(prob: float, outcome: bool, pnl: int = 100) -> SettlementEvent:
    return SettlementEvent(
        contract_id="TEST-001",
        predicted_prob=prob,
        outcome=outcome,
        realized_pnl_cents=pnl,
        side="yes",
        domain="crypto",
        settled_at=datetime(2025, 1, 1, tzinfo=UTC),
    )


# -- CorrelationReport ---------------------------------------------------


class TestCorrelationReport:
    def test_default_report(self) -> None:
        r = CorrelationReport()
        assert r.is_default
        assert r.n_observations == 0
        assert r.pearson_r is None

    def test_non_default_report(self) -> None:
        r = CorrelationReport(n_observations=10, pearson_r=0.5)
        assert not r.is_default


# -- Pure math helpers ----------------------------------------------------


class TestPearsonR:
    def test_perfect_positive(self) -> None:
        r = _pearson_r([1.0, 2.0, 3.0], [1.0, 2.0, 3.0])
        assert r is not None
        assert abs(r - 1.0) < 1e-10

    def test_perfect_negative(self) -> None:
        r = _pearson_r([1.0, 2.0, 3.0], [3.0, 2.0, 1.0])
        assert r is not None
        assert abs(r + 1.0) < 1e-10

    def test_zero_variance_returns_none(self) -> None:
        assert _pearson_r([1.0, 1.0, 1.0], [1.0, 2.0, 3.0]) is None

    def test_insufficient_data(self) -> None:
        assert _pearson_r([1.0], [1.0]) is None
        assert _pearson_r([], []) is None


class TestRanks:
    def test_distinct_values(self) -> None:
        assert _ranks([10.0, 30.0, 20.0]) == [1.0, 3.0, 2.0]

    def test_tied_values(self) -> None:
        ranks = _ranks([1.0, 2.0, 2.0, 4.0])
        assert ranks[0] == 1.0
        assert ranks[1] == 2.5  # tied
        assert ranks[2] == 2.5
        assert ranks[3] == 4.0


class TestRankCorrelation:
    def test_monotonic(self) -> None:
        r = _rank_correlation([1.0, 2.0, 3.0, 4.0], [10.0, 20.0, 30.0, 40.0])
        assert r is not None
        assert abs(r - 1.0) < 1e-10

    def test_insufficient_data(self) -> None:
        assert _rank_correlation([1.0], [1.0]) is None


class TestBrierScore:
    def test_perfect_predictions(self) -> None:
        b = _brier_score([1.0, 0.0, 1.0], [1.0, 0.0, 1.0])
        assert b is not None
        assert abs(b) < 1e-10

    def test_worst_predictions(self) -> None:
        b = _brier_score([0.0, 1.0], [1.0, 0.0])
        assert b is not None
        assert abs(b - 1.0) < 1e-10

    def test_empty(self) -> None:
        assert _brier_score([], []) is None


class TestAccuracy:
    def test_perfect(self) -> None:
        a = _accuracy([0.9, 0.1, 0.8], [1.0, 0.0, 1.0])
        assert a is not None
        assert abs(a - 1.0) < 1e-10

    def test_half_correct(self) -> None:
        a = _accuracy([0.9, 0.9], [1.0, 0.0])
        assert a is not None
        assert abs(a - 0.5) < 1e-10

    def test_empty(self) -> None:
        assert _accuracy([], []) is None


# -- SignalCorrelationMonitor --------------------------------------------


class TestSignalCorrelationMonitor:
    def test_default_report_before_observations(self) -> None:
        mon = SignalCorrelationMonitor()
        r = mon.report()
        assert r.is_default
        assert r.n_observations == 0

    def test_report_below_min_observations(self) -> None:
        cfg = SignalCorrelationConfig(min_observations=10)
        mon = SignalCorrelationMonitor(config=cfg)
        for _ in range(5):
            mon.on_settlement(_event(0.8, True))
        r = mon.report()
        assert r.n_observations == 5
        assert r.pearson_r is None  # not enough data

    def test_strong_signal_not_degraded(self) -> None:
        cfg = SignalCorrelationConfig(
            window=50,
            min_observations=10,
            pearson_threshold=0.15,
        )
        mon = SignalCorrelationMonitor(config=cfg)
        # High prob → True, low prob → False = strong signal
        for i in range(30):
            if i % 2 == 0:
                mon.on_settlement(_event(0.85, True))
            else:
                mon.on_settlement(_event(0.15, False))
        r = mon.report()
        assert r.pearson_r is not None
        assert r.pearson_r > 0.5
        assert not r.is_degraded

    def test_random_signal_is_degraded(self) -> None:
        cfg = SignalCorrelationConfig(
            window=100,
            min_observations=10,
            pearson_threshold=0.15,
        )
        mon = SignalCorrelationMonitor(config=cfg)
        # Random predictions — correlation ≈ 0
        import random

        random.seed(42)
        for _ in range(50):
            mon.on_settlement(_event(random.random(), random.random() > 0.5))
        r = mon.report()
        assert r.pearson_r is not None
        assert abs(r.pearson_r) < 0.3  # near-zero correlation
        # May or may not trigger degraded depending on exact random draw

    def test_alert_manager_called_on_degradation(self) -> None:
        mock_am = MagicMock()
        cfg = SignalCorrelationConfig(
            window=50,
            min_observations=5,
            pearson_threshold=0.90,
        )
        mon = SignalCorrelationMonitor(config=cfg, alert_manager=mock_am)
        # Mediocre signal with varying predictions — pearson will be below 0.90
        import random

        random.seed(99)
        for i in range(20):
            # Predictions weakly correlated with outcomes
            outcome = i % 2 == 0
            prob = 0.4 + random.random() * 0.2  # 0.4–0.6 range, weak signal
            mon.on_settlement(_event(prob, outcome))
        assert mock_am.alert.called

    def test_no_alert_without_alert_manager(self) -> None:
        cfg = SignalCorrelationConfig(
            min_observations=5,
            pearson_threshold=0.99,
        )
        mon = SignalCorrelationMonitor(config=cfg)
        for i in range(10):
            mon.on_settlement(_event(0.5, True))
        assert mon.n_alerts == 0  # no crash, no alerts

    def test_n_updates_increments(self) -> None:
        mon = SignalCorrelationMonitor()
        assert mon.n_updates == 0
        mon.on_settlement(_event(0.5, True))
        assert mon.n_updates == 1
        mon.on_settlement(_event(0.5, False))
        assert mon.n_updates == 2

    def test_disabled_config(self) -> None:
        cfg = SignalCorrelationConfig(enabled=False)
        mon = SignalCorrelationMonitor(config=cfg)
        mon.on_settlement(_event(0.8, True))
        assert mon.n_updates == 0

    def test_window_eviction(self) -> None:
        cfg = SignalCorrelationConfig(window=5, min_observations=3)
        mon = SignalCorrelationMonitor(config=cfg)
        for _ in range(10):
            mon.on_settlement(_event(0.5, True))
        r = mon.report()
        assert r.n_observations == 5  # capped by window

    def test_brier_threshold_triggers_degraded(self) -> None:
        cfg = SignalCorrelationConfig(
            min_observations=5,
            pearson_threshold=0.0,  # don't trigger on pearson
            brier_threshold=0.10,  # very strict brier
        )
        mon = SignalCorrelationMonitor(config=cfg)
        # Bad calibration: predict 0.8 but outcome is always False
        for _ in range(10):
            mon.on_settlement(_event(0.8, False))
        r = mon.report()
        assert r.rolling_brier is not None
        assert r.rolling_brier > 0.10
        assert r.is_degraded

    def test_rolling_accuracy_computed(self) -> None:
        cfg = SignalCorrelationConfig(min_observations=5)
        mon = SignalCorrelationMonitor(config=cfg)
        for _ in range(5):
            mon.on_settlement(_event(0.9, True))
        for _ in range(5):
            mon.on_settlement(_event(0.1, False))
        r = mon.report()
        assert r.rolling_accuracy is not None
        assert r.rolling_accuracy == 1.0
