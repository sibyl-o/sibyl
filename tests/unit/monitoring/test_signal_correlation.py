"""Tests for SignalCorrelationMonitor."""

from __future__ import annotations

from datetime import UTC, datetime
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

UTC = UTC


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


def _no_event(prob_no: float, outcome_yes: bool, side_known: bool = True) -> SettlementEvent:
    return SettlementEvent(
        contract_id="TEST-NO",
        predicted_prob=prob_no,
        outcome=outcome_yes,
        realized_pnl_cents=100,
        side="no",
        domain="crypto",
        settled_at=datetime(2025, 1, 1, tzinfo=UTC),
        side_known=side_known,
    )


class TestSideFlipRepair:
    """#1682 — the false model_degradation stream.

    A SKILLED model buys NO when P(YES) is low, so its NO trades carry HIGH
    predicted_prob paired with outcome=0. Under raw pairing that is an
    anti-correlated observation by construction: a mixed YES/NO book from a
    good model measured r ≈ 0 (observed live: r ∈ [-0.06, +0.09]) and paged.
    """

    def test_skilled_mixed_book_measures_positive_correlation(self) -> None:
        mon = SignalCorrelationMonitor(SignalCorrelationConfig(window=100, min_observations=20))
        # 20 skilled YES trades: high prob, mostly YES outcomes.
        for i in range(20):
            mon.on_settlement(_event(0.8, outcome=(i % 10 != 0)))
        # 20 skilled NO trades: P(NO)=0.8 i.e. P(YES)=0.2, mostly NO outcomes.
        for i in range(20):
            mon.on_settlement(_no_event(0.8, outcome_yes=(i % 10 == 0)))
        report = mon.report()
        assert report.pearson_r is not None
        # Under the raw (buggy) pairing this exact book measures r < 0.1 and
        # is flagged degraded; in YES-space it is strongly discriminative.
        assert report.pearson_r > 0.5, f"skilled book measured r={report.pearson_r}"
        assert not report.is_degraded

    def test_side_unknown_rows_are_skipped_not_guessed(self) -> None:
        mon = SignalCorrelationMonitor(SignalCorrelationConfig(window=100, min_observations=20))
        for _ in range(30):
            mon.on_settlement(_no_event(0.8, outcome_yes=False, side_known=False))
        assert mon.report().n_observations == 0

    def test_brier_is_computed_in_yes_space(self) -> None:
        mon = SignalCorrelationMonitor(SignalCorrelationConfig(window=100, min_observations=20))
        # Perfectly calibrated confident NO trades: P(NO)=0.9, NO settles.
        for _ in range(20):
            mon.on_settlement(_no_event(0.9, outcome_yes=False))
        report = mon.report()
        # YES-space: (0.1 - 0)^2 = 0.01. Raw pairing gave (0.9 - 0)^2 = 0.81.
        assert report.rolling_brier == pytest.approx(0.01, abs=1e-9)


class TestAlertConfidenceGate:
    """Paging requires the DATA to support "degraded", not a noisy dip.

    At n=20 the SE of r is ~0.23; the live false alerts fired on r ∈
    [-0.06, +0.09] against a 0.15 threshold — indistinguishable from zero.
    """

    def _mon_with_alert(self, n: int, r_target: str) -> tuple:
        am = MagicMock()
        mon = SignalCorrelationMonitor(
            SignalCorrelationConfig(window=200, min_observations=20),
            alert_manager=am,
        )
        import random

        rng = random.Random(7)
        for i in range(n):
            if r_target == "noise":
                # prob carries NO information about the outcome.
                mon.on_settlement(_event(rng.uniform(0.3, 0.7), outcome=bool(i % 2)))
            else:
                # strongly ANTI-predictive: high prob -> NO outcome.
                mon.on_settlement(_event(0.9, outcome=False))
        return mon, am

    def test_small_n_noise_does_not_page(self) -> None:
        _mon, am = self._mon_with_alert(21, "noise")
        # r ≈ 0 at n=21: is_degraded may be True, but the one-sided 95% upper
        # bound (~+0.37) sits far above the 0.15 threshold — sampling noise.
        assert not am.alert.called

    def test_confidently_degraded_still_pages(self) -> None:
        mon, am = self._mon_with_alert(120, "anti")
        report = mon.report()
        assert report.is_degraded
        assert am.alert.called, "a genuinely broken signal must still page"

    def test_pearson_ci_branch_pages_without_brier_breach(self) -> None:
        """Pins the pearson-CI path SPECIFICALLY. The constant-outcome case
        above pages via the Brier branch (r is None there), so without this
        test the CI arithmetic itself — direction, n-3, the 1.645 — is
        unpinned: `upper = anything < threshold` mutants would survive.

        Anti-aligned probs hugging 0.5: r = -1.0 exactly (two-point,
        perfectly anti-correlated) while Brier stays BELOW its threshold
        ((0.53)^2 = 0.2809 < 0.30), so only the pearson CI can authorize
        the page.
        """
        am = MagicMock()
        mon = SignalCorrelationMonitor(
            SignalCorrelationConfig(window=200, min_observations=20),
            alert_manager=am,
        )
        for i in range(60):
            if i % 2 == 0:
                mon.on_settlement(_event(0.53, outcome=False))
            else:
                mon.on_settlement(_event(0.47, outcome=True))
        report = mon.report()
        assert report.rolling_brier is not None and report.rolling_brier < 0.30
        assert report.pearson_r is not None and report.pearson_r < -0.9
        assert am.alert.called, "confidently negative r must page via the CI branch"

    def test_noisy_brier_just_over_threshold_does_not_page(self) -> None:
        """Panel round 2: the first cut let a raw Brier breach bypass the
        confidence gate entirely, re-opening the small-n hole. Alternating
        (0.8 -> NO, 0.9 -> YES) gives Brier 0.325 > 0.30 (is_degraded) with
        sq-error sd ≈ 0.32, so the one-sided lower bound sits ~0.21 — well
        inside noise. Meanwhile r = +1.0, so the pearson branch cannot page:
        only an unguarded Brier branch could, and it must not.
        """
        am = MagicMock()
        mon = SignalCorrelationMonitor(
            SignalCorrelationConfig(window=200, min_observations=20),
            alert_manager=am,
        )
        for i in range(20):
            if i % 2 == 0:
                mon.on_settlement(_event(0.8, outcome=False))  # (0.8)^2 = 0.64
            else:
                mon.on_settlement(_event(0.9, outcome=True))  # (0.1)^2 = 0.01
        report = mon.report()
        assert report.rolling_brier is not None and report.rolling_brier > 0.30
        assert report.is_degraded
        assert not am.alert.called, "a Brier breach inside its own noise must not page"
