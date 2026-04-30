"""Tests for online learning wiring in the factory."""

from __future__ import annotations

from unittest.mock import MagicMock

from sibyl.cli.factory import create_settlement_subscribers


class TestCreateSettlementSubscribers:
    """Test create_settlement_subscribers factory function."""

    def test_returns_bus_and_subscribers(self):
        bus, subs = create_settlement_subscribers(["nfl"])
        assert bus is not None
        assert len(subs) > 0

    def test_always_includes_tracker(self):
        from sibyl.learning.model_tracker import PerModelTracker

        bus, subs = create_settlement_subscribers(["nfl"])
        trackers = [s for s in subs if isinstance(s, PerModelTracker)]
        assert len(trackers) == 1

    def test_always_includes_drift_detector(self):
        from sibyl.learning.drift_detector import CalibrationDriftDetector

        bus, subs = create_settlement_subscribers(["nfl"])
        detectors = [s for s in subs if isinstance(s, CalibrationDriftDetector)]
        assert len(detectors) == 1

    def test_nfl_domain_gets_elo_trigger(self):
        from sibyl.learning.elo_refit_trigger import EloRefitTrigger

        bus, subs = create_settlement_subscribers(["nfl"])
        triggers = [s for s in subs if isinstance(s, EloRefitTrigger)]
        assert len(triggers) == 1
        assert triggers[0].domain == "nfl"

    def test_nhl_domain_gets_elo_trigger(self):
        from sibyl.learning.elo_refit_trigger import EloRefitTrigger

        bus, subs = create_settlement_subscribers(["nhl"])
        triggers = [s for s in subs if isinstance(s, EloRefitTrigger)]
        assert len(triggers) == 1
        assert triggers[0].domain == "nhl"

    def test_mlb_domain_gets_elo_trigger(self):
        from sibyl.learning.elo_refit_trigger import EloRefitTrigger

        bus, subs = create_settlement_subscribers(["mlb"])
        triggers = [s for s in subs if isinstance(s, EloRefitTrigger)]
        assert len(triggers) == 1
        assert triggers[0].domain == "mlb"

    def test_crypto_domain_gets_bayesian_trigger(self):
        from sibyl.learning.refit_trigger import BayesianRefitTrigger

        bus, subs = create_settlement_subscribers(["crypto"])
        triggers = [s for s in subs if isinstance(s, BayesianRefitTrigger)]
        assert len(triggers) == 1
        assert triggers[0].domain == "crypto"

    def test_economics_domain_gets_economics_trigger(self):
        from sibyl.learning.economics_refit_trigger import EconomicsRefitTrigger

        bus, subs = create_settlement_subscribers(["economics"])
        triggers = [s for s in subs if isinstance(s, EconomicsRefitTrigger)]
        assert len(triggers) == 1

    def test_multi_domain(self):
        from sibyl.learning.elo_refit_trigger import EloRefitTrigger
        from sibyl.learning.refit_trigger import BayesianRefitTrigger

        bus, subs = create_settlement_subscribers(["nfl", "crypto", "mlb"])
        elo_triggers = [s for s in subs if isinstance(s, EloRefitTrigger)]
        # Use exact type check: EloRefitTrigger is a subclass of BayesianRefitTrigger
        bayesian_only_triggers = [s for s in subs if type(s) is BayesianRefitTrigger]
        assert len(elo_triggers) == 2  # nfl + mlb
        assert len(bayesian_only_triggers) == 1  # crypto

    def test_subscriber_count_matches(self):
        bus, subs = create_settlement_subscribers(["nfl", "crypto"])
        # nfl: tracker + elo_trigger + bayesian_trigger(crypto) + cal_detector = 4
        assert bus.subscriber_count == len(subs)

    def test_alert_manager_passed_to_tracker(self):
        alert_mgr = MagicMock()
        bus, subs = create_settlement_subscribers(["nfl"], alert_manager=alert_mgr)
        from sibyl.learning.model_tracker import PerModelTracker

        trackers = [s for s in subs if isinstance(s, PerModelTracker)]
        assert trackers[0]._alert_manager is alert_mgr

    def test_anomaly_to_ticket_subscriber_wired_when_preregistered(self):
        """If a subscriber is pre-registered via set_subscriber, factory reuses it.

        Avoids needing a live ResearchQueue (PG) in unit tests — the factory's
        try/except still runs; we verify the wire by pre-registering.
        """
        from sibyl.learning.anomaly_to_ticket import (
            AnomalyToTicketSubscriber,
            reset_subscriber,
            set_subscriber,
        )

        reset_subscriber()
        try:
            mock_queue = MagicMock()
            pre_sub = AnomalyToTicketSubscriber(queue=mock_queue)
            set_subscriber(pre_sub)

            bus, subs = create_settlement_subscribers(["nfl"])

            # The pre-registered subscriber should be in the bus's subscriber list
            assert pre_sub in subs
        finally:
            reset_subscriber()

    def test_anomaly_subscriber_absent_silently_when_queue_unavailable(self):
        """When no subscriber is pre-registered AND ResearchQueue() fails (no DB),
        the wire is skipped without raising — the rest of the bus still works."""
        from sibyl.learning.anomaly_to_ticket import (
            AnomalyToTicketSubscriber,
            reset_subscriber,
        )

        reset_subscriber()
        try:
            # In CI without PG, ResearchQueue() raises and the try/except swallows.
            # If PG IS available, an AnomalyToTicketSubscriber gets created; either
            # way, factory must not raise.
            bus, subs = create_settlement_subscribers(["nfl"])
            anomaly_subs = [s for s in subs if isinstance(s, AnomalyToTicketSubscriber)]
            # Zero or one — both are valid depending on PG availability
            assert len(anomaly_subs) <= 1
        finally:
            reset_subscriber()


class TestRiskManagerDriftGateWiring:
    """Test that create_risk_manager accepts drift_gate param."""

    def test_drift_gate_none_by_default(self):
        from sibyl.config.schema import RiskConfig, SibylConfig

        config = SibylConfig(risk=RiskConfig(bankroll_cents=10000))
        from sibyl.cli.factory import create_risk_manager

        rm, _vpin = create_risk_manager(config)
        assert rm._drift_gate is None

    def test_drift_gate_passed_through(self):
        from sibyl.config.schema import RiskConfig, SibylConfig

        config = SibylConfig(risk=RiskConfig(bankroll_cents=10000))
        from sibyl.cli.factory import create_risk_manager
        from sibyl.learning.drift_detector import CalibrationDriftDetector
        from sibyl.risk.drift_gate import DriftGate

        detector = CalibrationDriftDetector()
        gate = DriftGate(detector=detector)
        rm, _vpin = create_risk_manager(config, drift_gate=gate)
        assert rm._drift_gate is gate
