"""Tests for CalibrationDriftDetector — ADWIN-based drift detection."""

from __future__ import annotations

import json
from dataclasses import replace
from datetime import UTC, datetime
from pathlib import Path

from sibyl.learning.drift_detector import CalibrationDriftDetector
from sibyl.learning.settlement_bus import SettlementEvent


def _event(predicted_prob: float = 0.65, outcome: bool = True) -> SettlementEvent:
    return SettlementEvent(
        contract_id="TEST-01",
        predicted_prob=predicted_prob,
        outcome=outcome,
        realized_pnl_cents=500,
        side="YES",
        domain="crypto",
        settled_at=datetime.now(UTC),
    )


class TestInitialState:
    def test_not_drifting_initially(self):
        detector = CalibrationDriftDetector()
        assert not detector.is_drifting

    def test_scale_factor_is_1_when_not_drifting(self):
        detector = CalibrationDriftDetector(scale_factor=0.5)
        assert detector.scale_factor == 1.0

    def test_zero_updates_initially(self):
        detector = CalibrationDriftDetector()
        assert detector.n_updates == 0


class TestStableStream:
    def test_no_drift_on_well_calibrated_stream(self):
        detector = CalibrationDriftDetector(delta=0.002)
        import random

        rng = random.Random(42)
        for _ in range(200):
            outcome = rng.random() < 0.65
            detector.on_settlement(_event(predicted_prob=0.65, outcome=outcome))
        assert not detector.is_drifting
        assert detector.n_updates == 200

    def test_switch_to_equally_accurate_no_trades_does_not_signal_drift(self):
        """A side change alone must not create a calibration error regime."""
        detector = CalibrationDriftDetector(delta=0.01)
        for _ in range(100):
            detector.on_settlement(_event(predicted_prob=0.9, outcome=True))
        for _ in range(100):
            detector.on_settlement(replace(_event(predicted_prob=0.9, outcome=False), side="no"))

        assert detector.drift_count == 0
        assert not detector.is_drifting
        assert detector.scale_factor == 1.0
        assert detector.n_updates == 200

    def test_unknown_side_does_not_update_the_error_stream(self):
        detector = CalibrationDriftDetector()
        detector.on_settlement(replace(_event(), side="", side_known=False))

        assert detector.n_updates == 0
        assert detector.non_drift_streak == 0


class TestDriftDetection:
    def test_detects_drift_on_sudden_error_increase(self):
        detector = CalibrationDriftDetector(delta=0.01)
        for _ in range(100):
            detector.on_settlement(_event(predicted_prob=0.65, outcome=True))
        for _ in range(100):
            detector.on_settlement(_event(predicted_prob=0.95, outcome=False))
        assert detector.is_drifting
        assert detector.drift_count >= 1

    def test_scale_factor_drops_when_drifting(self):
        detector = CalibrationDriftDetector(delta=0.01, scale_factor=0.5)
        for _ in range(100):
            detector.on_settlement(_event(predicted_prob=0.65, outcome=True))
        for _ in range(100):
            detector.on_settlement(_event(predicted_prob=0.95, outcome=False))
        if detector.is_drifting:
            assert detector.scale_factor == 0.5


class TestUpdateCounting:
    def test_counts_all_updates(self):
        detector = CalibrationDriftDetector()
        for _ in range(50):
            detector.on_settlement(_event())
        assert detector.n_updates == 50


class TestPersistence:
    def test_save_and_load_roundtrip(self, tmp_path: Path):
        detector = CalibrationDriftDetector(delta=0.002, scale_factor=0.5)
        for _ in range(20):
            detector.on_settlement(_event(predicted_prob=0.65, outcome=True))

        save_path = tmp_path / "drift_state.json"
        detector.save(save_path)
        assert save_path.exists()

        loaded = CalibrationDriftDetector.load(save_path)
        assert loaded.n_updates == detector.n_updates
        assert loaded.drift_count == detector.drift_count
        assert loaded._delta == detector._delta
        assert loaded._scale_factor == detector._scale_factor

    def test_save_produces_valid_json(self, tmp_path: Path):
        detector = CalibrationDriftDetector()
        detector.on_settlement(_event())
        save_path = tmp_path / "drift_state.json"
        detector.save(save_path)
        data = json.loads(save_path.read_text())
        assert "delta" in data
        assert "scale_factor" in data
        assert "n_updates" in data
        assert "drift_count" in data


