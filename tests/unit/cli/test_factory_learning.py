"""Tests for online learning wiring in the factory."""

from __future__ import annotations

import logging
from unittest.mock import MagicMock

import pytest

from sibyl.cli.factory import create_settlement_subscribers
from sibyl.monitoring.scoreboard import ScoreboardSubscriber


@pytest.fixture
def make_subscribers():
    """``create_settlement_subscribers`` + teardown for the worker it spawns.

    The factory wires a ``ScoreboardSubscriber(defer=True)``, which starts a
    ``scoreboard-worker`` thread; the conftest leak guard (#1830) blames any
    test that leaves one alive. Route construction through this fixture so
    every bus's scoreboard is ``close()``d — the public API — at teardown,
    even when the test body fails.

    NOTE: ``_make`` calls the IMPORT-TIME function object bound by this
    module's top-level ``from sibyl.cli.factory import
    create_settlement_subscribers`` — deliberately bypassing the seam the
    package conftest's autouse shim monkeypatches
    (``sibyl.cli.factory.create_settlement_subscribers``, a module
    attribute). The shim therefore never tracks these subscribers, and this
    fixture is their SOLE closer. Refactoring the call to the module
    attribute (``factory_mod.create_settlement_subscribers(...)``) would
    route it through the shim's tracker too and double-close every
    subscriber. ``ScoreboardSubscriber.close()`` IS idempotent — "Safe to
    call twice" per its docstring, verified by reading it (``drain()``
    no-ops on an empty queue, re-``set()`` of the stop Event is a no-op,
    ``join()`` is skipped once the worker is dead) and pinned by
    ``test_close_is_idempotent`` — so a double-close would be harmless, but
    keep the bypass anyway: single ownership keeps leak-guard blame crisp.
    """
    created: list[list] = []

    def _make(*args, **kwargs):
        bus, subs = create_settlement_subscribers(*args, **kwargs)
        created.append(subs)
        # Same invariant as the shared recorder fixture (tests/conftest.py):
        # exactly ONE scoreboard per bus — a silent double-wire (double-scored
        # settlements) or a lost wire (factory fail-soft except) must redden.
        n = sum(1 for s in subs if isinstance(s, ScoreboardSubscriber))
        if n != 1:
            pytest.fail(
                f"create_settlement_subscribers wired {n} ScoreboardSubscriber(s)"
                " — expected exactly 1 (silent double-wire or lost wire)"
            )
        return bus, subs

    yield _make
    for subs in created:
        for sub in subs:
            if isinstance(sub, ScoreboardSubscriber):
                # Per-subscriber try/except: one raising close() must not
                # strand the rest un-closed (the guard would misblame this
                # test for every stranded worker, not just the broken one).
                try:
                    sub.close(timeout=2.0)
                except Exception:  # noqa: BLE001 — teardown must reach every subscriber
                    logging.getLogger(__name__).warning(
                        "make_subscribers: close() failed for %r", sub, exc_info=True
                    )


