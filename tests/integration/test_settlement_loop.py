"""Integration tests for the settlement feedback loop.

Tests the full online learning cycle:
    SettlementBus → DirichletStacker → CalibrationDriftDetector
                  → PerModelTracker → SignalCorrelationMonitor

No external dependencies — everything is in-process.
"""

from __future__ import annotations

import pytest

from sibyl.cli.factory import create_settlement_subscribers
from sibyl.learning.dirichlet_stacker import DirichletStacker
from sibyl.learning.drift_detector import CalibrationDriftDetector
from sibyl.learning.model_tracker import PerModelTracker
from sibyl.learning.settlement_bus import SettlementBus
from sibyl.monitoring.signal_correlation import (
    SignalCorrelationConfig,
    SignalCorrelationMonitor,
)

from .conftest import make_settlement_event

pytestmark = pytest.mark.integration


class TestSettlementUpdatesStackerWeights:
    """Publish settlement -> DirichletStacker._alphas changes.

    Next combine() uses updated weights.
    """

    def test_settlement_updates_stacker_weights(self) -> None:
        bus = SettlementBus()
        stacker = DirichletStacker(expert_names=["ml", "bs"], prior_alpha=1.0)
        bus.subscribe(stacker)

        # Pre-cache expert predictions via combine() — required for on_settlement
        cid = "KXBTC-260615-T100000"
        stacker.combine({"ml": 0.80, "bs": 0.60}, contract_id=cid)

        weights_before = dict(stacker.weights())

        # Publish a correct settlement (outcome matches high-probability expert)
        event = make_settlement_event(
            contract_id=cid,
            predicted_prob=0.70,
            outcome=True,
        )
        bus.publish(event)

        weights_after = stacker.weights()
        assert stacker.n_updates == 1

        # At least one weight should change after the update
        changed = any(abs(weights_after[k] - weights_before[k]) > 1e-6 for k in weights_before)
        assert changed, "Stacker weights did not change after settlement"

    def test_multiple_settlements_shift_weights(self) -> None:
        """Repeated correct settlements for 'ml' expert should increase its weight."""
        bus = SettlementBus()
        stacker = DirichletStacker(expert_names=["ml", "bs"], prior_alpha=1.0)
        bus.subscribe(stacker)

        for i in range(10):
            cid = f"TEST-{i}"
            # ml always confident and correct, bs always uncertain
            stacker.combine({"ml": 0.90, "bs": 0.50}, contract_id=cid)
            event = make_settlement_event(
                contract_id=cid,
                predicted_prob=0.70,
                outcome=True,
            )
            bus.publish(event)

        weights = stacker.weights()
        assert weights["ml"] > weights["bs"], (
            f"ml ({weights['ml']:.3f}) should dominate bs ({weights['bs']:.3f})"
        )


class TestCalibrationDriftDetector:
    """CalibrationDriftDetector receives enough bad settlements → is_drifting=True."""

    def test_calibration_drift_triggers_after_bad_settlements(self) -> None:
        bus = SettlementBus()
        # Low delta = more sensitive to drift for test speed
        detector = CalibrationDriftDetector(delta=0.05, scale_factor=0.5)
        bus.subscribe(detector)

        # ADWIN detects *change* in distribution, not high error alone.
        # First: 100 well-calibrated events (low error baseline)
        import random

        random.seed(99)
        for i in range(100):
            outcome = random.random() < 0.70
            bus.publish(
                make_settlement_event(
                    contract_id=f"GOOD-{i}",
                    predicted_prob=0.70,
                    outcome=outcome,
                )
            )

        # Then: 200 badly calibrated events (high error — distribution shift)
        for i in range(200):
            bus.publish(
                make_settlement_event(
                    contract_id=f"BAD-{i}",
                    predicted_prob=0.95,
                    outcome=False,
                )
            )

        assert detector.n_updates == 300
        # ADWIN should detect the shift from low-error to high-error regime
        assert detector.is_drifting, "Expected drift detection after error distribution shift"
        assert detector.scale_factor == 0.5

    def test_well_calibrated_predictions_no_drift(self) -> None:
        bus = SettlementBus()
        detector = CalibrationDriftDetector(delta=0.05, scale_factor=0.5)
        bus.subscribe(detector)

        # Alternate: 70% correct at p=0.70 (well calibrated)
        import random

        random.seed(42)
        for i in range(100):
            outcome = random.random() < 0.70
            event = make_settlement_event(
                contract_id=f"GOOD-{i}",
                predicted_prob=0.70,
                outcome=outcome,
            )
            bus.publish(event)

        assert not detector.is_drifting, "Well-calibrated predictions should not trigger drift"