class TestAnomalyPublish:
    """Rising-edge of is_drifting publishes a drift_detected event via the
    AnomalyToTicketSubscriber singleton (when registered)."""

    def _setup_capture_subscriber(self):
        """Register a capturing fake AnomalyToTicketSubscriber. Returns the
        capture list and a teardown callable."""
        from sibyl.learning.anomaly_to_ticket import (
            reset_subscriber,
            set_subscriber,
        )

        reset_subscriber()
        captured: list[tuple[str, dict]] = []

        class FakeSub:
            def handle(self, event_type, payload):
                captured.append((event_type, dict(payload)))
                return 1

        set_subscriber(FakeSub())  # type: ignore[arg-type]
        return captured, reset_subscriber

    def test_no_publish_when_no_subscriber_registered(self):
        from sibyl.learning.anomaly_to_ticket import reset_subscriber

        reset_subscriber()  # ensure no subscriber
        detector = CalibrationDriftDetector(delta=0.01)
        # 100 stable + 100 wildly off → drift fires
        for _ in range(100):
            detector.on_settlement(_event(predicted_prob=0.65, outcome=True))
        for _ in range(100):
            detector.on_settlement(_event(predicted_prob=0.95, outcome=False))
        # No exception, no crash; just nothing to assert about a missing sub.

    def test_publishes_once_on_rising_edge(self):
        captured, teardown = self._setup_capture_subscriber()
        try:
            detector = CalibrationDriftDetector(delta=0.01)
            for _ in range(100):
                detector.on_settlement(_event(predicted_prob=0.65, outcome=True))
            for _ in range(100):
                detector.on_settlement(_event(predicted_prob=0.95, outcome=False))
            # Exactly one rising edge expected from this stable→broken pattern
            drift_publishes = [c for c in captured if c[0] == "drift_detected"]
            assert len(drift_publishes) == 1
            event_type, payload = drift_publishes[0]
            assert payload["domain"] == "crypto"  # from SettlementEvent
            assert payload["feature"] == "calibration_error"
            # ADR-021 P0-F: psi is an honest sentinel (None), never the old
            # fabricated 0.31 floor that lied to the router about severity.
            assert payload["psi"] is None
            assert payload["psi"] != 0.31
            assert payload["severity"] == "unknown"
            # The REAL signal carried instead of a fake PSI: a confirmed ADWIN
            # rising edge. drift_route gates the HYPOTHESIS ticket on this.
            assert payload["drift_confirmed"] is True
            # The real measured magnitude (ADWIN mean error) is preserved for
            # observability under an honest key — not relabeled as a PSI.
            assert "adwin_mean_error" in payload
            assert payload["adwin_mean_error"] is None or isinstance(
                payload["adwin_mean_error"], float
            )
        finally:
            teardown()

    def test_publish_payload_has_all_router_required_fields(self):
        captured, teardown = self._setup_capture_subscriber()
        try:
            detector = CalibrationDriftDetector(delta=0.01)
            for _ in range(100):
                detector.on_settlement(_event(predicted_prob=0.65, outcome=True))
            for _ in range(100):
                detector.on_settlement(_event(predicted_prob=0.95, outcome=False))
            drift_publishes = [c for c in captured if c[0] == "drift_detected"]
            assert drift_publishes, "expected at least one drift publish"
            payload = drift_publishes[0][1]
            # anomaly_router.drift_route requires domain + feature non-empty
            assert payload["domain"]
            assert payload["feature"]
            # ADR-021 P0-F: no measured PSI here, so psi is the honest None
            # sentinel (never the old hardcoded 0.31). drift_route now routes a
            # ticket on the real drift_confirmed flag when psi is non-numeric.
            assert payload["psi"] is None
            assert payload["psi"] != 0.31
            assert payload["drift_confirmed"] is True
        finally:
            teardown()