class TestCreateSettlementSubscribers:
    """Test create_settlement_subscribers factory function."""

    def test_returns_bus_and_subscribers(self, make_subscribers):
        bus, subs = make_subscribers(["nfl"])
        assert bus is not None
        assert len(subs) > 0

    def test_always_includes_tracker(self, make_subscribers):
        from sibyl.learning.model_tracker import PerModelTracker

        bus, subs = make_subscribers(["nfl"])
        trackers = [s for s in subs if isinstance(s, PerModelTracker)]
        assert len(trackers) == 1

    def test_always_includes_drift_detector(self, make_subscribers):
        from sibyl.learning.drift_detector import CalibrationDriftDetector

        bus, subs = make_subscribers(["nfl"])
        detectors = [s for s in subs if isinstance(s, CalibrationDriftDetector)]
        assert len(detectors) == 1

    def test_nfl_domain_gets_elo_trigger(self, make_subscribers):
        from sibyl.learning.elo_refit_trigger import EloRefitTrigger

        bus, subs = make_subscribers(["nfl"])
        triggers = [s for s in subs if isinstance(s, EloRefitTrigger)]
        assert len(triggers) == 1
        assert triggers[0].domain == "nfl"

    def test_nhl_domain_gets_elo_trigger(self, make_subscribers):
        from sibyl.learning.elo_refit_trigger import EloRefitTrigger

        bus, subs = make_subscribers(["nhl"])
        triggers = [s for s in subs if isinstance(s, EloRefitTrigger)]
        assert len(triggers) == 1
        assert triggers[0].domain == "nhl"

    def test_mlb_domain_gets_elo_trigger(self, make_subscribers):
        from sibyl.learning.elo_refit_trigger import EloRefitTrigger

        bus, subs = make_subscribers(["mlb"])
        triggers = [s for s in subs if isinstance(s, EloRefitTrigger)]
        assert len(triggers) == 1
        assert triggers[0].domain == "mlb"

    def test_crypto_domain_gets_bayesian_trigger(self, make_subscribers):
        from sibyl.learning.refit_trigger import BayesianRefitTrigger

        bus, subs = make_subscribers(["crypto"])
        triggers = [s for s in subs if isinstance(s, BayesianRefitTrigger)]
        assert len(triggers) == 1
        assert triggers[0].domain == "crypto"

    def test_economics_domain_gets_economics_trigger(self, make_subscribers):
        from sibyl.learning.economics_refit_trigger import EconomicsRefitTrigger

        bus, subs = make_subscribers(["economics"])
        triggers = [s for s in subs if isinstance(s, EconomicsRefitTrigger)]
        assert len(triggers) == 1

    def test_multi_domain(self, make_subscribers):
        from sibyl.learning.elo_refit_trigger import EloRefitTrigger
        from sibyl.learning.refit_trigger import BayesianRefitTrigger

        bus, subs = make_subscribers(["nfl", "crypto", "mlb"])
        elo_triggers = [s for s in subs if isinstance(s, EloRefitTrigger)]
        # Use exact type check: EloRefitTrigger is a subclass of BayesianRefitTrigger
        bayesian_only_triggers = [s for s in subs if type(s) is BayesianRefitTrigger]
        assert len(elo_triggers) == 2  # nfl + mlb
        assert len(bayesian_only_triggers) == 1  # crypto

    def test_subscriber_count_matches(self, make_subscribers):
        bus, subs = make_subscribers(["nfl", "crypto"])
        # nfl: tracker + elo_trigger + bayesian_trigger(crypto) + cal_detector = 4
        assert bus.subscriber_count == len(subs)

    def test_measurement_channel_wired(self, make_subscribers):
        # ADR-021 #52-weather: the scoreboard MUST be on the measurement channel
        # (forecast-only outcomes trigger its recompute). Guards the prod-bug class where
        # PgEventBus lacks subscribe_measurement → the factory call raises → the channel is
        # silently unwired and the CRPS soak gets no data. The ledger is NOT on this
        # channel — it is back-filled directly by mark_settled_forecasts.
        bus, _ = make_subscribers(["weather"])
        local = getattr(bus, "_local_bus", bus)
        measurement = local._measurement_subscribers
        assert len(measurement) >= 1
        names = {type(s).__name__ for s in measurement}
        assert "ScoreboardSubscriber" in names
        assert "AlphaEventLedger" not in names  # direct back-fill, not via the channel

    def test_persistence_path_set_on_bus(self, make_subscribers):
        """May 2 audit P1.7: settlement bus retry queue must persist across
        restarts. Factory passes a per-BOOK path (#2165 c; a process with no
        book persists nothing, tests/unit/cli/test_settlement_retry_per_book.py)
        so the wrapped SettlementBus writes pending events to disk after each
        publish."""
        bus, _ = make_subscribers(["nfl"], book_checkpoint="data/paper_nfl_state.json")
        # Whether bus is a PgEventBus (wrapping a SettlementBus) or a plain
        # SettlementBus, the persistence_path is set on the local bus.
        local = getattr(bus, "_local_bus", bus)
        assert local._persistence_path is not None
        assert "settlement_bus_retry" in str(local._persistence_path)
        # Domain key reflects the domain set
        assert local._persistence_path.name.startswith("nfl@")

    def test_persistence_path_differs_per_domain_set(self, make_subscribers):
        """Different domain combinations get different persistence files
        so multi-trader processes don't race on the same JSONL, even for one
        checkpoint path."""
        bus_a, _ = make_subscribers(["nfl"], book_checkpoint="data/state.json")
        bus_b, _ = make_subscribers(["mlb"], book_checkpoint="data/state.json")
        a = getattr(bus_a, "_local_bus", bus_a)
        b = getattr(bus_b, "_local_bus", bus_b)
        assert a._persistence_path != b._persistence_path

    def test_alert_manager_passed_to_tracker(self, make_subscribers):
        alert_mgr = MagicMock()
        bus, subs = make_subscribers(["nfl"], alert_manager=alert_mgr)
        from sibyl.learning.model_tracker import PerModelTracker

        trackers = [s for s in subs if isinstance(s, PerModelTracker)]
        assert trackers[0]._alert_manager is alert_mgr

    def test_anomaly_to_ticket_subscriber_wired_when_preregistered(self, make_subscribers):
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

            bus, subs = make_subscribers(["nfl"])

            # The pre-registered subscriber should be in the bus's subscriber list
            assert pre_sub in subs
        finally:
            reset_subscriber()

    def test_lessons_writeback_subscriber_wired(self, make_subscribers):
        """CON-OP-4: the settlement → lessons write-back must be ON the bus.

        The subscriber shipped in PR #367 but the one-line ``bus.subscribe(...)``
        never landed, so the cross-side ``lessons`` table got zero settlement
        outcomes. Default-on like its neighbors (no env gate): construction is
        cheap (LessonsStore resolves lazily on first event) and on_settlement
        is fail-soft, per the module's own design docstring.
        """
        from sibyl.learning.lessons_settlement_writeback import (
            LessonsWritebackSubscriber,
        )

        bus, subs = make_subscribers(["nfl"])
        writebacks = [s for s in subs if isinstance(s, LessonsWritebackSubscriber)]
        assert len(writebacks) == 1
        # On the bus, not merely constructed: the returned subscribers list
        # mirrors bus.subscribe calls 1:1 in this factory (guarded elsewhere by
        # test_subscriber_count_matches), so membership in both proves the wire.
        assert bus.subscriber_count == len(subs)

    def test_lessons_writeback_wiring_failure_logs_warning(
        self, make_subscribers, monkeypatch, caplog
    ):
        """A failed lessons-writeback wire must log at WARNING, not debug.

        This subscriber's history is months of silent absence (built in PR
        #367, never wired until CON-OP-4) — a debug-level "not wired" line is
        exactly how that stays invisible. #1843 panel round, 6/6 legs.
        """
        import logging

        import sibyl.learning.lessons_settlement_writeback as wb_mod

        def _boom(*args, **kwargs):
            raise RuntimeError("constructor exploded")

        monkeypatch.setattr(wb_mod, "LessonsWritebackSubscriber", _boom)

        with caplog.at_level(logging.WARNING):
            bus, subs = make_subscribers(["nfl"])

        # Fail-soft wiring is preserved: the bus still comes up without it.
        assert bus is not None
        warnings = [
            r
            for r in caplog.records
            if r.levelno >= logging.WARNING
            and "LessonsWritebackSubscriber not wired" in r.getMessage()
        ]
        assert warnings, "wiring failure must surface at WARNING or above"

    def test_anomaly_subscriber_absent_silently_when_queue_unavailable(self, make_subscribers):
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
            bus, subs = make_subscribers(["nfl"])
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