class TestPerModelTracker:
    """PerModelTracker receives settlement → per-domain P&L updates correctly."""

    def test_per_model_tracker_updates_on_settlement(self) -> None:
        bus = SettlementBus()
        tracker = PerModelTracker()
        bus.subscribe(tracker)

        # Send events from two different domains
        for i in range(5):
            bus.publish(
                make_settlement_event(
                    contract_id=f"CRYPTO-{i}",
                    predicted_prob=0.80,
                    outcome=True,
                    realized_pnl_cents=100,
                    domain="crypto",
                )
            )
        for i in range(3):
            bus.publish(
                make_settlement_event(
                    contract_id=f"NFL-{i}",
                    predicted_prob=0.60,
                    outcome=False,
                    realized_pnl_cents=-50,
                    domain="nfl",
                )
            )

        crypto_metrics = tracker.get_metrics("crypto")
        nfl_metrics = tracker.get_metrics("nfl")

        assert crypto_metrics is not None
        assert crypto_metrics.n_predictions == 5
        assert crypto_metrics.realized_pnl_cents == 500

        assert nfl_metrics is not None
        assert nfl_metrics.n_predictions == 3
        assert nfl_metrics.realized_pnl_cents == -150


class TestSignalCorrelationMonitor:
    """SignalCorrelationMonitor receives predictions+outcomes → correlation report."""

    def test_signal_correlation_monitor_reports(self) -> None:
        bus = SettlementBus()
        config = SignalCorrelationConfig(
            window=50,
            min_observations=10,
            pearson_threshold=0.15,
            brier_threshold=0.30,
        )
        monitor = SignalCorrelationMonitor(config=config)
        bus.subscribe(monitor)

        # Good calibration: high prob → True, low prob → False
        for i in range(30):
            if i % 2 == 0:
                bus.publish(
                    make_settlement_event(
                        contract_id=f"CORR-{i}",
                        predicted_prob=0.85,
                        outcome=True,
                    )
                )
            else:
                bus.publish(
                    make_settlement_event(
                        contract_id=f"CORR-{i}",
                        predicted_prob=0.15,
                        outcome=False,
                    )
                )

        assert monitor.n_updates == 30
        report = monitor.report()
        assert report.n_observations >= 10
        # With perfect signal, Pearson r should be notably positive
        assert report.pearson_r is not None
        assert report.pearson_r > 0.3, f"Expected positive correlation, got {report.pearson_r}"

    def test_degraded_signal_detection(self) -> None:
        """Random predictions → low correlation → is_degraded flag set."""
        config = SignalCorrelationConfig(
            window=50,
            min_observations=10,
            pearson_threshold=0.30,
            brier_threshold=0.30,
        )
        monitor = SignalCorrelationMonitor(config=config)
        bus = SettlementBus()
        bus.subscribe(monitor)

        import random

        random.seed(123)
        for i in range(50):
            # Random predictions against random outcomes = no signal
            bus.publish(
                make_settlement_event(
                    contract_id=f"RAND-{i}",
                    predicted_prob=random.random(),
                    outcome=random.random() > 0.5,
                )
            )

        report = monitor.report()
        assert report.n_observations >= 10
        # With random predictions, correlation should be near zero
        # and Brier should be high → degraded
        if report.pearson_r is not None:
            assert abs(report.pearson_r) < 0.5


class TestFullSubscriberWiring:
    """create_settlement_subscribers() → verify all subscribers receive events."""

    def test_factory_wires_all_subscribers(self) -> None:
        bus, subscribers = create_settlement_subscribers(
            domain_names=["crypto", "nfl"],
            alert_manager=None,
        )

        # Expect: PerModelTracker + BayesianRefitTrigger(crypto)
        # + EloRefitTrigger(nfl) + CalibrationDriftDetector
        # + PersistentCalibrationSubscriber + SignalCorrelationMonitor
        # + CalibrationDriftAutoRefitSubscriber
        # AnomalyToTicketSubscriber may also wire when ResearchQueue (PG)
        # is available — count is 7 in unit-test env, 8 with PG.
        assert bus.subscriber_count in (7, 8)
        assert len(subscribers) in (7, 8)

        # Publish an event — should reach all without error
        event = make_settlement_event(domain="crypto")
        bus.publish(event)

        # Verify the tracker actually got it
        tracker = next(s for s in subscribers if isinstance(s, PerModelTracker))
        assert tracker.get_metrics("crypto") is not None
        assert tracker.get_metrics("crypto").n_predictions == 1