class TestDarkDriftDetectorsDeactivated:
    """ADR-021 Phase 0: PCA / autoencoder drift detectors are DEACTIVATED in the
    default factory wiring. The classes + their tests are kept; construction is
    gated behind SIBYL_ENABLE_DARK_DRIFT_DETECTORS (default OFF)."""

    def _config_with_artifacts(self, tmp_path):
        """Build a config whose 'equities' domain points at a model_dir that
        contains VALID pca_drift + feature_importance artifacts on disk."""
        import json

        import numpy as np

        from sibyl.config.schema import DomainConfig, SibylConfig
        from sibyl.learning.feature_drift import PCADriftDetector

        model_dir = tmp_path / "model"
        model_dir.mkdir()
        (model_dir / "feature_importance.json").write_text(json.dumps({"f0": 1.0, "f1": 0.5}))
        det = PCADriftDetector(n_components=1)
        det.fit(np.random.RandomState(0).rand(20, 2))
        det.save(model_dir / "pca_drift.json")

        config = SibylConfig(domains={"equities": DomainConfig(model_dir=str(model_dir))})
        return config

    def test_detectors_not_constructed_by_default(self, tmp_path, monkeypatch):
        # Flag unset → no detector is constructed even though valid artifacts
        # exist on disk. This is the "silenced dark surface" guarantee.
        monkeypatch.delenv("SIBYL_ENABLE_DARK_DRIFT_DETECTORS", raising=False)
        from sibyl.cli.factory import _load_dark_drift_detectors

        config = self._config_with_artifacts(tmp_path)
        pca, pca_names, ae, ae_names = _load_dark_drift_detectors(["equities"], config)
        assert pca is None
        assert pca_names is None
        assert ae is None
        assert ae_names is None

    def test_detectors_constructed_when_flag_enabled(self, tmp_path, monkeypatch):
        # Reversible: flipping the flag re-wires construction (the classes are
        # kept, not deleted).
        monkeypatch.setenv("SIBYL_ENABLE_DARK_DRIFT_DETECTORS", "1")
        from sibyl.cli.factory import _load_dark_drift_detectors
        from sibyl.learning.feature_drift import PCADriftDetector

        config = self._config_with_artifacts(tmp_path)
        pca, pca_names, _ae, _ae_names = _load_dark_drift_detectors(["equities"], config)
        assert isinstance(pca, PCADriftDetector)
        assert pca_names == ["f0", "f1"]
